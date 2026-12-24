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

import html
import re
import unicodedata
from collections.abc import Collection
from dataclasses import dataclass, field, replace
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


# How a text is read (see _BARE_TAG).
AS_WRITTEN, AS_HTML_SHOWS_IT, AS_TEXT_SHOWS_IT = 0, 1, 2


def _pieces(text_: str, plain: int = AS_WRITTEN) -> list[tuple[str, str]]:
    """A text as ("w", word) and ("u", link) pieces in order. A link is lower-cased without its trailing slash.
    `plain`: which reading (AS_WRITTEN, AS_HTML_SHOWS_IT, AS_TEXT_SHOWS_IT; see _plain)."""
    out: list[tuple[str, str]] = []
    for token in _plain(text_, plain).split():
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


def _text_grams(body: str, shared: set[str], plain: int = AS_WRITTEN) -> set[str]:
    """Every run of words in a text the draft may repeat (a public entry, an earlier reply, approved wording): each
    stretch between its links, and its words with the links the draft shares skipped, as the draft's are read."""
    pieces = _pieces(body, plain)
    out: set[str] = set()
    for run in (*_entry_runs(pieces), _draft_words(pieces, shared)):
        out |= _grams(run)
    return out


# A list of labels (issue #179). A reply that names the fields of a settings form in the order the panel shows them
# repeats any internal note that lists them the same way, yet quotes nothing: they are words the customer sees on their
# own screen. Whether such a run of words is a list is decided on the internal entry's side only, from the run of words
# the reply and the entry have in common, taken as far as it goes both ways (the maximal run). The run is let through
# when every word of it lies inside one list of the entry; what the reply puts around or between the labels (its own
# words, a colon, backticks, bold, bullets, "and") is the reply's own text and doesn't matter.
# - In the entry a list is a stretch whose gaps are spaces (inside an item) or exactly one separator: a comma, a
#   semicolon, a pipe, or a line break followed by a bullet ("- ", "* ", "+ ", "\u2022 ", indented or not). Anything else
#   (sentence punctuation, a bare line break, a table row boundary) ends the stretch.
# - Its items are labels: at most LIST_ITEM_WORDS words ("and"/"or" may open one), none of them a word of _NOT_A_LABEL
#   or _SECRET_WORDS, and no digit. The first and last items may follow or run into prose with no punctuation between
#   ("The form has memory limit, ..."): only the label words next to the list count as the item, so a run that reaches
#   one word further is into the entry's prose and is refused. After the last separator, one "and"/"or" may add one
#   more item ("a, b and c"); a second one ends the list ("a, b and c and d": "and d" is prose), so a single comma
#   can't make a chain of short clauses a list. A list has at most LIST_MAX_ITEMS items.
# - The exception is off by default (KnowledgeStore.check, a_person_reads=False) and only with
#   features.internal_quote_lists does a caller turn it on (reply_check): a reply that passes only through it always
#   waits for a person, who sees "Repeats a list from an internal note" on the draft. Auto-send never uses it.
LIST_ITEM_WORDS = 3
# At most this many items in one list of the entry: a longer one is read as the entry's prose.
LIST_MAX_ITEMS = 12
# The labels a person is shown for one entry (ListedFrom): if the run can't be shown in full, it isn't a list.
LIST_SHOWN_LABELS, LIST_LABEL_CHARS = 20, 80
_LIST_JOINERS = frozenset(("and", "or"))
# A second line of defence, not the rule (the shapes above are): articles, pronouns, auxiliaries and negations make
# a clause ("we restarted it", "do not tell"), not a label on a form, so an item that holds one is never a label.
_NOT_A_LABEL = frozenset((
    "a an the it its this that these those i me my mine we us our ours you your yours he him his she her hers they "
    "them their theirs who whom whose which what is are was were be been being am has have had do does did will "
    "would can could should shall must not never because until unless").split())
# Words that make an item a credential, not a label, matched as whole words; a digit anywhere in an item does the same.
# Underscores stay: setting names such as upload_max_filesize are what the exception is for. Each part of such a name
# is checked too, so db_password, api_key or client_secret is a credential (round 7).
_SECRET_WORDS = frozenset((
    "password passwords passwd passwds pass passphrase passphrases passcode passcodes pwd pwds pin pins token tokens secret "
    "secrets key keys login logins credential credentials auth bearer otp otps").split())
