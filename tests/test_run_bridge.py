"""Plan 032: a person's own Claude Code or Codex reaches Athena's tools through its run (run_bridge.py), so the helper
holds nothing but an address and a token, and confirmation cards work."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from athena.run_bridge import MAX_LINE, RunBridge, bridge
from athena.tooling import Tool, ToolContext, schema


async def ask_bridge(host: str, port: int, *requests: dict[str, Any]) -> list[dict[str, Any]]:
    """Send requests on one connection; the answers, in order of their ids, until the bridge stops answering."""
    reader, writer = await asyncio.open_connection(host, port, limit=16 * MAX_LINE)
    try:
        for i, req in enumerate(requests):
            writer.write(json.dumps({"id": i, **req}).encode() + b"\n")
        await writer.drain()
        answers = []
        for _ in requests:
            line = await asyncio.wait_for(reader.readline(), 10)
            if not line:
                break
            answers.append(json.loads(line))
        return sorted(answers, key=lambda a: a.get("id") if isinstance(a.get("id"), int) else -1)
    finally:
        writer.close()


def recording_tool(name: str, calls: list[tuple[str, ToolContext]], *, confirm: bool = False, level: int = 0) -> Tool:
    async def handler(i: dict[str, Any], ctx: ToolContext) -> str:
        calls.append((name, ctx))
        return f"{name} ran for {ctx.operator} ({ctx.origin})"

    return Tool(name, f"test tool {name}", schema({"x": {"type": "string"}}), handler, level=level, confirm=confirm,
                source="test")


async def test_list_and_call_work_with_the_runs_token(athena):
    calls: list[tuple[str, ToolContext]] = []
    ctx = ToolContext(origin="acp", operator="lead", actor="athena (acp)", case_id=None, run_id="run_1", product_id=None)
    b = RunBridge()
    host, port, token = await b.open(athena.toolbox, ctx, [recording_tool("my_echo", calls)], None)
    try:
        assert host == "127.0.0.1"
        listed, called = await ask_bridge(host, port, {"token": token, "op": "list"},
                                          {"token": token, "op": "call", "name": "my_echo", "arguments": {"x": "hi"}})
        names = {t["name"] for t in listed["tools"]}
        assert "my_echo" in names and "search_knowledge" in names  # the run's own tools plus Athena's
        assert called == {"id": 1, "content": "my_echo ran for lead (acp)", "is_error": False}
        (_, seen), = calls
        assert (seen.operator, seen.origin, seen.run_id, seen.actor) == ("lead", "acp", "run_1", "athena (acp)")
        assert seen is not ctx  # a fresh copy per call
    finally:
        await b.close(token)


async def test_who_the_call_is_for_comes_only_from_the_registered_run(athena):
    calls: list[tuple[str, ToolContext]] = []
    b = RunBridge()
    host, port, token = await b.open(athena.toolbox, ToolContext(origin="acp", operator="junior"),
                                     [recording_tool("my_echo", calls)], None)
    try:
        (out,) = await ask_bridge(host, port, {"token": token, "op": "call", "name": "my_echo", "arguments": {},
                                               "operator": "cto", "origin": "proactive", "ctx": {"operator": "cto"}})
        assert out["content"] == "my_echo ran for junior (acp)"
    finally:
        await b.close(token)


async def test_a_wrong_token_and_a_closed_run_are_refused(athena):
    calls: list[tuple[str, ToolContext]] = []
    b = RunBridge()
    host, port, token = await b.open(athena.toolbox, ToolContext(origin="acp", operator="lead"), [recording_tool("my_echo", calls)], None)
    keep_open = (await b.open(athena.toolbox, ToolContext(origin="acp", operator="lead"), None, None))[2]
    try:
        for bad in ("nope", token[:-1] + ("A" if token[-1] != "A" else "B"), None, 42):
            answers = await ask_bridge(host, port, {"token": bad, "op": "call", "name": "my_echo", "arguments": {}},
                                       {"token": token, "op": "list"})
            assert answers == [{"id": 0, "error": "unknown run"}]  # and the connection closed: nothing after it ran
        await b.close(token)
        assert await ask_bridge(host, port, {"token": token, "op": "call", "name": "my_echo", "arguments": {}}) == \
            [{"id": 0, "error": "unknown run"}]
        assert calls == []
    finally:
        await b.close(keep_open)


async def test_two_runs_never_see_each_others_tools(athena):
    sams: list[Any] = []
    priyas: list[Any] = []
    b = RunBridge()
    _, port, sam = await b.open(athena.toolbox, ToolContext(origin="acp", operator="agent"), [recording_tool("sam_only", sams)], None)
    _, port2, priya = await b.open(athena.toolbox, ToolContext(origin="acp", operator="lead"),
                                   [recording_tool("priya_only", priyas)], None)
    try:
        assert port == port2  # one socket, a token per run
        sam_list, priya_call = await ask_bridge("127.0.0.1", port, {"token": sam, "op": "list"},
                                                {"token": sam, "op": "call", "name": "priya_only", "arguments": {}})
        names = {t["name"] for t in sam_list["tools"]}
        assert "sam_only" in names and "priya_only" not in names
        assert priya_call["is_error"] and "Unknown tool" in priya_call["content"] and priyas == []
        (priya_list,) = await ask_bridge("127.0.0.1", port, {"token": priya, "op": "list"})
        assert "priya_only" in {t["name"] for t in priya_list["tools"]} and "sam_only" not in {t["name"] for t in priya_list["tools"]}
    finally:
        await b.close(sam)
        await b.close(priya)


@pytest.mark.parametrize("answer", ["allow", "reject"])
async def test_a_tool_that_needs_confirmation_asks_the_runs_permission_and_runs_only_on_allow(athena, answer):
    calls: list[Any] = []
    asked: list[str] = []

    async def permission(tool: Tool, tool_input: dict[str, Any], summary: str | None = None) -> str:
        asked.append(tool.name)
        return answer

    b = RunBridge()
    host, port, token = await b.open(athena.toolbox, ToolContext(origin="acp", operator="lead"),
                                     [recording_tool("my_close", calls, confirm=True, level=3)], permission)
    try:
        (out,) = await ask_bridge(host, port, {"token": token, "op": "call", "name": "my_close", "arguments": {}})
    finally:
        await b.close(token)
    assert asked == ["my_close"]
    if answer == "allow":
        assert out["content"] == "my_close ran for lead (acp)" and len(calls) == 1
    else:
        assert "declined" in out["content"] and calls == []
    assert athena.dispatcher.pending() == []  # a card, never a draft


async def test_without_a_permission_callback_a_tool_that_needs_confirmation_is_refused(athena):
    calls: list[Any] = []
    b = RunBridge()
    host, port, token = await b.open(athena.toolbox, ToolContext(origin="draft", operator="lead"),
                                     [recording_tool("my_close", calls, confirm=True, level=3)], None)
    try:
        (out,) = await ask_bridge(host, port, {"token": token, "op": "call", "name": "my_close", "arguments": {}})
    finally:
        await b.close(token)
    assert out["is_error"] and "can't show a confirmation card" in out["content"] and calls == []


async def test_closing_a_run_cancels_a_card_still_waiting_so_a_late_allow_runs_nothing(athena):
    calls: list[Any] = []
    waiting = asyncio.Event()
    answer: asyncio.Future[str] = asyncio.get_running_loop().create_future()

    async def permission(tool: Tool, tool_input: dict[str, Any], summary: str | None = None) -> str:
        waiting.set()
        return await answer

    b = RunBridge()
    host, port, token = await b.open(athena.toolbox, ToolContext(origin="acp", operator="lead"),
                                     [recording_tool("my_close", calls, confirm=True, level=3)], permission)
    reader, writer = await asyncio.open_connection(host, port)
    writer.write(json.dumps({"id": 1, "token": token, "op": "call", "name": "my_close", "arguments": {}}).encode() + b"\n")
    await writer.drain()
    await asyncio.wait_for(waiting.wait(), 10)
    await b.close(token)  # the run ended (the CLI stopped) while the card was still up
    await asyncio.sleep(0)
    assert answer.cancelled()
    writer.close()
    assert calls == []


async def test_a_line_longer_than_the_limit_is_refused(athena):
    b = RunBridge()
    host, port, token = await b.open(athena.toolbox, ToolContext(origin="acp", operator="lead"), None, None)
    try:
        reader, writer = await asyncio.open_connection(host, port)
        writer.write(b'{"token": "' + b"x" * (MAX_LINE + 10) + b'"}\n')
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), 10)
        assert json.loads(line)["error"] == "request too large"
        assert await asyncio.wait_for(reader.read(), 10) == b""  # and the connection closed
        writer.close()
    finally:
        await b.close(token)


async def test_the_socket_listens_only_while_a_run_is_open(athena):
    b = bridge()
    assert bridge() is b  # one per event loop
    host, port, token = await b.open(athena.toolbox, ToolContext(origin="acp", operator="lead"), None, None)
    await b.close(token)
    await asyncio.sleep(0)
    with pytest.raises(OSError):
        await asyncio.open_connection(host, port)


# ----- step 2: the helper is a proxy ------------------------------------------------------------------------------------


async def test_the_helpers_forwarding_lists_and_calls_through_the_bridge(athena):
    from athena.mcp_server import RUN_ENDED, BridgeClient

    calls: list[Any] = []
    b = RunBridge()
    host, port, token = await b.open(athena.toolbox, ToolContext(origin="acp", operator="lead"),
                                     [recording_tool("my_echo", calls)], None)
    client = BridgeClient(f"{host}:{port}", token)
    try:
        assert "my_echo" in {t["name"] for t in await client.list_tools()}
        assert await client.call_tool("my_echo", {"x": "hi"}) == ("my_echo ran for lead (acp)", False)
        content, is_error = await client.call_tool("no_such_tool", {})
        assert is_error and "Unknown tool" in content
        await b.close(token)
        assert await client.call_tool("my_echo", {}) == (RUN_ENDED, True)
        with pytest.raises(RuntimeError, match="run has ended"):
            await client.list_tools()
        assert len(calls) == 1
    finally:
        await b.close(token)
        await client.close()


async def test_a_call_waiting_on_a_card_does_not_hold_up_the_runs_other_calls(athena):
    from athena.mcp_server import BridgeClient

    calls: list[Any] = []
    answer: asyncio.Future[str] = asyncio.get_running_loop().create_future()

    async def permission(tool: Tool, tool_input: dict[str, Any], summary: str | None = None) -> str:
        return await answer

    b = RunBridge()
    host, port, token = await b.open(athena.toolbox, ToolContext(origin="acp", operator="lead"),
                                     [recording_tool("my_close", calls, confirm=True, level=3), recording_tool("my_echo", calls)],
                                     permission)
    client = BridgeClient(f"{host}:{port}", token)
    try:
        closing = asyncio.ensure_future(client.call_tool("my_close", {}))
        assert await asyncio.wait_for(client.call_tool("my_echo", {}), 10) == ("my_echo ran for lead (acp)", False)
        assert not closing.done()
        answer.set_result("allow")
        assert await asyncio.wait_for(closing, 10) == ("my_close ran for lead (acp)", False)
    finally:
        await b.close(token)
        await client.close()


async def test_athena_mcp_serve_under_a_run_reads_no_configuration_and_opens_no_database(athena, tmp_path):
    import os
    import sys
    from pathlib import Path

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    import athena as athena_pkg

    calls: list[Any] = []
    b = RunBridge()
    host, port, token = await b.open(athena.toolbox, ToolContext(origin="acp", operator="lead"),
                                     [recording_tool("my_echo", calls)], None)
    token_file = tmp_path / "run-token"
    token_file.write_text(token)
    empty = tmp_path / "cli-folder"
    empty.mkdir()
    env = {"ATHENA_BRIDGE": f"{host}:{port}", "ATHENA_RUN_TOKEN_FILE": str(token_file), "HOME": str(empty),
           "ATHENA_CONFIG": str(tmp_path / "no-such-athena.yaml"),  # reading any configuration would fail
           "PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(Path(athena_pkg.__file__).parents[1])}
    params = StdioServerParameters(command=sys.executable, args=["-m", "athena", "mcp-serve"], env=env, cwd=str(empty))
    try:
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            names = {t.name for t in (await session.list_tools()).tools}
            assert {"my_echo", "search_knowledge", "draft_reply"} <= names
            result = await session.call_tool("my_echo", {"x": "hi"})
            assert result.content[0].text == "my_echo ran for lead (acp)" and not result.is_error
    finally:
        await b.close(token)
    assert len(calls) == 1 and calls[0][1].operator == "lead"
    assert list(empty.iterdir()) == []  # no data folder, no database, no key file
