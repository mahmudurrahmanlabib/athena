"""A draft's evidence and confidence, worded for the people who approve it: chat cards, the web card and notes.

`Draft.evidence` holds plain strings or items {claim, source, link, checked} (investigations.evidence_view reads both).
A model wrote it, often from a customer's words, so nothing in it is trusted:
- what leaves the console goes through `hide` (chat_bot.private): no email addresses, phone numbers or keys;
- invisible and text-reversing characters are dropped, so they can't hide an address from that check or turn words around;
- an "@" never pings anyone;
- a link is shown only when it is a plain http(s) address, and its words are the address itself, never the writer's.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, unquote, unquote_plus, urlsplit

from .investigations import evidence_view, is_web_link, screenshot_link

ON_CARDS = 5  # items a card shows before "and N more"
MAX_CLAIM = 220  # characters of one claim on a chat card
MAX_SOURCE = 80
MAX_LINK = 500  # a longer address stays in the console: cut, it would lead somewhere else
MAX_LABEL = 60
MAX_READ = 3000  # characters of one field: hiding contact details in more than this would hold up the card
_MORE = 70  # room kept for the "and N more" line

# Characters that show nothing but aren't in the "format" category: fillers, variation selectors, blank braille.
_UNSEEN = re.compile("[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164\ufe00-\ufe0f\uffa0\U000e0000-\U000e0fff]")
_JOINERS = re.compile(r"(?<=[\x00-\x7f])[\u200c\u200d]+|(?<![\u200c\u200d])[\u200c\u200d]+(?=[\x00-\x7f])")
_DASHES = re.compile("[\u2010-\u2015\u2212]")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
_ADDRESS = re.compile(r"https?://\S+", re.I)
_OTHER_SCHEME = re.compile(r"(?i)\b(?!https?:)([a-z][a-z0-9+.-]*:)(?=//)")
_HOST = re.compile(r"[a-z0-9_](?:[a-z0-9_.-]*[a-z0-9_])?\.?")
_KB_ID = re.compile(r"\bkb_[0-9a-f]+")
_LEFT_OUT = "[link left out]"
_TOO_LONG = "(too long to show here)"

Hide = Callable[[str], str]


def as_is(text: str) -> str:
    """Hides nothing: the console, where reviewers see the case itself."""
    return text


def as_list(evidence: Any) -> list[Any]:
    """Evidence as a list. A model may hand over one line instead of a list, which would read as single letters."""
    if isinstance(evidence, (list, tuple)):
        return list(evidence)
    return [evidence] if evidence else []


def clean(text: Any) -> str:
    """One line without control, invisible or text-reversing characters. The joiners Bengali and Persian need stay."""
    kept = "".join(" " if (kind := unicodedata.category(c)) == "Cc" else "" if kind == "Cs" or (kind == "Cf" and c not in "\u200c\u200d") else c
                   for c in str(text or ""))
    line = " ".join(_JOINERS.sub("", _UNSEEN.sub("", kept)).split())
    return line if line.strip("\u200c\u200d ") else ""


def _folded(text: Any) -> str:
    """The text as `hide` should read it: look-alike forms (＠, １, –) made plain, and marks stacked on a letter dropped. All of
    them keep an address readable to people and unseen by `hide`. It changes meaning too (2³² becomes 232), so it is shown
    only when it uncovers something to hide."""
    out = ""
    for c in clean(_DASHES.sub("-", unicodedata.normalize("NFKC", clean(text)))):
        if unicodedata.category(c) not in ("Mn", "Me") or not (out and out[-1].isascii() or unicodedata.combining(c) >= 200):
            out += c
    return out


def clip(text: str, limit: int) -> str:
    """At most `limit` characters. A web address is never cut: https://evil.com.good.example would become https://evil.com."""
    if len(text) <= limit:
        return text
    kept = text[:limit - 1]
    start = kept.rfind(" ") + 1
    if "." in text[start:].split(" ", 1)[0]:
        kept = kept[:start] if start else re.sub(r"[!-~]+$", "", kept)  # no space before it: only the address goes
    return kept.rstrip() + "…"


def web_link(url: Any, hide: Hide = as_is) -> tuple[str, str] | None:
    """(address, words to show) of a link that is safe to show, or None. The words are the address's own host and path,
    so a link can't claim to lead somewhere else. One that holds contact details or a key is left out whole."""
    if not is_web_link(url) or len(url) > MAX_LINK or re.search(r'[\\<>"`{}|^]', url):
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
        host = (parts.hostname or "").encode("idna").decode()  # a look-alike letter shows as xn--…
    except ValueError:
        return None
    if "@" in parts.netloc or not _HOST.fullmatch(host):  # https://bank.example@evil.example leads to evil.example
        return None
    readings = {url}
    for _ in range(3):  # encoded more than once, and "+" is a space in a query
        readings |= {decode(x) for x in readings for decode in (unquote, unquote_plus)}
    readings |= {re.sub(r"(?<=[\d)])\+", " ", x) for x in readings}  # +880+1712-345678: the first "+" is part of the number
    readings |= {_CONTROL.sub("", x) for x in readings}
    if any(hide(seen) != seen for seen in map(_folded, readings)):
        return None
    site = host + (f":{port}" if port is not None else "")
    path = quote(parts.path, safe="/%:;,=+$&!'~*")
    rest = "".join(mark + quote(part, safe="/%:;,=+$&!'~*?") for mark, part in (("?", parts.query), ("#", parts.fragment)) if part)
    words = (site + path).rstrip("/")
    return f"{parts.scheme}://{site}{path}{rest}", words if len(words) <= MAX_LABEL else words[:MAX_LABEL - 1] + "…"


