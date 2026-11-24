"""Several models: `models:` in athena.yaml, the ACP model menu, and carrying a conversation across a switch."""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, select, text

from athena.ai_connections import set_allowed
from athena.config import Config
from athena.db import AgentRun, Database
from athena.providers import make_provider
from athena.runtime import Athena
from test_acp import _start

from conftest import FakeClient, make_config, response, text_block


def test_choices_fill_in_from_the_default_model():
    cfg = Config.model_validate({
        "model": {"provider": "openrouter", "name": "anthropic/claude-sonnet-5.5", "label": "Sonnet", "effort": "medium"},
        "models": [
            {"id": "luna", "name": "openai/gpt-6-luna"},
            {"id": "opus-account", "provider": "claude-code", "name": "claude-opus-5-5", "label": "Opus (my account)"},
            {"id": "account-default", "provider": "claude-code"},
        ],
    })
    default, luna, opus, account = cfg.model_choices()
    assert (default.id, default.label) == ("default", "Sonnet")
    assert (luna.provider, luna.name, luna.effort, luna.label) == ("openrouter", "openai/gpt-6-luna", "medium", None)
    assert (opus.provider, opus.name, opus.label) == ("claude-code", "claude-opus-5-5", "Opus (my account)")
    assert account.name is None  # another provider never inherits the default's model id


def test_model_ids_are_unique_and_well_formed():
    with pytest.raises(ValidationError, match="used twice"):
        Config.model_validate({"models": [{"id": "default"}]})
    with pytest.raises(ValidationError):
        Config.model_validate({"models": [{"id": "has spaces"}]})
    with pytest.raises(ValidationError):
        Config.model_validate({"models": [{"id": "x", "temperature": 2}]})  # unknown fields are typos


def test_menu_lists_every_model_with_its_state(tmp_path):
    cfg = make_config(tmp_path, models=Config.model_validate({"models": [
        {"id": "luna", "label": "GPT-6 Luna", "provider": "openrouter", "name": "openai/gpt-6-luna"},
        {"id": "opus-account", "label": "Opus (my account)", "provider": "claude-code", "name": "claude-opus-5-5",
         "cli_path": "/nonexistent/claude"},
    ]}).models)
    athena = Athena(cfg, client=FakeClient([]))
    menu = {m["id"]: m for m in athena.brain.menu()}
    assert list(menu) == ["default", "luna", "opus-account"]
    assert menu["default"]["default"] and menu["default"]["available"]
    assert not menu["luna"]["available"] and "OPENROUTER_API_KEY" in menu["luna"]["reason"]
    # Claude Code and Codex run Athena's tools through the run bridge, with the chat's cards (plan 032)
    assert not menu["opus-account"]["available"] and menu["opus-account"]["approvals_in_chat"]
    with pytest.raises(KeyError, match="unknown model"):
        athena.brain.provider_for("nope")


def _two_models(tmp_path, first: list, second: list) -> Athena:
    cfg = make_config(tmp_path, models=Config.model_validate(
        {"models": [{"id": "sonnet", "label": "Sonnet", "name": "claude-sonnet-5-5"}]}).models)
    athena = Athena(cfg, client=FakeClient(first))
    sonnet_cfg = cfg.model_copy(update={"model": athena.brain.choices["sonnet"]})
    athena.brain._providers["sonnet"] = make_provider(sonnet_cfg, athena.toolbox, athena.brain.system_prompt,
                                                     client=FakeClient(second))
    return athena


