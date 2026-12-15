"""Shared memory: sourced, versioned, tenant-scoped knowledge with a review gate, one knowledge base per product.

Products: every entry belongs to exactly one product (knowledge.product_id). add() refuses an entry without one, so each
way in (the console, the API, `athena kb add`, chat tools, learning, onboarding and source syncs) names the product: the
case's or the chat's, the source's, else the one picked in the UI. search() reads one product's entries (a case or chat
about a product) or those of the products someone may see (Scope.knowledge_products), never an entry with no product:
those older entries wait under Knowledge → Unassigned until an Admin places them (assign()).

Versions (knowledge_versions, db_everyday.py): every edit and every re-synced page keeps the entry's id and records the
text it replaced, so replies that cite an entry keep resolving and anyone can see what changed and who changed it.
Someone who can't verify knowledge proposes a change instead (propose_change); it waits for a lead (decide_change) while
the current text stays live.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection
from typing import Any

from sqlalchemy import column, false, or_, select, table, text

from .db import Database, Knowledge, Product, now
from .db_everyday import KnowledgeVersion
from .products import product_named

VISIBILITIES = ("public", "internal")
NO_PRODUCT = "Every knowledge entry belongs to a product. Pick the product it's about first."

_WORD = re.compile(r"\w+")
# Words too common to say what a question is about. Dropped before the first 12 terms are taken, unless that leaves none.
_STOPWORDS = frozenset("""
a an and are as at be but by can could do does for from get got hello hey hi how i in is it me my not of on or our please
should so thank thanks that the their there this to was we what when where which why will with would you your
""".split())
# Statuses that never come back from search: their text leaves the full-text index (it returns if they are restored).
UNSEARCHABLE = ("rejected", "deprecated")
_FTS = table("knowledge_fts", column("kid"))
# A draft that repeats this many consecutive words of an internal entry is quoting it.
INTERNAL_QUOTE_WORDS = 12
# Web addresses and the internal-quote check (issue #88). A ticket note and a reply that link the same public doc share
# its address, which is not the note's wording. So in the internal entry a link is a break between two stretches of
# prose, and only words inside one stretch make a run; in the draft, a link the entry also has is skipped (the prose
# on both sides still runs on), and any other link is read as words like the rest, so nothing can hide in a link.
# Links are found token by token (whitespace splits), never by one regex over the whole text: a long "a.a.a..." or
# "a-a-a..." costs linear time.
_LINK_START = re.compile(r"https?://|www\.", re.IGNORECASE)
_LINK_EDGE = "<>()[]{}\"'`*_,.;:!?"
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.IGNORECASE)


def _bare_link(token: str) -> bool:
    """example.com/docs/ssh: a plausible domain (letters-only top-level part) followed by a path."""
    host, slash, _ = token.partition("/")
    if not slash or len(host) > 253:
        return False
    labels = host.split(".")
    return (len(labels) >= 2 and labels[-1].isascii() and labels[-1].isalpha() and len(labels[-1]) >= 2
            and all(_HOST_LABEL.fullmatch(label) for label in labels))


def _pieces(text_: str) -> list[tuple[str, str]]:
    """A text as ("w", word) and ("u", link) pieces in order. A link is lower-cased without its trailing slash."""
    out: list[tuple[str, str]] = []
    for token in text_.split():
        found = _LINK_START.search(token)
        if found is not None:
            before, link = token[:found.start()], token[found.start():]
        else:
            before, link = "", token.strip(_LINK_EDGE)
            if not _bare_link(link):
                before, link = token, ""
        link = link.rstrip(_LINK_EDGE)
        out.extend(("w", w.lower()) for w in _WORD.findall(before))
        if link:
            out.append(("u", link.lower().rstrip("/")))
    return out


def _entry_runs(pieces: list[tuple[str, str]]) -> list[list[str]]:
    """An internal entry's stretches of prose, split at every link."""
    runs: list[list[str]] = [[]]
    for kind, value in pieces:
        if kind == "u":
            runs.append([])
        else:
            runs[-1].append(value)
    return [r for r in runs if r]


def _draft_words(pieces: list[tuple[str, str]], shared: set[str]) -> list[str]:
    """A draft's words: links the entry also has are skipped; any other link counts as its words."""
    words: list[str] = []
    for kind, value in pieces:
        if kind == "w":
            words.append(value)
        elif value not in shared:
            words.extend(_WORD.findall(value))
    return words


def _grams(words: list[str]) -> set[str]:
    n = INTERNAL_QUOTE_WORDS
    return {" ".join(words[i:i + n]) for i in range(len(words) - n + 1)}


