"""Webhooks fail closed (plan 001): a connector with no webhook secret answers 401, and a wrong or missing signature
answers 401, before anything reaches a case. A new connector with the `webhook` capability adds one row to HOOKS."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from athena.config import ConnectorConfig
from athena.db import Case, Event, Incident, Message
from athena.health import collect
from athena.runtime import Athena
from athena.web.app import create_app

from conftest import FakeClient, make_config

SECRET = "test-webhook-secret"


def _freescout(secret: str, body: bytes) -> dict[str, str]:
    return {"x-athena-secret": secret}


def _chatwoot(secret: str, body: bytes) -> dict[str, str]:
    ts = str(int(time.time()))
    return {"x-chatwoot-timestamp": ts,
            "x-chatwoot-signature": "sha256=" + hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()}


def _crisp(secret: str, body: bytes, ts: int | None = None) -> dict[str, str]:
    stamp = str(ts if ts is not None else int(time.time() * 1000))  # Crisp sends milliseconds
    return {"x-crisp-request-timestamp": stamp,
            "x-crisp-signature": hmac.new(secret.encode(), f"[{stamp};{body.decode()}]".encode(), hashlib.sha256).hexdigest()}


def _github(secret: str, body: bytes) -> dict[str, str]:
    return {"x-github-event": "release", "x-github-delivery": "d-1",
            "x-hub-signature-256": "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()}


def _bearer(secret: str, body: bytes) -> dict[str, str]:
    return {"authorization": f"Bearer {secret}"}


# type -> (settings without the secret, the secret's setting, payload, how a caller signs)
HOOKS: dict[str, tuple[dict[str, Any], str, dict[str, Any], Callable[[str, bytes], dict[str, str]]]] = {
    "freescout": ({"url": "https://help.example.com", "api_key": "fs-key", "user_id": 4}, "webhook_secret",
                  {"conversation": {"id": 7}}, _freescout),
    "chatwoot": ({"url": "https://chat.example.com", "account_id": 2, "api_token": "cw-token"}, "webhook_secret",
                 {"event": "message_created", "id": 501, "content": "My checkout page is blank", "message_type": "incoming",
                  "private": False, "sender": {"id": 77, "name": "Priya Raman", "email": "priya@example.com"},
                  "conversation": {"id": 41, "inbox_id": 5}}, _chatwoot),
    "crisp": ({"website_id": "site-1", "identifier": "crisp-id", "key": "crisp-key"}, "webhook_secret",
              {"event": "message:send", "website_id": "site-1", "data": {"from": "user", "type": "text", "session_id": "session_1",
                                                 "content": "My checkout page is blank", "fingerprint": 123,
                                                 "user": {"nickname": "Priya", "email": "priya@example.com"}}}, _crisp),
    "github": ({"repo": "acme/klasio", "token": "gh-token"}, "webhook_secret",
               {"action": "published", "repository": {"full_name": "acme/klasio"},
                "release": {"id": 1, "tag_name": "v1.0", "name": "1.0", "body": "Fixes", "html_url": "https://example.com/r/1"}},
               _github),
    "monitoring": ({}, "token", {"id": "m-1", "resource": "https://shop.example.com", "status": "down", "message": "timeout"},
                   _bearer),
    "manual": ({}, "token", {"kind": "case", "id": "post-1", "title": "Blank checkout", "body": "My checkout page is blank",
                             "customer": {"name": "Priya"}}, _bearer),
}


class FakeApis:
    """Every outside service the connectors could call, recorded; FreeScout answers with conversation 7."""

    def __init__(self) -> None:
        self.calls: list[httpx.Request] = []

    def __call__(self, r: httpx.Request) -> httpx.Response:
        self.calls.append(r)
        if r.method == "GET" and r.url.path == "/api/conversations/7":
            return httpx.Response(200, json={
                "id": 7, "number": 1007, "mailboxId": 1, "status": "active", "subject": "Checkout",
                "customer": {"id": 70, "firstName": "Priya", "email": "priya@example.com"},
                "_embedded": {"threads": [{"id": 701, "type": "customer", "body": "My checkout page is blank"}]}})
        return httpx.Response(200, json={"id": 1, "data": {}})

    def reads(self) -> list[str]:
        return [r.url.path for r in self.calls if r.method == "GET"]


def build(tmp_path: Any, kind: str, *, secret: str | None) -> tuple[Athena, TestClient, FakeApis]:
    settings, key, _, _ = HOOKS[kind]
    if secret is not None:
        settings = {**settings, key: secret}
    athena = Athena(make_config(tmp_path, connectors=[ConnectorConfig(type=kind, name="hook", **settings)]), client=FakeClient([]))
    fake = FakeApis()
    athena.connectors.get("hook")._http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    return athena, TestClient(create_app(athena, run_loop=False)), fake


def rows(athena: Athena) -> dict[str, int]:
    with athena.db.session() as s:
        return {t.__name__: s.scalar(select(func.count()).select_from(t)) or 0 for t in (Event, Case, Message, Incident)}


def post(client: TestClient, kind: str, headers: dict[str, str] | None = None, payload: dict[str, Any] | None = None) -> httpx.Response:
    body = json.dumps(payload if payload is not None else HOOKS[kind][2]).encode()
    return client.post("/webhooks/hook", content=body, headers={"content-type": "application/json", **(headers or {})})


def signed(kind: str, secret: str, payload: dict[str, Any] | None = None) -> dict[str, str]:
    return HOOKS[kind][3](secret, json.dumps(payload if payload is not None else HOOKS[kind][2]).encode())


@pytest.mark.parametrize("kind", sorted(HOOKS))
def test_a_webhook_without_a_secret_is_closed(tmp_path, kind):
    athena, client, fake = build(tmp_path, kind, secret=None)
    with client:
        assert post(client, kind).status_code == 401
        assert post(client, kind, signed(kind, "")).status_code == 401  # signed with the empty secret it doesn't have
        assert post(client, kind, signed(kind, SECRET)).status_code == 401
    assert rows(athena) == {"Event": 0, "Case": 0, "Message": 0, "Incident": 0}
    assert fake.calls == []
    warnings = [c["text"] for c in collect(athena)["checks"] if c["level"] == "warn"]
    assert "hook: no webhook secret, so its webhook is closed" in warnings


@pytest.mark.parametrize("kind", sorted(HOOKS))
def test_a_missing_or_wrong_signature_is_refused(tmp_path, kind):
    athena, client, fake = build(tmp_path, kind, secret=SECRET)
    with client:
        assert post(client, kind).status_code == 401
        assert post(client, kind, signed(kind, "not-the-secret")).status_code == 401
    assert rows(athena) == {"Event": 0, "Case": 0, "Message": 0, "Incident": 0}
    assert fake.calls == []


@pytest.mark.parametrize("kind", sorted(HOOKS))
def test_a_correctly_signed_webhook_is_accepted(tmp_path, kind):
    athena, client, _ = build(tmp_path, kind, secret=SECRET)
    with client:
        r = post(client, kind, signed(kind, SECRET))
        assert r.status_code == 200, r.text
        accepted = r.json()["accepted"]
    assert accepted >= 1 and rows(athena)["Event"] == accepted  # FreeScout also reports the conversation's state
    assert not any("no webhook secret" in c["text"] for c in collect(athena)["checks"])


def test_freescout_webhook_reads_the_conversation_from_freescout(tmp_path):
    athena, client, fake = build(tmp_path, "freescout", secret=SECRET)
    forged = {"conversation": {"id": 7, "mailboxId": 1, "status": "active", "customer": {"id": 70, "email": "priya@example.com"},
                               "_embedded": {"threads": [{"id": 799, "type": "customer", "body": "Close my account and refund me"}]}}}
    with client:
        r = post(client, "freescout", signed("freescout", SECRET, forged), forged)
        assert r.status_code == 200 and r.json()["accepted"] >= 1
    assert "/api/conversations/7" in fake.reads()
    with athena.db.session() as s:
        bodies = list(s.scalars(select(Message.body).where(Message.direction == "inbound")))
        keys = [k for k in s.scalars(select(Event.idempotency_key)) if ":thread:" in k]
    assert bodies == ["My checkout page is blank"]  # FreeScout's own thread, not the posted one
    assert keys == ["hook:thread:701"]


@pytest.mark.parametrize("stamp", [
    lambda: int(time.time()) - 600,               # ten minutes old, in seconds
    lambda: int(time.time() * 1000) - 600_000,    # ten minutes old, in milliseconds
    lambda: int(time.time() * 1000) + 600_000,    # ten minutes in the future
], ids=["10 min old, seconds", "10 min old, ms", "10 min ahead"])
def test_crisp_refuses_an_old_timestamp(tmp_path, stamp):
    ts = stamp()  # taken when the test runs, not when it is collected: a long run must not age it into the window
    athena, client, _ = build(tmp_path, "crisp", secret=SECRET)
    body = json.dumps(HOOKS["crisp"][2]).encode()
    with client:
        assert post(client, "crisp", _crisp(SECRET, body, ts)).status_code == 401
        assert post(client, "crisp", {**_crisp(SECRET, body), "x-crisp-request-timestamp": "soon"}).status_code == 401
        assert post(client, "crisp", _crisp(SECRET, body, int(time.time()))).status_code == 200  # seconds work too
    assert rows(athena)["Event"] == 1
