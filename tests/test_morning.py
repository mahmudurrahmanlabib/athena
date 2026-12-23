"""Your morning (/morning, design A7) and contracts C1 (GET /api/me/morning) and C2 (GET /api/me/projects): what needs you,
most urgent first with simple time estimates, what Athena already did since your shift, and your auto-send choice.
Every number comes from records."""

from __future__ import annotations

import sys
import types
from datetime import datetime, timedelta
from typing import Any

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

import athena as athena_pkg
from athena import morning as mornings
from athena.access import set_user_projects
from athena.db import Case, Draft, Incident, Product, QuestLog, now
from athena.db_autosend import AutoSend
from athena.identity import CLI
from athena.profile import Hours, Profile, get_profile, update_profile
from athena.runtime import Athena
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PW = "correct horse battery staple 7"
C1_KEYS = {"date", "greeting", "first_name", "shift", "projects", "needs_you", "already_done", "meetings", "auto_send", "quests"}
ITEM_KEYS = {"kind", "id", "title", "why", "action", "href", "product_id", "est_minutes", "due_at"}


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)


def build(tmp_path: Any, **features: bool) -> Athena:
    cfg = make_config(tmp_path, products=["Klasio", "Dokan"], features={"accounts": True, "team_scope": True, **features})
    athena = Athena(cfg, client=FakeClient([]))
    athena.accounts.hasher = FAST
    for email, role, name, project in (("ada@example.com", "admin", "Ada Lovelace", None),
                                       ("sam@example.com", "engineer", "Sam Rivera", "Klasio"),
                                       ("kim@example.com", "engineer", "Kim Lee", "Dokan"),
                                       ("lou@example.com", "lead", "Lou Reed", "Dokan")):
        user, temp = athena.accounts.create(email=email, role=role, name=name, by=CLI)
        athena.accounts.change_password(user.id, temp, PW)
        if project:
            set_user_projects(athena.db, user.id, [pid(athena, project)], by="ada")
    return athena


def pid(athena: Athena, name: str) -> str:
    return athena.products.resolve(name).id  # type: ignore[union-attr]


def signed_in(athena: Athena, email: str = "sam@example.com") -> TestClient:
    client = TestClient(create_app(athena, run_loop=False))
    client.__enter__()
    assert client.post("/login", data={"email": email, "password": PW}, follow_redirects=False).status_code == 303
    return client


async def case(athena: Athena, n: int, *, product: str = "Klasio", assignee: str | None = "sam", **fields: Any) -> str:
    case_id = (await athena.ingest(message_event(body=f"Question {n}", thread=f"t{n}", key=f"m{n}", product=product))).case_id
    with athena.db.session() as s:
        c = s.get(Case, case_id)
        c.assignee = assignee
        for k, v in fields.items():
            setattr(c, k, v)
    return case_id  # type: ignore[return-value]


async def draft(athena: Athena, case_id: str, body: str = "Here's how to fix it.", **kw: Any) -> Draft:
    return await athena.dispatcher.submit(athena.dispatcher.create_draft(kind=kw.pop("kind", "reply"), body=body, case_id=case_id, **kw))


def p_of(athena: Athena, user_id: str) -> Any:
    return athena.identity.get(user_id)


# ----- C1 / C2 shapes ---------------------------------------------------------------------------------------------


def test_an_empty_morning_is_honest(tmp_path):
    athena = build(tmp_path)
    client = signed_in(athena)
    data = client.get("/api/me/morning").json()
    assert C1_KEYS <= set(data)
    assert data["first_name"] == "Sam" and data["greeting"] in ("Good morning", "Good afternoon", "Good evening")
    assert data["needs_you"] == [] and data["already_done"] == [] and data["meetings"] == [] and data["quests"] == []
    assert set(data["shift"]) >= {"start", "end", "on_shift", "next_change"}
    assert set(data["auto_send"]) >= {"project_allows", "permitted", "mine", "effective"}
    assert data["auto_send"]["project_allows"] == {pid(athena, "Klasio"): "off"} and data["auto_send"]["mine"] == "off"
    assert data["projects"] == [{"id": pid(athena, "Klasio"), "slug": "klasio", "name": "Klasio", "logo": None, "needs_you": 0}]
    page = client.get("/morning").text
    assert "Good " in page and "Nothing needs you today" in page and "You're clear for now" in page
    assert "Nothing new since then" in page and "Finish setting up" in page and "/static/agent.css" in page
    client.__exit__(None, None, None)


