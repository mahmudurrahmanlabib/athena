"""L5 call and pager (sprint task J, issue #99). Slack, Twilio and PagerDuty are faked with httpx.MockTransport."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena.config import ConnectorConfig, PagerConfig, PagerProduct, Reviewer
from athena.connectors.pager import ACK_ACTION, PageError
from athena.db import AuditEvent, Message, now
from athena.db_pager import Page
from athena.runtime import Athena
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event

REVIEWERS = [
    Reviewer(id="oncall", name="Ona Call", max_level=5, token="t1", slack_user_id="UON"),
    Reviewer(id="backup", name="Bea Backup", max_level=5, token="t2", slack_user_id="UBK"),
    Reviewer(id="lead", name="Lena Lead", max_level=5, token="t3", slack_user_id="ULD"),
    Reviewer(id="agent", max_level=3, token="t4"),
]


class Recorder:
    """Slack's Web API, Twilio and PagerDuty, recorded."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.n = 0

    def __call__(self, r: httpx.Request) -> httpx.Response:
        host = r.url.host
        if host == "slack.com":
            method = r.url.path.rsplit("/", 1)[-1]
            body = json.loads(r.content) if r.method == "POST" else dict(r.url.params)
            self.calls.append(("slack", method, body))
            if method == "chat.postMessage":
                self.n += 1
                return httpx.Response(200, json={"ok": True, "channel": body["channel"], "ts": f"200.{self.n:04d}"})
            return httpx.Response(200, json={"ok": True})
        if host == "api.twilio.com":
            self.calls.append(("twilio", r.url.path, parse_qs(r.content.decode())))
            return httpx.Response(201, json={"sid": "CA1", "status": "queued"})
        if host == "events.pagerduty.com":
            self.calls.append(("pagerduty", r.url.path, json.loads(r.content)))
            return httpx.Response(202, json={"status": "success"})
        return httpx.Response(404)

    def of(self, kind: str, what: str | None = None) -> list[Any]:
        return [b for k, m, b in self.calls if k == kind and (what is None or m == what)]


def build(tmp_path, *, pager: dict[str, Any] | None = None, restricted_reviewers: int | None = None, slack: bool = True,
          on: bool = True) -> tuple[Athena, Recorder]:
    connectors = [ConnectorConfig(type="fake", name="desk")]
    if slack:
        connectors.append(ConnectorConfig(type="slack", name="slack", bot_token="xoxb-test", signing_secret="s",
                                          channel="#support", alert_channel="#alerts"))
    settings = {"ladder": ["oncall", "backup", "lead"], "repeat_minutes": 10, "rounds": 1, **(pager or {})}
    cfg = make_config(tmp_path, reviewers=REVIEWERS, connectors=connectors, pager=PagerConfig(**settings),
                      features={"pager": on, "slack_bot": slack})
    cfg.policy.restricted_reviewers = restricted_reviewers
    athena = Athena(cfg, client=FakeClient([]))
    rec = Recorder()
    athena.pager.transport = httpx.MockTransport(rec)
    if slack:
        athena.connectors.get("slack")._http = httpx.AsyncClient(transport=httpx.MockTransport(rec))
    return athena, rec


async def case(athena) -> str:
    return (await athena.ingest(message_event(body="Our database credentials leaked in a public repo"))).case_id


def dms(rec: Recorder) -> list[str]:
    return [b["channel"] for b in rec.of("slack", "chat.postMessage") if b["channel"].startswith("U")]


async def test_nobody_acks_so_the_next_person_is_paged_and_an_ack_stops_it(tmp_path):
    athena, rec = build(tmp_path)
    case_id = await case(athena)
    start = now()
    athena.pager.clock = lambda: start
    page = await athena.pager.page(case_id, "credentials exposed", actor="athena")
    assert page.status == "open" and dms(rec) == ["UON"]
    alerts = [b for b in rec.of("slack", "chat.postMessage") if b["channel"] == "#alerts"]
    assert len(alerts) == 1 and alerts[0]["text"].startswith("<!channel>")  # @channel on the first page only
    dm = [b for b in rec.of("slack", "chat.postMessage") if b["channel"] == "UON"][0]
    assert ACK_ACTION in json.dumps(dm["blocks"])

    assert await athena.pager.tick(start + timedelta(minutes=9)) == 0  # still within the first person's time
    assert await athena.pager.tick(start + timedelta(minutes=10)) == 1
    assert dms(rec) == ["UON", "UBK"]

    said = await athena.pager.ack(page.id, "backup", via="test")
    assert "you have page" in said
    assert await athena.pager.tick(start + timedelta(hours=2)) == 0  # stopped
    assert dms(rec) == ["UON", "UBK"]
    with athena.db.session() as s:
        p = s.get(Page, page.id)
        assert p.status == "acked" and p.acked_by == "backup"
        notes = [m.body for m in s.scalars(select(Message).where(Message.case_id == case_id, Message.author == "pager"))]
        actions = [a.action for a in s.scalars(select(AuditEvent).where(AuditEvent.action.like("page.%")))]
    assert sum("Paged" in n for n in notes) == 2 and any("acknowledged" in n for n in notes)
    assert actions.count("page.sent") == 2 and "page.started" in actions and "page.acked" in actions