# A part of a camelCase name counts only when it can't be part of an ordinary name: PassThrough and HotKeys are labels.
# apiKey is caught by its ending below, and an underscored name (hot_keys) is read as before, part by part.
_SECRET_NAME_PARTS = _SECRET_WORDS - {"pass", "pin", "pins", "key", "keys", "login", "logins", "auth"}
# A name run together ends in one (PGPASSWORD, AWSSECRET, dbpasswords). Short words such as key or pass aren't checked
# this way: too many ordinary words end in them (monkey, compass, bypass).
_SECRET_ENDINGS = ("password", "passwords", "passwd", "passwds", "passphrase", "passphrases", "passcode", "passcodes",
                   "secret", "secrets", "token", "tokens", "apikey", "apikeys", "credential", "credentials")
# Where a camelCase setting name splits into words (dbPassword, OAuthToken).
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_IN_ITEM = re.compile(r"[ \t]+")
_ENTRY_SEPARATOR = re.compile(r"[ \t]*[,;|][ \t]*|[ \t]*\r?\n[ \t]*[-*+\u2022][ \t]+")
# How a text is read. Every text is first read exactly as written (AS_WRITTEN: each tag's name and each entity's name
# a word), as the guard always has. With features.internal_quote_lists it is also read the two ways a customer can see
# it, and a reply is refused when any reading finds a quote; each reading's exceptions only ever turn its own refusal
# into a pass, so the extra readings can only add refusals. The entry, public entries and earlier replies are read the
# same way as the draft in each reading.
# - AS_HTML_SHOWS_IT: bare HTML tags (<b>, </code>, <li>, <br/>, <finance>) are spaces, as a mail client shows nothing
#   for them; then entities are decoded (&nbsp;, &#160;, &lt;); then every unicode space is a space and format
#   characters (zero-width spaces, soft hyphens, bidi marks: category Cf) are deleted, so a word split by one is one
#   word. A tag with attributes stays text. Decoding comes after the tags go, as a mail client shows "&lt;finance&gt;"
#   as the word in brackets.
# - AS_TEXT_SHOWS_IT: tags and entities as written, unicode spaces and format characters as above: what a plain-text
#   channel shows. It catches words wrapped in brackets next to a zero-width character elsewhere.
_BARE_TAG = re.compile(r"</?[A-Za-z][A-Za-z0-9]{0,9}[ \t]*/?>")
# A numeric character reference as html.unescape reads it. One with more digits than any character has (after its
# leading zeros) is left as written: no browser shows it as a character either, and html.unescape would raise on one of
# thousands of digits (Python's limit on converting long numbers), failing every reply checked against that note.
_NUMERIC_REF = re.compile(r"&#(?:([xX])([0-9a-fA-F]+)|([0-9]+))")


def _numeric_ref(m: re.Match[str]) -> str:
    digits = (m.group(2) if m.group(1) else m.group(3)).lstrip("0")
    if len(digits) > (6 if m.group(1) else 7):  # U+10FFFF is 6 hex or 7 decimal digits: anything longer is no character
        return "&amp;" + m.group(0)[1:]
    return f"&#{m.group(1) or ''}{digits or '0'}"


def _unescape(text_: str) -> str:
    """html.unescape that cannot raise: a reference to no character stays as written, as a browser shows it."""
    return html.unescape(_NUMERIC_REF.sub(_numeric_ref, text_)) if "&#" in text_ else html.unescape(text_)
# How much work the list check may do, per word of the reply and the entry together. Real lists need about two; a
# text that repeats itself over and over runs out and is read as a quote, so the check stays linear.
LIST_WORK = 4
# How a refused run repeats its entry, for the refusal (InternalQuote.how). Never the entry's words.
HOW = {
    "prose": "word for word",
    "past_list": "as a list that runs on into the note's own words",
    "secret": "as a list whose items hold numbers or words such as password, key or token",
}


def _plain(text_: str, how: int = AS_HTML_SHOWS_IT) -> str:
    """A text as one reading sees it (see AS_WRITTEN)."""
    if how == AS_WRITTEN:
        return text_
    if how == AS_HTML_SHOWS_IT:
        text_ = _unescape(_BARE_TAG.sub(" ", text_))
    if text_.isascii():
        return text_
    return "".join("" if (cat := unicodedata.category(c)) == "Cf" else " " if cat == "Zs" else "\n" if cat in ("Zl", "Zp")
                   else c for c in text_)


