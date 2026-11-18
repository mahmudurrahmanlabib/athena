"""Round 10 (D5): a case reference shows the helpdesk's own number and opens the ticket or chat where it lives.

FreeScout cases read `#12345 ↗` and open https://<freescout>/conversation/<id>; Crisp cases open the chat in Crisp's
operator inbox. The link rides along everywhere a case shows: the case snapshot, inbox rows, the morning page, the
approvals API, notices to chat bots and Telegram. Watched-page cases keep their product.
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import select

from athena.config import ConnectorConfig
from athena.connectors.base import ConnectorSet
from athena.db import Case, Product
from athena.events import InboundEvent
from athena.inbox_stats import open_cases
from athena.runtime import Athena
from athena.tools import case_snapshot
from athena.web.app import create_app
from test_approvals_e2e_r9 import signed_in
from test_freescout_scope_r6 import HOST, build, cases_by_ref, fake, poll  # noqa: F401  (fake is a fixture)

from conftest import FakeClient, make_config


def connectors(athena: Athena, *configs: ConnectorConfig) -> ConnectorSet:
    return ConnectorSet(list(configs), athena.ctx)


def freescout_case(tmp_path, monkeypatch, fake) -> tuple[Athena, Case]:
    fake.add(11, 1, "Export is broken")
    fake.convs[11]["number"] = 4711  # what agents see, unlike the id
    athena = build(tmp_path, monkeypatch)
    athena.config.policy.auto_acknowledge = False
    poll(athena)
    return athena, cases_by_ref(athena)["11"]


# ----- each connector's link -------------------------------------------------------------------------------------------


def test_each_connector_links_to_its_own_page(athena):
    set_ = connectors(athena,
                      ConnectorConfig(type="freescout", name="fs", url="https://help.example.com/", api_key="k", user_id=1),
                      ConnectorConfig(type="freescout_mcp", name="fsm", command="node", args=["x"],
                                      env={"FREESCOUT_URL": "https://desk.example.com"}),
                      ConnectorConfig(type="crisp", name="chat", website_id="w-1", identifier="i", key="k"),
                      ConnectorConfig(type="chatwoot", name="cw", url="https://cw.example.com", account_id=3, api_token="t"))
    assert set_.get("fs").url_for("355082") == "https://help.example.com/conversation/355082"
    assert set_.get("fsm").url_for("12") == "https://desk.example.com/conversation/12"
    assert set_.get("chat").url_for("session_ab") == "https://app.crisp.chat/website/w-1/inbox/session_ab/"
    assert set_.get("cw").url_for("88") == "https://cw.example.com/app/accounts/3/conversations/88"
    assert set_.get("fs").url_for("not-a-number") is None  # never a made-up address
    assert set_.case_link({"connector": "fs", "thread_ref": "355082", "external_number": "1201"}) == {
        "url": "https://help.example.com/conversation/355082", "label": "#1201", "title": "Open in FreeScout"}
    assert set_.case_link({"connector": "chat", "thread_ref": "session_ab"})["label"] == "Crisp chat"
    assert set_.case_link({"connector": "fs", "thread_ref": None}) is None
    assert set_.case_link({"connector": "nobody", "thread_ref": "1"}) is None


def test_a_connector_with_no_page_gives_no_link(athena):
    # conftest's fake channel has no page for its conversations
    assert athena.connectors.case_link({"connector": "desk", "thread_ref": "t-1"}) is None


# ----- where the link shows ----------------------------------------------------------------------------------------------


def test_the_case_data_carries_the_number_and_link(tmp_path, monkeypatch, fake):
    athena, case = freescout_case(tmp_path, monkeypatch, fake)
    snap = case_snapshot(athena, case.id)["case"]
    assert snap["number"] == "4711"
    assert snap["link"] == {"url": f"https://{HOST}/conversation/11", "label": "#4711", "title": "Open in FreeScout"}
    rows, _ = open_cases(athena, athena.identity.get("alex"))
    assert [(r["number"], r["link"]["label"]) for r in rows] == [("4711", "#4711")]


def test_console_pages_link_to_the_ticket(tmp_path, monkeypatch, fake):
    athena, case = freescout_case(tmp_path, monkeypatch, fake)
    d = athena.dispatcher.create_draft(kind="reply", body="Fixed in 2.4.1.", case_id=case.id)
    alex = signed_in(athena, "alex@example.com")
    try:
        url = f'href="https://{HOST}/conversation/11"'
        for path in ("/inbox", f"/cases/{case.id}", "/approvals", f"/drafts/{d.id}"):
            page = alex.get(path)
            assert page.status_code == 200, path
            assert url in page.text and "#4711" in page.text, path
            assert 'target="_blank" rel="noopener"' in page.text, path
        approvals = alex.get("/api/approvals").json()["drafts"]
        assert approvals[0]["case_link"]["label"] == "#4711"
    finally:
        alex.__exit__(None, None, None)


def test_the_inbox_link_sits_beside_the_row_never_inside_it(tmp_path, monkeypatch, fake):
    athena, case = freescout_case(tmp_path, monkeypatch, fake)
    alex = signed_in(athena, "alex@example.com")
    try:
        html = alex.get("/inbox").text
    finally:
        alex.__exit__(None, None, None)
    item = html[html.index('<li class="ib-item">'):]
    item = item[:item.index("</li>")]
    row_end = item.index("</a>")  # the row's own link closes before the ticket link opens
    assert item.index(f'href="https://{HOST}/conversation/11"') > row_end


def test_notices_to_chat_bots_and_approval_cards_carry_the_link(tmp_path, monkeypatch, fake):
    athena, case = freescout_case(tmp_path, monkeypatch, fake)
    brief = athena.dispatcher.case_brief(case.id)
    assert brief["number"] == "4711" and brief["link"]["url"] == f"https://{HOST}/conversation/11"
    d = athena.dispatcher.create_draft(kind="reply", body="Fixed.", case_id=case.id)
    assert athena.dispatcher.describe(d)["case_link"]["label"] == "#4711"


def test_slack_card_has_an_open_in_freescout_button(tmp_path, monkeypatch, fake):
    from athena.connectors.slack import Slack

    athena, case = freescout_case(tmp_path, monkeypatch, fake)
    d = athena.dispatcher.create_draft(kind="reply", body="Fixed.", case_id=case.id)
    draft = athena.dispatcher.describe(d)
    bot = Slack("slack", {"bot_token": "xoxb-1", "signing_secret": "s"}, athena.ctx)
    blocks = bot.blocks(draft)
    buttons = [e for b in blocks if b.get("type") == "actions" for e in b["elements"]]
    ext = [b for b in buttons if b.get("url") == f"https://{HOST}/conversation/11"]
    assert ext and "#4711" in ext[0]["text"]["text"]


def test_telegram_notice_names_the_ticket(tmp_path, monkeypatch, fake):
    from athena.connectors.telegram import Telegram

    athena, case = freescout_case(tmp_path, monkeypatch, fake)
    bot = Telegram("tg", {"bot_token": "1:x", "team_chat_ids": [-100]}, athena.ctx)
    sent: list[dict[str, Any]] = []

    async def capture(method: str, **payload: Any) -> Any:
        sent.append({"method": method, **payload})
        return {"message_id": 1}

    bot._call = capture  # type: ignore[method-assign]
    d = athena.dispatcher.create_draft(kind="reply", body="Fixed.", case_id=case.id)
    asyncio.run(bot.notify("Approval needed", draft=athena.dispatcher.describe(d)))
    asyncio.run(bot.notify("SLA risk", case=athena.dispatcher.case_brief(case.id), kind="sla_risk"))
    texts = [m.get("text") or "" for m in sent]
    assert len(texts) == 2 and all(f"https://{HOST}/conversation/11" in t and "#4711" in t for t in texts), texts


# ----- small fixes -------------------------------------------------------------------------------------------------------


def test_a_watched_page_case_keeps_its_product(tmp_path):
    athena = Athena(make_config(tmp_path, products=["Klasio"]), client=FakeClient([]))
    with athena.db.session() as s:
        pid = s.scalars(select(Product.id)).first()
    ev = InboundEvent(event_type="web.changed", source="webwatch", idempotency_key="u:1",
                      payload={"url": "https://klasio.example/pricing", "title": "Pricing", "diff": "+ $19", "product_id": pid})
    result = asyncio.run(athena.ingest(ev))
    with athena.db.session() as s:
        case = s.get(Case, result.case_id)
        assert (case.kind, case.product_id, case.product) == ("web_change", pid, "Klasio")


def test_the_morning_page_names_freescout_in_setup_steps(tmp_path):
    from pathlib import Path

    import athena.web as web

    text = (Path(web.__file__).parent / "templates" / "morning.html").read_text()
    assert "'freescout': 'FreeScout'" in text


def test_the_app_still_builds(tmp_path):
    athena = Athena(make_config(tmp_path), client=FakeClient([]))
    with TestClient(create_app(athena, run_loop=False)) as c:
        assert c.get("/healthz").status_code == 200