def test_projects_c2_and_the_logo(tmp_path):
    athena = build(tmp_path)
    with athena.db.session() as s:
        s.get(Product, pid(athena, "Klasio")).settings = {"logo": "logos/klasio.png"}
    client = signed_in(athena)
    assert client.get("/api/me/projects").json() == [{"id": pid(athena, "Klasio"), "slug": "klasio", "name": "Klasio",
                                                      "logo": f"/products/{pid(athena, 'Klasio')}/logo", "needs_you": 0}]
    admin = signed_in(athena, "ada@example.com")
    assert [p["slug"] for p in admin.get("/api/me/projects").json()] == ["dokan", "klasio"]
    client.__exit__(None, None, None)
    admin.__exit__(None, None, None)


# ----- needs you ---------------------------------------------------------------------------------------------------


async def test_needs_you_in_order_with_estimates(tmp_path):
    athena = build(tmp_path)
    at = now()
    sla = timedelta(minutes=athena.config.policy.first_response_minutes)
    c1 = await case(athena, 1)
    d1 = await draft(athena, c1, evidence=["kb_0123456789ab: steps"])
    c2 = await case(athena, 2)
    long = await draft(athena, c2, body="x" * 1500)
    c3 = await case(athena, 3, first_response_at=None, created_at=at - sla + timedelta(minutes=5), last_outbound_at=None)
    c4 = await case(athena, 4, last_inbound_at=at - timedelta(minutes=20), last_outbound_at=at - timedelta(hours=2))
    await case(athena, 5, last_inbound_at=at - timedelta(hours=3), last_outbound_at=at - timedelta(hours=1))  # their turn: not listed
    c6 = await case(athena, 6, product="Dokan", assignee="kim")
    await draft(athena, c6)  # another team's draft: Sam never sees it
    high = await draft(athena, c1, kind="action", required_level=4, action={"name": "issue_refund"})  # above Sam's level
    with athena.db.session() as s:
        inc = Incident(org_id=athena.config.organization_id, title="Klasio is down", signature="klasio-down", severity="sev1")
        s.add(inc)
        s.flush()
        s.get(Case, c4).incident_id = inc.id
        inc_id = inc.id
    athena.knowledge.add("Reset a password", "From Settings.", status="proposed", product_id=pid(athena, "Klasio"))

    items = mornings.needs_you(athena, p_of(athena, "sam"), at)
    kinds = [(it.kind, it.id) for it in items]
    assert kinds[0] == ("incident", inc_id)
    assert ("draft", d1.id) in kinds and ("draft", long.id) in kinds and ("case", c3) in kinds and ("case", c4) in kinds
    assert ("draft", high.id) not in kinds and all(it.product_id != pid(athena, "Dokan") for it in items)
    assert kinds[-1] == ("knowledge", f"knowledge:{pid(athena, 'Klasio')}") and len([k for k in kinds if k[1] in (c1, c2)]) == 0  # drafted cases show as drafts
    assert items[-1].product_id == pid(athena, "Klasio"), "one knowledge item per product"
    by = {it.id: it for it in items}
    assert by[d1.id].est_minutes == 3 and by[long.id].est_minutes == 5 and by[c4].est_minutes == 10 and by[inc_id].est_minutes == 15
    assert by[d1.id].href == f"/drafts/{d1.id}" and by[d1.id].action == "Review" and "cites 1 source" in by[d1.id].why
    assert by[d1.id].title == "Review the reply to Priya Raman" and by[d1.id].tag == "L3"
    assert by[c4].title == "Reply to Priya Raman" and "needs your words" in by[c4].why
    assert by[c3].timer.startswith("SLA") and by[c3].tone == "warn" and by[c3].due_at is not None
    assert by[inc_id].timer == "Outage" and by[inc_id].href == f"/cases/{c4}"
    due = [it for it in items if it.due_at is not None]
    assert due == sorted(due, key=lambda it: it.due_at)

    data = mornings.morning(athena, p_of(athena, "sam"), at=at)
    assert all(ITEM_KEYS <= set(it) for it in data["needs_you"])
    assert data["est_minutes"] == sum(it.est_minutes for it in items) and data["needs_you_total"] == len(items)
    assert data["projects"][0]["needs_you"] == len([it for it in items if it.product_id == pid(athena, "Klasio")])


async def test_the_morning_page_lists_each_draft_to_open_not_to_bulk_approve(tmp_path):
    athena = build(tmp_path, auto_send=True)
    c1 = await case(athena, 1)
    d1 = await draft(athena, c1)
    client = signed_in(athena)
    page = client.get("/morning").text
    assert "1 thing needs you today" in page and "about 3 min" in page and "Start here" in page
    assert f'href="/drafts/{d1.id}"' in page and "Review the reply to Priya Raman" in page
    assert "Approve all" not in page and "/ui/drafts/" not in page  # approving happens on the draft's own page
    assert "1 draft is waiting for your Approve." in page
    client.__exit__(None, None, None)


