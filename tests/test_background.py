"""Background work (PRD R17): supervisor-only, an org API key with a monthly budget, a local model, or wait for engineers."""

from __future__ import annotations

import asyncio

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from athena.background import BackgroundError
from athena.config import ModelChoice
from athena.db import AgentRun, Case, TeamMember, now
from athena.identity import CLI
from athena.remote_mcp import call_tool
from athena.runtime import Athena
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PW = "correct horse battery staple"


@pytest.fixture
def athena(tmp_path, monkeypatch) -> Athena:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    cfg = make_config(tmp_path, features={"accounts": True, "background_work": True, "remote_mcp": True})
    cfg.models = [ModelChoice(id="local", provider="openai", name="llama3", base_url="http://127.0.0.1:11434/v1")]
    a = Athena(cfg, client=FakeClient([]))
    a.accounts.hasher = FAST
    for email, role in (("ada@example.com", "admin"), ("kim@example.com", "lead"), ("eve@example.com", "engineer")):
        user, temp = a.accounts.create(email=email, role=role, by=CLI)
        a.accounts.change_password(user.id, temp, PW)
    return a


def needs_work(athena: Athena) -> str:
    return asyncio.run(athena.ingest(message_event("Checkout is broken"))).case_id


def test_default_is_todays_behaviour(athena):
    case_id = needs_work(athena)
    assert athena.background.settings().mode == "default"
    cases, _ = athena.attention_queue()
    assert asyncio.run(athena.background.hold(cases)) is None and athena._proactive_model() is None
    assert case_id in {c.id for c in cases}


def test_supervisor_only_never_runs_the_model(athena):
    needs_work(athena)
    athena.background.update({"mode": "supervisor_only"}, by="ada")
    assert asyncio.run(athena._dispatch_work()) == 0 and not athena._tasks


def test_wait_for_engineer_queues_quests_until_a_person_works_it(athena):
    case_id = needs_work(athena)
    athena.background.update({"mode": "wait_for_engineer"}, by="ada")
    assert asyncio.run(athena._dispatch_work()) == 0 and not athena._tasks
    assert athena.background.waiting() == [case_id]
    kim = athena.identity.get("kim")
    member = TeamMember(principal_id="kim", timezone="UTC", work_days=list(range(7)), work_start="00:00", work_end="23:59")
    assert any(q.kind == "work" and q.ref == case_id for q in athena.team.quests(kim, now(), member))
    import json

    queue = json.loads(asyncio.run(call_tool(athena, kim, "my_queue", {}))[0])
    assert [row["why"] for row in queue["cases"] if row["id"] == case_id] == ["waiting for a person"]
    assert not asyncio.run(call_tool(athena, kim, "add_note", {"case_id": case_id, "note": "Looked at it in Claude."}))[1]
    assert athena.background.waiting() == []
    with athena.db.session() as s:
        assert s.get(Case, case_id).needs_attention is False


def test_org_api_key_budget_alerts_at_80_and_100_percent(athena):
    channel = athena.connectors.get("desk")
    athena.background.update({"mode": "org_api_key", "monthly_token_budget": 1000, "usd_per_million_input": 3,
                              "usd_per_million_output": 15}, by="ada")
    with athena.db.session() as s:
        s.add(AgentRun(origin="proactive", task="t", input_tokens=700, output_tokens=150))
    assert asyncio.run(athena.background.check_budget()) is False
    budget = [n[0] for n in channel.notices if "this month's budget" in n[0]]
    assert len(budget) == 1 and "85%" in budget[0]
    with athena.db.session() as s:
        s.add(AgentRun(origin="proactive", task="t", input_tokens=200, output_tokens=0))
    assert asyncio.run(athena.background.check_budget()) is True
    asyncio.run(athena.background.check_budget())
    budget = [n[0] for n in channel.notices if "this month's budget" in n[0]]
    assert len(budget) == 2 and "105%" in budget[1] and "Athena keeps working" in budget[1]  # once a month per mark
    usage = athena.background.month_usage()
    assert usage["tokens"] == 1050 and usage["usd"] == round(900 / 1e6 * 3 + 150 / 1e6 * 15, 2)
    case_id = needs_work(athena)
    cases, _ = athena.attention_queue()
    assert asyncio.run(athena.background.hold(cases)) is None  # alert only, by default
    athena.background.update({"pause_when_over": True}, by="ada")
    assert asyncio.run(athena.background.hold(cases)) == "over budget" and case_id in athena.background.waiting()


def test_local_model_runs_proactive_work(athena):
    with pytest.raises(BackgroundError, match="local_model needs model_id"):
        athena.background.update({"mode": "local_model", "model_id": "nope"}, by="ada")
    athena.background.update({"mode": "local_model", "model_id": "local"}, by="ada")
    assert athena._proactive_model() == "local"


def test_settings_validation(athena):
    with pytest.raises(BackgroundError, match="needs a monthly budget"):
        athena.background.update({"mode": "org_api_key"}, by="ada")
    with pytest.raises(BackgroundError, match="needs usd_per_million_input"):
        athena.background.update({"mode": "org_api_key", "monthly_usd_budget": 50}, by="ada")
    with pytest.raises(BackgroundError, match="unknown setting"):
        athena.background.update({"colour": "blue"}, by="ada")


def test_settings_page_and_api_are_for_admins_and_leads(athena):
    with TestClient(create_app(athena, run_loop=False)) as c:
        c.post("/api/auth/login", json={"email": "eve@example.com", "password": PW})
        assert c.get("/api/background").status_code == 403  # an Engineer
        c.cookies.clear()
        c.post("/api/auth/login", json={"email": "kim@example.com", "password": PW})
        assert c.get("/api/background").status_code == 200  # a Lead (round 8)
        c.cookies.clear()
        c.post("/api/auth/login", json={"email": "ada@example.com", "password": PW})
        assert c.get("/api/background").json()["settings"]["mode"] == "default"
        assert c.put("/api/background", json={"mode": "supervisor_only"}).json()["settings"]["mode"] == "supervisor_only"
        assert c.put("/api/background", json={"mode": "local_model", "model_id": "missing"}).status_code == 422
        page = c.get("/settings/background")
        assert page.status_code == 200 and "wait for engineer" in page.text
        token = page.text.split('name="token" value="')[1].split('"')[0]
        r = c.post("/settings/background", data={"token": token, "mode": "org_api_key", "monthly_token_budget": "2,000,000"})
        assert r.status_code == 200 and athena.background.settings().monthly_token_budget == 2_000_000


def test_without_the_flag_nothing_changes(tmp_path):
    a = Athena(make_config(tmp_path), client=FakeClient([]))
    assert a.background is None and a._proactive_model() is None
