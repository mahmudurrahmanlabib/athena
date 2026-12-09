from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

from sqlalchemy import select

from athena.acp import server as acp_server
from athena.acp.server import AcpServer
from athena.db import AuditEvent
from athena.tooling import Tool, schema

from conftest import FakeClient, message_event, response, text_block, tool_block


class Pipe:
    """An in-memory ACP client: feeds lines to the server and collects what it writes."""

    def __init__(self) -> None:
        self.inbox: asyncio.Queue[bytes] = asyncio.Queue()
        self.out: list[dict[str, Any]] = []
        self.new_output = asyncio.Event()
        self._id = 0

    async def read_line(self) -> bytes:
        return await self.inbox.get()

    async def write(self, data: bytes) -> None:
        self.out.append(json.loads(data))
        self.new_output.set()

    def send(self, method: str, params: dict[str, Any]) -> int:
        self._id += 1
        self.inbox.put_nowait((json.dumps({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params}) + "\n").encode())
        return self._id

    def reply(self, rid: int, result: dict[str, Any]) -> None:
        self.inbox.put_nowait((json.dumps({"jsonrpc": "2.0", "id": rid, "result": result}) + "\n").encode())

    async def wait_for(self, pred, timeout: float = 5.0) -> dict[str, Any]:
        async def loop() -> dict[str, Any]:
            while True:
                for m in self.out:
                    if pred(m):
                        return m
                self.new_output.clear()
                await self.new_output.wait()

        return await asyncio.wait_for(loop(), timeout)


async def _start(athena):
    pipe = Pipe()
    server = AcpServer(athena, pipe.read_line, pipe.write)
    task = asyncio.create_task(server.serve())
    rid = pipe.send("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
    init = await pipe.wait_for(lambda m: m.get("id") == rid)
    rid = pipe.send("session/new", {"cwd": "/tmp", "mcpServers": []})
    sid = (await pipe.wait_for(lambda m: m.get("id") == rid))["result"]["sessionId"]
    return pipe, task, init, sid


async def test_handshake_and_commands(athena):
    pipe, task, init, sid = await _start(athena)
    assert init["result"]["protocolVersion"] == 1
    assert init["result"]["agentInfo"]["name"] == "athena"
    cmds = await pipe.wait_for(lambda m: m.get("method") == "session/update"
                               and m["params"]["update"]["sessionUpdate"] == "available_commands_update")
    assert {"approve", "inbox", "approvals"} <= {c["name"] for c in cmds["params"]["update"]["availableCommands"]}
    task.cancel()


async def test_operator_approves_from_the_editor(athena, channel):
    case_id = (await athena.ingest(message_event())).case_id
    d = athena.dispatcher.create_draft(kind="reply", body="Fixed on our side.", case_id=case_id)
    pipe, task, _, sid = await _start(athena)

    rid = pipe.send("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "/approvals"}]})
    done = await pipe.wait_for(lambda m: m.get("id") == rid)
    assert done["result"]["stopReason"] == "end_turn"
    chunks = [m["params"]["update"]["content"]["text"] for m in pipe.out
              if m.get("method") == "session/update" and m["params"]["update"]["sessionUpdate"] == "agent_message_chunk"]
    assert any(d.id in c for c in chunks)

    rid = pipe.send("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": f"/approve {d.id} {d.revision} {d.content_hash[:16]}"}]})
    await pipe.wait_for(lambda m: m.get("id") == rid)
    assert athena.dispatcher.get(d.id).status == "sent"
    assert channel.sent[-1].body == "Fixed on our side."
    task.cancel()


