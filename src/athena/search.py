"""Global search (issue #45): one box over cases, drafts, knowledge, incidents and engineering issues.

Two rules hold everywhere:
- What a person can't open is never found. Each query is narrowed to their scope (scope.py) before anything is ranked,
  cut to a page or counted, so a result list, a snippet or "Show more" never hints at something out of reach.
- What isn't shown is never matched. Text is redacted first, as on the case page, and a result stays only if the words
  are in the redacted text; otherwise searching a guessed password would confirm it.

The words come from search_docs, which the database fills itself (migrations/1601_search_index.py): FTS5 on SQLite, a
GIN index on PostgreSQL. Every word of the search must be there, as the start of a word.
"""

from __future__ import annotations

import asyncio
import logging
import re
import unicodedata
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from functools import cached_property
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from sqlalchemy import and_, case, column, false, func, literal_column, or_, select, table, union
from sqlalchemy.orm import aliased

from .db import Case, Customer, DevIssue, Draft, Incident, IncidentResource, Knowledge, Message, Product
from .db_search import SearchDoc
from .hybrid import rrf
from .identity import Principal, sees_all
from .knowledge import UNSEARCHABLE, fts_terms, product_clause, question_terms, shown_body
from .redact import redact
from .scope import Scope, scope_for

if TYPE_CHECKING:
    from .runtime import Athena

log = logging.getLogger("athena.search")

TYPES = {"case": "Cases", "draft": "Drafts to approve", "knowledge": "Knowledge", "incident": "Incidents",
         "issue": "Engineering issues"}  # in the order people see them
PAGE = 5  # of each type at first
MAX_PAGE = 20  # and in one "Show more"
MAX_OFFSET = 200  # further down than that, better words find it sooner
SCAN = 400  # the most rows looked at for one page of one type
MAX_QUERY = 200  # characters
MAX_TERMS = 8
MAX_NOTE = 6000  # the case page shows this much of a note (tools.case_snapshot)
RELATED = 3  # knowledge that is close without having every word, when little has them all
CLOSE = 50  # how many entries are looked at for those
NOTES = 20  # of one case, the newest with a word
HYBRID_SECONDS = 3.0  # a slow embeddings endpoint must not hold up the exact matches
SNIPPET = 170

_FTS = table("search_fts", column("rowid"))
# As athena_search_vec() replaces it: ASCII, and the marks phones and word processors type (migrations/1601).
_PUNCTUATION = re.compile(r"[!-/:-@\[-`{-~“”„‘’‚«»‹›–—…·•¿¡\u00a0]+")
_D = SearchDoc


class BadSearch(ValueError):
    """The request itself is wrong; the message is for the person."""


# ----- words ----------------------------------------------------------------------------------------------------------

def _fold(char: str) -> str:
    """A character as the search compares it: lower case, without its accent."""
    if char.isascii():
        return char.lower()
    return "".join(c for c in unicodedata.normalize("NFD", char.lower()) if not "\u0300" <= c <= "\u036f")


@dataclass(frozen=True)
class Word:
    text: str
    start: int
    end: int


def words(text: str) -> list[Word]:
    """The words of a text and where they are. A word is a run of letters, digits and the marks that belong to them."""
    out: list[Word] = []
    start, folded = -1, ""
    for i, c in enumerate(text):
        if c.isalnum() or (not c.isascii() and unicodedata.category(c)[0] in "LNM"):
            if start < 0:
                start, folded = i, ""
            folded += _fold(c)
        elif start >= 0:
            out.append(Word(folded, start, i))
            start = -1
    if start >= 0:
        out.append(Word(folded, start, len(text)))
    return [w for w in out if w.text]


@dataclass(frozen=True)
class Term:
    """One word as typed. "priya@example.com" is one term of three words that must follow each other."""

    raw: str
    parts: tuple[str, ...]

    def spans(self, found: list[Word]) -> list[tuple[int, int]]:
        n = len(self.parts)
        out = []
        for i in range(len(found) - n + 1):
            if found[i + n - 1].text.startswith(self.parts[-1]) and all(found[i + k].text == self.parts[k] for k in range(n - 1)):
                out.append((found[i].start, found[i + n - 1].end))
        return out


