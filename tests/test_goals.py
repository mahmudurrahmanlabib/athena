"""Goals and quests (design 07b): measured from records, points only for outcomes, quests done when the record says so,
and the leaderboard off by default and per project."""

from __future__ import annotations

import re
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena import goals
from athena.db import AuditEvent, Case, DevIssue, Draft, Knowledge, Outbound, QuestLog, now
from athena.db_feedback import CsatResponse
from athena.runtime import Athena
from athena.web.app import create_app

from conftest import FakeClient, make_config

LEAD = ("lead", "lead-token")
AGENT = ("agent", "agent-token")


@pytest.fixture
def athena(tmp_path) -> Athena:
    return Athena(make_config(tmp_path, products=["Klasio", "Dokan"], features={"csat_survey": True}), client=FakeClient([]))


def _klasio(athena: Athena) -> str:
    return athena.products.resolve("klasio").id


def _case(athena: Athena, product_id: str, **fields) -> str:
    with athena.db.session() as s:
        c = Case(org_id="test", kind="customer", title=fields.pop("title", "CSV import times out"), product_id=product_id,
                 connector="desk", **fields)
        s.add(c)
        s.flush()
        return c.id


def _sent(athena: Athena, case_id: str, kind: str, at: datetime) -> None:
    with athena.db.session() as s:
        d = Draft(case_id=case_id, thread_key=f"{case_id}:{kind}", kind=kind, body="...", status="sent", content_hash="x")
        s.add(d)
        s.flush()
        s.add(Outbound(draft_id=d.id, idempotency_key=f"{d.id}:1", status="sent", sent_at=at))


# ----- windows and measuring -------------------------------------------------------------------------------------------


def test_windows_are_calendar_periods_in_the_persons_time_zone():
    at = datetime(2026, 11, 15, 12, 0)  # a Sunday
    start, end, label, days = goals.window("week", "UTC", at)
    assert (start, end, days) == (datetime(2026, 11, 9), datetime(2026, 11, 16), 7) and label == "Mon 9 to Sun 15 November"
    assert goals.window("month", "UTC", at)[2:] == ("November 2026", 30)
    assert goals.window("quarter", "UTC", at)[:3] == (datetime(2026, 10, 1), datetime(2027, 1, 1), "October to December 2026")
    assert goals.window("quarter", "UTC", at, back=1)[0] == datetime(2026, 7, 1)
    assert goals.window("week", "Asia/Dhaka", at)[0] == datetime(2026, 11, 8, 18, 0)  # local midnight, in UTC
    with pytest.raises(goals.GoalError):
        goals.window("year", "UTC", at)


def test_every_metric_is_counted_from_records(athena):
    klasio = _klasio(athena)
    start, end = now() - timedelta(days=1), now() + timedelta(minutes=1)
    t = now() - timedelta(hours=3)
    quick = _case(athena, klasio, created_at=t, first_response_at=t + timedelta(minutes=1), assignee="agent")
    slow = _case(athena, klasio, created_at=t, first_response_at=t + timedelta(minutes=50))
    _sent(athena, quick, "ack", t + timedelta(minutes=1))  # the automatic acknowledgment doesn't count
    _sent(athena, quick, "reply", t + timedelta(minutes=20))
    _sent(athena, slow, "reply", t + timedelta(minutes=60))
    assert goals.measure(athena, "first_response", klasio, start, end) == (40.0, 2)
    assert goals.measure(athena, "first_response", klasio, start, end, person="agent") == (20.0, 1)
    assert goals.measure(athena, "sla_rate", klasio, start, end) == (50.0, 2)  # the SLA nudges' clock: ack counts
    athena.supervisor.resolve(quick, root_cause="x", resolution="y", evidence=["customer confirmed"], actor="agent")
    assert goals.measure(athena, "resolution", klasio, start, end)[0] == pytest.approx(3.0, abs=0.1)
    athena.db.audit("test", "desk", "case.reopened", quick)
    assert goals.measure(athena, "reopen_rate", klasio, start, end) == (100.0, 1)
    with athena.db.session() as s:
        s.add(CsatResponse(org_id="test", case_id=quick, product_id=klasio, token="t1", score=5, answered_at=now()))
        s.add(CsatResponse(org_id="test", case_id=slow, product_id=klasio, token="t2", score=3, answered_at=now()))
        k = Knowledge(org_id="test", title="Resetting a stuck import", body="...", product_id=klasio)
        s.add(k)
        s.flush()
        s.add(DevIssue(case_id=quick, state="verified", updated_at=now()))
    assert goals.measure(athena, "csat", klasio, start, end) == (4.0, 2)
    athena.knowledge.set_status(k.id, "verified", actor="agent")
    assert goals.measure(athena, "knowledge_verified", klasio, start, end, person="agent")[0] == 1.0
    assert goals.measure(athena, "knowledge_verified", athena.products.resolve("dokan").id, start, end)[0] == 0.0
    assert goals.measure(athena, "issues_verified", klasio, start, end, person="agent")[0] == 1.0
    assert goals.measure(athena, "resolution", klasio, start - timedelta(days=9), start) == (None, 0)  # nothing to count


