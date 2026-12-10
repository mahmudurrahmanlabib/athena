"""Agent Client Protocol (ACP) server: drive Athena from Zed, JetBrains, or any ACP client.

JSON-RPC 2.0 over stdio, newline-delimited. Athena is the Agent; the editor or console is the Client.
L3+ tool calls surface as `session/request_permission`, so the client becomes an approval surface.

A session that names a person (`_meta: {"athena": {"person": "<account id>"}}` on session/new or session/prompt, as
Athena's chat app does) is that person's chat: its model menu lists only their own Claude Code and Codex
(ai_connections.py) and it never runs on the team's AI. Without a person (an editor on the operator's machine) the
menu is the team's models.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from .. import __version__
from .. import ai_connections as personal_ai
from ..brain import BrainUnavailable, history_text
from ..commands import COMMANDS, run_command
from ..config import McpServerConfig
from ..connectors.mcp import McpConnection
from ..tooling import Tool

log = logging.getLogger("athena.acp")

PROTOCOL_VERSION = 1
# How the model menu groups models, by provider.
PROVIDER_GROUPS = {"anthropic": "Anthropic API", "openrouter": "OpenRouter", "openai": "OpenAI-compatible",
                   "claude-code": "Claude account", "codex": "ChatGPT account",
                   "antigravity": "Google account"}
MAX_CARRY = 24_000  # characters of an earlier conversation carried over when the model changes
# The chat app opens a session just to read the model menu, and an editor may open one it never uses. A session never
# prompted is dropped this long after it was last touched, and beyond MAX_SESSIONS the least recently touched of them
# go first. A session that has had a prompt is a chat, and stays.
IDLE_EMPTY_SECONDS = 30 * 60
MAX_SESSIONS = 200
# An approval card nobody answers ends as "not allowed" after this (the chat app's card says so: 10 min).
PERMISSION_SECONDS = 10 * 60
ReadLine = Callable[[], Awaitable[bytes]]
Write = Callable[[bytes], Awaitable[None]]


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
    model_id: str | None = None  # None = the default model
    person: str | None = None  # the chat app's signed-in person: their chat runs only on their own AI
    prompted: bool = False  # it has had a prompt: a chat, never dropped as idle
    last_used: float = field(default_factory=lambda: time.monotonic())
    # A conversation held by a model the operator switched away from: replayed as text to the next one.
    carry: list[tuple[str, str]] = field(default_factory=list)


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
            "session/set_config_option": self.session_set_config_option,
            "session/set_model": self.session_set_model,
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
        await self._tidy()
        self._counter += 1
        sid = f"athena-{self._counter}-{id(self) % 100000}"
        session = AcpSession(id=sid, cwd=params.get("cwd", ""))
        person = _person(params)
        if person is not None:  # a person's chat: it starts on their own AI (their connected Claude Code, else Codex)
            session.person, session.model_id = person, personal_ai.own_model(self.athena, person)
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
        return {"sessionId": sid, "configOptions": self._config_options(session)}

    async def _tidy(self) -> None:
        """Drop the sessions nobody prompted: those untouched for IDLE_EMPTY_SECONDS, and the least recently touched
        beyond MAX_SESSIONS (one place is kept for the session being opened). Their MCP connections are closed."""
        now = time.monotonic()
        spare = sorted((s for s in self.sessions.values() if not s.prompted and not s.busy), key=lambda s: s.last_used)
        idle = [s for s in spare if now - s.last_used >= IDLE_EMPTY_SECONDS]
        over = len(self.sessions) - len(idle) - (MAX_SESSIONS - 1)
        if over > 0:
            idle += spare[len(idle):len(idle) + over]
        for session in idle:
            self.sessions.pop(session.id, None)
            for conn in session.mcp:
                try:
                    await conn.close()
                except Exception as e:  # a server that is already gone is closed enough
                    log.warning("closing an MCP server of idle session %s: %s", session.id, e)

    def _config_options(self, session: AcpSession) -> list[dict[str, Any]]:
        """The model menu (ACP `configOptions`). A person's chat: only their own Claude Code and Codex. Otherwise the
        team's models, grouped by provider when there is more than one."""
        brain = self.athena.brain
        if session.person is not None:
            return [{"id": "model", "name": "Model", "category": "model", "type": "select",
                     "description": "Your own Claude Code or Codex, connected in Connect your AI. Only your own work "
                                    "uses it: your chats, and drafts for the tickets you own.",
                     "currentValue": session.model_id or personal_ai.own_model(self.athena, session.person),
                     "options": self._own_choices()}]
        groups: dict[str, list[dict[str, str]]] = {}
        for m in brain.menu():
            notes = [m["name"] or m["provider"]]
            if not m["available"]:
                notes.append(f"unavailable: {m['reason']}")
            elif not m["approvals_in_chat"]:
                notes.append("L3+ actions are queued as drafts")
            group = PROVIDER_GROUPS.get(m["provider"], m["provider"])
            groups.setdefault(group, []).append({"value": m["id"], "name": m["label"], "description": " · ".join(notes)})
        options: list[dict[str, Any]] = (
            [{"group": g, "name": g, "options": opts} for g, opts in groups.items()] if len(groups) > 1
            else next(iter(groups.values())))
        return [{"id": "model", "name": "Model", "category": "model", "type": "select",
                 "description": "The model Athena thinks with in this conversation. Background work always uses the "
                                "team's AI, never anyone's own.",
                 "currentValue": session.model_id or brain.default_id, "options": options}]

    def _own_choices(self) -> list[dict[str, str]]:
        """Claude Code and Codex, as an Admin allows them (both, marked turned off, when an Admin allows neither, so
        the menu still says why). The same for everyone: whether each is connected is the person's own business (the
        chat app shows it from GET /api/me/ai, and a run that can't use it says how to connect it)."""
        ok = personal_ai.allowed(self.athena.db)
        out = []
        for name in ok or personal_ai.PERSONAL:
            mid = personal_ai.model_id_for(name)
            provider = self.athena.brain.provider_for(mid)
            notes = [personal_ai.PLANS[name]]
            if name not in ok:
                notes.append("turned off by an Admin")
            elif not provider.available:
                notes.append(f"unavailable: {provider.unavailable_reason}")
            out.append({"value": mid, "name": personal_ai.label_for(name), "description": " · ".join(notes)})
        return out

    def _session(self, params: dict[str, Any]) -> AcpSession:
        session = self.sessions.get(params.get("sessionId", ""))
        if session is None:
            raise RpcError(-32602, "unknown session")
        return session

    def _switch_model(self, session: AcpSession, model_id: str) -> None:
        brain = self.athena.brain
        if session.person is not None:  # a person's chat: their own Claude Code or Codex, nothing else
            if not personal_ai.is_personal(model_id):
                if model_id in brain.choices:
                    raise RpcError(-32602, f"{brain.label(model_id)} is the team's AI, which runs only Athena's background "
                                           "work. Your chats run on your own Claude Code or Codex (Connect your AI).")
                raise RpcError(-32602, f"unknown model '{model_id}'")
            if model_id not in {c["value"] for c in self._own_choices()}:
                raise RpcError(-32602, f"An Admin turned off {brain.label(model_id)} for this team.")
        elif personal_ai.is_personal(model_id):
            raise RpcError(-32602, f"{brain.label(model_id)} runs only in a signed-in person's own chat.")
        elif not brain.knows(model_id):
            raise RpcError(-32602, f"unknown model '{model_id}'")
        if session.busy:
            raise RpcError(-32000, "a prompt is running; switch models when it ends")
        if model_id == (session.model_id or brain.default_id):
            return
        # Each provider keeps history in its own format, so the next model gets the conversation as text.
        session.carry += history_text(session.history)
        session.history = []
        session.model_id = model_id

    async def session_set_config_option(self, params: dict[str, Any]) -> dict[str, Any]:
        session = self._session(params)
        session.last_used = time.monotonic()
        if params.get("configId") != "model":
            raise RpcError(-32602, f"unknown option '{params.get('configId')}'")
        self._switch_model(session, str(params.get("value") or ""))
        return {"configOptions": self._config_options(session)}

    async def session_set_model(self, params: dict[str, Any]) -> dict[str, Any]:
        """The older ACP shape of the same thing."""
        self._switch_model(self._session(params), str(params.get("modelId") or ""))
        return {}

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
        person = _person(params)
        session.busy = True
        session.prompted = True
        session.last_used = time.monotonic()
        session.cancel = asyncio.Event()
        listener = _AcpListener(self, session.id)
        try:
            principal = self.athena.identity.get(person) if person else None
            if person and principal is None:  # named, but no such account (or disabled): act for nobody
                await listener.text("I don't recognize the account this message came from, so I can't act on it. "
                                    "Sign out and in again; if it keeps happening, ask an Admin.")
                return {"stopReason": "end_turn"}
            # A chat is its first named person's (session/new or their first prompt): a prompt for anyone else, or for
            # nobody, never runs with that person's chat and history. An editor's session, named by nobody, stays open.
            if session.person is not None and person != session.person:
                await listener.text("This chat belongs to someone else.")
                return {"stopReason": "end_turn"}
            if text.startswith("/"):
                return {"stopReason": await self._command(session, text, listener, principal)}
            await self._settle_model(session, person if principal is not None else None)
            try:
                result = await self.athena.ask(
                    _with_carry(text, session.carry), history=session.history, listener=listener, cancel=session.cancel,
                    permission=lambda tool, tool_input, summary=None: self._permission(session, listener, tool, tool_input,
                                                                                        summary),
                    extra_tools=session.tools, origin="acp", model_id=session.model_id, operator=person,
                    product_id=_product(params),
                )
            except personal_ai.PersonalAIError as e:  # one friendly line, with where to connect
                await listener.text(str(e))
                return {"stopReason": "end_turn"}
            except BrainUnavailable as e:
                label = self.athena.brain.label(session.model_id)
                await listener.text(f"Athena can't reach its model ({label}): {e}. Pick another model, or use "
                                    "slash commands (/inbox, /approvals, ...), which work without one.")
                return {"stopReason": "end_turn"}
            session.carry = []
            session.history = self.athena.brain.seal(result.messages, session.model_id)
            return {"stopReason": result.stop_reason if result.stop_reason in
                    ("end_turn", "max_tokens", "max_turn_requests", "refusal", "cancelled") else "end_turn"}
        finally:
            session.busy = False

    async def _settle_model(self, session: AcpSession, person: str | None) -> None:
        """A prompt from a person makes this their chat: it runs only on their own AI. One that hasn't picked it yet
        (nothing picked, or a team model picked before) moves to theirs (own_model). The client's menu says so."""
        if person is None:
            return
        changed = session.person is None
        if changed:
            session.person = person
        if not personal_ai.is_personal(session.model_id):
            session.carry += history_text(session.history)
            session.history = []
            session.model_id = personal_ai.own_model(self.athena, person)
            changed = True
        if changed:
            await self.notify("session/update", {"sessionId": session.id, "update": {
                "sessionUpdate": "config_option_update", "configOptions": self._config_options(session)}})

    async def _permission(self, session: AcpSession, listener: _AcpListener, tool: Tool, tool_input: dict[str, Any],
                          summary: str | None = None) -> str:
        if session.cancel.is_set():
            return "cancelled"
        # The card asks "Allow Athena to <title>?": a change Athena can put in words says exactly what it will do.
        title = summary or f"L{tool.level} · {listener.current_tool.get('title', tool.name)}"
        extra = {"content": [{"type": "content", "content": {"type": "text", "text": summary}}]} if summary else {}
        ask = asyncio.ensure_future(self.request("session/request_permission", {
            "sessionId": session.id,
            "toolCall": {"toolCallId": listener.current_call or "call", **listener.current_tool, "title": title, **extra},
            "options": [
                {"optionId": "allow", "name": "Allow once", "kind": "allow_once"},
                {"optionId": "reject", "name": "Reject", "kind": "reject_once"},
            ],
        }))
        # Whichever comes first: the answer, the person stopping the reply, or the card running out. Without this a
        # card nobody answers kept the chat busy for good ("a prompt is already running"). A late answer is ignored.
        stopped = asyncio.ensure_future(session.cancel.wait())
        try:
            await asyncio.wait({ask, stopped}, timeout=PERMISSION_SECONDS, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiting in (ask, stopped):
                if not waiting.done():
                    waiting.cancel()
        if session.cancel.is_set():
            return "cancelled"
        if not ask.done() or ask.cancelled():
            return "expired"
        result = ask.result()
        outcome = (result or {}).get("outcome") or {}
        if outcome.get("outcome") == "selected" and outcome.get("optionId") == "allow":
            return "allow"
        return "cancelled" if outcome.get("outcome") == "cancelled" else "reject"

    async def _command(self, session: AcpSession, text: str, listener: _AcpListener, principal: Any = None) -> str:
        return await run_command(self.athena, text, listener, via="acp", operator=principal)


def _person(params: dict[str, Any]) -> str | None:
    """Who sent this prompt, when the client says (`_meta: {"athena": {"person": "<account id>"}}`): Athena's chat app
    names the signed-in person, so Athena acts with their access and asks them to confirm. Without it, the reviewer
    marked `acp: true` is the operator, as for an editor on the operator's own machine."""
    meta = params.get("_meta")
    athena = meta.get("athena") if isinstance(meta, dict) else None
    person = athena.get("person") if isinstance(athena, dict) else None
    return str(person)[:200] if isinstance(person, str) and person.strip() else None


def _product(params: dict[str, Any]) -> str | None:
    """The product the chat is about (`_meta: {"athena": {"product": "<products.id>"}}`, the chat app's project), so
    knowledge tools use that product's knowledge only. Athena.ask drops one the person may not see."""
    meta = params.get("_meta")
    athena = meta.get("athena") if isinstance(meta, dict) else None
    product = athena.get("product") if isinstance(athena, dict) else None
    return str(product)[:40] if isinstance(product, str) and product.strip() else None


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


async def serve_stdio(athena: Any, *, proactive: bool = False) -> None:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=32 * 1024 * 1024)
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    w_transport, w_protocol = await loop.connect_write_pipe(asyncio.streams.FlowControlMixin, sys.stdout)
    writer = asyncio.StreamWriter(w_transport, w_protocol, reader, loop)

    async def write(data: bytes) -> None:
        writer.write(data)
        await writer.drain()

    await athena.start(listen=proactive)  # without the proactive loop it is a helper: the server keeps the listeners
    stop = asyncio.Event()
    background = asyncio.create_task(athena.run_forever(stop)) if proactive else None
    try:
        await AcpServer(athena, reader.readline, write).serve()
    finally:
        stop.set()
        if background:
            await background
        await athena.stop()


def _with_carry(prompt: str, carry: list[tuple[str, str]]) -> str:
    """The conversation so far, as text, for a model that didn't hold it."""
    if not carry:
        return prompt
    who = {"user": "Operator", "assistant": "Athena"}
    prior = "\n\n".join(f"{who[role]}: {text}" for role, text in carry)[-MAX_CARRY:]
    return f"<earlier_conversation>\n{prior}\n</earlier_conversation>\n\n{prompt}"
