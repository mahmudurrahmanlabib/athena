"""`athena ai-exec`: the chat app's own Claude Code agent runs as one person, on their own connected sign-in and in
their own folder, with none of the server's secrets in its environment (ai_connections.agent_env)."""

from __future__ import annotations

import argparse

import pytest

from athena import ai_connections as ai
from athena import cli
from athena.identity import CLI
from test_personal_ai_r4 import SAM_TOKEN, athena, clis  # noqa: F401  (Alex, Sam and Priya; fake CLIs)


async def test_the_agent_gets_only_the_persons_sign_in_and_plain_variables(athena, tmp_path, monkeypatch):  # noqa: F811
    sam = athena.ids["sam"]
    await ai.connect_claude(athena, sam, SAM_TOKEN)
    monkeypatch.setenv("FREESCOUT_API_KEY", "server-freescout")
    monkeypatch.setenv("LC_ALL", "C.UTF-8")
    env = ai.agent_env(athena, sam, "claude-code")
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == SAM_TOKEN
    assert env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "ai" / sam / "claude")
    assert env["PATH"] and env["LC_ALL"] == "C.UTF-8"
    assert set(env) <= {*ai.AGENT_ENV_KEEP, "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "CLAUDE_CODE_OAUTH_TOKEN",
                        "CLAUDE_CONFIG_DIR"}
    for secret in ("ATHENA_SECRET_KEY", "FREESCOUT_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CODEX_HOME"):
        assert secret not in env


def run(monkeypatch, athena, *argv: str) -> list:  # noqa: F811
    started: list = []
    monkeypatch.setattr(cli, "_athena", lambda args: athena)
    monkeypatch.setattr(cli.os, "execve", lambda exe, command, env: started.append((exe, command, env)))
    person, provider, *rest = argv
    cli.cmd_ai_exec(argparse.Namespace(config=None, person=person, provider=provider, argv=rest))
    return started


async def test_it_starts_the_command_as_the_person(athena, clis, monkeypatch):  # noqa: F811
    sam = athena.ids["sam"]
    await ai.connect_claude(athena, sam, SAM_TOKEN)
    monkeypatch.setenv("PATH", f"{clis.bin}:/usr/bin:/bin")
    [(exe, command, env)] = run(monkeypatch, athena, sam, "claude-code", "--", "claude", "--acp")
    assert exe == str(clis.bin / "claude") and command == ["claude", "--acp"]
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == SAM_TOKEN and "ATHENA_SECRET_KEY" not in env


async def test_it_refuses_in_words(athena, clis, monkeypatch):  # noqa: F811
    sam, priya = athena.ids["sam"], athena.ids["priya"]
    await ai.connect_claude(athena, sam, SAM_TOKEN)
    with pytest.raises(SystemExit, match="haven't connected Claude Code"):
        run(monkeypatch, athena, priya, "claude-code", "--", "claude")
    with pytest.raises(SystemExit, match="no account"):
        run(monkeypatch, athena, "nobody", "claude-code", "--", "claude")
    with pytest.raises(SystemExit, match="not a personal AI"):
        run(monkeypatch, athena, sam, "openrouter", "--", "claude")
    with pytest.raises(SystemExit, match="after --"):
        run(monkeypatch, athena, sam, "claude-code", "--")
    with pytest.raises(SystemExit, match="was not found"):
        run(monkeypatch, athena, sam, "claude-code", "--", "no-such-agent-binary")
    athena.accounts.update(sam, by=CLI, disabled=True)  # turned off: never runs, even with a sign-in still stored
    with pytest.raises(SystemExit, match="turned off"):
        run(monkeypatch, athena, sam, "claude-code", "--", "claude")
