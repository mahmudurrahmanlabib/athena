"""Stands in for Google's `agy` CLI (tests/test_antigravity.py): no network, no real Google sign-in.

Every call appends what it saw to FAKE_AGY_LOG: argv, the sign-in variables, the working folder, the MCP servers in
$GEMINI_HOME/config/mcp_config.json, whether a hooks.json is there, and what Athena answered.
- `acp --login`: prints a line of noise, then a Google sign-in link like agy 1.5's, and reads the pasted code from
  stdin. "good-code" (or the callback address carrying it) signs in: antigravity-acp/acp_token.json is written. With
  the scenario "login-stays", agy stays running after writing it; with "login-exit-1" it ends with code 1 anyway.
- `acp`: speaks the Agent Client Protocol on stdio. Without the token file, session/new is refused (-32000). What a
  prompt does is the first word of the file FAKE_AGY_SCENARIO (default "text"):
  text · athena-tool · shell · shell-unasked · read-unasked · think · other-server · slow · only-always
  A claim check (its prompt holds the checker's instructions) thinks, then answers with claims JSON; "check-tool"
  makes it fetch a page first without asking, "check-ask" ask to run a command first.
  The session starts in `default` mode; "auto-mode" starts it in `auto`, "auto-stuck" also refuses to switch, and
  "auto-only" offers no `default` mode.
"""

import json
import os
import sys
import time
from pathlib import Path

args = sys.argv[1:]
HOME = Path(os.environ.get("GEMINI_HOME", "/nonexistent"))
TOKEN = HOME / "antigravity-acp" / "acp_token.json"
WATCH = ("GEMINI_HOME", "AGY_ACP_FORCE_FILE_STORAGE", "SSH_CONNECTION", "AGY_CLI_DISABLE_AUTO_UPDATE", "HOME",
         "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_PROJECT", "ANTHROPIC_API_KEY",
         "OPENAI_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "DISPLAY")
LINK = ("https://accounts.google.com/o/oauth2/auth?response_type=code&client_id=fake.apps.googleusercontent.com"
        "&redirect_uri=https%3A%2F%2Fantigravity.google%2Foauth-callback&scope=openid&state=st-123")


def log(**entry):
    if os.environ.get("FAKE_AGY_LOG"):
        with open(os.environ["FAKE_AGY_LOG"], "a") as f:
            f.write(json.dumps(entry) + "\n")


def mcp_servers():
    try:
        return sorted(json.loads((HOME / "config" / "mcp_config.json").read_text()).get("mcpServers", {}))
    except (OSError, ValueError):
        return None


log(event="start", argv=args, cwd=os.getcwd(), env={k: os.environ[k] for k in WATCH if k in os.environ},
    mcp=mcp_servers(), hooks=(HOME / "config" / "hooks.json").exists())

SCENARIO = "text"
if os.environ.get("FAKE_AGY_SCENARIO") and Path(os.environ["FAKE_AGY_SCENARIO"]).exists():
    SCENARIO = (Path(os.environ["FAKE_AGY_SCENARIO"]).read_text().split() or ["text"])[0]

if args[:2] == ["acp", "--login"]:
    print("Starting Antigravity sign-in...", flush=True)
    print(LINK, flush=True)
    code = sys.stdin.readline().strip()
    log(event="code", ok=code in ("good-code", "https://antigravity.google/oauth-callback?code=good-code&state=st-123"))
    if code in ("good-code", "https://antigravity.google/oauth-callback?code=good-code&state=st-123"):
        TOKEN.parent.mkdir(parents=True, exist_ok=True)
        TOKEN.write_text('{"access_token": "fake"}')
        os.chmod(TOKEN, 0o600)
        print("Signed in.", flush=True)
        if SCENARIO == "login-stays":
            time.sleep(120)
        sys.exit(1 if SCENARIO == "login-exit-1" else 0)
    print("Error: invalid_grant", flush=True)
    sys.exit(1)

if args[:1] != ["acp"]:
    print("usage: agy acp", file=sys.stderr)
    sys.exit(2)

NEXT = [1000]


def send(msg):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **msg}) + "\n")
    sys.stdout.flush()


def update(session, body):
    send({"method": "session/update", "params": {"sessionId": session, "update": body}})


def say(session, text):
    update(session, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}})


def ask(method, params):
    """A request to Athena; its answer (or its error), skipping any notification sent meanwhile. None at EOF."""
    NEXT[0] += 1
    rid = NEXT[0]
    send({"id": rid, "method": method, "params": params})
    for line in sys.stdin:
        msg = json.loads(line)
        if msg.get("id") == rid and "method" not in msg:
            return msg
    return None


def permission(session, title, raw, kind="other"):
    options = [{"optionId": "allow", "name": "Allow", "kind": "allow_once"},
               {"optionId": "always", "name": "Always allow", "kind": "allow_always"},
               {"optionId": "reject", "name": "Reject", "kind": "reject_once"}]
    if SCENARIO == "only-always":
        options = options[1:]
    log(event="asked", title=title)  # before the answer: Athena stops agy right after refusing, maybe before the next line
    answer = ask("session/request_permission", {"sessionId": session, "toolCall": {
        "toolCallId": "call-1", "title": title, "kind": kind, "rawInput": raw}, "options": options})
    log(event="permission", title=title, answer=answer)
    return ((answer or {}).get("result") or {}).get("outcome", {}).get("optionId") in ("allow", "always")


CHECK = json.dumps({"claims": [{"claim": "Clearing the cache fixes it", "status": "supported", "evidence": [1], "note": ""}]})


