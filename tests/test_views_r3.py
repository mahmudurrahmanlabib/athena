"""The chat app's Athena views (redesign round 3, slice views): GET /api/inbox/stats, /api/me/now, /api/approvals,
/api/knowledge/list and /api/usage/month. Scope (a support engineer sees only their projects, and another project is a
404), the project narrowing, words before codes, sources on drafts, who may verify knowledge, and the month's budget."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena.access import set_user_projects
from athena.config import FEATURES, ConnectorConfig
from athena.db import AgentRun, Case, Incident, Knowledge, now
from athena.db_accounts import User
from athena.db_goals import Goal
from athena.events import InboundEvent
from athena.identity import CLI
from athena.runtime import Athena
from athena.web.app import create_app

from conftest import FakeClient, engineers_work_cases_only, make_config

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PW = "correct horse battery staple 9"
PEOPLE = (("ada@example.com", "admin", "Ada Lovelace", None), ("sam@example.com", "engineer", "Sam Rivera", "Klasio"),
          ("kim@example.com", "lead", "Kim Lee", "Klasio"), ("ops@example.com", "operator", "Oz Park", None),
          ("val@example.com", "viewer", "Val Kerr", "Klasio"), ("eng@example.com", "engineer", "Eli Ng", "Klasio"))
ENDPOINTS = ("/api/inbox/stats", "/api/me/now", "/api/approvals", "/api/knowledge/list", "/api/usage/month")


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)


def build(tmp_path: Any, **features: bool) -> Athena:
    cfg = make_config(tmp_path, products=["Klasio", "Dokan"], features={"accounts": True, "team_scope": True, **features})
    cfg.connectors += [ConnectorConfig(type="freescout", name="help-desk", url="https://desk.example", api_key="x"),
                       ConnectorConfig(type="crisp", name="site-chat", website_id="w", identifier="i", key="k")]
    cfg.policy.auto_acknowledge = False  # nothing here may reach FreeScout or Crisp
    athena = Athena(cfg, client=FakeClient([]))
    athena.accounts.hasher = FAST
    for email, role, name, project in PEOPLE:
        user, temp = athena.accounts.create(email=email, role=role, name=name, by=CLI)
        athena.accounts.change_password(user.id, temp, PW)
        if project:
            set_user_projects(athena.db, user.id, [athena.products.resolve(project).id], by="test")
    return athena


def ingest(athena: Athena, source: str, n: int, product: str, *, days_ago: float = 0, title: str | None = None, **fields: Any) -> str:
    ev = InboundEvent(event_type="case.message.received", source=source, idempotency_key=f"k{n}",
                      payload={"thread_ref": f"t{n}", "subject": title or f"Question {n}", "body": "help",
                               "customer": {"name": "Priya Raman", "email": f"p{n}@example.com"}, "product": product})
    case_id = asyncio.run(athena.ingest(ev)).case_id
    with athena.db.session() as s:
        c = s.get(Case, case_id)
        when = now() - timedelta(days=days_ago)
        c.created_at = c.last_inbound_at = c.last_activity_at = when
        for k, v in fields.items():
            setattr(c, k, v(when) if callable(v) else v)
    return case_id


def signed_in(athena: Athena, email: str) -> TestClient:
    """A client signed in as this person. One app per Athena, started once (starting it again registers its tools twice)."""
    app = getattr(athena, "_views_app", None)
    client = TestClient(app or create_app(athena, run_loop=False))
    if app is None:
        athena._views_app = client.app  # type: ignore[attr-defined]
        client.__enter__()
    assert client.post("/login", data={"email": email, "password": PW}, follow_redirects=False).status_code == 303
    return client


def pid(athena: Athena, name: str) -> str:
    return athena.products.resolve(name).id


@pytest.fixture
def world(tmp_path):
    athena = build(tmp_path)
    cases = {
        "k_ticket": ingest(athena, "help-desk", 1, "Klasio", title="Quiz results don't save",
                           first_response_at=lambda w: w + timedelta(minutes=12)),
        "k_chat": ingest(athena, "site-chat", 2, "Klasio", days_ago=3, title="Can't export grades"),
        "k_old": ingest(athena, "help-desk", 3, "Klasio", days_ago=9, title="Invite link expired",
                        resolved_at=lambda w: w + timedelta(hours=5), status="resolved"),
        "d_ticket": ingest(athena, "help-desk", 4, "Dokan", title="Payout missing", needs_attention=True),
        "d_query": ingest(athena, "desk", 5, "Dokan", title="Shipping zones reset"),
    }
    kb = athena.knowledge.add("Large CSV imports", "Use the CLI importer for files over 50 MB.", kind="procedure",
                              product="Klasio", product_id=pid(athena, "Klasio"), status="verified", created_by="kim")
    athena.knowledge.add("Vendor payouts", "Dokan pays vendors on Fridays.", kind="faq", product="Dokan",
                         product_id=pid(athena, "Dokan"), status="proposed")
    athena.knowledge.add("Refund policy", "Refunds within 30 days.", kind="policy", status="verified", created_by="ada", product="Klasio")
    internal = athena.knowledge.add("Billing internals", "Ledger notes.", kind="note", status="proposed", visibility="internal",
                                    product="Klasio")
    athena.dispatcher.create_draft(kind="reply", case_id=cases["k_ticket"], body=f"Hi Priya, use the CLI importer. [{kb.id}] [{internal.id}]",
                                   evidence=["https://logs.example.com/run/1", "import took 120 s"], internal_summary="Matches the procedure.")
    athena.dispatcher.create_draft(kind="followup", case_id=cases["d_ticket"], body="Checking in on your payout.")
    athena.dispatcher.create_draft(kind="action", case_id=cases["k_chat"], body="Refund 20 USD", required_level=5,
                                   action={"tool": "refund", "amount": 20})
    return athena, cases, kb


# ----- every role, no server error -----------------------------------------------------------------------------------


@pytest.mark.parametrize("everything", [True, False], ids=["all-features", "accounts-only"])
def test_every_endpoint_answers_every_role(tmp_path, monkeypatch, everything):
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    features = {name: True for name in FEATURES if name != "hybrid_search"} if everything else {}
    athena = build(tmp_path, **features)
    ingest(athena, "help-desk", 1, "Klasio")
    for email, *_ in PEOPLE:
        client = signed_in(athena, email)
        for path in ENDPOINTS:
            r = client.get(path)
            assert r.status_code == 200, (email, path, r.text)


def test_the_endpoints_need_a_session(world):
    athena, _, _ = world
    client = TestClient(create_app(athena, run_loop=False))
    for path in ENDPOINTS:
        assert client.get(path).status_code == 401


# ----- the inbox -----------------------------------------------------------------------------------------------------


def test_inbox_stats_counts_by_channel_and_lists_open_cases_in_words(world):
    athena, cases, _ = world
    ada = signed_in(athena, "ada@example.com")
    st = ada.get("/api/inbox/stats").json()
    kinds = {k["key"]: k for k in st["kinds"]}
    assert kinds["ticket"]["count"] == 2 and kinds["live_chat"]["count"] == 1 and kinds["query"]["count"] == 1
    assert len(kinds["ticket"]["series"]) == st["chart_days"] == 14 and kinds["ticket"]["label"] == "New tickets"
    assert st["first_response"]["target"] == athena.config.policy.first_response_minutes and st["first_response"]["words"] == "12 min"
    assert st["counts"] == {"all": 4, "ticket": 2, "live_chat": 1, "query": 1}
    row = next(c for c in st["cases"] if c["id"] == cases["k_ticket"])
    assert row["kind_label"] == "Ticket" and row["via"] == "FreeScout" and row["severity_words"] and row["status_words"] == "New"
    assert row["last_activity_at"].endswith("Z") and row["project"] == "Klasio" and "wait" in row
    assert next(c for c in st["cases"] if c["id"] == cases["d_ticket"])["needs_attention"] is True
    assert st["project"] is None and st["model_available"] is True and st["can_see_cases"] is True


def test_inbox_stats_narrows_to_a_project_and_a_kind(world):
    athena, cases, _ = world
    ada = signed_in(athena, "ada@example.com")
    st = ada.get(f"/api/inbox/stats?project={pid(athena, 'Dokan')}&kind=tickets").json()
    assert st["project"] == {"id": pid(athena, "Dokan"), "name": "Dokan"} and st["kind"] == "ticket"
    assert [c["id"] for c in st["cases"]] == [cases["d_ticket"]]
    assert st["counts"] == {"all": 2, "ticket": 1, "live_chat": 0, "query": 1}
    by_slug = ada.get("/api/inbox/stats?project=klasio&kind=live_chat").json()  # a slug and a key work too
    assert [c["id"] for c in by_slug["cases"]] == [cases["k_chat"]]
    assert ada.get("/api/inbox/stats?kind=faxes").status_code == 422
    assert "cases" not in ada.get("/api/inbox/stats?cases=false").json()


def test_a_support_engineer_sees_only_their_projects_inbox(world):
    athena, cases, _ = world
    sam = signed_in(athena, "sam@example.com")
    st = sam.get("/api/inbox/stats").json()
    ids = {c["id"] for c in st["cases"]}
    assert cases["k_ticket"] in ids and cases["d_ticket"] not in ids and cases["d_query"] not in ids
    assert sum(k["count"] for k in st["kinds"]) == 2  # Klasio's new cases this week, not Dokan's
    assert sam.get(f"/api/inbox/stats?project={pid(athena, 'Dokan')}").status_code == 404
    assert sam.get("/api/inbox/stats?project=nope").status_code == 404
    assert sam.get(f"/api/inbox/stats?project={pid(athena, 'Klasio')}").status_code == 200


def test_an_old_operator_is_a_viewer_who_sees_every_case(world):
    athena, cases, _ = world
    ops = signed_in(athena, "ops@example.com")  # round 8: operator → Viewer
    st = ops.get("/api/inbox/stats").json()
    assert st["can_see_cases"] is True and {cases["k_ticket"], cases["d_ticket"]} <= {c["id"] for c in st["cases"]}


# ----- overview ------------------------------------------------------------------------------------------------------


def test_now_says_what_needs_the_person_in_their_scope(world):
    athena, cases, _ = world
    with athena.db.session() as s:
        s.add(Incident(org_id=athena.config.organization_id, title="Checkout returns 502", status="open", severity="sev2", signature="x"))
    ada = signed_in(athena, "ada@example.com").get("/api/me/now").json()
    assert ada["now"]["attention"] >= 1 and ada["now"]["incidents"] == 1 and ada["incidents"][0]["words"] == "Outage"
    assert ada["now"]["approvals"] == 3 and ada["now"]["pending"] == 3
    assert {c["key"] for c in ada["channels"]} == {"ticket", "live_chat", "query"}
    assert ada["goals"] is False and ada["quests"] is None
    titles = [a["title"] for a in ada["recent"]]
    assert "New ticket via FreeScout" in titles and "Athena drafted a reply" in titles and "Athena drafted an action" in titles
    sam = signed_in(athena, "sam@example.com").get("/api/me/now").json()
    assert sam["now"]["approvals"] == 1 and sam["now"]["pending"] == 2  # the level 5 action isn't his to approve
    assert cases["d_ticket"] not in {c["id"] for c in sam["attention"]}
    assert all(a["case_id"] not in (cases["d_ticket"], cases["d_query"]) for a in sam["recent"])
    assert sam["now"]["incidents"] == 1  # incidents are system-wide, the same list as the Incidents tab


def test_now_narrows_to_a_project_and_shows_quests_once_goals_exist(world):
    athena, cases, _ = world
    ada = signed_in(athena, "ada@example.com")
    dokan = ada.get(f"/api/me/now?project={pid(athena, 'Dokan')}").json()
    assert {c["id"] for c in dokan["attention"]} <= {cases["d_ticket"], cases["d_query"]}
    assert all(a["case_id"] in (cases["d_ticket"], cases["d_query"]) for a in dokan["recent"])
    assert sum(k["count"] for k in dokan["channels"]) == 2
    with athena.db.session() as s:
        s.add(Goal(org_id=athena.config.organization_id, product_id=pid(athena, "Klasio"), metric="first_response", target=30))
    sam = signed_in(athena, "sam@example.com").get("/api/me/now").json()
    assert sam["goals"] is True and isinstance(sam["quests"], list) and sam["quests"]
    assert ada.get(f"/api/me/now?project={pid(athena, 'Dokan')}").json()["goals"] is False  # the goal is Klasio's
    assert signed_in(athena, "sam@example.com").get(f"/api/me/now?project={pid(athena, 'Dokan')}").status_code == 404


# ----- approvals -----------------------------------------------------------------------------------------------------


def test_approvals_list_drafts_in_words_with_their_sources(world):
    athena, cases, kb = world
    ada = signed_in(athena, "ada@example.com")
    d = ada.get("/api/approvals").json()
    assert d["total"] == 3 and len(d["drafts"]) == 3
    reply = next(x for x in d["drafts"] if x["kind"] == "reply")
    assert reply["title"] == "Reply to Priya" and reply["level_words"] == "Needs one approval" and reply["can_approve"] is True
    assert reply["project"] == {"id": pid(athena, "Klasio"), "name": "Klasio"} and reply["waiting_words"]
    assert reply["revision"] == 1 and reply["content_hash"] and reply["body"].startswith("Hi Priya")
    cited = {k["id"]: k for k in reply["sources"]["knowledge"]}
    assert cited[kb.id]["title"] == "Large CSV imports" and cited[kb.id]["status"] == "verified"
    assert any(k["internal"] for k in cited.values()) and len(reply["warnings"]) == 2
    assert {"text": "https://logs.example.com/run/1", "url": "https://logs.example.com/run/1"} in reply["sources"]["evidence"]
    action = next(x for x in d["drafts"] if x["kind"] == "action")
    assert action["title"] == "Run refund" and action["level_words"] == "Needs two people" and action["can_approve"] is True
    assert {k["key"]: k["label"] for k in d["kinds"]} == {"reply": "Replies", "followup": "Follow-ups", "action": "Actions"}


def test_approvals_filter_by_project_and_kind_and_follow_scope(world):
    athena, cases, _ = world
    ada = signed_in(athena, "ada@example.com")
    dokan = ada.get(f"/api/approvals?project={pid(athena, 'Dokan')}").json()
    assert [x["case_id"] for x in dokan["drafts"]] == [cases["d_ticket"]] and dokan["total"] == 3
    athena.dispatcher.create_draft(kind="notice", body="Checkout is back.", subject="Status update")  # no case, no project
    dokan = ada.get(f"/api/approvals?project={pid(athena, 'Dokan')}").json()
    assert [x["case_id"] for x in dokan["drafts"]] == [cases["d_ticket"], None] and dokan["drafts"][1]["project"] is None
    assert dokan["drafts"][1]["title"] == "Customer notice: Status update"
    assert ada.get(f"/api/me/now?project={pid(athena, 'Dokan')}").json()["now"]["pending"] == 2
    only = ada.get("/api/approvals?kind=reply").json()
    assert [x["kind"] for x in only["drafts"]] == ["reply"] and sum(k["count"] for k in only["kinds"]) == 4
    sam = signed_in(athena, "sam@example.com")
    mine = sam.get("/api/approvals").json()
    assert cases["d_ticket"] not in {x["case_id"] for x in mine["drafts"]} and mine["total"] == 3  # and the org-wide notice
    assert {x["kind"]: x["can_approve"] for x in mine["drafts"]} == {"reply": True, "action": False, "notice": True}  # up to L3
    assert sam.get(f"/api/approvals?project={pid(athena, 'Dokan')}").status_code == 404
    viewer = signed_in(athena, "val@example.com").get("/api/approvals").json()
    assert viewer["can_act"] is False and all(x["can_approve"] is False for x in viewer["drafts"])


# ----- knowledge -----------------------------------------------------------------------------------------------------


def test_knowledge_list_counts_filters_and_searches(world):
    """One product's knowledge: the picked one (`product`, or `project`), else the person's first."""
    athena, _, kb = world
    eng = signed_in(athena, "eng@example.com")  # an Engineer on Klasio
    titles = {e["title"] for e in eng.get("/api/knowledge/list").json()["entries"]}
    assert "Vendor payouts" not in titles and {"Large CSV imports", "Refund policy"} <= titles  # Dokan's isn't theirs
    kim = signed_in(athena, "kim@example.com")  # a Lead: every product (round 8)
    d = kim.get("/api/knowledge/list").json()
    titles = {e["title"] for e in d["entries"]}
    if d["product"]["name"] != "Klasio":  # a Lead's list opens on the first product; this test reads Klasio's
        d = kim.get(f"/api/knowledge/list?product={pid(athena, 'Klasio')}").json()
        titles = {e["title"] for e in d["entries"]}
    assert titles == {"Large CSV imports", "Refund policy", "Billing internals"} and d["product"]["name"] == "Klasio"
    assert d["can_verify"] is True and d["adds_as"] == "verified" and d["can_assign"] is True  # a Lead places Unassigned entries
    dokan = kim.get(f"/api/knowledge/list?product={pid(athena, 'Dokan')}")
    assert dokan.status_code == 200 and "Vendor payouts" in {e["title"] for e in dokan.json()["entries"]}  # every product's
    entry = next(e for e in d["entries"] if e["id"] == kb.id)
    assert entry["kind_words"] == "How-to" and entry["status_words"] == "Verified" and entry["product"]["name"] == "Klasio"
    assert entry["project"] == entry["product"]
    assert entry["source_words"].startswith("Written by")
    ada = signed_in(athena, "ada@example.com")
    klasio = ada.get(f"/api/knowledge/list?product={pid(athena, 'Klasio')}").json()
    assert klasio["counts"]["verified"] == 2 and klasio["counts"]["proposed"] == 1 and klasio["counts"]["all"] == 3
    dokan = ada.get(f"/api/knowledge/list?project={pid(athena, 'Dokan')}").json()
    assert {e["title"] for e in dokan["entries"]} == {"Vendor payouts"}
    assert {e["title"] for e in ada.get("/api/knowledge/list?product=dokan").json()["entries"]} == {"Vendor payouts"}  # a slug
    proposed = ada.get(f"/api/knowledge/list?status=proposed&product={pid(athena, 'Klasio')}").json()
    assert {e["status"] for e in proposed["entries"]} == {"proposed"}
    found = ada.get(f"/api/knowledge/list?q=importer&product={pid(athena, 'Klasio')}").json()
    assert [e["id"] for e in found["entries"]] == [kb.id]
    assert ada.get(f"/api/knowledge/list?q=importer&product={pid(athena, 'Dokan')}").json()["entries"] == []
    by_id = ada.get(f"/api/knowledge/list?q={kb.id}&status=proposed&product={pid(athena, 'Dokan')}").json()
    assert [e["id"] for e in by_id["entries"]] == [kb.id]  # an id from a draft's sources finds the entry, in any of their products
    assert ada.get("/api/knowledge/list?status=bogus").status_code == 422


def test_admins_place_knowledge_with_no_product(world):
    """Older entries with no product show only under Unassigned (unassigned=1): to Admins and Leads, who pick a product
    for each, and to Viewers, who only look (round 8). Engineers never see them."""
    athena, _, _ = world
    with athena.db.session() as s:
        old = Knowledge(org_id="test", title="Old refund note", body="Refunds by hand.", status="verified", product="klasio-old")
        s.add(old)
    ada, kim = signed_in(athena, "ada@example.com"), signed_in(athena, "kim@example.com")  # an Admin and a Lead
    eng, val = signed_in(athena, "eng@example.com"), signed_in(athena, "val@example.com")  # an Engineer and a Viewer
    assert all(e["id"] != old.id for e in eng.get("/api/knowledge/list").json()["entries"])
    assert eng.get("/api/knowledge/list?unassigned=1").status_code == 403
    eng_view = eng.get("/api/knowledge/list").json()
    assert eng_view["unassigned_count"] == 0 and eng_view["all_products"] == []
    assert [e["id"] for e in val.get("/api/knowledge/list?unassigned=1").json()["entries"]] == [old.id]
    assert val.get("/api/knowledge/list").json()["can_assign"] is False
    assert val.post(f"/api/knowledge/{old.id}/product", json={"product_id": pid(athena, "Klasio")}).status_code == 403
    assert kim.get("/api/knowledge/list").json()["can_assign"] is True
    listing = ada.get("/api/knowledge/list").json()
    assert listing["unassigned_count"] == 1 and listing["can_assign"] is True and len(listing["all_products"]) == 2
    assert all(e["id"] != old.id for e in listing["entries"])
    lost = ada.get("/api/knowledge/list?unassigned=1").json()
    assert [(e["id"], e["product"], e["was"]) for e in lost["entries"]] == [(old.id, None, "klasio-old")]
    assert eng.post(f"/api/knowledge/{old.id}/product", json={"product_id": pid(athena, "Klasio")}).status_code == 404
    assert ada.post(f"/api/knowledge/{old.id}/product", json={}).status_code == 422
    moved = ada.post(f"/api/knowledge/{old.id}/product", json={"product_id": pid(athena, "Klasio")}).json()
    assert moved == {"id": old.id, "product_id": pid(athena, "Klasio"), "product": "Klasio"}
    assert any(e["id"] == old.id for e in eng.get("/api/knowledge/list").json()["entries"])  # now Klasio's, which Eli works
    assert ada.get("/api/knowledge/list").json()["unassigned_count"] == 0


def test_only_a_lead_verifies_and_a_support_engineer_proposes(world):
    athena, _, _ = world
    engineers_work_cases_only(athena)
    sam = signed_in(athena, "sam@example.com")
    listing = sam.get(f"/api/knowledge/list?project={pid(athena, 'Klasio')}").json()
    assert listing["can_verify"] is False and listing["adds_as"] == "proposed" and listing["can_add"] is True
    refused = sam.post("/api/knowledge", json={"title": "Export to CSV", "body": "Use Reports → Export.", "kind": "faq"})
    assert refused.status_code == 422 and "belongs to a product" in refused.json()["detail"]
    assert sam.post("/api/knowledge", json={"title": "x", "body": "y", "product": "Dokan"}).status_code == 422  # reads as no such product
    added = sam.post("/api/knowledge", json={"title": "Export to CSV", "body": "Use Reports → Export.", "kind": "faq",
                                             "product_id": pid(athena, "Klasio")})
    assert added.json()["status"] == "proposed" and added.json()["product"] == "Klasio"
    entry = added.json()["id"]
    assert sam.post(f"/api/knowledge/{entry}/status", json={"status": "verified"}).status_code == 403
    kim = signed_in(athena, "kim@example.com")
    assert kim.post(f"/api/knowledge/{entry}/status", json={"status": "verified"}).json()["status"] == "verified"
    assert kim.post("/api/knowledge", json={"title": "Lead note", "body": "x", "product": "Klasio"}).json()["status"] == "verified"
    shown = sam.get("/api/knowledge/list?q=Export").json()["entries"]
    assert shown and shown[0]["project"]["name"] == "Klasio" and shown[0]["status"] == "verified"


# ----- usage ---------------------------------------------------------------------------------------------------------


def test_usage_month_counts_runs_by_day_and_model_and_the_budget(tmp_path):
    athena = build(tmp_path, background_work=True)
    start = now().replace(day=1, hour=1, minute=0, second=0, microsecond=0)
    with athena.db.session() as s:
        s.add(AgentRun(origin="proactive", model="anthropic · sonnet", task="t", started_at=start, input_tokens=1000, output_tokens=200))
        s.add(AgentRun(origin="acp", model="anthropic · sonnet", task="t", started_at=start, input_tokens=500, output_tokens=100, error="boom"))
        s.add(AgentRun(origin="acp", model="", task="t", started_at=start - timedelta(days=40), input_tokens=9, output_tokens=9))
    athena.background.update({"mode": "org_api_key", "monthly_token_budget": 3600, "usd_per_million_input": 3,
                              "usd_per_million_output": 15}, by="test")
    d = signed_in(athena, "sam@example.com").get("/api/usage/month").json()
    assert d["usage"]["runs"] == 2 and d["usage"]["errors"] == 1 and d["usage"]["tokens"] == 1800
    assert d["days"][0]["tokens"] == 1800 and len(d["days"]) == now().day and d["peak"] == 1800
    assert d["by_model"] == [{"model": "anthropic · sonnet", "label": "anthropic · sonnet", "runs": 2, "tokens": 1800}]
    bg = d["background"]
    assert bg["on"] is True and bg["mode_label"] == "Org key + budget" and bg["used"] == 0.5 and bg["can_change"] is False
    assert d["usage"]["usd"] == round(1500 / 1e6 * 3 + 300 / 1e6 * 15, 2)
    assert signed_in(athena, "ada@example.com").get("/api/usage/month").json()["background"]["can_change"] is True


def test_usage_month_without_background_work(world):
    athena, _, _ = world
    d = signed_in(athena, "ada@example.com").get("/api/usage/month").json()
    assert d["background"] == {"on": False} and d["usage"]["runs"] == 0 and d["peak"] == 0


def test_the_case_rows_name_assignees_in_words(world):
    athena, cases, _ = world
    with athena.db.session() as s:
        sam_id = s.scalars(select(User.id).where(User.email == "sam@example.com")).one()
        s.get(Case, cases["k_ticket"]).assignee = sam_id
    rows = signed_in(athena, "sam@example.com").get("/api/inbox/stats").json()["cases"]
    assert next(r for r in rows if r["id"] == cases["k_ticket"])["assignee_name"] == "you"
