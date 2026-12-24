"""What was typed into a page never comes back: every way a password or a code could show up in an answer is taken out of it.
Needs nothing but Python, so Athena's own tests can use it without Playwright."""

from __future__ import annotations

import base64
import re
from collections.abc import Callable
from typing import Any

HIDDEN = "[hidden]"
MIN_SECRET = 4


_NAMED = {"&": "amp", "<": "lt", ">": "gt", '"': "quot", "'": "apos"}


def _any_case(text: str) -> str:
    return "".join(f"[{c}{c.upper()}]" if c.isalpha() else c for c in text.lower())


def _written(char: str) -> str:
    """One character as it is or as an address, a page's source or JSON may write it. Browsers, scripts and servers each encode
    another set of characters, so none is left out. Every repeat has a limit: a page chooses the text this runs on, and a long
    run of one character must not make it slow."""
    ways = [re.escape(char), "".join(f"%(?:25){{0,6}}{_any_case(f'{b:02x}')}" for b in char.encode()), f"&#0{{0,6}}{ord(char)};",
            f"&#[xX]0{{0,6}}{_any_case(f'{ord(char):x}')};"]
    if char == "\\":
        return rf"(?:{'|'.join([*ways, chr(92) * 2 + 'u005[cC]'])})"  # `_word` allows for doubled ones
    if ord(char) < 0x10000:
        ways.append(rf"\\{{1,4}}u{_any_case(f'{ord(char):04x}')}")
    if char in _NAMED:
        ways.append(f"&(?:amp;){{0,4}}{_NAMED[char]};")
    if not char.isalnum():
        ways.append(r"\\{1,4}" + re.escape(char))
    return f"(?:{'|'.join(ways)})"


def _word(word: str) -> str:
    """Backslashes in a row are taken together: each may have been doubled, once or twice."""
    return "".join(f"{_written(run[0])}{{{len(run)},{4 * len(run)}}}" if run[0] == "\\" else "".join(map(_written, run))
                   for run in re.findall(r"\\+|[^\\]+", word))


def pattern_of(secret: str) -> re.Pattern[str]:
    """Finds a secret in a page, an address or a header: as it is, encoded or escaped in any mix, or in base64."""
    space = (r"(?:\s|\+|%(?:25){0,6}(?:20|09|0[aA]|0[dD]|2[bB])|%(?:25){0,6}[cC]2%(?:25){0,6}[aA]0|&nbsp;|&#0{0,6}(?:32|160);|\\[nrt]"
             r"|\\u00[02aA][0-9a-fA-F]){1,50}")
    ways = [space.join(map(_word, secret.split()))]
    raw = secret.encode()
    for before in range(3):  # base64 of a longer text that holds it, such as "user:password", at each of the three alignments
        coded = base64.b64encode(b"\0" * before + raw).decode().rstrip("=")
        core = coded[(0, 2, 3)[before]:len(coded) - (1 if (before + len(raw)) % 3 else 0)]
        if len(core) >= 5:
            ways.append("".join({"+": "(?:[+-]|%(?:25){0,6}2[bB])", "/": "(?:[/_]|%(?:25){0,6}2[fF])"}.get(c, c) for c in core))
    return re.compile("|".join(ways))


class Secrets:
    """What was typed into pages lately, to take out of every answer. Kept in memory only, longer than any page lives."""

    def __init__(self, clock: Callable[[], float], keep: float = 3600):
        self.clock, self.keep = clock, keep
        self._known: dict[str, tuple[float, re.Pattern[str]]] = {}

    def add(self, secret: str) -> None:
        if len(secret.strip()) >= MIN_SECRET:
            self._known[secret] = (self.clock() + self.keep, pattern_of(secret))

    def sweep(self) -> None:
        self._known = {s: row for s, row in self._known.items() if row[0] > self.clock()}

    def clean(self, text: str, most: int | None = None) -> str:
        """`most`: how much of it is kept. Only a generous start of a longer text is searched, since the rest is dropped anyway."""
        if most is not None:
            return self.clean(text[:most * 100])[:most]
        for secret in sorted(self._known, key=len, reverse=True):
            text = self._known[secret][1].sub(HIDDEN, text)
        return text

    def clean_all(self, value: Any, skip: frozenset[str] = frozenset()) -> Any:
        """The same for a whole answer. `skip`: keys that hold no page text (a picture, a page's id)."""
        if not self._known:
            return value
        if isinstance(value, str):
            return self.clean(value)
        if isinstance(value, dict):
            return {k: v if k in skip else self.clean_all(v, skip) for k, v in value.items()}
        return [self.clean_all(v, skip) for v in value] if isinstance(value, list) else value

    def shows(self, text: str) -> bool:
        return self.clean(text) != text