def test_goals_are_added_measured_changed_and_removed(athena):
    klasio = _klasio(athena)
    g = goals.add_goal(athena, klasio, "first_response", None, by="lead")
    assert g.target == 30  # the policy's own first-response target
    with pytest.raises(goals.GoalError, match="already a goal"):
        goals.add_goal(athena, klasio, "first_response", 20, by="lead")
    with pytest.raises(goals.GoalError, match="out of range"):
        goals.add_goal(athena, klasio, "sla_rate", 140, by="lead")
    kb = goals.add_goal(athena, klasio, "knowledge_verified", "15", by="lead")
    rows = {r["metric"]: r for r in goals.goal_rows(athena, klasio, period="month", tz="UTC")}
    assert rows["first_response"]["now_text"] == "No cases yet" and rows["first_response"]["target_text"] == "30 min or less"
    assert rows["knowledge_verified"]["target_text"].endswith("this month") and rows["knowledge_verified"]["now_text"] == "0 so far"
    goals.update_goal(athena, kb.id, by="lead", target=20, enabled=False)
    row = next(r for r in goals.goal_rows(athena, klasio, period="week", tz="UTC") if r["metric"] == "knowledge_verified")
    assert row["target_text"] == "20 this week" and not row["enabled"] and row["pct"] == 0
    goals.remove_goal(athena, g.id, by="lead")
    assert [x.metric for x in goals.goals(athena, klasio)] == ["knowledge_verified"]
    with athena.db.session() as s:
        actions = [e.action for e in s.scalars(select(AuditEvent).where(AuditEvent.action.like("goal.%")))]
    assert actions == ["goal.added", "goal.added", "goal.updated", "goal.removed"]


def test_satisfaction_goal_needs_its_feature(tmp_path):
    athena = Athena(make_config(tmp_path, products=["Klasio"]), client=FakeClient([]))
    with pytest.raises(goals.GoalError, match="csat_survey"):
        goals.add_goal(athena, _klasio(athena), "csat", 4.5, by="lead")
    assert "csat" not in {m.key for m in goals.available_metrics(athena.config)}


# ----- points ---------------------------------------------------------------------------------------------------------


async def test_points_come_only_from_outcomes(athena):
    klasio = _klasio(athena)
    start, end = now() - timedelta(hours=1), now() + timedelta(minutes=1)
    case_id = _case(athena, klasio, assignee="agent", status="investigating")
    d = await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="reply", body="Fixed it", case_id=case_id))
    await athena.dispatcher.approve(d.id, "agent", revision=d.revision, content_hash=d.content_hash)  # approving earns nothing on its own
    assert goals.points_for(athena, "agent", start, end)["total"] == 0
    athena.supervisor.resolve(case_id, root_cause="x", resolution="y", evidence=["customer confirmed"], actor="agent")
    with athena.db.session() as s:
        s.add(DevIssue(case_id=case_id, state="verified", updated_at=now()))
        s.add(CsatResponse(org_id="test", case_id=case_id, product_id=klasio, token="t", score=5, answered_at=now()))
        k = Knowledge(org_id="test", title="Fact", body="...", product_id=klasio)
        s.add(k)
    athena.knowledge.set_status(k.id, "verified", actor="agent")
    points = goals.points_for(athena, "agent", start, end)
    assert points["total"] == 20 + 15 + 10 + 5
    athena.db.audit("test", "desk", "case.reopened", case_id)
    assert goals.points_for(athena, "agent", start, end)["total"] == 50 - 20  # a reopen takes the resolution back
    assert goals.points_for(athena, "agent", start, end, product_id=athena.products.resolve("dokan").id)["total"] == 0
    assert {b["title"]: b["text"] for b in goals.badges(athena, "agent")}["First issue followed to verified"] == "Earned"


# ----- quests ---------------------------------------------------------------------------------------------------------