async def test_an_engineer_sees_their_product_and_the_product_filter(tmp_path):
    athena = build(tmp_path)
    await draft(athena, await case(athena, 1))
    await draft(athena, await case(athena, 2, product="Dokan", assignee=None))
    lead = signed_in(athena, "kim@example.com")  # an Engineer on Dokan
    data = lead.get("/api/me/morning").json()
    assert [it["product_id"] for it in data["needs_you"]] == [pid(athena, "Dokan")]
    everyone = signed_in(athena, "lou@example.com")  # a Lead sees every product (round 8)
    assert {it["product_id"] for it in everyone.get("/api/me/morning").json()["needs_you"]} == {pid(athena, "Dokan"), pid(athena, "Klasio")}
    everyone.__exit__(None, None, None)
    admin = signed_in(athena, "ada@example.com")
    data = admin.get("/api/me/morning").json()
    assert {p["slug"]: p["needs_you"] for p in data["projects"]} == {"klasio": 1, "dokan": 1}
    only = admin.get(f"/api/me/morning?project={pid(athena, 'Dokan')}").json()
    assert only["project_id"] == pid(athena, "Dokan") and [it["product_id"] for it in only["needs_you"]] == [pid(athena, "Dokan")]
    assert admin.get("/api/me/morning?project=nope").json()["project_id"] is None
    admin.get(f"/project?to={pid(athena, 'Klasio')}&next=/morning")  # the shell's project switcher narrows the page too
    page = admin.get("/morning").text
    assert "1 thing needs you on Klasio" in page and "Finish setting up" not in page  # admins have their own setup
    lead.__exit__(None, None, None)
    admin.__exit__(None, None, None)


async def test_a_case_held_for_a_person_by_background_work(tmp_path):
    athena = build(tmp_path, background_work=True)
    c1 = await case(athena, 1, assignee=None)
    athena.background.waiting = lambda: [c1]  # type: ignore[method-assign]
    items = mornings.needs_you(athena, p_of(athena, "sam"))
    assert [(it.kind, it.id, it.action) for it in items] == [("case", c1, "Open")] and "holding this one" in items[0].why


# ----- what Athena already did ----------------------------------------------------------------------------------------


async def test_already_done_counts_since_the_last_shift(tmp_path):
    athena = build(tmp_path)
    c1 = await case(athena, 1)
    await draft(athena, c1)
    await case(athena, 2, product="Dokan", assignee="kim")  # another team's work isn't counted for Sam
    athena.knowledge.add("Reset", "From Settings.", status="proposed", product_id=pid(athena, "Klasio"))
    since = now() - timedelta(hours=1)
    done = {d["kind"]: d for d in mornings.already_done(athena, p_of(athena, "sam"), since)}
    assert done["draft"]["title"] == "1 reply drafted" and done["case"]["title"] == "1 case taken in"
    assert done["knowledge"]["title"] == "1 knowledge entry proposed" and "incident" not in done
    assert mornings.already_done(athena, p_of(athena, "sam"), now() + timedelta(minutes=1)) == []
    assert mornings.already_done(athena, p_of(athena, "sam"), since, project_id=pid(athena, "Dokan")) == []


def test_shift_and_last_shift_end():
    p = Profile(timezone="Europe/Berlin")  # Mon–Fri 09:00–17:30
    monday_10 = datetime(2026, 11, 16, 9, 0)  # 10:00 in Berlin
    s = mornings.shift(p, monday_10)
    assert (s["start"], s["end"], s["on_shift"], s["local_time"]) == ("09:00", "17:30", True, "10:00")
    assert s["next_change"] == "2026-11-16T16:30:00Z"  # 17:30 Berlin
    assert mornings.last_shift_end(p, monday_10) == datetime(2026, 11, 13, 16, 30)  # Friday's end
    sunday = mornings.shift(p, datetime(2026, 11, 15, 12, 0))
    assert sunday["works_today"] is False and sunday["on_shift"] is False and sunday["next_change"] == "2026-11-16T08:00:00Z"
    p = Profile(timezone="Europe/Berlin", weekends=True, weekend_days=["sun"], weekend_hours=Hours("10:00", "14:00"))
    assert mornings.shift(p, datetime(2026, 11, 15, 12, 0))["on_shift"] is True
    night = Profile(hours=Hours("22:00", "06:00"))
    assert mornings.shift(night, datetime(2026, 11, 17, 2, 0))["on_shift"] is True  # Monday's night shift, on Tuesday morning
    assert mornings.since_label(p, None, monday_10) == "In the last 16 hours"
    assert mornings.since_label(p, datetime(2026, 11, 13, 16, 30), monday_10) == "Since your shift ended at 17:30 on Friday"
    assert mornings.fmt_minutes(95) == "1 h 35 min" and mornings.left(monday_10 - timedelta(minutes=1), monday_10) == "Overdue"


