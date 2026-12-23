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
from dataclasses import dataclass
from typing import Any

from sqlalchemy import column, false, func, or_, select, table, text

from .db import Case, Database, Knowledge, Message, Product, now
from .db_everyday import KnowledgeVersion
from .product_voice import approved_wording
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


def _text_grams(body: str, shared: set[str]) -> set[str]:
    """Every run of words in a text the draft may repeat (a public entry, an earlier reply, approved wording): each
    stretch between its links, and its words with the links the draft shares skipped, as the draft's are read."""
    pieces = _pieces(body)
    out: set[str] = set()
    for run in (*_entry_runs(pieces), _draft_words(pieces, shared)):
        out |= _grams(run)
    return out


# A list of labels (issue #179). A reply that names the fields of a settings form in the order the panel shows them
# repeats any internal note that lists them the same way, yet quotes nothing: they are words the customer sees on their
# own screen. A matched run is let through only when it is such a list in the reply and in the internal entry alike,
# and only for a reply a person approves: auto-send never uses this exception (autosend.evaluate, lists=False).
# - In the reply, the run is on one line and each gap in it is spaces (inside an item) or one comma (between items).
# - In the entry, each gap is spaces, or exactly one separator: a comma, a semicolon, a pipe, or a line break followed
#   by a bullet ("- ", "* ", "+ ", "\u2022 "). A bare line break, sentence punctuation or a table row boundary
#   means it is not a list. The entry splits at least where the reply splits.
# - Items are whole: the first and last are measured past the run's ends, and no item on either side is longer than
#   LIST_ITEM_WORDS words ("and"/"or" may open an item).
# - No item holds a word of _NOT_A_LABEL.
LIST_ITEM_WORDS = 3
_LIST_JOINERS = frozenset(("and", "or"))
# A second line of defence, not the rule (the shapes above are): articles, pronouns, auxiliaries and negations make
# a clause ("we restarted it", "do not tell"), not a label on a form, so an item that holds one is never a label.
_NOT_A_LABEL = frozenset((
    "a an the it its this that these those i me my mine we us our ours you your yours he him his she her hers they "
    "them their theirs who whom whose which what is are was were be been being am has have had do does did will "
    "would can could should shall must not never because until unless").split())
_IN_ITEM = re.compile(r"[ \t]+")
_DRAFT_SEPARATOR = re.compile(r"[ \t]*,[ \t]*")
_ENTRY_SEPARATOR = re.compile(r"[ \t]*[,;|][ \t]*|[ \t]*\r?\n[ \t]*[-*+\u2022][ \t]+")


class _Words:
    """A text's words, lower-cased, what stands between each word and the next, and where each run of words starts."""

    def __init__(self, text_: str) -> None:
        found = list(_WORD.finditer(text_))
        self.words = [m.group().lower() for m in found]
        self.gaps = [text_[a.end():b.start()] for a, b in zip(found, found[1:], strict=False)]
        self.at: dict[str, list[int]] = {}
        n = INTERNAL_QUOTE_WORDS
        for i in range(len(self.words) - n + 1):
            self.at.setdefault(" ".join(self.words[i:i + n]), []).append(i)


def _label(item: list[str]) -> bool:
    words = item[1:] if len(item) > 1 and item[0] in _LIST_JOINERS else item
    return 0 < len(words) <= LIST_ITEM_WORDS and not _NOT_A_LABEL.intersection(item)


