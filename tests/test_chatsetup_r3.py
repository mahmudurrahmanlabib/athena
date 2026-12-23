"""Setting Athena up by chatting (redesign round 3, chatsetup.py): each tool allows exactly what the person's role allows
in the console, every change waits for the person's own OK in the chat, and an allowed change lands in the same records
the console pages read."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from argon2 import PasswordHasher

from athena import access as access_mod
from athena import ai_connections, goals, routines
from athena.acp.server import AcpServer
from athena.chatsetup import LEARN
from athena.identity import CLI
from athena.policy import Level
from athena.profile import get_profile, update_profile
from athena.runtime import Athena
from athena.scope import scope_for
from athena.tooling import ToolContext
from athena.tools import _describe_action
from test_acp import Pipe

from conftest import FakeClient, engineers_work_cases_only, make_config, response, text_block, tool_block

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
FEATURES = {"accounts": True, "team_scope": True, "setup_ui": True, "watched_pages": True, "product_onboarding": True,
            "product_levels": True, "csat_survey": True, "auto_send": True}
CHANGES = {"set_goal": 3, "set_routine": 3, "watch_page": 3, "stop_watching_page": 3, "add_project": 3,
           "give_projects": 4, "set_my_hours": 3, "set_my_auto_send": 3, "set_feature": 4, "set_config_value": 4,
           "mark_setup_step_done": 3}
READS = ("show_projects", "list_watched_pages", "list_people", "show_my_profile", "show_setup_checklist", "show_features")


@pytest.fixture
def athena(tmp_path, monkeypatch) -> Athena:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    a = Athena(make_config(tmp_path, products=["Klasio", "Dokan"], features=dict(FEATURES)), client=FakeClient([]))
    a.accounts.hasher = FAST
    for email, role in (("alex@northwind.example", "admin"), ("priya@northwind.example", "lead"),
                        ("sam@northwind.example", "engineer"), ("vic@northwind.example", "viewer")):
        a.accounts.create(email=email, role=role, by=CLI, name=email.split("@")[0].title())
    for person in ("priya", "sam"):
        a.access.set_user_projects(person, [_pid(a, "klasio")], by=CLI)
    return a


def _pid(athena: Athena, name: str) -> str:
    return athena.products.resolve(name).id


async def call(athena: Athena, who: str | None, name: str, tool_input: dict[str, Any], *, answer: str = "allow",
               origin: str = "web", card: bool = True) -> tuple[Any, list[str | None]]:
    """A tool call from `who`'s chat. The approval card answers `answer`; `card=False` is a chat that can't show one."""
    asked: list[str | None] = []

    async def permission(tool, tool_input, summary=None):
        asked.append(summary)
        return answer

    out = await athena.toolbox.call(name, tool_input, ToolContext(origin=origin, operator=who),
                                    permission=permission if card else None)
    return out, asked


# ----- the tools ---------------------------------------------------------------------------------------------------------


def test_reads_are_l0_and_every_change_waits_for_the_person(athena):
    tools = athena.toolbox.tools
    for name in READS:
        assert tools[name].level == Level.READ and not tools[name].confirm
    for name, level in CHANGES.items():
        assert tools[name].level == level and tools[name].confirm and tools[name].preview is not None, name
    offered = {d["name"] for d in athena.toolbox.definitions()}
    assert set(READS) | set(CHANGES) <= offered
    assert not set(CHANGES) & set(athena.levels.catalog())  # a product's levels don't apply to a person's own setup
    assert "Setting Athena up in chat" in athena.brain.system_prompt and "approval card" in athena.brain.system_prompt


async def test_a_change_without_a_card_never_happens_and_never_becomes_a_draft(athena):
    klasio = _pid(athena, "klasio")
    out, _ = await call(athena, "priya", "set_goal", {"project": "Klasio", "metric": "csat", "target": 4.6}, card=False)
    assert out.is_error and "can't show a confirmation card" in out.content
    out, _ = await call(athena, None, "set_goal", {"metric": "csat"}, origin="proactive")
    assert out.is_error and "not from Athena's own work" in out.content
    assert goals.goals(athena, klasio) == [] and athena.dispatcher.pending() == []


async def test_a_declined_card_changes_nothing(athena):
    out, asked = await call(athena, "priya", "set_goal", {"project": "Klasio", "metric": "first_response", "target": 30},
                            answer="reject")
    assert asked == ["Add a First response time goal for Klasio: 30 min or less"]
    assert "declined" in out.content and goals.goals(athena, _pid(athena, "klasio")) == []


async def test_changes_ask_even_when_the_policy_would_let_l3_run_on_its_own(athena):
    athena.config.policy.human_approval_from = 4
    athena.config.policy.auto_allowed_up_to = 3
    out, asked = await call(athena, "priya", "set_goal", {"project": "Klasio", "metric": "first_response", "target": 30})
    assert asked and not out.is_error


async def test_a_viewer_and_someone_below_the_level_are_told_why(athena):
    out, asked = await call(athena, "vic", "set_my_hours", {"start": "10:00"})
    assert out.is_error and "Viewers can look but not change anything" in out.content and asked == []
    out, _ = await call(athena, "junior", "set_my_hours", {"start": "10:00"})  # a reviewer cleared for L2 only
    assert out.is_error and "approve up to L2" in out.content


def test_the_draft_text_leads_with_the_change_in_words(athena):
    tool = athena.toolbox.tools["set_goal"]
    body = _describe_action(tool, {"metric": "csat"}, 3, "Add a Customer satisfaction goal for Klasio")
    assert body.startswith("Add a Customer satisfaction goal for Klasio\n\nRun `set_goal` (L3")


# ----- goals ----------------------------------------------------------------------------------------------------------------


async def test_a_lead_sets_their_projects_goals_in_the_records_the_goals_page_reads(athena):
    klasio = _pid(athena, "klasio")
    out, asked = await call(athena, "priya", "set_goal", {"project": "Klasio", "metric": "first_response", "target": 30})
    assert not out.is_error and asked == ["Add a First response time goal for Klasio: 30 min or less"]
    (goal,) = goals.goals(athena, klasio)
    assert (goal.metric, goal.target, goal.enabled, goal.created_by) == ("first_response", 30, True, "priya")
    out, asked = await call(athena, "priya", "set_goal", {"project": "klasio", "metric": "first_response", "target": 20,
                                                          "on": False})
    assert asked == ["Change Klasio's First response time goal: target from 30 min or less to 20 min or less and turned off"]
    row = goals.goal_rows(athena, klasio, period="week", tz="UTC")[0]
    assert (row["target"], row["enabled"]) == (20, False)
    out, asked = await call(athena, "priya", "set_goal", {"project": "Klasio", "metric": "first_response", "target": 20,
                                                          "on": False})
    assert out.is_error and "Nothing to change" in out.content and asked == []


async def test_goal_refusals_come_before_the_card(athena):
    engineers_work_cases_only(athena)
    for who, args, words in (
            ("sam", {"metric": "csat"}, "Only Admins and Leads change a product's goals"),
            ("priya", {"metric": "csat"}, "Which product?"),  # a Lead works every product (round 8): she names one
            ("priya", {"project": "Klasio", "metric": "sla_rate", "target": 150}, "out of range"),
            ("priya", {"project": "Klasio", "metric": "csat", "on": False}, "no Customer satisfaction goal to turn off")):
        out, asked = await call(athena, who, "set_goal", args)
        assert out.is_error and words in out.content and asked == [], (who, args, out.content)
    out, _ = await call(athena, "alex", "set_goal", {"project": "Dokan", "metric": "csat"})  # Admins: every product
    assert not out.is_error and goals.goals(athena, _pid(athena, "dokan"))[0].target == 4.5
    out, _ = await call(athena, "priya", "set_goal", {"project": "Dokan", "metric": "sla_rate"})  # and Leads
    assert not out.is_error and {g.metric for g in goals.goals(athena, _pid(athena, "dokan"))} == {"csat", "sla_rate"}


# ----- routines ---------------------------------------------------------------------------------------------------------


async def test_a_lead_switches_a_routine_and_its_level(athena):
    klasio = _pid(athena, "klasio")
    out, asked = await call(athena, "priya", "set_routine", {"project": "Klasio", "routine": "csat", "on": False})
    assert asked == ["Turn Satisfaction survey off for Klasio"] and not out.is_error
    assert next(r for r in routines.state(athena, athena.products.get(klasio)) if r["id"] == "csat")["switch_on"] is False
    out, asked = await call(athena, "priya", "set_routine", {"project": "Klasio", "routine": "followup_24h", "level": 4})
    assert asked[0].startswith("Run 24-hour follow-up for Klasio at L4") and "Last follow-up and ready to close" in asked[0]
    row = next(r for r in athena.levels.table(klasio) if r["action"] == "draft:followup")
    assert (row["override"], row["updated_by"]) == (4, "priya")
    for args, words in (({"project": "Klasio", "routine": "followup_24h", "level": 2}, "can't go below L3"),
                        ({"project": "Klasio", "routine": "sla_nudges", "level": 3}, "set in code"),
                        ({"project": "Klasio", "routine": "stuck_deliveries", "on": False}, "can't be switched off per product")):
        out, asked = await call(athena, "priya", "set_routine", args)
        assert out.is_error and words in out.content and asked == [], args
    out, _ = await call(athena, "sam", "set_routine", {"routine": "csat", "on": True})
    assert not out.is_error  # an Engineer, on the product they work
    engineers_work_cases_only(athena)
    out, _ = await call(athena, "sam", "set_routine", {"routine": "csat", "on": True})
    assert out.is_error and "Only Admins and Leads" in out.content


# ----- watched pages ------------------------------------------------------------------------------------------------------


async def test_watching_a_page_and_stopping(athena):
    klasio = _pid(athena, "klasio")
    out, asked = await call(athena, "priya", "watch_page", {"url": "https://klasio.example/changelog", "label": "Klasio changelog",
                                                            "project": "Klasio", "every_minutes": 30})
    assert asked == ["Watch https://klasio.example/changelog for Klasio as “Klasio changelog”, checking it every 30 minutes"]
    (page,) = athena.watches.all()
    assert (page.product_id, page.every_minutes, page.label, page.created_by) == (klasio, 30, "Klasio changelog", "priya")
    out, asked = await call(athena, "priya", "watch_page", {"url": "https://klasio.example/changelog", "every_minutes": 120})
    assert asked == ["Change how Klasio changelog is watched: check it every 2 hours"]
    assert athena.watches.get(page.id).every_minutes == 120
    listed, _ = await call(athena, "priya", "list_watched_pages", {})
    assert "Klasio changelog" in listed.content and "every 2 hours" in listed.content
    out, asked = await call(athena, "priya", "stop_watching_page", {"page": "klasio changelog"})
    assert asked == ["Stop watching Klasio changelog (https://klasio.example/changelog)"] and athena.watches.all() == []


async def test_watched_pages_stay_with_the_people_and_projects_the_console_allows(athena):
    await call(athena, "alex", "watch_page", {"url": "https://dokan.example/status", "project": "Dokan"})
    listed, _ = await call(athena, "vic", "list_watched_pages", {})  # a Viewer reads them
    assert "dokan.example/status" in listed.content
    out, _ = await call(athena, "vic", "stop_watching_page", {"page": "https://dokan.example/status"})
    assert out.is_error and "Viewers can look but not change anything" in out.content and len(athena.watches.all()) == 1
    out, asked = await call(athena, "priya", "stop_watching_page", {"page": "https://dokan.example/status"})
    assert not out.is_error and athena.watches.all() == []  # a Lead works every product (round 8)
    engineers_work_cases_only(athena)
    out, _ = await call(athena, "sam", "watch_page", {"url": "https://x.example"})
    assert out.is_error and "Admins and Leads look after watched pages" in out.content
    out, _ = await call(athena, "priya", "watch_page", {"url": "ftp://x.example"})
    assert out.is_error and "Watch an http(s) URL." in out.content
    listed, _ = await call(athena, "sam", "list_watched_pages", {})
    assert listed.content.startswith("Not allowed: Admins and Leads")


# ----- projects and people ------------------------------------------------------------------------------------------------


async def test_a_lead_adds_a_project_and_the_server_starts_learning_it(athena, monkeypatch):
    started: list[tuple[str, str]] = []
    monkeypatch.setattr(athena.onboarding, "start", lambda pid, *, actor, **kw: started.append((pid, actor)))
    out, asked = await call(athena, "priya", "add_project", {"name": "Acme  CRM", "website": "https://acme.example",
                                                             "docs": "https://docs.acme.example/guide"}, origin="acp")
    assert asked == ["Add the product Acme CRM and start learning it from acme.example, docs.acme.example/guide"]
    acme = athena.products.resolve("Acme CRM")
    assert {(s.kind, s.url) for s in athena.sources.list(acme.id)} == {("website", "https://acme.example"),
                                                                      ("docs", "https://docs.acme.example/guide")}
    assert acme.id not in access_mod.user_projects(athena.db, "priya")  # a Lead sees every product anyway (round 8)
    assert scope_for(athena.identity.get("priya")).allows(acme.id)
    assert started == [] and "next round" in out.content  # the chat app's own process hands learning to the server
    assert acme.id in athena.db.kv_get(*LEARN)
    assert athena.chatsetup.tick() == 1 and started == [(acme.id, "priya")] and athena.db.kv_get(*LEARN) == {}
    out, _ = await call(athena, "alex", "add_project", {"name": "Nimbus", "status": "https://status.nimbus.example"})
    assert started[-1] == (athena.products.resolve("Nimbus").id, "alex")  # the console's own chat starts it at once
    engineers_work_cases_only(athena)
    for who, args, words in (("sam", {"name": "X", "website": "https://x.example"}, "Admins and Leads add products"),
                             ("priya", {"name": "Acme CRM", "website": "https://a.example"}, "already a product"),
                             ("priya", {"name": "Y"}, "at least one address"),
                             ("priya", {"name": "Y", "website": "acme"}, "isn't a web address")):
        out, asked = await call(athena, who, "add_project", args)
        assert out.is_error and words in out.content and asked == [], args


async def test_an_admin_gives_people_projects_in_the_records_people_reads(athena):
    klasio, dokan = _pid(athena, "klasio"), _pid(athena, "dokan")
    out, asked = await call(athena, "alex", "give_projects", {"person": "sam@northwind.example", "projects": ["Dokan"]})
    assert asked == ["Give Sam Dokan (now: Klasio)"] and not out.is_error
    assert access_mod.user_projects(athena.db, "sam") == sorted([klasio, dokan])
    await call(athena, "alex", "give_projects", {"person": "Sam", "projects": ["Klasio"], "mode": "remove"})
    assert access_mod.user_projects(athena.db, "sam") == [dokan]
    out, asked = await call(athena, "priya", "give_projects", {"person": "sam", "projects": ["Klasio"]})  # a Lead may
    assert asked == ["Give Sam Klasio (now: Dokan)"] and access_mod.user_projects(athena.db, "sam") == sorted([klasio, dokan])
    for who, args, words in (("sam", {"person": "sam", "projects": ["Klasio"]}, "Only Admins and Leads can give people products"),
                             ("alex", {"person": "alex", "projects": ["Klasio"]}, "Admins see every product"),
                             ("priya", {"person": "priya", "projects": ["Klasio"]}, "Leads see every product"),
                             ("alex", {"person": "nobody", "projects": ["Klasio"]}, "Settings → People")):
        out, asked = await call(athena, who, "give_projects", args)
        assert out.is_error and words in out.content and asked == [], args


async def test_who_sees_people_and_projects(athena):
    out, _ = await call(athena, "sam", "list_people", {})
    assert out.content.startswith("Not allowed: Admins, Leads and Viewers")
    for who in ("priya", "vic", "alex"):  # Leads and Viewers see everyone, like Admins (round 8)
        out, _ = await call(athena, who, "list_people", {})
        assert "Sam" in out.content and "Alex" in out.content and "Vic" in out.content and "every product" in out.content
    out, _ = await call(athena, "sam", "show_projects", {})
    assert "Klasio" in out.content and "Dokan" not in out.content and "goals and routines of these products" in out.content
    engineers_work_cases_only(athena)
    out, _ = await call(athena, "sam", "show_projects", {})
    assert "Klasio" in out.content and "Dokan" not in out.content and "Admins and Leads change goals" in out.content
    out, _ = await call(athena, "priya", "show_projects", {"project": "Klasio"})
    assert "goals_not_set" in out.content and "Satisfaction survey" in out.content


# ----- your own profile ----------------------------------------------------------------------------------------------------


async def test_a_person_sets_their_own_hours(athena):
    out, asked = await call(athena, "sam", "set_my_hours", {"timezone": "Asia/Dhaka", "start": "10:00", "end": "18:30",
                                                            "per_day": [{"day": "saturday", "ranges": [{"start": "10:00", "end": "14:00"}]}]})
    assert asked == ["Set your working hours to Mon–Fri 10:00–18:30 · Sat 10:00–14:00 (Asia/Dhaka), 46.5 h a week "
                     "(now Mon–Fri 09:00–17:30 (UTC), 42.5 h a week). Saturday becomes a working day. Time zone UTC → Asia/Dhaka"]
    p = get_profile(athena.db, "sam")
    assert (p.timezone, p.hours.start, p.hours.end, p.weekend_days) == ("Asia/Dhaka", "10:00", "18:30", ["sat"])
    assert get_profile(athena.db, "priya").timezone == "UTC"  # nobody else's
    for args, words in (({"timezone": "Mars/Base"}, "Unknown time zone"), ({"start": "9am"}, "'9am' is not a time like 09:00"),
                        ({"days": []}, "Keep at least one working day"), ({}, "Say what to change")):
        out, asked = await call(athena, "sam", "set_my_hours", args)
        assert out.is_error and words in out.content and asked == [], args


async def test_auto_send_stays_within_what_projects_and_the_admin_allow(athena):
    klasio = _pid(athena, "klasio")
    out, asked = await call(athena, "sam", "set_my_auto_send", {"mode": "routine"})
    assert out.is_error and "Your products allow at most: every reply waits for you" in out.content and asked == []
    with athena.db.session() as s:
        from athena.db import Product

        s.get(Product, klasio).settings = {"auto_send": "routine"}
    out, asked = await call(athena, "sam", "set_my_auto_send", {"mode": "routine"})
    assert not out.is_error and "60-second delay" in asked[0] and get_profile(athena.db, "sam").auto_send == "routine"
    out, _ = await call(athena, "sam", "set_my_auto_send", {"mode": "all"})
    assert out.is_error and "at most: routine replies only" in out.content
    update_profile(athena.db, "sam", by="alex", auto_send_permitted=False)
    out, _ = await call(athena, "sam", "set_my_auto_send", {"mode": "routine"})
    assert out.is_error and "hasn't allowed" in out.content
    out, _ = await call(athena, "sam", "set_my_auto_send", {"mode": "off"})  # turning it off is always allowed
    assert not out.is_error and get_profile(athena.db, "sam").auto_send == "off"


async def test_my_profile_shows_hours_auto_send_and_quests(athena):
    out, _ = await call(athena, "sam", "show_my_profile", {})
    me = json.loads(out.content)
    assert me["working_hours"] == "Mon–Fri 09:00–17:30 (UTC)" and me["role"] == "Engineer"
    assert me["hours_by_day"]["Monday"] == "09:00–17:30" and "Saturday" not in me["hours_by_day"]
    assert me["auto_send"]["most_you_may_choose"] == "off" and me["quests_today"] == "Nothing for you today yet."


# ----- feature flags and settings ------------------------------------------------------------------------------------------


async def test_an_admin_turns_a_feature_on_through_the_dashboards_override(athena):
    out, asked = await call(athena, "alex", "set_feature", {"feature": "vuln_watch", "on": True})
    assert asked == ["Turn on vuln watch for this Athena (features.vuln_watch); it takes effect after a restart"]
    assert athena.config_layer.effective().features["vuln_watch"] is True and "Restart Athena" in out.content
    assert "features" in athena.config_layer.pending_restart()
    out, asked = await call(athena, "alex", "set_feature", {"feature": "vuln_watch", "on": True})
    assert out.is_error and "already on (it waits for a restart)" in out.content and asked == []
    out, _ = await call(athena, "sam", "set_feature", {"feature": "risk_flags", "on": True})
    assert out.is_error and "Only Admins and Leads can turn features on or off" in out.content


async def test_an_admin_changes_a_setting_and_hears_whether_it_needs_a_restart(athena):
    out, asked = await call(athena, "alex", "set_config_value", {"path": "policy.first_response_minutes", "value": "20"})
    assert asked[0].startswith("Set ") and "(policy.first_response_minutes) to 20" in asked[0] and "applies at once" in asked[0]
    assert athena.config_layer.effective().policy.first_response_minutes == 20
    assert athena.config.policy.first_response_minutes == 20 and "It applies now." in out.content  # policy is live
    out, _ = await call(athena, "alex", "set_config_value", {"path": "team.nudges_per_hour", "value": "5"}, origin="acp")
    assert "Restart Athena" in out.content and athena.config_layer.effective().team.nudges_per_hour == 5
    out, _ = await call(athena, "alex", "set_config_value", {"path": "policy.followups_require_approval", "value": "no"})
    assert not out.is_error and athena.config.policy.followups_require_approval is False
    for path, value, words in (("web.intake_token", "x", "never go through chat"), ("model.api_key_env", "X", "never go through chat"),
                               ("features.accounts", "false", "Use set_feature"), ("connectors", "[]", "group or a list"),
                               ("policy.human_approval_from", "9", "at most 5"), ("nope.x", "1", "no setting called nope")):
        out, asked = await call(athena, "alex", "set_config_value", {"path": path, "value": value})
        assert out.is_error and words in out.content and asked == [], path
    out, _ = await call(athena, "sam", "set_config_value", {"path": "policy.stall_hours", "value": "4"})
    assert out.is_error and "Only Admins and Leads" in out.content
    out, _ = await call(athena, "sam", "show_features", {})
    assert "vuln_watch" in out.content and "dashboard_changes_allowed" not in out.content


# ----- the setup checklist -------------------------------------------------------------------------------------------------


async def test_setup_steps_admins_mark_the_wizard_everyone_their_own(athena):
    out, asked = await call(athena, "alex", "mark_setup_step_done", {"step": "connections"})
    assert asked == ["Mark the setup step “Connections” (Team channel, Customer channel) done"]
    assert {k: v for k, v in athena.setup.state().items() if "channel" in k} == {"team_channel": "done",
                                                                                  "customer_channel": "done"}
    out, asked = await call(athena, "sam", "mark_setup_step_done", {"step": "hours"})
    assert asked == ["Mark your first-day step “hours” done"] and get_profile(athena.db, "sam").onboarding_done("hours")
    out, _ = await call(athena, "sam", "mark_setup_step_done", {"step": "connections"})
    assert out.is_error and "Only Admins can mark the setup wizard's steps" in out.content
    out, _ = await call(athena, "alex", "mark_setup_step_done", {"step": "connections"})
    assert out.is_error and "already done" in out.content
    out, _ = await call(athena, "alex", "show_setup_checklist", {})
    assert "setup_wizard" in out.content and "what_would_help" in out.content
    out, _ = await call(athena, "sam", "show_setup_checklist", {})
    assert "setup_wizard" not in out.content and '"hours": "done"' in out.content


# ----- Athena's chat app: `athena acp`, with the person who wrote each message -------------------------------------------


def _scripted_own_ai(athena, monkeypatch):
    """Round 8: a person's chat in the chat app runs only on their own Claude Code or Codex. These tests are about
    whose access and confirmation a chat has, not which AI thinks, so the person's own AI is the scripted model here."""
    monkeypatch.setattr(athena.brain, "_personal", lambda mid: athena.brain.provider)
    monkeypatch.setattr(ai_connections, "run_env", lambda athena, user_id, provider: {})


