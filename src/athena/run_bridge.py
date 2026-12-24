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

from . import ticket_changes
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
# How long close() waits for the socket to finish closing before it gives the run back anyway. The socket no longer
# accepts anything by then; the wait is only for its last connections to go.
CLOSE_WAIT_SECONDS = 5.0


@dataclass
class _Run:
    toolbox: Toolbox
    ctx: ToolContext
    extra: list[Tool] | None
    permission: PermissionFn | None
    calls: set[asyncio.Task[Any]] = field(default_factory=set)
    clients: set[asyncio.StreamWriter] = field(default_factory=set)  # its helper's connections, dropped when it ends


class RunBridge:
    """One per event loop (bridge()). Listens only while a run is open, on one socket however many runs are open; each
    open run has its own token."""

    def __init__(self) -> None:
        self._server: asyncio.Server | None = None
        self._port = 0
        self._runs: dict[str, _Run] = {}
        self._clients: set[asyncio.StreamWriter] = set()  # every connection to the socket that is listening now
        # Starting to listen takes a moment. Runs that open in that moment wait here, so they share the one socket
        # instead of each starting its own, of which only the last was ever closed (issue 50: the rest kept listening
        # until the process ran out of file descriptors).
        self._opening = asyncio.Lock()

    async def open(self, toolbox: Toolbox, ctx: ToolContext, extra: list[Tool] | None,
                   permission: PermissionFn | None) -> tuple[str, int, str]:
        """Register a run: (host, port, token) for its helper. Close it with `await close(token)` when the run ends,
        however it ends."""
        async with self._opening:
            if self._server is None:
                self._server, self._port, self._clients = await self._listen()
            # No wait between the socket being kept above and the run being registered here, so close() never finds a
            # socket with no run.
            token = secrets.token_urlsafe(32)
            # Each call gets its own copy of ctx.extra (_answer), so what the run was shown is kept in one dict they all
            # share: a draft in a later call knows what an earlier get_case showed (issue 178). Both dicts, made here: one
            # a call made would be lost with its copy.
            for key in (ticket_changes.RUN_READ, ticket_changes.RUN_ROWS):
                ctx.extra.setdefault(key, {})
            self._runs[token] = _Run(toolbox, ctx, extra, permission)
            return HOST, self._port, token

    async def _listen(self) -> tuple[asyncio.Server, int, set[asyncio.StreamWriter]]:
        """A new listening socket, its port and the set its connections join. If this is cancelled or fails part-way,
        the socket closes here: nothing else knows of it yet."""
        clients: set[asyncio.StreamWriter] = set()  # this socket's own, even for a connection handled after it closed

        async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await self._serve(reader, writer, clients)

        server = await asyncio.start_server(serve, HOST, 0, limit=MAX_LINE, start_serving=False)
        try:
            port = server.sockets[0].getsockname()[1]
            await server.start_serving()
        except BaseException:
            server.close()
            raise
        return server, port, clients

    async def close(self, token: str) -> None:
        """The run ended: its token stops working, a call still waiting (an unanswered card) is cancelled, so a late
        Allow can't run anything, and its helper's connection is dropped. With no run left the socket closes, and this
        returns once it has. Closing a run twice does nothing."""
        run = self._runs.pop(token, None)
        if run is None:
            return
        for task in run.calls:
            task.cancel()
        for writer in run.clients:  # nobody is left to read an answer, so nothing is flushed first
            writer.transport.abort()
        if self._runs or self._server is None:
            return
        # Everything that frees a descriptor happens before the wait below, so a run that is cancelled while it closes
        # still leaves nothing open. A run that opens during the wait starts a new socket.
        server, self._server, self._port = self._server, None, 0
        clients, self._clients = self._clients, set()
        server.close()
        for writer in clients:  # a connection that never named a run would keep the socket from finishing
            writer.transport.abort()
        try:
            await asyncio.wait_for(server.wait_closed(), CLOSE_WAIT_SECONDS)
        except TimeoutError:
            log.warning("run bridge: the socket was still closing after %.0fs", CLOSE_WAIT_SECONDS)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                     clients: set[asyncio.StreamWriter]) -> None:
        lock = asyncio.Lock()
        pending: set[asyncio.Task[Any]] = set()
        if self._clients is not clients:  # its socket closed before this connection was handled
            writer.transport.abort()
            return
        clients.add(writer)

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
                run.clients.add(writer)
                task = asyncio.ensure_future(self._answer(run, req, reply))
                pending.add(task)
                run.calls.add(task)
                task.add_done_callback(pending.discard)
                task.add_done_callback(run.calls.discard)
        except ConnectionError:  # the helper went away mid-line
            pass
        finally:
            clients.discard(writer)
            for run in self._runs.values():
                run.clients.discard(writer)
            for task in pending:  # the helper is gone: nobody can read these answers, and no late card may run them
                task.cancel()
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()

    async def _answer(self, run: _Run, req: dict[str, Any], reply: Any) -> None:
        rid = req.get("id")
        try:
            if req.get("op") == "list":
                out: dict[str, Any] = {"tools": run.toolbox.definitions(run.extra, run.ctx.origin)}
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
