"""Round 10: the Overview's "Who's on what" (overview.whos_on_what, sent as `team` with me/now): who has which waiting
customers, nobody's on top, and who replied over the last days with their median wait and share inside the target."""
from __future__ import annotations

import re

from .test_athena_home import STATIC


def test_the_overview_shows_who_is_on_what_when_athena_sends_it():
    views = (STATIC / "js" / "athena-views.js").read_text()
    assert "d.team && (d.team.owners.length || d.team.replies.length) && html`<${TeamNow}" in views
    body = re.search(r"function TeamNow\(\{ team, where \}\) \{.*?\n\}", views, re.S).group(0)
    for field in ("r.waiting", "r.oldest_words", "r.median_words", "r.within_pct", "Nobody owns these"):
        assert field in body
    assert ".ov-replies" in (STATIC / "css" / "athena.css").read_text()
