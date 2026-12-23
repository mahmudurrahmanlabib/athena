"""Athena is on duty: the console home by role, counts from records, the supervisor's heartbeat, and the Health page's
groups and actions (connect-b slice; designs OnDuty and Health)."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from argon2 import PasswordHasher
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

from athena import health
from athena.db import Case, now
from athena.identity import CLI
from athena.overview import duty, overview
from athena.runtime import Athena
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
GOOD = "correct horse battery staple"
LEAD = ("lead", "lead-token")
AGENT = ("agent", "agent-token")


@pytest.fixture
def athena(tmp_path) -> Athena:
    return Athena(make_config(tmp_path, products=["Klasio", "Dokan"]), client=FakeClient([]))


def ingest(athena: Athena, body: str, thread: str, key: str, **payload) -> str:
    return asyncio.run(athena.ingest(message_event(body=body, thread=thread, key=key, **payload))).case_id


# ----- the home page by role ------------------------------------------------------------------------------------------


def test_leads_get_the_overview_and_support_engineers_their_morning(athena):
    ingest(athena, "Checkout returns 500", "t1", "m1")
    with TestClient(create_app(athena, run_loop=False)) as c:
        home = c.get("/", auth=LEAD)
        assert home.status_code == 200 and "Cases taken in" in home.text and "Waiting for you" in home.text
        assert 'href="/" aria-current="page"' in home.text and 'href="/inbox"' in home.text  # Overview, then Inbox
        r = c.get("/", auth=AGENT, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/morning"  # a Support engineer's home is their morning
        inbox = c.get("/inbox", auth=AGENT)
        assert inbox.status_code == 200 and "Help" in inbox.text and "Cases taken in" not in inbox.text
        assert 'href="/inbox" aria-current="page"' in inbox.text
        assert c.get("/inbox", auth=LEAD).status_code == 200  # the old inbox stays reachable for everyone


def test_support_engineers_go_to_their_morning_when_it_exists(athena):
    app = create_app(athena, run_loop=False)

    @app.get("/morning", response_class=HTMLResponse)
    async def morning() -> str:  # stands in for the agent slice's page
        return "morning"

    with TestClient(app) as c:
        r = c.get("/", auth=AGENT, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/morning"
        assert c.get("/", auth=LEAD, follow_redirects=False).status_code == 200  # Leads keep the overview


def test_the_overview_api_is_for_admins_leads_and_operators(athena):
    with TestClient(create_app(athena, run_loop=False)) as c:
        assert c.get("/api/overview", auth=AGENT).status_code == 403
        data = c.get("/api/overview", auth=LEAD).json()
        assert data["stats"]["cases_in"] == 0 and data["first_name"] == "lead"
        assert c.get("/api/overview?project=prd_nope", auth=LEAD).status_code == 404


# ----- counted from records -----------------------------------------------------------------------------------------


def test_counts_come_from_records(athena):
    lead = athena.identity.get("lead")
    empty = overview(athena, lead)
    assert empty["stats"]["cases_in"] == 0 and empty["stats"]["sla"]["percent"] is None and empty["by_hour"]["total"] == 0
    assert empty["hats"] == [] and empty["waiting_for_you"] == []

    first = ingest(athena, "My site is down", "t1", "m1")
    second = ingest(athena, "Backups failed", "t2", "m2", customer={"name": "Sam Lee", "email": "sam@example.com"})
    ingest(athena, "Still down", "t1", "m3")  # same thread: the same case, one more message
    with athena.db.session() as s:
        quick, late = s.get(Case, first), s.get(Case, second)
        quick.first_response_at = quick.created_at + timedelta(minutes=5)
        late.first_response_at = late.created_at + timedelta(minutes=90)  # answered, but after the 30-minute SLA
    draft = athena.dispatcher.create_draft(kind="reply", body="Restored from last night's backup.", case_id=first)
    athena.knowledge.add("Backups", "Run nightly at 02:00.", status="verified", created_by="lead", product="Klasio")
    athena.knowledge.add("Restores", "Use the panel.", status="proposed", created_by="athena", product="Dokan")

    o = overview(athena, lead)
    st = o["stats"]
    assert st["cases_in"] == 2 and st["drafts_written"] >= 1 and st["waiting"] >= 1
    assert st["sla"] == {"inside": 1, "due": 2, "minutes": 30, "percent": 50}
    assert st["knowledge_verified"] == 1 and st["knowledge_to_review"] == 1
    assert o["by_hour"]["total"] == 3
    assert any(w["id"] == draft.id and w["title"] == "Reply to Priya" and w["level_words"] == "Needs one approval"
               for w in o["waiting_for_you"])
    hats = {h["key"]: h["count"] for h in o["hats"]}
    assert hats["triage"] == 2 and hats["care"] >= 1 and hats["knowledge"] == 2
    keys = {i["key"] for i in o["checklist"]["items"]}
    assert "knowledge" in keys and o["checklist"]["total"] >= 1


def test_the_project_switcher_narrows_the_counts(athena):
    ids = {p.slug: p.id for p in athena.products.all()}
    a = ingest(athena, "Klasio import fails", "t1", "m1")
    ingest(athena, "Dokan checkout", "t2", "m2")
    with athena.db.session() as s:
        s.get(Case, a).product_id = ids["klasio"]
    lead = athena.identity.get("lead")
    assert overview(athena, lead)["stats"]["cases_in"] == 2
    only = overview(athena, lead, product_id=ids["klasio"])
    assert only["stats"]["cases_in"] == 1 and only["project"]["name"] == "Klasio" and "Klasio only" in only["scope_line"]
    with TestClient(create_app(athena, run_loop=False)) as c:
        c.get(f"/project?to={ids['klasio']}&next=/", auth=LEAD)
        assert c.get("/api/overview", auth=LEAD).json()["stats"]["cases_in"] == 1


def test_the_supervisor_heartbeat(athena):
    assert duty(athena)["state"] == "waiting"
    asyncio.run(athena.tick())
    d = duty(athena)
    assert d["state"] == "on" and 0 <= d["next_in"] <= athena.config.proactive.interval_seconds
    assert d["label"].startswith("On duty")
    assert duty(athena, now() + timedelta(hours=1))["state"] == "late"
    with TestClient(create_app(athena, run_loop=False)) as c:
        assert "next check in" in c.get("/", auth=LEAD).text


def test_system_status_says_what_needs_attention(athena):
    athena.db.kv_set("connector_poll", "desk", {"at": now().isoformat() + "Z", "ok": False, "error": "timeout"})
    status = overview(athena, athena.identity.get("lead"))["system"]
    assert not status["ok"] and status["headline"].endswith("attention")
    assert any(r["name"] == "desk" and r["value"] == "Failing" for r in status["rows"])


# ----- Health: groups, words first, actions ---------------------------------------------------------------------------


def _accounts_athena(tmp_path, monkeypatch, **features) -> Athena:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    a = Athena(make_config(tmp_path, features={"accounts": True, "setup_ui": True, **features}), client=FakeClient([]))
    a.accounts.hasher = FAST
    return a


def _person(athena: Athena, email: str, role: str, name: str):
    user, temp = athena.accounts.create(email=email, role=role, name=name, by=CLI)
    athena.accounts.change_password(user.id, temp, GOOD)
    return user


def test_health_groups_and_summary(tmp_path, monkeypatch):
    athena = _accounts_athena(tmp_path, monkeypatch, companion_services=True, watched_pages=True)
    report = health.collect(athena)
    groups = {g["key"]: g for g in report["groups"]}
    assert {"model", "supervisor", "people", "webhooks", "connectors", "mcp", "companions", "database", "secrets",
            "features"} <= set(groups)
    assert groups["supervisor"]["word"] == "Starting"  # no tick yet
    asyncio.run(athena.tick())
    groups = {g["key"]: g for g in health.collect(athena)["groups"]}
    assert groups["supervisor"]["word"] == "Ticking" and groups["database"]["word"] == "Healthy"
    assert groups["secrets"]["word"] == "Reminder"  # nobody confirmed a copy of the key yet
    summary = health.collect(athena)["summary"]
    assert summary["total"] == summary["pass"] + summary["warn"] + summary["bad"] and summary["headline"]
    assert "checks" in report and "connectors" in report  # the JSON API keeps its old fields


def test_health_page_actions(tmp_path, monkeypatch):
    athena = _accounts_athena(tmp_path, monkeypatch)
    _person(athena, "ada@example.com", "admin", "Ada Lovelace")
    _person(athena, "sam@example.com", "engineer", "Sam Rivera")

    async def fake_webhooks(a):
        row = {"url": "x", "ok": True, "status": 200, "checked_at": now().isoformat() + "Z"}
        a.db.kv_set("health", "webhooks", row)
        return row

    monkeypatch.setattr(health, "check_webhooks", fake_webhooks)
    with TestClient(create_app(athena, run_loop=False)) as c:
        c.post("/login", data={"email": "sam@example.com", "password": GOOD})
        assert c.get("/settings/health").status_code == 403
        assert c.post("/settings/health/run", data={"token": "x"}).status_code == 403
        c.post("/login", data={"email": "ada@example.com", "password": GOOD})
        page = c.get("/settings/health")
        assert page.status_code == 200 and "Run all checks" in page.text and "Model access" in page.text
        token = page.text.split('name="token" value="')[1].split('"')[0]
        assert c.post("/settings/health/run", data={"token": "forged"}).status_code == 403
        r = c.post("/settings/health/run", data={"token": token}, follow_redirects=False)
        assert r.status_code == 303 and athena.db.kv_get("health", "last_run")["tests"] >= 2
        assert "Run again" in c.get("/settings/health").text
        c.post("/settings/health/secret-key-copy", data={"token": token})
        assert athena.db.kv_get("health", "secret_key_copy")["by"] == "Ada Lovelace"
        attention = c.get("/settings/health?show=attention").text
        assert 'id="secrets"' not in attention  # confirmed: the secrets group passes now
        assert 'id="secrets"' in c.get("/settings/health?show=passing").text
