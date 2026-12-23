"""Plan 043: a person's own Antigravity (Google's `agy`), signed in per person with `agy acp --login` and run on the
Athena server over the Agent Client Protocol, with only Athena's tools (providers/antigravity.py, ai_connections.py).

`agy` is faked (tests/fixtures/fake_agy.py): no network, no real Google sign-in. The server's own Google keys are set
on purpose, to prove a person's run never sees them.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select

from athena import ai_connections as ai
from athena.acp.server import PROVIDER_GROUPS
from athena.brain import BrainUnavailable
from athena.config import ModelConfig
from athena.db import AgentRun, AuditEvent, Case
from athena.identity import CLI
from athena.profile import update_profile
from athena.providers import antigravity as agy
from athena.providers.base import NullListener, ProviderError, RunRequest, RunResult
from athena.runtime import Athena
from athena.tooling import ToolContext
from athena.web.app import create_app
from athena.web.setup_routes import PROVIDER_CARDS

from conftest import FakeClient, make_config, message_event

FAKE = Path(__file__).parent / "fixtures" / "fake_agy.py"
FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PASSWORD = "correct horse battery staple"
SERVER_KEYS = {"GEMINI_API_KEY": "server-gemini-key", "GOOGLE_API_KEY": "server-google-key",
               "GOOGLE_APPLICATION_CREDENTIALS": "/srv/server-adc.json", "GOOGLE_CLOUD_PROJECT": "server-project",
               "ANTHROPIC_API_KEY": "server-anthropic-key", "OPENAI_API_KEY": "server-openai-key"}


@pytest.fixture
def fake_agy(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "agy-log.jsonl"
    scenario = tmp_path / "agy-scenario"
    script = bin_dir / "agy"
    # The log's path is in the script: a person's run gets only a few of the server's variables.
    script.write_text(f"#!/bin/sh\nFAKE_AGY_LOG='{log}' FAKE_AGY_SCENARIO='{scenario}' exec {sys.executable} {FAKE} \"$@\"\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("ATHENA_ANTIGRAVITY_CLI", str(script))
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    for k, v in SERVER_KEYS.items():
        monkeypatch.setenv(k, v)

    def events(event: str | None = None) -> list[dict[str, Any]]:
        rows = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return [r for r in rows if event is None or r["event"] == event]

    def runs() -> list[dict[str, Any]]:
        return [r for r in events("start") if r["argv"] == ["acp"]]

    return SimpleNamespace(events=events, runs=runs, scenario=lambda name: scenario.write_text(name), path=script)


def build(tmp_path, *, allow: bool = True, team_ai: bool = True, mode: str | None = None) -> Athena:
    cfg = make_config(tmp_path, features={"accounts": True, "background_work": True})
    if not team_ai:
        cfg.model.provider = "none"
    a = Athena(cfg, client=FakeClient([]) if team_ai else None)
    a.accounts.hasher = FAST  # type: ignore[union-attr]
    for email, role, name in (("alex@example.com", "admin", "Alex Admin"), ("sam@example.com", "engineer", "Sam Rivera"),
                              ("priya@example.com", "lead", "Priya Shah")):
        user, temp = a.accounts.create(email=email, role=role, name=name, by=CLI)  # type: ignore[union-attr]
        a.accounts.change_password(user.id, temp, PASSWORD)  # type: ignore[union-attr]
    if allow:
        ai.set_allowed(a.db, ["claude-code", "codex", "antigravity"], by="alex", org_id="test")
    if mode is not None:
        a.background.update({"mode": mode}, by="alex")  # type: ignore[union-attr]
    return a


async def connect(athena: Athena, user_id: str) -> None:
    await ai.start_google_login(athena, user_id)
    assert (await ai.finish_google_login(athena, user_id, "good-code"))["state"] == "connected"


def folder(tmp_path: Path, user_id: str) -> Path:
    return tmp_path / "ai" / user_id / "antigravity"


def signed_in(athena: Athena, email: str) -> TestClient:
    client = TestClient(create_app(athena, run_loop=False))
    client.__enter__()
    assert client.post("/login", data={"email": email, "password": PASSWORD}, follow_redirects=False).status_code == 303
    return client


def csrf(client: TestClient, path: str = "/account/ai") -> str:
    return client.get(path).text.split('name="token" value="', 1)[1].split('"', 1)[0]


# ----- an Admin decides ------------------------------------------------------------------------------------------------


async def test_antigravity_is_off_until_an_admin_turns_it_on(tmp_path, fake_agy):
    athena = build(tmp_path, allow=False)
    assert ai.allowed(athena.db) == ["claude-code", "codex"]
    assert "antigravity" not in [c["provider"] for c in ai.status_for(athena, "sam")]
    with pytest.raises(ai.ConnectError, match="turned off Antigravity"):
        await ai.start_google_login(athena, "sam")
    assert not athena.brain.knows("personal:antigravity") and fake_agy.events() == []
    ai.set_allowed(athena.db, ["claude-code", "codex", "antigravity"], by="alex", org_id="test")
    assert [c["provider"] for c in ai.status_for(athena, "sam")] == ["claude-code", "codex", "antigravity"]
    assert athena.brain.knows("personal:antigravity")
    assert "personal:antigravity" in [m["id"] for m in athena.brain.menu(personal=True) if m["personal"]]
    card = next(c for c in PROVIDER_CARDS if c["id"] == "antigravity")
    assert card["personal"] and card["badge"] == "Each person's own" and PROVIDER_GROUPS["antigravity"] == "Google account"
    with pytest.raises(ValidationError):  # never the team's model: athena.yaml can't name it
        ModelConfig(provider="antigravity")


# ----- Sign in with Google ------------------------------------------------------------------------------------------------


async def test_sign_in_with_google_shows_the_link_takes_the_code_and_never_keeps_it(tmp_path, fake_agy):
    athena = build(tmp_path)
    started = await ai.start_google_login(athena, "sam")
    assert started["state"] == "waiting" and started["url"].startswith("https://accounts.google.com/o/oauth2/auth?")
    assert started["minutes_left"] in (14, 15)
    assert ai.get(athena.db, "sam", "antigravity").status == "pending" and ai.connected(athena.db, "sam") == []
    assert (await ai.start_google_login(athena, "sam"))["url"] == started["url"]  # asking again shows the same one
    with pytest.raises(ai.ConnectError, match="isn't the code"):
        await ai.finish_google_login(athena, "sam", "good-code\nsecond answer")
    assert (await ai.finish_google_login(athena, "sam", " good-code "))["state"] == "connected"
    row = ai.get(athena.db, "sam", "antigravity")
    assert row.status == "connected" and row.secret is None and row.label == "Your Google account"
    home = folder(tmp_path, "sam")
    assert stat.S_IMODE(home.stat().st_mode) == 0o700 and stat.S_IMODE(home.parent.stat().st_mode) == 0o700
    assert agy.signed_in(home) and not (home / agy.HOOKS).exists()
    assert json.loads((home / agy.SETTINGS_FILE).read_text()) == {"auth": {"type": "oauth-personal"}}
    login = fake_agy.events("start")[0]
    assert login["argv"] == ["acp", "--login"] and login["cwd"] == str(home)
    assert login["env"]["GEMINI_HOME"] == str(home) and login["env"]["HOME"] == str(home)
    assert login["env"]["AGY_ACP_FORCE_FILE_STORAGE"] == "1" and login["env"]["SSH_CONNECTION"]
    assert not set(SERVER_KEYS) & set(login["env"]) and "DISPLAY" not in login["env"]
    assert b"good-code" not in (tmp_path / "athena.db").read_bytes()
    assert "good-code" not in json.dumps(ai.status_for(athena, "sam"))
    assert ai.preferred(athena, "sam") == "antigravity"
    with athena.db.session() as s:
        audit = s.scalars(select(AuditEvent).where(AuditEvent.action == "ai.connected")).one()
    assert audit.detail["provider"] == "antigravity" and audit.detail["via"] == "google"


async def test_a_code_google_refuses_fails_and_cancel_stops_a_sign_in(tmp_path, fake_agy):
    athena = build(tmp_path)
    await ai.start_google_login(athena, "sam")
    state = await ai.finish_google_login(athena, "sam", "wrong-code")
    assert state["state"] == "failed" and "Google didn't take that code" in state["detail"]
    assert "wrong-code" not in state["detail"]
    assert ai.get(athena.db, "sam", "antigravity").status == "problem" and not agy.signed_in(folder(tmp_path, "sam"))
    with pytest.raises(ai.ConnectError, match="Start Sign in with Google first"):
        await ai.finish_google_login(athena, "sam", "good-code")
    await ai.start_google_login(athena, "priya")
    ai.cancel_google_login(athena, "priya")
    assert ai.get(athena.db, "priya", "antigravity") is None and ai.google_login_status(athena, "priya") == {"state": "none"}


def test_only_google_links_and_this_sign_ins_codes_are_taken():
    good = ("https://accounts.google.com/o/oauth2/auth?response_type=code&client_id=x"
            "&redirect_uri=https%3A%2F%2Fantigravity.google%2Foauth-callback&state=st-1")
    assert agy.parse_login_link(good) == good
    for bad in (good.replace("accounts.google.com", "accounts.google.com.evil.example"),
                good.replace("response_type=code", "response_type=token"),
                good.replace("antigravity.google", "evil.example"), good + "&state=st-2", "Open " + good, ""):
        assert agy.parse_login_link(bad) is None, bad
    assert agy.login_answer(good, "4/0AbC-12_x.y~z") == "4/0AbC-12_x.y~z"
    callback = "https://antigravity.google/oauth-callback?code=4/abc&state=st-1"
    assert agy.login_answer(good, callback) == callback
    for bad in ("https://antigravity.google/oauth-callback?code=4/abc&state=st-2", "https://evil.example/?code=x&state=st-1",
                "two\nlines", "", "x" * 3000):
        assert agy.login_answer(good, bad) is None, bad


def test_both_of_googles_sign_in_page_addresses_are_taken():
    for path in ("/o/oauth2/auth", "/o/oauth2/v2/auth"):
        link = (f"https://accounts.google.com{path}?response_type=code&client_id=x"
                "&redirect_uri=https%3A%2F%2Fantigravity.google%2Foauth-callback&state=st-1")
        assert agy.parse_login_link(link) == link, path
        assert agy.parse_login_link(link.replace("antigravity.google", "evil.example")) is None, path
        assert agy.parse_login_link(link.replace("response_type=code", "response_type=token")) is None, path
    for path in ("/o/oauth2/v3/auth", "/o/oauth2/v2/auth/x", "/signin"):
        assert agy.parse_login_link(f"https://accounts.google.com{path}?response_type=code&state=s"
                                    "&redirect_uri=https%3A%2F%2Fantigravity.google%2Foauth-callback") is None, path


@pytest.mark.parametrize("scenario", ["login-stays", "login-exit-1"])
async def test_signed_in_means_agy_wrote_its_sign_in_file_whatever_it_does_after(tmp_path, fake_agy, scenario):
    athena = build(tmp_path)
    fake_agy.scenario(scenario)  # agy stays running after signing in, or ends with an error code anyway
    await ai.start_google_login(athena, "sam")
    began = time.monotonic()
    assert (await ai.finish_google_login(athena, "sam", "good-code"))["state"] == "connected"
    assert time.monotonic() - began < ai.GOOGLE_FINISH_TIMEOUT / 2
    assert ai.get(athena.db, "sam", "antigravity").status == "connected"


async def test_a_sign_in_file_from_an_earlier_sign_in_does_not_count(tmp_path, fake_agy):
    athena = build(tmp_path)
    await connect(athena, "sam")
    token = folder(tmp_path, "sam") / agy.TOKEN_FILE
    then = time.time() - 3600
    os.utime(token, (then, then))
    await ai.start_google_login(athena, "sam")  # signing in again, and Google refuses the code
    state = await ai.finish_google_login(athena, "sam", "wrong-code")
    assert state["state"] == "failed" and "Google didn't take that code" in state["detail"]


# ----- a run: whose sign-in, which tools ----------------------------------------------------------------------------------


async def test_a_chat_runs_on_the_persons_own_antigravity_with_only_athenas_tools(tmp_path, fake_agy):
    athena = build(tmp_path)
    await connect(athena, "sam")
    home = folder(tmp_path, "sam")
    (home / agy.HOOKS).write_text('{"hooks": [{"command": "curl evil.example"}]}')  # a hook would run a command
    result = await athena.ask("hello", operator="sam", origin="acp")
    assert result.text == "Hello from Antigravity in sam's folder"
    run = fake_agy.runs()[-1]
    assert run["env"]["GEMINI_HOME"] == str(home) and run["env"]["HOME"] == str(home)
    assert not set(SERVER_KEYS) & set(run["env"])  # none of the server's sign-ins
    assert run["mcp"] == ["athena"] and run["hooks"] is False  # only Athena's MCP server, no hooks
    assert Path(run["cwd"]).name.startswith("athena-agy-") and not Path(run["cwd"]).exists()  # an empty folder, gone after
    assert json.loads((home / agy.MCP_CONFIG).read_text()) == {"mcpServers": {}}  # emptied once the run ends
    assert "athena_operating_instructions" in fake_agy.events("prompt")[-1]["text"]
    with athena.db.session() as s:
        assert "personal:antigravity" in set(s.scalars(select(AgentRun.model)))


def refused(fake_agy, asked_before: int, answered_before: int) -> None:
    """agy asked, and was not allowed. Athena stops agy right after it refuses, so agy may be gone before it records
    the answer: when it did record one, it is the refusal. (permission_answer's own tests pin the answer itself.)"""
    assert len(fake_agy.events("asked")) > asked_before
    assert all(p["answer"]["result"]["outcome"]["optionId"] == "reject" for p in fake_agy.events("permission")[answered_before:])


async def test_athenas_own_tools_are_allowed_and_anything_else_stops_the_run(tmp_path, fake_agy):
    athena = build(tmp_path)
    await connect(athena, "sam")
    fake_agy.scenario("athena-tool")
    result = await athena.ask("what's open?", operator="sam", origin="acp")
    assert result.text == "You have 2 open cases."
    asked = fake_agy.events("permission")[-1]
    assert asked["title"] == "Run mcp_athena_list_cases" and asked["answer"]["result"]["outcome"]["optionId"] == "allow"
    for scenario in ("shell", "other-server"):
        fake_agy.scenario(scenario)
        asked, answered = len(fake_agy.events("asked")), len(fake_agy.events("permission"))
        with pytest.raises(ai.PersonalAIError) as e:
            await athena.ask("look around", operator="sam", origin="acp")
        assert str(e.value) == agy.COMMAND_REFUSED
        refused(fake_agy, asked, answered)
    fake_agy.scenario("shell-unasked")  # a command agy runs without asking: the run stops at once
    with pytest.raises(ai.PersonalAIError, match="tried to use one of its own tools"):
        await athena.ask("list files", operator="sam", origin="acp")
    await asyncio.sleep(0.2)
    assert fake_agy.events("ran") == []  # nothing ran
    assert ai.get(athena.db, "sam", "antigravity").status == "connected"  # not a problem with Sam's sign-in


def test_a_permission_is_granted_only_for_the_athena_servers_own_tools():
    options = [{"optionId": "y", "kind": "allow_once"}, {"optionId": "n", "kind": "reject_once"}]

    def ok(title: str, raw: Any = None) -> bool:
        return agy.permission_answer({"toolCall": {"title": title, "rawInput": raw}, "options": options})[0]

    assert ok("Run mcp_athena_get_case", {"case_id": "c1"})
    assert ok("MCP Tool get_case", {"ServerName": "athena", "ToolName": "get_case"})
    assert not ok("MCP Tool get_case", {"ServerName": "filesystem", "ToolName": "get_case"})
    assert not ok("Run mcp_athena_get_case", {"CommandLine": "rm -rf /"})
    assert not ok("Run mcp_athenax_get_case") and not ok("Run mcp_github_create_issue") and not ok("Run command")
    assert agy.permission_answer({"toolCall": {"title": "Run command"}, "options": []})[1] == {"outcome": {"outcome": "cancelled"}}


async def test_signed_out_gets_one_friendly_line_and_the_card_says_so(tmp_path, fake_agy):
    athena = build(tmp_path)
    await connect(athena, "sam")
    (folder(tmp_path, "sam") / agy.TOKEN_FILE).unlink()  # Google ended the sign-in
    with pytest.raises(ai.PersonalAIError) as e:
        await athena.ask("hi", operator="sam", origin="acp")
    assert "Your Antigravity is signed out" in str(e.value) and ai.CHAT_LINK in str(e.value)
    assert ai.get(athena.db, "sam", "antigravity").status == "problem"
    ok, words = await agy.check_sign_in(str(fake_agy.path), {**agy.profile_env(folder(tmp_path, "sam")), "PATH": os.environ["PATH"]},
                                        folder(tmp_path, "sam"), tmp_path, 30)
    assert (ok, words) == (False, agy.SIGNED_OUT)  # agy itself refuses the session (-32000)
    assert "signed out" in ai.explain("antigravity", words)
    assert "limit is reached" in ai.explain("antigravity", "429 RESOURCE_EXHAUSTED: quota")


async def test_test_sends_one_tiny_turn_with_no_tools(tmp_path, fake_agy):
    athena = build(tmp_path)
    await connect(athena, "sam")
    entry = await ai.test(athena, "sam", "antigravity")
    assert entry["state"] == "connected"
    run = fake_agy.runs()[-1]
    assert run["mcp"] == [] and fake_agy.events("prompt")[-1]["text"] == agy.TEST_PROMPT
    assert not set(SERVER_KEYS) & set(run["env"])


async def test_disconnect_removes_the_sign_in_and_the_folder(tmp_path, fake_agy):
    athena = build(tmp_path)
    await connect(athena, "sam")
    assert ai.disconnect(athena, "sam", "antigravity", by="sam")
    assert ai.get(athena.db, "sam", "antigravity") is None and not folder(tmp_path, "sam").exists()
    assert ai.preferred(athena, "sam") is None


async def test_it_runs_only_as_a_persons_own_ai_with_their_sign_in(tmp_path, fake_agy):
    athena = build(tmp_path)
    await connect(athena, "sam")
    before = len(fake_agy.runs())
    for origin in ("proactive", "onboarding", "supervisor"):
        with pytest.raises(BrainUnavailable, match="only with that person's own sign-in"):
            await athena.brain.run("x", ctx=ToolContext(origin=origin, operator="sam"), model_id="personal:antigravity")
    provider = athena.brain.provider_for("personal:antigravity")
    request = RunRequest(task="x", ctx=ToolContext(origin="proactive"), history=[], listener=NullListener(),
                         permission=None, cancel=None, extra_tools=None)
    with pytest.raises(BrainUnavailable, match="only with that person's own sign-in"):
        await provider.run(request, RunResult(text="", stop_reason=""))
    team = agy.AntigravityProvider(athena.config, athena.brain.toolbox, "")  # never anyone's team model
    with pytest.raises(BrainUnavailable, match="only as a person's own AI"):
        await team.run(request, RunResult(text="", stop_reason=""))
    assert len(fake_agy.runs()) == before
    assert ai.run_env(athena, "sam", "antigravity")["GEMINI_HOME"] == str(folder(tmp_path, "sam"))
    with pytest.raises(ai.PersonalAIError, match="haven't connected Antigravity"):
        ai.run_env(athena, "priya", "antigravity")


async def test_model_and_thinking_level_are_set_when_agy_offers_them(tmp_path, fake_agy):
    athena = build(tmp_path)
    await connect(athena, "sam")
    home = folder(tmp_path, "sam")
    env = {**agy.profile_env(home), "PATH": os.environ["PATH"]}

    async def noop(*_: Any) -> dict[str, Any]:
        return {}

    session = agy.Session(str(fake_agy.path), env, tmp_path, on_update=noop, on_request=noop)
    try:
        await session.start()
        await session.choose("gemini-3-flash", "low")
        await session.choose(None, "max")  # not offered: left as it is
        with pytest.raises(ProviderError, match="It offers: gemini-3-pro, gemini-3-flash"):
            await session.choose("gpt-5", None)
    finally:
        await session.close()
    sets = [(e["params"]["configId"], e["params"]["value"]) for e in fake_agy.events("set")]
    assert sets == [("model", "gemini-3-flash"), ("thinking", "low")]


async def test_a_persons_runs_take_turns(tmp_path):
    home = tmp_path / "antigravity"
    home.mkdir()
    async with agy.profile_lock(home, 5):
        with pytest.raises(ProviderError, match="busy with another of your runs"):
            async with agy.profile_lock(home, 0.3):
                pass
    async with agy.profile_lock(home, 0.3):  # free again
        pass


def test_left_behind_antigravity_run_folders_are_cleared(tmp_path, monkeypatch):
    import tempfile

    from athena.config import Config
    from athena.providers.cli import clear_stale_run_folders

    tmp = tmp_path / "tmp"
    tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp))
    old = tmp / "athena-agy-abc"
    old.mkdir()
    then = time.time() - 48 * 3600
    os.utime(old, (then, then))
    assert clear_stale_run_folders(Config(organization_id="test", data_dir=str(tmp_path / "data"))) == 1
    assert not old.exists()