async def test_acp_model_menu_switches_and_carries_the_conversation(tmp_path):
    athena = _two_models(tmp_path, [response(text_block("Refunds take 5 days."))],
                         [response(text_block("Sonnet here; you asked about refunds."))])
    second_client = athena.brain._providers["sonnet"].client
    set_allowed(athena.db, [], by="test", org_id="test")  # no personal AI (round 4): only the team's models
    pipe, task, _, sid = await _start(athena)

    new = next(m for m in pipe.out if "result" in m and "sessionId" in m["result"])
    menu = new["result"]["configOptions"][0]
    assert (menu["id"], menu["category"], menu["currentValue"]) == ("model", "model", "default")
    assert [o["value"] for o in menu["options"]] == ["default", "sonnet"]  # one provider: a flat list

    rid = pipe.send("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "How long do refunds take?"}]})
    await pipe.wait_for(lambda m: m.get("id") == rid)

    rid = pipe.send("session/set_config_option", {"sessionId": sid, "configId": "model", "value": "sonnet"})
    switched = await pipe.wait_for(lambda m: m.get("id") == rid)
    assert switched["result"]["configOptions"][0]["currentValue"] == "sonnet"

    rid = pipe.send("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "Who are you?"}]})
    await pipe.wait_for(lambda m: m.get("id") == rid)
    first_user = second_client.requests[0]["messages"][0]["content"]
    first_user = first_user if isinstance(first_user, str) else " ".join(b.get("text", "") for b in first_user)
    assert "<earlier_conversation>" in first_user
    assert "How long do refunds take?" in first_user and "Refunds take 5 days." in first_user
    assert first_user.rstrip().endswith("Who are you?")

    with athena.db.session() as s:
        models = [r.model for r in s.scalars(select(AgentRun).order_by(AgentRun.started_at))]
    assert models == ["anthropic · claude-opus-5-5", "anthropic · claude-sonnet-5-5"]

    rid = pipe.send("session/set_config_option", {"sessionId": sid, "configId": "model", "value": "gpt-9"})
    err = await pipe.wait_for(lambda m: m.get("id") == rid)
    assert "unknown model" in err["error"]["message"]
    task.cancel()


async def test_acp_groups_models_by_provider(tmp_path):
    cfg = make_config(tmp_path, models=Config.model_validate({"models": [
        {"id": "luna", "label": "GPT-6 Luna", "provider": "openrouter", "name": "openai/gpt-6-luna"},
        {"id": "opus-account", "label": "Opus (my account)", "provider": "claude-code", "name": "claude-opus-5-5"},
    ]}).models)
    pipe, task, _, _ = await _start(Athena(cfg, client=FakeClient([])))
    new = next(m for m in pipe.out if "result" in m and "sessionId" in m["result"])
    groups = new["result"]["configOptions"][0]["options"]
    # An editor's session (no person): the team's models only. A person's own AI is only ever in their own chat.
    assert [g["group"] for g in groups] == ["Anthropic API", "OpenRouter", "Claude account"]
    luna = groups[1]["options"][0]
    assert luna["value"] == "luna" and "unavailable" in luna["description"]
    task.cancel()


def test_old_database_gains_the_model_column(tmp_path):
    url = f"sqlite:///{tmp_path / 'old.db'}"
    with create_engine(url).begin() as conn:  # agent_runs as it shipped, before `model`
        conn.execute(text("CREATE TABLE agent_runs (id VARCHAR(40) PRIMARY KEY, case_id VARCHAR(40), incident_id VARCHAR(40), "
                          "origin VARCHAR(32), task TEXT, started_at DATETIME, finished_at DATETIME, stop_reason VARCHAR(32), "
                          "input_tokens INTEGER, output_tokens INTEGER, tool_calls INTEGER, error TEXT)"))
        conn.execute(text("INSERT INTO agent_runs (id, origin, task, input_tokens, output_tokens, tool_calls, error) "
                          "VALUES ('run_old', 'proactive', 't', 1, 2, 0, '')"))
    db = Database(url)
    db.create_all()
    db.create_all()  # idempotent
    with db.session() as s:
        assert s.get(AgentRun, "run_old").model == ""


def test_claude_account_needs_a_sign_in_on_linux(tmp_path, monkeypatch):
    from athena.providers.cli import ClaudeCodeProvider

    fake = tmp_path / "claude"
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o755)
    cfg = make_config(tmp_path)
    cfg.model = cfg.model.model_copy(update={"provider": "claude-code", "cli_path": str(fake)})
    monkeypatch.setattr("athena.providers.cli.sys.platform", "linux")
    for k in ClaudeCodeProvider.LOGIN_ENV:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-home"))
    p = ClaudeCodeProvider(cfg, Athena(make_config(tmp_path), client=FakeClient([])).toolbox, "sys")
    assert not p.available and "claude setup-token" in p.unavailable_reason
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "")  # an empty line in .env is not a sign-in
    assert not p.available
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-test")
    assert p.available
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN")
    (tmp_path / "claude-home").mkdir()
    (tmp_path / "claude-home" / ".credentials.json").write_text("{}")
    assert p.available
