"""Named model routing (sprint task B, issue #95): Claude Sonnet 5.5 drafts, Claude Opus 5.5 takes heavy work and deep
triage. Each named model gets its own FakeClient, so a test sees which model a run really went to."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena import model_router
from athena.config import FEATURE_NEEDS, FEATURES, Config, ConnectorConfig, JevConfig, ModelChoice, RoutingConfig
from athena.db import AgentRun, AuditEvent, Case, Draft, Incident, Message
from athena.providers import make_provider
from athena.runtime import Athena
from athena.tooling import ToolContext

from conftest import FakeClient, make_config, message_event, response, text_block, tool_block

SONNET = ModelChoice(id="sonnet", label="Claude Sonnet 5.5", name="claude-sonnet-5-5")
OPUS = ModelChoice(id="opus", label="Claude Opus 5.5", name="claude-opus-5-5")
PRODUCTS = ["FlyWP", "FlyCommerce", "Klasio"]


def build(tmp_path, *, routing: bool = True, flag: bool = True, scripts: dict[str, list[Any]] | None = None,
          **overrides: Any) -> tuple[Athena, dict[str, FakeClient]]:
    """An install with the main model (`default`), `sonnet` and `opus`, each on its own fake client."""
    cfg = make_config(tmp_path, models=overrides.pop("models", [SONNET, OPUS]), features={"model_routing": flag, **overrides.pop("features", {})},
                      routing=RoutingConfig() if routing else None, **overrides)
    scripts = scripts or {}
    clients = {mid: FakeClient(scripts.get(mid, [])) for mid in ("default", "sonnet", "opus")}
    athena = Athena(cfg, client=clients["default"])
    for mid in ("sonnet", "opus"):
        athena.brain._providers[mid] = make_provider(cfg.model_copy(update={"model": athena.brain.choices[mid]}),
                                                     athena.toolbox, athena.brain.system_prompt, client=clients[mid])
    return athena, clients


def new_case(athena: Athena, **fields: Any) -> str:
    with athena.db.session() as s:
        case = Case(org_id=athena.config.organization_id, kind="customer", title="Help", status="new", source="desk",
                    connector="desk", thread_ref="t1", **fields)
        s.add(case)
        s.flush()
        return case.id


def drafting(case_id: str, body: str = "Hi, here is how to fix it.") -> list[Any]:
    """A run that writes one reply draft and stops."""
    return [response(tool_block("draft_reply", {"case_id": case_id, "body": body, "evidence": ["checked"], "confidence": 0.8})),
            response(text_block("Drafted."))]


def runs(athena: Athena) -> list[AgentRun]:
    with athena.db.session() as s:
        return list(s.scalars(select(AgentRun).order_by(AgentRun.started_at)))


# ----- the rules -------------------------------------------------------------------------------------------------------


def test_a_simple_case_drafts_on_sonnet(tmp_path):
    athena, _ = build(tmp_path)
    case_id = new_case(athena)
    choice = model_router.route(athena, task="draft", case=case_id)
    assert (choice.model_id, choice.tier, choice.label, choice.why) == ("sonnet", "draft", "Sonnet 5.5", ())


@pytest.mark.parametrize("task", ["heavy", "triage"])
def test_heavy_work_and_deep_triage_tasks_run_on_opus(tmp_path, task):
    athena, _ = build(tmp_path)
    choice = model_router.route(athena, task=task)
    assert (choice.model_id, choice.tier, choice.label) == ("opus", "heavy", "Opus 5.5")


def test_deep_triage_asked_by_the_caller_moves_a_draft_to_opus(tmp_path):
    athena, _ = build(tmp_path)
    choice = model_router.route(athena, task="draft", case=new_case(athena), deep_triage=True)
    assert choice.model_id == "opus" and choice.why == ("deep triage asked",)


@pytest.mark.parametrize("fields, reason", [
    ({"severity": "sev1"}, "severity sev1"),
    ({"incident_id": "inc_1"}, "linked to incident inc_1"),
    ({"meta": {"route": {"kind": "brain", "model": "deep", "by": "jev"}}}, "Jev asked for a deep look"),
    ({"meta": {"deep_triage": True}}, "a person asked for deep triage"),
])
def test_an_incident_or_a_deep_look_makes_a_case_heavy(tmp_path, fields, reason):
    athena, _ = build(tmp_path)
    choice = model_router.route(athena, task="draft", case=new_case(athena, **fields))
    assert choice.model_id == "opus" and reason in choice.why


def test_a_long_thread_is_heavy_and_internal_notes_do_not_count(tmp_path):
    athena, _ = build(tmp_path)
    athena.config.routing.long_thread_messages = 4
    case_id = new_case(athena)
    with athena.db.session() as s:
        for i in range(3):
            s.add(Message(case_id=case_id, direction="inbound" if i % 2 == 0 else "outbound", body=f"m{i}"))
        for i in range(5):
            s.add(Message(case_id=case_id, direction="internal", body=f"note {i}"))
    assert model_router.route(athena, task="draft", case=case_id).model_id == "sonnet"
    with athena.db.session() as s:
        s.add(Message(case_id=case_id, direction="inbound", body="still broken"))
    choice = model_router.route(athena, task="draft", case=case_id)
    assert choice.model_id == "opus" and choice.why == ("long thread (4 messages)",)


def test_a_case_whose_last_run_used_many_tool_turns_goes_to_opus(tmp_path):
    athena, _ = build(tmp_path)
    athena.config.routing.many_tool_turns = 10
    case_id = new_case(athena)
    from athena.db import now
    with athena.db.session() as s:
        s.add(AgentRun(case_id=case_id, origin="proactive", task="t", tool_calls=12))
        s.add(AgentRun(case_id=case_id, origin="verify", task="check", tool_calls=40, finished_at=now()))
    # Not finished yet: not counted. A claim check (origin verify) never counts either.
    assert model_router.route(athena, task="draft", case=case_id).model_id == "sonnet"
    with athena.db.session() as s:
        s.add(AgentRun(case_id=case_id, origin="proactive", task="t", tool_calls=12, finished_at=now()))
    assert model_router.route(athena, task="draft", case=case_id).why == ("last run used 12 tool calls",)
    assert model_router.route(athena, task="draft", tool_turns=10).model_id == "opus"


@pytest.mark.parametrize("task", ["holding", "adapt"])
def test_holding_replies_and_adapted_answers_stay_on_sonnet_even_on_an_incident(tmp_path, task):
    athena, _ = build(tmp_path)
    case_id = new_case(athena, severity="sev1", incident_id="inc_1")
    choice = model_router.route(athena, task=task, case=case_id, deep_triage=True)
    assert (choice.model_id, choice.tier) == ("sonnet", "draft")


def test_an_unknown_task_name_fails_loudly(tmp_path):
    athena, _ = build(tmp_path)
    with pytest.raises(ValueError, match="unknown routing task 'drfat'"):
        model_router.route(athena, task="drfat")


def test_a_persons_own_ai_or_the_background_local_model_is_never_routed_over(tmp_path):
    athena, _ = build(tmp_path)
    for current in ("personal:claude-code", "sonnet"):
        choice = model_router.route(athena, task="heavy", current=current)
        assert (choice.model_id, choice.routed) == (current, False)


def test_a_named_model_that_cannot_run_falls_back_to_the_usual_model(tmp_path):
    athena, _ = build(tmp_path)
    athena.brain.provider_for("opus").mark_unavailable("overloaded")
    choice = model_router.route(athena, task="heavy")
    assert (choice.model_id, choice.routed) == (None, False) and "opus unavailable: overloaded" in choice.why[0]


def test_friendly_names_for_anthropic_and_openrouter_ids():
    assert model_router.friendly(Config().model.model_copy(update={"name": "claude-sonnet-5-5"})) == "Sonnet 5.5"
    assert model_router.friendly(Config().model.model_copy(update={"name": "anthropic/claude-opus-5.5"})) == "Opus 5.5"
    assert model_router.friendly(Config().model.model_copy(update={"name": "gpt-6", "label": "GPT"})) == "GPT"


# ----- old configs and the switch --------------------------------------------------------------------------------------


def test_without_routing_or_without_the_flag_every_task_keeps_todays_model(tmp_path):
    for routing, flag in ((False, True), (True, False)):
        athena, _ = build(tmp_path / f"{routing}-{flag}", routing=routing, flag=flag)
        for task in model_router.TASKS:
            choice = model_router.route(athena, task=task, case=new_case(athena, severity="sev1"), deep_triage=True)
            assert (choice.model_id, choice.tier, choice.label) == (None, "default", "")


def test_routing_must_name_configured_models_and_a_config_without_it_loads_as_before():
    with pytest.raises(ValueError, match="routing.heavy 'opus' is not one of the models: default, sonnet"):
        Config.model_validate({"models": [{"id": "sonnet", "name": "claude-sonnet-5-5"}], "routing": {}})
    old = Config.model_validate({"model": {"provider": "anthropic", "name": "claude-opus-5-5"}})
    assert old.routing is None and [m.id for m in old.model_choices()] == ["default"]
    assert not model_router.active(old.model_copy(update={"features": {"model_routing": True}}))
    ok = Config.model_validate({"models": [{"id": "sonnet", "name": "claude-sonnet-5-5"}, {"id": "opus"}],
                                "routing": {"draft": "sonnet", "heavy": "opus", "long_thread_messages": 8}})
    assert ok.routing.long_thread_messages == 8 and ok.routing.heavy_severities == ["sev1"]
    with pytest.raises(ValueError):
        Config.model_validate({"routing": {"drafts": "sonnet"}})  # a typo in a key is an error


def test_the_flag_is_registered_off_by_default_with_its_needs():
    assert "model_routing" in FEATURES and FEATURE_NEEDS["model_routing"] == ("team_ai", "setting:routing")
    assert not Config().feature("model_routing")


async def test_an_old_single_model_config_drafts_on_its_one_model_and_the_draft_reads_as_before(tmp_path):
    cfg = make_config(tmp_path)  # no models:, no routing:, no flag
    client = FakeClient([])
    athena = Athena(cfg, client=client)
    case_id = new_case(athena)
    client.script = drafting(case_id)
    assert await athena.work_case(case_id) is not None
    assert {r["model"] for r in client.requests} == {"claude-opus-5-5"}
    [run] = runs(athena)
    assert run.model == "anthropic · claude-opus-5-5"
    with athena.db.session() as s:
        draft = s.scalars(select(Draft).where(Draft.case_id == case_id)).one()
        assert "model" not in draft.meta
        assert s.scalars(select(AuditEvent).where(AuditEvent.action == "model.routed")).first() is None
    assert "model" not in athena.dispatcher.describe(draft)


# ----- runs ------------------------------------------------------------------------------------------------------------


async def test_a_draft_run_on_a_simple_case_uses_sonnet_and_records_it(tmp_path):
    athena, clients = build(tmp_path)
    case_id = new_case(athena)
    clients["sonnet"].script = drafting(case_id)
    assert await athena.work_case(case_id) is not None
    assert {r["model"] for r in clients["sonnet"].requests} == {"claude-sonnet-5-5"}
    assert clients["default"].requests == [] and clients["opus"].requests == []
    [run] = runs(athena)
    assert run.model == "anthropic · claude-sonnet-5-5" and run.case_id == case_id
    with athena.db.session() as s:
        draft = s.scalars(select(Draft).where(Draft.case_id == case_id)).one()
        assert draft.meta["model"] == {"id": "sonnet", "label": "Sonnet 5.5", "tier": "draft"}
        [audit] = s.scalars(select(AuditEvent).where(AuditEvent.action == "model.routed")).all()
        assert audit.detail == {"task": "draft", "model": "sonnet", "tier": "draft", "why": []}
    assert athena.dispatcher.describe(draft)["model"] == "Sonnet 5.5"


async def test_a_draft_run_on_an_incident_case_uses_opus(tmp_path):
    athena, clients = build(tmp_path)
    case_id = new_case(athena, severity="sev1")
    clients["opus"].script = drafting(case_id)
    assert await athena.work_case(case_id) is not None
    assert {r["model"] for r in clients["opus"].requests} == {"claude-opus-5-5"}
    assert clients["sonnet"].requests == [] and clients["default"].requests == []
    [run] = runs(athena)
    assert run.model == "anthropic · claude-opus-5-5"
    with athena.db.session() as s:
        draft = s.scalars(select(Draft).where(Draft.case_id == case_id)).one()
        assert draft.meta["model"]["label"] == "Opus 5.5"


async def test_deep_triage_from_jev_moves_the_run_to_opus(tmp_path, monkeypatch):
    """Jev's triage (task F) says a sev1 outage needs a deep look: the Brain run that follows is on Opus."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-fake")
    athena, clients = build(tmp_path, features={"jev": True}, jev=JevConfig(), jev_triage="on", products=PRODUCTS)
    athena.products.sync(PRODUCTS)
    fixture = json.loads((Path(__file__).parent / "fixtures" / "jev_triage_50.json").read_text())
    answers = next(c for c in fixture["cases"] if c["message"].startswith("All my sites are down"))["answers"]
    body = {"choices": [{"message": {"role": "assistant", "content": json.dumps({"answers": answers})}}],
            "usage": {"prompt_tokens": 400, "cost": 0.00002}}
    athena.jev.transport = httpx.MockTransport(lambda r: httpx.Response(200, json=body))
    case_id = (await athena.ingest(message_event(body="All my sites are down after your server update"))).case_id
    clients["opus"].script = drafting(case_id)
    assert await athena.work_case(case_id) is not None
    with athena.db.session() as s:
        assert s.get(Case, case_id).meta["route"]["model"] == "deep"
    assert clients["opus"].requests and clients["sonnet"].requests == [] and clients["default"].requests == []