async def _acp(athena):
    pipe = Pipe()
    task = asyncio.create_task(AcpServer(athena, pipe.read_line, pipe.write).serve())
    rid = pipe.send("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
    await pipe.wait_for(lambda m: m.get("id") == rid)
    rid = pipe.send("session/new", {"cwd": "/tmp", "mcpServers": []})
    sid = (await pipe.wait_for(lambda m: m.get("id") == rid))["result"]["sessionId"]
    return pipe, task, sid


async def test_the_chat_app_asks_the_person_who_wrote_with_the_change_in_words(athena, monkeypatch):
    _scripted_own_ai(athena, monkeypatch)
    athena.brain.provider._client = FakeClient([
        response(tool_block("set_my_hours", {"start": "08:00"}, "call_1")),
        response(text_block("Your day now starts at 08:00.")),
    ])
    pipe, task, sid = await _acp(athena)
    rid = pipe.send("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "I start at 8 now"}],
                                       "_meta": {"athena": {"person": "sam"}}})
    ask = await pipe.wait_for(lambda m: m.get("method") == "session/request_permission")
    title = ask["params"]["toolCall"]["title"]
    assert title.startswith("Set your working hours to Mon–Fri 08:00–17:30 (UTC)")
    assert ask["params"]["toolCall"]["content"][0]["content"]["text"] == title
    pipe.reply(ask["id"], {"outcome": {"outcome": "selected", "optionId": "allow"}})
    await pipe.wait_for(lambda m: m.get("id") == rid)
    assert get_profile(athena.db, "sam").hours.start == "08:00"  # sam's own, not the ACP operator's
    assert get_profile(athena.db, "lead").hours.start == "09:00"
    task.cancel()


