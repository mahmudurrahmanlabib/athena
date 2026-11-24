"""An agent of each person's own (Athena): {person} in AGENT_<ID>_COMMAND or _CWD gives every person a process of their
own, started with their account id (Athena's `athena ai-exec --person {person} claude-code -- claude-agent-acp` runs
Claude Code on that person's own sign-in), and AGENT_<ID>_PEOPLE limits who sees and uses it."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from agentwebui import athena as athena_bridge
from agentwebui.config import Agent, ConfigError, load
from agentwebui.server import AGENTS, SETTINGS

from .conftest import FAKE_AGENT, events
from .test_athena_private_chats import as_, athena  # noqa: F401  (the fake Athena with Sam, Kim and Lee)


@pytest.fixture
async def client(settings_for, client_for, athena, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FAKE_MODE", "echo")
    own = Agent("own", "Claude Code", (sys.executable, FAKE_AGENT, "--person", "{person}"),
                str(tmp_path / "people" / "{person}"), people=("sam", "kim@example.com"))
    settings = settings_for(athena_url=str(athena.make_url("")).rstrip("/"), auth_mode="athena",
                            files_roots=(str(tmp_path),))
    settings = type(settings)(**{**settings.__dict__, "agents": (*settings.agents, own)})
    return await client_for(settings)


async def agent_ids(client) -> list[str]:
    return [a["id"] for a in (await (await client.get("/api/config")).json())["agents"]]


async def test_only_the_people_it_names_see_or_use_it(client):
    await as_(client, "lee@example.com")
    assert await agent_ids(client) == ["fake"]
    refused = await client.post("/api/chats", json={"target": "agent:own"})
    assert refused.status == 422
    assert (await client.get("/api/agents/own/options")).status == 404
    await as_(client, "sam@example.com")  # named by account id
    assert await agent_ids(client) == ["fake", "own"]
    await as_(client, "kim@example.com")  # named by email
    assert await agent_ids(client) == ["fake", "own"]


async def test_each_person_runs_their_own_process_in_their_own_folder(client, tmp_path):
    for email, person in (("sam@example.com", "sam"), ("kim@example.com", "kim")):
        await as_(client, email)
        response = await client.post("/api/chats", json={"target": "agent:own", "title": person})
        assert response.status == 201
        chat = await response.json()
        assert chat["cwd"] == str((tmp_path / "people" / person).resolve()) and Path(chat["cwd"]).is_dir()
        said = await events(await client.post(f"/api/chats/{chat['id']}/messages", json={"text": f"hi from {person}"}))
        reply = next(e["message"] for e in said if e["type"] == "message")
        assert f"hi from {person}" in reply["content"] and not reply["meta"].get("error"), said
    processes = client.app[AGENTS].processes
    assert processes["own@sam"].spec.command[-1] == "sam" and processes["own@kim"].spec.command[-1] == "kim"
    assert processes["own@sam"].running and processes["own@kim"].running
    assert processes["own"].proc is None  # the template itself never runs
    assert "own@lee" not in processes


async def test_someone_it_doesnt_name_cant_continue_a_copy_of_its_chat(client):
    await as_(client, "sam@example.com")
    chat = await (await client.post("/api/chats", json={"target": "agent:own", "title": "Sam's"})).json()
    assert (await client.put(f"/api/chats/{chat['id']}/shares", json={"people": ["lee"]})).status == 200
    await as_(client, "lee@example.com")
    copy = await (await client.post(f"/api/chats/{chat['id']}/clone", json={})).json()
    refused = await client.post(f"/api/chats/{copy['id']}/messages", json={"text": "hello"})
    assert refused.status == 403 and "isn't available to you" in (await refused.json())["error"]
    assert "own@lee" not in client.app[AGENTS].processes


def test_its_menu_is_each_persons_and_it_is_never_taken_for_athena(client):
    settings = client.app[SETTINGS]
    assert not athena_bridge.shared_menu(client.app, "own") and athena_bridge.shared_menu(client.app, "fake")
    athena_like = Agent("claude", "Claude Code", ("/opt/athena/bin/athena", "ai-exec", "--person", "{person}",
                                                  "claude-code", "--", "claude-agent-acp"), "/work")
    plain = Agent("athena", "Athena", ("/opt/athena/bin/athena", "acp"), "/work")
    assert athena_bridge.athena_agents(type(settings)(agents=(athena_like, plain))) == ("athena",)


def test_settings(tmp_path):
    env = {"AUTH_MODE": "athena", "ATHENA_URL": "http://athena:8088",
           "AGENT_CLAUDE_COMMAND": "athena ai-exec --person {person} claude-code -- claude-agent-acp",
           "AGENT_CLAUDE_CWD": "/work/people/{person}", "AGENT_CLAUDE_PEOPLE": " Sam , kim@Example.com,"}
    agent = load(tmp_path / "none.env", env).agent("claude")
    assert agent.per_person and agent.people == ("sam", "kim@example.com")
    assert agent.allows("sam") and agent.allows("kim", "KIM@example.com") and not agent.allows("lee", "lee@x.com")
    assert not agent.allows(None)
    mine = agent.for_person("mahmudur.rahman-2")
    assert mine.command[3] == "mahmudur.rahman-2" and mine.cwd == "/work/people/mahmudur.rahman-2"
    for bad in ("", "..", "../etc", "a/b", "a b"):
        with pytest.raises(ValueError):
            agent.for_person(bad)
    assert Agent("x", "X", ("x",), "/w").allows(None)  # no PEOPLE: everyone
    with pytest.raises(ConfigError, match="AUTH_MODE=athena"):
        load(tmp_path / "none.env", {"AGENT_X_COMMAND": "x --as {person}"})
    with pytest.raises(ConfigError, match="AUTH_MODE=athena"):
        load(tmp_path / "none.env", {"AGENT_X_COMMAND": "x", "AGENT_X_PEOPLE": "sam"})
