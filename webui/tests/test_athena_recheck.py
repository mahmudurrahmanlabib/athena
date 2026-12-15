"""Waiting approvals checked again (Athena's recheck.py, issue #81): the bridge lets Check again and Dismiss through and
nothing else, and the Approvals page offers them on a row, a selection or the whole filter, saying how many first."""
from __future__ import annotations

import re

from agentwebui.athena import ALLOWED

from .test_athena_home import STATIC


def test_the_bridge_allows_check_and_dismiss_and_nothing_more():
    assert ALLOWED["POST"].fullmatch("approvals/check")
    assert ALLOWED["POST"].fullmatch("approvals/dismiss")
    assert not ALLOWED["GET"].fullmatch("approvals/check")
    assert not ALLOWED["POST"].fullmatch("approvals/approve")
    assert not ALLOWED["POST"].fullmatch("approvals/check/all")
    assert not ALLOWED["POST"].fullmatch("approvals")


def test_the_approvals_page_says_how_many_before_dismissing_and_sends_the_count_it_showed():
    views = (STATIC / "js" / "athena-views.js").read_text()
    bar = re.search(r"function RecheckBar\(.*?\n\}", views, re.S).group(0)
    for part in ("expect: count", "Dismiss ${plural(n, 'draft', 'drafts')}", "!reason.trim()", "approvals/${verb === 'dismiss' ? 'dismiss' : 'check'}",
                 "check('redraft')", "out.words"):
        assert part in bar, part
    item = re.search(r"function ApprovalItem\(.*?\n\}", views, re.S).group(0)
    for part in ("draft_ids: [d.id]", "mode: 'check'", "d.checked", "type=\"checkbox\""):
        assert part in item, part
    assert "approve" not in bar.lower().replace("approvals/", "")  # the bar never approves