@dataclass(frozen=True)
class Shown:
    """One evidence item, ready to show. `link` is (address, words); `left_out` says a link was there but isn't shown."""

    claim: str
    source: str = ""
    link: tuple[str, str] | None = None
    checked: bool | None = None  # the writer's own word: True checked, False could not check, None not said
    left_out: bool = False


def _outside(text: Any, hide: Hide, limit: int) -> str:
    """Text for a chat or a note. Contact details go before it is cut, so half an address can't slip through. A chat app
    makes its own link of an address in it, so the address follows web_link()'s rules too."""
    def address(m: re.Match[str]) -> str:
        given = m.group(0).rstrip(".,;:!?)]'*_~")
        link = web_link(given, hide)
        if link is None:
            return _LEFT_OUT
        return m.group(0) if (urlsplit(given).hostname or "").isascii() else link[0] + m.group(0)[len(given):]

    said = clean(text)
    if len(said) > MAX_READ:
        return _TOO_LONG
    if hide(folded := _folded(said)) != folded:
        said = folded
    said = _OTHER_SCHEME.sub("\\1\u200b", hide(_ADDRESS.sub(address, said)))
    return clip(said, limit).replace("@", "@\u200b")


def rows(evidence: Any) -> list[Shown]:
    """Every item in the order it was given, for the console: nothing hidden or cut."""
    return [r for r in (_row(e, as_is, console=True) for e in as_list(evidence)) if r is not None]


def count(evidence: Any) -> int:
    """How many items there are to show, on every surface."""
    return len(rows(evidence))


def _row(item: Any, hide: Hide, *, console: bool = False) -> Shown | None:
    view = evidence_view(item)
    shot = None if is_web_link(view["url"]) else screenshot_link(view["url"])  # Athena's own page for a screenshot kept with the case
    link = ((shot, "screenshot") if console else None) if shot else web_link(view["url"], hide)
    given = view["url"] or (item.get("link") if isinstance(item, dict) and "claim" in item else None)
    text, source = view["text"], view["source"]
    if view["url"] == view["text"] and (link or not console) and not shot:
        text = ""  # the line is only an address: shown as the link, or as "link left out"
    claim, source = (clean(text), clean(source)) if console else (_outside(text, hide, MAX_CLAIM), _outside(source, hide, MAX_SOURCE))
    left_out = bool(clean(given)) and link is None and not shot
    return Shown(claim, source, link, view["checked"], left_out) if claim or source or link or left_out else None


def _strength(row: Shown) -> int:
    """What a reviewer can lean on comes first: checked, then something they can open, then plain words, then what the
    writer could not check."""
    if row.checked is not None:
        return 0 if row.checked else 3
    return 1 if row.link or _KB_ID.search(f"{row.claim} {row.source}") else 2


def lines(evidence: Any, *, hide: Hide, limit: int, plain: Callable[[str], str] = as_is,
          link: Callable[[str, str], str] = lambda url, words: url, size: Callable[[str], int] = len, bullet: str = "• ") -> list[str]:
    """The strongest evidence as lines for a card or a note, at most ON_CARDS of them and `limit` long together, then
    "and N more". A line is dropped whole, never cut inside a link. `plain` makes text inert for the surface."""
    found = sorted((r for r in (_row(e, hide) for e in as_list(evidence)) if r is not None), key=_strength)
    out: list[str] = []
    left = limit - _MORE
    for row in found[:ON_CARDS]:
        if row is found[-1]:
            left += _MORE  # nothing comes after it, so "and N more" needs no room
        state = {True: "Checked: ", False: "Not checked: "}.get(row.checked, "")  # type: ignore[arg-type]
        text = bullet + state + plain(row.claim)
        if row.source:
            text += f" (source: {plain(row.source)})" if row.claim else f"source: {plain(row.source)}"
        address = link(*row.link) if row.link else "link left out" if row.left_out else ""
        full = text + (" · " if address and (row.claim or row.source) else "") + address
        if size(full) + 1 > left and row.link and (row.claim or row.source):
            full = f"{text} · link in the console"
        if size(full) + 1 > left:
            break
        out.append(full)
        left -= size(full) + 1
    if rest := found[len(out):]:
        unchecked = sum(r.checked is False for r in rest)
        out.append(f"…and {len(rest)} more in the console" + (f" ({unchecked} not checked)" if unchecked else "")
                   if out else f"{len(rest)} item{'s' if len(rest) != 1 else ''}: see the console")
    return out if sum(size(x) + 1 for x in out) <= limit + 1 else []


def percent(confidence: Any) -> str | None:
    """"82%", or None when no usable number was given: a model may send words, or 82 where 0.82 was asked for."""
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not math.isfinite(confidence) or not 0 <= confidence <= 1:
        return None
    return f"{confidence:.0%}"


def confidence_line(draft: Mapping[str, Any]) -> str:
    """How sure the writer is, in words, for a described draft; empty when the draft has neither confidence nor evidence."""
    sure, given = percent(draft.get("confidence")), count(draft.get("evidence"))
    if sure is None:
        return "Confidence: not given" if given else ""
    check = draft.get("verification") or {}
    before = percent(check.get("capped_from"))
    whose = (f"lowered from {before} by the claim check" if before else
             "set by the claim check; the writer gave none" if check.get("capped") else "the writer's own estimate")
    line = f"Confidence: {sure} ({whose})"
    return line if given else f"{line}. No evidence was given."
