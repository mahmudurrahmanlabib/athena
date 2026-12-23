"""The chat app's home (redesign round 3, slice "home"): the glance under the composer (GET /api/me/morning → glance) and
a person's own setup steps (→ my_setup). Every number is counted from records, in the person's scope."""

from __future__ import annotations

from datetime import timedelta

from athena import morning as mornings
from athena.db import Case, Incident, ScheduledJob, now
from athena.profile import mark_onboarding
from test_morning import build, case, draft, p_of, pid, signed_in

GLANCE_KEYS = {"since", "project_id", "approvals", "cases", "incidents", "followups", "new_today", "quests"}


def followup(athena, case_id: str, due, kind: str = "followup_1", status: str = "pending") -> None:
    with athena.db.session() as s:
        s.add(ScheduledJob(case_id=case_id, kind=kind, due_at=due, status=status, dedupe_key=f"{kind}:{case_id}:{due.isoformat()}"))


def test_an_empty_glance_is_all_zeros(tmp_path):
    athena = build(tmp_path)
    client = signed_in(athena)
    g = client.get("/api/me/morning").json()["glance"]
    assert set(g) == GLANCE_KEYS
    assert g["approvals"] == {"count": 0, "oldest": None, "oldest_words": ""}
    assert g["cases"] == {"count": 0, "overdue": 0} and g["incidents"] == {"count": 0, "outages": 0}
    assert g["followups"] == {"count": 0, "overdue": 0} and g["quests"] == {"left": 0, "total": 0}
    assert [(k["kind"], k["slug"], k["count"]) for k in g["new_today"]] == [
        ("ticket", "tickets", 0), ("live_chat", "live-chats", 0), ("query", "queries", 0)]
    client.__exit__(None, None, None)


async def test_the_glance_counts_what_needs_you_and_whats_new_today(tmp_path):
    athena = build(tmp_path)
    athena.config.policy.auto_acknowledge = True
    at = now()
    sla = timedelta(minutes=athena.config.policy.first_response_minutes)
    c1 = await case(athena, 1)
    d1 = await draft(athena, c1)
    late = await case(athena, 2, first_response_at=None, created_at=at - sla - timedelta(minutes=5), last_outbound_at=None)
    c3 = await case(athena, 3, last_inbound_at=at - timedelta(minutes=20), last_outbound_at=at - timedelta(hours=2))
    old = await case(athena, 4, created_at=at - timedelta(days=3))  # not new today
    other = await case(athena, 5, product="Dokan", assignee="kim")
    await draft(athena, other)  # another team's: never counted for Sam
    with athena.db.session() as s:
        inc = Incident(org_id=athena.config.organization_id, title="Klasio is down", signature="klasio-down", severity="sev1")
        s.add(inc)
        s.flush()
        s.get(Case, c3).incident_id = inc.id
    followup(athena, c1, at + timedelta(hours=3))
    followup(athena, old, at - timedelta(minutes=30), kind="followup_2")  # overdue
    followup(athena, c3, at + timedelta(days=3))  # not due yet
    followup(athena, other, at + timedelta(hours=1))  # another team's
    followup(athena, c1, at + timedelta(hours=1), status="done")

    g = mornings.morning(athena, p_of(athena, "sam"))["glance"]  # now: after every case above came in
    assert g["approvals"]["count"] == 1 and g["approvals"]["oldest"] is not None and g["approvals"]["oldest_words"]
    assert g["cases"] == {"count": 2, "overdue": 1}  # the late first response and the reply Sam owes
    assert g["incidents"] == {"count": 1, "outages": 1}
    assert g["followups"] == {"count": 2, "overdue": 1}
    new = {k["kind"]: k["count"] for k in g["new_today"]}
    created_today = {c1, late, c3} if (at - sla - timedelta(minutes=5)).date() == at.date() else {c1, c3}
    assert sum(new.values()) == len(created_today)  # Klasio cases since midnight; Dokan's and the older ones aren't counted
    assert d1.case_id == c1


async def test_the_glance_follows_the_project(tmp_path):
    athena = build(tmp_path)
    await draft(athena, await case(athena, 1))
    await draft(athena, await case(athena, 2, product="Dokan", assignee=None))
    admin = signed_in(athena, "ada@example.com")
    everything = admin.get("/api/me/morning").json()["glance"]
    assert everything["approvals"]["count"] == 2 and everything["project_id"] is None
    assert sum(k["count"] for k in everything["new_today"]) == 2
    dokan = admin.get(f"/api/me/morning?project={pid(athena, 'Dokan')}").json()["glance"]
    assert dokan["approvals"]["count"] == 1 and dokan["project_id"] == pid(athena, "Dokan")
    assert sum(k["count"] for k in dokan["new_today"]) == 1
    admin.__exit__(None, None, None)


def test_quests_left_today(tmp_path, monkeypatch):
    athena = build(tmp_path)
    monkeypatch.setattr(mornings, "quests", lambda *a, **k: [{"id": "q1", "title": "Answer two first responses", "done": True, "points": 5},
                                                              {"id": "q2", "title": "Verify one entry", "done": False, "points": 3}])
    g = mornings.morning(athena, p_of(athena, "sam"))["glance"]
    assert g["quests"] == {"left": 1, "total": 2}


def test_my_setup_lists_the_persons_own_steps_until_they_are_handled(tmp_path):
    from athena.connectors.base import REGISTRY

    athena = build(tmp_path)
    client = signed_in(athena)
    mine = client.get("/api/me/morning").json()["my_setup"]
    assert [s["key"] for s in mine["steps"]] == ["claude", "hours"]  # no Crisp website or Slack bot yet: no step for them
    athena.connectors.add(REGISTRY["crisp"]("klasio-crisp", {"website_id": "w", "identifier": "i", "key": "k"}, athena.connectors.ctx))
    athena.connectors.add(REGISTRY["slack"]("slack", {"bot_token": "xoxb-test", "signing_secret": "s"}, athena.connectors.ctx))
    mine = client.get("/api/me/morning").json()["my_setup"]
    assert [s["key"] for s in mine["steps"]] == ["crisp", "claude", "hours", "slack"]
    assert all(s["state"] == "" and s["href"] == f"/welcome/{s['key']}" and s["title"] for s in mine["steps"])
    assert mine["left"] == 4 and mine["next"] == "crisp"
    mark_onboarding(athena.db, "sam", "crisp", by="sam", skipped=True)
    mark_onboarding(athena.db, "sam", "hours", by="sam")
    mine = client.get("/api/me/morning").json()["my_setup"]
    assert {s["key"]: s["state"] for s in mine["steps"]} == {"crisp": "skipped", "claude": "", "hours": "done", "slack": ""}
    assert mine["left"] == 2 and mine["next"] == "claude"
    admin = signed_in(athena, "ada@example.com")
    assert admin.get("/api/me/morning").json()["my_setup"] is None  # Admins have the install's setup instead
    client.__exit__(None, None, None)
    admin.__exit__(None, None, None)


def test_without_accounts_there_is_no_own_setup(tmp_path):
    from fastapi.testclient import TestClient

    from athena.runtime import Athena
    from athena.web.app import create_app

    from conftest import FakeClient, make_config

    athena = Athena(make_config(tmp_path), client=FakeClient([]))
    with TestClient(create_app(athena, run_loop=False)) as client:
        reviewer = next(iter(athena.config.reviewers))
        data = client.get("/api/me/morning", auth=(reviewer.id, reviewer.token)).json()
    assert data["my_setup"] is None and set(data["glance"]) == GLANCE_KEYS