class _Words:
    """A text's words (lower-cased, and as written), what stands between each word and the next, and where each run of
    INTERNAL_QUOTE_WORDS words starts."""

    def __init__(self, text_: str, plain: int = AS_HTML_SHOWS_IT) -> None:
        plain = _plain(text_, plain)
        found = list(_WORD.finditer(plain))
        self.written = [m.group() for m in found]
        self.words = [w.lower() for w in self.written]
        self.gaps = [plain[a.end():b.start()] for a, b in zip(found, found[1:], strict=False)]
        self.at: dict[str, list[int]] = {}
        n = INTERNAL_QUOTE_WORDS
        for i in range(len(self.words) - n + 1):
            self.at.setdefault(" ".join(self.words[i:i + n]), []).append(i)


def _secret(written: str) -> bool:
    """Whether an item's word, as the note writes it, is a credential word or holds a digit."""
    if any(c.isdigit() for c in written):
        return True
    # Each underscored part is read the way a whole word is, so db_PasswordHash and pgpassword_host count as their
    # parts PasswordHash and pgpassword do (pre-PR review).
    for part in written.split("_"):
        word = part.lower()
        if (word in _SECRET_WORDS or word.endswith(_SECRET_ENDINGS)
                or any(piece.lower() in _SECRET_NAME_PARTS for piece in _CAMEL.split(part))):
            return True
    return False


def _usable(word: str) -> bool:
    """A word an item at the edge of a list may take: not a clause word or a joiner."""
    return word not in _NOT_A_LABEL and word not in _LIST_JOINERS


def _item_spans(words: list[str], items: list[tuple[int, int]]) -> list[tuple[int, int, bool]]:
    """The label each item of one stretch could be, as (first word, last word, is a label). The first item is its
    label words next to the list (prose may come before them), the last its label words next to the list (prose may
    follow, and an "and"/"or" in it starts one more item); every item in between is whole."""
    spans: list[tuple[int, int, bool]] = []
    for t, (a, b) in enumerate(items):
        if t == 0:
            c = b
            while c >= a and _usable(words[c]):
                c -= 1
            spans.append((c + 1, b, 0 < b - c <= LIST_ITEM_WORDS))  # a longer run is prose, never cut down to a label
        elif t < len(items) - 1:
            item = words[a:b + 1]
            body = item[1:] if len(item) > 1 and item[0] in _LIST_JOINERS else item
            spans.append((a, b, 0 < len(body) <= LIST_ITEM_WORDS and not _NOT_A_LABEL.intersection(item)))
        else:
            c, joined = a, False
            while True:  # an item, then one more after a single "and"/"or": the list ends at its final item
                start = c
                opener = 1 if words[c] in _LIST_JOINERS else 0
                joined = joined or bool(opener)
                c += opener
                while c <= b and _usable(words[c]):
                    c += 1
                label = 0 < c - start - opener <= LIST_ITEM_WORDS
                spans.append((start, c - 1, label))
                if not label or joined or c > b or words[c] not in _LIST_JOINERS:
                    break
    return spans


def _entry_lists(entry: _Words) -> tuple[list[int], list[bool]]:
    """Where an internal entry has lists of labels: for each word, the list it is in (-1 when it is in none), and
    whether it sits in an item refused for a number or a credential word (so a refusal can say why)."""
    words, gaps, n = entry.words, entry.gaps, len(entry.words)
    owner, secret = [-1] * n, [False] * n
    lists, start = 0, 0
    while start < n:
        end = start
        while end < n - 1 and (_IN_ITEM.fullmatch(gaps[end]) or _ENTRY_SEPARATOR.fullmatch(gaps[end])):
            end += 1
        items, first = [], start
        for k in range(start, end):
            if _ENTRY_SEPARATOR.fullmatch(gaps[k]):
                items.append((first, k))
                first = k + 1
        items.append((first, end))
        if len(items) > 1:
            run: list[tuple[int, int]] = []
            for a, b, label in [*_item_spans(words, items), (0, -1, False)]:  # the last one closes the final run
                if label and any(_secret(w) for w in entry.written[a:b + 1]):
                    secret[a:b + 1] = [True] * (b + 1 - a)
                    label = False
                if label:
                    run.append((a, b))
                    continue
                if 1 < len(run) <= LIST_MAX_ITEMS:  # a longer one is the entry's prose
                    owner[run[0][0]:run[-1][1] + 1] = [lists] * (run[-1][1] + 1 - run[0][0])
                    lists += 1
                run = []
        start = end + 1
    return owner, secret