# ----- auto-send -----------------------------------------------------------------------------------------------------


def test_auto_send_choice_is_capped_by_the_projects_and_the_admin(tmp_path):
    athena = build(tmp_path, auto_send=True)
    client = signed_in(athena)
    t = client.get("/morning").text.split('name="token" value="')[1].split('"')[0]
    page = client.get("/morning").text
    assert "Not allowed on your products" in page
    r = client.post("/morning/auto-send", data={"token": t, "auto_send": "routine"}, follow_redirects=False)
    assert "error=" in r.headers["location"] and get_profile(athena.db, "sam").auto_send == "off"
    with athena.db.session() as s:
        s.get(Product, pid(athena, "Klasio")).settings = {"auto_send": "routine"}
    assert "Allowed by your admin" in client.get("/morning").text
    r = client.post("/morning/auto-send", data={"token": t, "auto_send": "all"}, follow_redirects=False)
    assert "routine+replies+only" in r.headers["location"] or "routine%20replies%20only" in r.headers["location"]
    r = client.post("/morning/auto-send", data={"token": t, "auto_send": "routine"}, follow_redirects=False)
    assert r.headers["location"].startswith("/morning?done=auto-send")
    data = client.get("/api/me/morning").json()["auto_send"]
    assert (data["mine"], data["effective"], data["ceiling"], data["permitted"]) == ("routine", "routine", "routine", True)
    assert "go out on their own 60 seconds" in client.get("/morning").text
    update_profile(athena.db, "sam", by="ada", auto_send_permitted=False)
    assert client.get("/api/me/morning").json()["auto_send"]["effective"] == "off"
    r = client.post("/morning/auto-send", data={"token": t, "auto_send": "routine"}, follow_redirects=False)
    assert "error=" in r.headers["location"]
    assert client.post("/morning/auto-send", data={"token": t, "auto_send": "loud"}).status_code == 422
    assert client.post("/morning/auto-send", data={"token": "bad", "auto_send": "off"}).status_code == 403
    client.__exit__(None, None, None)


def test_auto_send_choice_saves_while_the_feature_is_off(tmp_path):
    athena = build(tmp_path)
    with athena.db.session() as s:
        s.get(Product, pid(athena, "Klasio")).settings = {"auto_send": "all"}
    client = signed_in(athena)
    t = client.get("/morning").text.split('name="token" value="')[1].split('"')[0]
    client.post("/morning/auto-send", data={"token": t, "auto_send": "all"})
    data = client.get("/api/me/morning").json()["auto_send"]
    assert (data["mine"], data["effective"], data["feature_on"]) == ("all", "off", False)
    assert "It takes effect when your admin turns on auto-send" in client.get("/morning").text
    client.__exit__(None, None, None)


async def test_a_scheduled_send_shows_with_cancel_and_is_not_listed_as_needing_you(tmp_path):
    athena = build(tmp_path, auto_send=True)
    c1 = await case(athena, 1)
    d1 = await draft(athena, c1)
    with athena.db.session() as s:
        s.add(AutoSend(org_id=athena.config.organization_id, draft_id=d1.id, revision=d1.revision, content_hash=d1.content_hash,
                       case_id=c1, product_id=pid(athena, "Klasio"), user_id="sam", mode="all", due_at=now() + timedelta(seconds=45)))
    client = signed_in(athena)
    assert client.get("/api/me/morning").json()["needs_you"] == []
    page = client.get("/morning").text
    assert "About to go out" in page and f'action="/morning/auto-sends/{d1.id}/cancel"' in page and "data-countdown" in page
    t = page.split('name="token" value="')[1].split('"')[0]
    r = client.post(f"/morning/auto-sends/{d1.id}/cancel", data={"token": t}, follow_redirects=False)
    assert r.headers["location"].startswith("/morning?done=cancelled")
    with athena.db.session() as s:
        assert s.get(AutoSend, s.query(AutoSend).one().id).status == "cancelled"
    assert [it["id"] for it in client.get("/api/me/morning").json()["needs_you"]] == [d1.id]  # back to waiting for Sam
    r = client.post(f"/morning/auto-sends/{d1.id}/cancel", data={"token": t}, follow_redirects=False)
    assert "error=" in r.headers["location"]
    client.__exit__(None, None, None)