async def test_quests_come_from_records_and_finish_when_the_record_does(athena):
    klasio = _klasio(athena)
    mine = _case(athena, klasio, assignee="agent", title="Priya's import", created_at=now() - timedelta(minutes=25))
    d = await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="reply", body="Try this", case_id=mine))
    with athena.db.session() as s:
        s.add(Knowledge(org_id="test", title="Resetting a stuck import", body="...", status="proposed", product_id=klasio))
    quests = goals.quests_for(athena, "agent")
    by_kind = {q["kind"]: q for q in quests}
    assert set(by_kind) == {"approval", "sla", "knowledge"}
    assert by_kind["approval"]["points"] == 0 and by_kind["sla"]["points"] == 0 and by_kind["knowledge"]["points"] == 5
    assert by_kind["approval"]["href"] == f"/drafts/{d.id}" and "Priya" in by_kind["approval"]["title"]
    assert by_kind["sla"]["urgent"] and by_kind["sla"]["due"].startswith("by ")
    assert all(set(q) >= {"id", "title", "done", "points"} for q in quests)  # the morning page's contract
    assert {q["kind"] for q in goals.quests_for(athena, "junior")} == set()  # L2 can't approve an L3 reply
    with pytest.raises(goals.GoalError, match="still shows"):
        goals.confirm_done(athena, by_kind["approval"]["id"], by="agent")
    with pytest.raises(goals.GoalError, match="isn't yours"):
        goals.snooze(athena, by_kind["approval"]["id"], by="lead")
    goals.snooze(athena, by_kind["knowledge"]["id"], by="agent")
    await athena.dispatcher.approve(d.id, "agent", revision=d.revision, content_hash=d.content_hash)
    again = {q["kind"]: q for q in goals.quests_for(athena, "agent")}
    assert again["approval"]["done"] and again["sla"]["done"]  # the reply went out: the record says both are done
    assert again["knowledge"]["status"] == "snoozed" and not again["knowledge"]["done"]
    with athena.db.session() as s:  # one row per quest per day, the same rows the Slack briefing uses
        keys = sorted(q.quest_key.split(":")[0] for q in s.scalars(select(QuestLog).where(QuestLog.principal_id == "agent")))
    assert keys == ["approval", "knowledge", "sla"]


def test_streak_counts_working_days_with_a_quest_done(athena):
    today = goals.local_now("UTC").date()
    with athena.db.session() as s:
        for back in range(0, 10):
            day = today - timedelta(days=back)
            if day.weekday() < 5:
                s.add(QuestLog(principal_id="agent", day=day.isoformat(), quest_key=f"k{back}", kind="knowledge", status="done"))
    streak = goals.streak(athena, "agent")
    assert streak["days"] == sum(1 for b in range(10) if (today - timedelta(days=b)).weekday() < 5)
    assert all(d["done"] for d in streak["week"] if not d["future"] and d["workday"])


# ----- the leaderboard -------------------------------------------------------------------------------------------------


def test_leaderboard_is_off_by_default_per_project_and_ranks_engineers_only(athena):
    klasio = _klasio(athena)
    assert not goals.leaderboard_on(athena, klasio)
    goals.set_leaderboard(athena, klasio, True, by="lead")
    assert goals.leaderboard_on(athena, klasio) and not goals.leaderboard_on(athena, athena.products.resolve("dokan").id)
    case_id = _case(athena, klasio, assignee="agent", status="investigating")
    athena.supervisor.resolve(case_id, root_cause="x", resolution="y", evidence=["confirmed"], actor="agent")
    board = goals.leaderboard(athena, klasio, tz="UTC")
    assert [(r["id"], r["points"], r["rank"]) for r in board] == [("agent", 20, 1), ("junior", 0, 2)]  # no leads ranked


# ----- the Goals page and API ------------------------------------------------------------------------------------------


@pytest.fixture
def client(athena):
    with TestClient(create_app(athena, run_loop=False)) as c:
        yield c


def _token(client: TestClient, path: str, auth) -> str:
    return re.search(r'name="token" value="([0-9a-f]+)"', client.get(path, auth=auth).text).group(1)


