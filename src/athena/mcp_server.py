"""`athena mcp-serve`: Athena's toolbox as a stdio MCP server.

Used by the claude-code and codex providers, and usable from any MCP client (Claude Desktop, Claude Code,
Codex, Cursor). Every call goes through `Toolbox.call`, so the autonomy gate and audit trail still apply:
anything at L3 or above is queued as a draft for a human instead of running.
"""

from __future__ import annotations

import os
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
