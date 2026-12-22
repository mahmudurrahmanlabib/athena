"""n8n workflows as L4 tools per product, declared in athena.yaml (sprint task R, issue #105). n8n is faked with
httpx.MockTransport."""

from __future__ import annotations

import json
from urllib.parse import urlparse

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena import trace
from athena.config import N8nWorkflowConfig
from athena.connectors.slack import Slack
from athena.db import Message
from athena.dispatch import DispatchError
from athena.runtime import Athena
from athena.tooling import ToolContext
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event

SCHEMA = {"type": "object", "properties": {"order_id": {"type": "string"}, "reason": {"type": "string"}},
          "required": ["order_id"]}


def workflows() -> list[N8nWorkflowConfig]:
    out = []
    for product in ("FlyWP", "Klasio"):
        out.append(N8nWorkflowConfig(name="refund", product=product, url=f"https://n8n.example.com/webhook/{product.lower()}/refund",
                                     description=f"Refund the customer's last {product} payment through its billing.",
                                     input_schema=SCHEMA, auth_header="X-N8N-Token", secret_env="ATHENA_N8N_REFUND_TOKEN"))
    out.append(N8nWorkflowConfig(name="licence_reset", product="Klasio", url="https://n8n.example.com/webhook/klasio/licence",
                                 description="Reset a Klasio licence's activations so the customer can activate again.",
                                 input_schema={"type": "object", "properties": {"licence": {"type": "string"}}}))
    return out


@pytest.fixture
async def athena(tmp_path, monkeypatch):
    monkeypatch.setenv("ATHENA_N8N_REFUND_TOKEN", "n8n-secret")
    cfg = make_config(tmp_path, products=["FlyWP", "Klasio"], features={"n8n_tools": True})
    cfg.automation.n8n.workflows = workflows()
    cfg.web.public_url = "https://athena.example.com"
    a = Athena(cfg, client=FakeClient([]))
    a.n8n_calls = []

    def fake(r: httpx.Request) -> httpx.Response:
        a.n8n_calls.append(r)
        return httpx.Response(200, json={"accepted": True})

    a.n8n.transport = httpx.MockTransport(fake)
    await a.start(listen=False)
    yield a
    await a.stop()


async def test_declared_workflows_become_l4_tools_per_product(athena):
    tools = {n: t for n, t in athena.toolbox.tools.items() if n.startswith("n8n_")}
    assert set(tools) == {"n8n_refund_flywp", "n8n_refund_klasio", "n8n_licence_reset_klasio"}
    assert all(t.level == 4 for t in tools.values())
    assert "Only for Klasio cases" in tools["n8n_refund_klasio"].description
    # The next start changes nothing (no audit row per start).
    assert athena.n8n.sync_config() == ["refund_flywp", "refund_klasio", "licence_reset_klasio"]


async def test_an_l4_refund_is_queued_then_run_once_by_an_l4_reviewer_and_its_result_lands_on_the_case(athena):
    case_id = (await athena.ingest(message_event("Charged twice for order A-1001", product="Klasio"))).case_id
    out = await athena.toolbox.call("n8n_refund_klasio", {"order_id": "A-1001"}, ToolContext(origin="proactive", case_id=case_id))
    assert out.queued_draft and athena.n8n_calls == []  # queued, never run without a person
    d = athena.dispatcher.get(out.queued_draft)
    slack = Slack("slack", {"channel": "C1"}, athena.ctx)
    buttons = next(b for b in slack.blocks(athena.dispatcher.describe(d)) if b["type"] == "actions")["elements"]
    assert buttons[0]["text"]["text"] == "Run refund"  # a click runs it, and the button says so
    await athena.dispatcher.approve(d.id, "lead", revision=d.revision, content_hash=d.content_hash)
    await athena.dispatcher.execute(d.id, actor="lead")
    [call] = athena.n8n_calls  # once
    assert call.headers["X-Athena-Idempotency-Key"] == f"{d.id}:r1"
    body = json.loads(call.content)
    assert body["product"] == "Klasio" and body["input"] == {"order_id": "A-1001"}

    url = urlparse(body["callback_url"])
    assert url.netloc == "athena.example.com"
    client = TestClient(create_app(athena, run_loop=False))
    assert client.post(f"{url.path}?t=forged", json={"refunded": True}).status_code == 404
    r = client.post(f"{url.path}?{url.query}", json={"refunded": True, "amount": "49.00"})
    assert r.status_code == 200 and r.json()["said"] == "recorded"
    assert client.post(f"{url.path}?{url.query}", json={"refunded": True}).json()["said"] == "already recorded"
    with athena.db.session() as s:
        notes = [m.body for m in s.scalars(select(Message).where(Message.case_id == case_id, Message.author == "n8n"))]
    whats = [i["what"] for i in trace.build(athena, case_id)["items"]]
    assert "n8n workflow run: refund_klasio" in whats and "n8n workflow answered: n8n_refund_klasio" in whats
    assert notes == ['n8n n8n_refund_klasio result: {"refunded": true, "amount": "49.00"}']


async def test_a_product_workflow_is_refused_on_another_products_case(athena):
    case_id = (await athena.ingest(message_event("Refund please", thread="t2", key="k2", product="FlyWP"))).case_id
    out = await athena.toolbox.call("n8n_licence_reset_klasio", {"licence": "X"}, ToolContext(origin="proactive", case_id=case_id))
    d = athena.dispatcher.get(out.queued_draft)
    with pytest.raises(DispatchError, match="only for its product's cases"):
        await athena.dispatcher.approve(d.id, "lead", revision=d.revision, content_hash=d.content_hash)
    assert athena.n8n_calls == []