def _list_cuts(text_: _Words, start: int, separator: re.Pattern[str]) -> frozenset[int] | None:
    """Where the run of words at `start` splits into items (the offsets of the gaps that split it), when the run is
    a list of short labels with its first and last items read whole; None when it isn't."""
    n, gaps, words = INTERNAL_QUOTE_WORDS, text_.gaps, text_.words
    cuts = set()
    for k in range(n - 1):
        if separator.fullmatch(gaps[start + k]):
            cuts.add(k)
        elif not _IN_ITEM.fullmatch(gaps[start + k]):
            return None
    if not cuts:
        return None
    # The run may start or end inside an item: read past its ends while the words stay in one item, at most one word
    # more than an item may have, so prose around a short list can't hide in its first or last item.
    first, last = start, start + n - 1
    while first > max(0, start - LIST_ITEM_WORDS - 1) and _IN_ITEM.fullmatch(gaps[first - 1]):
        first -= 1
    while last < min(len(words) - 1, start + n + LIST_ITEM_WORDS) and _IN_ITEM.fullmatch(gaps[last]):
        last += 1
    items: list[list[str]] = [[]]
    for k, word in enumerate(words[first:last + 1], start=first - start):
        items[-1].append(word)
        if k in cuts:
            items.append([])
    return frozenset(cuts) if all(_label(item) for item in items) else None


def _draft_cuts(draft: _Words, gram: str) -> frozenset[int] | None:
    """Every place the draft splits a matched run into list items, taken together; None unless every place the draft
    has the run is a list of short labels."""
    union: set[int] = set()
    for start in draft.at.get(gram) or ():
        cuts = _list_cuts(draft, start, _DRAFT_SEPARATOR)
        if cuts is None:
            return None
        union |= cuts
    return frozenset(union) or None


def _entry_lists(entry: _Words, gram: str, draft_cuts: frozenset[int]) -> bool:
    """Whether the internal entry has the run as a list at every place it has it, split at least where the draft
    splits it. One pass over the entry's places: the draft's places were folded into `draft_cuts`."""
    places = entry.at.get(gram)
    if not places:
        return False  # the run crosses a link in the entry: read it as a quote
    for start in places:
        cuts = _list_cuts(entry, start, _ENTRY_SEPARATOR)
        if cuts is None or not draft_cuts <= cuts:
            return False
    return True


def _words_of(grams: set[str], words: list[str]) -> str:
    """The draft's words that the matched runs cover, as the stretches they make in the draft (at most two)."""
    n = INTERNAL_QUOTE_WORDS
    covered = [False] * len(words)
    for i in range(len(words) - n + 1):
        if " ".join(words[i:i + n]) in grams:
            covered[i:i + n] = [True] * n
    stretches: list[str] = []
    i = 0
    while i < len(words):
        if covered[i]:
            j = i
            while j < len(words) and covered[j]:
                j += 1
            stretches.append(" ".join(words[i:j]))
            i = j
        else:
            i += 1
    if not stretches:  # every run went through a link the draft shares: show one run as it matched
        return sorted(grams)[0]
    shown = " … ".join(f"\u201c{x[:300]}\u201d" for x in stretches[:2])
    return shown + (f" and {len(stretches) - 2} more" if len(stretches) > 2 else "")


@dataclass(frozen=True)
class InternalQuote:
    """An internal entry a customer-facing text repeats, and the repeated words as the text has them."""

    entry: Knowledge
    words: str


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


# ----- questions and answers (sprint task L, #107) ------------------------------------------------------------------------
# An entry learned from a case holds a question and its answer in its body (qa_body). The question is kept on one line, so
# a customer's own words can never open the answer part.
_Q, _A, _NOTE = "Question:\n", "\n\nAnswer:\n", "\n\nNote for the reviewer:\n"
# How alike a message and an entry's question must be (question_score, 0 to 1) before the entry counts as its answer.
# High on purpose: a miss costs one Brain run, a wrong match costs a reviewer's trust.
MATCH = 0.75
MIN_SHARED = 2  # and at least this many telling words in common
MAX_ANSWER = 8000  # a longer entry is a document to read, not an answer to adapt
_FILLER = frozenset("""
about all also am any anyone been being best cheers did dear email everyone good greetings had has have having help here im
ive just know like make morning afternoon evening name need one phone regards some team tell there trying up us use using
very want wanted wants way
""".split()) | _STOPWORDS - {"not"}
_NEGATIVE = frozenset({"not", "no", "never", "without", "none"})
_OPPOSITES = (("enable", "disable"), ("add", "remove"), ("add", "delete"), ("create", "delete"), ("install", "uninstall"),
              ("activate", "deactivate"), ("connect", "disconnect"), ("start", "stop"), ("upgrade", "downgrade"), ("import", "export"),
              ("subscribe", "unsubscribe"), ("lock", "unlock"), ("allow", "block"), ("increase", "decrease"), ("public", "private"),
              ("before", "after"), ("backup", "restore"))