async def test_an_incident_run_is_heavy_work_on_opus(tmp_path):
    athena, clients = build(tmp_path)
    with athena.db.session() as s:
        inc = Incident(org_id=athena.config.organization_id, title="API down", signature="api-down")
        s.add(inc)
        s.flush()
        incident_id = inc.id
    clients["opus"].script = [response(text_block("Scoped: the API is down for every customer."))]
    assert await athena.work_incident(incident_id) is not None
    assert len(clients["opus"].requests) == 1 and clients["default"].requests == []
    assert runs(athena)[0].model == "anthropic · claude-opus-5-5"


async def test_a_requested_draft_on_the_team_ai_is_routed_too(tmp_path):
    athena, clients = build(tmp_path)
    case_id = new_case(athena)
    clients["sonnet"].script = drafting(case_id)
    assert await athena.draft_for(case_id, "lead") is not None
    assert clients["sonnet"].requests and clients["default"].requests == []
    with athena.db.session() as s:
        assert s.scalars(select(Draft).where(Draft.case_id == case_id)).one().meta["model"]["label"] == "Sonnet 5.5"


async def test_background_local_model_is_kept_when_routing_is_on(tmp_path):
    athena, clients = build(tmp_path, features={"background_work": True})
    athena.background.update({"mode": "local_model", "model_id": "sonnet"}, by="lead")
    case_id = new_case(athena, severity="sev1")  # heavy, but the operator chose the local model for background work
    ctx = ToolContext(origin="proactive", case_id=case_id)
    assert athena._route(ctx, "draft", case_id) is None and "model" not in ctx.extra


