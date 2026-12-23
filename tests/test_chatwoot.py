from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from athena.config import ConnectorConfig
from athena.connectors.base import Delivery
from athena.db import Case, Customer
from athena.runtime import Athena
from athena.tooling import ToolContext
from athena.web.app import create_app

from conftest import FakeClient, hold_case, make_config

SECRET = "cw-secret"


def chatwoot_api(requests: list[httpx.Request]) -> httpx.MockTransport:
    def handler(r: httpx.Request) -> httpx.Response:
        requests.append(r)
        path = r.url.path
        if r.method == "POST" and path.endswith("/messages"):
            return httpx.Response(200, json={"id": 900 + len(requests), "content": json.loads(r.content)["content"]})
        if path == "/api/v1/accounts/2/conversations/41":
            return httpx.Response(200, json={"id": 41, "status": "open", "channel": "Channel::Email",
                                             "additional_attributes": {"mail_subject": "Backups failing"}})
        if path == "/api/v1/accounts/2/conversations/41/messages":
            return httpx.Response(200, json={"meta": {}, "payload": [
                {"id": 1, "content": "Backups fail since Monday", "message_type": 0, "private": False, "created_at": 1761728400},
                {"id": 2, "content": "Checking the cron logs", "message_type": 1, "private": True, "created_at": 1761728500},
                {"id": 3, "content": "Conversation was assigned to Sam", "message_type": 2, "private": False, "created_at": 1761728600},
            ]})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


@pytest.fixture
def setup(tmp_path):
    cfg = make_config(tmp_path, connectors=[ConnectorConfig(
        type="chatwoot", name="chat", url="https://chat.example.com/", account_id=2, api_token="cw-token", webhook_secret=SECRET)])
    athena = Athena(cfg, client=FakeClient([]))
    requests: list[httpx.Request] = []
    athena.connectors.get("chat")._http = httpx.AsyncClient(transport=chatwoot_api(requests))
    with TestClient(create_app(athena, run_loop=False)) as client:
        yield athena, client, requests


def message(**overrides: Any) -> dict[str, Any]:
    return {"event": "message_created", "id": 501, "content": "My checkout page is blank", "message_type": "incoming",
            "private": False, "content_type": "text", "inbox": {"id": 5, "name": "Website"}, "account": {"id": 2},
            "sender": {"id": 77, "name": "Priya Raman", "email": "priya@example.com"},
            "conversation": {"id": 41, "inbox_id": 5, "status": "open", "additional_attributes": {}}, **overrides}


def signed(payload: dict[str, Any], secret: str = SECRET, ts: int | None = None) -> tuple[bytes, dict[str, str]]:
    body = json.dumps(payload).encode()
    ts_s = str(ts if ts is not None else int(time.time()))
    sig = "sha256=" + hmac.new(secret.encode(), f"{ts_s}.".encode() + body, hashlib.sha256).hexdigest()
    return body, {"X-Chatwoot-Timestamp": ts_s, "X-Chatwoot-Signature": sig, "content-type": "application/json"}


def test_incoming_message_opens_a_case_and_acks_in_the_conversation(setup):
    athena, client, requests = setup
    athena.config.policy.auto_acknowledge = True
    body, headers = signed(message())
    r = client.post("/webhooks/chat", content=body, headers=headers)
    assert r.status_code == 200 and r.json()["accepted"] == 1
    with athena.db.session() as s:
        case = s.get(Case, r.json()["cases"][0])
        assert case.thread_ref == "41" and case.source == "chat"
        customer = s.get(Customer, case.customer_id)
        assert customer.email == "priya@example.com" and customer.external_ids == {"chat": "77"}
    [ack] = requests
    assert ack.method == "POST" and ack.url.path == "/api/v1/accounts/2/conversations/41/messages"
    assert ack.headers["api_access_token"] == "cw-token"
    sent = json.loads(ack.content)
    assert sent["message_type"] == "outgoing" and sent["private"] is False and case.id in sent["content"]

    assert client.post("/webhooks/chat", content=body, headers=headers).json()["duplicates"] == 1


@pytest.mark.parametrize("headers", [
    {},
    {"X-Chatwoot-Timestamp": "1", "X-Chatwoot-Signature": "sha256=00"},
    "wrong-secret",
    "stale",
])
def test_unsigned_forged_or_stale_webhooks_are_refused(setup, headers):
    _, client, requests = setup
    if headers == "wrong-secret":
        body, headers = signed(message(), secret="nope")
    elif headers == "stale":
        body, headers = signed(message(), ts=int(time.time()) - 3600)
    else:
        body = json.dumps(message()).encode()
    assert client.post("/webhooks/chat", content=body, headers=headers).status_code == 401
    assert requests == []


@pytest.mark.parametrize("payload", [
    message(message_type="outgoing"),           # an agent's (or Athena's own) reply
    message(private=True),                       # a private note
    message(event="conversation_status_changed"),
])
def test_only_customer_messages_become_cases(setup, payload):
    _, client, _ = setup
    body, headers = signed(payload)
    r = client.post("/webhooks/chat", content=body, headers=headers)
    assert r.status_code == 200 and r.json()["accepted"] == 0


async def test_inbox_filter_email_subject_and_attachments(tmp_path):
    athena = Athena(make_config(tmp_path, connectors=[ConnectorConfig(
        type="chatwoot", name="chat", url="https://chat.example.com", account_id=2, api_token="t", inbox_ids=[9],
        webhook_secret=SECRET)]), client=FakeClient([]))
    conn = athena.connectors.get("chat")

    async def post(payload: dict[str, Any]) -> list[Any]:
        body, headers = signed(payload)  # the webhook route lowercases header names before the connector sees them
        return await conn.handle_webhook(body, {k.lower(): v for k, v in headers.items()})

    assert await post(message()) == []
    [ev] = await post(message(
        inbox={"id": 9}, content=None, attachments=[{"file_type": "image"}],
        conversation={"id": 42, "additional_attributes": {"mail_subject": "Invoice question"}}))
    assert ev.payload["subject"] == "Invoice question" and ev.payload["thread_ref"] == "42"
    assert ev.payload["body"] == "[1 attachment(s) in Chatwoot]"


async def test_get_conversation_tool(setup):
    athena, _, requests = setup
    [tool] = athena.connectors.get("chat").tools()
    with pytest.raises(ValueError, match="isn't one of your cases"):  # a conversation Athena doesn't hold
        await tool.handler({"conversation_id": "41"}, ToolContext())
    hold_case(athena, "chat", "41")
    out = await tool.handler({"conversation_id": "41"}, ToolContext())
    assert out["untrusted"] is True and out["messages"][0]["untrusted"] is True
    assert out["subject"] == "Backups failing" and out["status"] == "open"
    assert [m["type"] for m in out["messages"]] == ["incoming", "note", "activity"]


async def test_deliver_needs_a_conversation(setup):
    athena, _, _ = setup
    with pytest.raises(ValueError):
        await athena.connectors.get("chat").deliver(Delivery(draft_id="d", kind="reply", body="x", idempotency_key="d:r1"))
