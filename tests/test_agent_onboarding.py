"""A support agent's own setup after the first password (/welcome, designs A3–A6): Crisp, their own Claude, working hours
and Slack. Each step saves on the account (profile.mark_onboarding), can be skipped, and changes real things."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena.agent_setup import OperatorLink, briefing_at, next_step, step_state, steps_for, sync_team_member, unfinished, week_summary
from athena.config import ConnectorConfig
from athena.db import AuditEvent, TeamMember, now
from athena.db_mcp import OAuthClient, OAuthToken
from athena.identity import CLI
from athena.profile import Profile, get_profile, mark_onboarding, update_profile
from athena.runtime import Athena
from athena.team import on_shift, shift_minutes
from athena.web.app import create_app

from conftest import FakeClient, make_config

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PW = "correct horse battery staple 7"
OPERATORS = {"w-klasio": [{"type": "operator", "details": {"user_id": "op-sam", "email": "sam@example.com", "first_name": "Sam",
                                                           "last_name": "Rivera", "role": "member"}}],
             "w-dokan": [{"type": "operator", "details": {"user_id": "op-ada", "email": "ada@example.com", "role": "owner"}}]}


class FakeServices:
    """Crisp's REST API and Slack's Web API, recorded."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.crisp_down = False
        self.slack_emails = {"sam@example.com": "USAM1"}
        self.slack_users = {"USAM1": "sam@example.com", "UOTHER": "other@example.com"}
        self.lookup_error = ""

    def __call__(self, r: httpx.Request) -> httpx.Response:
        if r.url.host == "api.crisp.chat":
            self.calls.append(("crisp", {"path": r.url.path}))
            if self.crisp_down:
                return httpx.Response(503, text="down")
            website = r.url.path.split("/")[3]
            if r.url.path.endswith("/operators/list"):
                return httpx.Response(200, json={"error": False, "reason": "listed", "data": OPERATORS.get(website, [])})
            return httpx.Response(404, json={"error": True, "reason": "not_found"})
        method = r.url.path.rsplit("/", 1)[-1]
        body = json.loads(r.content) if r.method == "POST" else dict(r.url.params)
        self.calls.append((method, body))
        if method == "users.lookupByEmail":
            if self.lookup_error:
                return httpx.Response(200, json={"ok": False, "error": self.lookup_error})
            uid = self.slack_emails.get(body["email"])
            if not uid:
                return httpx.Response(200, json={"ok": False, "error": "users_not_found"})
            return httpx.Response(200, json={"ok": True, "user": {"id": uid, "name": "sam.r", "profile": {"email": body["email"]}}})
        if method == "users.info":
            return httpx.Response(200, json={"ok": True, "user": {"id": body["user"], "profile": {"email": self.slack_users.get(body["user"])}}})
        if method == "auth.test":
            return httpx.Response(200, json={"ok": True, "team": "Acme", "url": "https://acme.slack.com/"})
        if method == "conversations.open":
            return httpx.Response(200, json={"ok": True, "channel": {"id": "DSAM"}})
        if method == "chat.postMessage":
            return httpx.Response(200, json={"ok": True, "channel": body["channel"], "ts": "1.0001"})
        return httpx.Response(200, json={"ok": True})

    def of(self, method: str) -> list[dict[str, Any]]:
        return [b for m, b in self.calls if m == method]


def build(tmp_path: Any, monkeypatch: Any, *, crisp: bool = True, slack: bool = True, **features: bool) -> tuple[Athena, FakeServices]:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    connectors = [ConnectorConfig(type="fake", name="desk")]
    if crisp:
        connectors += [ConnectorConfig(type="crisp", name="klasio-crisp", website_id="w-klasio", identifier="i", key="k", product="Klasio"),
                       ConnectorConfig(type="crisp", name="dokan-crisp", website_id="w-dokan", identifier="i", key="k", product="Dokan")]
    if slack:
        connectors.append(ConnectorConfig(type="slack", name="slack", bot_token="xoxb-test", signing_secret="s", channel="#support"))
    cfg = make_config(tmp_path, products=["Klasio", "Dokan"], connectors=connectors,
                      features={"accounts": True, "slack_bot": True, "hello_athena": True, **features})
    athena = Athena(cfg, client=FakeClient([]))
    athena.accounts.hasher = FAST
    fake = FakeServices()
    for c in athena.connectors.all():
        if c.type in ("crisp", "slack"):
            c._http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    ada, temp = athena.accounts.create(email="ada@example.com", role="admin", name="Ada Lovelace", by=CLI)
    athena.accounts.change_password(ada.id, temp, PW)
    return athena, fake


