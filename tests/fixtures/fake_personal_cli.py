"""Stands in for a person's own `claude` or `codex` CLI (ai_connections.py tests): no network, no real sign-in.

FAKE_AI_FLAVOR is claude | codex. Every call appends what it saw (argv and the sign-in variables) to FAKE_AI_LOG.
- claude: a token ending in "good" works; any other token is refused the way Claude Code refuses it (401).
- codex: `login --device-auth` prints the link and code like Codex 0.163 (with its colours), then waits for
  $CODEX_HOME/approve (the person signing in) or $CODEX_HOME/deny; `login --with-api-key` and `login status` keep
  auth.json in CODEX_HOME; `exec` answers only when signed in.
"""

import json
import os
import sys
import time
from pathlib import Path

FLAVOR = os.environ["FAKE_AI_FLAVOR"]
args = sys.argv[1:]
WATCH = ("CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
         "OPENAI_API_KEY", "CODEX_API_KEY")
if os.environ.get("FAKE_AI_LOG"):
    with open(os.environ["FAKE_AI_LOG"], "a") as f:
        f.write(json.dumps({"flavor": FLAVOR, "argv": args, "env": {k: os.environ[k] for k in WATCH if k in os.environ}}) + "\n")


def emit(obj):
    print(json.dumps(obj), flush=True)


if FLAVOR == "claude":
    if "-p" in args and not sys.stdin.isatty():
        sys.stdin.read()
    token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "")
    ok = token.endswith("good")
    stream = "stream-json" in args
    if not ok:
        emit({"type": "result", "subtype": "success", "is_error": True, "api_error_status": 401,
              "result": "Failed to authenticate. API Error: 401 OAuth access token is invalid."})
        sys.exit(1)
    text = f"Hello from Claude Code, token ending {token[-8:]}"
    if stream:
        emit({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}})
        emit({"type": "result", "subtype": "success", "is_error": False, "result": text,
              "usage": {"input_tokens": 12, "output_tokens": 5}})
    else:
        emit({"type": "result", "subtype": "success", "is_error": False, "result": "OK"})
    sys.exit(0)

home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
auth = home / "auth.json"
if args[:1] == ["login"]:
    if "--device-auth" in args:
        print("\nWelcome to Codex [v\x1b[90m0.163.0\x1b[0m]\n\x1b[90mOpenAI's command-line coding agent\x1b[0m\n", flush=True)
        print("Follow these steps to sign in with ChatGPT using device code authorization:\n", flush=True)
        print("1. Open this link in your browser and sign in to your account\n   \x1b[94mhttps://auth.openai.com/codex/device\x1b[0m\n",
              flush=True)
        print("2. Enter this one-time code \x1b[90m(expires in 15 minutes)\x1b[0m\n   \x1b[94mMWC1-V1RBG\x1b[0m\n", flush=True)
        for _ in range(int(float(os.environ.get("FAKE_AI_WAIT", "20")) * 20)):  # seconds to wait for the person
            if (home / "approve").exists():
                auth.write_text(json.dumps({"auth_mode": "chatgpt", "tokens": {"access_token": "chatgpt-session"}}))
                print("Successfully logged in", flush=True)
                sys.exit(0)
            if (home / "deny").exists():
                print("Error: device code expired or was denied", flush=True)
                sys.exit(1)
            time.sleep(0.05)
        sys.exit(1)
    if "--with-api-key" in args:
        key = sys.stdin.read().strip()
        print("Reading API key from stdin...")
        auth.write_text(json.dumps({"OPENAI_API_KEY": key}))
        os.chmod(auth, 0o600)
        print("Successfully logged in")
        sys.exit(0)
    if "status" in args:
        if not auth.exists():
            print("Not logged in")
            sys.exit(1)
        data = json.loads(auth.read_text())
        print("Logged in using an API key - sk-***" if data.get("OPENAI_API_KEY") else "Logged in using ChatGPT")
        sys.exit(0)
if args[:1] == ["exec"]:
    if not sys.stdin.isatty():
        sys.stdin.read()
    if not auth.exists():
        emit({"type": "error", "message": "Not logged in. Run codex login."})
        sys.exit(1)
    data = json.loads(auth.read_text())
    if str(data.get("OPENAI_API_KEY", "")).endswith("bad"):
        emit({"type": "turn.failed", "error": {"message": "401 Unauthorized: Incorrect API key provided"}})
        sys.exit(1)
    text = f"Hello from Codex in {home.parent.name}'s folder"
    emit({"type": "thread.started", "thread_id": "t1"})
    emit({"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": text}})
    emit({"type": "turn.completed", "usage": {"input_tokens": 9, "output_tokens": 4}})
    if "-o" in args:
        Path(args[args.index("-o") + 1]).write_text(text)
    sys.exit(0)
print(f"fake codex: unexpected {args}", file=sys.stderr)
sys.exit(2)
