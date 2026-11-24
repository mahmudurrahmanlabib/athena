from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from athena.config import Config, ConnectorConfig, Reviewer
from athena.db import AgentRun, Draft
from athena.events import InboundEvent
from athena.providers import (
    AnthropicProvider,
    BrainUnavailable,
    make_provider,
)
from athena.providers.base import NullListener, RunRequest, RunResult
from athena.providers.cli import ClaudeCodeProvider, CodexProvider, _toml
from athena.providers.openai_compat import OpenAICompatProvider, OpenRouterProvider
from athena.runtime import Athena
from athena.tooling import ToolContext

FAKE_CLI = Path(__file__).parent / "fixtures" / "fake_cli.py"


def plain_config(tmp_path, **model) -> Config:
    """No fake connector: CLI providers start Athena's MCP server in a separate process."""
    cfg = Config(organization_id="test", data_dir=str(tmp_path / "data"),
                 reviewers=[Reviewer(id="agent", max_level=3, token="t")], proactive={"daily_briefing_hour": None})
    for k, v in model.items():
        setattr(cfg.model, k, v)
    return cfg


async def new_case(athena: Athena) -> str:
    r = await athena.ingest(InboundEvent(event_type="case.message.received", source="desk", idempotency_key="m1",
                                         payload={"thread_ref": "t1", "subject": "Checkout broken", "body": "500 on checkout",
                                                  "customer": {"email": "sam@example.com"}}))
    return r.case_id


def test_provider_selection(tmp_path):
    a = Athena(plain_config(tmp_path))
    assert isinstance(a.brain.provider, AnthropicProvider) and a.brain.describe() == "anthropic · claude-opus-5-5"
    for name, cls in [("openrouter", OpenRouterProvider), ("openai", OpenAICompatProvider),
                      ("claude-code", ClaudeCodeProvider), ("codex", CodexProvider)]:
        cfg = plain_config(tmp_path, provider=name)
        assert isinstance(make_provider(cfg, a.toolbox, "sys"), cls)


# ----- OpenRouter / OpenAI-compatible ---------------------------------------------------


def openai_reply(content=None, tool_calls=None, finish="stop"):
    msg = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return {"choices": [{"message": msg, "finish_reason": "tool_calls" if tool_calls else finish}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 30}}


def mock_transport(replies, seen):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append({"url": str(request.url), "headers": dict(request.headers), "body": json.loads(request.content)})
        return httpx.Response(200, json=replies.pop(0))

    return httpx.MockTransport(handler)


