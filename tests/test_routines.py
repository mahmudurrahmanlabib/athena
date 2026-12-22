"""Routines (design 07): each proactive routine's per-project switch changes what its code path does, and the
Routines and Tech watch pages read and save the real state."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena import routines
from athena.config import ConnectorConfig
from athena.db import AuditEvent, Case, DevIssue, Draft, Knowledge, Product, ScheduledJob, now
from athena.db_sources import ProductSource
from athena.db_techwatch import VulnItem
from athena.runtime import Athena
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event, team_replied

LEAD = ("lead", "lead-token")
AGENT = ("agent", "agent-token")


def _athena(tmp_path, **features: bool) -> Athena:
    return Athena(make_config(tmp_path, products=["Klasio", "Dokan"], features=dict(features)), client=FakeClient([]))


@pytest.fixture
def athena(tmp_path) -> Athena:
    return _athena(tmp_path)


def _ids(athena: Athena) -> tuple[str, str]:
    return athena.products.resolve("klasio").id, athena.products.resolve("dokan").id


def _case(athena: Athena, product_id: str, **fields: Any) -> str:
    with athena.db.session() as s:
        c = Case(org_id="test", kind=fields.pop("kind", "customer"), title=fields.pop("title", "Import times out"),
                 product_id=product_id, connector="desk", **fields)
        s.add(c)
        s.flush()
        return c.id


# ----- the registry and the switches -------------------------------------------------------------------------------


def test_every_routine_has_a_level_schedule_and_a_known_feature(athena):
    from athena.config import FEATURES
    from athena.dispatch import NOTICE_KINDS

    rows = routines.state(athena, athena.products.resolve("klasio"))
    assert len(rows) == len(routines.ROUTINES) >= 18
    for r in routines.ROUTINES:
        assert r.feature is None or r.feature in FEATURES, r.id
        assert not r.notice or r.notice in NOTICE_KINDS, r.id
        assert r.group in {g for g, _, _ in routines.GROUPS}
    by = {r["id"]: r for r in rows}
    assert by["followup_24h"]["level"] == 3 and by["followup_24h"]["waits"]  # followups_require_approval is on
    assert by["sla_nudges"]["on"] and by["sla_nudges"]["switchable"]
    assert not by["tech_watch"]["on"] and by["tech_watch"]["why_not"] == "Off for this Athena"  # vuln_watch is off
    assert not by["risk_flags"]["switchable"] and by["risk_flags"]["fixed"]
    assert not by["briefing"]["on"] and by["briefing"]["why_not"] == "Off in athena.yaml"  # the tests turn it off


def test_switches_are_per_project_validated_and_audited(athena):
    klasio, dokan = _ids(athena)
    rows = routines.set_switches(athena, klasio, {"sla_nudges": False, "stalled": False}, by="lead")
    assert {r["id"] for r in rows if not r["on"] and r["switchable"]} >= {"sla_nudges", "stalled"}
    assert not routines.runs(athena.db, "sla_nudges", klasio) and routines.runs(athena.db, "sla_nudges", dokan)
    assert routines.runs(athena.db, "sla_nudges", None)  # work with no project keeps running
    routines.set_switches(athena, klasio, {"stalled": True}, by="lead")
    assert routines.switched_off(athena.db, klasio) == {"sla_nudges"}
    with pytest.raises(routines.RoutineError, match="can't be switched off"):
        routines.set_switches(athena, klasio, {"risk_flags": False}, by="lead")
    with pytest.raises(routines.RoutineError, match="features.vuln_watch"):
        routines.set_switches(athena, klasio, {"tech_watch": True}, by="lead")
    with pytest.raises(routines.RoutineError, match="unknown routine"):
        routines.set_switches(athena, klasio, {"nope": False}, by="lead")
    with athena.db.session() as s:
        events = s.scalars(select(AuditEvent).where(AuditEvent.action == "routines.updated")).all()
    assert [e.detail["off"] for e in events] == [["sla_nudges", "stalled"], []] and events[0].actor == "lead"


def test_survey_and_review_switches_use_the_products_own_settings(tmp_path):
    athena = _athena(tmp_path, csat_survey=True, review_prompts=True)
    klasio, _ = _ids(athena)
    rows = {r["id"]: r for r in routines.set_switches(athena, klasio, {"csat": False, "reviews": False}, by="lead")}
    assert athena.products.get(klasio).settings["feedback"] == {"csat": False, "reviews": False}
    assert not rows["csat"]["on"] and not rows["reviews"]["on"]
    assert routines.switched_off(athena.db, klasio) == frozenset()  # not duplicated in kv


# ----- each switch changes the routine's code path ---------------------------------------------------------------------


async def test_supervisor_watchdogs_skip_switched_off_projects(athena):
    klasio, dokan = _ids(athena)
    old = now() - timedelta(days=2)
    k = _case(athena, klasio, created_at=old, last_activity_at=old, status="new")
    d = _case(athena, dokan, created_at=old, last_activity_at=old, status="new")
    with athena.db.session() as s:
        s.add(DevIssue(case_id=k, url="https://github.com/acme/klasio/issues/1", next_update_due=old))
        s.add(DevIssue(case_id=d, url="https://github.com/acme/dokan/issues/2", next_update_due=old))
    routines.set_switches(athena, klasio, {"sla_nudges": False, "stalled": False, "dev_overdue": False}, by="lead")
    stats = await athena.supervisor.tick()
    assert stats["sla_alerts"] == 1 and stats["stalled"] == 1 and stats["dev_nudges"] == 1
    texts = " ".join(t for t, _ in athena.connectors.get("desk").notices)
    assert d in texts and k not in texts
    with athena.db.session() as s:
        assert s.get(Case, k).needs_attention  # stalled cases are still flagged; only the alert is off
        assert s.scalars(select(DevIssue).where(DevIssue.case_id == k)).one().next_update_due == old  # untouched


async def test_follow_ups_are_skipped_for_a_switched_off_project(athena):
    klasio, dokan = _ids(athena)
    routines.set_switches(athena, klasio, {"followup_24h": False}, by="lead")
    k, d = _case(athena, klasio, status="investigating"), _case(athena, dokan, status="investigating")
    for cid in (k, d):
        team_replied(athena, cid, ref=f"fs-{cid}")  # a case nobody answered gets no follow-up at all (#86)
        athena.supervisor.resolve(cid, root_cause="cache", resolution="cleared", evidence=["customer confirmed"], actor="lead")
    with athena.db.session() as s:
        for j in s.scalars(select(ScheduledJob).where(ScheduledJob.kind == "followup_1")):
            j.due_at = now() - timedelta(minutes=1)
    await athena.supervisor.tick()
    with athena.db.session() as s:
        drafts = {x.case_id for x in s.scalars(select(Draft).where(Draft.kind == "followup"))}
        skipped = s.scalars(select(AuditEvent).where(AuditEvent.action == "routine.skipped")).all()
    assert drafts == {d} and [e.case_id for e in skipped] == [k]


async def test_acknowledgment_follows_the_project_switch(athena):
    athena.config.policy.auto_acknowledge = True
    klasio, _ = _ids(athena)
    routines.set_switches(athena, klasio, {"ack": False}, by="lead")
    k = _case(athena, klasio)
    assert await athena.dispatcher.acknowledge(k) is None
    other = (await athena.ingest(message_event())).case_id  # no project yet: acknowledged as before
    with athena.db.session() as s:
        assert s.scalars(select(Draft).where(Draft.case_id == other, Draft.kind == "ack")).first() is not None


def test_source_resync_skips_a_switched_off_project(tmp_path):
    athena = _athena(tmp_path, product_onboarding=True)
    klasio, dokan = _ids(athena)
    with athena.db.session() as s:
        for pid in (klasio, dokan):
            s.add(ProductSource(product_id=pid, kind="docs_site", url=f"https://docs.example.com/{pid}", schedule="nightly"))
    assert len(athena.upkeep.due_sources()) == 2
    routines.set_switches(athena, klasio, {"source_sync": False}, by="lead")
    assert [s.product_id for s in athena.upkeep.due_sources()] == [dokan]


def test_docs_gap_cases_are_not_opened_for_a_switched_off_project(tmp_path):
    athena = _athena(tmp_path, docs_drafts=True)
    klasio, dokan = _ids(athena)
    routines.set_switches(athena, klasio, {"docs_gaps": False}, by="lead")
    with athena.db.session() as s:
        for pid in (klasio, dokan):
            s.add(Knowledge(org_id="test", title=f"Page {pid}", body="...", kind="doc", status="needs_review", product_id=pid))
    opened = athena.docs_gaps.scan()
    with athena.db.session() as s:
        products = {s.get(Case, c).product_id for c in opened}
    assert products == {dokan}


async def test_tech_watch_daily_run_skips_a_switched_off_project(tmp_path):
    athena = _athena(tmp_path, vuln_watch=True)
    klasio, dokan = _ids(athena)
    athena.techwatch.transport = httpx.MockTransport(lambda r: httpx.Response(200, json={"results": [{}]}))
    routines.set_switches(athena, klasio, {"tech_watch": False}, by="lead")
    runs = await athena.techwatch.run()
    assert [r.product for r in runs] == ["dokan"]
    assert [r.product for r in await athena.techwatch.run(klasio)] == ["klasio"]  # "Run a check now" still runs


def test_page_watch_leaves_out_pages_of_a_switched_off_project(tmp_path):
    from athena.watch import WatchStore

    cfg = make_config(tmp_path, products=["Klasio", "Dokan"], features={"watched_pages": True})
    cfg.connectors.append(ConnectorConfig(type="webwatch", name="webwatch"))
    athena = Athena(cfg, client=FakeClient([]))
    klasio, dokan = _ids(athena)
    store = WatchStore(athena.db, "test")
    store.add(by="lead", url="https://klasio.example.com/changelog", product_id=klasio)
    store.add(by="lead", url="https://dokan.example.com/changelog", product_id=dokan)
    conn = athena.connectors.get("webwatch")
    assert len(conn.pages()) == 2
    routines.set_switches(athena, klasio, {"page_watch": False}, by="lead")
    assert [p["url"] for p in conn.pages()] == ["https://dokan.example.com/changelog"]


async def test_voice_of_the_customer_skips_a_switched_off_project(tmp_path):
    athena = _athena(tmp_path, voice_of_customer=True)
    klasio, dokan = _ids(athena)
    for pid in (klasio, dokan):
        _case(athena, pid, created_at=now() - timedelta(days=1))
    routines.set_switches(athena, klasio, {"voc": False}, by="lead")
    athena.config.feedback.voc.weekday = now().weekday()
    athena.config.feedback.voc.hour = 0
    assert await athena.feedback.maybe_post_voc(now()) == 1
    assert athena.db.kv_get("voc_report", klasio) is None and athena.db.kv_get("voc_report", dokan) is not None


async def test_release_follow_ups_are_not_drafted_for_a_switched_off_project(tmp_path):
    from athena.db_releases import Release

    athena = _athena(tmp_path, release_followups=True)
    klasio, _ = _ids(athena)
    case_id = _case(athena, klasio, status="escalated")
    with athena.db.session() as s:
        rel = Release(product_id=klasio, repo="acme/klasio", tag="v2.3.1", matched={"case_ids": [case_id]})
        s.add(rel)
        s.flush()
        rel_id = rel.id
    routines.set_switches(athena, klasio, {"release_followups": False}, by="lead")
    assert await athena.releases.mark_deployed(rel_id, by="lead") == []
    with athena.db.session() as s:
        assert s.get(Release, rel_id).status == "deployed"  # the deploy is still recorded


# ----- the Routines page ------------------------------------------------------------------------------------------------


@pytest.fixture
def client(athena):
    with TestClient(create_app(athena, run_loop=False)) as c:
        yield c


def _token(client: TestClient, path: str, auth: tuple[str, str]) -> str:
    import re

    html = client.get(path, auth=auth).text
    return re.search(r'name="token" value="([0-9a-f]+)"', html).group(1)


def test_routines_page_shows_real_state_and_saves_switches(athena, client):
    klasio, _ = _ids(athena)
    r = client.get("/routines/klasio?flow=setup", auth=LEAD)  # the setup flow's step
    assert r.status_code == 200
    html = r.text
    assert "What Athena does on her own" in html and "First-response SLA nudges" in html
    assert "Off for this Athena" in html  # e.g. the tech watch, whose flag is off
    assert "can&#39;t be switched off per product" in html or "can't be switched off per product" in html
    assert "Athena&#39;s routines" in html or "Athena's routines" in html
    token = _token(client, "/routines/klasio?flow=setup", LEAD)
    shown = [r.id for r in routines.ROUTINES]
    on = [rid for rid in shown if rid not in ("sla_nudges", "stalled")]
    r = client.post("/routines/klasio", data={"token": token, "shown": shown, "on": on, "next": "stay", "flow": "setup"},
                    auth=LEAD, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/routines/klasio?flow=setup")
    assert routines.switched_off(athena.db, klasio) == {"sla_nudges", "stalled"}
    assert routines.reviewed(athena, klasio)
    # a filtered view only saves the routines it showed; in the flow, saving goes on to the tech watch
    r = client.post("/routines/klasio", data={"token": token, "shown": ["stalled"], "on": ["stalled"], "flow": "setup"},
                    auth=LEAD, follow_redirects=False)
    assert r.headers["location"] == "/routines/klasio/tech-watch?flow=setup"
    assert routines.switched_off(athena.db, klasio) == {"sla_nudges"}
    # in the console, saving stays on Settings → Routines with a callout
    r = client.post("/routines/klasio", data={"token": token, "shown": ["sla_nudges"], "on": ["sla_nudges"]}, auth=LEAD,
                    follow_redirects=False)
    assert r.headers["location"].startswith("/settings/routines?project=klasio&done=Saved")
    r = client.post("/routines/klasio/all-on", data={"token": token}, auth=LEAD, follow_redirects=False)
    assert r.status_code == 303 and routines.switched_off(athena.db, klasio) == frozenset()
    assert r.headers["location"].startswith("/settings/routines?project=klasio")


def test_routines_page_filters_and_access(athena, client):
    assert client.get("/routines/klasio", auth=AGENT).status_code == 403  # support engineers don't change routines
    assert client.get("/settings/routines", auth=AGENT).status_code == 403
    assert client.get("/routines/nope", auth=LEAD).status_code == 404
    auto = client.get("/settings/routines?project=klasio&show=auto", auth=LEAD).text
    assert "First-response SLA nudges" in auto and "Review invites" not in auto  # L3 waits for a person
    person = client.get("/routines/klasio?show=person", auth=LEAD).text  # redirects to Settings → Routines
    assert "24-hour follow-up" in person and "Stalled cases" not in person
    r = client.get("/routines", auth=LEAD, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/settings/routines?project=")
    r = client.get("/routines?flow=setup", auth=LEAD, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/routines/") and "flow=setup" in r.headers["location"]


def test_routines_api(athena, client):
    klasio, _ = _ids(athena)
    r = client.get("/api/routines/klasio", auth=AGENT)
    assert r.status_code == 200 and r.json()["summary"]["total"] == len(routines.ROUTINES)
    assert client.put("/api/routines/klasio", json={"stalled": False}, auth=AGENT).status_code == 403
    r = client.put("/api/routines/klasio", json={"stalled": False}, auth=LEAD)
    assert r.status_code == 200 and not {x["id"]: x for x in r.json()["routines"]}["stalled"]["on"]
    bad = client.put("/api/routines/klasio", json={"risk_flags": False}, auth=LEAD)
    assert bad.status_code == 400 and "can't be switched off" in bad.json()["detail"]


# ----- the Tech watch page ----------------------------------------------------------------------------------------------


@pytest.fixture
def watch_client(tmp_path):
    athena = _athena(tmp_path, vuln_watch=True)
    athena.techwatch.transport = httpx.MockTransport(lambda r: httpx.Response(200, json={"results": [{}, {}]}))
    with TestClient(create_app(athena, run_loop=False)) as c:
        yield athena, c


def test_tech_watch_page_edits_the_stack_sources_owner_and_hour(watch_client):
    athena, client = watch_client
    klasio, _ = _ids(athena)
    html = client.get("/routines/klasio/tech-watch", auth=LEAD).text
    assert "Daily tech and vulnerability watch" in html and "No components yet" in html
    token = _token(client, "/routines/klasio/tech-watch", LEAD)
    base = "/routines/klasio/tech-watch"
    r = client.post(f"{base}/stack", data={"token": token, "ecosystem": "Packagist", "name": "dompdf/dompdf", "version": "3.1.2"},
                    auth=LEAD, follow_redirects=False)
    assert r.status_code == 303
    client.post(f"{base}/stack", data={"token": token, "ecosystem": "platform", "name": "PHP", "version": ">=8.1"}, auth=LEAD)
    stack = athena.techwatch.stack(athena.products.get(klasio))
    assert {(i.ecosystem, i.name) for i in stack} == {("Packagist", "dompdf/dompdf"), ("platform", "PHP")}
    client.post(f"{base}/stack", data={"token": token, "ecosystem": "platform", "name": "Node", "version": "20.x"}, auth=LEAD)
    node = next(i for i in athena.techwatch.stack(athena.products.get(klasio)) if i.name == "Node")
    assert node.constraint == "20.x" and node.version and node.version.startswith("20")
    client.post(f"{base}/stack/remove", data={"token": token, "ecosystem": "platform", "name": "Node"}, auth=LEAD)
    php = next(i for i in stack if i.name == "PHP")
    assert php.constraint == ">=8.1" and php.version == "8.1" and php.cpe  # a constraint: its lowest allowed version
    bad = client.post(f"{base}/stack", data={"token": token, "ecosystem": "cobol", "name": "x"}, auth=LEAD, follow_redirects=False)
    assert "unknown+ecosystem" in bad.headers["location"] or "unknown%20ecosystem" in bad.headers["location"]
    client.post(f"{base}/stack/remove", data={"token": token, "ecosystem": "platform", "name": "php"}, auth=LEAD)
    assert [i.name for i in athena.techwatch.stack(athena.products.get(klasio))] == ["dompdf/dompdf"]
    client.post(f"{base}/settings", data={"token": token, "run_hour": "6", "security_owner": "lead",
                                          "repos": "acme/klasio", "sources_form": "1", "sources": ["osv"]}, auth=LEAD)
    product = athena.products.get(klasio)
    assert athena.techwatch.run_hour() == 6 and athena.techwatch.settings(product)["security_owner"] == "lead"
    assert athena.techwatch.settings(product)["repos"] == ["acme/klasio"]
    assert athena.techwatch.sources_for(product) == ["osv"]  # GitHub advisories switched off for this project
    html = client.get(base, auth=LEAD).text
    assert "dompdf/dompdf" in html and "acme/klasio" in html and "06:00" in html


async def test_found_items_can_be_removed_and_a_check_runs_now(watch_client):
    athena, client = watch_client
    klasio, _ = _ids(athena)
    with athena.db.session() as s:
        p = s.get(Product, klasio)
        p.settings = {**(p.settings or {}), "stack_found": {"items": [{"ecosystem": "npm", "name": "lodash", "version": "4.17.20",
                                                                        "source": "acme/klasio:package-lock.json", "pinned": True}]}}
    token = _token(client, "/routines/klasio/tech-watch", LEAD)
    assert "package-lock.json" in client.get("/routines/klasio/tech-watch", auth=LEAD).text
    client.post("/routines/klasio/tech-watch/stack/remove", data={"token": token, "ecosystem": "npm", "name": "lodash"}, auth=LEAD)
    assert athena.techwatch.stack(athena.products.get(klasio)) == []
    with athena.db.session() as s:
        s.add(VulnItem(org_id="test", product_id=klasio, advisory_id="CVE-2024-1", source="osv", ecosystem="npm", package="x",
                       status="not_applicable", reason="1.6.7 is outside the affected range", severity="low"))
    html = client.get("/routines/klasio/tech-watch", auth=LEAD).text
    assert "Checked and didn" in html and "CVE-2024-1" in html and "outside the affected range" in html
    r = client.post("/routines/klasio/tech-watch/run", data={"token": token}, auth=LEAD, follow_redirects=False)
    assert r.status_code == 303 and "checked" in r.headers["location"]
    assert athena.db.kv_get("techwatch_digest", klasio) is not None
    with athena.db.session() as s:
        s.add(VulnItem(org_id="test", product_id=klasio, advisory_id="GHSA-xxxx", source="ghsa", ecosystem="Packagist",
                       package="dompdf/dompdf", version="3.1.2", fixed_version="3.1.5", status="applies", severity="high",
                       reason="3.1.2 is inside the affected range <3.1.5", case_id="case_1"))
    await athena.techwatch.post_digest(athena.products.get(klasio))
    html = client.get("/routines/klasio/tech-watch", auth=LEAD).text
    assert "Tech digest · Klasio" in html and "GHSA-xxxx" in html and "fixed in 3.1.5" in html and 'href="/cases/case_1"' in html
    r = client.post("/routines/klasio/tech-watch/start", data={"token": token, "flow": "setup"}, auth=LEAD, follow_redirects=False)
    assert r.headers["location"] == "/routines/klasio/goals?flow=setup" and routines.runs(athena.db, "tech_watch", klasio)


def test_tech_watch_page_says_how_to_turn_it_on(athena, client):
    html = client.get("/routines/klasio/tech-watch?flow=setup", auth=LEAD).text
    assert "vuln_watch" in html and "Run a check now" not in html.split("For developers")[0].split("wizard-foot")[-1]
    assert "Run a check now" not in client.get("/routines/klasio/tech-watch", auth=LEAD).text
    token = _token(client, "/routines/klasio/tech-watch", LEAD)
    r = client.post("/routines/klasio/tech-watch/run", data={"token": token}, auth=LEAD, follow_redirects=False)
    assert r.status_code == 303 and "error=" in r.headers["location"]


def test_where_they_post_follows_each_chat_routes(tmp_path):
    from athena.web.routines import where_they_post
    from test_slack import build

    athena, bot, fake = build(tmp_path, routes=[{"product": "klasio", "channel": "#klasio-support"},
                                                 {"notice": "briefing", "channel": "#leads"}])
    athena.config.products = ["Klasio"]
    athena.products.sync(athena.config.products)
    athena.config.features = {"slack_bot": True, "chat_routing": True}
    athena.config.proactive.daily_briefing_hour = 9
    product = athena.products.resolve("klasio")
    posts = {p["channel"]: p["what"] for p in where_they_post(athena, product, routines.state(athena, product))}
    assert "First-response SLA nudges" in posts["#klasio-support"] and "Stalled cases" in posts["#klasio-support"]
    assert posts["#leads"] == "Daily briefing"
    routines.set_switches(athena, product.id, {"sla_nudges": False}, by="lead")
    posts = {p["channel"]: p["what"] for p in where_they_post(athena, product, routines.state(athena, product))}
    assert "First-response SLA nudges" not in posts["#klasio-support"]  # switched off: it posts nowhere


async def test_edit_learning_skips_a_switched_off_project(tmp_path):
    from athena.db_learning import DraftEdit
    from test_edit_learning import ORIGINAL, case, send

    athena = Athena(make_config(tmp_path, products=["Klasio"], features={"edit_learning": True}), client=FakeClient([]))
    routines.set_switches(athena, athena.products.resolve("klasio").id, {"edit_learning": False}, by="lead")
    await send(athena, await case(athena), ORIGINAL, edit="Hi Priya,\n\nStarter includes 5 classrooms.\n\nCheers")
    with athena.db.session() as s:
        assert s.scalars(select(DraftEdit)).first() is None  # nothing learned from this project's edits
