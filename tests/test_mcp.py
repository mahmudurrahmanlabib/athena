from __future__ import annotations

import sys
from pathlib import Path

from athena.config import McpServerConfig
from athena.connectors.mcp import McpHub, tool_name
from athena.tooling import ToolContext

ECHO = str(Path(__file__).parent / "fixtures" / "echo_mcp.py")


async def test_mcp_tools_become_athena_tools():
    hub = McpHub()
    tools = await hub.start([McpServerConfig(name="hosting", command=sys.executable, args=[ECHO], level=1, allow=["site_status"])])
    try:
        assert [t.name for t in tools] == ["mcp__hosting__site_status"]
        assert tools[0].level == 1 and tools[0].source == "mcp:hosting"
        assert await tools[0].handler({"domain": "shop.example.com"}, ToolContext()) == "shop.example.com: healthy"
    finally:
        await hub.stop()


async def test_mcp_tools_are_gated_by_their_level(athena):
    tools = await athena.mcp.start([McpServerConfig(name="ops", command=sys.executable, args=[ECHO], level=4)])
    try:
        for t in tools:
            athena.toolbox.register(t)
        out = await athena.toolbox.call("mcp__ops__echo", {"text": "restart"}, ToolContext(origin="proactive"))
        assert out.queued_draft and "has NOT run" in out.content
    finally:
        await athena.mcp.stop()


async def test_unavailable_server_is_skipped():
    hub = McpHub()
    assert await hub.start([McpServerConfig(name="ghost", command="/nonexistent/binary")]) == []


def test_tool_names_are_api_safe():
    assert tool_name("my server", "do.thing/now") == "mcp__my_server__do_thing_now"
    assert len(tool_name("s" * 50, "t" * 50)) == 64
