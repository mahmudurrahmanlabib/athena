"""Round 10 (D5): a case's conversation opens where it lives (FreeScout #12345, a Crisp chat). Athena sends the link with
the case ({url, label, title}); the chat app shows it with one component (CaseLink in athena-kit.js) in the inbox rows,
the case page, approvals and draft cards, always beside a row's own link and never inside it (no link in a link)."""
from __future__ import annotations

import re

from .test_athena_home import STATIC

JS = STATIC / "js"


def read(name: str) -> str:
    return (JS / name).read_text()


def test_one_component_opens_the_link_in_a_new_tab_only_for_web_addresses():
    kit = read("athena-kit.js")
    m = re.search(r"export const CaseLink = .*?;\n", kit, re.S)
    assert m, "CaseLink is exported from athena-kit.js"
    body = m.group(0)
    assert 'target="_blank"' in body and 'rel="noopener"' in body
    assert "webUrl(link.url)" in body  # never a javascript: or other made-up address
    assert "stopPropagation" in body


def test_every_case_list_and_card_shows_it():
    records, views, kit = read("athena-records.js"), read("athena-views.js"), read("athena-kit.js")
    assert "CaseLink" in records.split("from './athena-kit.js'")[0]  # imported
    assert "<${CaseLink} link=${c.link} />" in records  # inbox rows and the case page
    assert "<${CaseLink} link=${d.case_link} />" in views  # approvals
    assert "<${CaseLink} link=${shown.case_link} />" in kit  # draft cards


def test_a_row_and_its_ticket_link_are_siblings():
    records = read("athena-records.js")
    wrapper = re.search(r"export function CaseRow\(\{ c, compact = false \}\) \{.*?\n\}", records, re.S).group(0)
    assert "ath-ext-row" in wrapper and "${row}<${CaseLink}" in wrapper  # the row's <a> closes before the link opens
    css = (STATIC / "css" / "athena.css").read_text()
    assert ".ath-ext-row" in css and ".ath-ext " in css
