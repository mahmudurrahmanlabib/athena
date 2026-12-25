"""Crisp: webhook intake, the catch-up poll (deduped against the webhook), history and note tools, and delivery."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena.config import ConnectorConfig
from athena.connectors.base import Delivery
from athena.db import Case, Message
from athena.runtime import Athena
from athena.tooling import ToolContext
from athena.web.app import create_app

from conftest import FakeClient, hold_case, make_config

SECRET = "crisp-secret"
NOW_MS = int(time.time() * 1000)


def visitor(fp: int, text: str, *, ago_s: int = 60, session: str = "session_1") -> dict[str, Any]:
    return {"session_id": session, "type": "text", "from": "user", "origin": "chat", "content": text, "fingerprint": fp,
            "timestamp": NOW_MS - ago_s * 1000, "user": {"nickname": "Priya", "user_id": "u_1"}}


class FakeCrisp:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.recent: list[dict[str, Any]] = []  # every chat, newest change first
        self.details: dict[str, dict[str, Any]] = {}
        self.conversations = [{"session_id": "session_1", "unread": {"operator": 2, "visitor": 0}},
                              {"session_id": "session_read", "unread": {"operator": 0}}]
        self.messages = {"session_1": [
            visitor(1, "My course page is blank", ago_s=600),
            {"type": "note", "from": "operator", "content": "Checking the CDN", "fingerprint": 50, "timestamp": NOW_MS - 500_000},
            {"type": "text", "from": "operator", "content": "Looking now!", "fingerprint": 51, "timestamp": NOW_MS - 400_000},
            visitor(2, "Still blank, and students are waiting", ago_s=120),
            visitor(3, "From last week", ago_s=8 * 24 * 3600),
            {"type": "file", "from": "user", "content": {"url": "https://x/y.png"}, "fingerprint": 4, "timestamp": NOW_MS},
        ]}

    def __call__(self, r: httpx.Request) -> httpx.Response:
        self.requests.append(r)
        assert r.headers["authorization"].startswith("Basic ") and r.headers["x-crisp-tier"] == "plugin"
        path = r.url.path.removeprefix("/v1/website/web_1")
        if r.method == "GET" and path == "/conversations/1":
            assert r.url.params["order_date_updated"] == "1"
            rows = self.conversations if r.url.params.get("filter_unread") == "1" else self.recent
            return httpx.Response(200, json={"error": False, "reason": "resolved", "data": rows})
        if r.method == "GET" and path in {f"/conversation/{sid}" for sid in self.details}:
            return httpx.Response(200, json={"error": False, "data": self.details[path.split("/")[2]]})
        if r.method == "GET" and path.endswith("/messages"):
            return httpx.Response(200, json={"error": False, "data": self.messages.get(path.split("/")[2], [])})
        if r.method == "POST" and path == "/conversation/gone/message":
            return httpx.Response(200, json={"error": True, "reason": "session_not_found"})
        if r.method == "POST" and path.endswith("/message"):
            return httpx.Response(200, json={"error": False, "reason": "dispatched", "data": {"fingerprint": 999}})
        return httpx.Response(404, json={"error": True, "reason": "not_found"})


def build(tmp_path, *, history: bool = True, **features: bool) -> tuple[Athena, Any, FakeCrisp]:
    cfg = make_config(tmp_path, features={"crisp_history": history, **features}, connectors=[ConnectorConfig(
        type="crisp", name="chat", website_id="web_1", identifier="id", key="k", webhook_secret=SECRET)])
    athena = Athena(cfg, client=FakeClient([]))
    fake = FakeCrisp()
    athena.connectors.get("chat")._http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    return athena, athena.connectors.get("chat"), fake


def webhook(msg: dict[str, Any], website: str | None = "web_1") -> tuple[bytes, dict[str, str]]:
    body = json.dumps({"event": "message:send", "website_id": website, "data": msg}).encode()
    ts = str(int(time.time()))
    sig = hmac.new(SECRET.encode(), f"[{ts};{body.decode()}]".encode(), hashlib.sha256).hexdigest()
    return body, {"x-crisp-request-timestamp": ts, "x-crisp-signature": sig, "content-type": "application/json"}


def inbound(athena) -> list[str]:
    with athena.db.session() as s:
        return [m.body for m in s.scalars(select(Message).where(Message.direction == "inbound").order_by(Message.created_at))]


async def test_catch_up_never_double_ingests_what_the_webhook_took(tmp_path):
    athena, crisp, fake = build(tmp_path)
    with TestClient(create_app(athena, run_loop=False)) as client:
        body, headers = webhook(visitor(1, "My course page is blank", ago_s=600))
        assert client.post("/webhooks/chat", content=body, headers=headers).json()["accepted"] == 1

        assert await athena.poll_connectors(force=True) == 1  # only fingerprint 2 was missed
        assert inbound(athena) == ["My course page is blank", "Still blank, and students are waiting"]
        with athena.db.session() as s:
            assert len(s.scalars(select(Case)).all()) == 1  # same session, same case

        body, headers = webhook(visitor(2, "Still blank, and students are waiting", ago_s=120))  # the late webhook
        assert client.post("/webhooks/chat", content=body, headers=headers).json()["duplicates"] == 1
        assert await athena.poll_connectors(force=True) == 0
    assert len(inbound(athena)) == 2  # operator replies, notes, files, and week-old messages were never taken


async def test_polls_every_five_minutes_by_default(tmp_path):
    athena, crisp, fake = build(tmp_path)
    assert crisp.poll_seconds == 300 and "intake" in crisp.capabilities


async def test_without_the_flag_it_is_webhook_only(tmp_path):
    athena, crisp, fake = build(tmp_path, history=False)
    assert crisp.capabilities == frozenset({"deliver", "webhook"}) and crisp.tools() == []
    assert await athena.poll_connectors(force=True) == 0 and fake.requests == []
    assert "chat_get_conversation" not in athena.toolbox.tools


async def test_history_and_note_tools(tmp_path):
    athena, crisp, fake = build(tmp_path)
    await athena.start()
    tools = athena.toolbox.tools
    with pytest.raises(ValueError, match="isn't one of your cases"):  # a conversation Athena doesn't hold
        await tools["chat_get_conversation"].handler({"session_id": "session_1"}, ToolContext())
    with pytest.raises(ValueError, match="isn't one of your cases"):
        await tools["chat_add_note"].handler({"session_id": "session_1", "note": "x"}, ToolContext())
    hold_case(athena, "chat", "session_1")
    assert tools["chat_get_conversation"].level == 0 and tools["chat_add_note"].level == 1
    out = await athena.toolbox.call("chat_get_conversation", {"session_id": "session_1"}, ToolContext())
    data = json.loads(out.content)
    assert [m["from"] for m in data["messages"]] == ["user", "note", "operator", "user", "user", "user"]
    assert data["messages"][1]["body"] == "Checking the CDN" and data["messages"][0]["untrusted"] is True
    assert data["messages"][1]["untrusted"] is False and data["messages"][0]["at"].endswith("+00:00")
    out = await athena.toolbox.call("chat_get_conversation", {"session_id": "session_1", "limit": 2}, ToolContext())
    assert len(json.loads(out.content)["messages"]) == 2

    out = await athena.toolbox.call("chat_add_note", {"session_id": "session_1", "note": "Escalated to the CDN team"}, ToolContext())
    assert "Private note" in out.content and not out.is_error
    sent = json.loads(fake.requests[-1].content)
    assert sent == {"type": "note", "from": "operator", "origin": "chat", "content": "Escalated to the CDN team"}
    await athena.stop()


async def test_delivery_posts_an_operator_message(tmp_path):
    athena, crisp, fake = build(tmp_path)
    ref = await crisp.deliver(Delivery(draft_id="d", kind="reply", body="Fixed!", idempotency_key="d:r1", thread_ref="session_1"))
    assert ref == "999" and json.loads(fake.requests[-1].content)["type"] == "text"
    with pytest.raises(RuntimeError, match="session_not_found"):  # Crisp says no in the body, with a 200
        await crisp.deliver(Delivery(draft_id="d", kind="reply", body="x", idempotency_key="d:r2", thread_ref="gone"))


async def test_bad_signatures_are_refused(tmp_path):
    athena, crisp, fake = build(tmp_path)
    body, headers = webhook(visitor(9, "hi"))
    with pytest.raises(PermissionError):
        await crisp.handle_webhook(body, {**headers, "x-crisp-signature": "0" * 64})


async def test_a_signed_payload_for_another_website_or_none_is_refused(tmp_path):
    athena, crisp, fake = build(tmp_path)
    for website in ("web_other", None):
        body, headers = webhook(visitor(9, "hi"), website=website)
        with pytest.raises(ValueError, match="Crisp website"):
            await crisp.handle_webhook(body, headers)
    body, headers = webhook(visitor(9, "hi"))
    assert len(await crisp.handle_webhook(body, headers)) == 1


async def test_a_run_on_a_case_reads_and_notes_only_that_customers_conversations_about_its_product(tmp_path):
    from athena.db import Customer

    athena, crisp, fake = build(tmp_path)
    await athena.start()
    try:
        with athena.db.session() as s:
            priya, sam = Customer(org_id="test", email="priya@example.com"), Customer(org_id="test", email="sam@example.com")
            s.add_all([priya, sam])
            s.flush()
            priya_id, sam_id = priya.id, sam.id
        mine = hold_case(athena, "chat", "session_mine", customer_id=priya_id, product_id="prd_klasio")
        hold_case(athena, "chat", "session_1", customer_id=sam_id, product_id="prd_dokan")  # another customer and product
        tools = athena.toolbox.tools
        ctx = ToolContext(origin="proactive", case_id=mine)  # the draft run a customer's message can steer
        with pytest.raises(ValueError, match="isn't one of your cases"):
            await tools["chat_get_conversation"].handler({"session_id": "session_1"}, ctx)
        with pytest.raises(ValueError, match="isn't one of your cases"):
            await tools["chat_add_note"].handler({"session_id": "session_1", "note": "x"}, ctx)
        hold_case(athena, "chat", "session_1", customer_id=priya_id, product_id="prd_klasio")  # Priya's earlier chat
        assert json.loads((await athena.toolbox.call("chat_get_conversation", {"session_id": "session_1"}, ctx)).content)["messages"]
    finally:
        await athena.stop()


def operator(fp: int, text: str, *, ago_s: int, session: str = "session_1", **extra: Any) -> dict[str, Any]:
    return {"session_id": session, "type": "text", "from": "operator", "content": text, "fingerprint": fp,
            "timestamp": NOW_MS - ago_s * 1000, "user": {"nickname": "Tyler", "user_id": "op_1"}, **extra}


def only_case(athena) -> Case:
    with athena.db.session() as s:
        return s.scalars(select(Case)).one()


async def test_a_reply_written_in_crisp_ends_the_wait_and_a_later_message_starts_it_again(tmp_path):
    athena, crisp, fake = build(tmp_path)
    fake.messages["session_1"] = [visitor(1, "My course page is blank", ago_s=600)]
    await athena.poll_connectors(force=True)
    assert only_case(athena).waiting_since is not None

    fake.conversations = []  # read by the operator, so it is no longer unread
    fake.messages["session_1"].append(operator(60, "Fixed, please reload", ago_s=300))
    fake.recent = [{"session_id": "session_1", "updated_at": 1, "state": "unresolved"}]
    await athena.poll_connectors(force=True)
    case = only_case(athena)
    assert case.waiting_since is None and case.first_response_at is not None and case.last_reply_by == "Tyler"
    with athena.db.session() as s:
        assert [m.body for m in s.scalars(select(Message).where(Message.direction == "outbound"))] == [""]  # who and when only

    asked = len(fake.requests)
    await athena.poll_connectors(force=True)
    assert not [r for r in fake.requests[asked:] if r.url.path.endswith("/messages")]  # unchanged: not read again

    fake.messages["session_1"].append(visitor(5, "Still broken", ago_s=30))  # opened by someone, never answered
    fake.recent = [{"session_id": "session_1", "updated_at": 2, "state": "unresolved"}]
    await athena.poll_connectors(force=True)
    assert only_case(athena).waiting_since is not None and inbound(athena)[-1] == "Still broken"


async def test_a_chat_resolved_in_crisp_closes_here_and_an_old_backlog_is_worked_off(tmp_path):
    athena, crisp, fake = build(tmp_path)
    fake.conversations = []
    for i in range(12):
        hold_case(athena, "chat", f"old_{i}")
        fake.messages[f"old_{i}"] = [visitor(100 + i, "Hi", ago_s=9 * 24 * 3600, session=f"old_{i}")]
        fake.details[f"old_{i}"] = {"session_id": f"old_{i}", "updated_at": 5, "state": "resolved"}
    del fake.details["old_0"]  # deleted in Crisp
    for expected in (9, 11, 11):
        await athena.poll_connectors(force=True)
        with athena.db.session() as s:
            assert len(s.scalars(select(Case).where(Case.status == "closed")).all()) == expected
    assert inbound(athena) == []  # last week's messages aren't taken as new


async def test_a_chat_opened_but_not_answered_is_taken_and_an_answered_one_is_not(tmp_path):
    athena, crisp, fake = build(tmp_path)
    fake.conversations = []
    fake.messages = {"read": [visitor(7, "Anyone there?", session="read")],
                     "done": [visitor(8, "Hello", ago_s=500, session="done"), operator(9, "Hi!", ago_s=400, session="done")]}
    fake.recent = [{"session_id": s, "updated_at": NOW_MS, "state": "unresolved"} for s in ("read", "done")]
    await athena.poll_connectors(force=True)
    assert only_case(athena).thread_ref == "read" and inbound(athena) == ["Anyone there?"]


async def test_an_automated_message_is_no_reply(tmp_path):
    athena, crisp, fake = build(tmp_path)
    fake.messages["session_1"] = [visitor(1, "Help", ago_s=600), operator(61, "We usually answer in 5 min", ago_s=590, automated=True),
                                   {**operator(62, "", ago_s=580), "type": "event", "content": {"namespace": "state:resolved"}},
                                   {**operator(63, "", ago_s=570), "type": "picker", "content": {"id": "topic"}}]
    fake.recent = [{"session_id": "session_1", "updated_at": 1, "state": "unresolved"}]
    await athena.poll_connectors(force=True)
    case = only_case(athena)
    assert case.waiting_since is not None and case.first_response_at is None


async def test_the_visitor_sees_the_person_and_an_acknowledgment_keeps_them_waiting(tmp_path):
    from athena.agent_setup import save_link
    from athena.db import Draft, Outbound, now

    athena, crisp, fake = build(tmp_path)
    save_link(athena.db, "agent", "chat", kind="crisp", by="agent", external_id="op_1", name="Tyler Sebastian", verified_at=now())
    crisp._operators = [{"user_id": "op_1", "avatar": "https://x/tyler.png"}]
    await crisp.deliver(Delivery(draft_id="d", kind="reply", body="Hi", idempotency_key="k", thread_ref="session_1", meta={"approved_by": "agent"}))
    await crisp.deliver(Delivery(draft_id="d", kind="reply", body="Hi", idempotency_key="k", thread_ref="session_1", meta={"approved_by": "lead"}))
    posted = [json.loads(r.content) for r in fake.requests if r.method == "POST"]
    assert posted[0]["user"] == {"nickname": "Tyler", "avatar": "https://x/tyler.png"} and "user" not in posted[1]

    fake.messages["session_1"] = [visitor(1, "Help", ago_s=600), operator(999, "I'm looking into it", ago_s=500)]
    fake.recent = [{"session_id": "session_1", "updated_at": 1, "state": "unresolved"}]
    with athena.db.session() as s:
        s.add(Draft(id="drf_ack", thread_key="x", kind="ack", revision=1, connector="chat", body="", content_hash="", created_by="x"))
        s.flush()
        s.add(Outbound(draft_id="drf_ack", idempotency_key="a", connector="chat", status="sent", provider_ref="999"))
    await athena.poll_connectors(force=True)
    assert only_case(athena).waiting_since is not None


async def test_a_chat_closes_from_the_card_after_athenas_own_first_reply_but_not_after_a_teammates(tmp_path):
    from datetime import timedelta

    from athena import card_actions
    from athena.db import Draft, Outbound, now

    athena, crisp, fake = build(tmp_path, card_actions=True)
    fake.messages["session_1"] = [visitor(1, "Buy followers", ago_s=600)]
    await athena.poll_connectors(force=True)
    c = only_case(athena)
    d = await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="reply", body="Hi.", case_id=c.id))
    resolved: list[str] = []

    async def resolve(session: str) -> None:
        resolved.append(session)

    crisp.api.resolve = resolve
    with athena.db.session() as s:
        # They wrote, the draft went on the card, and then the first reply went out.
        s.get(Case, c.id).last_inbound_at = now() - timedelta(minutes=10)
        s.get(Draft, d.id).created_at = now() - timedelta(minutes=5)
        s.add(Draft(id="drf_ack", thread_key="x", kind="ack", revision=1, connector="chat", body="", content_hash="", created_by="x",
                    case_id=c.id, status="sent"))
        s.flush()
        s.add(Outbound(draft_id="drf_ack", idempotency_key="a", connector="chat", status="sent", provider_ref="999"))
    d, lead = athena.dispatcher.get(d.id), athena.identity.get("lead")
    ack, teammate = operator(999, "I'm looking into it", ago_s=60), operator(61, "Hello!", ago_s=30)
    fake.messages["session_1"] += [ack, teammate]
    with pytest.raises(card_actions.Refused, match="someone replied in Crisp"):
        await card_actions.close_without_reply(athena, d.id, d.revision, lead, "close_spam", via="slack")
    assert resolved == [] and athena.dispatcher.get(d.id).status == "pending"
    fake.messages["session_1"].remove(teammate)
    await card_actions.close_without_reply(athena, d.id, d.revision, lead, "close_spam", via="slack")
    assert resolved == ["session_1"] and only_case(athena).status == "closed"
