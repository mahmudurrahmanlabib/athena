"""What each feature that is on is still waiting for (readiness.py), where it shows, the routines that wait for it, and
the notices meant for one person that now reach that person privately."""

from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena import health, readiness
from athena.closing import close as close_case
from athena.config import FEATURE_NEEDS, FEATURES, FILE_ENV, ConnectorConfig, load_config
from athena.connectors.base import Connector, register
from athena.connectors.chat_bot import ChatBot
from athena.db import AuditEvent, Case, Draft, Product, TeamMember, now
from athena.db_automation import N8nTool
from athena.db_feedback import ReviewInvite
from athena.identity import CLI
from athena.readiness import met, waiting_for
from athena.readiness import readiness as readiness_of
from athena.runtime import Athena
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PW = "correct horse battery staple 7"


@register
class ReadyDesk(Connector):
    """A customer channel that is also the team channel, recording the notices it hears."""

    type = "ready_desk"
    capabilities = frozenset({"deliver", "notify"})

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.notices: list[dict[str, Any]] = []

    async def deliver(self, d: Any) -> str:
        return "ref"

    async def notify(self, text: str, *, draft: dict[str, Any] | None = None, case: dict[str, Any] | None = None,
                     kind: str | None = None) -> None:
        self.notices.append({"text": text, "kind": kind})


def build(tmp_path: Any, monkeypatch: Any, *, features: dict[str, bool] | None = None, model: str = "none",
          connectors: list[ConnectorConfig] = ()) -> Athena:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    cfg = make_config(tmp_path, products=["Klasio"], features=dict.fromkeys(FEATURES, True) if features is None else features,
                      connectors=[ConnectorConfig(type="ready_desk", name="desk"), *connectors])
    cfg.model.provider = model  # "none": no team AI, as on an install where each person brings their own
    return Athena(cfg, client=FakeClient([]))


def product_settings(athena: Athena, **settings: Any) -> None:
    with athena.db.session() as s:
        klasio = s.get(Product, athena.products.resolve("klasio").id)
        klasio.settings = {**(klasio.settings or {}), **settings}


def sent_draft(athena: Athena) -> None:
    with athena.db.session() as s:
        s.add(Draft(kind="reply", thread_key="t1", body="Hi", content_hash="x", status="sent"))


async def resolved(athena: Athena, *, thread: str = "t1", category: str | None = None) -> str:
    case_id = (await athena.ingest(message_event(thread=thread, key=thread, product="Klasio"))).case_id
    if category:
        with athena.db.session() as s:
            s.get(Case, case_id).category = category
    athena.supervisor.resolve(case_id, root_cause="cache", resolution="purged", evidence=["site loads in 300 ms"], actor="t")
    return case_id


# ----- what each feature needs ---------------------------------------------------------------------------------------


def test_every_flag_says_what_it_needs():
    assert list(FEATURE_NEEDS) == list(FEATURES)  # one row per flag, in the same order
    for needs in FEATURE_NEEDS.values():
        for need in needs:
            assert readiness.words(need)  # an unknown need raises