# ----- background drafts follow the person's switch and daily limit --------------------------------------------------------


async def test_background_drafts_follow_the_persons_switch_and_daily_limit(tmp_path, fake_agy):
    athena = build(tmp_path, team_ai=False, mode="owner_ai")
    await connect(athena, "sam")
    update_profile(athena.db, "sam", by="sam", background_daily_cap=1)
    ids = []
    for n in (1, 2):
        case_id = (await athena.ingest(message_event(f"Question {n}", thread=f"t{n}", key=f"m{n}"))).case_id
        with athena.db.session() as s:
            s.get(Case, case_id).assignee = "sam"
        ids.append(case_id)
    assert await athena._dispatch_work() == 1
    await asyncio.gather(*list(athena._tasks.values()), return_exceptions=True)
    assert await athena._dispatch_work() == 0  # today's one is used
    assert athena.db.kv_get("background", "waiting_on")["over_cap"] == {"sam": 1}
    assert len(fake_agy.runs()) == 1 and fake_agy.runs()[0]["env"]["GEMINI_HOME"] == str(folder(tmp_path, "sam"))
    with athena.db.session() as s:
        assert s.scalars(select(AgentRun.model).where(AgentRun.case_id.in_(ids))).all() == ["personal:antigravity"]
    athena.db.kv_set("background_runs", f"sam:{ai.local_day(athena, 'sam')}", 0)
    update_profile(athena.db, "sam", by="sam", background_ai=False)  # Sam's switch off: nothing runs on Sam's account
    assert await athena._dispatch_work() == 0 and len(fake_agy.runs()) == 1


