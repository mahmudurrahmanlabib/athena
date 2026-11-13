"""Shared memory: sourced, versioned, tenant-scoped knowledge with a review gate."""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import or_, select, text

from .db import Database, Knowledge, now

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
        """Replace an entry's text in place (a re-synced page), keeping its id so citations still resolve."""
        with self.db.session() as s:
            entry = s.get(Knowledge, entry_id)
            if not entry or entry.org_id != self.org_id:
                return None
            entry.title, entry.body, entry.updated_at = title, body, now()
            self._index(s, entry)
        self.db.audit(self.org_id, actor, "knowledge.revised", knowledge_id=entry_id)
        return entry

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
