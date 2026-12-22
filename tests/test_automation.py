"""Routine work at set levels: n8n workflow tools behind the approval gate, and per-product action levels."""

from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena.automation.levels import LevelError
from athena.automation.n8n import N8nError
from athena.db import Draft, Outbound
from athena.dispatch import DispatchError
from athena.runtime import Athena
from athena.tooling import ToolContext
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event

REFUND = {"name": "refund", "description": "Refund the customer's last payment through the billing system.",
          "url": "https://n8n.example.com/webhook/refund", "level": 4, "changes_customer_data": True, "product": "klasio",
          "auth_header": "X-N8N-Token", "secret_env": "ATHENA_N8N_REFUND_TOKEN",
          "input_schema": {"type": "object", "properties": {"order_id": {"type": "string"}, "reason": {"type": "string"}},
                           "required": ["order_id"]}}
LOOKUP = {"name": "licence_lookup", "description": "Look up a customer's licence status and plan by email.",
          "url": "https://n8n.example.com/webhook/licence", "level": 1,
          "input_schema": {"type": "object", "properties": {"email": {"type": "string"}}, "required": ["email"]}}


class FakeN8n:
    def __init__(self) -> None:
        self.calls: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if request.url.path.endswith("/licence"):
            return httpx.Response(200, json={"plan": "LTD tier 3", "status": "active", "key": "sk_live_abcdefghijklmnopqrstuvwx"})
        return httpx.Response(200, json={"refunded": True, "amount": "49.00"})


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("ATHENA_N8N_REFUND_TOKEN", "n8n-secret")
    cfg = make_config(tmp_path, products=["Klasio", "Other"], features={"n8n_tools": True, "product_levels": True})
    athena = Athena(cfg, client=FakeClient([]))
    fake = FakeN8n()
    athena.n8n.transport = httpx.MockTransport(fake)
    return athena, fake


async def case_on(athena: Athena, product: str, thread: str = "t1") -> str:
    return (await athena.ingest(message_event(thread=thread, key=thread, product=product))).case_id


# ----- registering workflows ----------------------------------------------------------

def test_workflow_registration_is_validated(setup):
    athena, _ = setup
    with pytest.raises(N8nError, match="L4 at least"):
        athena.n8n.save({**REFUND, "level": 3}, actor="test")
    with pytest.raises(N8nError, match="NAME of an environment variable"):
        athena.n8n.save({**REFUND, "secret_env": "n8n-secret-value"}, actor="test")
    with pytest.raises(N8nError, match="no credentials in the URL"):
        athena.n8n.save({**LOOKUP, "url": "https://user:pw@n8n.example.com/webhook/x"}, actor="test")
    with pytest.raises(N8nError, match="lowercase"):
        athena.n8n.save({**LOOKUP, "name": "Licence Lookup"}, actor="test")
    with pytest.raises(N8nError, match="unknown field"):
        athena.n8n.save({**LOOKUP, "token": "x"}, actor="test")
    tool = athena.n8n.save(LOOKUP, actor="test")
    assert tool.input_schema["additionalProperties"] is False and "n8n_licence_lookup" in athena.toolbox.tools
    with pytest.raises(N8nError, match="already exists"):
        athena.n8n.save(LOOKUP, actor="test")


async def test_a_refund_runs_only_after_an_l4_approval(setup):
    athena, fake = setup
    athena.n8n.save(REFUND, actor="test")
    case_id = await case_on(athena, "Klasio")
    out = await athena.toolbox.call("n8n_refund", {"order_id": "A-1001", "reason": "double charge"},
                                    ToolContext(origin="proactive", case_id=case_id))
    assert out.queued_draft and "has NOT run" in out.content and fake.calls == []
    draft = athena.dispatcher.get(out.queued_draft)
    assert draft.kind == "action" and draft.required_level == 4 and draft.action["input"]["order_id"] == "A-1001"

    with pytest.raises(DispatchError, match="may not approve L4"):
        await athena.dispatcher.approve(draft.id, "agent", revision=draft.revision, content_hash=draft.content_hash)
    assert fake.calls == []
    await athena.dispatcher.approve(draft.id, "lead", revision=draft.revision, content_hash=draft.content_hash)
    [call] = fake.calls
    body = json.loads(call.content)
    assert call.headers["X-N8N-Token"] == "n8n-secret" and call.headers["X-Athena-Idempotency-Key"] == f"{draft.id}:r1"
    assert body["input"] == {"order_id": "A-1001", "reason": "double charge"} and body["case_id"] == case_id
    assert body["approval"] == {"draft_id": draft.id, "revision": 1}
    await athena.dispatcher.execute(draft.id, actor="lead")  # a second execute never runs it twice
    assert len(fake.calls) == 1
    with athena.db.session() as s:
        assert s.scalars(select(Outbound).where(Outbound.draft_id == draft.id)).one().status == "sent"


async def test_a_low_level_lookup_runs_directly_and_is_redacted(setup):
    athena, fake = setup
    athena.n8n.save(LOOKUP, actor="test")
    case_id = await case_on(athena, "Other")
    out = await athena.toolbox.call("n8n_licence_lookup", {"email": "priya@example.com"}, ToolContext(case_id=case_id))
    assert not out.is_error and out.queued_draft is None and "LTD tier 3" in out.content
    assert "sk_live_abcdefghijklmnopqrstuvwx" not in out.content  # tool output is redacted before the model sees it
    bad = await athena.toolbox.call("n8n_licence_lookup", {"email": "x", "extra": 1}, ToolContext(case_id=case_id))
    assert bad.is_error and "unknown field" in bad.content