def _list_runs(draft: _Words, entry: _Words, grams: set[str]) -> tuple[str, list[tuple[int, int]]]:
    """("", the entry's stretches the runs cover) when every run of words the reply shares with the entry, taken as far
    as it goes both ways, lies inside one list of the entry; else why not (a key of HOW) and nothing."""
    owner, secret = _entry_lists(entry)
    dw, ew, n = draft.words, entry.words, INTERNAL_QUOTE_WORDS
    work = LIST_WORK * (len(dw) + len(ew))
    done: set[tuple[int, int]] = set()  # (diagonal, entry word) already inside a run that was read
    runs: list[tuple[int, int]] = []
    for gram in grams:
        in_draft, in_entry = draft.at.get(gram), entry.at.get(gram)
        if not in_draft or not in_entry:
            return "prose", []  # the run crosses a link on one side: read it as a quote
        for d in in_draft:
            for e in in_entry:
                work -= 1
                if work < 0:
                    return "prose", []
                if (d - e, e) in done:
                    continue
                a, b = d, e
                while a > 0 and b > 0 and dw[a - 1] == ew[b - 1]:
                    a, b = a - 1, b - 1
                c, f = d + n - 1, e + n - 1
                while c + 1 < len(dw) and f + 1 < len(ew) and dw[c + 1] == ew[f + 1]:
                    c, f = c + 1, f + 1
                work -= f + 1 - b
                if work < 0:
                    return "prose", []  # too repetitive to read in linear time: a quote
                done.update((d - e, x) for x in range(b, f + 1))
                if owner[b] < 0 or owner[b] != owner[f]:
                    span = range(b, f + 1)
                    return ("secret" if any(secret[x] for x in span)
                            else "past_list" if any(owner[x] >= 0 for x in span) else "prose"), []
                runs.append((b, f))
    return "", runs


def _labels(entry: _Words, runs: list[tuple[int, int]]) -> list[str] | None:
    """The entry's labels that the runs repeat, as the entry writes them, in order, each once; None when they can't
    all be shown in full (more than LIST_SHOWN_LABELS, or one longer than LIST_LABEL_CHARS): the person who approves
    must see every label the reply repeats, so then the run is not let through as a list."""
    out: list[str] = []
    for b, f in sorted(set(runs)):
        item: list[str] = []
        for x in range(b, f + 1):
            item.append(entry.written[x])
            if x == f or _ENTRY_SEPARATOR.fullmatch(entry.gaps[x]):
                label = " ".join(item)
                if len(label) > LIST_LABEL_CHARS:
                    return None
                if label not in out:
                    out.append(label)
                    if len(out) > LIST_SHOWN_LABELS:  # already too many to show: the rest can't change that
                        return None
                item = []
    return out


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
    kind: str = "prose"  # how the text repeats it: a key of HOW

    @property
    def how(self) -> str:
        return HOW.get(self.kind, HOW["prose"])


@dataclass(frozen=True)
class ListedFrom:
    """An internal entry a reply repeats only as a list of labels (issue #179): a person reads the reply before it goes
    out, and sees this on the draft (meta "internal_list")."""

    entry_id: str
    title: str
    labels: list[str]
    # How to refuse the reply instead, when the labels every reading finds in this entry are too many to show a person.
    refusal: InternalQuote | None = field(default=None, compare=False, repr=False)

    def meta(self) -> dict[str, Any]:
        return {"knowledge_id": self.entry_id, "title": self.title[:200], "labels": self.labels}


def _merge_listed(listed: dict[str, ListedFrom], more: list[ListedFrom]) -> None:
    """An entry's labels from every reading, in order and each once: a later reading may find a list the earlier ones
    didn't (one note holding a plain list and an HTML one), and the person approving must see all of them."""
    for x in more:
        had = listed.get(x.entry_id)
        listed[x.entry_id] = x if had is None else replace(had, labels=[*had.labels, *(y for y in x.labels if y not in had.labels)])