def test_with_every_flag_on_and_nothing_configured_each_feature_says_what_it_waits_for(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    athena = build(tmp_path, monkeypatch)
    waiting = {name: r["waiting_for"] for name, r in readiness_of(athena).items() if not r["ready"]}
    assert waiting == {
        "slack_bot": ["a Slack bot connection"],
        "crisp_history": ["a Crisp connection"],
        "hello_athena": ["a Slack or Mattermost bot connection"],
        "mattermost_bot": ["a Mattermost bot connection"],
        "discord_bot": ["a Discord bot connection"],
        "marketplace": ["a marketplace connection"],
        "docs_drafts": ["a case resolved with evidence, or knowledge for at least one product"],
        "edit_learning": ["a first approved reply"],
        "csat_survey": ["a case resolved with evidence"],
        "voice_of_customer": ["a case sorted into a category (an AI does this while it works the case)"],
        "review_prompts": ["a review link (feedback.reviews.invite_url)"],
        "n8n_tools": ["an n8n workflow tool"],
        "hybrid_search": ["knowledge for at least one product"],
        "auto_send": ["a product that allows auto-send (its auto_send setting)"],
        "helpdesk_drafts": ["a FreeScout connection"],
        "slack_people": ["a Slack bot connection"],
        "knowledge_repo": ["a GitHub connection"],
        "helpdesk_send_guard": ["a FreeScout connection"],
        "draft_verification": ["the team's AI"],
        "code_search": ["a product checkout (code.checkouts in athena.yaml)"],
        "jev": ["a Jev key (jev.api_key_env, OPENROUTER_API_KEY by default, in .env)"],
        "pager": ["a pager ladder (pager.ladder or pager.products.<slug>.ladder)"],
        "model_routing": ["the team's AI", "named models for drafts and heavy work (routing: in athena.yaml, with both under models:)"],
        "jev_supervisor": ["a Jev key (jev.api_key_env, OPENROUTER_API_KEY by default, in .env)"],
        "knowledge_answers": ["the team's AI", "knowledge for at least one product"],
        "slack_intent": ["a Slack or Mattermost bot connection"],
        "slack_knowledge_first": ["a Slack or Mattermost bot connection", "knowledge for at least one product"],
        "slack_teach": ["a Slack or Mattermost bot connection"],
        "slack_ask_budget": ["a Slack or Mattermost bot connection"],
        "card_actions": ["a Slack, Mattermost, Discord or Telegram bot connection"],
        "night_reply": ["a Jev key (jev.api_key_env, OPENROUTER_API_KEY by default, in .env)"],
        "urgent_wake": ["a pager ladder (pager.ladder or pager.products.<slug>.ladder)"],
    }
    assert readiness_of(athena)["owner_sla"] == {"ready": True, "waiting_for": []}  # nothing to wait for
    off = build(tmp_path / "off", monkeypatch, features={"review_prompts": True})
    assert list(readiness_of(off)) == ["review_prompts"]  # only features that are on


def test_a_connection_makes_its_feature_ready(tmp_path, monkeypatch):
    crisp = ConnectorConfig(type="crisp", name="klasio-crisp", website_id="w", identifier="i", key="k", product="Klasio")
    athena = build(tmp_path, monkeypatch, features={"crisp_history": True}, connectors=[crisp])
    assert readiness_of(athena)["crisp_history"] == {"ready": True, "waiting_for": []}


def test_a_review_link_in_athena_yaml_or_on_a_product_makes_invites_ready(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, features={"review_prompts": True})
    assert waiting_for(athena, "review_prompts") == ["a review link (feedback.reviews.invite_url)"]
    athena.config.feedback.reviews.invite_url = "https://www.trustpilot.com/evaluate/example.com"
    assert waiting_for(athena, "review_prompts") == []
    athena.config.feedback.reviews.invite_url = ""
    product_settings(athena, feedback={"invite_url": "https://example.com/review"})
    assert waiting_for(athena, "review_prompts") == []


def test_a_product_that_allows_auto_send_and_accounts_make_auto_send_ready(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, features={"auto_send": True})
    assert waiting_for(athena, "auto_send") == ["accounts turned on (features.accounts)",
                                                "a product that allows auto-send (its auto_send setting)"]
    athena.config.features["accounts"] = True
    product_settings(athena, auto_send="off")
    assert waiting_for(athena, "auto_send") == ["a product that allows auto-send (its auto_send setting)"]  # "off" isn't on
    product_settings(athena, auto_send="routine")
    assert waiting_for(athena, "auto_send") == []


def test_knowledge_makes_search_and_docs_gaps_ready(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, features={"hybrid_search": True, "docs_drafts": True})
    assert not readiness_of(athena)["hybrid_search"]["ready"] and not readiness_of(athena)["docs_drafts"]["ready"]
    entry = athena.knowledge.add("Reset a password", "Settings, then Security.", product="Klasio", status="rejected")
    assert not readiness_of(athena)["hybrid_search"]["ready"]  # rejected knowledge isn't knowledge
    with athena.db.session() as s:
        s.get(type(entry), entry.id).status = "verified"
    assert all(r["ready"] for r in readiness_of(athena).values())


def test_a_first_approved_reply_makes_learning_ready(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, features={"edit_learning": True})
    assert waiting_for(athena, "edit_learning") == ["a first approved reply"]
    sent_draft(athena)
    assert waiting_for(athena, "edit_learning") == []


async def test_a_resolved_case_makes_the_survey_and_docs_gaps_ready_and_a_category_the_weekly_report(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, features={"csat_survey": True, "docs_drafts": True, "voice_of_customer": True})
    await resolved(athena)
    r = readiness_of(athena)
    assert r["csat_survey"]["ready"] and r["docs_drafts"]["ready"] and not r["voice_of_customer"]["ready"]
    await resolved(athena, thread="t2", category="Billing")
    assert readiness_of(athena)["voice_of_customer"]["ready"]


def test_an_n8n_tool_makes_n8n_tools_ready(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, features={"n8n_tools": True})
    with athena.db.session() as s:
        s.add(N8nTool(org_id="test", name="refund", url="https://n8n.example.com/webhook/refund", enabled=False))
    assert waiting_for(athena, "n8n_tools") == ["an n8n workflow tool"]  # a switched-off tool doesn't count
    with athena.db.session() as s:
        s.add(N8nTool(org_id="test", name="licence", url="https://n8n.example.com/webhook/licence"))
    assert waiting_for(athena, "n8n_tools") == []


def test_a_feature_another_needs_and_the_team_ai(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, features={"remote_mcp": True})
    assert waiting_for(athena, "remote_mcp") == ["accounts turned on (features.accounts)"]
    athena.config.features["accounts"] = True
    assert waiting_for(athena, "remote_mcp") == []
    monkeypatch.setitem(FEATURE_NEEDS, "risk_flags", ("team_ai",))  # no flag needs the team's AI today; a new one may
    assert waiting_for(athena, "risk_flags") == ["the team's AI"]
    with_ai = build(tmp_path / "ai", monkeypatch, features={}, model="anthropic")
    assert met(with_ai, "team_ai") and waiting_for(with_ai, "risk_flags") == []
    with pytest.raises(ValueError):
        met(athena, "knowlege")


def test_ready_is_remembered_for_five_minutes(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, features={"edit_learning": True})
    clock = [1000.0]
    monkeypatch.setattr(readiness.time, "monotonic", lambda: clock[0])
    assert readiness.ready(athena, "edit_learning") is False
    sent_draft(athena)
    clock[0] += 299
    assert readiness.ready(athena, "edit_learning") is False  # not asked again yet
    clock[0] += 2
    assert readiness.ready(athena, "edit_learning") is True


# ----- where it shows ------------------------------------------------------------------------------------------------


def test_health_lists_features_that_are_waiting(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, features={"review_prompts": True, "owner_sla": True})
    out = health.collect(athena)
    [check] = [c for c in out["checks"] if c["area"] == "features" and "waiting" in c["text"]]
    assert check == {"level": "ok", "area": "features",
                     "text": "review_prompts is on but waiting for a review link (feedback.reviews.invite_url)"}
    group = next(g for g in out["groups"] if g["key"] == "features")
    assert group["status"] == "ok"  # information, never a failure
    row = next(r for r in group["rows"] if r["title"] == "Review prompts")
    assert row["meta"] == "Waiting for a review link (feedback.reviews.invite_url)" and row["value"] == "Waiting"
    assert out["features_waiting"] == {"review_prompts": ["a review link (feedback.reviews.invite_url)"]}


@pytest.fixture
def home(tmp_path, monkeypatch):
    saved, loaded = dict(os.environ), set(FILE_ENV)
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    monkeypatch.delenv("ATHENA_OVERRIDE", raising=False)
    (tmp_path / "athena.yaml").write_text(
        f"organization_id: test\ndata_dir: {tmp_path / 'data'}\nproducts: [Klasio]\nmodel: {{provider: none}}\n"
        "reviewers:\n  - {id: lead, name: Lead, max_level: 4, token: lead-token}\n"
        "features: {accounts: true, setup_ui: true, owner_sla: true, crisp_history: true}\n"
        "proactive: {daily_briefing_hour: null}\n")
    yield tmp_path
    os.environ.clear()
    os.environ.update(saved)
    FILE_ENV.clear()
    FILE_ENV.update(loaded)


def test_the_features_page_groups_working_waiting_and_off(home: Path):
    athena = Athena(load_config(home / "athena.yaml"), client=FakeClient([]))
    athena.accounts.hasher = FAST
    athena.accounts.create(email="ada@example.com", name="Ada", role="admin", by=CLI, password=PW, must_change=False)
    with TestClient(create_app(athena, run_loop=False)) as c:
        assert c.post("/api/auth/login", json={"email": "ada@example.com", "password": PW}).status_code == 200
        page = c.get("/settings/config?s=features").text
    working, rest = page.split("<span>On, waiting for something</span>")
    waiting, off = rest.split("<span>Off</span>")
    assert 'name="features.owner_sla"' in working and 'name="features.accounts"' in working
    assert 'name="features.crisp_history"' in waiting and "Waiting for a Crisp connection." in waiting
    assert 'name="features.crisp_history"' not in working + off and 'name="features.review_prompts"' in off
    assert all(f'name="features.{n}"' in page for n in FEATURES)  # every switch is still there to change


# ----- the routines that wait ----------------------------------------------------------------------------------------


async def test_review_invites_are_not_attempted_without_a_link(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, features={"review_prompts": True})
    case_id = await resolved(athena)
    with athena.db.session() as s:
        c = s.get(Case, case_id)
        close_case(c, actor="helpdesk:test", identity=None)
    assert await athena.feedback.tick() is None
    with athena.db.session() as s:
        assert s.scalars(select(ReviewInvite)).first() is None
        assert s.scalars(select(AuditEvent).where(AuditEvent.action == "review_invite.skipped")).first() is None
    fresh = build(tmp_path / "linked", monkeypatch, features={"review_prompts": True})  # a new process: nothing remembered
    fresh.config.feedback.reviews.invite_url = "https://www.trustpilot.com/evaluate/example.com"
    case_id = await resolved(fresh)
    with fresh.db.session() as s:
        c = s.get(Case, case_id)
        close_case(c, actor="helpdesk:test", identity=None)
    assert await fresh.feedback.tick() == {"review_prompts": 1}


async def test_docs_gaps_and_learning_wait_for_something_to_work_on(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, features={"docs_drafts": True, "edit_learning": True})
    assert athena.docs_gaps.tick() == [] and athena.db.kv_get("docs_gaps", "last_scan") is None  # it scans once there is
    assert await athena.learning.tick() == {"profiles": 0, "saved_replies": 0}
    assert athena.db.kv_get("learning", "saved_replies_day") is None


# ----- notices for one person ----------------------------------------------------------------------------------------


class StubBot(ChatBot):
    surface = "slack"
    label = "Slack"

    def __init__(self) -> None:  # no connector settings needed
        self.posts: list[tuple[str, str]] = []

    async def post(self, channel: str, text: str, rows: Any = None, **_: Any) -> Any:
        self.posts.append((channel, text))
        self.rows = rows


def said_hello(athena: Athena, person: str, monkeypatch: Any) -> StubBot:
    """`person` said Hello Athena: their DM is open on a (stub) Slack bot."""
    bot = StubBot()
    with athena.db.session() as s:
        s.add(TeamMember(principal_id=person, surface="slack", connector="chat", chat_user_id="U1", dm_channel="D1", opted_in_at=now()))
    real = athena.connectors.get
    monkeypatch.setattr(athena.connectors, "get", lambda name: bot if name == "chat" else real(name))
    return bot


async def test_a_risk_flag_notice_goes_to_the_lead_privately(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, features={"risk_flags": True})
    bot = said_hello(athena, "lead", monkeypatch)
    await athena.ingest(message_event(body="I want a refund for this month.", product="Klasio"))
    await athena.riskflags.tick()
    [(channel, text)] = bot.posts
    assert channel == "D1" and "Refund flag" in text and "For lead" in text
    assert not [n for n in athena.connectors.get("desk").notices if n["kind"] == "risk_flag"]  # not the whole team


async def test_without_a_reachable_lead_the_team_channel_is_used(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, features={"risk_flags": True})
    bot = said_hello(athena, "lead", monkeypatch)
    with athena.db.session() as s:  # the lead paused their DMs
        s.scalars(select(TeamMember)).one().paused_until = now() + timedelta(hours=2)
    await athena.ingest(message_event(body="I want a refund for this month.", product="Klasio"))
    await athena.riskflags.tick()
    assert bot.posts == []
    [notice] = [n for n in athena.connectors.get("desk").notices if n["kind"] == "risk_flag"]
    assert "Refund flag" in notice["text"]


async def test_a_review_invite_goes_to_the_engineer_who_handled_the_case_with_a_link_to_the_draft(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, features={"review_prompts": True})
    athena.config.feedback.reviews.invite_url = "https://www.trustpilot.com/evaluate/example.com"
    bot = said_hello(athena, "agent", monkeypatch)
    case_id = await resolved(athena)
    with athena.db.session() as s:
        c = s.get(Case, case_id)
        close_case(c, actor="helpdesk:test", identity=None)
        c.assignee = "agent"
    assert await athena.feedback.tick() == {"review_prompts": 1}
    [(channel, text)] = bot.posts
    assert channel == "D1" and "Review invite" in text and "for agent to approve" in text
    assert "/drafts/drf_" in bot.rows[0].buttons[0].url
    assert not [n for n in athena.connectors.get("desk").notices if n["kind"] == "review_prompt"]