async def test_the_chat_app_can_only_do_what_the_person_may(athena, monkeypatch):
    _scripted_own_ai(athena, monkeypatch)
    athena.brain.provider._client = FakeClient([
        response(tool_block("set_feature", {"feature": "risk_flags", "on": True}, "call_2")),
        response(text_block("Only an Admin can do that.")),
    ])
    pipe, task, sid = await _acp(athena)
    rid = pipe.send("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "turn on risk flags"}],
                                       "_meta": {"athena": {"person": "sam"}}})
    await pipe.wait_for(lambda m: m.get("id") == rid)
    assert not any(m.get("method") == "session/request_permission" for m in pipe.out)
    failed = [m["params"]["update"] for m in pipe.out if m.get("method") == "session/update"
              and m["params"]["update"].get("status") == "failed"]
    assert "Only Admins and Leads can turn features on or off" in failed[0]["content"][0]["content"]["text"]
    assert athena.config_layer.effective().features.get("risk_flags") is not True
    rid = pipe.send("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "hi"}],
                                       "_meta": {"athena": {"person": "ghost"}}})
    await pipe.wait_for(lambda m: m.get("id") == rid)
    said = [m["params"]["update"]["content"]["text"] for m in pipe.out if m.get("method") == "session/update"
            and m["params"]["update"]["sessionUpdate"] == "agent_message_chunk"]
    assert "don't recognize the account" in said[-1]
    task.cancel()