def qa_body(question: str, answer: str, note: str = "") -> str:
    """The body of an entry that answers one question. `note` is for the person who verifies it; it is never used."""
    body = _Q + " ".join(question.split()) + _A + answer.strip()
    return body + (_NOTE + note.strip() if note.strip() else "")


def qa_parts(body: str) -> tuple[str, str] | None:
    """(question, answer) of an entry made with qa_body, without the reviewer's note, or None for any other entry."""
    if not body.startswith(_Q) or _A not in body:
        return None
    question, _, rest = body[len(_Q):].partition(_A)
    answer, noted, _ = rest.rpartition(_NOTE)
    return question.strip(), (answer if noted else rest).strip()


def shown_body(body: str) -> str:
    """An entry's body as anything that reads, quotes or searches it sees it: without the note for the reviewer, which
    may hold internal evidence or the sentence a correction replaced."""
    parts = qa_parts(body)
    return qa_body(*parts) if parts else body


def _stem(word: str) -> str:
    """Enough of a stem to match "domains" with "domain" and "failed" with "failing". English only."""
    if not word.isascii() or not word.isalpha() or len(word) < 4:
        return word
    for end in ("ing", "ed"):
        if word.endswith(end) and len(word) - len(end) >= 3:
            word = word[:-len(end)]
            break
    else:
        if word.endswith("s") and not word.endswith("ss"):
            word = word[:-1]
    return word[:-1] if word.endswith("e") and len(word) > 3 else word


_OPPOSITE_STEMS = tuple((_stem(a), _stem(b)) for a, b in _OPPOSITES)


def question_terms(text_: str) -> set[str]:
    """The telling words of a question, stemmed: no greetings, no filler, no [name] or [email] marks."""
    text_ = re.sub(r"\[[^\]\n]{1,40}\]", " ", text_.lower())
    text_ = re.sub(r"n['’]t\b", " not", text_.replace("cannot", "can not"))
    chars = "".join(c if unicodedata.category(c)[0] in "LNM" else " " for c in text_)
    return {_stem(w) for w in chars.split() if (len(w) >= 2 or w.isdigit()) and w not in _FILLER}


def says_otherwise(before: str, after: str) -> bool:
    """Whether an edit changed what a text says, not only how: telling words were replaced by others, or a "not" came or
    went. Added or cut sentences alone are length."""
    a, b = question_terms(before), question_terms(after)
    return bool((a - b) and (b - a)) or bool(a & _NEGATIVE) != bool(b & _NEGATIVE)


def question_score(asked: str, known: str) -> float:
    """How much two questions ask the same thing, 0 to 1: the share of their telling words they have in common. 0 when
    one says the opposite of the other (add and remove, works and does not work) or they name different numbers (a
    version, an error code)."""
    a, b = question_terms(asked), question_terms(known)
    if len(a & b) < MIN_SHARED or bool(a & _NEGATIVE) != bool(b & _NEGATIVE):
        return 0.0
    if {w for w in a if any(c.isdigit() for c in w)} != {w for w in b if any(c.isdigit() for c in w)}:
        return 0.0
    for x, y in _OPPOSITE_STEMS:
        if (x in a - b and y in b - a) or (y in a - b and x in b - a):
            return 0.0
    return len(a & b) / len(a | b)


