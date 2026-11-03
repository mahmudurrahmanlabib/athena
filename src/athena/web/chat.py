"""Chat with Athena from a browser: the contract Agent WebUI and Pydantic AI's chat UI speak, plus AG-UI.

`GET /api/configure`, `GET /api/health`, and `POST /api/chat` (also `/api/chats/messages`, where Agent WebUI 2.x
mounts it) are what Pydantic AI's `Agent.to_web()` serves and Agent WebUI wraps: the Vercel AI SDK UI message stream.
`POST /api/ag-ui` speaks AG-UI for CopilotKit and other AG-UI clients.

Each conversation lives server-side, keyed by reviewer and chat id, so the provider's own history (tool calls,
thinking) carries over between turns. An L3+ tool call becomes an approval card: the stream pauses on a
`tool-approval-request`, the run waits, and the browser's answer resumes that same run in the next request.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse

from ..brain import BrainUnavailable
from ..commands import run_command
from ..config import Config, Reviewer
from ..tooling import Tool

log = logging.getLogger("athena.web.chat")

SSE_HEADERS = {"cache-control": "no-cache", "x-accel-buffering": "no"}
VERCEL_HEADERS = {**SSE_HEADERS, "x-vercel-ai-ui-message-stream": "v1"}
MAX_SESSIONS = 200
APPROVAL_TIMEOUT = 15 * 60
MAX_TRANSCRIPT = 12000
PAUSE = object()  # the stream ends here; the run waits for an approval that arrives with the next request


def _sse(obj: dict[str, Any]) -> str:
    return f"data: {json.dumps(obj, default=str, separators=(',', ':'))}\n\n"


def _id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(8)}"


@dataclass
class Turn:
    """One answer from Athena. With approvals it can span several HTTP responses."""

    queue: asyncio.Queue[Any] = field(default_factory=asyncio.Queue)
    task: asyncio.Task[Any] | None = None
    approval: tuple[str, asyncio.Future[str]] | None = None  # (approval id, the browser's answer)
    denied: set[str] = field(default_factory=set)
    failed: bool = False

    @property
    def running(self) -> bool:
        return self.task is not None and not self.task.done()


@dataclass
class ChatSession:
    key: tuple[str, str]
    history: list[Any] = field(default_factory=list)
    cancel: asyncio.Event = field(default_factory=asyncio.Event)
    turn: Turn | None = None


class _Listener:
    """Turns a run into protocol chunks on the turn's queue."""

    interactive = False

    def __init__(self, turn: Turn):
        self.turn = turn
        self.current_call: str | None = None

    def put(self, chunk: dict[str, Any]) -> None:
        self.turn.queue.put_nowait(chunk)


class VercelListener(_Listener):
    """The Vercel AI SDK UI message stream (v5+; approval chunks need v6+, which the bundled UI is)."""

    interactive = True

    def _part(self, kind: str, text: str) -> None:
        i = _id(kind[:4])
        self.put({"type": f"{kind}-start", "id": i})
        self.put({"type": f"{kind}-delta", "id": i, "delta": text})
        self.put({"type": f"{kind}-end", "id": i})

    async def thought(self, text: str) -> None:
        if text.strip():
            self._part("reasoning", text)

    async def text(self, text: str) -> None:
        if text:
            self._part("text", text)

    async def tool_start(self, call_id: str, tool: Tool | None, name: str, tool_input: dict[str, Any]) -> None:
        self.current_call = call_id
        self.put({"type": "tool-input-start", "toolCallId": call_id, "toolName": name})
        self.put({"type": "tool-input-available", "toolCallId": call_id, "toolName": name, "input": tool_input})

    async def tool_end(self, call_id: str, name: str, output: str, is_error: bool) -> None:
        if call_id in self.turn.denied:
            self.put({"type": "tool-output-denied", "toolCallId": call_id})
        elif is_error:
            self.put({"type": "tool-output-error", "toolCallId": call_id, "errorText": output[:4000]})
        else:
            self.put({"type": "tool-output-available", "toolCallId": call_id, "output": _maybe_json(output)})

    async def approval_request(self, call_id: str) -> None:
        self.put({"type": "tool-approval-request", "approvalId": call_id, "toolCallId": call_id})

    async def error(self, text: str) -> None:
        self.turn.failed = True
        self.put({"type": "error", "errorText": text})


