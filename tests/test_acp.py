from __future__ import annotations

import asyncio
import json
from typing import Any

from athena.acp.server import AcpServer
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

    rid = pipe.send("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": f"/approve {d.id} {d.revision}"}]})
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
