"""`athena mcp-serve`: Athena's toolbox as a stdio MCP server.

Two ways it runs:
- under a Claude Code or Codex run (the claude-code and codex providers): ATHENA_BRIDGE and ATHENA_RUN_TOKEN_FILE are
  set, and it is a thin proxy to that run's bridge (run_bridge.py, serve_bridged). It reads no configuration, opens no
  database and holds no key; the process that runs the chat answers every call, as that chat's person, with its cards.
- started by hand from any MCP client (Claude Desktop, Claude Code, Codex, Cursor): the whole Athena from its
  configuration, acting for whoever ATHENA_OPERATOR names (serve).
Either way every call goes through `Toolbox.call`, so the autonomy gate and audit trail still apply: anything at L3 or
above is queued as a draft for a human (or asked about on a card) instead of running.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import os
from pathlib import Path
from typing import Any

from . import __version__
from .tooling import ToolContext

INSTRUCTIONS = ("Athena's support desk tools: cases, knowledge, incidents, diagnostics, drafts, escalation. "
                "Customer-facing messages are drafts that a human approves; tools at L3+ are queued, not run.")


def context_from_env() -> ToolContext:
    return ToolContext(
        origin=os.environ.get("ATHENA_ORIGIN", "mcp"),
        case_id=os.environ.get("ATHENA_CASE_ID") or None,
        incident_id=os.environ.get("ATHENA_INCIDENT_ID") or None,
        actor=os.environ.get("ATHENA_ACTOR", "athena (mcp)"),
        run_id=os.environ.get("ATHENA_RUN_ID") or None,
        operator=os.environ.get("ATHENA_OPERATOR") or None,
        product_id=os.environ.get("ATHENA_PRODUCT_ID") or None,
    )


def build_server(athena: Any, extra: list[Any] | None = None) -> Any:
    """`extra`: tools only this run gets, such as the person's own FreeScout (freescout_people.chat_tools)."""
    from mcp import types
    from mcp.server.lowlevel import Server

    base = context_from_env()

    async def list_tools(_ctx: Any, _params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=[
            types.Tool(name=t["name"], description=t["description"], input_schema=t["input_schema"])
            for t in athena.toolbox.definitions(extra)
        ])

    async def call_tool(_ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        ctx = ToolContext(origin=base.origin, case_id=base.case_id, incident_id=base.incident_id, actor=base.actor, run_id=base.run_id,
                          operator=base.operator, product_id=base.product_id)
        outcome = await athena.toolbox.call(params.name, dict(params.arguments or {}), ctx, extra=extra)
        return types.CallToolResult(content=[types.TextContent(type="text", text=outcome.content)], is_error=outcome.is_error)

    return Server("athena", version=__version__, instructions=INSTRUCTIONS, on_list_tools=list_tools, on_call_tool=call_tool)


async def serve(athena: Any) -> None:
    from mcp.server.stdio import stdio_server

    from .freescout_people import chat_tools

    base = context_from_env()  # a person's chat on their own Claude Code or Codex: their FreeScout, as them, this run only
    extra, session = chat_tools(athena, base.operator, base.origin)
    server = build_server(athena, extra)
    await athena.start(listen=False)  # a helper for one chat: the server keeps the connectors' listeners
    try:
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())
    finally:
        if session is not None:
            await session.close()
        await athena.stop()


# ----- a run's helper: a proxy to the run bridge ---------------------------------------------------------------------

BRIDGE_ENV, TOKEN_FILE_ENV = "ATHENA_BRIDGE", "ATHENA_RUN_TOKEN_FILE"
READ_LIMIT = 64 * 1024 * 1024  # the tool list of a run with many tools is one line
RUN_ENDED = "This chat's run has ended, so Athena's tools aren't reachable from it any more. Ask again."


def bridged_from_env() -> tuple[str, str] | None:
    """(bridge address, token file) when a Claude Code or Codex run started this helper, else None."""
    address = os.environ.get(BRIDGE_ENV)
    if not address:
        return None
    return address, os.environ.get(TOKEN_FILE_ENV, "")


class BridgeClient:
    """The helper's side of the run bridge: one connection, line JSON, answers matched to requests by id (Claude Code
    may call tools in parallel, and one call may wait minutes on a card)."""

    def __init__(self, address: str, token: str):
        host, _, port = address.rpartition(":")
        self.host, self.port, self.token = host, int(port), token
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._writer: asyncio.StreamWriter | None = None
        self._reading: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()

    async def _connect(self) -> asyncio.StreamWriter:
        if self._writer is None or self._writer.is_closing():
            reader, self._writer = await asyncio.open_connection(self.host, self.port, limit=READ_LIMIT)
            self._reading = asyncio.ensure_future(self._read(reader))
        return self._writer

    async def _read(self, reader: asyncio.StreamReader) -> None:
        try:
            while line := await reader.readline():
                answer = json.loads(line)
                fut = self._pending.pop(answer.get("id"), None) if isinstance(answer, dict) else None
                if fut is not None and not fut.done():
                    fut.set_result(answer)
                elif isinstance(answer, dict) and answer.get("error"):  # refused outright: every waiting call ends
                    break
        except (ConnectionError, ValueError):
            pass
        finally:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_result({"error": "closed"})
            self._pending.clear()
            if self._writer is not None:
                self._writer.close()

    async def request(self, op: str, **fields: Any) -> dict[str, Any]:
        rid = next(self._ids)
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            async with self._lock:
                writer = await self._connect()
                writer.write(json.dumps({"id": rid, "token": self.token, "op": op, **fields}).encode() + b"\n")
                await writer.drain()
        except OSError:
            self._pending.pop(rid, None)
            return {"error": "unreachable"}
        try:
            return await fut
        finally:
            self._pending.pop(rid, None)

    async def list_tools(self) -> list[dict[str, Any]]:
        answer = await self.request("list")
        if "tools" not in answer:
            raise RuntimeError(RUN_ENDED)
        return list(answer["tools"])

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> tuple[str, bool]:
        answer = await self.request("call", name=name, arguments=arguments)
        if "content" not in answer:
            return RUN_ENDED, True
        return str(answer["content"]), bool(answer.get("is_error"))

    async def close(self) -> None:
        if self._writer is not None:
            self._writer.close()
        if self._reading is not None:
            self._reading.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._reading


def build_bridged_server(client: BridgeClient) -> Any:
    from mcp import types
    from mcp.server.lowlevel import Server

    async def list_tools(_ctx: Any, _params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=[
            types.Tool(name=t["name"], description=t["description"], input_schema=t["input_schema"])
            for t in await client.list_tools()
        ])

    async def call_tool(_ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        content, is_error = await client.call_tool(params.name, dict(params.arguments or {}))
        return types.CallToolResult(content=[types.TextContent(type="text", text=content)], is_error=is_error)

    return Server("athena", version=__version__, instructions=INSTRUCTIONS, on_list_tools=list_tools, on_call_tool=call_tool)


async def serve_bridged(address: str, token_file: str) -> None:
    """The helper under a Claude Code or Codex run: everything goes to the run's bridge; nothing else is read."""
    from mcp.server.stdio import stdio_server

    token = Path(token_file).read_text().strip() if token_file else ""
    if not token:
        raise SystemExit(f"athena mcp-serve: {BRIDGE_ENV} is set but {TOKEN_FILE_ENV} names no token")
    client = BridgeClient(address, token)
    server = build_bridged_server(client)
    try:
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())
    finally:
        await client.close()