async def test_a_ladder_nobody_answers_ends_with_the_whole_team_told(tmp_path, ):
    athena, rec = build(tmp_path, pager={"rounds": 2, "ladder": ["oncall", "lead"]})
    case_id = await case(athena)
    start = now()
    athena.pager.clock = lambda: start
    page = await athena.pager.page(case_id, "data loss", actor="athena")
    for minutes in (10, 20, 30):
        await athena.pager.tick(start + timedelta(minutes=minutes))
    assert dms(rec) == ["UON", "ULD", "UON", "ULD"]  # two rounds
    await athena.pager.tick(start + timedelta(minutes=40))
    with athena.db.session() as s:
        assert s.get(Page, page.id).status == "exhausted"
    desk = athena.connectors.get("desk")
    assert any("nobody answered the page" in t for t, _ in desk.notices)


async def test_one_open_page_per_case(tmp_path):
    athena, rec = build(tmp_path)
    case_id = await case(athena)
    first = await athena.pager.page(case_id, "x", actor="athena")
    again = await athena.pager.page(case_id, "x again", actor="athena")
    assert first.id == again.id and dms(rec) == ["UON"]


async def test_a_product_has_its_own_ladder(tmp_path):
    athena, rec = build(tmp_path, pager={"products": {"flywp": PagerProduct(ladder=["lead"], alert_channel="#flywp-alerts")}})
    athena.products.sync(["FlyWP"])
    product = athena.products.resolve("FlyWP")
    page = await athena.pager.page(None, "x", actor="athena", product_id=product.id)
    assert page.ladder == ["lead"] and dms(rec) == ["ULD"]
    assert any(b["channel"] == "#flywp-alerts" for b in rec.of("slack", "chat.postMessage"))


async def test_a_phone_call_with_twilio_is_acknowledged_by_a_keypress(tmp_path):
    athena, rec = build(tmp_path, slack=False, pager={"phone": "twilio", "phones": {"oncall": "+15550001111"},
                                                      "twilio_account_sid": "ACx", "twilio_auth_token": "tok",
                                                      "twilio_from": "+15559990000"})
    case_id = await case(athena)
    page = await athena.pager.page(case_id, "security: admin panel open", actor="athena")
    call = rec.of("twilio")[0]
    assert call["To"] == ["+15550001111"] and call["From"] == ["+15559990000"]
    twiml = call["Twiml"][0]
    assert "<Gather" in twiml and "security: admin panel open" in twiml
    ack_url = twiml.split('action="')[1].split('"')[0].replace("&amp;", "&")
    path = urlparse(ack_url)
    client = TestClient(create_app(athena, run_loop=False))
    forged = client.post(f"{path.path}?person=oncall&t=forged", data={"Digits": "1"})
    assert forged.status_code == 404
    r = client.post(f"{path.path}?{path.query}", data={"Digits": "1"})
    assert r.status_code == 200 and "you have page" in r.text
    with athena.db.session() as s:
        assert s.get(Page, page.id).acked_by == "oncall"


async def test_pagerduty_is_triggered_once_and_acknowledged_with_the_page(tmp_path):
    athena, rec = build(tmp_path, pager={"pagerduty_routing_key": "R0UT1NG"})
    case_id = await case(athena)
    start = now()
    athena.pager.clock = lambda: start
    page = await athena.pager.page(case_id, "credentials exposed", actor="athena")
    await athena.pager.tick(start + timedelta(minutes=10))
    await athena.pager.ack(page.id, "backup", via="slack")
    events = rec.of("pagerduty")
    assert [e["event_action"] for e in events] == ["trigger", "acknowledge"]
    assert events[0]["dedup_key"] == events[1]["dedup_key"] == f"athena-{page.id}"