def best_verified_answer(athena: Any, text: str, *, product: str | None = None, products: Collection[str] | None = None,
                         customer_id: str | None = None, audience: str = "customer") -> dict[str, Any] | None:
    """The verified knowledge entry that answers `text`, or None. The entry as search() returns it, plus `question`,
    `answer` (the whole text) and `score`.

    Only entries a person or an official source verified count: a proposal, or an entry waiting for another look, is
    never returned. `product` (an id, slug or name) keeps to that product's entries. Without one, `products` (ids: what
    the asker may see) is searched, and entries of two products that both match answer nothing. With neither, there is
    an answer only while there is a single product. `customer_id`: that customer's own entries count too; without it no
    customer's do. audience="team" also returns internal entries, which are never for a customer."""
    known = athena.products.all()
    if product:
        found = athena.products.get(product) or athena.products.resolve(product)
        ids = {found.id} if found is not None else set()
    elif products is not None:
        ids = {p.id for p in known} & set(products)
    else:
        ids = {known[0].id} if len(known) == 1 else set()
    if not ids or not text.strip():
        return None
    where = [Knowledge.org_id == athena.config.organization_id, Knowledge.status == "verified", product_clause(products=ids)]
    if customer_id:
        where.append(or_(Knowledge.customer_id.is_(None), Knowledge.customer_id == customer_id))
    else:
        where.append(Knowledge.customer_id.is_(None))
    if audience != "team":
        where.append(or_(Knowledge.visibility.is_(None), Knowledge.visibility != "internal"))
    head = func.substr(Knowledge.body, 1, 5000)  # enough for the question; whole documents stay in the database
    with athena.db.session() as s:
        hits: list[tuple[float, Any, str]] = []
        for entry_id, title, start, product_id, updated in s.execute(
                select(Knowledge.id, Knowledge.title, head, Knowledge.product_id, Knowledge.updated_at)
                .where(*where, func.length(Knowledge.body) <= MAX_ANSWER)):
            question = start[len(_Q):].partition(_A)[0] if start.startswith(_Q) else title
            score = question_score(text, question)
            if score >= MATCH:
                hits.append((score, updated, f"{entry_id} {product_id}"))
        if not hits or len({ref.split()[1] for _, _, ref in hits}) > 1:
            return None  # nothing, or two products answer it and nobody said which one it is about
        score, _, ref = max(hits)
        entry = s.get(Knowledge, ref.split()[0])
        if entry is None or entry.status != "verified":
            return None
        question, answer = qa_parts(entry.body) or (entry.title, entry.body.strip())
        if not answer:
            return None
        return {**_as_citation(entry, product_names(s, [entry])), "question": question, "answer": answer, "score": round(score, 3)}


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

    def internal_quote(self, text_: str, case_id: str | None = None, *, lists: bool = True) -> Knowledge | None:
        """The internal entry a customer-facing text repeats word for word, if any (internal_match)."""
        found = self.internal_match(text_, case_id, lists=lists)
        return found.entry if found is not None else None

    def internal_match(self, text_: str, case_id: str | None = None, *, lists: bool = True) -> InternalQuote | None:
        """The internal entry a customer-facing text repeats word for word (INTERNAL_QUOTE_WORDS in a row), with the
        repeated words, or None. A matched run of words doesn't count when:
        - it is a link the entry also has: linking the same public doc as a ticket note is not quoting it (#88);
        - a verified public entry of the entry's product has it too: an internal proposal that repeats our public docs
          must not stop every reply that says the same;
        - (with `case_id`) it lies inside a ``` code block of the reply rules of the case's product: wording the team
          approved for customers (#177). Another product's rules exempt nothing;
        - (with `case_id`) an earlier reply stored on the case already sent it to this customer (#179). Only replies
          whose text Athena has count; the helpdesk isn't asked;
        - (with `lists`, for a reply a person approves) it is only a list of short labels, such as the field names of a
          settings form, in the text and in the entry alike (#179; see LIST_ITEM_WORDS). Auto-send passes lists=False.
        Each exception covers only the runs it matches: the rest of the text is still checked."""
        pieces = _pieces(text_)
        links = {value for kind, value in pieces if kind == "u"}
        everything = _grams(_draft_words(pieces, set()))  # no shared link: every link read as words
        if not everything:
            return None  # fewer words than a run, even with every link read as words
        draft_words: _Words | None = None
        draft_lists: dict[str, frozenset[int] | None] = {}  # each matched run's list shape in the draft, read once
        with self.db.session() as s:
            public: dict[tuple[str | None, frozenset[str]], set[str]] = {}
            on_case: dict[frozenset[str], set[str]] = {}
            stmt = select(Knowledge).where(Knowledge.org_id == self.org_id, Knowledge.visibility == "internal",
                                           Knowledge.status.in_(("verified", "proposed", "needs_review")))
            for entry in s.scalars(stmt):
                learned = qa_parts(entry.body)  # its question is a customer's words: repeating those quotes nothing of ours
                entry_pieces = _pieces(learned[1] if learned else entry.body)
                shared = links & {value for kind, value in entry_pieces if kind == "u"}
                grams = _grams(_draft_words(pieces, shared)) if shared else everything
                quoted = {g for run in _entry_runs(entry_pieces) for g in _grams(run) if g in grams}
                if not quoted:
                    continue
                # Everything below is read only once a reply matched an internal entry, and once per set of shared links.
                key = frozenset(shared)
                if (entry.product_id, key) not in public:
                    public[(entry.product_id, key)] = self._public_grams(s, entry.product_id, shared)
                quoted -= public[(entry.product_id, key)]
                if quoted and case_id:
                    if key not in on_case:
                        on_case[key] = self._case_grams(s, case_id, shared)
                    quoted -= on_case[key]
                if quoted and lists:  # only now is the entry read as a list: once per matched entry, not once per entry
                    draft_words = draft_words or _Words(text_)
                    for g in quoted - draft_lists.keys():
                        draft_lists[g] = _draft_cuts(draft_words, g)
                    entry_words = _Words(learned[1] if learned else entry.body)
                    quoted = {g for g in quoted if not ((cuts := draft_lists[g]) and _entry_lists(entry_words, g, cuts))}
                if quoted:
                    return InternalQuote(entry=entry, words=_words_of(quoted, _draft_words(pieces, shared)))
        return None

    def _public_grams(self, s: Any, product_id: str | None, shared: set[str]) -> set[str]:
        """Every run of words in the product's verified public entries. Read only once a reply matched an internal one."""
        out: set[str] = set()
        for body in s.scalars(select(Knowledge.body).where(
                Knowledge.org_id == self.org_id, Knowledge.product_id == product_id, Knowledge.status == "verified",
                Knowledge.customer_id.is_(None), or_(Knowledge.visibility.is_(None), Knowledge.visibility != "internal"))):
            said = qa_parts(body)
            out |= _text_grams(said[1] if said else body, shared)
        return out

    def _case_grams(self, s: Any, case_id: str, shared: set[str]) -> set[str]:
        """Runs of words a draft on this case may repeat: the approved wording in its product's reply rules, and the
        replies already sent on it whose text Athena has."""
        case = s.get(Case, case_id)
        if case is None or case.org_id != self.org_id:
            return set()
        out: set[str] = set()
        product = s.get(Product, case.product_id) if case.product_id else None
        if product is not None:
            for wording in approved_wording(product.reply_rules):
                out |= _text_grams(wording, shared)
        for body in s.scalars(select(Message.body).where(Message.case_id == case_id, Message.direction == "outbound")):
            if body:
                out |= _text_grams(body, shared)
        return out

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
                {"k": entry.id, "t": entry.title, "b": shown_body(entry.body)},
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
                "excerpt": shown_body(k.body)[:1500]}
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
        "excerpt": shown_body(k.body)[:1500],
    }
