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
            assert r.url.params["filter_unread"] == "1"
            return httpx.Response(200, json={"error": False, "reason": "resolved", "data": self.conversations})
        if r.method == "GET" and path.endswith("/messages"):
            return httpx.Response(200, json={"error": False, "data": self.messages.get(path.split("/")[2], [])})
        if r.method == "POST" and path == "/conversation/gone/message":
            return httpx.Response(200, json={"error": True, "reason": "session_not_found"})
        if r.method == "POST" and path.endswith("/message"):
            return httpx.Response(200, json={"error": False, "reason": "dispatched", "data": {"fingerprint": 999}})
        return httpx.Response(404, json={"error": True, "reason": "not_found"})


def build(tmp_path, *, history: bool = True) -> tuple[Athena, Any, FakeCrisp]:
    cfg = make_config(tmp_path, features={"crisp_history": history}, connectors=[ConnectorConfig(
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