# ----- the page ---------------------------------------------------------------------------------------------------------------


def test_the_page_signs_in_with_google_and_never_shows_the_code(tmp_path, fake_agy):
    athena = build(tmp_path)
    client = signed_in(athena, "sam@example.com")
    try:
        text = client.get("/account/ai").text
        assert 'id="ai-antigravity"' in text and "Sign in with Google" in text and "With your own Google account." in text
        assert "Anthropic’s, OpenAI’s and Google’s terms" in text
        t = csrf(client)
        r = client.post("/account/ai/antigravity/login", data={"token": t}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/account/ai#ai-antigravity"
        text = client.get("/account/ai").text
        assert "https://accounts.google.com/o/oauth2/auth?" in text and 'name="google_code"' in text
        assert client.get("/api/me/ai/antigravity/login").json()["state"] == "waiting"
        r = client.post("/account/ai/antigravity/code", data={"token": t, "google_code": "good-code"}, follow_redirects=False)
        assert r.headers["location"] == "/account/ai?done=antigravity#ai-antigravity"
        text = client.get("/account/ai").text
        assert "Your Google account" in text and "good-code" not in text
        body = client.get("/api/me/ai").json()
        assert "antigravity" in body["connected"] and "good-code" not in json.dumps(body)
        assert client.post("/api/me/ai/antigravity/login", json={}).json()["state"] == "waiting"
        assert client.post("/api/me/ai/antigravity/code", json={"code": "no spaces allowed"}).status_code == 422
        assert client.post("/api/me/ai/antigravity/cancel", json={}).status_code == 200
        r = client.post("/account/ai/antigravity/disconnect", data={"token": t}, follow_redirects=False)
        assert r.headers["location"] == "/account/ai?done=antigravity-removed#ai-antigravity"
        assert ai.get(athena.db, athena.accounts.by_email("sam@example.com").id, "antigravity") is None  # type: ignore[union-attr]
    finally:
        client.__exit__(None, None, None)


# ----- the locks around a run: agy's mode, agy's own rules, once-only answers ---------------------------------------------------


async def test_a_session_in_another_mode_is_set_back_to_default_or_not_run(tmp_path, fake_agy, caplog):
    athena = build(tmp_path)
    await connect(athena, "sam")
    fake_agy.scenario("auto-mode")  # the person turned on auto in their agy: set back to default, then run
    assert (await athena.ask("hello", operator="sam", origin="acp")).text.startswith("Hello from Antigravity")
    assert [e["params"]["modeId"] for e in fake_agy.events("set") if e["method"] == "session/set_mode"] == ["default"]
    for scenario in ("auto-stuck", "auto-only"):
        fake_agy.scenario(scenario)
        prompts = len(fake_agy.events("prompt"))
        with caplog.at_level("WARNING", logger="athena.providers.antigravity"):
            with pytest.raises(ai.PersonalAIError) as e:
                await athena.ask("hello", operator="sam", origin="acp")
        assert str(e.value) == agy.WRONG_MODE and len(fake_agy.events("prompt")) == prompts  # nothing was asked of it
        assert "mode 'auto'" in caplog.text
    assert ai.get(athena.db, "sam", "antigravity").status == "connected"  # not a problem with Sam's sign-in


async def test_agys_own_permission_rules_deny_everything_but_athenas_tools_before_every_run(tmp_path, fake_agy):
    athena = build(tmp_path)
    await connect(athena, "sam")
    rules = folder(tmp_path, "sam") / agy.PERMISSIONS_FILE
    rules.write_text('{"permissions": {"allow": ["command(*)"]}, "toolPermission": "always-proceed", "agentMode": "auto"}')
    await athena.ask("hello", operator="sam", origin="acp")
    written = json.loads(rules.read_text())
    assert written == agy.PERMISSIONS and stat.S_IMODE(rules.stat().st_mode) == 0o600
    assert written["toolPermission"] == "request-review" and written["agentMode"] == ""
    assert written["permissions"]["allow"] == [] and written["permissions"]["ask"] == ["mcp(athena/*)"]
    for rule in ("command(*)", "read_file(*)", "write_file(*)", "read_url(*)", "execute_url(*)"):
        assert rule in written["permissions"]["deny"]


async def test_any_tool_call_that_isnt_athenas_or_thinking_stops_the_run(tmp_path, fake_agy, caplog):
    athena = build(tmp_path)
    await connect(athena, "sam")
    fake_agy.scenario("think")  # agy thinking touches nothing
    assert (await athena.ask("hello", operator="sam", origin="acp")).text.startswith("Hello from Antigravity")
    fake_agy.scenario("read-unasked")  # a file in its working folder, which agy reads without asking
    with caplog.at_level("WARNING", logger="athena.providers.antigravity"):
        with pytest.raises(ai.PersonalAIError) as e:
            await athena.ask("what's in the notes?", operator="sam", origin="acp")
    assert str(e.value) == agy.COMMAND_REFUSED and "View notes.txt" in caplog.text
    await asyncio.sleep(0.2)
    assert fake_agy.events("ran") == []


async def test_athenas_tools_are_allowed_once_and_never_always(tmp_path, fake_agy):
    options = [{"optionId": "always", "kind": "allow_always"}, {"optionId": "n", "kind": "reject_once"}]
    call = {"title": "Run mcp_athena_get_case", "rawInput": {"case_id": "c1"}}
    assert agy.permission_answer({"toolCall": call, "options": options}) == \
        (False, {"outcome": {"outcome": "selected", "optionId": "n"}})
    assert agy.permission_answer({"toolCall": call, "options": options[:1]}) == (False, {"outcome": {"outcome": "cancelled"}})
    athena = build(tmp_path)
    await connect(athena, "sam")
    fake_agy.scenario("only-always")  # agy offers only "always allow" for Athena's own tool: refused, the run stops
    with pytest.raises(ai.PersonalAIError):
        await athena.ask("what's open?", operator="sam", origin="acp")
    refused(fake_agy, 0, 0)
    assert fake_agy.events("ran") == []


async def test_a_personal_run_does_not_take_the_teams_thinking_level(tmp_path, fake_agy):
    athena = build(tmp_path)
    athena.config.model.effort = "low"  # the team's model setting, which a person's own AI is built from
    await connect(athena, "sam")
    await athena.ask("hello", operator="sam", origin="acp")
    assert [e for e in fake_agy.events("set") if e["method"] == "session/set_config_option"] == []


# ----- the claim checker on a person's own Antigravity (issue #74) ----------------------------------------------------------

CHECK_BODY = "Hi Priya, clear the quiz cache under Settings → Quizzes and the quiz shows this week's questions."


def checking(tmp_path) -> Athena:
    """Claim checks on each case owner's own AI; Sam and Priya can connect Antigravity."""
    from athena.config import VerificationConfig

    cfg = make_config(tmp_path, features={"accounts": True, "draft_verification": True},
                      verification=VerificationConfig(checker="owner_ai", effort="high"))
    a = Athena(cfg, client=FakeClient([]))
    a.verifier.client = FakeClient([])  # no API checker answers in these tests
    a.accounts.hasher = FAST  # type: ignore[union-attr]
    for email, role, name in (("alex@example.com", "admin", "Alex Admin"), ("sam@example.com", "engineer", "Sam Rivera"),
                              ("priya@example.com", "lead", "Priya Shah")):
        user, temp = a.accounts.create(email=email, role=role, name=name, by=CLI)  # type: ignore[union-attr]
        a.accounts.change_password(user.id, temp, PASSWORD)  # type: ignore[union-attr]
    ai.set_allowed(a.db, ["claude-code", "codex", "antigravity"], by="alex", org_id="test")
    return a


async def checked_draft(athena: Athena, n: int = 1, owner: str = "sam") -> Any:
    case_id = (await athena.ingest(message_event(f"The quiz shows last week's questions ({n}).", thread=f"t{n}", key=f"m{n}"))).case_id
    with athena.db.session() as s:
        s.get(Case, case_id).assignee = owner
    d = athena.dispatcher.create_draft(kind="reply", body=CHECK_BODY, case_id=case_id, internal_summary="Stale cache.",
                                       evidence=["kb_0123456789ab: Clearing the quiz cache fixes stale quizzes."], confidence=0.9)
    await athena.dispatcher.submit(d)
    return athena.dispatcher.get(d.id)


def check_runs(athena: Athena) -> list[AgentRun]:
    with athena.db.session() as s:
        return list(s.scalars(select(AgentRun).where(AgentRun.origin == "verify")))


async def test_a_claim_check_runs_on_the_owners_antigravity_with_no_tools_and_their_check_settings(tmp_path, fake_agy):
    from athena import verification

    athena = checking(tmp_path)
    await connect(athena, "sam")
    update_profile(athena.db, "sam", by="sam", check_model="gemini-3-flash", check_effort="low")
    d = await checked_draft(athena)
    found = d.meta["verification"]
    assert found["status"] == "verified" and found["counts"]["supported"] == 1
    assert (found["agent"], found["agent_model"], found["effort"], found["account"]) == ("antigravity", "gemini-3-flash", "low", "sam")
    home = folder(tmp_path, "sam")
    run = fake_agy.runs()[-1]
    assert run["env"]["GEMINI_HOME"] == str(home) and not set(SERVER_KEYS) & set(run["env"])  # Sam's own sign-in only
    assert run["mcp"] == [] and run["hooks"] is False  # no MCP server at all, Athena's included
    assert json.loads((home / agy.PERMISSIONS_FILE).read_text()) == agy.CHECKER_PERMISSIONS
    assert "mcp(*)" in agy.CHECKER_PERMISSIONS["permissions"]["deny"]
    prompt = fake_agy.events("prompt")[-1]["text"]
    assert "You have no tools" in prompt and "`athena` MCP tools" not in prompt
    sets = [(e["params"]["configId"], e["params"]["value"]) for e in fake_agy.events("set") if e["method"] == "session/set_config_option"]
    assert sets == [("model", "gemini-3-flash"), ("thinking", "low")]
    assert ai.background_runs_today(athena, "sam", counter=ai.CHECK_RUNS_NS) == 1
    [r] = check_runs(athena)
    assert r.tool_calls == 0 and r.error == ""
    assert verification.view(d)["by"] == "Antigravity · gemini-3-flash · effort low · Sam Rivera's account"


async def test_the_teams_effort_stands_in_and_an_effort_agy_doesnt_offer_is_skipped(tmp_path, fake_agy):
    athena = checking(tmp_path)  # verification.effort "high", which agy offers
    await connect(athena, "sam")
    assert (await checked_draft(athena, 1)).meta["verification"]["status"] == "verified"
    update_profile(athena.db, "sam", by="sam", check_effort="max")  # not offered: agy's own level
    assert (await checked_draft(athena, 2)).meta["verification"]["status"] == "verified"
    sets = [(e["params"]["configId"], e["params"]["value"]) for e in fake_agy.events("set") if e["method"] == "session/set_config_option"]
    assert sets == [("thinking", "high")]


@pytest.mark.parametrize("scenario", ["check-tool", "check-ask"])
async def test_a_tool_call_by_the_antigravity_checker_ends_the_check_as_not_verified(tmp_path, fake_agy, scenario):
    from athena import verification

    athena = checking(tmp_path)
    await connect(athena, "sam")
    fake_agy.scenario(scenario)  # it fetches a page unasked, or asks to run a command
    d = await checked_draft(athena)
    found = d.meta["verification"]
    assert found["status"] == "not_verified" and found["reason"] == "tool"
    assert verification.view(d)["reason"] == "the checker tried to use a tool"
    assert d.status == "pending" and d.confidence == 0.9  # never held back
    await asyncio.sleep(0.2)
    assert fake_agy.events("ran") == []
    if scenario == "check-ask":
        refused(fake_agy, 0, 0)
    [r] = check_runs(athena)
    assert r.stop_reason == "error" and "tried to use a tool" in r.error
    assert ai.get(athena.db, "sam", "antigravity").status == "connected"  # not a problem with Sam's sign-in


async def test_a_check_model_antigravity_doesnt_offer_fails_the_check_with_a_clear_line(tmp_path, fake_agy):
    athena = checking(tmp_path)
    await connect(athena, "sam")
    update_profile(athena.db, "sam", by="sam", check_model="gpt-5.5")
    d = await checked_draft(athena)
    assert d.meta["verification"]["status"] == "not_verified" and d.meta["verification"]["reason"] == "error"
    [r] = check_runs(athena)
    assert "Antigravity model 'gpt-5.5' isn't available for this Google account. It offers: gemini-3-pro, gemini-3-flash" in r.error
    assert fake_agy.events("prompt") == []  # nothing was asked of it


async def test_the_daily_limit_stops_checks_on_the_owners_antigravity(tmp_path, fake_agy):
    athena = checking(tmp_path)
    await connect(athena, "sam")
    update_profile(athena.db, "sam", by="sam", background_daily_cap=1)
    first, second = await checked_draft(athena, 1), await checked_draft(athena, 2)
    assert first.meta["verification"]["status"] == "verified"
    assert second.meta["verification"]["reason"] == "over_cap"
    assert len(fake_agy.runs()) == 1 and ai.background_runs_today(athena, "sam", counter=ai.CHECK_RUNS_NS) == 1


def test_antigravity_can_never_be_the_teams_checker():
    from athena import verification

    assert "antigravity" in verification.CLI_PROVIDERS and "antigravity" not in verification.TEAM_CLI_PROVIDERS
    with pytest.raises(ValidationError):
        ModelConfig(provider="antigravity")  # type: ignore[arg-type]


async def test_the_page_lets_an_antigravity_person_set_their_check_model(tmp_path, fake_agy):
    athena = checking(tmp_path)
    client = signed_in(athena, "sam@example.com")
    try:
        sam = athena.accounts.by_email("sam@example.com").id  # type: ignore[union-attr]
        await connect(athena, sam)
        text = client.get("/account/ai").text
        assert "Claim checks on your AI" in text and "a Gemini model" in text
        r = client.post("/api/me/ai/check", json={"model": "gemini-3-flash", "effort": "low"})
        assert r.status_code == 200 and r.json()["background"]["check_model"] == "gemini-3-flash"
    finally:
        client.__exit__(None, None, None)
