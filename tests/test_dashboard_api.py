"""The reviewer JSON API the Athena dashboard (athena-webui) reads."""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from athena.config import ConnectorConfig
from athena.db import AgentRun, Case
from athena.runtime import Athena
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event

LEAD = ("lead", "lead-token")
DOWN = {"heartbeat": {"status": 0, "msg": "timeout of 48000ms exceeded", "time": "2026-10-29 09:00:00"},
        "monitor": {"id": 7, "name": "shop", "url": "https://shop.example.com"}, "msg": "[shop] down"}


@pytest.fixture
def setup(tmp_path):
    cfg = make_config(tmp_path)
    cfg.connectors += [ConnectorConfig(type="monitoring", name="monitoring", token="mon-token")]
    athena = Athena(cfg, client=FakeClient([]))
    with TestClient(create_app(athena, run_loop=False)) as client:
        yield athena, client


def test_every_dashboard_endpoint_needs_a_reviewer(setup):
    _, client = setup
    for path in ("/api/inbox", "/api/incidents", "/api/knowledge", "/api/usage", "/api/status", "/api/cases"):
        assert client.get(path).status_code == 401, path


def test_inbox_cases_and_case_detail(setup):
    athena, client = setup
    case_id = asyncio.run(athena.ingest(message_event(body="Checkout returns 500"))).case_id
    d = athena.dispatcher.create_draft(kind="reply", body="Looking into it.", case_id=case_id)

    inbox = client.get("/api/inbox", auth=LEAD).json()
    assert inbox["pending_approvals"] == 1 and inbox["model_available"] is True
    row = inbox["cases"][0]
    assert (row["id"], row["customer_name"], row["customer_email"]) == (case_id, "Priya Raman", "priya@example.com")
    assert row["created_at"] and row["needs_attention"] is True

    assert [c["id"] for c in client.get("/api/cases", auth=LEAD).json()] == [case_id]
    detail = client.get(f"/api/cases/{case_id}", auth=LEAD).json()
    assert detail["case"]["id"] == case_id
    pending = detail["drafts_pending"][0]
    assert (pending["id"], pending["status"], pending["content_hash"]) == (d.id, "pending", d.content_hash)
    assert client.get("/api/cases/case_nope", auth=LEAD).status_code == 404

    drafts = client.get("/api/drafts", auth=LEAD).json()
    assert drafts[0]["created_at"] and drafts[0]["status"] == "pending" and "subject" in drafts[0]


def test_work_case_queues_or_says_why_not(setup):
    athena, client = setup
    case_id = asyncio.run(athena.ingest(message_event())).case_id
    with athena.db.session() as s:
        s.get(Case, case_id).needs_attention = False
    athena.brain.provider.mark_unavailable("no credentials")
    r = client.post(f"/api/cases/{case_id}/work", json={}, auth=LEAD)
    assert r.status_code == 202
    assert r.json()["queued"] is False and "no model access" in r.json()["reason"]
    with athena.db.session() as s:
        assert s.get(Case, case_id).needs_attention is True  # flagged for the next run
    assert client.post("/api/cases/case_nope/work", json={}, auth=LEAD).status_code == 404


def test_incidents_list_and_detail(setup):
    athena, client = setup
    client.post("/webhooks/monitoring", json=DOWN, headers={"Authorization": "Bearer mon-token"})
    rows = client.get("/api/incidents", auth=LEAD).json()
    assert len(rows) == 1 and rows[0]["status"] == "open"
    assert (rows[0]["resources_down"], rows[0]["resources_total"]) == (1, 1)
    detail = client.get(f"/api/incidents/{rows[0]['id']}", auth=LEAD).json()
    assert detail["resources"][0]["status"] == "down" and isinstance(detail["cases"], list)
    assert client.get("/api/incidents?status=resolved", auth=LEAD).json() == []
    assert len(client.get("/api/incidents?status=all", auth=LEAD).json()) == 1
    assert client.get("/api/incidents/inc_nope", auth=LEAD).status_code == 404


def test_knowledge_review(setup):
    athena, client = setup
    athena.products.sync(["Hosting", "Shop"])
    proposed = athena.knowledge.add("Clear the CDN cache", "Purge from the dashboard, then wait 2 minutes.",
                                    kind="procedure", status="proposed", product="Hosting")
    elsewhere = athena.knowledge.add("Shop CDN cache", "Shop pages cache for an hour.", kind="procedure", status="verified", product="Shop")
    rows = client.get("/api/knowledge", auth=LEAD).json()
    assert [k["id"] for k in rows] == [proposed.id] and rows[0]["status"] == "proposed" and rows[0]["product"] == "Hosting"
    assert client.post(f"/api/knowledge/{proposed.id}/status", json={"status": "bogus"}, auth=LEAD).status_code == 422
    r = client.post(f"/api/knowledge/{proposed.id}/status", json={"status": "verified"}, auth=LEAD)
    assert r.json() == {"id": proposed.id, "status": "verified"}
    assert client.get("/api/knowledge", auth=LEAD).json() == []
    assert [k["id"] for k in client.get("/api/knowledge?status=verified&product=hosting", auth=LEAD).json()] == [proposed.id]
    assert {k["id"] for k in client.get("/api/knowledge?q=CDN cache", auth=LEAD).json()} == {proposed.id, elsewhere.id}  # every product
    assert [k["id"] for k in client.get("/api/knowledge?q=CDN cache&product=Hosting", auth=LEAD).json()] == [proposed.id]
    assert client.get("/api/knowledge?product=nope", auth=LEAD).status_code == 404
    assert client.post("/api/knowledge/kb_nope/status", json={"status": "verified"}, auth=LEAD).status_code == 404


def test_usage_by_model_origin_and_day(setup):
    athena, client = setup
    with athena.db.session() as s:
        s.add_all([AgentRun(origin="proactive", task="t", model="openrouter · anthropic/claude-sonnet-5.5", input_tokens=100, output_tokens=10),
                   AgentRun(origin="acp", task="t", model="claude-code · claude-opus-5-5", input_tokens=50, output_tokens=5, error="boom"),
                   AgentRun(origin="acp", task="t", model="claude-code · claude-opus-5-5", input_tokens=50, output_tokens=5)])
    u = client.get("/api/usage?days=7", auth=LEAD).json()
    assert u["total"] == {"runs": 3, "errors": 1, "input_tokens": 200, "output_tokens": 20}
    assert u["by_model"][0] == {"model": "claude-code · claude-opus-5-5", "runs": 2, "errors": 1, "input_tokens": 100, "output_tokens": 10}
    assert {o["origin"] for o in u["by_origin"]} == {"proactive", "acp"}
    assert len(u["daily"]) == 1 and u["daily"][0]["runs"] == 3


def test_status_reports_models_connectors_policy_and_reviewer(setup):
    _, client = setup
    st = client.get("/api/status", auth=("agent", "agent-token")).json()
    assert st["model"]["id"] == "default" and st["model"]["default"] is True and st["models"] == [st["model"]]
    assert {"name": "monitoring", "type": "monitoring"}.items() <= next(c for c in st["connectors"] if c["name"] == "monitoring").items()
    assert st["policy"]["human_approval_from"] == 3
    assert st["reviewer"] == {"id": "agent", "name": "", "max_level": 3}