def new_agent(athena: Athena, *, projects: tuple[str, ...] = ("Klasio",), inboxes: tuple[str, ...] = ()) -> tuple[str, str]:
    from athena.access import set_user_inboxes, set_user_projects

    user, temp = athena.accounts.create(email="sam@example.com", role="engineer", name="Sam Rivera", by="ada")
    set_user_projects(athena.db, user.id, [athena.products.resolve(p).id for p in projects], by="ada")
    if inboxes:
        set_user_inboxes(athena.db, user.id, list(inboxes), by="ada")
    return user.id, temp


def token(client: TestClient, path: str) -> str:
    return client.get(path).text.split('name="token" value="')[1].split('"')[0]


def first_password(client: TestClient, email: str, temp: str) -> str:
    """Sign in with the temporary password, choose one; returns where that led."""
    assert client.post("/login", data={"email": email, "password": temp}, follow_redirects=False).status_code == 303
    t = token(client, "/account/password")
    r = client.post("/account/password", data={"token": t, "current_password": temp, "new_password": PW, "confirm_password": PW},
                    follow_redirects=False)
    assert r.status_code == 303
    return r.headers["location"]


@pytest.fixture
def world(tmp_path, monkeypatch):
    athena, fake = build(tmp_path, monkeypatch)
    sam, temp = new_agent(athena)
    with TestClient(create_app(athena, run_loop=False)) as client:
        assert first_password(client, "sam@example.com", temp) == "/welcome"
        yield athena, client, fake, sam


# ----- the flow -------------------------------------------------------------------------------------------------


def test_after_the_first_password_an_agent_goes_to_their_setup_and_an_admin_does_not(tmp_path, monkeypatch):
    athena, _ = build(tmp_path, monkeypatch)
    _, temp = new_agent(athena)
    boss, boss_temp = athena.accounts.create(email="bea@example.com", role="admin", name="Bea", by=CLI)
    with TestClient(create_app(athena, run_loop=False)) as client:
        assert first_password(client, "sam@example.com", temp) == "/welcome"
        assert client.get("/welcome", follow_redirects=False).headers["location"] == "/welcome/crisp"
        assert step_state(get_profile(athena.db, "sam"), "password") == "done"  # visiting the setup marks the password step
    with TestClient(create_app(athena, run_loop=False)) as client:
        assert first_password(client, "bea@example.com", boss_temp) == "/account?done=password"
    # a later password change (not the first) goes back to the account page as before
    with TestClient(create_app(athena, run_loop=False)) as client:
        client.post("/login", data={"email": "sam@example.com", "password": PW})
        t = token(client, "/account")
        r = client.post("/account/password", data={"token": t, "current_password": PW, "new_password": PW + "x",
                                                   "confirm_password": PW + "x"}, follow_redirects=False)
        assert r.headers["location"] == "/account?done=password"


def test_the_step_list_and_who_set_you_up(world):
    athena, client, _, _ = world
    from athena.access import set_user_inboxes

    set_user_inboxes(athena.db, "sam", ["klasio-crisp", "desk"], by="ada")
    page = client.get("/welcome/crisp").text
    assert "Your setup" in page and "Step 2 of 5" in page and "Getting started" in page
    assert "Set up by your admin" in page and "Ada Lovelace gave you Klasio (2 inboxes)" in page
    assert "Signed in, password set" in page and 'href="/welcome/claude"' in page and 'href="/welcome/slack"' in page
    assert 'action="/welcome/skip/crisp"' in page and 'href="/account"' in page  # skip, and back to your account
    for path, title in (("/welcome/claude", "Connect your AI"), ("/welcome/hours", "When do you work?"), ("/welcome/slack", "Connect Slack")):
        r = client.get(path)
        assert r.status_code == 200 and title in r.text and "/static/agent.css" in r.text