async def test_openrouter_runs_athenas_tool_loop(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")
    athena = Athena(plain_config(tmp_path, provider="openrouter"))
    case_id = await new_case(athena)
    seen: list = []
    replies = [
        openai_reply(tool_calls=[{"id": "c1", "type": "function", "function": {
            "name": "draft_reply", "arguments": json.dumps({"case_id": case_id, "body": "Which plugin changed?", "kind": "info_request"})}}]),
        openai_reply(content="Asked which plugin changed; draft is waiting for approval."),
    ]
    athena.brain.provider._transport = mock_transport(replies, seen)
    result = await athena.work_case(case_id)

    assert result.stop_reason == "end_turn" and result.tool_calls == 1
    assert result.input_tokens == 240 and result.output_tokens == 60
    first = seen[0]
    assert first["url"] == "https://openrouter.ai/api/v1/chat/completions"
    assert first["headers"]["authorization"] == "Bearer or-key" and first["headers"]["x-title"] == "Athena"
    assert first["body"]["model"] == "anthropic/claude-opus-5.5"
    assert first["body"]["reasoning"] == {"effort": "high"}
    assert first["body"]["messages"][0]["role"] == "system"
    assert {t["function"]["name"] for t in first["body"]["tools"]} >= {"draft_reply", "get_case"}
    tool_msg = seen[1]["body"]["messages"][-1]
    assert tool_msg["role"] == "tool" and tool_msg["tool_call_id"] == "c1" and "has NOT been sent" in tool_msg["content"]
    with athena.db.session() as s:
        assert s.scalars(select(Draft).where(Draft.kind == "info_request")).one().status == "pending"


async def test_openrouter_needs_a_key(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    a = Athena(plain_config(tmp_path, provider="openrouter"))
    assert not a.brain.available and "OPENROUTER_API_KEY" in a.brain.provider.unavailable_reason


def test_openai_compatible_local_endpoint_needs_no_key(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    a = Athena(plain_config(tmp_path, provider="openai"))
    assert "model.name is required" in a.brain.provider.unavailable_reason
    a = Athena(plain_config(tmp_path, provider="openai", name="gpt-6.1-sol"))
    assert "OPENAI_API_KEY" in a.brain.provider.unavailable_reason
    a = Athena(plain_config(tmp_path, provider="openai", name="qwen3:32b", base_url="http://localhost:11434/v1"))
    assert a.brain.available


async def test_rejected_key_switches_to_supervisor_only(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "bad")
    athena = Athena(plain_config(tmp_path, provider="openrouter"))
    athena.brain.provider._transport = httpx.MockTransport(lambda r: httpx.Response(401, json={"error": {"message": "No auth"}}))
    with pytest.raises(BrainUnavailable):
        await athena.ask("hi")
    assert not athena.brain.available


async def test_bad_tool_arguments_are_reported_back(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    athena = Athena(plain_config(tmp_path, provider="openrouter"))
    seen: list = []
    replies = [openai_reply(tool_calls=[{"id": "c1", "type": "function", "function": {"name": "list_cases", "arguments": "{oops"}}]),
               openai_reply(content="ok")]
    athena.brain.provider._transport = mock_transport(replies, seen)
    await athena.ask("list cases")
    assert "Invalid JSON arguments" in seen[1]["body"]["messages"][-1]["content"]


# ----- Claude Code / Codex CLIs -------------------------------------------------------------


def fake_cli(tmp_path, flavor, monkeypatch, mode="ok") -> tuple[str, Path]:
    script = tmp_path / f"fake-{flavor}"
    script.write_text(f"#!/bin/sh\nexec {sys.executable} {FAKE_CLI} \"$@\"\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    record = tmp_path / f"{flavor}-record.json"
    monkeypatch.setenv("FAKE_CLI_FLAVOR", flavor)
    monkeypatch.setenv("FAKE_CLI_RECORD", str(record))
    monkeypatch.setenv("FAKE_CLI_MODE", mode)
    # The fake CLI plays its own sign-in state (FAKE_CLI_MODE); this only gets it past Athena's Linux pre-check.
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "fake-token")
    return str(script), record


class Recorder:
    def __init__(self):
        self.events = []

    async def thought(self, text):
        self.events.append(("thought", text))

    async def text(self, text):
        self.events.append(("text", text))

    async def tool_start(self, call_id, tool, name, tool_input):
        self.events.append(("tool_start", name))

    async def tool_end(self, call_id, name, output, is_error):
        self.events.append(("tool_end", name, is_error))


@pytest.mark.parametrize("flavor,provider", [("claude", "claude-code"), ("codex", "codex")])
async def test_cli_provider_uses_athena_tools_over_mcp(tmp_path, monkeypatch, flavor, provider):
    path, record = fake_cli(tmp_path, flavor, monkeypatch)
    athena = Athena(plain_config(tmp_path, provider=provider, cli_path=path, timeout_seconds=120))
    case_id = await new_case(athena)
    monkeypatch.setenv("FAKE_CASE_ID", case_id)
    rec = Recorder()

    result = await athena.work_case(case_id, listener=rec)

    assert result.stop_reason == "end_turn"
    assert result.text.startswith("Drafted an info request") and result.tool_calls == 1
    assert ("tool_start", "draft_reply") in rec.events and ("tool_end", "draft_reply", False) in rec.events
    with athena.db.session() as s:  # written by the MCP server process, gated like any other call
        draft = s.scalars(select(Draft).where(Draft.kind == "info_request")).one()
        assert draft.status == "pending" and draft.case_id == case_id
        run = s.scalars(select(AgentRun)).one()
        assert run.case_id == case_id and run.output_tokens > 0
    argv = json.loads(record.read_text())["argv"]
    if flavor == "claude":
        assert argv[argv.index("--tools") + 1] == "" and "--strict-mcp-config" in argv
        assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
        assert argv[argv.index("--allowedTools") + 1] == "mcp__athena"
    else:
        assert argv[argv.index("--sandbox") + 1] == "read-only" and "--ignore-user-config" in argv
        assert 'approval_policy="never"' in argv
    recorded = json.loads(record.read_text())
    assert recorded["cwd_files"] == []  # the CLI's working dir holds nothing it could read
    assert not Path(recorded["cwd"]).exists()  # and is cleaned up
    assert not any("sqlite://" in a or "token" in a.lower() for a in argv)  # no secrets on the command line


@pytest.mark.parametrize("flavor,provider", [("claude", "claude-code"), ("codex", "codex")])
async def test_cli_provider_not_signed_in(tmp_path, monkeypatch, flavor, provider):
    path, _ = fake_cli(tmp_path, flavor, monkeypatch, mode="logged_out")
    athena = Athena(plain_config(tmp_path, provider=provider, cli_path=path))
    with pytest.raises(BrainUnavailable, match="not signed in"):
        await athena.ask("hello")
    assert not athena.brain.available


def test_cli_missing_binary(tmp_path):
    a = Athena(plain_config(tmp_path, provider="claude-code", cli_path="/nonexistent/claude"))
    assert "not found" in a.brain.provider.unavailable_reason


def test_cli_providers_do_not_take_acp_permission(tmp_path):
    a = Athena(plain_config(tmp_path, provider="codex"))
    assert a.brain.supports_permission is False


def test_toml_values_round_trip():
    import tomllib

    env = {"ATHENA_CONFIG": "/tmp/a b/athena-config.json", "ATHENA_ACTOR": 'athena "codex"'}
    assert tomllib.loads(f"v = {_toml(env)}")["v"] == env
    assert tomllib.loads(f"v = {_toml(['-m', 'athena'])}")["v"] == ["-m", "athena"]


async def test_mcp_serve_exposes_gated_tools(tmp_path):
    from athena.config import McpServerConfig
    from athena.connectors.mcp import McpHub
    from athena.tooling import ToolContext

    cfg = plain_config(tmp_path)
    athena = Athena(cfg)
    case_id = await new_case(athena)
    cfg_file = tmp_path / "athena.json"
    cfg_file.write_text(cfg.model_dump_json())
    hub = McpHub()
    tools = await hub.start([McpServerConfig(
        name="athena", command=sys.executable, args=["-m", "athena", "mcp-serve"],
        env={"ATHENA_CONFIG": str(cfg_file), "ATHENA_DATABASE_URL": cfg.db_url, "ATHENA_CASE_ID": case_id,
             "PATH": os.environ.get("PATH", "")})])
    try:
        by_name = {t.name.removeprefix("mcp__athena__"): t for t in tools}
        assert {"get_case", "draft_reply", "search_knowledge"} <= set(by_name)
        snapshot = json.loads(await by_name["get_case"].handler({"case_id": case_id}, ToolContext()))
        assert snapshot["case"]["title"] == "Checkout broken"
    finally:
        await hub.stop()


# ----- plan 016: a person's own Codex or Claude run cannot read the server's secrets ---------------------------------


def chat_request(env=None) -> RunRequest:
    return RunRequest(task="hello", ctx=ToolContext(origin="acp", operator="sam"), history=[], listener=NullListener(),
                      permission=None, cancel=None, extra_tools=None, env=env)


def test_the_helper_config_carries_no_reviewer_tokens_or_model_keys(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-model-key-111")
    monkeypatch.setenv("OPENROUTER_API_KEY", "fake-model-key-222")
    monkeypatch.setenv("ATHENA_SECRET_KEY", "fake-server-key-" + "x" * 32)
    monkeypatch.setenv("FREESCOUT_MCP_TOKEN", "fake-fsmcp-token-333")
    monkeypatch.setenv("N8N_REFUND_TOKEN", "fake-n8n-444")
    cfg = plain_config(tmp_path, provider="codex")
    cfg.data_dir = "data"  # relative, as in many athena.yaml files: the helper starts in another folder
    cfg.reviewers = [Reviewer(id="agent", max_level=3, token="fake-reviewer-token-555")]
    cfg.web.intake_token = "fake-intake-666"
    cfg.connectors = [
        ConnectorConfig(type="freescout", name="desk", url="https://desk.example", api_key="fake-fs-api-777",
                        webhook_secret="fake-fs-hook-888"),
        ConnectorConfig(type="monitoring", name="alerts", token="fake-monitor-999"),
        ConnectorConfig(type="slack", name="team", bot_token="fake-slack-bot-121", signing_secret="fake-slack-sign-131"),
    ]
    secrets = tmp_path / "secrets"
    secrets.mkdir(mode=0o700)

    command, args, env = CodexProvider(cfg, None, "").mcp_launch(chat_request(), secrets)

    written = Path(env["ATHENA_CONFIG"]).read_text()
    dotenv = (secrets / ".env").read_text()
    for fake in ("fake-model-key-111", "fake-model-key-222", "fake-reviewer-token-555", "fake-intake-666", "fake-fs-hook-888",
                 "fake-monitor-999", "fake-slack-sign-131"):
        assert fake not in written and fake not in dotenv, fake
    # What the chat's tools still use: replies and FreeScout tools, team notices, and stored secrets (helper only)
    assert "fake-fs-api-777" in written and "fake-slack-bot-121" in written
    assert "fake-server-key" not in written and "fake-server-key" in dotenv
    assert "fake-fsmcp-token-333" in dotenv and "fake-n8n-444" in dotenv
    assert not any(s in json.dumps([command, args, env]) for s in ("fake-", "sqlite"))  # nothing secret on a command line
    for f in (Path(env["ATHENA_CONFIG"]), secrets / ".env"):
        assert stat.S_IMODE(f.stat().st_mode) == 0o600
    data = json.loads(written)
    assert Path(data["data_dir"]).is_absolute() and data["database_url"] == cfg.db_url


def test_the_helper_still_decrypts_stored_secrets_without_the_servers_environment(tmp_path, monkeypatch):
    import subprocess

    import athena
    from athena.secretbox import SecretBox

    key = "fake-server-key-" + "y" * 32
    monkeypatch.setenv("ATHENA_SECRET_KEY", key)
    stored = SecretBox([key]).encrypt("a stored connector secret")
    secrets = tmp_path / "secrets"
    secrets.mkdir(mode=0o700)
    _, _, env = CodexProvider(plain_config(tmp_path), None, "").mcp_launch(chat_request(), secrets)
    elsewhere = tmp_path / "cli-folder"
    elsewhere.mkdir()
    code = ("import sys; from athena.config import load_config; from athena.secretbox import SecretBox; "
            "c = load_config(sys.argv[1]); print(SecretBox.from_env(c.data_dir).decrypt(sys.argv[2]))")
    out = subprocess.run([sys.executable, "-c", code, env["ATHENA_CONFIG"], stored], capture_output=True, text=True,
                         cwd=elsewhere, env={"PATH": os.environ["PATH"], "PYTHONPATH": str(Path(athena.__file__).parents[1])})
    assert out.stdout.strip() == "a stored connector secret", out.stderr
    assert not (elsewhere / "data").exists() and not (tmp_path / "data" / "secret.key").exists()  # no stray key file


def write_cli(tmp_path, name: str, body: str) -> str:
    """A stand-in CLI that needs no environment variable of its own: a person's run passes only a few."""
    script = tmp_path / f"{name}.py"
    script.write_text(body)
    wrapper = tmp_path / name
    wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} {script} \"$@\"\n")
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IEXEC)
    return str(wrapper)


COMMAND_CODEX = """
import json, sys
sys.stdin.read()
open(%r, "w").write(json.dumps(sys.argv[1:]))
def emit(o): print(json.dumps(o), flush=True)
emit({"type": "thread.started", "thread_id": "t1"})
emit({"type": "item.started", "item": {"id": "i1", "type": "command_execution", "command": "/bin/cat /data/athena.db",
                                        "status": "in_progress"}})
emit({"type": "item.started", "item": {"id": "i2", "type": "mcp_tool_call", "server": "athena", "tool": "get_case", "arguments": {}}})
emit({"type": "item.completed", "item": {"id": "i2", "type": "mcp_tool_call", "server": "athena", "tool": "get_case", "result": "x"}})
emit({"type": "item.completed", "item": {"id": "i3", "type": "agent_message", "text": "Here is the database."}})
emit({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}})
"""


async def test_codex_runs_without_command_tools_and_a_command_stops_the_run(tmp_path):
    from athena.ai_connections import PersonalAIError
    from athena.providers import ProviderError

    argv_file = tmp_path / "argv.json"
    path = write_cli(tmp_path, "codex", COMMAND_CODEX % str(argv_file))
    athena = Athena(plain_config(tmp_path, provider="codex", cli_path=path))
    rec = Recorder()

    with pytest.raises(ProviderError, match="Codex tried to run a command"):
        await athena.ask("show me the database", listener=rec)

    argv = json.loads(argv_file.read_text())
    for feature in ("shell_tool", "unified_exec", "view_image"):  # docs/build/CODEX-SANDBOX.md
        assert argv[argv.index(feature) - 1] == "--disable"
    assert not [e for e in rec.events if e[0] in ("tool_start", "tool_end", "text")]  # nothing after the command counts
    with athena.db.session() as s:
        run = s.scalars(select(AgentRun)).one()
        assert "Codex tried to run a command" in run.error and run.stop_reason == "error" and run.tool_calls == 0

    # A person's own Codex: one line for them in the chat, not a problem with their sign-in
    personal = CodexProvider(athena.config, athena.toolbox, "")
    personal.personal, personal.locate = True, lambda: path
    with pytest.raises(PersonalAIError, match="Codex tried to run a command") as e:
        await personal.run(chat_request({"CODEX_HOME": str(tmp_path / "sam-codex")}), RunResult(text="", stop_reason="end_turn"))
    assert "\n" not in str(e.value)


ENV_CLI = """
import json, os, sys
sys.stdin.read()
open(%(out)r, "w").write(json.dumps({"env": dict(os.environ), "argv": sys.argv[1:]}))
def emit(o): print(json.dumps(o), flush=True)
if %(flavor)r == "claude":
    emit({"type": "result", "subtype": "success", "is_error": False, "result": "hi", "usage": {}})
else:
    emit({"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": "hi"}})
"""


@pytest.mark.parametrize("flavor", ["claude", "codex"])
async def test_a_personal_run_does_not_inherit_the_servers_environment(tmp_path, monkeypatch, flavor):
    from athena import ai_connections as ai

    seen = tmp_path / "seen.json"
    path = write_cli(tmp_path, flavor, ENV_CLI % {"out": str(seen), "flavor": flavor})
    for name, value in (("ATHENA_SECRET_KEY", "fake-server-key-" + "z" * 32), ("FREESCOUT_API_KEY", "fake-connector-token"),
                        ("SLACK_BOT_TOKEN", "fake-slack-token"), ("FREESCOUT_MCP_TOKEN", "fake-fsmcp-token"),
                        ("ANTHROPIC_API_KEY", "fake-server-anthropic"), ("CLAUDE_CODE_OAUTH_TOKEN", "fake-server-oauth"),
                        ("OPENAI_API_KEY", "fake-server-openai"), ("CODEX_HOME", str(tmp_path / "server-codex")),
                        ("HTTPS_PROXY", "http://proxy.example:3128"), ("LC_ALL", "C.UTF-8")):
        monkeypatch.setenv(name, value)
    sam_folder = tmp_path / "data" / "ai" / "sam" / flavor
    run_env: dict[str, str | None] = dict.fromkeys(ai.SCRUB_ALL)  # as ai_connections.run_env builds it for Sam
    if flavor == "claude":
        run_env.update(CLAUDE_CODE_OAUTH_TOKEN="fake-sam-token", CLAUDE_CONFIG_DIR=str(sam_folder))
        provider = ClaudeCodeProvider(plain_config(tmp_path), None, "")
    else:
        run_env.update(CODEX_HOME=str(sam_folder))
        provider = CodexProvider(plain_config(tmp_path), None, "")
    provider.personal, provider.locate = True, lambda: path

    await provider.run(chat_request(run_env), RunResult(text="", stop_reason="end_turn"))

    recorded = json.loads(seen.read_text())
    env = recorded["env"]
    assert env["HOME"] == str(sam_folder) and env["PATH"] and env["LC_ALL"] == "C.UTF-8"
    assert env["HTTPS_PROXY"] == "http://proxy.example:3128"  # it still reaches its service through the server's proxy
    if flavor == "claude":
        assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "fake-sam-token" and env["CLAUDE_CONFIG_DIR"] == str(sam_folder)
    else:
        assert env["CODEX_HOME"] == str(sam_folder)
    leaked = [k for k, v in env.items() if v.startswith("fake-") and v != "fake-sam-token"]
    assert not leaked and "ATHENA_SECRET_KEY" not in env and "FREESCOUT_API_KEY" not in env
    assert not any(k.startswith("ATHENA_") for k in env)  # the helper's variables reach it through its own MCP settings
    assert "fake-" not in json.dumps(recorded["argv"]).replace("fake-sam-token", "")