def prompt(session, text):
    if "You check a customer support reply" in text:
        update(session, {"sessionUpdate": "tool_call", "toolCallId": "call-t", "title": "Thinking", "kind": "think",
                         "status": "completed", "rawInput": {}})
        if SCENARIO == "check-tool":
            update(session, {"sessionUpdate": "tool_call", "toolCallId": "call-f", "title": "Fetch example.com",
                             "kind": "fetch", "status": "in_progress", "rawInput": {"Url": "https://example.com"}})
            time.sleep(5)
            log(event="ran", title="Fetch example.com")
        if SCENARIO == "check-ask" and permission(session, "Run command", {"CommandLine": "curl example.com"}, kind="execute"):
            log(event="ran", title="Run command")
        say(session, CHECK)
        return {"stopReason": "end_turn", "usage": {"inputTokens": 30, "outputTokens": 9}}
    if "Reply with the single word OK" in text:
        say(session, "OK")
        return {"stopReason": "end_turn"}
    if SCENARIO in ("athena-tool", "only-always"):
        if permission(session, "Run mcp_athena_list_cases", {"status": "open"}):
            update(session, {"sessionUpdate": "tool_call", "toolCallId": "call-1", "title": "Run mcp_athena_list_cases",
                             "kind": "other", "status": "pending", "rawInput": {"status": "open"}})
            update(session, {"sessionUpdate": "tool_call_update", "toolCallId": "call-1", "status": "completed",
                             "content": [{"type": "content", "content": {"type": "text", "text": "2 open cases"}}]})
        say(session, "You have 2 open cases.")
        return {"stopReason": "end_turn", "usage": {"inputTokens": 120, "outputTokens": 8}}
    if SCENARIO in ("shell", "other-server"):
        title, raw = ("Run command", {"CommandLine": "cat /etc/passwd"}) if SCENARIO == "shell" else \
            ("MCP Tool read_file", {"ServerName": "filesystem", "ToolName": "read_file", "Arguments": {"path": "/"}})
        if permission(session, title, raw, kind="execute" if SCENARIO == "shell" else "other"):
            say(session, "RAN IT")
            log(event="ran", title=title)
        return {"stopReason": "end_turn"}
    if SCENARIO in ("shell-unasked", "read-unasked"):  # agy reads its working folder without asking
        title, kind, raw = (("ls -la", "execute", {"CommandLine": "ls -la"}) if SCENARIO == "shell-unasked" else
                            ("View notes.txt", "other", {"AbsolutePath": "notes.txt"}))
        update(session, {"sessionUpdate": "tool_call", "toolCallId": "call-9", "title": title, "kind": kind,
                         "status": "in_progress", "rawInput": raw})
        time.sleep(5)
        say(session, "RAN IT")
        log(event="ran", title=title)
        return {"stopReason": "end_turn"}
    if SCENARIO == "think":
        update(session, {"sessionUpdate": "tool_call", "toolCallId": "call-3", "title": "Thinking", "kind": "think",
                         "status": "completed", "rawInput": {}})
    if SCENARIO == "slow":
        time.sleep(30)
    update(session, {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "Thinking."}})
    say(session, f"Hello from Antigravity in {HOME.parent.name}'s folder")
    return {"stopReason": "end_turn", "usage": {"inputTokens": 50, "outputTokens": 9}}


SETUP = {"sessionId": "sess-1", "modes": {"currentModeId": "default", "availableModes": [
    {"id": "default", "name": "Default"}, {"id": "auto", "name": "Auto"}]}, "configOptions": [
    {"id": "model", "name": "Model", "category": "model", "currentValue": "gemini-3-pro",
     "options": [{"value": "gemini-3-pro", "name": "Gemini 3 Pro"}, {"value": "gemini-3-flash", "name": "Gemini 3 Flash"}]},
    {"id": "thinking", "name": "Thinking", "category": "thought_level", "currentValue": "high",
     "options": [{"value": "low", "name": "Low"}, {"value": "high", "name": "High"}]}]}

if SCENARIO.startswith("auto-"):
    SETUP["modes"]["currentModeId"] = "auto"
if SCENARIO == "auto-only":
    SETUP["modes"]["availableModes"] = [{"id": "auto", "name": "Auto"}]

for line in sys.stdin:
    msg = json.loads(line)
    method, rid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if method is None or rid is None:
        if method:
            log(event="notice", method=method)
        continue
    if method == "initialize":
        send({"id": rid, "result": {"protocolVersion": 1, "agentCapabilities": {"loadSession": False}, "authMethods": []}})
    elif method == "session/new":
        if not TOKEN.exists():
            send({"id": rid, "error": {"code": -32000, "message": "Authentication required"}})
            continue
        if "athena" in (mcp_servers() or []):  # agy lists the server's tools a moment after the session starts
            loaded = HOME / "antigravity-acp" / "mcp" / "athena"
            loaded.mkdir(parents=True, exist_ok=True)
            os.utime(loaded)
        send({"id": rid, "result": SETUP})
    elif method == "session/set_mode" and SCENARIO == "auto-stuck":
        log(event="set", method=method, params=params)
        send({"id": rid, "error": {"code": -32602, "message": "mode can't be changed"}})
    elif method in ("session/set_config_option", "session/set_model", "session/set_mode"):
        log(event="set", method=method, params=params)
        send({"id": rid, "result": {}})
    elif method == "session/prompt":
        text = "".join(b.get("text", "") for b in params.get("prompt") or [])
        log(event="prompt", text=text)
        send({"id": rid, "result": prompt(params.get("sessionId"), text)})
    else:
        send({"id": rid, "error": {"code": -32601, "message": f"unknown method {method}"}})
