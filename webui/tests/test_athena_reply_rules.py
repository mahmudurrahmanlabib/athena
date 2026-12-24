"""Reply rules and the internal-list line on a draft card (Athena issues #177 and #179). Athena sends both with the
draft; the chat app shows the list line before the reviewer's note, and says when the rules changed after the check."""
from __future__ import annotations

import re

from .test_athena_home import STATIC

KIT = (STATIC / "js" / "athena-kit.js").read_text()


def draft_card() -> str:
    found = re.search(r"export function DraftCard\(.*?\n\}\n", KIT, re.S)
    assert found, "DraftCard is in athena-kit.js"
    return found.group(0)


def test_the_list_line_comes_before_the_reviewer_note():
    card = draft_card()
    assert "shown.internal_list &&" in card and "${show(shown.internal_list)}" in card
    assert card.index("shown.internal_list") < card.index("For the reviewer")


def test_the_claim_check_says_when_the_rules_changed_since():
    check = re.search(r"function ClaimCheck\(.*?\n\}\n", KIT, re.S).group(0)
    assert "check.rules_changed ?" in check and "Rules changed since this check" in check
    assert "check.rules_checked && broken.length === 0" in check  # "Rules kept" only while they are the ones it read


def test_the_card_says_what_athena_says_to_check_for_a_quote_or_a_list():
    card = draft_card()
    assert "${shown.internal_list_hint || 'Check that it names only what the customer sees on their own screen.'}" in card