def cleaned(query: str) -> str:
    """A search as typed or pasted, without control characters (PostgreSQL refuses a NUL) and not endlessly long."""
    return " ".join("".join(" " if unicodedata.category(c)[0] == "C" else c for c in query[:MAX_QUERY]).split())


def parse(query: str) -> list[Term]:
    """The terms of a cleaned search, at most eight. Nothing in here is an operator: quotes, AND or * are only text."""
    terms = {}
    for raw in query.split():
        parts = tuple(w.text for w in words(raw))
        if parts:
            terms.setdefault(parts, Term(raw, parts))
    return list(terms.values())[:MAX_TERMS]


# ----- what a result shows --------------------------------------------------------------------------------------------

Segments = list[dict[str, Any]]  # [{"text": "Refund ", "match": False}, ...]: the page escapes and marks them itself


def _segments(text: str, spans: Iterable[tuple[int, int]]) -> Segments:
    out: Segments = []
    at = 0
    for start, end in sorted(spans):
        start = max(start, at)
        if end <= start:
            continue
        if start > at:
            out.append({"text": text[at:start], "match": False})
        out.append({"text": text[start:end], "match": True})
        at = end
    if at < len(text):
        out.append({"text": text[at:], "match": False})
    return out


def _window(text: str, spans: list[tuple[int, int]]) -> Segments:
    """About two lines of a text around its first match."""
    first = min((s for s, _ in spans), default=0)
    start = 0
    if first > SNIPPET // 3:
        start = first - SNIPPET // 3
        space = text.find(" ", start, first)
        start = space + 1 if space >= 0 else start
    end = min(len(text), start + SNIPPET)
    if end < len(text):
        space = text.rfind(" ", start + SNIPPET // 2, end)
        end = space if space >= 0 else end
    cut = [(max(s, start) - start, min(e, end) - start) for s, e in spans if s < end and e > start]
    out = _segments(text[start:end], cut)
    if start:
        out.insert(0, {"text": "… ", "match": False})
    if end < len(text):
        out.append({"text": " …", "match": False})
    return out


def shown(text: str | None) -> str:
    """A text as a result may show and match it: secrets out, on one line."""
    return " ".join(redact(text or "").split())


@dataclass
class Fields:
    """What one result can be found by. `parts` are (label, text), best first; all of it already through shown()."""

    title: str
    parts: list[tuple[str, str]]

    def match(self, terms: list[Term], *, every: bool = True) -> dict[str, Any] | None:
        """The highlighted title and snippet; None when a term is nowhere in what may be shown."""
        title_words = words(self.title)
        in_title = [t.spans(title_words) for t in terms]
        found = [(label, text, [t.spans(w) for t in terms]) for label, text in self.parts if text for w in [words(text)]]
        if every and not all(in_title[i] or any(spans[i] for _, _, spans in found) for i in range(len(terms))):
            return None

        def worth(spans: list[list[tuple[int, int]]]) -> tuple[int, int]:
            """Words the title doesn't have count first."""
            return sum(1 for i, s in enumerate(spans) if s and not in_title[i]), sum(1 for s in spans if s)

        best = max(found, key=lambda f: worth(f[2]), default=None)
        label, snippet = "", []
        if best is not None:
            label, text, spans = best
            snippet = _window(text, [x for s in spans for x in s])
        return {"title": _segments(self.title, [x for s in in_title for x in s]), "snippet": snippet, "in": label}


# ----- the search -----------------------------------------------------------------------------------------------------

@dataclass
class _Search:
    """One person's search. Every method below that builds a query narrows it with `may_open` or `scope`."""

    athena: Athena
    person: Principal
    scope: Scope
    query: str
    terms: list[Term]
    s: Any
    limit: int
    offset: int
    near: dict[str, list[str]] = field(default_factory=dict)  # see _near()

    @property
    def org(self) -> str:
        return self.athena.config.organization_id

    def may_open(self, *of: Any) -> Any:
        """Whether a case this person may open is the one meant (`of`: how to find it). Asked per matching row, so a search
        doesn't list every case first."""
        return self.scope.filter_cases(select(Case.id).where(Case.org_id == self.org, *of)).correlate_except(Case).exists()

    @cached_property
    def product_names(self) -> dict[str, str]:
        return {p.id: p.name or p.slug for p in self.s.scalars(select(Product))}

    def docs(self, term: Term, kinds: tuple[str, ...], of: Any, *, title: bool = False) -> Any:
        """A subquery: `of` (ref or parent) of the index rows of these kinds that have the term."""
        stmt = select(of).where(_D.kind.in_(kinds))
        if self.athena.db.is_sqlite:
            stmt = select(of).where((_D.kind + "").in_(kinds))  # + "": else SQLite reads every row of the kind, not the matches
            match = '"' + term.raw.replace('"', '""') + '"*'
            hits = select(literal_column("rowid")).select_from(_FTS).where(
                literal_column("search_fts").op("MATCH")(("title : " if title else "") + match))
            return stmt.where(_D.id.in_(hits))
        parts = [p for p in _PUNCTUATION.split(term.raw) if words(p)]  # a part such as "€" is no word: it would take the ":*"
        asked = func.to_tsquery(literal_column("CAST('pg_catalog.simple' AS regconfig)"),
                                " <-> ".join(f"'{p}'" for p in parts) + ":*")  # no quote or backslash is left in a part
        # The index's own expression first, also for a title: only that one is indexed.
        stmt = stmt.where(func.athena_search_vec(_D.title + literal_column("' '") + _D.body).op("@@")(asked))
        return stmt.where(func.athena_search_vec(_D.title).op("@@")(asked)) if title else stmt

    def page(self, ids: Any, load: Callable[..., Iterator[dict[str, Any] | None]], close: Iterable[Any] = ()) -> dict[str, Any]:
        """One page of a ranked list of ids. Rows whose words are only in hidden text drop out here, before the page is
        cut, so neither its length nor `more` gives them away. `close` fills up a very short list; a row that dropped out
        may be among them, as it would be for a word that is nowhere."""
        wanted = self.offset + self.limit + 1
        ids = list(ids)
        kept: list[dict[str, Any]] = []
        for at in range(0, len(ids), 25):
            kept += [hit for hit in load(ids[at:at + 25]) if hit is not None]
            if len(kept) >= wanted:
                break
        else:
            shown_ids = {hit["id"] for hit in kept}
            spare = [i for i in close if i not in shown_ids][:max(0, RELATED - len(kept))]
            kept += [hit for hit in load(spare, every=False) if hit is not None] if spare else []
        return {"results": kept[self.offset:wanted - 1], "more": len(kept) >= wanted and wanted - 1 < MAX_OFFSET}

    def ranked(self, stmt: Any, *order: Any) -> list[Any]:
        return list(self.s.scalars(stmt.order_by(*order).limit(SCAN)))

    def named(self, stmt: Any, row_id: Any) -> list[Any]:
        """The one row whose id was pasted whole, such as the kb_… of a citation; the index doesn't hold these ids."""
        return list(self.s.scalars(stmt.where(row_id == self.query.lower())))

    def if_named(self, row_id: str) -> str:
        return row_id if row_id == self.query.lower() else ""

    def in_title(self, kind: str, of: Any, row_id: Any) -> Any:
        """0 when every term is in the title, else 1: the first thing results are sorted by."""
        return case((and_(*[row_id.in_(self.docs(t, (kind,), of, title=True)) for t in self.terms]), 0), else_=1)

    def result(self, kind: str, row_id: Any, found: dict[str, Any], **more: Any) -> dict[str, Any]:
        at: datetime | None = more.pop("at", None)
        return {"type": kind, "id": str(row_id), **found, "at": at.isoformat(timespec="seconds") + "Z" if at else None, **more}

    def product(self, c: Case | None) -> str:
        return "" if c is None else self.product_names.get(c.product_id or "", c.product or "")

    # ----- each type --------------------------------------------------------------------------------------------------

    def case(self) -> dict[str, Any]:
        this = aliased(Case)  # may_open() asks about `cases` itself

        def has(t: Term) -> Any:
            """Two lists put together, not "or": each comes from an index."""
            theirs = select(Case.id).where(Case.customer_id.in_(self.docs(t, ("customer",), _D.ref)))
            return this.id.in_(union(self.docs(t, ("case", "note"), _D.parent), theirs))

        number = self.query.lstrip("#")
        customer = and_(*[this.customer_id.in_(self.docs(t, ("customer",), _D.ref)) for t in self.terms])
        ids = self.ranked(select(this.id).where(self.may_open(Case.id == this.id), *[has(t) for t in self.terms]),
                          case((or_(this.id == number.lower(), this.external_number == number), 0), else_=1),
                          self.in_title("case", _D.parent, this.id), case((customer, 0), else_=1),
                          this.last_activity_at.desc(), this.id)

        def load(some: list[str]) -> Iterator[dict[str, Any] | None]:
            rows = {c.id: (c, cus) for c, cus in self.s.execute(
                select(Case, Customer).outerjoin(Customer, Customer.id == Case.customer_id).where(Case.id.in_(some)))}
            notes: dict[str, dict[str, str]] = {}
            for t in self.terms:  # for each case and word by itself, so a busy case or a common word can't crowd out another
                newest = func.row_number().over(partition_by=Message.case_id, order_by=(Message.created_at.desc(), Message.id))
                hits = select(Message.id, Message.case_id, Message.body, newest.label("n")).where(
                    Message.case_id.in_(some), Message.direction == "internal", Message.id.in_(self.docs(t, ("note",), _D.ref))).subquery()
                for message_id, case_id, body in self.s.execute(
                        select(hits.c.id, hits.c.case_id, hits.c.body).where(hits.c.n <= NOTES).order_by(hits.c.n)):
                    notes.setdefault(case_id, {})[str(message_id)] = body
            for c, cus in (rows[i] for i in some if i in rows):
                who = shown(" · ".join(x for x in (cus.name, cus.email) if x)) if cus is not None else ""
                found = Fields(shown(c.title) or "Untitled case", [
                    ("Summary", shown(c.summary)), ("Customer", who), ("Root cause", shown(c.root_cause)), ("Fix", shown(c.resolution)),
                    ("Ticket", f"#{c.external_number}" if c.external_number else ""), ("Case", c.id),
                    *(("Note", shown(redact(body)[:MAX_NOTE])) for body in notes.get(c.id, {}).values()),
                ]).match(self.terms)
                yield found and self.result("case", c.id, found, url=f"/cases/{quote(c.id)}", status=c.status, product=self.product(c),
                                            who=who, at=c.last_activity_at)

        return self.page(ids, load)

    def draft(self) -> dict[str, Any]:
        # A draft without a case names no product, so there is nothing to check it against: only people who see every
        # product find those (the Approvals page lets everyone see them).
        mine = self.may_open(Case.id == Draft.case_id)
        if self.scope.everything:
            mine = or_(mine, Draft.case_id.is_(None))
        waiting = select(Draft.id).where(Draft.status == "pending", mine)
        ids = self.named(waiting, Draft.id) or self.ranked(
            waiting.where(*[Draft.id.in_(self.docs(t, ("draft",), _D.ref)) for t in self.terms]), self.in_title("draft", _D.ref, Draft.id),
            Draft.created_at.desc(), Draft.id)

        def load(some: list[str]) -> Iterator[dict[str, Any] | None]:
            rows = {d.id: (d, c) for d, c in self.s.execute(
                select(Draft, Case).outerjoin(Case, Case.id == Draft.case_id).where(Draft.id.in_(some)))}
            for d, c in (rows[i] for i in some if i in rows):
                kind = d.kind.replace("_", " ").capitalize()
                found = Fields(shown(d.subject) or shown(c.title if c is not None else "") or f"{kind} draft", [
                    ("", shown(d.body)), ("To", shown(d.destination)), ("Draft", self.if_named(d.id))]).match(self.terms)
                yield found and self.result("draft", d.id, found, url=f"/drafts/{quote(d.id)}", status="waiting for approval",
                                            product=self.product(c), who=kind, at=d.created_at)

        return self.page(ids, load)

    def knowledge_allowed(self) -> Any:
        """The entries this person may read: their products', and one about a single customer only when they can open a
        case of that customer. Entries with no product yet: only people who see every product (Knowledge → Unassigned)."""
        mine = product_clause(products=self.scope.knowledge_products())
        if self.scope.everything and sees_all(self.person):
            mine = or_(mine, Knowledge.product_id.is_(None))
        elif not self.scope.everything:
            mine = and_(mine, or_(Knowledge.customer_id.is_(None), self.may_open(Case.customer_id == Knowledge.customer_id)))
        return and_(Knowledge.org_id == self.org, Knowledge.status.not_in(UNSEARCHABLE), mine)

    def knowledge(self) -> dict[str, Any]:
        entries = select(Knowledge.id).where(self.knowledge_allowed())
        matching = [Knowledge.id.in_(self.docs(t, ("knowledge",), _D.ref)) for t in self.terms]
        ids = self.named(entries, Knowledge.id) or self.ranked(
            entries.where(*matching), self.in_title("knowledge", _D.ref, Knowledge.id),
            case((Knowledge.status == "verified", 0), else_=1), Knowledge.updated_at.desc(), Knowledge.id)
        ranked = list(dict.fromkeys(i for found in self.near.values() for i in found))
        near = set(self.s.scalars(entries.where(Knowledge.id.in_(ranked)))) if ranked else set()
        close = [i for i in ranked if i in near]
        if self.athena.hybrid.enabled:
            exact = set(ids)
            ids = [i for i in rrf([ids, close]) if i in exact]
        elif close:
            close = self.sharing(close)

        def load(some: list[str], every: bool = True) -> Iterator[dict[str, Any] | None]:
            rows = {k.id: k for k in self.s.scalars(select(Knowledge).where(Knowledge.id.in_(some)))}
            for k in (rows[i] for i in some if i in rows):
                found = Fields(shown(k.title) or "Untitled", [
                    ("", shown(shown_body(k.body))), ("Entry", self.if_named(k.id))]).match(self.terms, every=every)
                yield found and self.result("knowledge", k.id, found, url=f"/knowledge?entry={quote(k.id)}#e-{quote(k.id)}",
                                            status=k.status, product=self.product_names.get(k.product_id or "", "") or "No product",
                                            who="Internal" if k.visibility == "internal" else "",
                                            related=not every, at=k.updated_at)

        return self.page(ids, load, close)

    def sharing(self, ids: list[str]) -> list[str]:
        """Entries by how many words of the search they show, in any form ("refunds" for "refund"). The knowledge search
        that found them also reads what is redacted here, so its order doesn't count, and an entry it found by a word is
        only kept when it shows that word."""
        asked = question_terms(self.query)
        ranked = []
        for k in self.s.scalars(select(Knowledge).where(Knowledge.id.in_(ids))):
            title = asked & question_terms(shown(k.title))
            both = title | asked & question_terms(shown(shown_body(k.body)))
            if any(k.id in found and question_terms(word) & both for word, found in self.near.items()):
                ranked.append((-len(both), -len(title), k.status != "verified", k.id))
        return [r[-1] for r in sorted(ranked)]

    def incident(self) -> dict[str, Any]:
        # An incident names no product and its title can name another team's customer or server, so only people who see
        # every product find one. No linked-case count: the incident's page lists the cases, in the person's scope.
        allowed = Incident.org_id == self.org if self.scope.everything else false()
        ids = self.ranked(select(Incident.id).where(allowed, *[
            Incident.id.in_(self.docs(t, ("incident", "resource"), _D.parent)) for t in self.terms]),
            case((Incident.id == self.query.lower(), 0), else_=1), case((Incident.status == "resolved", 1), else_=0),
            self.in_title("incident", _D.parent, Incident.id), Incident.last_seen.desc(), Incident.id)

        def load(some: list[str]) -> Iterator[dict[str, Any] | None]:
            rows = {i.id: i for i in self.s.scalars(select(Incident).where(Incident.id.in_(some)))}
            resources: dict[str, list[str]] = {}
            for incident_id, resource in self.s.execute(select(IncidentResource.incident_id, IncidentResource.resource)
                                                        .where(IncidentResource.incident_id.in_(some)).order_by(IncidentResource.id)):
                resources.setdefault(incident_id, []).append(resource)
            for i in (rows[x] for x in some if x in rows):
                found = Fields(shown(i.title) or "Incident", [("Affects", shown(" · ".join(resources.get(i.id, [])))), ("Incident", i.id)]
                               ).match(self.terms)
                yield found and self.result("incident", i.id, found, url=f"/incidents/{quote(i.id)}", status=i.status, product="",
                                            who=i.severity.upper().replace("SEV", "Sev "), at=i.last_seen)

        return self.page(ids, load)

    def issue(self) -> dict[str, Any]:
        ids = self.ranked(select(DevIssue.id).where(self.may_open(Case.id == DevIssue.case_id), *[
            DevIssue.id.in_(self.docs(t, ("issue",), _D.ref)) for t in self.terms]),
            self.in_title("issue", _D.ref, DevIssue.id), DevIssue.updated_at.desc(), DevIssue.id)

        def load(some: list[str]) -> Iterator[dict[str, Any] | None]:
            rows = {i.id: (i, c) for i, c in self.s.execute(select(DevIssue, Case).join(Case, Case.id == DevIssue.case_id)
                                                            .where(DevIssue.id.in_(some)))}
            for i, c in (rows[x] for x in some if x in rows):
                found = Fields(shown(i.title) or shown(i.url) or "Engineering issue", [("", shown(i.url))]).match(self.terms)
                yield found and self.result("issue", i.id, found, url=f"/cases/{quote(c.id)}", status=i.state, product=self.product(c),
                                            who=f"On case: {shown(c.title)[:80]}" if c.title else "", at=i.updated_at)

        return self.page(ids, load)


def _run(athena: Athena, person: Principal, scope: Scope, query: str, terms: list[Term], types: list[str], limit: int,
         offset: int, near: dict[str, list[str]]) -> list[dict[str, Any]]:
    with athena.db.session() as s:
        find = _Search(athena, person, scope, query, terms, s, limit, offset, near)
        return [{"type": t, "label": TYPES[t], **getattr(find, t)()} for t in types]


async def _near(athena: Athena, scope: Scope, query: str, terms: list[Term]) -> dict[str, list[str]]:
    """Ids the existing knowledge search ranks, best first, under the word that found them: by meaning where hybrid search is on, else by word stems
    ("refunds failing" finds "refund failed"). On PostgreSQL without hybrid search that one reads every entry, so not there.
    An extra: when it fails, the exact matches still come."""
    products = scope.knowledge_products()
    if len(query) < 3:
        return {}
    try:
        if athena.hybrid.enabled:
            if len(terms) < 2:  # one word is a lookup; don't ask the embeddings endpoint about every half-typed one
                return {}
            return {"": await asyncio.wait_for(athena.hybrid.by_meaning(query, products=products, limit=PAGE * 2), HYBRID_SECONDS)}
        if not athena.db.is_sqlite:
            return {}
        # Each word by itself: in one list, a guessed secret would lift its entry past the limit, and so be confirmed.
        return await asyncio.to_thread(lambda: {word: [h["id"] for h in athena.knowledge.search(
            word, products=products, include_proposed=True, limit=CLOSE)] for word in fts_terms(query)[:MAX_TERMS]})
    except Exception as e:  # only the kind of error: its text can hold the words
        log.warning("no close matches: %s", type(e).__name__)
        return {}


async def search(athena: Athena, person: Principal, query: str, *, type: str | None = None, limit: int = PAGE,
                 offset: int = 0) -> dict[str, Any]:
    """What `person` may open that has every word of `query`, by type: {"groups": [{type, label, results, more}]}.
    With `type`, that type only (the page's "Show more", with `offset`)."""
    if type is not None and type not in TYPES:
        raise BadSearch(f"type is one of: {', '.join(TYPES)}")
    query = cleaned(query)
    terms = parse(query)
    if sum(len(p) for t in terms for p in t.parts) < 2:
        return {"groups": [], "short": True}
    limit, offset = max(1, min(limit, MAX_PAGE)), max(0, min(offset, MAX_OFFSET))
    scope = scope_for(person)
    types = [type] if type else list(TYPES)
    near = await _near(athena, scope, query, terms) if "knowledge" in types else {}
    groups = await asyncio.to_thread(_run, athena, person, scope, query, terms, types, limit, offset, near)
    groups = [g for g in groups if g["results"]]
    groups.sort(key=lambda g: all(r.get("related") for r in g["results"]))  # only close matches: below every exact one
    return {"groups": groups, "short": False}

