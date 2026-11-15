"""Shared memory: sourced, versioned, tenant-scoped knowledge with a review gate.

Versions (knowledge_versions, db_everyday.py): every edit and every re-synced page keeps the entry's id and records the
text it replaced, so replies that cite an entry keep resolving and anyone can see what changed and who changed it.
Someone who can't verify knowledge proposes a change instead (propose_change); it waits for a lead (decide_change) while
the current text stays live.
"""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import or_, select, text

from .db import Database, Knowledge, now
from .db_everyday import KnowledgeVersion

VISIBILITIES = ("public", "internal")

_FTS_TOKEN = re.compile(r"[A-Za-z0-9_]{2,}")
_WORD = re.compile(r"\w+")
# A draft that repeats this many consecutive words of an internal entry is quoting it.
INTERNAL_QUOTE_WORDS = 12


class KnowledgeStore:
    def __init__(self, db: Database, org_id: str):
        self.db = db
        self.org_id = org_id

    def add(
        self,
        title: str,
        body: str,
        *,
        kind: str = "doc",
        source: str = "",
        product: str | None = None,
        version: str | None = None,
        status: str = "proposed",
        customer_id: str | None = None,
        case_ids: list[str] | None = None,
        created_by: str = "athena",
        product_id: str | None = None,
        visibility: str = "public",
        derived_from: list[str] | None = None,
    ) -> Knowledge:
        if visibility not in VISIBILITIES:
            raise ValueError(f"visibility must be one of {', '.join(VISIBILITIES)}")
        with self.db.session() as s:
            entry = Knowledge(
                org_id=self.org_id, title=title, body=body, kind=kind, source=source, product=product,
                version=version, status=status, customer_id=customer_id, case_ids=case_ids or [], created_by=created_by,
                product_id=product_id, visibility=visibility, derived_from=derived_from or [],
            )
            s.add(entry)
            s.flush()
            self._index(s, entry)
        return entry

    def revise(self, entry_id: str, *, title: str, body: str, actor: str) -> Knowledge | None:
        """Replace an entry's text in place (a re-synced page), keeping its id so citations still resolve. The text it
        replaces is kept as an earlier version."""
        with self.db.session() as s:
            entry = s.get(Knowledge, entry_id)
            if not entry or entry.org_id != self.org_id:
                return None
            self._apply(s, entry, title=title, body=body, visibility=entry.visibility or "public", kind=entry.kind, actor=actor)
        self.db.audit(self.org_id, actor, "knowledge.revised", knowledge_id=entry_id)
        return entry

    # ----- versions ---------------------------------------------------------------------

    def edit(self, entry_id: str, *, title: str, body: str, actor: str, visibility: str | None = None,
             kind: str | None = None, note: str = "") -> Knowledge | None:
        """A person's edit: a new version under the same id (the old text is kept). Status doesn't change."""
        if visibility is not None and visibility not in VISIBILITIES:
            raise ValueError(f"visibility must be one of {', '.join(VISIBILITIES)}")
        with self.db.session() as s:
            entry = s.get(Knowledge, entry_id)
            if not entry or entry.org_id != self.org_id:
                return None
            version = self._apply(s, entry, title=title, body=body, visibility=visibility or entry.visibility or "public",
                                  kind=kind or entry.kind, actor=actor, note=note)
        self.db.audit(self.org_id, actor, "knowledge.edited", knowledge_id=entry_id, version=version)
        return entry

    def propose_change(self, entry_id: str, *, title: str, body: str, actor: str, visibility: str | None = None,
                       note: str = "") -> KnowledgeVersion | None:
        """A change from someone who can't verify: it waits for a lead, and the current text stays live until then.
        Their earlier pending change to the same entry is replaced by this one."""
        if visibility is not None and visibility not in VISIBILITIES:
            raise ValueError(f"visibility must be one of {', '.join(VISIBILITIES)}")
        with self.db.session() as s:
            entry = s.get(Knowledge, entry_id)
            if not entry or entry.org_id != self.org_id:
                return None
            for old in s.scalars(select(KnowledgeVersion).where(KnowledgeVersion.knowledge_id == entry_id, KnowledgeVersion.state == "pending",
                                                                KnowledgeVersion.changed_by == actor)):
                s.delete(old)
            change = KnowledgeVersion(org_id=self.org_id, knowledge_id=entry_id, version=0, state="pending", title=title, body=body,
                                      visibility=visibility or entry.visibility or "public", kind=entry.kind, changed_by=actor, note=note)
            s.add(change)
        self.db.audit(self.org_id, actor, "knowledge.change_proposed", knowledge_id=entry_id, change_id=change.id)
        return change

    def decide_change(self, change_id: str, *, apply: bool, actor: str) -> Knowledge | None:
        """A lead applies a proposed change (it becomes the next version, credited to its author) or rejects it."""
        with self.db.session() as s:
            change = s.get(KnowledgeVersion, change_id)
            entry = s.get(Knowledge, change.knowledge_id) if change and change.state == "pending" else None
            if change is None or entry is None or entry.org_id != self.org_id:
                return None
            change.decided_by, change.decided_at = actor, now()
            if apply:
                live = self._ensure_live(s, entry)
                live.state = "past"
                change.state, change.version, change.created_at = "live", live.version + 1, now()
                entry.title, entry.body, entry.visibility, entry.updated_at = change.title, change.body, change.visibility, now()
                self._index(s, entry)
            else:
                change.state = "rejected"
        self.db.audit(self.org_id, actor, "knowledge.change_applied" if apply else "knowledge.change_rejected",
                      knowledge_id=entry.id, change_id=change_id)
        return entry

    def version_of(self, entry_id: str) -> int:
        with self.db.session() as s:
            live = s.scalars(select(KnowledgeVersion.version).where(KnowledgeVersion.knowledge_id == entry_id,
                                                                    KnowledgeVersion.state == "live")).first()
        return live or 1

    def versions(self, entry_ids: list[str]) -> dict[str, list[KnowledgeVersion]]:
        """Every live, past and pending text of these entries, newest first (entries never edited have none)."""
        if not entry_ids:
            return {}
        out: dict[str, list[KnowledgeVersion]] = {}
        with self.db.session() as s:
            rows = s.scalars(select(KnowledgeVersion).where(KnowledgeVersion.knowledge_id.in_(entry_ids))
                             .order_by(KnowledgeVersion.version.desc(), KnowledgeVersion.created_at.desc()))
            for row in rows:
                out.setdefault(row.knowledge_id, []).append(row)
        return out

    def pending_changes(self) -> list[KnowledgeVersion]:
        with self.db.session() as s:
            return list(s.scalars(select(KnowledgeVersion).where(KnowledgeVersion.org_id == self.org_id, KnowledgeVersion.state == "pending")
                                  .order_by(KnowledgeVersion.created_at)))

    def _ensure_live(self, s: Any, entry: Knowledge) -> KnowledgeVersion:
        """The row for the entry's current text, made on first need (entries start without one)."""
        live = s.scalars(select(KnowledgeVersion).where(KnowledgeVersion.knowledge_id == entry.id, KnowledgeVersion.state == "live")).first()
        if live is not None and (live.title, live.body) == (entry.title, entry.body):
            return live
        version = 1
        if live is not None:  # the text changed without a version (older code): keep both
            live.state, version = "past", live.version + 1
        live = KnowledgeVersion(org_id=entry.org_id, knowledge_id=entry.id, version=version, state="live", title=entry.title,
                                body=entry.body, visibility=entry.visibility or "public", kind=entry.kind,
                                changed_by=entry.created_by if version == 1 else "", created_at=entry.created_at if version == 1 else now())
        s.add(live)
        s.flush()
        return live

    def _apply(self, s: Any, entry: Knowledge, *, title: str, body: str, visibility: str, kind: str, actor: str, note: str = "") -> int:
        live = self._ensure_live(s, entry)
        if (live.title, live.body, live.visibility, live.kind) == (title, body, visibility, kind):
            return live.version
        live.state = "past"
        s.add(KnowledgeVersion(org_id=entry.org_id, knowledge_id=entry.id, version=live.version + 1, state="live", title=title,
                               body=body, visibility=visibility, kind=kind, changed_by=actor, note=note))
        entry.title, entry.body, entry.visibility, entry.kind, entry.updated_at = title, body, visibility, kind, now()
        self._index(s, entry)
        return live.version + 1

    def internal_quote(self, text_: str) -> Knowledge | None:
        """The internal entry a customer-facing text repeats word for word, if any (INTERNAL_QUOTE_WORDS in a row)."""
        words = [w.lower() for w in _WORD.findall(text_)]
        if len(words) < INTERNAL_QUOTE_WORDS:
            return None
        grams = {" ".join(words[i:i + INTERNAL_QUOTE_WORDS]) for i in range(len(words) - INTERNAL_QUOTE_WORDS + 1)}
        with self.db.session() as s:
            stmt = select(Knowledge).where(Knowledge.org_id == self.org_id, Knowledge.visibility == "internal",
                                           Knowledge.status.in_(("verified", "proposed")))
            for entry in s.scalars(stmt):
                ew = [w.lower() for w in _WORD.findall(entry.body)]
                if any(" ".join(ew[i:i + INTERNAL_QUOTE_WORDS]) in grams for i in range(len(ew) - INTERNAL_QUOTE_WORDS + 1)):
                    return entry
        return None

    def set_status(self, entry_id: str, status: str, actor: str) -> Knowledge | None:
        with self.db.session() as s:
            entry = s.get(Knowledge, entry_id)
            if not entry or entry.org_id != self.org_id:
                return None
            entry.status = status
            entry.updated_at = now()
        self.db.audit(self.org_id, actor, f"knowledge.{status}", knowledge_id=entry_id)
        return entry

    def search(
        self,
        query: str,
        *,
        product: str | None = None,
        customer_id: str | None = None,
        include_proposed: bool = False,
        limit: int = 6,
        audience: str = "team",
    ) -> list[dict[str, Any]]:
        """Org-wide entries plus, when given, that one customer's entries. Never another customer's.

        audience="customer" is for anything read out or shown to a customer as-is (voice): internal entries are left out.
        The team sees them, marked internal, and must not quote them to customers.
        """
        # needs_review: its source page changed or vanished (PRD R7), so it is only returned alongside proposals
        statuses = ["verified", "proposed", "needs_review"] if include_proposed else ["verified"]
        with self.db.session() as s:
            ids = self._fts_ids(s, query, limit * 4) if self.db.is_sqlite else None
            stmt = select(Knowledge).where(Knowledge.org_id == self.org_id, Knowledge.status.in_(statuses))
            if customer_id:
                stmt = stmt.where(or_(Knowledge.customer_id.is_(None), Knowledge.customer_id == customer_id))
            else:
                stmt = stmt.where(Knowledge.customer_id.is_(None))
            if audience == "customer":
                stmt = stmt.where(or_(Knowledge.visibility.is_(None), Knowledge.visibility != "internal"))
            if product:
                stmt = stmt.where(or_(Knowledge.product.is_(None), Knowledge.product == product))
            if ids is not None:
                if not ids:
                    return []
                rows = {k.id: k for k in s.scalars(stmt.where(Knowledge.id.in_(ids)))}
                ordered = [rows[i] for i in ids if i in rows]
            else:
                terms = _FTS_TOKEN.findall(query)[:6]
                if terms:
                    stmt = stmt.where(or_(*[Knowledge.body.ilike(f"%{t}%") | Knowledge.title.ilike(f"%{t}%") for t in terms]))
                ordered = list(s.scalars(stmt.order_by(Knowledge.updated_at.desc()).limit(limit)))
            return [_as_citation(k) for k in ordered[:limit]]

    def _fts_ids(self, s: Any, query: str, limit: int) -> list[str]:
        terms = _FTS_TOKEN.findall(query)
        if not terms:
            return []
        match = " OR ".join(f'"{t}"' for t in terms[:12])
        rows = s.execute(
            text("SELECT kid FROM knowledge_fts WHERE knowledge_fts MATCH :q ORDER BY bm25(knowledge_fts) LIMIT :n"),
            {"q": match, "n": limit},
        )
        return [r[0] for r in rows]

    def _index(self, s: Any, entry: Knowledge) -> None:
        if self.db.is_sqlite:
            s.execute(text("DELETE FROM knowledge_fts WHERE kid = :k"), {"k": entry.id})
            s.execute(
                text("INSERT INTO knowledge_fts (kid, title, body) VALUES (:k, :t, :b)"),
                {"k": entry.id, "t": entry.title, "b": entry.body},
            )


def _as_citation(k: Knowledge) -> dict[str, Any]:
    if k.visibility == "internal":
        return {"id": k.id, "title": k.title, "kind": k.kind, "status": k.status, "product": k.product, "version": k.version,
                "source": k.source, "updated_at": k.updated_at.isoformat(timespec="minutes"), "visibility": "internal",
                "note": "INTERNAL: use it to understand the problem; never quote or paraphrase it closely to a customer.",
                "excerpt": k.body[:1500]}
    return {
        "id": k.id,
        "title": k.title,
        "kind": k.kind,
        "status": k.status,
        "product": k.product,
        "version": k.version,
        "source": k.source,
        "updated_at": k.updated_at.isoformat(timespec="minutes"),
        "excerpt": k.body[:1500],
    }
