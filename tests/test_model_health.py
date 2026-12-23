"""`/healthz`, the console and the claim check say when the team's AI can't run, and whose own AI works (issue #84).

On production every team-model run failed "not signed in" for hours while `/healthz` said `model_available: true`."""

from __future__ import annotations

import stat
from typing import Any

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena.config import ModelChoice, VerificationConfig
from athena.db import AuditEvent
from athena.identity import CLI
from athena.providers import BrainUnavailable
from athena.runtime import Athena
from athena.tooling import ToolContext
from athena.verification import view
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event, response, text_block

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PASSWORD = "correct horse battery staple"
SIGNED_OUT = "`claude` is not signed in. Run `claude auth login`."


class SignedOutClient:
    """The team's model refuses every run as a lapsed Claude Code sign-in does, yet still looks configured."""

    def __init__(self) -> None:
        self.beta = self
        self.messages = self

    async def create(self, **_: Any) -> Any:
        raise BrainUnavailable(SIGNED_OUT)


def build(tmp_path, monkeypatch, *, owner_mode: bool = False, features: dict[str, bool] | None = None, **overrides: Any) -> Athena:
    """Alex (Admin) and Sam (Engineer). With `owner_mode`, Background mode "Each owner's own AI"."""
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    cfg = make_config(tmp_path, features={"accounts": True, "background_work": owner_mode, **(features or {})},
                      **overrides)
    athena = Athena(cfg, client=FakeClient([]))
    athena.accounts.hasher = FAST  # type: ignore[union-attr]
    for email, role, name in (("alex@example.com", "admin", "Alex Admin"), ("sam@example.com", "engineer", "Sam Rivera")):
        user, temp = athena.accounts.create(email=email, role=role, name=name, by=CLI)  # type: ignore[union-attr]
        athena.accounts.change_password(user.id, temp, PASSWORD)  # type: ignore[union-attr]
    if owner_mode:
        athena.background.update({"mode": "owner_ai"}, by="alex")  # type: ignore[union-attr]
    return athena


def signed_in(athena: Athena, email: str = "alex@example.com") -> TestClient:
    c = TestClient(create_app(athena, run_loop=False))
    c.__enter__()
    assert c.post("/api/auth/login", json={"email": email, "password": PASSWORD}).status_code == 200
    return c


async def run_once(athena: Athena) -> None:
    await athena.brain.run("Say hello", ctx=ToolContext(origin="proactive"))


async def test_healthz_says_the_team_model_is_down_while_its_runs_fail_and_up_once_one_works(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch)
    public = TestClient(create_app(athena, run_loop=False))
    assert public.get("/healthz").json()["model_available"] is True
    athena.brain.provider._client = SignedOutClient()
    with pytest.raises(BrainUnavailable):
        await run_once(athena)
    assert athena.brain.available  # configured and present: the old check alone said all was well
    health = public.get("/healthz").json()
    assert health["ok"] is True and health["model"] == athena.brain.describe()  # the keys release.sh reads stay
    assert health["model_available"] is False and health["model_reason"] == "the team model isn't signed in"
    assert health["model_down_since"] and "claude auth login" not in public.get("/healthz").text  # fixed words only
    since = health["model_down_since"]
    with pytest.raises(BrainUnavailable):
        await run_once(athena)
    assert public.get("/healthz").json()["model_down_since"] == since  # the outage keeps its start
    athena.brain.provider._client = FakeClient([response(text_block("Hello"))])
    await run_once(athena)
    health = public.get("/healthz").json()
    assert health["model_available"] is True and health["model_reason"] is None and health["model_down_since"] is None


async def test_overview_and_inbox_warn_while_the_team_model_cant_run(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch)
    alex = signed_in(athena)
    assert "Supervisor only" not in alex.get("/").text
    athena.brain.provider._client = SignedOutClient()
    with pytest.raises(BrainUnavailable):
        await run_once(athena)
    for path in ("/", "/inbox"):
        html = alex.get(path).text
        assert "Supervisor only" in html and "the team model isn&#39;t signed in" in html, path
    stats = alex.get("/api/inbox").json()
    assert stats["model_available"] is False