class AguiListener(_Listener):
    """AG-UI events. Not interactive: L3+ tools queue as drafts for the console, Telegram, or /approve."""

    async def thought(self, text: str) -> None:
        return None  # REASONING_* events are recent in AG-UI; older clients reject unknown event types

    async def text(self, text: str) -> None:
        if text:
            i = _id("msg")
            self.put({"type": "TEXT_MESSAGE_START", "messageId": i, "role": "assistant"})
            self.put({"type": "TEXT_MESSAGE_CONTENT", "messageId": i, "delta": text})
            self.put({"type": "TEXT_MESSAGE_END", "messageId": i})

    async def tool_start(self, call_id: str, tool: Tool | None, name: str, tool_input: dict[str, Any]) -> None:
        self.current_call = call_id
        self.put({"type": "TOOL_CALL_START", "toolCallId": call_id, "toolCallName": name})
        self.put({"type": "TOOL_CALL_ARGS", "toolCallId": call_id, "delta": json.dumps(tool_input, default=str)})
        self.put({"type": "TOOL_CALL_END", "toolCallId": call_id})

    async def tool_end(self, call_id: str, name: str, output: str, is_error: bool) -> None:
        self.put({"type": "TOOL_CALL_RESULT", "messageId": _id("tool"), "toolCallId": call_id, "role": "tool",
                  "content": output[:20000]})

    async def error(self, text: str) -> None:
        self.turn.failed = True
        self.put({"type": "RUN_ERROR", "message": text})


