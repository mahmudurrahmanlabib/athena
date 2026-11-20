"""Round 10 (owner_sla.py): "Waiting on us" on the Athena home: the waiting tickets in the person's inboxes, least time
left first, with who has each, and Take it / I'm on it / Not me. The bridge lets exactly those through."""
from __future__ import annotations

import re

from agentwebui.athena import ALLOWED

from .test_athena_home import STATIC


def test_the_bridge_allows_the_queue_and_the_three_buttons_only():
    assert ALLOWED["GET"].fullmatch("sla/queue")
    for verb in ("take", "claim", "pass"):
        assert ALLOWED["POST"].fullmatch(f"cases/case_ab12/sla/{verb}")
    assert not ALLOWED["POST"].fullmatch("cases/case_ab12/sla/delete")
    assert not ALLOWED["GET"].fullmatch("cases/case_ab12/sla/take")


def test_the_home_shows_waiting_on_us_with_its_buttons():
    views = (STATIC / "js" / "athena-views.js").read_text()
    assert "<${WaitingOnUs} />" in views
    body = re.search(r"function WaitingOnUs\(\) \{.*?\n\}", views, re.S).group(0)
    for part in ("useAthena('sla/queue'", "/sla/${verb}", "Take it", "I'm on it", "Not me", "r.left_words",
                 "Nobody owns it", "Draft ready", "r.drafting_by", "CaseLink", "!d.on"):
        assert part in body, part
    assert ".ov-waiting .sla-row.tone-bad" in (STATIC / "css" / "athena.css").read_text()