# ----- other slices' parts, when they exist ----------------------------------------------------------------------------


def test_meetings_and_quests_come_from_the_other_slices_when_present(tmp_path, monkeypatch):
    athena = build(tmp_path)
    cal = types.ModuleType("athena.calendar")
    cal.upcoming = lambda athena, user_id, hours=24: [  # type: ignore[attr-defined]
        {"title": "Customer call", "start": datetime(2026, 11, 16, 11, 0), "end": datetime(2026, 11, 16, 11, 30), "source": "google-calendar",
         "remind_at": datetime(2026, 11, 16, 10, 50), "href": None}]
    goals = types.ModuleType("athena.goals")
    goals.quests_for = lambda athena, user_id: [{"id": "q1", "title": "Clear 3 approvals", "done": True, "points": 20},  # type: ignore[attr-defined]
                                                {"id": "q2", "title": "Verify 2 entries", "done": False, "points": 10}]
    monkeypatch.setitem(sys.modules, "athena.calendar", cal)
    monkeypatch.setattr(athena_pkg, "calendar", cal)  # `from . import calendar` reads the package attribute first
    monkeypatch.setitem(sys.modules, "athena.goals", goals)
    client = signed_in(athena)
    data = client.get("/api/me/morning").json()
    assert data["meetings"] == [{"title": "Customer call", "start": "2026-11-16T11:00:00Z", "end": "2026-11-16T11:30:00Z",
                                 "source": "google-calendar", "remind_at": "2026-11-16T10:50:00Z", "href": None,
                                 "start_local": "11:00", "end_local": "11:30", "remind_local": "10:50"}]
    assert data["quests"] == [{"id": "q1", "title": "Clear 3 approvals", "done": True, "points": 20},
                              {"id": "q2", "title": "Verify 2 entries", "done": False, "points": 10}]
    page = client.get("/morning").text
    assert "Customer call" in page and "1 of 2 done" in page and "20 pts" in page and "Athena reminds you at 10:50" in page
    client.__exit__(None, None, None)


def test_without_the_goals_module_quests_come_from_todays_quest_log(tmp_path, monkeypatch):
    athena = build(tmp_path)
    monkeypatch.setitem(sys.modules, "athena.goals", None)  # as if the goals module weren't installed
    p = p_of(athena, "sam")
    day = now().date().isoformat()  # Sam's time zone is UTC
    with athena.db.session() as s:
        s.add(QuestLog(principal_id="sam", day=day, quest_key="approval:drf_1", kind="approval", title="Approve drf_1", points=10,
                       status="done"))
        s.add(QuestLog(principal_id="sam", day="2000-01-01", quest_key="old", kind="sla", title="Old", points=15))
    quests = mornings.quests(athena, p, get_profile(athena.db, "sam"), now())
    assert [(q["title"], q["done"], q["points"]) for q in quests] == [("Approve drf_1", True, 10)]


def test_the_morning_without_accounts(tmp_path):
    athena = Athena(make_config(tmp_path), client=FakeClient([]))
    with TestClient(create_app(athena, run_loop=False)) as client:
        data = client.get("/api/me/morning", auth=("agent", "agent-token")).json()
        assert data["first_name"] == "agent" and data["needs_you"] == []
        page = client.get("/morning", auth=("agent", "agent-token")).text
        assert "Athena sends my replies" in page and "Save my choice" not in page
        assert client.post("/morning/auto-send", auth=("agent", "agent-token")).status_code == 403  # no CSRF token


def test_other_slices_signatures_without_the_runtime_and_failures(tmp_path, monkeypatch):
    athena = build(tmp_path)
    cal = types.ModuleType("athena.calendar")
    cal.upcoming = lambda user_id, hours=24: [{"title": f"Stand-up for {user_id}", "start": "2026-11-16T09:00:00Z"}]  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "athena.calendar", cal)
    monkeypatch.setattr(athena_pkg, "calendar", cal)
    (row,) = mornings.meetings(athena, "sam")
    assert row["title"] == "Stand-up for sam" and row["end"] is None
    cal.upcoming = lambda *a, **k: 1 / 0  # type: ignore[attr-defined]
    assert mornings.meetings(athena, "sam") == []  # a broken calendar never takes the morning down