def test_goals_page_first_save_then_edits(athena, client):
    klasio = _klasio(athena)
    html = client.get("/routines/klasio/goals?flow=setup", auth=LEAD).text
    assert "Goals and daily quests" in html and "Save goals and go on duty" in html and "Set goals later" in html
    assert "Quality over volume" in html and "taken back" in html and "Approving a draft" in html
    token = _token(client, "/routines/klasio/goals?flow=setup", LEAD)
    r = client.post("/routines/klasio/goals/setup", data={"token": token, "metric": ["first_response", "knowledge_verified"],
                                                          "target_first_response": "20", "target_knowledge_verified": "15",
                                                          "flow": "setup"},
                    auth=LEAD, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    rows = {g.metric: g for g in goals.goals(athena, klasio)}
    assert set(rows) == {"first_response", "knowledge_verified"} and rows["first_response"].target == 20
    html = client.get("/routines/klasio/goals?period=month&flow=setup", auth=LEAD).text
    assert "First response time" in html and "20 min or less" in html and "Go on duty" in html
    client.post(f"/routines/klasio/goals/{rows['first_response'].id}", data={"token": token, "enabled_form": "1", "enabled": "off"},
                auth=LEAD)
    client.post(f"/routines/klasio/goals/{rows['knowledge_verified'].id}", data={"token": token, "target": "25"}, auth=LEAD)
    rows = {g.metric: g for g in goals.goals(athena, klasio)}
    assert not rows["first_response"].enabled and rows["knowledge_verified"].target == 25
    r = client.post("/routines/klasio/goals/add", data={"token": token, "metric": "csat", "target": "4.6"}, auth=LEAD,
                    follow_redirects=False)
    assert r.status_code == 303 and "csat" in {g.metric for g in goals.goals(athena, klasio)}
    client.post("/routines/klasio/goals/leaderboard", data={"token": token, "on": "on"}, auth=LEAD)
    assert goals.leaderboard_on(athena, klasio)
    assert "Team leaderboard" in client.get("/routines/klasio/goals", auth=LEAD).text


async def test_engineers_see_numbers_and_work_their_own_quests(athena, client):
    klasio = _klasio(athena)
    goals.add_goal(athena, klasio, "resolution", 24, by="lead")
    with athena.db.session() as s:
        s.add(Knowledge(org_id="test", title="Resetting a stuck import", body="...", status="proposed", product_id=klasio))
    html = client.get("/routines/klasio/goals", auth=AGENT).text
    assert "Resolution time" in html and "Your quests for today" in html and "Verify" in html
    assert "Save goals and go on duty" not in html and "Add a goal" not in html  # read-only for engineers
    token = _token(client, "/routines/klasio/goals", AGENT)
    assert client.post("/routines/klasio/goals/add", data={"token": token, "metric": "csat"}, auth=AGENT).status_code == 403
    assert client.get("/routines/klasio/goals?who=lead", auth=AGENT).status_code == 200  # falls back to their own
    [q] = client.get("/api/me/quests", auth=AGENT).json()
    r = client.post(f"/quests/{q['id']}/done", data={"token": token, "next": "/routines/klasio/goals"}, auth=AGENT,
                    follow_redirects=False)
    assert r.status_code == 303 and "error=" in r.headers["location"]  # still waiting in the record
    assert client.post(f"/api/me/quests/{q['id']}/snooze", auth=AGENT).json()["status"] == "snoozed"
    assert client.post(f"/api/me/quests/{q['id']}/done", auth=AGENT).status_code == 409
    assert client.post(f"/api/me/quests/{q['id']}/snooze", auth=LEAD).status_code == 409  # not theirs
    r = client.get("/api/goals/klasio?period=quarter", auth=AGENT)
    assert r.status_code == 200 and r.json()["goals"][0]["metric"] == "resolution"
    assert client.get("/api/goals/klasio?person=lead", auth=AGENT).status_code == 403
    assert client.get("/goals", auth=AGENT, follow_redirects=False).status_code == 200  # a console page, not a redirect


async def test_a_quest_action_never_sends_people_to_another_site(athena, client):
    klasio = _klasio(athena)
    with athena.db.session() as s:
        s.add(Knowledge(org_id="test", title="Resetting a stuck import", body="...", status="proposed", product_id=klasio))
    token = _token(client, "/routines/klasio/goals", AGENT)
    [q] = client.get("/api/me/quests", auth=AGENT).json()
    for bad in ("/\\evil.example", "//evil.example", "https://evil.example", "/x://evil.example"):
        r = client.post(f"/quests/{q['id']}/snooze", data={"token": token, "next": bad}, auth=AGENT, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/goals"), (bad, r.headers["location"])


def test_routines_flow_links_the_three_steps(athena, client):
    html = client.get("/routines/klasio/goals?flow=setup", auth=LEAD).text
    for href in ('href="/routines/klasio?flow=setup"', 'href="/routines/klasio/tech-watch?flow=setup"', 'href="/"'):
        assert href in html
    assert "Athena&#39;s routines · 3 of 3" in html or "Athena's routines · 3 of 3" in html