def reply_check(store: KnowledgeStore, config: Any, text_: str, case_id: str | None) -> tuple[InternalQuote | None, dict[str, Any]]:
    """The one check every writer of a customer reply uses before the draft is made (tools.draft_reply,
    draft_resolution, knowledge_answers). Returns the internal entry the reply repeats (refuse it), else None and the
    meta to create the draft with. Lists of labels (#179) count only with features.internal_quote_lists, and a reply that
    passes only through one carries meta "internal_list": the dispatcher then makes a person approve it, whatever the
    policy lets run on its own (Dispatcher.needs_person), and every approval card says so."""
    lists = config.feature("internal_quote_lists")
    found, listed = store.check(text_, case_id, a_person_reads=lists, reply_rules=config.feature("product_reply_rules"),
                                strip_tags=lists)
    if found is not None or not listed:
        return found, {}
    return None, {"internal_list": [x.meta() for x in listed]}  # every one: the person approving sees them all


def repeats_a_note(meta: dict[str, Any] | None) -> bool:
    """Whether a draft carries a record that it repeats an internal note (a list, or a word-for-word quote after an edit).
    Such a reply is approved only where the whole warning and the whole reply are shown (chat_bot.approvable_card, the
    console, the chat app): never from a place that shows a title or part of it."""
    meta = meta or {}
    return bool(meta.get("internal_list") or meta.get("internal_quote"))


def listed_line(meta: dict[str, Any] | None) -> str:
    """The line every approval surface shows for a reply that repeats a list from an internal note, or (after a person's
    edit, Dispatcher.edit) an internal note word for word; "" otherwise."""
    quoted = (meta or {}).get("internal_quote")
    quoted = [quoted] if isinstance(quoted, dict) else [x for x in quoted if isinstance(x, dict)] if isinstance(quoted, list) else []
    listed = [x for x in (meta or {}).get("internal_list") or [] if isinstance(x, dict)]
    lines = []
    if quoted:  # every note a person's edit repeats, up to as many as a list may show
        names = "; ".join(_title(x) for x in quoted[:LIST_SHOWN_LABELS])
        more = f"; and {len(quoted) - LIST_SHOWN_LABELS} more" if len(quoted) > LIST_SHOWN_LABELS else ""
        lines.append(f"Repeats an internal note word for word: {names}{more}")
    if listed:
        # Every label the reply repeats, in full: check lets a list through only when all of them fit (at most
        # LIST_SHOWN_LABELS, each at most LIST_LABEL_CHARS), so the person approving sees exactly what goes out.
        lines.append("Repeats a list from an internal note: " + "; ".join(_title(x) + _shown_labels(x.get("labels")) for x in listed))
    return " · ".join(lines)


LIST_HINT = "Check that it names only what the customer sees on their own screen."
QUOTE_HINT = "Take that out, or approve only if the note may reach the customer."


def listed_hint(meta: dict[str, Any] | None) -> str:
    """What the person approving should check, for the line listed_line gives: a list's labels are checked against the
    customer's own screen; a word-for-word quote is taken out or let go knowingly. "" when there is no line."""
    meta = meta or {}
    quoted, listed = meta.get("internal_quote"), meta.get("internal_list")
    return " ".join(hint for hint, on in ((QUOTE_HINT, quoted), (LIST_HINT, listed)) if on) if listed_line(meta) else ""


def _title(x: dict[str, Any]) -> str:
    return _one_line(str(x.get("title") or x.get("knowledge_id") or ""))


def _shown_labels(labels: Any) -> str:
    shown = [_one_line(str(x), LIST_LABEL_CHARS) for x in labels or [] if str(x).strip()] if isinstance(labels, list) else []
    return f" ({', '.join(shown)})" if shown else ""