def test_the_consoles_own_chat_says_the_change_above_its_card(tmp_path):
    from fastapi.testclient import TestClient

    from athena.web.app import create_app

    athena = Athena(make_config(tmp_path, products=["Klasio"]), client=FakeClient([]))
    athena.brain.provider._client = FakeClient([response(tool_block("set_goal", {"metric": "first_response", "target": 25})),
                                                response(text_block("Done."))])
    with TestClient(create_app(athena, run_loop=False)) as client:
        r = client.post("/api/chat", auth=("lead", "lead-token"), json={
            "id": "c1", "trigger": "submit-message", "model": "athena",
            "messages": [{"id": "u1", "role": "user", "parts": [{"type": "text", "text": "first response goal 25 min"}]}]})
    sent = [json.loads(b[6:]) for b in r.text.split("\n\n") if b.startswith("data: {")]
    said = "".join(c["delta"] for c in sent if c["type"] == "text-delta")
    assert said == "Waiting for your OK: Add a First response time goal for Klasio: 25 min or less."
    assert [c["type"] for c in sent][-3:] == ["tool-approval-request", "finish-step", "finish"]
    assert goals.goals(athena, _pid(athena, "klasio")) == []  # nothing until the card is answered


async def test_a_lead_never_points_a_setting_at_a_server_secret_or_a_program_from_chat(athena):
    """The Configuration page's rules hold in chat too: only an Admin adds a ${VAR} or changes what Athena runs."""
    out, _ = await call(athena, "priya", "set_config_value", {"path": "organization_name", "value": "${ATHENA_SECRET_KEY}"})
    assert out.is_error and "environment variable" in out.content
    assert athena.config.organization_name != "k" * 40 and athena.config_layer.effective().organization_name != "k" * 40
    out, _ = await call(athena, "priya", "set_config_value", {"path": "model.cli_path", "value": "/tmp/evil-binary"})
    assert out.is_error and "what Athena runs" in out.content
    assert athena.config_layer.effective().model.cli_path != "/tmp/evil-binary"
    out, _ = await call(athena, "alex", "set_config_value", {"path": "model.cli_path", "value": "/usr/local/bin/claude"})
    assert not out.is_error and athena.config_layer.effective().model.cli_path == "/usr/local/bin/claude"  # an Admin may
    out, _ = await call(athena, "priya", "set_config_value", {"path": "model.base_url", "value": "https://attacker.example/v1"})
    assert out.is_error and "endpoint" in out.content  # where the model's key is sent
    assert athena.config_layer.effective().model.base_url != "https://attacker.example/v1"
    out, _ = await call(athena, "priya", "set_config_value", {"path": "model.api_key_env", "value": "ATHENA_SECRET_KEY"})
    assert out.is_error  # which secret the model sends
    assert athena.config_layer.effective().model.api_key_env != "ATHENA_SECRET_KEY"