class KnowledgeError(ValueError):
    """Knowledge that can't be saved as asked, in words for the person (no product, an unknown one)."""


def product_clause(product_id: str | None = None, products: Collection[str] | None = None) -> Any:
    """Which entries a read covers: one product's (`product_id`), else those of `products` (ids; None: every product).
    Never an entry with no product."""
    if product_id:
        return Knowledge.product_id == product_id
    if products is not None:
        return Knowledge.product_id.in_(sorted(products)) if products else false()
    return Knowledge.product_id.is_not(None)


def best_verified_answer(athena: Any, text: str, *, product: str | None = None) -> dict[str, Any] | None:
    """The verified knowledge entry that answers `text`, or None. Task L (#108) owns the matcher; until it lands this
    finds no match, so Jev triage (jev_triage.py) never takes the knowledge route."""
    return None


class KnowledgeStore:
    def __init__(self, db: Database, org_id: str):
        self.db = db
        self.org_id = org_id

    def product_for(self, product_id: str | None = None, product: str | None = None) -> Product:
        """The product an entry goes in: `product_id`, else `product` (an id, slug or name). Raises KnowledgeError."""
        with self.db.session() as s:
            if product_id:
                found = s.get(Product, product_id)
                if found is None:
                    raise KnowledgeError(f"there's no product {product_id}. Pick one of your products.")
                return found
            if product and str(product).strip():
                found = s.get(Product, str(product).strip()) or product_named(list(s.scalars(select(Product))), str(product))
                if found is None:
                    raise KnowledgeError(f"there's no product called “{str(product).strip()[:100]}”. Pick one of your products.")
                return found
        raise KnowledgeError(NO_PRODUCT)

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
        """A new entry in one product: `product_id`, or `product` (its id, slug or name). Without one it raises
        KnowledgeError (NO_PRODUCT): each caller derives the product from the case, chat, source or UI, or asks."""
        if visibility not in VISIBILITIES:
            raise ValueError(f"visibility must be one of {', '.join(VISIBILITIES)}")
        owner = self.product_for(product_id, product)
        with self.db.session() as s:
            entry = Knowledge(
                org_id=self.org_id, title=title, body=body, kind=kind, source=source, product=None,
                version=version, status=status, customer_id=customer_id, case_ids=case_ids or [], created_by=created_by,
                product_id=owner.id, visibility=visibility, derived_from=derived_from or [],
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
        """The internal entry a customer-facing text repeats word for word, if any (INTERNAL_QUOTE_WORDS in a row).
        A link the entry also has doesn't count: linking the same public doc as a ticket note is not quoting it."""
        pieces = _pieces(text_)
        links = {value for kind, value in pieces if kind == "u"}
        everything = _grams(_draft_words(pieces, set()))  # no shared link: every link read as words
        if not everything:
            return None  # fewer words than a run, even with every link read as words
        with self.db.session() as s:
            stmt = select(Knowledge).where(Knowledge.org_id == self.org_id, Knowledge.visibility == "internal",
                                           Knowledge.status.in_(("verified", "proposed", "needs_review")))
            for entry in s.scalars(stmt):
                entry_pieces = _pieces(entry.body)
                shared = links & {value for kind, value in entry_pieces if kind == "u"}
                grams = _grams(_draft_words(pieces, shared)) if shared else everything
                if any(g in grams for run in _entry_runs(entry_pieces) for g in _grams(run)):
                    return entry
        return None

    def set_status(self, entry_id: str, status: str, actor: str) -> Knowledge | None:
        with self.db.session() as s:
            entry = s.get(Knowledge, entry_id)
            if not entry or entry.org_id != self.org_id:
                return None
            entry.status = status
            entry.updated_at = now()
            self._index(s, entry)
        self.db.audit(self.org_id, actor, f"knowledge.{status}", knowledge_id=entry_id)
        return entry

    def assign(self, entry_id: str, product_id: str, actor: str) -> Knowledge | None:
        """Put an entry in a product (an older entry without one, or one filed under the wrong product). Its open
        review tasks move with it."""
        from .db_sources import KnowledgeReview

        product = self.product_for(product_id)
        with self.db.session() as s:
            entry = s.get(Knowledge, entry_id)
            if not entry or entry.org_id != self.org_id:
                return None
            was = entry.product_id
            entry.product_id, entry.updated_at = product.id, now()
            for review in s.scalars(select(KnowledgeReview).where(KnowledgeReview.knowledge_id == entry_id, KnowledgeReview.status == "open")):
                review.product_id = product.id
        self.db.audit(self.org_id, actor, "knowledge.assigned", knowledge_id=entry_id, product_id=product.id, was=was)
        return entry

    def search(
        self,
        query: str,
        *,
        product_id: str | None = None,
        products: Collection[str] | None = None,
        customer_id: str | None = None,
        include_proposed: bool = False,
        limit: int = 6,
        audience: str = "team",
    ) -> list[dict[str, Any]]:
        """One product's entries (`product_id`: the case or chat is about it), else those of `products` (the ids someone
        may see; None: every product). Never an entry with no product. Entries for everyone plus, when given, that one
        customer's entries. Never another customer's.

        audience="customer" is for anything read out or shown to a customer as-is (voice): internal entries are left out.
        The team sees them, marked internal, and must not quote them to customers.
        """
        # needs_review: its source page changed or vanished (PRD R7), so it is only returned alongside proposals
        statuses = ["verified", "proposed", "needs_review"] if include_proposed else ["verified"]
        where = [Knowledge.org_id == self.org_id, Knowledge.status.in_(statuses), product_clause(product_id, products)]
        if customer_id:
            where.append(or_(Knowledge.customer_id.is_(None), Knowledge.customer_id == customer_id))
        else:
            where.append(Knowledge.customer_id.is_(None))
        if audience == "customer":
            where.append(or_(Knowledge.visibility.is_(None), Knowledge.visibility != "internal"))
        terms = fts_terms(query)
        with self.db.session() as s:
            if self.db.is_sqlite:
                if not terms:
                    return []
                # Every filter applies before ranking, so one large product's pages can't crowd out the one asked about.
                match = text("knowledge_fts MATCH :q").bindparams(q=" OR ".join(f'"{t}"' for t in terms))
                stmt = (select(Knowledge).join(_FTS, _FTS.c.kid == Knowledge.id).where(match, *where)
                        .order_by(text("bm25(knowledge_fts)")).limit(limit))
            else:
                stmt = select(Knowledge).where(*where)
                if terms:
                    stmt = stmt.where(or_(*[Knowledge.body.ilike(f"%{t}%") | Knowledge.title.ilike(f"%{t}%") for t in terms[:6]]))
                stmt = stmt.order_by(Knowledge.updated_at.desc()).limit(limit)
            ordered = list(s.scalars(stmt))
            names = product_names(s, ordered)
            return [_as_citation(k, names) for k in ordered]

    def _index(self, s: Any, entry: Knowledge) -> None:
        """Rewrite the entry's full-text row; a rejected or deprecated entry has none."""
        if self.db.is_sqlite:
            s.execute(text("DELETE FROM knowledge_fts WHERE kid = :k"), {"k": entry.id})
            if entry.status in UNSEARCHABLE:
                return
            s.execute(
                text("INSERT INTO knowledge_fts (kid, title, body) VALUES (:k, :t, :b)"),
                {"k": entry.id, "t": entry.title, "b": entry.body},
            )


def fts_terms(query: str) -> list[str]:
    """The words of a query to search for, in any script: at most 12, common English words dropped unless that's all
    there is. A word is a run of letters, digits and combining marks (Bengali vowel signs belong to their word, as they
    do in the full-text index), so the result never holds a quote or an operator."""
    chars = (c if unicodedata.category(c)[0] in "LNM" else " " for c in query)
    words = [w for w in "".join(chars).replace('"', " ").split() if len(w) >= 2]
    words = list(dict.fromkeys(words))
    kept = [w for w in words if w.lower() not in _STOPWORDS]
    return (kept or words)[:12]


def product_names(s: Any, entries: list[Knowledge]) -> dict[str, str]:
    """products.id -> name, for the products these entries belong to."""
    ids = {k.product_id for k in entries if k.product_id}
    return {p.id: p.name or p.slug for p in s.scalars(select(Product).where(Product.id.in_(sorted(ids))))} if ids else {}


def _as_citation(k: Knowledge, names: dict[str, str] | None = None) -> dict[str, Any]:
    product = (names or {}).get(k.product_id or "")
    if k.visibility == "internal":
        return {"id": k.id, "title": k.title, "kind": k.kind, "status": k.status, "product_id": k.product_id, "product": product,
                "version": k.version,
                "source": k.source, "updated_at": k.updated_at.isoformat(timespec="minutes"), "visibility": "internal",
                "note": "INTERNAL: use it to understand the problem; never quote or paraphrase it closely to a customer.",
                "excerpt": k.body[:1500]}
    return {
        "id": k.id,
        "title": k.title,
        "kind": k.kind,
        "status": k.status,
        "product_id": k.product_id,
        "product": product,
        "version": k.version,
        "source": k.source,
        "updated_at": k.updated_at.isoformat(timespec="minutes"),
        "excerpt": k.body[:1500],
    }
