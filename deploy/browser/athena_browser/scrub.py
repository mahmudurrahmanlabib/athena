"""What was typed into a page never comes back: every way a password or a code could show up in an answer is taken out of it.
Needs nothing but Python, so Athena's own tests can use it without Playwright."""

from __future__ import annotations

import base64
import html
import json
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import quote, quote_plus

HIDDEN = "[hidden]"
MIN_SECRET = 4


def forms_of(secret: str) -> set[str]:
    """The ways a secret can show up in a page, an address or a header: as it is, percent-encoded, escaped or base64."""
    encoded = {quote(secret, safe=""), quote(secret), quote(secret, safe="!'()*~"), quote_plus(secret), quote_plus(secret, safe="!'()*~")}
    out = {secret, " ".join(secret.split()), html.escape(secret), html.escape(secret, quote=False), json.dumps(secret)[1:-1],
           json.dumps(secret, ensure_ascii=False)[1:-1], *encoded, *(re.sub(r"%[0-9A-F]{2}", lambda m: m[0].lower(), x) for x in encoded)}
    raw = secret.encode()
    for before in range(3):  # base64 of a longer text that holds it, such as "user:password", at each of the three alignments
        coded = base64.b64encode(b"\0" * before + raw).decode().rstrip("=")
        core = coded[(0, 2, 3)[before]:len(coded) - (1 if (before + len(raw)) % 3 else 0)]
        if len(core) >= 5:
            out |= {core, core.replace("+", "-").replace("/", "_"), quote(core, safe="")}
    return {x for x in out if len(x) >= MIN_SECRET}


class Secrets:
    """What was typed into pages lately, to take out of every answer. Kept in memory only, longer than any page lives."""

    def __init__(self, clock: Callable[[], float], keep: float = 3600):
        self.clock, self.keep = clock, keep
        self._known: dict[str, tuple[float, set[str]]] = {}

    def add(self, secret: str) -> None:
        if len(secret.strip()) >= MIN_SECRET:
            self._known[secret] = (self.clock() + self.keep, forms_of(secret))

    def sweep(self) -> None:
        self._known = {s: row for s, row in self._known.items() if row[0] > self.clock()}

    def _forms(self) -> list[str]:
        return sorted({f for _, forms in self._known.values() for f in forms}, key=len, reverse=True)

    def clean(self, text: str) -> str:
        for f in self._forms():
            text = text.replace(f, HIDDEN)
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