async def test_privileged_tool_asks_permission_over_acp(athena):
    ran = []

    async def flush_cache(i, ctx):
        ran.append(i["site"])
        return "cache flushed"

    athena.toolbox.register(Tool("flush_cache", "Flush a site's page cache.", schema({"site": {"type": "string"}}, ["site"]),
                                 flush_cache, level=4, kind="execute"))
    athena.brain.provider._client = FakeClient([
        response(tool_block("flush_cache", {"site": "shop.example.com"}, "call_9")),
        response(text_block("Flushed the cache.")),
    ])
    pipe, task, _, sid = await _start(athena)
    rid = pipe.send("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "flush the cache on shop"}]})

    ask = await pipe.wait_for(lambda m: m.get("method") == "session/request_permission")
    assert ask["params"]["toolCall"]["toolCallId"] == "call_9"
    assert {o["kind"] for o in ask["params"]["options"]} == {"allow_once", "reject_once"}
    pipe.reply(ask["id"], {"outcome": {"outcome": "selected", "optionId": "allow"}})

    done = await pipe.wait_for(lambda m: m.get("id") == rid)
    assert done["result"]["stopReason"] == "end_turn"
    assert ran == ["shop.example.com"]
    statuses = [m["params"]["update"].get("status") for m in pipe.out if m.get("method") == "session/update"
                and m["params"]["update"]["sessionUpdate"] in ("tool_call", "tool_call_update")]
    assert statuses == ["in_progress", "completed"]
    task.cancel()


async def test_rejected_permission_does_not_run(athena):
    ran = []

    async def flush_cache(i, ctx):
        ran.append(1)
        return "x"

    athena.toolbox.register(Tool("flush_cache", "Flush cache.", schema({}), flush_cache, level=4))
    athena.brain.provider._client = FakeClient([response(tool_block("flush_cache", {})), response(text_block("Okay, I won't."))])
    pipe, task, _, sid = await _start(athena)
    rid = pipe.send("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "flush"}]})
    ask = await pipe.wait_for(lambda m: m.get("method") == "session/request_permission")
    pipe.reply(ask["id"], {"outcome": {"outcome": "selected", "optionId": "reject"}})
    await pipe.wait_for(lambda m: m.get("id") == rid)
    assert ran == []
    task.cancel()


async def test_a_session_is_its_first_persons(athena):
    """The chat app names the signed-in person on every prompt. A chat is its first named person's: a prompt naming
    someone else, or nobody, is refused in one line and runs nothing. An editor's session (nobody named) stays open."""
    athena.brain.provider._client = FakeClient([response(text_block("Editor answer.")), response(text_block("Second."))])

    def said(pipe) -> list[str]:
        return [m["params"]["update"]["content"]["text"] for m in pipe.out if m.get("method") == "session/update"
                and m["params"]["update"].get("sessionUpdate") == "agent_message_chunk"]

    async def prompt(pipe, sid: str, text: str, person: str | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {"sessionId": sid, "prompt": [{"type": "text", "text": text}]}
        if person:
            params["_meta"] = {"athena": {"person": person}}
        rid = pipe.send("session/prompt", params)
        return (await pipe.wait_for(lambda m: m.get("id") == rid, timeout=30))["result"]

    pipe, task, _, editor = await _start(athena)
    rid = pipe.send("session/new", {"cwd": "/tmp", "mcpServers": [], "_meta": {"athena": {"person": "agent"}}})
    agents = (await pipe.wait_for(lambda m: m.get("id") == rid))["result"]["sessionId"]
    for who in ("junior", None):  # someone else, or nobody, in agent's chat
        assert (await prompt(pipe, agents, "/approvals", who))["stopReason"] == "end_turn"
        assert said(pipe)[-1] == "This chat belongs to someone else."
        assert (await prompt(pipe, agents, "what's waiting?", who))["stopReason"] == "end_turn"
        assert said(pipe)[-1] == "This chat belongs to someone else."
    assert athena.brain.provider._client.requests == []  # nothing ran
    # The editor's session, named by nobody, answers with nobody named...
    await prompt(pipe, editor, "what's waiting?")
    assert said(pipe)[-1] == "Editor answer."
    # ...until a person speaks in it: from then on it is theirs.
    await prompt(pipe, editor, "hi", "agent")
    assert said(pipe)[-1] != "This chat belongs to someone else."
    await prompt(pipe, editor, "hi", "junior")
    assert said(pipe)[-1] == "This chat belongs to someone else."
    task.cancel()


def _flush_tool(athena, ran: list[str]) -> None:
    async def flush_cache(i, ctx):
        ran.append(i.get("site", ""))
        return "cache flushed"

    athena.toolbox.register(Tool("flush_cache", "Flush a site's page cache.", schema({"site": {"type": "string"}}),
                                 flush_cache, level=4, kind="execute"))


async def test_cancel_ends_a_waiting_approval(athena):
    """Stopping a reply while its approval card waits ends the reply, runs nothing, and frees the chat."""
    ran: list[str] = []
    _flush_tool(athena, ran)
    athena.brain.provider._client = FakeClient([
        response(tool_block("flush_cache", {"site": "shop.example.com"}, "call_1")),
        response(text_block("Stopped.")),
        response(text_block("Next answer.")),
    ])
    pipe, task, _, sid = await _start(athena)
    rid = pipe.send("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "flush the cache"}]})
    await pipe.wait_for(lambda m: m.get("method") == "session/request_permission")
    pipe.send("session/cancel", {"sessionId": sid})
    await pipe.wait_for(lambda m: m.get("id") == rid)
    assert ran == []
    rid = pipe.send("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "and now?"}]})
    done = await pipe.wait_for(lambda m: m.get("id") == rid)
    assert "error" not in done  # not "a prompt is already running in this session"
    with athena.db.session() as s:
        assert s.scalars(select(AuditEvent).where(AuditEvent.action == "permission.cancelled")).one()
    task.cancel()


async def test_an_unanswered_approval_expires(athena, monkeypatch):
    """A card nobody answers is "not allowed" once its time is up: the tool never runs and the chat is free again."""
    monkeypatch.setattr(acp_server, "PERMISSION_SECONDS", 0.05)
    ran: list[str] = []
    _flush_tool(athena, ran)
    athena.brain.provider._client = FakeClient([
        response(tool_block("flush_cache", {"site": "shop.example.com"}, "call_1")),
        response(text_block("Nobody answered, so I left it.")),
        response(text_block("Next answer.")),
    ])
    pipe, task, _, sid = await _start(athena)
    rid = pipe.send("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "flush the cache"}]})
    ask = await pipe.wait_for(lambda m: m.get("method") == "session/request_permission")
    done = await pipe.wait_for(lambda m: m.get("id") == rid)
    assert done["result"]["stopReason"] == "end_turn" and ran == []
    pipe.reply(ask["id"], {"outcome": {"outcome": "selected", "optionId": "allow"}})  # too late: ignored
    rid = pipe.send("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "and now?"}]})
    assert "error" not in await pipe.wait_for(lambda m: m.get("id") == rid)
    assert ran == []
    with athena.db.session() as s:
        assert s.scalars(select(AuditEvent).where(AuditEvent.action == "permission.expired")).one()
    task.cancel()


async def test_idle_empty_sessions_are_dropped(athena, monkeypatch):
    """A session nobody prompted (the chat app asking for the model menu) is dropped once idle, and the oldest such go
    beyond the cap; a session that has had a prompt is a chat and stays."""
    clock = [1000.0]
    monkeypatch.setattr(acp_server, "time", SimpleNamespace(monotonic=lambda: clock[0]))  # this module's clock only
    athena.brain.provider._client = FakeClient([response(text_block("Hello."))])
    pipe, task, _, chat = await _start(athena)

    async def new() -> str:
        clock[0] += 1
        rid = pipe.send("session/new", {"cwd": "/tmp", "mcpServers": []})
        return (await pipe.wait_for(lambda m: m.get("id") == rid))["result"]["sessionId"]

    async def known(sid: str) -> bool:
        rid = pipe.send("session/set_config_option", {"sessionId": sid, "configId": "model", "value": "no-such-model"})
        return (await pipe.wait_for(lambda m: m.get("id") == rid))["error"]["message"] != "unknown session"

    rid = pipe.send("session/prompt", {"sessionId": chat, "prompt": [{"type": "text", "text": "hi"}]})
    await pipe.wait_for(lambda m: m.get("id") == rid)
    menu = await new()
    clock[0] += acp_server.IDLE_EMPTY_SECONDS
    fresh = await new()
    assert not await known(menu) and await known(chat) and await known(fresh)

    monkeypatch.setattr(acp_server, "MAX_SESSIONS", 3)
    later = [await new() for _ in range(3)]
    assert not await known(fresh) and not await known(later[0])  # the least recently used went first
    assert await known(chat) and await known(later[1]) and await known(later[2])
    task.cancel()
