"""Companion services (PRD R4): n8n and Uptime Kuma bundled or connected, secrets masked, Kuma monitors via the dispatcher."""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from athena.accounts import AccountError
from athena.db import Product
from athena.runtime import Athena
from athena.tooling import ToolContext
from athena.web.app import create_app

from conftest import FakeClient, make_config

KUMA_PASSWORD = "kuma-admin-password-42"


class FakeKuma:
    def __init__(self) -> None:
        self.added: list[tuple[str, str]] = []
        self.closed = 0

    async def add_monitor(self, *, name: str, url: str, interval: int = 60) -> str:
        self.added.append((name, url))
        return str(len(self.added))

    async def close(self) -> None:
        self.closed += 1


@pytest.fixture
def athena(tmp_path, monkeypatch) -> Athena:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    a = Athena(make_config(tmp_path, features={"companion_services": True}, products=["Klasio"]), client=FakeClient([]))
    with a.db.session() as s:
        product = s.query(Product).one()
        product.settings = {"website": "https://klasio.example.com", "docs_url": "https://docs.klasio.example.com",
                            "app": "https://app.klasio.example.com", "changelog": "https://klasio.example.com/changelog"}
    return a


def kuma_on(athena: Athena) -> FakeKuma:
    athena.services.save("uptime_kuma", by="lead", mode="existing", url="https://kuma.example.com",
                         values={"username": "admin", "password": KUMA_PASSWORD})
    fake = FakeKuma()
    athena.kuma.client_factory = lambda cfg: fake
    return fake


def test_services_store_secrets_encrypted_and_show_them_masked(athena):
    row = athena.services.save("n8n", by="lead", mode="bundled", values={"api_key": "n8n_api_0123456789abcdef"})
    assert row["url"] == "http://n8n:5678" and row["secrets"] == {"api_key": "••••cdef"} and row["connected"]
    raw = json.dumps(athena.db.kv_get("services", "n8n"))
    assert "n8n_api_0123456789abcdef" not in raw and "f1:" in raw
    athena.services.save("n8n", by="lead", mode="bundled", values={"api_key": "••••cdef"})  # sent back masked: kept
    assert athena.services.get("n8n")["api_key"] == "n8n_api_0123456789abcdef"
    with pytest.raises(AccountError, match="URL"):
        athena.services.save("uptime_kuma", by="lead", mode="existing")
    with pytest.raises(AccountError, match="no setting"):
        athena.services.save("n8n", by="lead", mode="bundled", values={"password": "x"})
    with pytest.raises(AccountError, match="unknown service"):
        athena.services.save("grafana", by="lead", mode="off")
    off = athena.services.save("n8n", by="lead", mode="off")
    assert not off["connected"]


def test_services_api_is_for_admins_and_operators(athena):
    athena.config.reviewer("cto").role = "admin"  # without accounts, roles come from athena.yaml
    with TestClient(create_app(athena, run_loop=False)) as c:
        assert c.get("/api/services", auth=("agent", "agent-token")).status_code == 403  # a Support engineer
        assert c.get("/api/services", auth=("cto", "cto-token")).status_code == 200
        r = c.put("/api/services/uptime_kuma", auth=("cto", "cto-token"),
                  json={"mode": "existing", "url": "https://kuma.example.com", "settings": {"username": "admin", "password": KUMA_PASSWORD}})
        assert r.status_code == 200 and KUMA_PASSWORD not in r.text and r.json()["secrets"]["password"].startswith("••••")
        assert c.put("/api/services/nope", auth=("cto", "cto-token"), json={"mode": "off"}).status_code == 404
        page = c.get("/settings/services", auth=("cto", "cto-token"))
        assert page.status_code == 200 and KUMA_PASSWORD not in page.text


def test_kuma_monitors_are_proposed_then_created_through_the_dispatcher(athena):
    fake = kuma_on(athena)
    pid = athena.products.all()[0].id
    with TestClient(create_app(athena, run_loop=False)) as c:
        proposal = c.get(f"/api/products/{pid}/monitors", auth=("lead", "lead-token")).json()
        assert proposal["connected"] and {m["kind"] for m in proposal["monitors"]} == {"website", "docs", "app"}
        r = c.post(f"/api/products/{pid}/monitors", auth=("lead", "lead-token"),
                   json={"urls": ["https://klasio.example.com", "https://docs.klasio.example.com"]})
        assert r.status_code == 202 and r.json()["draft"]["kind"] == "action" and r.json()["draft"]["level"] == 2
        assert r.json()["draft"]["status"] == "sent"  # L2 is within auto_allowed_up_to by default: policy ran it
        assert fake.added == [("Klasio website", "https://klasio.example.com"), ("Klasio docs", "https://docs.klasio.example.com")]
        again = c.get(f"/api/products/{pid}/monitors", auth=("lead", "lead-token")).json()["monitors"]
        assert {m["url"] for m in again if m["exists"]} == {"https://klasio.example.com", "https://docs.klasio.example.com"}
        assert c.post(f"/api/products/{pid}/monitors", auth=("lead", "lead-token"),
                      json={"urls": ["https://evil.example.com"]}).status_code == 422
        assert c.post(f"/api/products/{pid}/monitors", auth=("agent", "agent-token"), json={"urls": []}).status_code == 403


def test_a_stricter_policy_waits_for_a_reviewer(athena):
    fake = kuma_on(athena)
    athena.config.policy.auto_allowed_up_to = 1
    pid = athena.products.all()[0].id
    draft = asyncio.run(athena.kuma.request(pid, ["https://app.klasio.example.com"], by="lead"))
    assert draft.status == "pending" and fake.added == []
    asyncio.run(athena.dispatcher.approve(draft.id, "lead", revision=draft.revision, content_hash=draft.content_hash))
    assert fake.added == [("Klasio app", "https://app.klasio.example.com")]


def test_the_tool_only_monitors_the_products_own_urls(athena):
    fake = kuma_on(athena)
    pid = athena.products.all()[0].id
    out = asyncio.run(athena.toolbox.call("uptime_kuma_add_monitors",
                                          {"product_id": pid, "monitors": [{"name": "x", "url": "http://10.0.0.5:8080/admin"}]},
                                          ToolContext(origin="proactive")))
    assert fake.added == [] and ("not URLs of product" in out.content or out.queued_draft)


def test_kuma_needs_to_be_connected(athena):
    pid = athena.products.all()[0].id
    with pytest.raises(AccountError, match="connect Uptime Kuma"):
        asyncio.run(athena.kuma.request(pid, ["https://klasio.example.com"], by="lead"))


def test_without_the_flag_there_are_no_services(tmp_path):
    a = Athena(make_config(tmp_path), client=FakeClient([]))
    assert a.services is None and a.kuma is None and "uptime_kuma_add_monitors" not in a.toolbox.tools
    with TestClient(create_app(a, run_loop=False)) as c:
        assert c.get("/api/services", auth=("cto", "cto-token")).status_code == 404