class WebChat:
    def __init__(self, athena: Any):
        self.athena = athena
        self.sessions: OrderedDict[tuple[str, str], ChatSession] = OrderedDict()

    def configure(self) -> dict[str, Any]:
        """What Pydantic AI's chat UI asks for first: the models to offer. Athena is one agent, so one entry."""
        name = f"Athena · {self.athena.brain.describe()}" if self.athena.brain.available else "Athena (supervisor-only)"
        return {"models": [{"id": "athena", "name": name, "builtinTools": []}], "builtinTools": []}

    def session(self, reviewer_id: str, chat_id: str) -> tuple[ChatSession, bool]:
        key = (reviewer_id, chat_id)
        session = self.sessions.get(key)
        created = session is None
        if session is None:
            session = self.sessions[key] = ChatSession(key)
            for old in list(self.sessions):
                if len(self.sessions) <= MAX_SESSIONS:
                    break
                if not (self.sessions[old].turn and self.sessions[old].turn.running):
                    del self.sessions[old]
        self.sessions.move_to_end(key)
        return session, created

    # ----- Vercel AI SDK -------------------------------------------------------------

    async def vercel(self, request: Request, reviewer: Reviewer) -> StreamingResponse:
        body = await _json_body(request)
        chat_id, messages = str(body.get("id") or ""), body.get("messages")
        if not chat_id or not isinstance(messages, list) or not messages or not isinstance(messages[-1], dict):
            raise HTTPException(400, "expected the Vercel AI SDK chat request: {id, messages: [...]}")
        session, created = self.session(reviewer.id, chat_id)
        last = messages[-1]
        turn = session.turn
        if turn is not None and turn.approval is not None:
            answer = _approval_answer(last, turn.approval[0]) if last.get("role") == "assistant" else None
            if answer is not None:
                approval_id, decided = turn.approval
                turn.approval = None
                if not answer:
                    turn.denied.add(approval_id)
                if not decided.done():
                    decided.set_result("allow" if answer else "reject")
                return self._vercel_stream(session, turn, message_id=last.get("id"))
            await self._abandon(session)  # a new message instead of an answer: drop the paused run
        elif turn is not None and turn.running:
            raise HTTPException(409, "Athena is still answering in this chat")

        if last.get("role") != "user":
            return self._vercel_stream(None, _said("That approval request is no longer open (it timed out or Athena "
                                                   "restarted). Ask again and I'll redo it."), message_id=last.get("id"))
        prompt = _ui_text(last)
        if not prompt:
            return self._vercel_stream(None, _said("I can only read text messages here."), message_id=None)
        if created or body.get("trigger") == "regenerate-message":
            session.history = []
            prompt = _with_transcript(prompt, [_ui_line(m) for m in messages[:-1]])
        turn = self._start(session, prompt, reviewer, VercelListener)
        return self._vercel_stream(session, turn, message_id=_id("msg"))

    def _vercel_stream(self, session: ChatSession | None, turn: Turn, *, message_id: str | None) -> StreamingResponse:
        cancel = session.cancel if session is not None else None

        async def body() -> AsyncIterator[str]:
            finished = False
            try:
                yield _sse({"type": "start", **({"messageId": message_id} if message_id else {})})
                yield _sse({"type": "start-step"})
                while (item := await turn.queue.get()) is not None and item is not PAUSE:
                    yield _sse(item)
                finished = True
                yield _sse({"type": "finish-step"})
                yield _sse({"type": "finish"})
                yield "data: [DONE]\n\n"
            finally:
                if not finished and cancel is not None:  # the browser stopped reading (Stop button): stop the run
                    cancel.set()

        return StreamingResponse(body(), media_type="text/event-stream", headers=VERCEL_HEADERS)

    # ----- AG-UI ---------------------------------------------------------------------

    async def agui(self, request: Request, reviewer: Reviewer) -> StreamingResponse:
        body = await _json_body(request)
        thread_id, run_id = str(body.get("threadId") or _id("thread")), str(body.get("runId") or _id("run"))
        messages = [m for m in body.get("messages") or [] if isinstance(m, dict)]
        users = [i for i, m in enumerate(messages) if m.get("role") == "user"]
        if not users:
            raise HTTPException(400, "expected an AG-UI RunAgentInput with at least one user message")
        session, created = self.session(reviewer.id, f"ag-ui:{thread_id}")
        if session.turn is not None and session.turn.running:
            raise HTTPException(409, "Athena is still answering in this thread")
        prompt = _agui_text(messages[users[-1]])
        if not prompt:
            raise HTTPException(400, "the last user message has no text")
        if created:
            prompt = _with_transcript(prompt, [_agui_line(m) for m in messages[:users[-1]]])
        turn = self._start(session, prompt, reviewer, AguiListener)
        cancel = session.cancel

        async def stream() -> AsyncIterator[str]:
            finished = False
            try:
                yield _sse({"type": "RUN_STARTED", "threadId": thread_id, "runId": run_id})
                while (item := await turn.queue.get()) is not None:
                    yield _sse(item)
                finished = True
                if not turn.failed:
                    yield _sse({"type": "RUN_FINISHED", "threadId": thread_id, "runId": run_id})
            finally:
                if not finished:
                    cancel.set()

        return StreamingResponse(stream(), media_type="text/event-stream", headers=SSE_HEADERS)

    # ----- running a turn ------------------------------------------------------------

    def _start(self, session: ChatSession, prompt: str, reviewer: Reviewer, protocol: type[_Listener]) -> Turn:
        turn = Turn()
        session.turn, session.cancel = turn, asyncio.Event()
        listener: Any = protocol(turn)

        async def permission(tool: Tool, tool_input: dict[str, Any]) -> str:
            return await self._permission(session, turn, listener, tool)

        async def run() -> None:
            try:
                if prompt.startswith("/"):
                    await run_command(self.athena, prompt, listener, via="web", operator=reviewer)
                    return
                result = await self.athena.ask(prompt, history=session.history, listener=listener, cancel=session.cancel,
                                               permission=permission if protocol.interactive else None,
                                               origin="web", operator=reviewer.id)
                session.history = self.athena.brain.seal(result.messages)
                if result.queued_drafts:
                    await listener.text(f"Waiting for approval: {', '.join(result.queued_drafts)}. Review it in Approvals "
                                        f"or with `/approve <draft>`.")
            except BrainUnavailable as e:
                await listener.text(f"Athena can't reach its model: {e}. Slash commands still work (/inbox, /approvals, ...).")
            except Exception as e:
                log.exception("web chat run failed")
                await listener.error(f"{type(e).__name__}: {e}")
            finally:
                turn.approval = None
                turn.queue.put_nowait(None)

        turn.task = asyncio.create_task(run())
        return turn

    async def _permission(self, session: ChatSession, turn: Turn, listener: VercelListener, tool: Tool) -> str:
        if session.cancel.is_set():
            return "cancelled"
        approval_id = listener.current_call or _id("call")
        decided: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        turn.approval = (approval_id, decided)
        await listener.approval_request(approval_id)
        turn.queue.put_nowait(PAUSE)
        try:
            return await asyncio.wait_for(decided, APPROVAL_TIMEOUT)
        except TimeoutError:
            return "cancelled"
        finally:
            turn.approval = None

    async def _abandon(self, session: ChatSession) -> None:
        turn = session.turn
        if turn is None:
            return
        session.cancel.set()
        if turn.approval is not None and not turn.approval[1].done():
            turn.approval[1].set_result("cancelled")
        if turn.task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(turn.task), 30)
            except TimeoutError:
                turn.task.cancel()
        session.turn = None


# ----- request parsing ------------------------------------------------------------------


