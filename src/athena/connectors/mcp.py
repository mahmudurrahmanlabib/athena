"""MCP bridge: any MCP server's tools become Athena tools, behind the same autonomy gate."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any

from ..config import McpServerConfig, run_origins
from ..tooling import Tool, ToolContext

log = logging.getLogger("athena.mcp")

_NAME_OK = re.compile(r"[^a-zA-Z0-9_-]")


def tool_name(server: str, tool: str) -> str:
    return _NAME_OK.sub("_", f"mcp__{server}__{tool}")[:64]


class McpConnection:
    """Owns one MCP client session inside a dedicated task (anyio scopes must exit where they entered)."""

    def __init__(self, cfg: McpServerConfig):
        self.cfg = cfg
        self.session: Any = None
        self.tools: list[Any] = []
        self.error: BaseException | None = None
        self._ready = asyncio.Event()
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def open(self, timeout: float = 30.0) -> None:
        self._task = asyncio.create_task(self._run())
        await asyncio.wait_for(self._ready.wait(), timeout)
        if self.error is not None:
            raise RuntimeError(f"MCP server '{self.cfg.name}' failed to start: {self.error}") from self.error

    async def _run(self) -> None:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        try:
            if self.cfg.command:
                transport = stdio_client(StdioServerParameters(command=self.cfg.command, args=self.cfg.args, env=self.cfg.env or None))
            elif self.cfg.url:
                import httpx2
                from mcp.client.streamable_http import streamable_http_client

                transport = streamable_http_client(self.cfg.url, http_client=httpx2.AsyncClient(headers=self.cfg.headers, timeout=60))
            else:
                raise ValueError("needs either 'command' or 'url'")
            async with transport as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    self.session = session
                    self.tools = list((await session.list_tools()).tools)
                    self._ready.set()
                    await self._stop.wait()
        except BaseException as e:  # noqa: BLE001  (surface startup failures to open())
            self.error = e
            self._ready.set()
            if not isinstance(e, Exception):
                raise

    async def close(self) -> None:
        self._stop.set()
        task = self._task
        if task is None:
            return
        if not self._ready.is_set():  # still starting (open() failed or was cut off): nothing to wait for
            task.cancel()
        done, _ = await asyncio.wait({task}, timeout=10)  # waits without raising the task's own error or cancellation
        if not done:
            task.cancel()

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        result = await self.session.call_tool(name, arguments)
        parts: list[str] = []
        for block in getattr(result, "content", None) or []:
            if getattr(block, "type", "") == "text":
                parts.append(block.text)
            else:
                parts.append(f"[{getattr(block, 'type', 'content')} omitted]")
        structured = getattr(result, "structured_content", None)
        if structured and not parts:
            parts.append(json.dumps(structured, default=str))
        text = "\n".join(parts) or "(no content)"
        if getattr(result, "is_error", False):
            raise RuntimeError(text)
        return text

    def each_tool(self) -> list[Any]:
        """The server's tools, one of each name. A call goes by name, so a second tool of the same name can't be reached."""
        return list({t.name: t for t in reversed(self.tools)}.values())[::-1]

    def as_tools(self) -> list[Tool]:
        out = []
        for t in self.each_tool():
            if self.cfg.allow is not None and t.name not in self.cfg.allow:
                continue

            async def handler(i: dict[str, Any], ctx: ToolContext, _name: str = t.name) -> str:
                return await self.call(_name, i)

            sch = dict(getattr(t, "input_schema", None) or {"type": "object", "properties": {}})
            sch.setdefault("type", "object")
            out.append(Tool(
                name=tool_name(self.cfg.name, t.name),
                description=f"[{self.cfg.name} via MCP] {(t.description or t.name)[:900]}",
                input_schema=sch, handler=handler, level=self.cfg.levels.get(t.name, self.cfg.level), kind=_kind(t),
                source=f"mcp:{self.cfg.name}", origins=run_origins(self.cfg.origins),
            ))
        return out


def hint(tool: Any, name: str) -> bool:
    """One of a tool's MCP hints ("readOnly", "destructive"), set or not. The SDK's annotations object spells them
    snake_case (`read_only_hint`); a raw dict or an older object spells them camelCase (`readOnlyHint`)."""
    notes = getattr(tool, "annotations", None)
    if notes is None:
        return False
    snake = re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower() + "_hint"
    get = notes.get if isinstance(notes, dict) else (lambda k: getattr(notes, k, None))
    return bool(get(snake) or get(f"{name}Hint"))


def is_destructive(tool: Any) -> bool:
    """Whether a tool's own hints say it deletes or overwrites. One that also says it only reads isn't."""
    return hint(tool, "destructive") and not hint(tool, "readOnly")


def _kind(t: Any) -> str:
    """The tool's ACP kind from its own MCP hints: read-only "read", destructive "delete", otherwise "edit". A tool
    with no hints may send or change anything, so it counts as a write: draft runs never get it (tools.draft_run_may)."""
    if hint(t, "readOnly"):
        return "read"
    if is_destructive(t):
        return "delete"
    return "edit"


class McpHub:
    def __init__(self) -> None:
        self.connections: list[McpConnection] = []

    async def start(self, servers: list[McpServerConfig]) -> list[Tool]:
        tools: list[Tool] = []
        for cfg in servers:
            conn = McpConnection(cfg)
            try:
                await conn.open()
            except Exception:
                log.exception("MCP server %s unavailable", cfg.name)
                continue
            self.connections.append(conn)
            tools += conn.as_tools()
            log.info("MCP server %s: %d tools", cfg.name, len(conn.tools))
        return tools

    async def stop(self) -> None:
        for conn in self.connections:
            await conn.close()
        self.connections.clear()