def test_skipping_moves_on_and_the_step_stays_open(world):
    athena, client, _, _ = world
    t = token(client, "/welcome/crisp")
    r = client.post("/welcome/skip/crisp", data={"token": t}, follow_redirects=False)
    assert r.headers["location"] == "/welcome/claude"
    profile = get_profile(athena.db, "sam")
    assert step_state(profile, "crisp") == "skipped" and "crisp" not in unfinished(profile)
    assert "Skipped · come back any time" in client.get("/welcome/claude").text
    assert client.post("/welcome/skip/nope", data={"token": t}).status_code == 404
    assert client.post("/welcome/skip/claude", data={"token": "bad"}).status_code == 403
    for step in ("claude", "hours", "slack"):
        r = client.post(f"/welcome/skip/{step}", data={"token": t}, follow_redirects=False)
    assert r.headers["location"] == "/morning?done=welcome"
    assert client.get("/welcome", follow_redirects=False).headers["location"] == "/morning"


def test_next_step_rules():
    p = Profile()
    assert next_step(p) == "crisp" and next_step(p, after="crisp") == "claude"
    p.onboarding = {"crisp": "x", "claude": "skipped:y"}
    assert next_step(p) == "hours" and next_step(p, after="hours") == "slack"
    p.onboarding.update(hours="x", slack="x")
    assert next_step(p) is None


# ----- A3 Crisp -----------------------------------------------------------------------------------------------


