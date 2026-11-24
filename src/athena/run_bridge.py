"""The run bridge: how a Claude Code or Codex run reaches Athena's tools.

The CLI starts a helper (`athena mcp-serve`) for Athena's tools. The helper holds no configuration, no key and no
idea who the person is: it forwards each `list_tools` and `call_tool` to this bridge, a loopback socket in the process
that runs the chat. That process already has the person, their tools and the chat's `permission` callback, so a tool
that needs the person's confirmation shows its card in the chat app, and what the helper could leak is one token
that works for this one run until it ends.

Protocol: one JSON object per line, at most MAX_LINE bytes, any number per connection, answered in any order:
  {"id", "token", "op": "list"}                        -> {"id", "tools": [tool definitions]}
  {"id", "token", "op": "call", "name", "arguments"}   -> {"id", "content", "is_error"}
  an unknown or closed token, or a broken request      -> {"id", "error": ...} and the connection closes
Who the run is for (operator, origin, case, product) comes only from the registered run, never from a request.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import secrets
import weakref
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .tooling import Tool, ToolContext

if TYPE_CHECKING:
    from .tools import PermissionFn, Toolbox

log = logging.getLogger("athena.run_bridge")

HOST = "127.0.0.1"
# How a run tells its helper where the bridge is (address) and where its token is (a 0600 file), in the helper's MCP
# settings: never the token itself, which would show in the process list.
BRIDGE_ENV, TOKEN_FILE_ENV = "ATHENA_BRIDGE", "ATHENA_RUN_TOKEN_FILE"
MAX_LINE = 1024 * 1024
UNKNOWN_RUN = "unknown run"


@dataclass
class _Run:
    toolbox: Toolbox
    ctx: ToolContext
    extra: list[Tool] | None
    permission: PermissionFn | None
    calls: set[asyncio.Task[Any]] = field(default_factory=set)


class RunBridge:
    """One per event loop (bridge()). Listens only while a run is open; each open run has its own token."""

    def __init__(self) -> None:
        self._server: asyncio.Server | None = None
        self._port = 0
        self._runs: dict[str, _Run] = {}

    async def open(self, toolbox: Toolbox, ctx: ToolContext, extra: list[Tool] | None,
                   permission: PermissionFn | None) -> tuple[str, int, str]:
        """Register a run: (host, port, token) for its helper. Close it with close(token) when the run ends."""
        if self._server is None:
            self._server = await asyncio.start_server(self._serve, HOST, 0, limit=MAX_LINE)
            self._port = self._server.sockets[0].getsockname()[1]
        token = secrets.token_urlsafe(32)
        self._runs[token] = _Run(toolbox, ctx, extra, permission)
        return HOST, self._port, token

    def close(self, token: str) -> None:
        """The run ended: its token stops working, and a call still waiting (an unanswered card) is cancelled, so a
        late Allow can't run anything. With no run left the socket closes."""
        run = self._runs.pop(token, None)
        for task in run.calls if run is not None else ():
            task.cancel()
        if not self._runs and self._server is not None:
            self._server.close()
            self._server, self._port = None, 0

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        lock = asyncio.Lock()
        pending: set[asyncio.Task[Any]] = set()

        async def reply(obj: dict[str, Any]) -> None:
            async with lock:
                writer.write(json.dumps(obj, default=str).encode() + b"\n")
                await writer.drain()

        try:
            while True:
                try:
                    line = await reader.readline()
                except ValueError:  # longer than MAX_LINE
                    await reply({"id": None, "error": "request too large"})
                    break
                if not line:
                    break
                try:
                    req = json.loads(line)
                except json.JSONDecodeError:
                    req = None
                run = self._runs.get(req.get("token")) if isinstance(req, dict) and isinstance(req.get("token"), str) else None
                if run is None:
                    await reply({"id": req.get("id") if isinstance(req, dict) else None, "error": UNKNOWN_RUN})
                    break
                task = asyncio.ensure_future(self._answer(run, req, reply))
                pending.add(task)
                run.calls.add(task)
                task.add_done_callback(pending.discard)
                task.add_done_callback(run.calls.discard)
        except ConnectionError:  # the helper went away mid-line
            pass
        finally:
            for task in pending:  # the helper is gone: nobody can read these answers, and no late card may run them
                task.cancel()
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()

    async def _answer(self, run: _Run, req: dict[str, Any], reply: Any) -> None:
        rid = req.get("id")
        try:
            if req.get("op") == "list":
                out: dict[str, Any] = {"tools": run.toolbox.definitions(run.extra)}
            elif req.get("op") == "call" and isinstance(req.get("name"), str):
                arguments = req.get("arguments") if isinstance(req.get("arguments"), dict) else {}
                # A fresh copy per call (a tool may note things on it), always the run's own: who, where, which case.
                ctx = dataclasses.replace(run.ctx, extra=dict(run.ctx.extra))
                outcome = await run.toolbox.call(req["name"], arguments, ctx, permission=run.permission, extra=run.extra)
                out = {"content": outcome.content, "is_error": outcome.is_error}
            else:
                out = {"error": "unknown op"}
        except asyncio.CancelledError:
            raise
        except Exception as e:  # never the arguments or the result: they can hold anyone's data
            log.warning("run bridge: %s failed (%s)", req.get("op"), type(e).__name__)
            out = {"content": f"Athena couldn't run that: {type(e).__name__}.", "is_error": True}
        with contextlib.suppress(ConnectionError):
            await reply({"id": rid, **out})


_bridges: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, RunBridge] = weakref.WeakKeyDictionary()


def bridge() -> RunBridge:
    """This event loop's bridge (a server process has one loop; tests start a loop per test)."""
    loop = asyncio.get_running_loop()
    found = _bridges.get(loop)
    if found is None:
        found = _bridges[loop] = RunBridge()
    return found