# ----- where people see it ---------------------------------------------------------------------------------------------


SLACK = [ConnectorConfig(type="fake", name="desk"),
         ConnectorConfig(type="slack", name="slack", bot_token="xoxb-test", signing_secret="s" * 32, channel="#support")]


async def test_slack_cards_and_the_console_say_which_model_wrote_the_draft(tmp_path):
    athena, clients = build(tmp_path, connectors=SLACK, features={"slack_bot": True})
    case_id = new_case(athena)
    clients["sonnet"].script = drafting(case_id)
    await athena.work_case(case_id)
    with athena.db.session() as s:
        draft = s.scalars(select(Draft).where(Draft.case_id == case_id)).one()
    summary, _ = athena.connectors.get("slack").card_text(athena.dispatcher.describe(draft))
    assert "Written by: Sonnet 5.5" in summary
    from athena.web.app import create_app

    with TestClient(create_app(athena, run_loop=False)) as c:
        page = c.get(f"/drafts/{draft.id}", auth=("lead", "lead-token")).text
    assert ">Sonnet 5.5</span>" in page


def test_a_card_for_an_unrouted_draft_has_no_model_line(tmp_path):
    athena, _ = build(tmp_path, routing=False, connectors=SLACK, features={"slack_bot": True})
    draft = athena.dispatcher.create_draft(kind="reply", body="Hi", case_id=new_case(athena))
    summary, _ = athena.connectors.get("slack").card_text(athena.dispatcher.describe(draft))
    assert "Written by" not in summary


def test_a_named_model_without_a_name_is_labelled_by_its_providers_default(tmp_path):
    athena, _ = build(tmp_path, models=[SONNET, ModelChoice(id="opus", label="Heavy")])
    assert model_router.route(athena, task="heavy").label == "Opus 5.5"  # anthropic's default is claude-opus-5-5
