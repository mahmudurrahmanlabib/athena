"""Round 4: each person connects their own Claude Code or Codex (ai_connections.py, web/personal_ai.py).

The CLIs are faked (tests/fixtures/fake_personal_cli.py): no test needs the network or a real `claude` / `codex`.
The server's own sign-ins are set in the environment on purpose, to prove a person's run never sees them.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena import agent_setup
from athena import ai_connections as ai
from athena.agent_setup import step_state
from athena.brain import BrainUnavailable
from athena.db import AgentRun, AuditEvent
from athena.identity import CLI
from athena.profile import get_profile
from athena.providers.base import NullListener, RunRequest, RunResult
from athena.runtime import Athena
from athena.tooling import ToolContext
from athena.web.app import create_app
from test_acp import _start

from conftest import FakeClient, make_config, message_event, response, text_block

FAKE = Path(__file__).parent / "fixtures" / "fake_personal_cli.py"
FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PASSWORD = "correct horse battery staple"
SAM_TOKEN = "sk-ant-oat01-" + "S" * 70 + "-sam-good"
PRIYA_TOKEN = "sk-ant-oat01-" + "P" * 70 + "-priya-good"
REVOKED = "sk-ant-oat01-" + "R" * 70 + "-revoked"
OPENAI_KEY = "sk-proj-" + "o" * 40


@pytest.fixture
def clis(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "cli-log.jsonl"
    for name in ("claude", "codex"):
        script = bin_dir / name
        # The log's path is in the script: a person's run gets only a few of the server's variables (plan 016).
        script.write_text(f"#!/bin/sh\nFAKE_AI_FLAVOR={name} FAKE_AI_LOG='{log}' exec {sys.executable} {FAKE} \"$@\"\n")
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("ATHENA_CLAUDE_CLI", str(bin_dir / "claude"))
    monkeypatch.setenv("ATHENA_CODEX_CLI", str(bin_dir / "codex"))
    # The server's own sign-ins: a person's run must never see any of them.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "server-anthropic-key")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "server-oauth-token")
    monkeypatch.setenv("OPENAI_API_KEY", "server-openai-key")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "server-codex-home"))

    def calls(flavor: str | None = None) -> list[dict[str, Any]]:
        rows = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return [r for r in rows if flavor is None or r["flavor"] == flavor]

    return SimpleNamespace(calls=calls, bin=bin_dir)


@pytest.fixture
def athena(tmp_path, monkeypatch, clis) -> Athena:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    a = Athena(make_config(tmp_path, features={"accounts": True}), client=FakeClient([]))
    a.accounts.hasher = FAST  # type: ignore[union-attr]
    ids = {}
    for email, role, name in (("alex@example.com", "admin", "Alex Admin"), ("sam@example.com", "engineer", "Sam Rivera"),
                              ("priya@example.com", "lead", "Priya Shah")):
        user, temp = a.accounts.create(email=email, role=role, name=name, by=CLI)  # type: ignore[union-attr]
        a.accounts.change_password(user.id, temp, PASSWORD)  # type: ignore[union-attr]
        ids[name.split()[0].lower()] = user.id
    a.ids = ids  # type: ignore[attr-defined]
    return a


def signed_in(athena: Athena, email: str) -> TestClient:
    client = TestClient(create_app(athena, run_loop=False))
    client.__enter__()
    assert client.post("/login", data={"email": email, "password": PASSWORD}, follow_redirects=False).status_code == 303
    return client


def csrf(client: TestClient, path: str = "/account/ai") -> str:
    return client.get(path).text.split('name="token" value="', 1)[1].split('"', 1)[0]


# ----- connecting, at rest, and each person's own folder ---------------------------------------------------------------


async def test_claude_token_is_encrypted_tested_with_only_that_persons_sign_in(athena, clis, tmp_path):
    sam = athena.ids["sam"]
    state = await ai.connect_claude(athena, sam, f"  {SAM_TOKEN}\n")
    assert state["state"] == "connected" and state["words"].startswith("Connected · checked")
    row = ai.get(athena.db, sam, "claude-code")
    assert row.secret.startswith("f1:") and SAM_TOKEN not in row.secret  # encrypted at rest
    assert athena.secret_box.decrypt(row.secret) == SAM_TOKEN
    raw = (tmp_path / "athena.db").read_bytes()
    assert SAM_TOKEN.encode() not in raw and b"-sam-good" not in raw
    folder = tmp_path / "ai" / sam / "claude"
    assert folder.is_dir() and stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert stat.S_IMODE((tmp_path / "ai" / sam).stat().st_mode) == 0o700
    test_call = clis.calls("claude")[-1]
    assert test_call["env"] == {"CLAUDE_CODE_OAUTH_TOKEN": SAM_TOKEN, "CLAUDE_CONFIG_DIR": str(folder)}  # nothing of the server's
    assert "--tools" in test_call["argv"] and "-p" in test_call["argv"]
    assert ai.preferred(athena, sam) == "claude-code"  # the first one connected is what their chats use
    assert ai.status_for(athena, sam)[0]["label"] == "Your Claude Pro or Max plan"
    assert all(SAM_TOKEN not in json.dumps(e) for e in ai.status_for(athena, sam))  # never shown back


async def test_a_wrong_or_revoked_token_says_why_in_words(athena):
    sam = athena.ids["sam"]
    with pytest.raises(ai.ConnectError, match="claude setup-token"):
        await ai.connect_claude(athena, sam, "hello")
    assert ai.get(athena.db, sam, "claude-code") is None
    state = await ai.connect_claude(athena, sam, REVOKED)
    assert state["state"] == "problem"
    assert "Claude refused this token" in state["words"] and "401 OAuth access token is invalid" in state["detail"]
    assert ai.connected(athena.db, sam) == ["claude-code"]  # kept, so a Test or a new token can fix it


async def test_disconnect_forgets_the_token_and_the_folder(athena, tmp_path):
    sam = athena.ids["sam"]
    await ai.connect_claude(athena, sam, SAM_TOKEN)
    assert ai.disconnect(athena, sam, "claude-code", by=sam)
    assert ai.get(athena.db, sam, "claude-code") is None and not (tmp_path / "ai" / sam / "claude").exists()
    assert ai.preferred(athena, sam) is None and ai.stored_preference(athena.db, sam) is None  # nothing left to use
    assert ai.own_model(athena, sam) == "personal:claude-code"  # a chat still says how to connect it, never the team's
    assert not ai.disconnect(athena, sam, "claude-code", by=sam)


async def test_codex_with_an_openai_key_lives_in_the_persons_own_codex_home(athena, clis, tmp_path):
    sam = athena.ids["sam"]
    with pytest.raises(ai.ConnectError, match="OpenAI API key"):
        await ai.connect_codex_api_key(athena, sam, "not-a-key")
    state = await ai.connect_codex_api_key(athena, sam, OPENAI_KEY)
    assert state["state"] == "connected" and state["via"] == "api_key"
    home = tmp_path / "ai" / sam / "codex"
    assert json.loads((home / "auth.json").read_text())["OPENAI_API_KEY"] == OPENAI_KEY
    assert stat.S_IMODE(home.stat().st_mode) == 0o700
    row = ai.get(athena.db, sam, "codex")
    assert row.secret.startswith("f1:") and OPENAI_KEY not in row.secret
    for call in clis.calls("codex"):  # login, status and the test run: their CODEX_HOME, never the server's key or home
        assert call["env"] == {"CODEX_HOME": str(home)}
    assert [c["argv"][:2] for c in clis.calls("codex")] == [["login", "--with-api-key"], ["login", "status"], ["exec", "--json"]]
    # A lost auth.json (a restored backup) is made again from the encrypted key on the next Test.
    (home / "auth.json").unlink()
    assert (await ai.test(athena, sam, "codex"))["state"] == "connected" and (home / "auth.json").exists()


async def test_sign_in_with_chatgpt_shows_the_link_and_code_then_notices_the_sign_in(athena, tmp_path):
    sam = athena.ids["sam"]
    started = await ai.start_codex_device_login(athena, sam)
    assert started["url"] == "https://auth.openai.com/codex/device" and started["code"] == "MWC1-V1RBG"
    assert started["state"] == "waiting" and started["minutes_left"] in (14, 15)
    assert ai.get(athena.db, sam, "codex").status == "pending" and ai.connected(athena.db, sam) == []
    assert (await ai.start_codex_device_login(athena, sam))["code"] == "MWC1-V1RBG"  # asking again shows the same one
    (tmp_path / "ai" / sam / "codex" / "approve").touch()  # the person signs in on auth.openai.com
    for _ in range(100):
        if (await ai.codex_login_status(athena, sam))["state"] != "waiting":
            break
        await asyncio.sleep(0.05)
    assert (await ai.codex_login_status(athena, sam))["state"] == "connected"
    row = ai.get(athena.db, sam, "codex")
    assert row.status == "connected" and row.secret is None and row.label == "Your ChatGPT plan"
    assert ai.preferred(athena, sam) == "codex"


async def test_a_sign_in_that_fails_says_so_and_cancel_stops_it(athena, tmp_path):
    sam, priya = athena.ids["sam"], athena.ids["priya"]
    await ai.start_codex_device_login(athena, sam)
    (tmp_path / "ai" / sam / "codex" / "deny").touch()
    for _ in range(100):
        if (await ai.codex_login_status(athena, sam))["state"] != "waiting":
            break
        await asyncio.sleep(0.05)
    state = await ai.codex_login_status(athena, sam)
    assert state["state"] == "failed" and "device code expired" in state["detail"]
    assert ai.get(athena.db, sam, "codex").status == "problem"
    await ai.start_codex_device_login(athena, priya)
    ai.cancel_device_login(athena, priya)
    assert ai.get(athena.db, priya, "codex") is None and (await ai.codex_login_status(athena, priya))["state"] == "none"


def test_folders_are_per_person_and_never_a_path():
    cfg = SimpleNamespace(data_dir="/srv/athena")
    assert str(ai.home(cfg, "usr_1", "claude-code")).endswith("/ai/usr_1/claude")
    odd = ai.home(cfg, "../../etc", "codex")
    assert odd.parent.parent == Path("/srv/athena/ai").resolve() and odd.parent.name.startswith("u-")


# ----- an Admin's choice is honoured everywhere ------------------------------------------------------------------------


async def test_allowed_is_honoured_for_connecting_using_and_choosing(athena):
    sam = athena.ids["sam"]
    await ai.connect_claude(athena, sam, SAM_TOKEN)
    ai.set_allowed(athena.db, ["codex"], by=athena.ids["alex"], org_id="test")
    with pytest.raises(ai.ConnectError, match="turned off Claude Code"):
        await ai.connect_claude(athena, sam, SAM_TOKEN)
    with pytest.raises(ai.PersonalAIError, match="turned off Claude Code"):
        ai.run_env(athena, sam, "claude-code")  # the existing connection stops being used at once
    assert ai.preferred(athena, sam) is None and ai.connected(athena.db, sam) == []
    assert ai.own_model(athena, sam) == "personal:codex"  # the one an Admin still allows
    with pytest.raises(ai.ConnectError):
        ai.set_preferred(athena, sam, "claude-code", by=sam)
    assert [e["state"] for e in ai.status_for(athena, sam)] == ["off", "none"]  # still listed, so Sam can remove it
    assert [m["id"] for m in athena.brain.menu(personal=True) if m["personal"]] == ["personal:codex"]
    assert not athena.brain.knows("personal:claude-code") and athena.brain.knows("personal:codex")
    with pytest.raises(ai.PersonalAIError, match="turned off Claude Code") as e:
        await athena.ask("hi", operator=sam, model_id="personal:claude-code")
    assert "Pick your Codex in the model menu" in str(e.value) and "team's AI" not in str(e.value)
    athena.brain.provider._client = FakeClient([response(text_block("Team AI here."))])
    assert (await athena.ask("hi", operator=sam)).text == "Team AI here."  # Slack, the terminal: the team's AI
    with pytest.raises(ai.PersonalAIError, match="haven't connected Codex"):  # the chat app: never the team's AI
        await athena.ask("hi", operator=sam, origin="acp")


# ----- whose plan a run uses ------------------------------------------------------------------------------------------------


async def test_a_chat_for_sam_uses_sams_token_and_not_priyas(athena, clis, tmp_path):
    sam, priya = athena.ids["sam"], athena.ids["priya"]
    await ai.connect_claude(athena, sam, SAM_TOKEN)
    await ai.connect_claude(athena, priya, PRIYA_TOKEN)
    for who, token in ((sam, SAM_TOKEN), (priya, PRIYA_TOKEN), (sam, SAM_TOKEN)):
        result = await athena.ask("What's on my queue?", operator=who, origin="acp")
        assert result.text == f"Hello from Claude Code, token ending {token[-8:]}"
        run = clis.calls("claude")[-1]
        assert run["env"] == {"CLAUDE_CODE_OAUTH_TOKEN": token, "CLAUDE_CONFIG_DIR": str(tmp_path / "ai" / who / "claude")}
        assert "stream-json" in run["argv"] and "--mcp-config" in run["argv"]
        assert not any(token in a for a in run["argv"])  # never on a command line
    with athena.db.session() as s:
        models = list(s.scalars(select(AgentRun.model)))
    assert models.count("personal:claude-code") == 3  # their plans pay: not the team's budget
    assert athena.background is None or athena.background.month_usage()["runs"] == 0


async def test_codex_chat_runs_in_that_persons_codex_home(athena, clis, tmp_path):
    sam = athena.ids["sam"]
    await ai.connect_codex_api_key(athena, sam, OPENAI_KEY)
    result = await athena.ask("hello", operator=sam)
    assert result.text == f"Hello from Codex in {sam}'s folder"
    assert clis.calls("codex")[-1]["env"] == {"CODEX_HOME": str(tmp_path / "ai" / sam / "codex")}


async def test_background_work_never_uses_a_personal_connection(athena, clis):
    sam = athena.ids["sam"]
    await ai.connect_claude(athena, sam, SAM_TOKEN)
    assert ai.preferred(athena, sam) == "claude-code"
    before = len(clis.calls())
    athena.brain.provider._client = FakeClient([response(text_block("Triaged."))])  # the team's AI
    case_id = (await athena.ingest(message_event())).case_id
    result = await athena.work_case(case_id)
    assert result is not None and result.text == "Triaged."
    assert len(clis.calls()) == before  # no claude or codex ran
    for origin in ("proactive", "onboarding", "supervisor"):
        with pytest.raises(BrainUnavailable, match="only with that person's own sign-in"):
            await athena.brain.run("x", ctx=ToolContext(origin=origin, operator=sam), model_id="personal:claude-code")
    provider = athena.brain.provider_for("personal:claude-code")
    with pytest.raises(BrainUnavailable, match="only with that person's own sign-in"):  # even calling the provider directly
        await provider.run(RunRequest(task="x", ctx=ToolContext(origin="proactive"), history=[], listener=NullListener(),
                                      permission=None, cancel=None, extra_tools=None), RunResult(text="", stop_reason=""))
    assert len(clis.calls()) == before
    with athena.db.session() as s:
        assert "personal:claude-code" not in set(s.scalars(select(AgentRun.model)))


async def test_not_connected_gets_one_friendly_line_and_where_to_connect(athena):
    sam = athena.ids["sam"]
    with pytest.raises(ai.PersonalAIError) as e:
        await athena.ask("hi", operator=sam, model_id="personal:codex")
    assert str(e.value) == f"You haven't connected Codex yet. Connect your Codex in [Connect your AI]({ai.CHAT_LINK})."
    await ai.connect_claude(athena, sam, SAM_TOKEN)
    with athena.db.session() as s:  # the token stops working after it was connected
        s.get(ai.AIConnection, (sam, "claude-code")).secret = athena.secret_box.encrypt(REVOKED)
    with pytest.raises(ai.PersonalAIError) as e:
        await athena.ask("hi", operator=sam)
    assert str(e.value).startswith("Your Claude Code didn't work: Claude refused this token") and ai.CHAT_LINK in str(e.value)
    assert ai.get(athena.db, sam, "claude-code").status == "problem"  # and the card says so


async def test_no_team_ai_says_so_and_how_to_connect(tmp_path, monkeypatch, clis):
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    cfg = make_config(tmp_path, features={"accounts": True})
    cfg.model.provider = "none"
    athena = Athena(cfg)
    with pytest.raises(ai.PersonalAIError, match="no team AI on this Athena") as e:
        await athena.ask("hi", operator="lead")
    assert ai.CHAT_LINK in str(e.value) and "Claude Code or Codex" in str(e.value)
    await ai.connect_claude(athena, "lead", SAM_TOKEN)
    assert (await athena.ask("hi", operator="lead")).text.startswith("Hello from Claude Code")
    with pytest.raises(BrainUnavailable, match="supervisor only"):  # nobody's chat: the old answer, no personal AI
        await athena.ask("hi")


# ----- chat surfaces ------------------------------------------------------------------------------------------------------


def _said(pipe) -> list[str]:
    return [m["params"]["update"]["content"]["text"] for m in pipe.out if m.get("method") == "session/update"
            and m["params"]["update"].get("sessionUpdate") == "agent_message_chunk"]


async def test_acp_offers_your_own_ai_and_settles_on_the_persons_choice(athena):
    sam = athena.ids["sam"]
    await ai.connect_claude(athena, sam, SAM_TOKEN)
    pipe, task, _, sid = await _start(athena)  # opened without a person: an editor's session, the team's models
    menu = next(m for m in pipe.out if "result" in m and "sessionId" in m["result"])["result"]["configOptions"][0]
    assert menu["currentValue"] == "default" and not any(o["value"].startswith("personal:") for o in menu["options"])
    rid = pipe.send("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "hi"}],
                                       "_meta": {"athena": {"person": sam}}})
    await pipe.wait_for(lambda m: m.get("id") == rid, timeout=30)
    said = "".join(_said(pipe))
    assert "token ending" in said and SAM_TOKEN[-8:] in said
    update = next(m for m in pipe.out if m.get("method") == "session/update"
                  and m["params"]["update"].get("sessionUpdate") == "config_option_update")
    own = update["params"]["update"]["configOptions"][0]  # a person's chat now: only their own AI
    assert own["currentValue"] == "personal:claude-code"
    assert [(o["value"], o["name"]) for o in own["options"]] == [("personal:claude-code", "Claude Code"), ("personal:codex", "Codex")]
    # Codex isn't connected: picking it gets one friendly line, not an error.
    rid = pipe.send("session/set_config_option", {"sessionId": sid, "configId": "model", "value": "personal:codex"})
    await pipe.wait_for(lambda m: m.get("id") == rid)
    rid = pipe.send("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "again"}],
                                       "_meta": {"athena": {"person": sam}}})
    done = await pipe.wait_for(lambda m: m.get("id") == rid, timeout=30)
    assert done["result"]["stopReason"] == "end_turn"
    assert _said(pipe)[-1].startswith("You haven't connected Codex yet.")
    ai.set_allowed(athena.db, ["claude-code"], by="alex", org_id="test")
    rid = pipe.send("session/set_config_option", {"sessionId": sid, "configId": "model", "value": "personal:codex"})
    assert "An Admin turned off Codex" in (await pipe.wait_for(lambda m: m.get("id") == rid))["error"]["message"]
    task.cancel()


async def test_a_persons_chat_lists_only_their_own_ai_and_never_runs_on_the_team(athena, clis):
    """Round 8: the chat app names the person on session/new; the menu is Claude Code and Codex, nothing else."""
    sam = athena.ids["sam"]
    await ai.connect_codex_api_key(athena, sam, OPENAI_KEY)  # only Codex: their chats start on it
    athena.brain.provider._client = FakeClient([response(text_block("Team AI here."))] * 3)
    pipe, task, _, _ = await _start(athena)
    rid = pipe.send("session/new", {"cwd": "/tmp", "mcpServers": [], "_meta": {"athena": {"person": sam}}})
    new = (await pipe.wait_for(lambda m: m.get("id") == rid))["result"]
    sid, menu = new["sessionId"], new["configOptions"][0]
    assert menu["currentValue"] == "personal:codex"
    assert [o["value"] for o in menu["options"]] == ["personal:claude-code", "personal:codex"]
    assert [o["name"] for o in menu["options"]] == ["Claude Code", "Codex"]  # no "(your account)", no groups
    assert "OpenRouter" not in json.dumps(menu) and "Your own ChatGPT plan" in menu["options"][1]["description"]
    # A team model (an old chat set to "sonnet", or the default) is refused in words, never quietly used.
    for team in ("default", "sonnet"):
        rid = pipe.send("session/set_config_option", {"sessionId": sid, "configId": "model", "value": team})
        err = (await pipe.wait_for(lambda m, rid=rid: m.get("id") == rid))["error"]["message"]
        assert ("team's AI" in err and "your own Claude Code or Codex" in err) if team == "default" else "unknown model" in err
    rid = pipe.send("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "hi"}],
                                       "_meta": {"athena": {"person": sam}}})
    await pipe.wait_for(lambda m: m.get("id") == rid, timeout=30)
    assert _said(pipe)[-1] == f"Hello from Codex in {sam}'s folder"
    # Claude Code isn't connected: it stays in the menu, and a chat on it says how to connect it.
    rid = pipe.send("session/set_config_option", {"sessionId": sid, "configId": "model", "value": "personal:claude-code"})
    await pipe.wait_for(lambda m: m.get("id") == rid)
    rid = pipe.send("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "hi"}],
                                       "_meta": {"athena": {"person": sam}}})
    await pipe.wait_for(lambda m: m.get("id") == rid, timeout=30)
    assert _said(pipe)[-1] == f"You haven't connected Claude Code yet. Connect your Claude Code in [Connect your AI]({ai.CHAT_LINK})."
    assert "Team AI here." not in _said(pipe)
    task.cancel()


async def test_an_old_session_on_a_team_model_moves_to_the_persons_own_ai(athena, clis):
    sam = athena.ids["sam"]
    await ai.connect_claude(athena, sam, SAM_TOKEN)
    athena.brain.provider._client = FakeClient([response(text_block("Team AI here."))])
    pipe, task, _, sid = await _start(athena)  # an older chat app: no person until the prompt
    rid = pipe.send("session/set_config_option", {"sessionId": sid, "configId": "model", "value": "default"})
    await pipe.wait_for(lambda m: m.get("id") == rid)
    rid = pipe.send("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "hi"}],
                                       "_meta": {"athena": {"person": sam}}})
    await pipe.wait_for(lambda m: m.get("id") == rid, timeout=30)
    assert _said(pipe)[-1] == f"Hello from Claude Code, token ending {SAM_TOKEN[-8:]}"
    with athena.db.session() as s:
        assert "personal:claude-code" in set(s.scalars(select(AgentRun.model)))
    task.cancel()


async def test_an_old_team_choice_falls_back_to_the_persons_own_ai(athena, clis):
    sam = athena.ids["sam"]
    athena.db.kv_set("ai.preferred", sam, "team")  # "Use for my chats: Team AI", saved before round 8
    assert ai.stored_preference(athena.db, sam) is None and ai.preferred(athena, sam) is None
    await ai.connect_codex_api_key(athena, sam, OPENAI_KEY)
    assert ai.preferred(athena, sam) == "codex" and ai.stored_preference(athena.db, sam) == "codex"
    assert ai.chat_model(athena, sam, "default", origin="acp") == "personal:codex"  # a team pick never runs in the chat app
    assert ai.chat_model(athena, sam, "personal:claude-code", origin="acp") == "personal:claude-code"
    assert ai.chat_model(athena, None, None, origin="acp") is None  # an editor's session: the team's
    with pytest.raises(ai.ConnectError, match="Pick Claude Code or Codex"):
        ai.set_preferred(athena, sam, "team", by=sam)


async def test_an_editor_without_a_person_never_runs_anyones_plan(athena, clis):
    await ai.connect_claude(athena, "lead", SAM_TOKEN)  # the yaml reviewer the editor acts as
    ai.set_preferred(athena, "lead", "claude-code", by="lead")
    before = len(clis.calls())
    athena.brain.provider._client = FakeClient([response(text_block("Team AI here."))])
    pipe, task, _, sid = await _start(athena)
    rid = pipe.send("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "hi"}]})  # no _meta person
    await pipe.wait_for(lambda m: m.get("id") == rid, timeout=30)
    assert len(clis.calls()) == before
    task.cancel()


def test_console_chat_uses_the_persons_choice(athena, clis):
    sam = athena.ids["sam"]
    asyncio.run(ai.connect_claude(athena, sam, SAM_TOKEN))
    client = signed_in(athena, "sam@example.com")
    r = client.post("/api/chat", json={"id": "c1", "messages": [{"id": "u1", "role": "user", "parts": [{"type": "text", "text": "hi"}]}],
                                       "trigger": "submit-message"}, headers={"Origin": "http://testserver"})
    assert r.status_code == 200 and SAM_TOKEN[-8:] in r.text
    client.__exit__(None, None, None)


# ----- pages, API, CSRF and roles -------------------------------------------------------------------------------------------


def test_the_page_connects_tests_and_disconnects_and_never_shows_the_token(athena, clis):
    client = signed_in(athena, "sam@example.com")
    page = client.get("/account/ai")
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    text = page.text
    assert "Connect your AI" in text and text.index('id="ai-claude-code"') < text.index('id="ai-codex"')
    assert "claude setup-token" in text and "Sign in with ChatGPT" in text and "Use an OpenAI API key instead" in text
    assert "/static/brands/claude-code" in text and "/static/brands/codex" in text
    assert "Not connected" in text and 'name="use" value="claude-code" disabled' in text
    assert "Anthropic’s and OpenAI’s terms" in text and 'aria-current="page"' in text
    t = csrf(client)
    r = client.post("/account/ai/claude", data={"token": t, "claude_token": SAM_TOKEN}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/account/ai?done=claude-code#ai-claude-code"
    text = client.get("/account/ai?done=claude-code").text
    assert "Claude Code is connected" in text and "Your Claude Pro or Max plan · checked just now" in text
    assert SAM_TOKEN not in text and SAM_TOKEN[-12:] not in text and "sk-ant-oat01-S" not in text
    assert 'name="use" value="claude-code" checked' in text
    r = client.post("/account/ai/claude-code/test", data={"token": t}, follow_redirects=False)
    assert r.headers["location"].startswith("/account/ai?done=claude-code-tested")
    assert "Team AI" not in text and 'value="team"' not in text  # round 8: chats run only on your own AI
    r = client.post("/account/ai/use", data={"token": t, "use": "team"}, follow_redirects=False)
    assert "error=Pick%20Claude%20Code%20or%20Codex" in r.headers["location"]
    assert ai.preferred(athena, athena.ids["sam"]) == "claude-code"
    assert client.post("/api/me/ai/use", json={"use": "team"}).status_code == 422
    r = client.post("/account/ai/use", data={"token": t, "use": "codex"}, follow_redirects=False)
    assert "error=Connect%20Codex%20first" in r.headers["location"]
    r = client.post("/account/ai/claude", data={"token": t, "claude_token": "nope", "back": "/welcome/claude"}, follow_redirects=False)
    assert r.headers["location"].startswith("/welcome/claude?error=That%20doesn") and r.headers["location"].endswith("#ai-claude-code")
    r = client.post("/account/ai/claude", data={"token": t, "claude_token": "nope", "back": "https://evil.example"}, follow_redirects=False)
    assert r.headers["location"].startswith("/account/ai?error=")  # only our own pages
    r = client.post("/account/ai/claude-code/disconnect", data={"token": t}, follow_redirects=False)
    assert r.headers["location"] == "/account/ai?done=claude-code-removed#ai-claude-code"
    assert ai.get(athena.db, athena.ids["sam"], "claude-code") is None
    client.__exit__(None, None, None)


def test_codex_sign_in_from_the_page_waits_then_connects(athena, tmp_path):
    client = signed_in(athena, "sam@example.com")
    t = csrf(client)
    r = client.post("/account/ai/codex/device", data={"token": t}, follow_redirects=False)
    assert r.headers["location"] == "/account/ai#ai-codex"
    text = client.get("/account/ai").text
    assert "MWC1-V1RBG" in text and 'href="https://auth.openai.com/codex/device"' in text
    assert 'data-ai-poll="/api/me/ai/codex/device"' in text and "Waiting for you to sign in" in text
    (tmp_path / "ai" / athena.ids["sam"] / "codex" / "approve").touch()
    for _ in range(100):
        if client.get("/api/me/ai/codex/device").json()["state"] != "waiting":
            break
        time.sleep(0.05)
    assert client.get("/api/me/ai/codex/device").json()["state"] == "connected"
    mine = client.get("/api/me/ai").json()
    assert mine["connected"] == ["codex"] and mine["use"] == "codex" and mine["page"] == "/account/ai"
    client.__exit__(None, None, None)


def test_every_post_needs_the_csrf_token_and_the_api_needs_json(athena):
    client = signed_in(athena, "sam@example.com")
    for path, extra in (("/account/ai/claude", {"claude_token": SAM_TOKEN}), ("/account/ai/codex/device", {}),
                        ("/account/ai/codex/key", {"openai_key": OPENAI_KEY}), ("/account/ai/codex/cancel", {}),
                        ("/account/ai/use", {"use": "team"}), ("/account/ai/claude-code/test", {}),
                        ("/account/ai/claude-code/disconnect", {})):
        assert client.post(path, data={"token": "forged", **extra}, follow_redirects=False).status_code == 403, path
    assert ai.get(athena.db, athena.ids["sam"], "claude-code") is None
    r = client.post("/api/me/ai/claude", data={"token": SAM_TOKEN})  # a cross-site form can't send JSON
    assert r.status_code == 415
    r = client.post("/api/me/ai/claude", json={"token": SAM_TOKEN}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = client.post("/api/me/ai/claude", json={"token": SAM_TOKEN})
    assert r.status_code == 200 and r.json()["connected"] == ["claude-code"] and SAM_TOKEN not in r.text
    assert client.post("/api/me/ai/claude", json={"token": "x"}).status_code == 422
    assert client.post("/api/me/ai/gemini/test", json={}).status_code == 404
    client.__exit__(None, None, None)


def test_each_person_sees_only_their_own_and_admins_see_state_not_secrets(athena):
    sam = athena.ids["sam"]
    asyncio.run(ai.connect_claude(athena, sam, SAM_TOKEN))
    priya = signed_in(athena, "priya@example.com")
    assert priya.get("/api/me/ai").json()["connected"] == []  # Sam's isn't Priya's
    page = priya.get(f"/settings/users/{sam}")  # a Lead sees People (round 8): the state, never the token
    assert page.status_code == 200 and "Connected with Sam’s own account" in page.text and SAM_TOKEN not in page.text
    priya.__exit__(None, None, None)
    alex = signed_in(athena, "alex@example.com")
    text = alex.get(f"/settings/users/{sam}").text
    assert "Their AI" in text and "Claude Code" in text and "Connected with Sam’s own account" in text
    assert SAM_TOKEN not in text and SAM_TOKEN[-8:] not in text
    assert "None connected" in alex.get(f"/settings/users/{athena.ids['priya']}").text
    assert '<span class="chip" title="Their own AI, for their own chats">Claude Code ✓</span>' in alex.get("/settings/users").text
    assert alex.get("/api/me/ai").json()["connected"] == []  # an Admin's own, not anyone else's
    alex.__exit__(None, None, None)
    with athena.db.session() as s:
        actions = [e.action for e in s.scalars(select(AuditEvent))]
    assert "ai.connected" in actions and "ai.tested" in actions


def test_onboarding_step_is_connect_your_ai_with_the_remote_mcp_folded(athena):
    client = signed_in(athena, "sam@example.com")
    page = client.get("/welcome/claude").text
    assert "<h1>Connect your AI</h1>" in page and 'id="ai-claude-code"' in page and 'value="/welcome/claude"' in page
    assert "Also: use Athena from your own Claude app" in page and page.index('id="ai-codex"') < page.index("Also: use Athena")
    mine = client.get("/api/me/morning").json()["my_setup"]
    claude = next(s for s in mine["steps"] if s["key"] == "claude")
    assert claude["title"] == "Connect your AI" and claude["state"] == ""
    t = csrf(client, "/welcome/claude")
    client.post("/welcome/claude", data={"token": t}, follow_redirects=False)  # Continue without connecting
    assert step_state(get_profile(athena.db, athena.ids["sam"]), "claude") == "done"
    assert next(s for s in client.get("/api/me/morning").json()["my_setup"]["steps"] if s["key"] == "claude")["state"] == ""
    asyncio.run(ai.connect_claude(athena, athena.ids["sam"], SAM_TOKEN))
    assert next(s for s in client.get("/api/me/morning").json()["my_setup"]["steps"] if s["key"] == "claude")["state"] == "done"
    assert "Your accounts" in client.get("/account/profile").text  # the account nav (round 5: Your AI and Your FreeScout)
    client.__exit__(None, None, None)


def test_the_cli_is_found_where_the_admin_put_it(athena, monkeypatch, clis):
    assert ai.binary(athena.config, "claude-code") == str(clis.bin / "claude")
    monkeypatch.setenv("ATHENA_CLAUDE_CLI", "/nonexistent/claude")
    assert ai.binary(athena.config, "claude-code") is None
    entry = asyncio.run(ai.connect_claude(athena, athena.ids["sam"], SAM_TOKEN))
    assert entry["state"] == "problem" and "isn't installed on the Athena server" in entry["detail"]
    assert not entry["installed"] and os.environ["ATHENA_CLAUDE_CLI"] == "/nonexistent/claude"


# ----- hiding AI nobody uses (#40): lists only, never a connection --------------------------------------------------------


def my_ai_step(client: TestClient) -> str:
    return next(s for s in client.get("/api/me/morning").json()["my_setup"]["steps"] if s["key"] == "claude")["state"]


def test_the_morning_never_asks_to_finish_a_setup_the_link_says_is_done(athena):
    client = signed_in(athena, "sam@example.com")
    href = re.search(r'<a href="(/welcome[^"]*)">Continue your setup', client.get("/morning").text).group(1)
    assert client.get(href).status_code == 200
    t = csrf(client, "/welcome/claude")
    for step in agent_setup.steps_for(athena):  # Continue on Connect your AI without connecting one; the rest is skipped
        client.post(f"/welcome/{'' if step == 'claude' else 'skip/'}{step}", data={"token": t}, follow_redirects=False)
    assert client.get("/welcome", follow_redirects=False).headers["location"] == "/morning"
    assert "Finish setting up" not in client.get("/morning").text
    client.__exit__(None, None, None)


def test_hiding_an_ai_takes_it_off_my_lists_only_and_never_disconnects_it(athena):
    sam, priya = athena.ids["sam"], athena.ids["priya"]
    asyncio.run(ai.connect_claude(athena, sam, SAM_TOKEN))
    secret = ai.get(athena.db, sam, "claude-code").secret
    client = signed_in(athena, "sam@example.com")
    t = csrf(client)
    ai.set_allowed(athena.db, ai.PERSONAL, by="test", org_id="test")
    for provider in ("claude-code", "antigravity"):
        r = client.post(f"/account/ai/{provider}/hide", data={"token": t}, follow_redirects=False)
        assert r.headers["location"] == f"/account/ai?done={provider}-hidden#ai-hidden"
    page = client.get("/account/ai").text
    cards, fold = page[:page.index('id="ai-hidden"')], page[page.index('id="ai-hidden"'):]
    assert 'id="ai-codex"' in cards and 'id="ai-claude-code"' not in cards and 'id="ai-antigravity"' not in cards
    assert 'action="/account/ai/claude-code/show"' in fold and 'action="/account/ai/antigravity/show"' in fold
    assert 'name="use" value="claude-code" checked' in page  # what my chats use stays a choice while it is hidden
    mine = client.get("/api/me/ai").json()
    assert mine["listed"] == ["codex"] and mine["connected"] == ["claude-code"] and mine["use"] == "claude-code"
    assert ai.get(athena.db, sam, "claude-code").secret == secret and ai.own_model(athena, sam) == "personal:claude-code"
    assert ai.hidden(athena.db, priya) == {} and ai.listed(athena.db, priya) == ai.allowed(athena.db)  # mine alone
    client.post("/account/ai/claude-code/show", data={"token": t})
    assert ai.hidden(athena.db, sam) == {"antigravity": "you"}
    client.__exit__(None, None, None)
    with athena.db.session() as s:
        actions = [e.action for e in s.scalars(select(AuditEvent))]
    assert actions.count("ai.hidden") == 2 and actions.count("ai.shown") == 1


@pytest.fixture
def team(tmp_path, athena) -> Athena:
    """The same install with Settings → Background, where an Admin chooses for everyone."""
    b = Athena(make_config(tmp_path, features={"accounts": True, "connector_store": True, "background_work": True, "setup_ui": True}), client=FakeClient([]))
    b.accounts.hasher = FAST  # type: ignore[union-attr]
    b.ids = athena.ids  # type: ignore[attr-defined]
    return b


def test_what_an_admin_hides_is_hidden_for_everyone_and_only_an_admin_shows_it_again(team):
    athena = team
    sam = athena.ids["sam"]
    asyncio.run(ai.connect_claude(athena, sam, SAM_TOKEN))
    alex = signed_in(athena, "alex@example.com")
    r = alex.post("/setup/model", data={"token": csrf(alex), "personal_posted": "1", "personal__claude-code": "hidden"},
                  follow_redirects=False)
    assert r.status_code == 303 and "error=" not in r.headers["location"]
    assert ai.team_choices(athena.db)["claude-code"] == {"choice": "hidden", "people": 1}
    alex.__exit__(None, None, None)
    client = signed_in(athena, "sam@example.com")
    mine = client.get("/api/me/ai").json()
    assert "claude-code" in mine["allowed"] and "claude-code" not in mine["listed"]
    assert mine["connected"] == ["claude-code"] and mine["use"] == "claude-code"  # still works, still theirs
    r = client.post("/account/ai/claude-code/show", data={"token": csrf(client)}, follow_redirects=False)
    assert "error=An%20Admin%20hid%20Claude%20Code" in r.headers["location"]
    assert client.post("/api/me/ai/claude-code/show", json={}).status_code == 422
    fold = client.get("/account/ai").text.split('id="ai-hidden"', 1)[1]
    assert "/account/ai/claude-code/show" not in fold and "/account/ai/claude-code/disconnect" in fold
    client.__exit__(None, None, None)


@pytest.mark.parametrize("role", ["engineer", "viewer"])
def test_without_the_settings_permission_nobody_chooses_which_ai_the_team_sees(team, role):
    athena = team
    if role == "viewer":
        athena.accounts.create(email="vic@example.com", role=role, by="test", password=PASSWORD, must_change=False)
    client = signed_in(athena, "vic@example.com" if role == "viewer" else "sam@example.com")
    assert "open=people-ai" not in client.get("/account/ai").text
    r = client.post("/setup/model", data={"token": csrf(client), "personal_posted": "1", "personal__codex": "off"},
                    follow_redirects=False)
    assert r.status_code == 403 and ai.listed(athena.db) == ai.allowed(athena.db) and "codex" in ai.allowed(athena.db)
    client.__exit__(None, None, None)


def test_hidden_ai_does_not_count_as_not_set_up(athena):
    ai.set_allowed(athena.db, ai.PERSONAL, by="test", org_id="test")
    client = signed_in(athena, "sam@example.com")
    assert my_ai_step(client) == "" and "your Claude" in client.get("/morning").text
    for provider in ai.PERSONAL:
        assert client.post(f"/api/me/ai/{provider}/hide", json={}).status_code == 200
    assert client.get("/api/me/ai").json()["listed"] == [] and my_ai_step(client) == "skipped"
    assert "your Claude" not in client.get("/morning").text  # the console's own "Finish setting up" line
    page = client.get("/account/ai").text
    assert page.count("/show\"") == len(ai.PERSONAL)
    assert client.post("/api/me/ai/codex/show", json={}).json()["listed"] == ["codex"] and my_ai_step(client) == ""
    client.__exit__(None, None, None)


def test_hiding_needs_the_csrf_token_and_a_known_ai(athena):
    client = signed_in(athena, "sam@example.com")
    assert client.post("/account/ai/codex/hide", data={"token": "forged"}, follow_redirects=False).status_code == 403
    assert client.post("/api/me/ai/codex/hide", data={}).status_code == 415
    assert client.post("/api/me/ai/gemini/hide", json={}).status_code == 404
    assert ai.hidden(athena.db, athena.ids["sam"]) == {}
    client.__exit__(None, None, None)