async def _json_body(request: Request) -> dict[str, Any]:
    # A CSRF guard, as in Pydantic AI: browsers can't send application/json cross-origin without a preflight,
    # and the preflight fails unless the origin is in web.cors_origins.
    media = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if media != "application/json":
        raise HTTPException(415, f"expected Content-Type: application/json, got {media or 'none'}")
    try:
        body = await request.json()
    except ValueError as e:
        raise HTTPException(400, "body is not JSON") from e
    if not isinstance(body, dict):
        raise HTTPException(400, "body must be a JSON object")
    return body


def _approval_answer(message: dict[str, Any], approval_id: str) -> bool | None:
    for part in message.get("parts") or []:
        if not isinstance(part, dict) or part.get("state") != "approval-responded":
            continue
        approval = part.get("approval") or {}
        if approval.get("id") == approval_id and isinstance(approval.get("approved"), bool):  # strictly a bool
            return approval["approved"]
    return None


def _ui_text(message: dict[str, Any]) -> str:
    parts = message.get("parts")
    if isinstance(parts, list):
        return "\n".join(p.get("text", "") for p in parts if isinstance(p, dict) and p.get("type") == "text").strip()
    content = message.get("content")  # AI SDK 4 messages
    return content.strip() if isinstance(content, str) else ""


def _ui_line(message: dict[str, Any]) -> str:
    text = _ui_text(message)
    who = {"user": "Operator", "assistant": "Athena"}.get(message.get("role", ""))
    return f"{who}: {text}" if who and text else ""


def _agui_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, list):
        content = "\n".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
    return content.strip() if isinstance(content, str) else ""


def _agui_line(message: dict[str, Any]) -> str:
    text = _agui_text(message)
    who = {"user": "Operator", "assistant": "Athena"}.get(message.get("role", ""))
    return f"{who}: {text}" if who and text else ""


def _with_transcript(prompt: str, lines: list[str]) -> str:
    """A conversation Athena didn't see (another device, or before a restart) comes along as context."""
    prior = "\n\n".join(line for line in lines if line)[-MAX_TRANSCRIPT:]
    if not prior or prompt.startswith("/"):
        return prompt
    return f"<earlier_conversation>\n{prior}\n</earlier_conversation>\n\n{prompt}"


def _said(text: str) -> Turn:
    """A turn that's already over: one text part."""
    turn = Turn()
    VercelListener(turn)._part("text", text)
    turn.queue.put_nowait(None)
    return turn


def _maybe_json(output: str) -> Any:
    try:
        return json.loads(output)
    except ValueError:
        return output


# ----- the chat page ---------------------------------------------------------------------

_JSDELIVR = re.compile(r"cdn\.jsdelivr\.net/npm/((?:@[^/@]+/)?[^/@]+)@([^/]+)/")


class ChatPage:
    """The browser chat's HTML: fetched once from `web.chat_ui` (or read from a file) and cached in the data dir."""

    def __init__(self, config: Config, fetch: Callable[[str], Any] | None = None):
        self.source = config.web.chat_ui
        self.cache = Path(config.data_dir).expanduser().resolve() / "chat-ui"
        self._fetch = fetch
        self._html: str | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.source)

    async def html(self) -> str:
        if self._html is None:
            self._html = self._dress(await self._load())
        return self._html

    async def _load(self) -> str:
        if not self.source.startswith(("http://", "https://")):
            return Path(self.source).expanduser().read_text()
        cached = self.cache / f"{hashlib.sha256(self.source.encode()).hexdigest()[:16]}.html"
        if cached.exists():
            return cached.read_text()
        try:
            if self._fetch is not None:
                text = await self._fetch(self.source)
            else:
                async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
                    response = await client.get(self.source)
                    response.raise_for_status()
                    text = response.text
        except Exception as e:
            raise HTTPException(502, f"couldn't load the chat UI from {self.source} ({e}); set web.chat_ui to a "
                                     "local copy of the HTML") from e
        self.cache.mkdir(parents=True, exist_ok=True)
        cached.write_text(text)
        return text

    def _dress(self, html: str) -> str:
        # Pin the page's unversioned CDN assets to the version the page itself came from.
        m = _JSDELIVR.search(self.source)
        if m:
            package, version = m.groups()
            html = html.replace(f"cdn.jsdelivr.net/npm/{package}/", f"cdn.jsdelivr.net/npm/{package}@{version}/")
        return re.sub(r"<title>.*?</title>", "<title>Athena</title>", html, count=1, flags=re.S)