async def test_an_l5_action_pages_a_person_who_approves_it_and_only_then_it_runs(tmp_path):
    athena, rec = build(tmp_path, pager={"page_l5": "always"})
    case_id = await case(athena)
    ran: list[Any] = []

    async def executor(action, draft):
        ran.append(action)
        return "rotated"

    athena.dispatcher.action_executor = executor
    d = athena.dispatcher.create_draft(kind="action", body="Rotate the leaked database password", case_id=case_id,
                                       required_level=5, action={"tool": "rotate", "input": {}}, created_by="athena")
    await athena.dispatcher.submit(d)
    with athena.db.session() as s:
        page = s.scalars(select(Page)).one()
    assert page.draft_id == d.id and dms(rec) == ["UON"] and not ran
    await athena.pager.ack(page.id, "oncall", via="slack")
    d = await athena.dispatcher.approve(d.id, "oncall", revision=d.revision, content_hash=d.content_hash)
    assert d.status == "sent" and len(ran) == 1  # policy.restricted_reviewers unset, pager on: 1, the paged person


async def test_restricted_reviewers_2_still_enforces_two(tmp_path):
    athena, _ = build(tmp_path, restricted_reviewers=2)
    case_id = await case(athena)
    ran: list[Any] = []

    async def executor(action, draft):
        ran.append(action)
        return "ok"

    athena.dispatcher.action_executor = executor
    d = athena.dispatcher.create_draft(kind="action", body="Delete the customer's data", case_id=case_id, required_level=5,
                                       action={"tool": "delete", "input": {}}, created_by="athena")
    d = await athena.dispatcher.approve(d.id, "oncall", revision=d.revision, content_hash=d.content_hash)
    assert d.status == "pending" and not ran
    d = await athena.dispatcher.approve(d.id, "lead", revision=d.revision, content_hash=d.content_hash)
    assert d.status == "sent" and len(ran) == 1


async def test_alone_mode_decides_when_l5_pages(tmp_path):
    athena, rec = build(tmp_path)  # page_l5: alone (the default)
    case_id = await case(athena)
    d = athena.dispatcher.create_draft(kind="action", body="Restore over production", case_id=case_id, required_level=5,
                                       action={"tool": "restore", "input": {}}, created_by="athena")
    await athena.dispatcher.submit(d)
    assert dms(rec) == []  # nobody knows yet whether anyone is on shift: no page
    athena.pager.alone = lambda product_id: True
    d2 = athena.dispatcher.create_draft(kind="action", body="Restore again", case_id=case_id, required_level=5,
                                        action={"tool": "restore", "input": {"x": 1}}, created_by="athena")
    await athena.dispatcher.submit(d2)
    assert dms(rec) == ["UON"]


async def test_the_page_person_tool_is_there_only_with_the_flag(tmp_path):
    off, _ = build(tmp_path / "off", on=False)
    assert "page_person" not in off.toolbox.tools
    with pytest.raises(PageError):
        await off.pager.page(None, "x", actor="athena")
    on, rec = build(tmp_path / "on")
    case_id = await case(on)
    from athena.tooling import ToolContext

    out = await on.toolbox.call("page_person", {"case_id": case_id, "reason": "credentials exposed"},
                                ToolContext(origin="proactive", case_id=case_id))
    assert not out.is_error and dms(rec) == ["UON"]


async def test_the_slack_button_acknowledges(tmp_path):
    athena, rec = build(tmp_path)
    case_id = await case(athena)
    page = await athena.pager.page(case_id, "x", actor="athena")
    bot = athena.connectors.get("slack")
    await bot.on_action(user="UON", action_id=ACK_ACTION, value=page.id, channel="UON", message_id="200.0001", thread=None)
    with athena.db.session() as s:
        assert s.get(Page, page.id).acked_by == "oncall"


async def test_the_api_acknowledges_for_the_signed_in_person(tmp_path):
    athena, _ = build(tmp_path)
    case_id = await case(athena)
    page = await athena.pager.page(case_id, "x", actor="athena")
    client = TestClient(create_app(athena, run_loop=False))
    r = client.post(f"/api/pages/{page.id}/ack", auth=("lead", "t3"))
    assert r.status_code == 200
    with athena.db.session() as s:
        assert s.get(Page, page.id).acked_by == "lead"


def test_without_the_pager_l5_keeps_two_reviewers(tmp_path):
    off, _ = build(tmp_path / "off", on=False)
    assert off.policy.approvals_required(5) == 2  # nothing set, no pager: as before the pager existed
    on, _ = build(tmp_path / "on")
    assert on.policy.approvals_required(5) == 1  # the paged person
    explicit, _ = build(tmp_path / "explicit", on=False, restricted_reviewers=1)
    assert explicit.policy.approvals_required(5) == 1 and explicit.policy.approvals_required(4) == 1


