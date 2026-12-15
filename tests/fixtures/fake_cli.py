"""Stands in for the `claude` and `codex` CLIs: starts Athena's MCP server from the flags it was given,
calls one tool through it, and prints events in that CLI's output format."""

import asyncio
import json
import os
import sys
import tomllib

FLAVOR = os.environ["FAKE_CLI_FLAVOR"]  # claude | codex
args = sys.argv[1:]
prompt = sys.stdin.read()
if os.environ.get("FAKE_CLI_RECORD"):
    with open(os.environ["FAKE_CLI_RECORD"], "w") as f:
        json.dump({"argv": args, "prompt": prompt, "cwd": os.getcwd(), "cwd_files": os.listdir(os.getcwd()),
                   "tool_timeout": os.environ.get("MCP_TOOL_TIMEOUT")}, f)


def emit(obj):
    print(json.dumps(obj), flush=True)


if os.environ.get("FAKE_CLI_MODE") == "logged_out":
    if FLAVOR == "claude":
        emit({"type": "result", "subtype": "success", "is_error": True, "result": "Not logged in · Please run /login"})
    else:
        print("Error: Not signed in. Run `codex login`.", file=sys.stderr)
    sys.exit(1)

if FLAVOR == "claude":
    server = json.loads(args[args.index("--mcp-config") + 1])["mcpServers"]["athena"]
else:
    server = {}
    for i, a in enumerate(args):
        if a == "-c" and args[i + 1].startswith("mcp_servers.athena."):
            key, _, value = args[i + 1][len("mcp_servers.athena."):].partition("=")
            server[key] = tomllib.loads(f"v = {value}")["v"]


async def main():
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    # Claude Code passes its whole environment to MCP servers; PYTHONPATH (set by the test) makes the helper this
    # checkout's code even when the venv's editable install points at another worktree.
    env = {**server["env"], **({"PYTHONPATH": os.environ["PYTHONPATH"]} if os.environ.get("PYTHONPATH") else {})}
    params = StdioServerParameters(command=server["command"], args=server["args"], env=env)
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        names = [t.name for t in (await session.list_tools()).tools]
        tool_input = {"case_id": os.environ["FAKE_CASE_ID"], "body": "Could you share the exact error?", "kind": "info_request"}
        if FLAVOR == "claude":
            emit({"type": "system", "subtype": "init", "tools": [f"mcp__athena__{n}" for n in names]})
            emit({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "tu_1", "name": "mcp__athena__draft_reply", "input": tool_input}]}})
        else:
            emit({"type": "thread.started", "thread_id": "t1"})
            emit({"type": "item.started", "item": {"id": "i1", "type": "mcp_tool_call", "server": "athena",
                                                    "tool": "draft_reply", "arguments": tool_input, "status": "in_progress"}})
        result = await session.call_tool("draft_reply", tool_input)
        text = result.content[0].text
        final = f"Drafted an info request ({len(names)} tools available)."
        if FLAVOR == "claude":
            emit({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "tu_1", "content": [{"type": "text", "text": text}]}]}})
            emit({"type": "assistant", "message": {"content": [{"type": "text", "text": final}]}})
            emit({"type": "result", "subtype": "success", "is_error": False, "result": final,
                  "usage": {"input_tokens": 50, "cache_read_input_tokens": 5, "output_tokens": 10}})
        else:
            emit({"type": "item.completed", "item": {"id": "i1", "type": "mcp_tool_call", "server": "athena",
                                                      "tool": "draft_reply", "result": text, "status": "completed"}})
            emit({"type": "item.completed", "item": {"id": "i2", "type": "agent_message", "text": final}})
            emit({"type": "turn.completed", "usage": {"input_tokens": 40, "output_tokens": 8}})
            out = args[args.index("-o") + 1]
            with open(out, "w") as f:
                f.write(final)


asyncio.run(main())