def test_crisp_lists_the_inboxes_you_were_given_and_matches_your_operator(world):
    athena, client, fake, _ = world
    page = client.get("/welcome/crisp").text
    assert "klasio-crisp" in page and "dokan-crisp" not in page  # Sam works Klasio only
    assert 'value="sam@example.com"' in page and "Not matched yet" in page and "Sign in with Crisp" not in page
    t = token(client, "/welcome/crisp")
    r = client.post("/welcome/crisp", data={"token": t, "operator_email": "Sam@Example.com", "inboxes": ["klasio-crisp"]},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/welcome/claude"
    assert [c for c in fake.calls if c[0] == "crisp"] == [("crisp", {"path": "/v1/website/w-klasio/operators/list"})]
    with athena.db.session() as s:
        link = s.get(OperatorLink, ("sam", "klasio-crisp"))
    assert (link.kind, link.mine, link.external_id, link.email, link.name, link.role) == ("crisp", True, "op-sam", "sam@example.com",
                                                                                         "Sam Rivera", "member")
    assert link.verified_at is not None and step_state(get_profile(athena.db, "sam"), "crisp") == "done"
    page = client.get("/welcome/crisp").text
    assert "Matched as Sam Rivera" in page and "You're Sam Rivera here" in page
    with athena.db.session() as s:
        assert s.scalars(select(AuditEvent).where(AuditEvent.action == "crisp.operator_linked")).first().actor == "sam"


def test_crisp_wrong_email_stays_with_the_reason_and_an_unreachable_crisp_does_not_block(world):
    athena, client, fake, _ = world
    t = token(client, "/welcome/crisp")
    r = client.post("/welcome/crisp", data={"token": t, "operator_email": "nobody@example.com", "inboxes": ["klasio-crisp"]})
    assert r.status_code == 200 and "has no Crisp operator with that email" in r.text
    assert step_state(get_profile(athena.db, "sam"), "crisp") == ""
    r = client.post("/welcome/crisp", data={"token": t, "operator_email": "", "inboxes": ["klasio-crisp"]})
    assert r.status_code == 200 and "Enter the email you use in Crisp" in r.text
    fake.crisp_down = True
    r = client.post("/welcome/crisp", data={"token": t, "operator_email": "sam@example.com", "inboxes": ["klasio-crisp"]},
                    follow_redirects=False)
    assert r.headers["location"] == "/welcome/claude"  # saved, not checked: Crisp being down never blocks the setup
    with athena.db.session() as s:
        link = s.get(OperatorLink, ("sam", "klasio-crisp"))
    assert link.email == "sam@example.com" and link.verified_at is None


def test_crisp_check_button_and_not_mine(world):
    athena, client, _, _ = world
    t = token(client, "/welcome/crisp")
    r = client.post("/welcome/crisp", data={"token": t, "operator_email": "sam@example.com", "inboxes": ["klasio-crisp"],
                                            "action": "check"})
    assert r.status_code == 200 and "You're Sam Rivera here" in r.text and step_state(get_profile(athena.db, "sam"), "crisp") == ""
    r = client.post("/welcome/crisp", data={"token": t, "operator_email": "sam@example.com"}, follow_redirects=False)
    assert r.status_code == 303  # nothing ticked: none of these are mine
    with athena.db.session() as s:
        assert s.get(OperatorLink, ("sam", "klasio-crisp")).mine is False


def test_crisp_respects_an_inbox_assignment_and_says_when_crisp_is_missing(tmp_path, monkeypatch):
    athena, _ = build(tmp_path, monkeypatch)
    _, temp = new_agent(athena, projects=("Klasio", "Dokan"), inboxes=("dokan-crisp", "desk"))
    with TestClient(create_app(athena, run_loop=False)) as client:
        first_password(client, "sam@example.com", temp)
        page = client.get("/welcome/crisp").text
        assert "dokan-crisp" in page and "klasio-crisp" not in page
        assert "Your other inboxes are already connected" in page and "desk" in page
    athena, _ = build(tmp_path / "b", monkeypatch, crisp=False)
    _, temp = new_agent(athena)
    with TestClient(create_app(athena, run_loop=False)) as client:
        first_password(client, "sam@example.com", temp)
        page = client.get("/welcome/crisp").text
        assert "Crisp isn&#39;t connected yet" in page and 'name="inboxes"' not in page
        r = client.post("/welcome/crisp", data={"token": token(client, "/welcome/crisp")}, follow_redirects=False)
        assert r.headers["location"] == "/welcome/claude"


def test_no_crisp_step_without_a_crisp_connection(tmp_path, monkeypatch):
    athena, _ = build(tmp_path, monkeypatch, crisp=False)
    assert steps_for(athena) == ("claude", "hours", "slack")
    _, temp = new_agent(athena)
    with TestClient(create_app(athena, run_loop=False)) as client:
        client.post("/login", data={"email": "sam@example.com", "password": temp})
        page = client.get("/account/password").text  # the first sign-in shows the steps ahead: no Crisp among them
        assert "Your setup" in page and "Connect your AI" in page and "Your operator account" not in page
        assert first_password(client, "sam@example.com", temp) == "/welcome"
        assert client.get("/welcome", follow_redirects=False).headers["location"] == "/welcome/claude"
        steps = client.get("/api/me/morning").json()["my_setup"]["steps"]
        assert [s["key"] for s in steps] == ["claude", "hours", "slack"]
        page = client.get("/welcome/claude").text
        assert 'href="/welcome/crisp"' not in page and "Step 2 of 4" in page
    # and no Slack step without the team's Slack bot (a configured one that is switched off doesn't count)
    athena, _ = build(tmp_path / "b", monkeypatch, crisp=False, slack_bot=False)
    assert steps_for(athena) == ("claude", "hours")
    athena, _ = build(tmp_path / "c", monkeypatch, slack=False)
    assert steps_for(athena) == ("crisp", "claude", "hours")


# ----- A4 Your Claude ---------------------------------------------------------------------------------------------


def test_your_claude_when_remote_mcp_is_off(world):
    _, client, _, _ = world
    page = client.get("/welcome/claude").text
    assert "Your admin hasn&#39;t turned this on yet" in page and "remote_mcp: true" in page
    r = client.post("/welcome/claude", data={"token": token(client, "/welcome/claude")}, follow_redirects=False)
    assert r.headers["location"] == "/welcome/hours"


def test_your_claude_shows_each_client_and_the_connection(tmp_path, monkeypatch):
    athena, _ = build(tmp_path, monkeypatch, remote_mcp=True)
    _, temp = new_agent(athena)
    with TestClient(create_app(athena, run_loop=False)) as client:
        first_password(client, "sam@example.com", temp)
        page = client.get("/welcome/claude").text
        url = "http://127.0.0.1:8088/mcp"
        assert f"claude mcp add --transport http athena {url}" in page and 'data-copy="' + url + '"' in page
        for name in ("claude.ai", "Claude Desktop", "Claude Code", "Codex", "Cursor"):
            assert name in page
        assert "codex mcp login athena" in page and "&#34;mcpServers&#34;" in page
        assert "Not connected yet" in page and 'data-mcp-poll="/api/mcp/connections"' in page
        assert "Your queue" in page and "Approve as you, up to your level" in page and "Klasio" in page
        with athena.db.session() as s:
            s.add(OAuthClient(client_id="c1", info={"client_name": "Claude"}))
            s.add(OAuthToken(token_hash="h" * 64, kind="refresh", client_id="c1", user_id="sam", grant_id="g1",
                             expires_at=now() + timedelta(days=30)))
        page = client.get("/welcome/claude").text
        assert "Connected" in page and "Claude since" in page and "Not connected yet" not in page
        assert client.get("/api/mcp/connections").json()[0]["client_name"] == "Claude"


# ----- A5 Working hours --------------------------------------------------------------------------------------------


def test_hours_save_the_profile_and_the_dm_schedule(world):
    athena, client, _, _ = world
    with athena.db.session() as s:  # Sam already said hello in Slack before setting hours here
        s.add(TeamMember(principal_id="sam", surface="slack", connector="slack", chat_user_id="USAM1", dm_channel="DSAM",
                         opted_in_at=now()))
    page = client.get("/welcome/hours").text
    assert 'name="mon.start"' in page and 'name="sun.end"' in page and 'name="schedule_form"' in page  # round 6: any day
    assert 'value="mon" checked' in page and 'value="sat" aria-label' in page and "data-tz-detect" in page
    assert "42.5" in page and "5 days a week · 8.5 h a day" in page
    t = token(client, "/welcome/hours")
    r = client.post("/welcome/hours", data={
        "token": t, "schedule_form": "1", "hours_enabled": "on", "day": ["mon", "tue", "wed", "thu", "sat"],
        **{f"{d}.start": "08:00" for d in ("mon", "tue", "wed", "thu")}, **{f"{d}.end": "16:30" for d in ("mon", "tue", "wed", "thu")},
        "sat.start": "10:00", "sat.end": "14:00", "timezone": "Europe/Berlin", "briefing_lead": "30"},
        follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/welcome/slack"
    p = get_profile(athena.db, "sam")
    assert (p.days, p.hours.start, p.hours.end, p.timezone) == (["mon", "tue", "wed", "thu"], "08:00", "16:30", "Europe/Berlin")
    assert (p.weekends, p.weekend_days, p.weekend_hours.start, p.briefing_at) == (True, ["sat"], "10:00", "07:30")
    assert p.weekly_hours() == 4 * 8.5 + 4 and step_state(p, "hours") == "done"
    with athena.db.session() as s:
        m = s.scalars(select(TeamMember).where(TeamMember.principal_id == "sam")).one()
    assert (m.timezone, m.work_days, m.work_start, m.work_end, m.briefing_time) == ("Europe/Berlin", [0, 1, 2, 3, 5], "08:00", "16:30", "07:30")
    assert m.setup["schedule"]["5"] == [["10:00", "14:00"]] and "weekend_hours" not in m.setup  # every day, with its own hours
    page = client.get("/welcome/hours").text
    assert "38" in page and "<dt>Sat</dt><dd>10:00–14:00" in page and 'value="Europe/Berlin" selected' in page and "data-tz-detect" not in page


def test_hours_refusals_come_back_with_what_was_typed(world):
    athena, client, _, _ = world
    t = token(client, "/welcome/hours")
    new = {"token": t, "schedule_form": "1", "hours_enabled": "on"}
    r = client.post("/welcome/hours", data={**new, "day": ["mon"], "mon.start": "09:00", "mon.end": "17:00", "timezone": "Mars/Olympus"})
    assert r.status_code == 422 and "Unknown time zone: Mars/Olympus" in r.text and 'value="mon" checked' in r.text
    r = client.post("/welcome/hours", data={**new, "timezone": "UTC"})
    assert r.status_code == 422 and "Pick at least one day you work, or turn working hours off." in r.text
    r = client.post("/welcome/hours", data={**new, "day": ["mon"], "mon.start": "09:00", "mon.end": "09:00", "timezone": "UTC"})
    assert r.status_code == 422 and "can&#39;t start and end at the same time" in r.text
    assert step_state(get_profile(athena.db, "sam"), "hours") == ""
    # a day that isn't picked is ignored, even with its row left blank
    r = client.post("/welcome/hours", data={**new, "day": ["mon", "fri"], "mon.start": "09:00", "mon.end": "17:00", "fri.start": "09:00",
                                            "fri.end": "17:00", "sat.start": "", "timezone": "UTC"}, follow_redirects=False)
    assert r.status_code == 303 and get_profile(athena.db, "sam").working_days() == ["mon", "fri"]
    # a tab still open on the page from before round 6 posts the old fields, and they still save
    r = client.post("/welcome/hours", data={"token": t, "days": ["mon"], "hours.start": "09:00", "hours.end": "17:00", "timezone": "UTC",
                                            "weekends": "on", "weekend_days": ["sun"], "weekend_hours.start": "10:00",
                                            "weekend_hours.end": "12:00"}, follow_redirects=False)
    assert r.status_code == 303 and get_profile(athena.db, "sam").working_days() == ["mon", "sun"]
    r = client.post("/welcome/hours", data={"token": t, "hours.start": "09:00", "hours.end": "17:00", "timezone": "UTC"})
    assert r.status_code == 422 and "Pick the days you work." in r.text


def test_week_summary_and_briefing_time():
    p = Profile()
    w = week_summary(p)
    assert (w["total"], w["workdays"], w["weekends"], w["short"]) == ("42.5", "Mon–Fri 09:00–17:30", "Off", "42.5 h a week, weekends off")
    assert w["line"] == "42.5 h a week · Mon–Fri" and w["note"] == "5 days a week · 8.5 h a day" and len(w["rows"]) == 5
    p = Profile(weekends=True, weekend_days=["sat", "sun"])  # the fields from before round 6, read into the schedule
    assert week_summary(p)["weekends"] == "Sat, Sun" and week_summary(p)["total"] == "50.5"
    p = Profile(days=["mon", "wed", "fri"])
    assert week_summary(p)["workdays"].startswith("Mon, Wed, Fri")
    assert briefing_at("09:00", 15) == "08:45" and briefing_at("00:15", 30) == "23:45"


def test_team_dms_follow_weekend_hours(tmp_path):
    m = TeamMember(timezone="UTC", work_days=[0, 1, 2, 3, 4, 5], work_start="09:00", work_end="17:00",
                   setup={"weekend_hours": {"start": "10:00", "end": "12:00"}})
    assert shift_minutes(m, 2) == (540, 1020) and shift_minutes(m, 5) == (600, 720)
    saturday = datetime(2026, 11, 14, 13, 0)  # a Saturday, 13:00 UTC: after the weekend shift
    assert not on_shift(m, saturday) and on_shift(m, saturday.replace(hour=11)) and on_shift(m, saturday + timedelta(days=2))


def test_sync_team_member_without_a_dm_is_harmless(tmp_path):
    athena = Athena(make_config(tmp_path), client=FakeClient([]))
    assert sync_team_member(athena.db, "nobody") == 0


# ----- A6 Slack ---------------------------------------------------------------------------------------------------


def test_slack_link_by_email_then_say_hello_then_finish(world):
    athena, client, fake, _ = world
    update_profile(athena.db, "sam", by="sam", timezone="Europe/Berlin")
    page = client.get("/welcome/slack").text
    assert "Find me in Slack" in page and "Link your account first" in page and "No messages yet" in page
    t = token(client, "/welcome/slack")
    r = client.post("/welcome/slack/link", data={"token": t}, follow_redirects=False)
    assert r.status_code == 303 and fake.of("users.lookupByEmail") == [{"email": "sam@example.com"}]
    assert athena.accounts.get("sam").slack_user_id == "USAM1"
    page = client.get("/welcome/slack").text
    assert "Linked as @sam.r" in page and "Athena for Acme" in page and "acme.slack.com" in page and "Send Hello Athena" in page

    r = client.post("/welcome/slack/hello", data={"token": t, "notify_level": "all"}, follow_redirects=False)
    assert r.status_code == 303
    assert fake.of("conversations.open") == [{"users": "USAM1"}]
    (posted,) = fake.of("chat.postMessage")
    assert posted["channel"] == "DSAM" and "<@USAM1>" in posted["text"] and "Klasio" in posted["text"]
    assert "Ada Lovelace" in posted["text"] and "Everything" in posted["text"]
    with athena.db.session() as s:
        m = s.scalars(select(TeamMember).where(TeamMember.principal_id == "sam")).one()
    assert (m.surface, m.chat_user_id, m.dm_channel, m.notify_level, m.timezone) == ("slack", "USAM1", "DSAM", "all", "Europe/Berlin")
    assert m.opted_in_at is not None and m.setup["linked_by"] == "console"
    page = client.get("/welcome/slack").text
    assert "You said hello" in page and "app_redirect?channel=DSAM" in page and "No messages yet" not in page

    r = client.post("/welcome/slack", data={"token": t, "notify_level": "briefing"}, follow_redirects=False)
    assert r.headers["location"] == "/morning?done=welcome"
    assert get_profile(athena.db, "sam").notify["level"] == "briefing"
    with athena.db.session() as s:
        assert s.scalars(select(TeamMember).where(TeamMember.principal_id == "sam")).one().notify_level == "briefing"
    assert step_state(get_profile(athena.db, "sam"), "slack") == "done"


def test_slack_lookup_failures_and_a_typed_member_id_must_be_yours(world):
    athena, client, fake, _ = world
    t = token(client, "/welcome/slack")
    fake.lookup_error = "missing_scope"
    r = client.post("/welcome/slack/link", data={"token": t})
    assert r.status_code == 200 and "users:read.email" in r.text and athena.accounts.get("sam").slack_user_id is None
    fake.lookup_error = ""
    fake.slack_emails = {}
    assert "Slack has nobody with sam@example.com" in client.post("/welcome/slack/link", data={"token": t}).text
    assert "looks like U012AB3CD" in client.post("/welcome/slack/link", data={"token": t, "member_id": "me"}).text
    r = client.post("/welcome/slack/link", data={"token": t, "member_id": "UOTHER"})
    assert "different email" in r.text and athena.accounts.get("sam").slack_user_id is None  # someone else's Slack: refused
    r = client.post("/welcome/slack/link", data={"token": t, "member_id": "usam1"}, follow_redirects=False)
    assert r.status_code == 303 and athena.accounts.get("sam").slack_user_id == "USAM1"


def test_slack_unlink_stops_the_dms(world):
    athena, client, _, _ = world
    t = token(client, "/welcome/slack")
    client.post("/welcome/slack/link", data={"token": t})
    client.post("/welcome/slack/hello", data={"token": t})
    r = client.post("/welcome/slack/unlink", data={"token": t}, follow_redirects=False)
    assert r.status_code == 303 and athena.accounts.get("sam").slack_user_id is None
    with athena.db.session() as s:
        m = s.scalars(select(TeamMember).where(TeamMember.chat_user_id == "USAM1")).one()
        assert m.opted_in_at is None and m.principal_id is None
        assert s.get(OperatorLink, ("sam", "slack")) is None
    assert "Find me in Slack" in client.get("/welcome/slack").text


def test_slack_hello_needs_a_link_and_the_feature(tmp_path, monkeypatch):
    athena, fake = build(tmp_path, monkeypatch, hello_athena=False)
    _, temp = new_agent(athena)
    with TestClient(create_app(athena, run_loop=False)) as client:
        first_password(client, "sam@example.com", temp)
        page = client.get("/welcome/slack").text
        assert "Briefings and nudges in Slack are off on this server" in page
        r = client.post("/welcome/slack/hello", data={"token": token(client, "/welcome/slack")})
        assert "off on this server" in r.text and fake.of("conversations.open") == []


def test_slack_missing_or_switched_off(tmp_path, monkeypatch):
    athena, _ = build(tmp_path, monkeypatch, slack=False)
    _, temp = new_agent(athena)
    with TestClient(create_app(athena, run_loop=False)) as client:
        first_password(client, "sam@example.com", temp)
        assert "Slack isn&#39;t connected yet" in client.get("/welcome/slack").text
    athena, _ = build(tmp_path / "b", monkeypatch, slack_bot=False)
    _, temp = new_agent(athena)
    with TestClient(create_app(athena, run_loop=False)) as client:
        first_password(client, "sam@example.com", temp)
        page = client.get("/welcome/slack").text
        assert "Slack is off for now" in page and "slack_bot: true" in page


def test_welcome_needs_accounts(tmp_path):
    athena = Athena(make_config(tmp_path), client=FakeClient([]))
    with TestClient(create_app(athena, run_loop=False)) as client:
        assert client.get("/welcome/crisp", auth=("agent", "agent-token")).status_code == 404
        assert client.get("/morning", auth=("agent", "agent-token")).status_code == 200  # the morning works without accounts


def test_marking_steps_by_hand_counts():
    p = Profile()
    assert unfinished(p) == ["password", "crisp", "claude", "hours", "slack"]


def test_mark_onboarding_round_trip(world):
    athena, _, _, _ = world
    mark_onboarding(athena.db, "sam", "claude", by="sam", skipped=True)
    assert step_state(get_profile(athena.db, "sam"), "claude") == "skipped"