async def test_only_an_l5_actions_page_says_l5(tmp_path):
    athena, rec = build(tmp_path, pager={"page_l5": "always"})
    await athena.pager.page(await case(athena), "site down", actor="athena")
    assert all("(L5)" not in b["text"] and "URGENT on case_" in b["text"] for b in rec.of("slack", "chat.postMessage"))
    rec.calls.clear()
    d = athena.dispatcher.create_draft(kind="action", body="Rotate it", required_level=5, action={"tool": "rotate", "input": {}}, created_by="athena")
    await athena.dispatcher.submit(d)
    assert any("URGENT (L5)" in b["text"] for b in rec.of("slack", "chat.postMessage") if b["channel"] == "UON")


def telegram(athena: Athena, *, fail: bool = False) -> list[dict[str, Any]]:
    """A Telegram connector beside the others, with its API calls recorded."""
    from athena.connectors.telegram import Telegram

    bot = Telegram("tg", {"bot_token": "1:fake", "team_chat_ids": []}, athena.ctx)
    calls: list[dict[str, Any]] = []

    async def call(method: str, **payload: Any) -> Any:
        calls.append({"method": method, **payload})
        if fail:
            raise RuntimeError("Telegram sendMessage: chat not found")
        return {"message_id": 1}

    bot._call = call  # type: ignore[method-assign]
    everyone = athena.connectors.all
    athena.connectors.all = lambda: [*everyone(), bot]  # type: ignore[method-assign]
    return calls


async def test_two_slack_connections_send_one_dm_and_one_shout(tmp_path):
    athena, rec = build(tmp_path)
    slack = athena.connectors.get("slack")
    everyone = athena.connectors.all
    athena.connectors.all = lambda: [*everyone(), slack]  # type: ignore[method-assign]
    page = await athena.pager.page(await case(athena), "x", actor="athena")
    assert [b["channel"] for b in rec.of("slack", "chat.postMessage")] == ["UON", "#alerts"]
    assert page.attempts[0]["channels"]["chat"] == "slack DM, slack @channel"


async def test_a_person_with_telegram_is_paged_there_too_and_can_take_it(tmp_path):
    people = [r.model_copy(update={"telegram_id": 77}) if r.id == "oncall" else r for r in REVIEWERS]
    athena, rec = build(tmp_path)
    athena.config.reviewers = people
    calls = telegram(athena)
    page = await athena.pager.page(await case(athena), "site down", actor="athena")
    [msg] = calls
    assert msg["chat_id"] == 77 and "site down" in msg["text"]
    assert msg["reply_markup"] == {"inline_keyboard": [[{"text": "I've got it", "callback_data": f"p:{page.id}"}]]}
    assert dms(rec) == ["UON"] and "telegram DM" in page.attempts[0]["channels"]["chat"]

    bot = athena.connectors.all()[-1]

    async def press(user: int) -> str:
        await bot._on_decision({"id": "cb", "from": {"id": user}, "data": f"p:{page.id}", "message": {"chat": {"id": user}, "message_id": 5}})
        return calls[-1]["text"]

    assert "not mapped" in await press(999)
    with athena.db.session() as s:
        assert s.get(Page, page.id).status == "open"
        assert s.scalar(select(AuditEvent).where(AuditEvent.action == "page.ack_denied")).actor == "telegram:999"
    assert "you have page" in await press(77)
    assert await athena.pager.tick(now() + timedelta(hours=1)) == 0  # stopped
    assert "already acked by oncall" in await press(77)


async def test_a_chat_that_fails_does_not_keep_the_page_from_the_others(tmp_path):
    athena, _ = build(tmp_path, slack=False)
    athena.config.reviewers = [r.model_copy(update={"telegram_id": 77}) if r.id == "oncall" else r for r in REVIEWERS]
    telegram(athena, fail=True)
    page = await athena.pager.page(await case(athena), "x", actor="athena")
    assert page.attempts[0]["channels"]["chat"].startswith("error: ")
    both, rec = build(tmp_path / "both")
    both.config.reviewers = athena.config.reviewers
    telegram(both, fail=True)
    page = await both.pager.page(await case(both), "x", actor="athena")
    assert dms(rec) == ["UON"] and page.attempts[0]["channels"]["chat"] == "slack DM, slack @channel"