async def test_in_owner_mode_the_callout_says_drafts_still_run_on_owners_ai(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, owner_mode=True)
    athena.brain.provider._client = SignedOutClient()
    with pytest.raises(BrainUnavailable):
        await run_once(athena)
    html = signed_in(athena).get("/").text
    assert "The team&#39;s AI is down" in html and "each owner&#39;s own AI" in html and "Supervisor only" not in html


async def test_healthz_counts_owners_ai_without_naming_anyone_and_health_names_them(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, owner_mode=True, features={"setup_ui": True})  # setup_ui: Settings → Health
    public = TestClient(create_app(athena, run_loop=False))
    text = public.get("/healthz").text
    counts = public.get("/healthz").json()["owner_ai"]
    assert counts["ready"] == 0 and counts["not_connected"] == sum(counts.values()) >= 2  # nobody connected their own AI
    assert "Sam" not in text and "sam@example.com" not in text and "alex" not in text.lower()
    page = signed_in(athena).get("/settings/health").text
    assert "Sam Rivera&#39;s own AI" in page and "No own AI connected" in page
    assert signed_in(athena, "sam@example.com").get("/settings/health").status_code in (302, 303, 403)  # operators only


@pytest.fixture
def signed_out_cli(tmp_path):
    """A `claude` that answers every run as a lapsed sign-in does."""
    script = tmp_path / "bin" / "claude"
    script.parent.mkdir()
    script.write_text("#!/bin/sh\ncat >/dev/null\necho 'Invalid API key · Please run /login' >&2\nexit 1\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


async def test_a_claim_check_on_a_signed_out_team_cli_says_not_signed_in(tmp_path, monkeypatch, signed_out_cli):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "team-claude-token")  # Linux looks for a sign-in before running
    athena = build(tmp_path, monkeypatch, features={"draft_verification": True},
                   models=[ModelChoice(id="checker", provider="claude-code", cli_path=str(signed_out_cli))],  # type: ignore[arg-type]
                   verification=VerificationConfig(model="checker"))
    case_id = (await athena.ingest(message_event())).case_id
    d = athena.dispatcher.create_draft(kind="reply", body="Hi, clear the cache and it works.", case_id=case_id,
                                       internal_summary="Stale cache.", evidence=["kb_1: clearing the cache fixes it"],
                                       confidence=0.9)
    await athena.dispatcher.submit(d)
    found = athena.dispatcher.get(d.id)
    assert found.meta["verification"]["reason"] == "not_signed_in"
    assert view(found)["reason"] == "the team model isn't signed in"
    with athena.db.session() as s:
        row = s.scalars(select(AuditEvent).where(AuditEvent.action == "draft.not_verified")).one()
    assert row.detail["reason"] == "not_signed_in"



def test_outage_start_shows_during_the_providers_cool_down_too(tmp_path, monkeypatch):
    """After a failed run the provider marks itself unavailable for a while; the outage's start must not blink to null."""
    from athena import model_health
    athena = build(tmp_path, monkeypatch)
    model = athena.brain.describe()
    model_health.note_run(athena.db, model, SIGNED_OUT)
    athena.brain.provider.mark_unavailable(SIGNED_OUT)
    state = model_health.team_model(athena)
    assert state["available"] is False and state["since"]


def test_an_old_failure_nobody_repeated_stops_counting(tmp_path, monkeypatch):
    """Fixed while nothing ran on the team model (owner_ai mode, a restart): health doesn't stay red for good."""
    from datetime import timedelta

    from athena import model_health
    from athena.db import now
    athena = build(tmp_path, monkeypatch)
    model = athena.brain.describe()
    old = (now() - timedelta(hours=2)).isoformat() + "Z"
    athena.db.kv_set(model_health.NS, model_health.RUNS_KEY, {model: {"since": old, "last": old, "reason": SIGNED_OUT}})
    assert model_health.team_model(athena)["available"] is True
    model_health.note_run(athena.db, model, SIGNED_OUT)  # it fails again: the outage keeps its first start
    state = model_health.team_model(athena)
    assert state["available"] is False and state["since"] == old


def test_overview_status_agrees_with_the_health_check(tmp_path, monkeypatch):
    from athena import model_health, overview
    athena = build(tmp_path, monkeypatch)
    model_health.note_run(athena.db, athena.brain.describe(), SIGNED_OUT)
    assert model_health.team_model(athena)["available"] is False
    src = overview.__file__
    assert "brain.available" not in open(src).read()