def _one_line(title: str, limit: int = 80) -> str:
    """An entry title as one short line: a title's line breaks or control characters must not forge another line (a
    "Reviewer note: …") on an approval card."""
    title = "".join(" " if unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") else c for c in title)
    title = " ".join(title.split())
    return title if len(title) <= limit else title[:limit - 1].rstrip() + "…"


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

    def internal_quote(self, text_: str, case_id: str | None = None, *, a_person_reads: bool = False,
                       reply_rules: bool = False, strip_tags: bool = False) -> Knowledge | None:
        """The internal entry a customer-facing text repeats word for word, if any (check)."""
        found = self.check(text_, case_id, a_person_reads=a_person_reads, reply_rules=reply_rules, strip_tags=strip_tags)[0]
        return found.entry if found is not None else None

    def internal_match(self, text_: str, case_id: str | None = None, *, a_person_reads: bool = False,
                       reply_rules: bool = False) -> InternalQuote | None:
        """The internal entry a customer-facing text repeats, with the repeated words and how (check)."""
        return self.check(text_, case_id, a_person_reads=a_person_reads, reply_rules=reply_rules)[0]

    def check(self, text_: str, case_id: str | None = None, *, a_person_reads: bool = False,
              reply_rules: bool = False, strip_tags: bool = False) -> tuple[InternalQuote | None, list[ListedFrom]]:
        """The internal entry a customer-facing text repeats (INTERNAL_QUOTE_WORDS words in a row), with the repeated
        words, or None; and the entries it repeats only as a list of labels. A matched run of words doesn't count when:
        - it is a link the entry also has: linking the same public doc as a ticket note is not quoting it (#88);
        - a verified public entry of the entry's product has it too: an internal proposal that repeats our public docs
          must not stop every reply that says the same;
        - (with `case_id` and `reply_rules`, features.product_reply_rules) it lies inside a ``` code block of the reply
          rules of the case's product: wording the team approved for customers (#177). Another product's rules exempt
          nothing;
        - (with `case_id`) an earlier reply stored on the case already sent it to this customer (#179). Only replies
          whose text Athena has count; the helpdesk isn't asked;
        - (with `a_person_reads`) it lies inside a list of short labels in the entry, such as the field names of a
          settings form (#179; see LIST_ITEM_WORDS). Off unless the caller says a person reads this exact text before it
          goes out: reply_check is the one caller that does, and it makes sure of it.
        Each exception covers only the runs it matches: the rest of the text is still checked. The text is read as
        written, and with `strip_tags` also as HTML and as plain text show it (AS_WRITTEN): any reading's quote refuses
        it."""
        listed: dict[str, ListedFrom] = {}
        for plain in (AS_WRITTEN, AS_HTML_SHOWS_IT, AS_TEXT_SHOWS_IT) if strip_tags else (AS_WRITTEN,):
            found, more = self._check_reading(text_, case_id, plain, a_person_reads=a_person_reads, reply_rules=reply_rules)
            if found is not None:
                return found, []
            _merge_listed(listed, more)
        for x in listed.values():
            if len(x.labels) > LIST_SHOWN_LABELS and x.refusal is not None:  # too many to show a person: a quote after all
                return x.refusal, []
        return None, list(listed.values())

    def every_quote(self, text_: str, case_id: str | None = None, *, reply_rules: bool = False,
                    strip_tags: bool = True) -> tuple[list[InternalQuote], list[ListedFrom]]:
        """Every internal entry a text repeats word for word, and every one it repeats only as lists of labels, read
        as check reads it with `a_person_reads`. For a person's edit (Dispatcher.edit), which is kept whatever it repeats,
        so the card names all of them rather than the first."""
        quotes: dict[str, InternalQuote] = {}
        listed: dict[str, ListedFrom] = {}
        for plain in (AS_WRITTEN, AS_HTML_SHOWS_IT, AS_TEXT_SHOWS_IT) if strip_tags else (AS_WRITTEN,):
            found: list[InternalQuote] = []
            _, more = self._check_reading(text_, case_id, plain, a_person_reads=True, reply_rules=reply_rules, every=found)
            for q in found:
                quotes.setdefault(q.entry.id, q)
            _merge_listed(listed, more)
        for x in listed.values():
            if len(x.labels) > LIST_SHOWN_LABELS and x.refusal is not None:
                quotes.setdefault(x.entry_id, x.refusal)
        return list(quotes.values()), [x for x in listed.values() if x.entry_id not in quotes]

    def _check_reading(self, text_: str, case_id: str | None, plain: int, *, a_person_reads: bool,
                       reply_rules: bool, every: list[InternalQuote] | None = None) -> tuple[InternalQuote | None, list[ListedFrom]]:
        """check, for one reading of the texts (`plain`, see AS_WRITTEN). With `every`, each quoted entry is added to
        it and the reading goes on to the next entry instead of stopping at the first."""
        pieces = _pieces(text_, plain)
        links = {value for kind, value in pieces if kind == "u"}
        everything = _grams(_draft_words(pieces, set()))  # no shared link: every link read as words
        if not everything:
            return None, []  # fewer words than a run, even with every link read as words
        draft_words: _Words | None = None
        listed: list[ListedFrom] = []
        with self.db.session() as s:
            public: dict[tuple[str | None, frozenset[str]], set[str]] = {}
            on_case: dict[frozenset[str], set[str]] = {}
            stmt = select(Knowledge).where(Knowledge.org_id == self.org_id, Knowledge.visibility == "internal",
                                           Knowledge.status.in_(("verified", "proposed", "needs_review")))
            for entry in s.scalars(stmt):
                learned = qa_parts(entry.body)  # its question is a customer's words: repeating those quotes nothing of ours
                said = learned[1] if learned else entry.body
                entry_pieces = _pieces(said, plain)
                shared = links & {value for kind, value in entry_pieces if kind == "u"}
                grams = _grams(_draft_words(pieces, shared)) if shared else everything
                quoted = {g for run in _entry_runs(entry_pieces) for g in _grams(run) if g in grams}
                if not quoted:
                    continue
                # Everything below is read only once a reply matched an internal entry, and once per set of shared links.
                key = frozenset(shared)
                if (entry.product_id, key) not in public:
                    public[(entry.product_id, key)] = self._public_grams(s, entry.product_id, shared, plain)
                quoted -= public[(entry.product_id, key)]
                if quoted and case_id:
                    if key not in on_case:
                        on_case[key] = self._case_grams(s, case_id, shared, plain, reply_rules=reply_rules)
                    quoted -= on_case[key]
                kind = "prose"
                if quoted and a_person_reads:  # only now is the entry read for lists: once per matched entry
                    draft_words = draft_words or _Words(text_, plain)
                    entry_words = _Words(said, plain)
                    kind, runs = _list_runs(draft_words, entry_words, quoted)
                    labels = _labels(entry_words, runs) if not kind else None
                    if labels is not None:
                        refusal = InternalQuote(entry=entry, words=_words_of(quoted, _draft_words(pieces, shared)), kind="prose")
                        listed.append(ListedFrom(entry.id, entry.title or "", labels, refusal))
                        continue
                    kind = kind or "prose"  # too many or too long labels to show a person: read as a quote
                if quoted:
                    found = InternalQuote(entry=entry, words=_words_of(quoted, _draft_words(pieces, shared)), kind=kind)
                    if every is None:
                        return found, listed
                    every.append(found)
        return None, listed

    def _public_grams(self, s: Any, product_id: str | None, shared: set[str], plain: int = AS_WRITTEN) -> set[str]:
        """Every run of words in the product's verified public entries. Read only once a reply matched an internal one."""
        out: set[str] = set()
        for body in s.scalars(select(Knowledge.body).where(
                Knowledge.org_id == self.org_id, Knowledge.product_id == product_id, Knowledge.status == "verified",
                Knowledge.customer_id.is_(None), or_(Knowledge.visibility.is_(None), Knowledge.visibility != "internal"))):
            said = qa_parts(body)
            out |= _text_grams(said[1] if said else body, shared, plain)
        return out

    def _case_grams(self, s: Any, case_id: str, shared: set[str], plain: int = AS_WRITTEN, *, reply_rules: bool = False) -> set[str]:
        """Runs of words a draft on this case may repeat: the approved wording in its product's reply rules (with
        `reply_rules`), and the replies already sent on it whose text Athena has."""
        case = s.get(Case, case_id)
        if case is None or case.org_id != self.org_id:
            return set()
        out: set[str] = set()
        product = s.get(Product, case.product_id) if case.product_id and reply_rules else None
        if product is not None:
            for wording in approved_wording(product.reply_rules):
                out |= _text_grams(wording, shared, plain)
        for body in s.scalars(select(Message.body).where(Message.case_id == case_id, Message.direction == "outbound")):
            if body:
                out |= _text_grams(body, shared, plain)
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
