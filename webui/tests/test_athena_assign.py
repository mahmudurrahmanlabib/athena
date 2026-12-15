"""Owners for unowned tickets (Athena's assign.py, plan 019): a case shows Athena's suggested owner, and a person who
works cases assigns them from it. The bridge lets the one new action through."""
from __future__ import annotations

import re

from agentwebui.athena import ALLOWED

from .test_athena_home import STATIC


def test_the_bridge_allows_assigning_a_case_and_nothing_more():
    assert ALLOWED["POST"].fullmatch("cases/case_ab12/assign")
    assert not ALLOWED["GET"].fullmatch("cases/case_ab12/assign")
    assert not ALLOWED["PUT"].fullmatch("cases/case_ab12/assign")
    assert not ALLOWED["POST"].fullmatch("cases/case_ab12/assign/everyone")


def test_the_case_page_shows_the_suggested_owner_with_its_button():
    records = (STATIC / "js" / "athena-records.js").read_text()
    body = re.search(r"export function CaseDetail\(\{ id \}\) \{.*?\n\}", records, re.S).group(0)
    for part in ("snap.data.suggested_owner", "!c.assignee", "Suggested owner:", "suggested.may_assign", "'sla/take' : 'assign'",
                 "{ user: suggested.id }", "snap.reload()"):
        assert part in body, part
