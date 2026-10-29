"""Agent Client Protocol (ACP) server: drive Athena from Zed, JetBrains, or any ACP client.

JSON-RPC 2.0 over stdio, newline-delimited. Athena is the Agent; the editor or console is the Client.
L3+ tool calls surface as `session/request_permission`, so the client becomes an approval surface.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from .. import __version__
from ..brain import BrainUnavailable
from ..config import McpServerConfig
from ..connectors.mcp import McpConnection
from ..dispatch import DispatchError
from ..reports import daily_briefing
from ..tooling import Tool
from ..tools import case_snapshot

log = logging.getLogger("athena.acp")

PROTOCOL_VERSION = 1
ReadLine = Callable[[], Awaitable[bytes]]
Write = Callable[[bytes], Awaitable[None]]

COMMANDS = [
    ("inbox", "Open cases that need attention", None),
    ("approvals", "Drafts waiting for approval", None),
    ("approve", "Approve a draft as the ACP operator", "draft_id [revision]"),
    ("reject", "Reject a draft with a note", "draft_id note"),
    ("case", "Show a case record", "case_id"),
    ("work", "Have Athena work a case now", "case_id"),
    ("tick", "Run one proactive cycle (poll, supervise, work)", None),
    ("briefing", "Today's briefing from operational records", None),
]


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code, self.message, self.data = code, message, data


@dataclass
class AcpSession:
    id: str
    cwd: str
    history: list[Any] = field(default_factory=list)
    cancel: asyncio.Event = field(default_factory=asyncio.Event)
    mcp: list[McpConnection] = field(default_factory=list)
    tools: list[Tool] = field(default_factory=list)
    busy: bool = False


class _AcpListener:
    def __init__(self, server: AcpServer, session_id: str):
        self.server, self.sid = server, session_id
        self.current_call: str | None = None
        self.current_tool: dict[str, Any] = {}

    async def _update(self, update: dict[str, Any]) -> None:
        await self.server.notify("session/update", {"sessionId": self.sid, "update": update})

    async def thought(self, text: str) -> None:
        await self._update({"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": text}})

    async def text(self, text: str) -> None:
        await self._update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}})

    async def tool_start(self, call_id: str, tool: Tool | None, name: str, tool_input: dict[str, Any]) -> None:
        self.current_call = call_id
        self.current_tool = {"title": _title(name, tool_input), "kind": tool.kind if tool else "other", "rawInput": tool_input}
        await self._update({"sessionUpdate": "tool_call", "toolCallId": call_id, "status": "in_progress", **self.current_tool})

    async def tool_end(self, call_id: str, name: str, output: str, is_error: bool) -> None:
        await self._update({"sessionUpdate": "tool_call_update", "toolCallId": call_id,
                            "status": "failed" if is_error else "completed",
                            "content": [{"type": "content", "content": {"type": "text", "text": output[:6000]}}]})


def _title(name: str, tool_input: dict[str, Any]) -> str:
    hint = tool_input.get("case_id") or tool_input.get("query") or tool_input.get("target") or tool_input.get("incident_id") or ""
    return f"{name.replace('_', ' ')}{f' · {hint}' if hint else ''}"[:120]


class AcpServer:
    def __init__(self, athena: Any, read_line: ReadLine, write: Write):
        self.athena = athena
        self.read_line = read_line
        self.write = write
        self.sessions: dict[str, AcpSession] = {}
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._next_id = 0
        self._wlock = asyncio.Lock()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._counter = 0

    # ----- transport --------------------------------------------------------------

    async def send(self, obj: dict[str, Any]) -> None:
        data = (json.dumps(obj, default=str, separators=(",", ":")) + "\n").encode()
        async with self._wlock:
            await self.write(data)

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        await self.send({"jsonrpc": "2.0", "method": method, "params": params})

    async def request(self, method: str, params: dict[str, Any]) -> Any:
        self._next_id += 1
        rid = self._next_id
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        await self.send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        try:
            return await fut
        finally:
            self._pending.pop(rid, None)

    async def serve(self) -> None:
        while True:
            line = await self.read_line()
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                await self.send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
                continue
            if "method" in msg:
                task = asyncio.create_task(self._dispatch(msg))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            elif "id" in msg and msg["id"] in self._pending:
                fut = self._pending[msg["id"]]
                if not fut.done():
                    if "error" in msg:
                        fut.set_exception(RpcError(msg["error"].get("code", -32000), msg["error"].get("message", "client error")))
                    else:
                        fut.set_result(msg.get("result"))
        for task in list(self._tasks):
            task.cancel()
        for s in self.sessions.values():
            for conn in s.mcp:
                await conn.close()

    async def _dispatch(self, msg: dict[str, Any]) -> None:
        method, params, rid = msg["method"], msg.get("params") or {}, msg.get("id")
        handler = {
            "initialize": self.initialize,
            "authenticate": self.authenticate,
            "session/new": self.session_new,
            "session/prompt": self.session_prompt,
            "session/cancel": self.session_cancel,
        }.get(method)
        try:
            if handler is None:
                raise RpcError(-32601, f"method not found: {method}")
            result = await handler(params)
            if rid is not None:
                await self.send({"jsonrpc": "2.0", "id": rid, "result": result if result is not None else {}})
            if method == "session/new":
                await self._advertise_commands(result["sessionId"])
        except RpcError as e:
            if rid is not None:
                await self.send({"jsonrpc": "2.0", "id": rid, "error": {"code": e.code, "message": e.message, "data": e.data}})
        except Exception as e:
            log.exception("ACP %s failed", method)
            if rid is not None:
                await self.send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32603, "message": f"{type(e).__name__}: {e}"}})

    # ----- protocol methods ---------------------------------------------------------

    async def initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "agentCapabilities": {
                "loadSession": False,
                "promptCapabilities": {"image": False, "audio": False, "embeddedContext": True},
                "mcpCapabilities": {"http": True, "sse": False},
            },
            "agentInfo": {"name": "athena", "title": "Athena — proactive support agent", "version": __version__},
            "authMethods": [],
        }

    async def authenticate(self, params: dict[str, Any]) -> dict[str, Any]:
        return {}

    async def session_new(self, params: dict[str, Any]) -> dict[str, Any]:
        self._counter += 1
        sid = f"athena-{self._counter}-{id(self) % 100000}"
        session = AcpSession(id=sid, cwd=params.get("cwd", ""))
        level = self.athena.config.acp_client_mcp_level
        for spec in params.get("mcpServers") or []:
            cfg = McpServerConfig(
                name=spec.get("name", "client"), command=spec.get("command"), args=spec.get("args") or [],
                env={e["name"]: e["value"] for e in spec.get("env") or []},
                url=spec.get("url") if spec.get("type") == "http" else None,
                headers={h["name"]: h["value"] for h in spec.get("headers") or []}, level=level,
            )
            conn = McpConnection(cfg)
            try:
                await conn.open()
                session.mcp.append(conn)
                session.tools += conn.as_tools()
            except Exception as e:
                log.warning("client MCP server %s unavailable: %s", cfg.name, e)
        self.sessions[sid] = session
        return {"sessionId": sid}

    async def _advertise_commands(self, sid: str) -> None:
        cmds = [{"name": n, "description": d, **({"input": {"hint": h}} if h else {})} for n, d, h in COMMANDS]
        await self.notify("session/update", {"sessionId": sid, "update": {"sessionUpdate": "available_commands_update",
                                                                            "availableCommands": cmds}})

    async def session_cancel(self, params: dict[str, Any]) -> None:
        session = self.sessions.get(params.get("sessionId", ""))
        if session is not None:
            session.cancel.set()

    async def session_prompt(self, params: dict[str, Any]) -> dict[str, Any]:
        session = self.sessions.get(params.get("sessionId", ""))
        if session is None:
            raise RpcError(-32602, "unknown session")
        if session.busy:
            raise RpcError(-32000, "a prompt is already running in this session")
        text = _prompt_text(params.get("prompt") or [])
        session.busy = True
        session.cancel = asyncio.Event()
        listener = _AcpListener(self, session.id)
        try:
            if text.startswith("/"):
                return {"stopReason": await self._command(session, text, listener)}
            try:
                result = await self.athena.ask(
                    text, history=session.history, listener=listener, cancel=session.cancel,
                    permission=lambda tool, tool_input: self._permission(session, listener, tool, tool_input),
                    extra_tools=session.tools, origin="acp",
                )
            except BrainUnavailable as e:
                await listener.text(f"Athena can't reach Claude: {e}. Slash commands still work (/inbox, /approvals, ...).")
                return {"stopReason": "end_turn"}
            session.history = _seal(result.messages)
            return {"stopReason": result.stop_reason if result.stop_reason in
                    ("end_turn", "max_tokens", "max_turn_requests", "refusal", "cancelled") else "end_turn"}
        finally:
            session.busy = False

    async def _permission(self, session: AcpSession, listener: _AcpListener, tool: Tool, tool_input: dict[str, Any]) -> str:
        if session.cancel.is_set():
            return "cancelled"
        result = await self.request("session/request_permission", {
            "sessionId": session.id,
            "toolCall": {"toolCallId": listener.current_call or "call", **listener.current_tool,
                         "title": f"L{tool.level} · {listener.current_tool.get('title', tool.name)}"},
            "options": [
                {"optionId": "allow", "name": "Allow once", "kind": "allow_once"},
                {"optionId": "reject", "name": "Reject", "kind": "reject_once"},
            ],
        })
        outcome = (result or {}).get("outcome") or {}
        if outcome.get("outcome") == "selected" and outcome.get("optionId") == "allow":
            return "allow"
        return "cancelled" if outcome.get("outcome") == "cancelled" else "reject"

    # ----- slash commands (deterministic: approvals never go through the model) --------

    async def _command(self, session: AcpSession, text: str, listener: _AcpListener) -> str:
        athena = self.athena
        name, _, rest = text[1:].partition(" ")
        args = rest.split()
        operator = next((r for r in athena.config.reviewers if r.acp), None)
        say = listener.text
        try:
            if name == "inbox":
                cases, incidents = athena.attention_queue()
                lines = [f"- `{c.id}` [{c.severity}] {c.title} — {c.status}" for c in cases[:30]]
                lines += [f"- `{i.id}` incident: {i.title} — {i.status}" for i in incidents]
                await say("Needs attention:\n" + ("\n".join(lines) if lines else "nothing right now."))
            elif name == "approvals":
                drafts = athena.dispatcher.pending()
                if not drafts:
                    await say("No drafts waiting.")
                for d in drafts:
                    await say(f"**{d.id}** r{d.revision} · {d.kind} · L{d.required_level} · case `{d.case_id}`\n"
                              f"> {d.internal_summary or '-'}\n\n{d.body}\n\n`/approve {d.id} {d.revision}`\n\n---\n")
            elif name in ("approve", "reject"):
                if operator is None:
                    raise DispatchError("no reviewer has `acp: true` in athena.yaml, so ACP can't approve")
                if not args:
                    raise DispatchError(f"usage: /{name} <draft_id> ...")
                if name == "approve":
                    d = athena.dispatcher.get(args[0])
                    rev = int(args[1]) if len(args) > 1 else (d.revision if d else 0)
                    d = await athena.dispatcher.approve(args[0], operator.id, revision=rev, via="acp")
                    await say(f"Approved {d.id} r{d.revision} as {operator.id}: now **{d.status}**.")
                else:
                    await athena.dispatcher.reject(args[0], operator.id, note=" ".join(args[1:]), via="acp")
                    await say(f"Rejected {args[0]}. Athena will rework it on the next cycle.")
            elif name == "case":
                await say("```json\n" + json.dumps(case_snapshot(athena, args[0]), indent=1, default=str)[:15000] + "\n```")
            elif name == "work":
                result = await athena.work_case(args[0], listener=listener)
                return "end_turn" if result is None else result.stop_reason
            elif name == "tick":
                stats = await athena.tick(wait=True, force_poll=True)
                await say(f"Cycle complete: {stats}")
            elif name == "briefing":
                await say(daily_briefing(athena))
            else:
                await say("Commands: " + ", ".join(f"/{n}" for n, _, _ in COMMANDS))
        except (DispatchError, ValueError, IndexError) as e:
            await say(f"Couldn't do that: {e}")
        return "end_turn"


def _prompt_text(blocks: list[dict[str, Any]]) -> str:
    parts = []
    for b in blocks:
        t = b.get("type")
        if t == "text":
            parts.append(b.get("text", ""))
        elif t == "resource_link":
            parts.append(f"[linked: {b.get('name') or ''} {b.get('uri')}]")
        elif t == "resource":
            res = b.get("resource") or {}
            if "text" in res:
                parts.append(f"<resource uri=\"{res.get('uri', '')}\">\n{res['text']}\n</resource>")
    return "\n\n".join(p for p in parts if p).strip()


def _seal(messages: list[Any]) -> list[Any]:
    """Keep history valid after a cancel: every tool_use needs a tool_result."""
    if not messages:
        return messages
    last = messages[-1]
    if last.get("role") == "assistant":
        pending = [b for b in last["content"] if getattr(b, "type", None) == "tool_use"]
        if pending:
            messages.append({"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": b.id, "content": "Cancelled by the operator.", "is_error": True} for b in pending]})
    return messages


async def serve_stdio(athena: Any, *, proactive: bool = False) -> None:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=32 * 1024 * 1024)
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    w_transport, w_protocol = await loop.connect_write_pipe(asyncio.streams.FlowControlMixin, sys.stdout)
    writer = asyncio.StreamWriter(w_transport, w_protocol, reader, loop)

    async def write(data: bytes) -> None:
        writer.write(data)
        await writer.drain()

    await athena.start()
    stop = asyncio.Event()
    background = asyncio.create_task(athena.run_forever(stop)) if proactive else None
    try:
        await AcpServer(athena, reader.readline, write).serve()
    finally:
        stop.set()
        if background:
            await background
        await athena.stop()
