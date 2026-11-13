"""The one-question satisfaction survey: the message, and reading a rating out of a reply."""

from __future__ import annotations

import re

# Where a reply stops and the quoted earlier message begins.
_QUOTED = re.compile(r"^\s*(?:>|On .{1,200}wrote:|-{2,}\s*Original Message|_{5,}|From:\s)", re.M | re.I)
_RATING = re.compile(r"\s*([1-5])\s*(?:/\s*5|out of 5|stars?)?\s*(?:$|[-–—:,.!)]\s*(.*)$)", re.S | re.I)


def parse_score(body: str) -> tuple[int, str] | None:
    """(score, comment) when a reply is a rating: "4", "5!", "2/5 - slow", "1. It broke again". Otherwise None.

    A reply that merely starts with a number ("2 more problems...") isn't a rating, and goes through as a message.
    """
    text = body or ""
    quoted = _QUOTED.search(text)
    if quoted:
        text = text[:quoted.start()]
    m = _RATING.fullmatch(text.strip())
    if not m:
        return None
    return int(m.group(1)), " ".join((m.group(2) or "").split())[:2000]


def links(base_url: str, token: str) -> str:
    return "\n".join(f"{n}: {base_url.rstrip('/')}/feedback/csat/{token}/{n}" for n in range(1, 6))


def render(template: str, *, name: str, title: str, case_id: str, team: str, base_url: str, token: str) -> str:
    return template.format(name=name, title=title, case_id=case_id, team=team, links=links(base_url, token))