async def test_a_product_tool_refuses_other_products(setup):
    athena, fake = setup
    athena.n8n.save({**LOOKUP, "product": "klasio"}, actor="test")
    other = await case_on(athena, "Other")
    out = await athena.toolbox.call("n8n_licence_lookup", {"email": "a@b.c"}, ToolContext(case_id=other))
    assert out.is_error and "only for its product" in out.content and fake.calls == []


async def test_off_without_the_flag(tmp_path):
    athena = Athena(make_config(tmp_path, products=["Klasio"]), client=FakeClient([]))
    athena.n8n.save(LOOKUP, actor="test")  # stored, but not a tool until the flag is on
    assert "n8n_licence_lookup" not in athena.toolbox.tools
    athena.config.features["n8n_tools"] = True
    athena.n8n.reload()
    assert "n8n_licence_lookup" in athena.toolbox.tools


# ----- per-product levels -------------------------------------------------------------

async def test_a_product_override_moves_a_tool_behind_approval(setup):
    athena, _ = setup
    klasio, other = athena.products.resolve("klasio"), athena.products.resolve("other")
    athena.levels.set(klasio.id, "add_note", 3, actor="lead", note="Notes on Klasio cases are reviewed")
    k_case, o_case = await case_on(athena, "Klasio"), await case_on(athena, "Other", "t2")
    queued = await athena.toolbox.call("add_note", {"case_id": k_case, "note": "x"}, ToolContext(case_id=k_case))
    direct = await athena.toolbox.call("add_note", {"case_id": o_case, "note": "x"}, ToolContext(case_id=o_case))
    assert queued.queued_draft and athena.dispatcher.get(queued.queued_draft).required_level == 3
    assert direct.content == "Note added."
    assert other.id != klasio.id


async def test_customer_messages_and_privileged_actions_keep_their_floor(setup):
    athena, _ = setup
    athena.config.policy.auto_acknowledge = True
    athena.n8n.save(REFUND, actor="test")
    klasio = athena.products.resolve("klasio")
    with pytest.raises(LevelError, match="can't go below L3"):
        athena.levels.set(klasio.id, "draft:reply", 2, actor="lead")
    with pytest.raises(LevelError, match="can't go below L4"):
        athena.levels.set(klasio.id, "n8n_refund", 3, actor="lead")
    with pytest.raises(LevelError, match="unknown action"):
        athena.levels.set(klasio.id, "draft:nope", 3, actor="lead")
    athena.levels.set(klasio.id, "draft:ack", 3, actor="lead")  # routine work can be raised
    athena.levels.set(klasio.id, "draft:reply", 4, actor="lead")

    case_id = await case_on(athena, "Klasio")
    with athena.db.session() as s:
        ack = s.scalars(select(Draft).where(Draft.case_id == case_id, Draft.kind == "ack")).one()
    assert ack.required_level == 3 and ack.status == "pending"  # the auto-ack now waits for a reviewer
    reply = athena.dispatcher.create_draft(kind="reply", body="We refunded you.", case_id=case_id)
    assert reply.required_level == 4
    with pytest.raises(DispatchError, match="may not approve L4"):
        await athena.dispatcher.approve(reply.id, "agent", revision=reply.revision, content_hash=reply.content_hash)

    row = athena.levels.set(klasio.id, "draft:reply", None, actor="lead")
    assert row["override"] is None and row["effective"] == 3


async def test_a_dev_issue_draft_cannot_go_below_the_level_it_is_filed_at(setup):
    athena, _ = setup
    klasio = athena.products.resolve("Klasio")
    assert athena.levels.catalog()["draft:dev_issue"] == 3  # escalate_to_engineering drafts at L3
    with pytest.raises(LevelError, match="can't go below L3"):
        athena.levels.set(klasio.id, "draft:dev_issue", 2, actor="lead")


async def test_overrides_are_ignored_while_the_flag_is_off(setup):
    athena, _ = setup
    klasio = athena.products.resolve("klasio")
    athena.levels.set(klasio.id, "draft:reply", 4, actor="lead")
    athena.config.features["product_levels"] = False
    case_id = await case_on(athena, "Klasio")
    assert athena.dispatcher.create_draft(kind="reply", body="Hi", case_id=case_id).required_level == 3


def test_api(setup):
    athena, _ = setup
    lead, agent = ("lead", "lead-token"), ("agent", "agent-token")
    with TestClient(create_app(athena, run_loop=False)) as client:
        assert client.post("/api/n8n-tools", json=LOOKUP, auth=agent).status_code == 403
        created = client.post("/api/n8n-tools", json=LOOKUP, auth=lead)
        assert created.status_code == 201 and created.json()["tool"] == "n8n_licence_lookup"
        assert client.post("/api/n8n-tools", json={**REFUND, "level": 2}, auth=lead).status_code == 400
        assert client.patch("/api/n8n-tools/licence_lookup", json={"enabled": False}, auth=lead).json()["enabled"] is False
        assert "n8n_licence_lookup" not in athena.toolbox.tools
        assert [t["name"] for t in client.get("/api/n8n-tools", auth=agent).json()] == ["licence_lookup"]
        assert client.delete("/api/n8n-tools/licence_lookup", auth=lead).status_code == 204

        table = {r["action"]: r for r in client.get("/api/levels/products/klasio", auth=agent).json()}
        assert table["draft:reply"] == {**table["draft:reply"], "default": 3, "floor": 3, "effective": 3, "customer_message": True}
        assert client.put("/api/levels/products/klasio", json={"action": "draft:reply", "level": 1}, auth=lead).status_code == 400
        assert client.put("/api/levels/products/klasio", json={"action": "add_note", "level": 3}, auth=agent).status_code == 403
        ok = client.put("/api/levels/products/klasio", json={"action": "add_note", "level": 3, "note": "review notes"}, auth=lead)
        assert ok.status_code == 200 and ok.json()["effective"] == 3
