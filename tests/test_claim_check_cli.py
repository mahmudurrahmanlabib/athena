"""The claim check on the team's Claude Code or Codex, or on the case owner's own AI, with its own model and effort
(plan 042, issue #74). The CLIs are faked (tests/fixtures/fake_checker_cli.py): no network, no real sign-in."""

from __future__ import annotations

import json
import stat
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena import ai_connections as ai
from athena import verification
from athena.config import ModelChoice, ModelConfig, VerificationConfig
from athena.db import AgentRun, AuditEvent, Case, Draft
from athena.identity import CLI
from athena.profile import ProfileError, get_profile, update_profile
from athena.runtime import Athena
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event, response, text_block

FAKE = Path(__file__).parent / "fixtures" / "fake_checker_cli.py"
FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PASSWORD = "correct horse battery staple"
SAM_KEY = "sk-sam-" + "s" * 30
KIM_KEY = "sk-kim-" + "k" * 30
EVIDENCE = ["kb_0123456789ab: Clearing the quiz cache under Settings → Quizzes fixes stale quizzes after 2.3."]
BODY = "Hi Priya, clear the quiz cache under Settings → Quizzes and the quiz shows this week's questions."


@pytest.fixture
def clis(tmp_path, monkeypatch):
    """Fake `claude` and `codex`: the team's (cli_path) and people's own (ATHENA_*_CLI) are the same scripts."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log, ai_log, mode = tmp_path / "check-log.jsonl", tmp_path / "ai-log.jsonl", tmp_path / "check-mode"
    for name in ("claude", "codex"):
        script = bin_dir / name
        # Everything the fake needs is in the script: a person's run gets only a few of the server's variables.
        script.write_text(f"#!/bin/sh\nFAKE_AI_FLAVOR={name} FAKE_AI_LOG='{ai_log}' FAKE_CHECK_LOG='{log}' "
                          f"FAKE_CHECK_MODE='{mode}' exec {sys.executable} {FAKE} \"$@\"\n")
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("ATHENA_CLAUDE_CLI", str(bin_dir / "claude"))
    monkeypatch.setenv("ATHENA_CODEX_CLI", str(bin_dir / "codex"))
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "team-claude-token")  # the team's Claude Code sign-in (Linux checks it)
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)

    def calls(flavor: str | None = None) -> list[dict[str, Any]]:
        rows = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return [r for r in rows if flavor is None or r["flavor"] == flavor]

    return SimpleNamespace(calls=calls, bin=bin_dir, set_mode=mode.write_text)


def team_checker(clis: Any, provider: str, name: str | None = None) -> ModelChoice:
    binary = "claude" if provider == "claude-code" else "codex"
    return ModelChoice(id="checker", provider=provider, name=name, cli_path=str(clis.bin / binary))  # type: ignore[arg-type]


def build(tmp_path, *, on: bool = True, accounts: bool = False, models: list[ModelChoice] | None = None,
          **verification_fields: Any) -> Athena:
    """A team model (the fake API client) writes drafts. With `accounts`: Sam and Kim (Engineers) and Alex (Admin)."""
    cfg = make_config(tmp_path, features={"draft_verification": on, "accounts": accounts}, models=models or [],
                      verification=VerificationConfig(**verification_fields))
    athena = Athena(cfg, client=FakeClient([]))
    athena.verifier.client = FakeClient([])  # an API checker would answer from here: no test below expects one
    if accounts:
        athena.accounts.hasher = FAST  # type: ignore[union-attr]
        for email, role, name in (("alex@example.com", "admin", "Alex Admin"), ("sam@example.com", "engineer", "Sam Rivera"),
                                  ("kim@example.com", "engineer", "Kim Lee")):
            user, temp = athena.accounts.create(email=email, role=role, name=name, by=CLI)  # type: ignore[union-attr]
            athena.accounts.change_password(user.id, temp, PASSWORD)  # type: ignore[union-attr]
    return athena


async def new_case(athena: Athena, n: int = 1, *, owner: str | None = None) -> str:
    case_id = (await athena.ingest(message_event(f"The quiz shows last week's questions ({n}).", thread=f"t{n}", key=f"m{n}"))).case_id
    with athena.db.session() as s:
        s.get(Case, case_id).assignee = owner
    return case_id


async def draft(athena: Athena, case_id: str) -> Draft:
    d = athena.dispatcher.create_draft(kind="reply", body=BODY, case_id=case_id, internal_summary="Stale cache after 2.3.",
                                       evidence=EVIDENCE, confidence=0.9)
    await athena.dispatcher.submit(d)
    found = athena.dispatcher.get(d.id)
    assert found is not None
    return found


def checks(athena: Athena) -> list[AgentRun]:
    with athena.db.session() as s:
        return list(s.scalars(select(AgentRun).where(AgentRun.origin == "verify")))


def check_count(athena: Athena, who: str) -> int:
    return ai.background_runs_today(athena, who, counter=ai.CHECK_RUNS_NS)


def flag(argv: list[str], name: str) -> str | None:
    return argv[argv.index(name) + 1] if name in argv else None


# ----- done when 1: the team's Claude Code or Codex checks, with no tools and no Athena tools --------------------------


async def test_the_teams_claude_code_checks_a_draft_with_no_tools_and_no_athena_mcp_server(tmp_path, clis):
    athena = build(tmp_path, models=[team_checker(clis, "claude-code", "sonnet")], model="checker", effort="low")
    d = await draft(athena, await new_case(athena))
    found = d.meta["verification"]
    assert found["status"] == "verified" and found["counts"]["supported"] == 1
    [call] = clis.calls("claude")
    argv = call["argv"]
    assert flag(argv, "--tools") == "" and "--strict-mcp-config" in argv  # built-in tools off, no MCP server loaded
    assert "--mcp-config" not in argv and "--allowedTools" not in argv and "mcp__athena" not in " ".join(argv)
    assert flag(argv, "--model") == "sonnet" and flag(argv, "--effort") == "low"  # done when 4
    assert flag(argv, "--system-prompt").startswith("You check a customer support reply")
    assert call["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "team-claude-token"  # the team's sign-in
    [run] = checks(athena)
    assert run.tool_calls == 0 and run.error == "" and run.model == "claude-code · sonnet · effort low"
    assert (found["agent"], found["agent_model"], found["effort"], found["account"]) == ("claude-code", "sonnet", "low", "team")
    view = verification.view(d)
    assert view["by"] == "Claude Code · sonnet · effort low · the team's account" and view["same_as_writer"] is False


async def test_the_teams_codex_checks_a_draft_with_no_tools_and_no_athena_mcp_server(tmp_path, clis):
    athena = build(tmp_path, models=[team_checker(clis, "codex", "gpt-5.5")], model="checker", effort="xhigh")
    d = await draft(athena, await new_case(athena))
    assert d.meta["verification"]["status"] == "verified"
    [call] = clis.calls("codex")
    argv, joined = call["argv"], " ".join(call["argv"])
    assert "mcp_servers" not in joined  # Athena's MCP server isn't attached, and --ignore-user-config loads no other
    assert "--ignore-user-config" in argv and flag(argv, "--sandbox") == "read-only"
    disabled = {argv[i + 1] for i, a in enumerate(argv) if a == "--disable"}
    assert {"shell_tool", "unified_exec", "view_image", "apps", "plugins", "multi_agent", "image_generation", "browser_use",
            "computer_use"} <= disabled and "--search" not in argv
    assert flag(argv, "-m") == "gpt-5.5" and 'model_reasoning_effort="xhigh"' in argv  # done when 4
    assert "athena` MCP tools" not in call["prompt"] and "You check a customer support reply" in call["prompt"]
    [run] = checks(athena)
    assert run.tool_calls == 0 and run.model == "codex · gpt-5.5 · effort xhigh"


async def test_a_cli_checker_with_no_effort_set_passes_none(tmp_path, clis):
    athena = build(tmp_path, models=[team_checker(clis, "claude-code")], model="checker")
    await draft(athena, await new_case(athena))
    [call] = clis.calls("claude")
    assert "--effort" not in call["argv"] and "--model" not in call["argv"]


# ----- done when 5: a tool call by a CLI checker ends the check as "not verified" -------------------------------------


@pytest.mark.parametrize("provider", ["claude-code", "codex"])
async def test_a_tool_call_by_a_cli_checker_ends_the_check_as_not_verified(tmp_path, clis, provider):
    clis.set_mode("tool")
    athena = build(tmp_path, models=[team_checker(clis, provider)], model="checker")
    d = await draft(athena, await new_case(athena))
    found = d.meta["verification"]
    assert found["status"] == "not_verified" and found["reason"] == "tool"
    assert verification.view(d)["reason"] == "the checker tried to use a tool"
    assert d.status == "pending" and d.confidence == 0.9  # never held back, never rejected
    [run] = checks(athena)
    assert run.tool_calls == 1 and run.stop_reason == "error" and "tried to use a tool" in run.error


# ----- done when 2 and 3: each owner's own AI ------------------------------------------------------------------------


async def test_a_check_runs_on_the_owners_codex_with_their_sign_in_and_never_another_persons(tmp_path, clis):
    athena = build(tmp_path, accounts=True, checker="owner_ai")
    await ai.connect_codex_api_key(athena, "sam", SAM_KEY)
    await ai.connect_codex_api_key(athena, "kim", KIM_KEY)
    update_profile(athena.db, "sam", by="sam", check_model="gpt-5.5-mini", check_effort="medium")
    sams = await draft(athena, await new_case(athena, 1, owner="sam"))
    found = sams.meta["verification"]
    assert found["status"] == "verified" and found["account"] == "sam" and found["agent"] == "codex"
    [call] = clis.calls("codex")
    assert call["env"]["CODEX_HOME"] == str(tmp_path / "ai" / "sam" / "codex")  # Sam's own sign-in, nobody else's
    assert flag(call["argv"], "-m") == "gpt-5.5-mini" and 'model_reasoning_effort="medium"' in call["argv"]
    assert "mcp_servers" not in " ".join(call["argv"])
    assert check_count(athena, "sam") == 1 and check_count(athena, "kim") == 0
    assert ai.background_runs_today(athena, "sam") == 0  # checks are counted apart from background drafts
    [run] = checks(athena)
    assert run.model == "personal:codex · gpt-5.5-mini · effort medium · for sam" and run.tool_calls == 0
    assert verification.view(sams)["by"] == "Codex · gpt-5.5-mini · effort medium · Sam Rivera's account"

    kims = await draft(athena, await new_case(athena, 2, owner="kim"))
    assert kims.meta["verification"]["account"] == "kim"
    homes = [c["env"]["CODEX_HOME"] for c in clis.calls("codex")]
    assert homes == [str(tmp_path / "ai" / "sam" / "codex"), str(tmp_path / "ai" / "kim" / "codex")]
    assert "-m" not in clis.calls("codex")[1]["argv"]  # Kim chose nothing: her AI's own model and effort
    assert check_count(athena, "sam") == 1 and check_count(athena, "kim") == 1
    with athena.db.session() as s:
        audit = s.scalars(select(AuditEvent).where(AuditEvent.action == "draft.verified")).all()
    assert [a.detail["account"] for a in audit] == ["sam", "kim"]
    assert not any(SAM_KEY in json.dumps(a.detail) or KIM_KEY in json.dumps(a.detail) for a in audit)


async def test_a_case_nobody_owns_is_never_checked_on_a_persons_ai(tmp_path, clis):
    athena = build(tmp_path, accounts=True, checker="owner_ai")
    await ai.connect_codex_api_key(athena, "sam", SAM_KEY)
    d = await draft(athena, await new_case(athena))
    assert d.meta["verification"]["status"] == "not_verified" and d.meta["verification"]["reason"] == "no_owner"
    assert clis.calls() == [] and checks(athena) == [] and check_count(athena, "sam") == 0


async def test_an_owner_with_no_ai_connected_gets_not_verified_in_words(tmp_path, clis):
    athena = build(tmp_path, accounts=True, checker="owner_ai")
    await ai.connect_codex_api_key(athena, "kim", KIM_KEY)  # Kim has hers; Sam, the owner, has none
    d = await draft(athena, await new_case(athena, owner="sam"))
    assert d.meta["verification"]["reason"] == "owner_has_no_ai"
    assert verification.view(d)["reason"] == "the owner hasn't connected their own AI (Claude Code, Codex or Antigravity)"
    assert clis.calls() == [] and check_count(athena, "kim") == 0


@pytest.mark.parametrize("why", ["owner_paused", "over_cap", "owner_switched_off"])
async def test_a_paused_switched_off_or_capped_owner_gets_not_verified_without_a_team_checker(tmp_path, clis, why):
    athena = build(tmp_path, accounts=True, checker="owner_ai")
    await ai.connect_codex_api_key(athena, "sam", SAM_KEY)
    if why == "owner_paused":
        ai.pause_background(athena, "sam", "codex", "Codex is signed out.")
    elif why == "over_cap":
        update_profile(athena.db, "sam", by="sam", background_daily_cap=2)
        athena.db.kv_set(ai.CHECK_RUNS_NS, f"sam:{ai.local_day(athena, 'sam')}", 2)
    else:
        update_profile(athena.db, "sam", by="sam", background_ai=False)
    d = await draft(athena, await new_case(athena, owner="sam"))
    assert d.meta["verification"]["status"] == "not_verified" and d.meta["verification"]["reason"] == why
    assert d.status == "pending" and verification.view(d)["reason"]
    assert clis.calls() == [] and checks(athena) == []  # nothing ran on Sam's account, and no team model stood in


@pytest.mark.parametrize("why", ["owner_paused", "over_cap"])
async def test_a_paused_or_capped_owner_gets_the_team_checker_when_one_is_set(tmp_path, clis, why):
    athena = build(tmp_path, accounts=True, checker="owner_ai", models=[team_checker(clis, "claude-code")], model="checker")
    await ai.connect_codex_api_key(athena, "sam", SAM_KEY)
    if why == "owner_paused":
        ai.pause_background(athena, "sam", "codex", "Codex is signed out.")
    else:
        update_profile(athena.db, "sam", by="sam", background_daily_cap=0)
    d = await draft(athena, await new_case(athena, owner="sam"))
    found = d.meta["verification"]
    assert found["status"] == "verified" and found["account"] == "team" and found["fallback"] == why
    assert clis.calls("codex") == [] and len(clis.calls("claude")) == 1  # the team's Claude Code, not Sam's Codex
    assert clis.calls("claude")[0]["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "team-claude-token"
    assert check_count(athena, "sam") == 0
    assert verification.view(d)["fallback"]


async def test_the_daily_cap_stops_checks_on_the_owners_ai(tmp_path, clis):
    athena = build(tmp_path, accounts=True, checker="owner_ai")
    await ai.connect_codex_api_key(athena, "sam", SAM_KEY)
    update_profile(athena.db, "sam", by="sam", background_daily_cap=1)
    first = await draft(athena, await new_case(athena, 1, owner="sam"))
    second = await draft(athena, await new_case(athena, 2, owner="sam"))
    assert first.meta["verification"]["status"] == "verified"
    assert second.meta["verification"]["reason"] == "over_cap"
    assert len(clis.calls("codex")) == 1 and check_count(athena, "sam") == 1


# ----- the writer and the checker ---------------------------------------------------------------------------------


def wrote(athena: Athena, case_id: str, model: str) -> None:
    with athena.db.session() as s:
        s.add(AgentRun(case_id=case_id, origin="proactive", task="work the case", model=model))


async def test_the_card_says_when_the_checker_is_the_model_that_wrote_the_draft(tmp_path, clis):
    athena = build(tmp_path, models=[team_checker(clis, "claude-code")], model="checker")
    case_id = await new_case(athena)
    wrote(athena, case_id, athena.verifier.team().key)
    d = await draft(athena, case_id)
    assert d.meta["verification"]["status"] == "verified" and d.meta["verification"]["same_as_writer"] is True
    assert verification.view(d)["same_as_writer"] is True
    assert "The model that wrote it also checked it." in verification.card_line(d)


async def test_not_the_writer_refuses_a_check_by_the_model_that_wrote_the_draft(tmp_path, clis):
    athena = build(tmp_path, models=[team_checker(clis, "claude-code")], model="checker", not_the_writer=True)
    case_id = await new_case(athena)
    wrote(athena, case_id, athena.verifier.team().key)
    d = await draft(athena, case_id)
    assert d.meta["verification"]["reason"] == "same_model" and clis.calls() == []
    assert verification.view(d)["reason"] == "the checker would be the model that wrote it"
    other = await new_case(athena, 2)
    wrote(athena, other, "anthropic · claude-sonnet-5-5")
    assert (await draft(athena, other)).meta["verification"]["status"] == "verified"


async def test_not_the_writer_sends_the_owners_own_writer_to_the_team_checker(tmp_path, clis):
    athena = build(tmp_path, accounts=True, checker="owner_ai", models=[team_checker(clis, "claude-code")], model="checker",
                   not_the_writer=True)
    await ai.connect_codex_api_key(athena, "sam", SAM_KEY)
    case_id = await new_case(athena, owner="sam")
    wrote(athena, case_id, "personal:codex")  # Sam's Codex wrote it
    d = await draft(athena, case_id)
    found = d.meta["verification"]
    assert found["status"] == "verified" and found["account"] == "team" and found["fallback"] == "same_model"
    assert clis.calls("codex") == [] and check_count(athena, "sam") == 0


# ----- flag off, and settings unset ----------------------------------------------------------------------------------


async def test_with_the_flag_off_no_cli_or_persons_ai_is_asked(tmp_path, clis):
    athena = build(tmp_path, on=False, accounts=True, checker="owner_ai", models=[team_checker(clis, "codex")], model="checker")
    await ai.connect_codex_api_key(athena, "sam", SAM_KEY)
    d = await draft(athena, await new_case(athena, owner="sam"))
    assert "verification" not in (d.meta or {}) and clis.calls() == [] and checks(athena) == []
    assert check_count(athena, "sam") == 0


async def test_the_main_model_on_a_cli_never_checks_unless_it_is_chosen(tmp_path, clis):
    cfg = make_config(tmp_path, features={"draft_verification": True},
                      model=ModelConfig(provider="claude-code", cli_path=str(clis.bin / "claude")))
    athena = Athena(cfg)
    d = await draft(athena, await new_case(athena))
    assert d.meta["verification"]["reason"] == "checker_not_set" and clis.calls() == [] and checks(athena) == []


async def test_new_settings_unset_store_what_a_check_stored_before(tmp_path):
    athena = build(tmp_path)
    athena.verifier.client = FakeClient([response(text_block(json.dumps({"claims": []})))])
    d = await draft(athena, await new_case(athena))
    assert set(d.meta["verification"]) == {"revision", "at", "model", "status", "counts", "claims", "truncated"}
    [run] = checks(athena)
    assert " · effort" not in run.model


# ----- a person's own model and effort --------------------------------------------------------------------------------


async def test_a_person_sets_their_own_check_model_and_effort_only(tmp_path, clis):
    athena = build(tmp_path, accounts=True, checker="owner_ai")
    with pytest.raises(ProfileError, match="model for claim checks"):
        update_profile(athena.db, "sam", by="sam", check_model="--dangerously-bypass")
    with pytest.raises(ProfileError, match="effort for claim checks"):
        update_profile(athena.db, "sam", by="sam", check_effort="huge")
    client = TestClient(create_app(athena, run_loop=False))
    with client:
        r = client.post("/api/auth/login", json={"email": "sam@example.com", "password": PASSWORD})
        assert r.status_code == 200, r.text
        r = client.post("/api/me/ai/check", json={"model": "gpt-5.5", "effort": "high"})
        assert r.status_code == 200, r.text
        assert r.json()["background"]["check_model"] == "gpt-5.5" and r.json()["background"]["check_effort"] == "high"
        assert client.post("/api/me/ai/check", json={"effort": "huge"}).status_code in (400, 422)
        page = client.get("/account/ai")
        assert page.status_code == 200 and "Claim checks on your AI" in page.text
    assert get_profile(athena.db, "sam").check_model == "gpt-5.5"
    assert get_profile(athena.db, "kim").check_model == ""  # only the signed-in person's own
