"""Stands in for `claude` or `codex` as the claim checker (tests/test_claim_check_cli.py): no network, no real sign-in.

A run whose prompt is the claim check answers with claims JSON and appends what it saw (argv, prompt, sign-in
variables) to FAKE_CHECK_LOG. Anything else (connecting, testing a person's sign-in) is handed to fake_personal_cli.py.
FAKE_CHECK_MODE (a file) says how the check answers: "claims" (the default) or "tool" (it calls a tool first).
"""

import json
import os
import runpy
import sys
from pathlib import Path

FLAVOR = os.environ["FAKE_AI_FLAVOR"]
args = sys.argv[1:]
MARK = "You check a customer support reply"
WATCH = ("CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY")


def emit(obj):
    print(json.dumps(obj), flush=True)


prompt = ""
if (args[:1] == ["exec"] or "-p" in args) and not sys.stdin.isatty():
    prompt = sys.stdin.read()
system = args[args.index("--system-prompt") + 1] if "--system-prompt" in args else ""
if MARK not in prompt and MARK not in system:
    sys.argv = [str(Path(__file__).parent / "fake_personal_cli.py"), *args]
    runpy.run_path(sys.argv[0], run_name="__main__")
    sys.exit(0)

mode_file = os.environ.get("FAKE_CHECK_MODE", "")
mode = Path(mode_file).read_text().strip() if mode_file and Path(mode_file).exists() else "claims"
with open(os.environ["FAKE_CHECK_LOG"], "a") as f:
    f.write(json.dumps({"flavor": FLAVOR, "argv": args, "prompt": prompt,
                        "env": {k: os.environ[k] for k in WATCH if k in os.environ}}) + "\n")
answer = json.dumps({"claims": [{"claim": "Clearing the cache fixes it", "status": "supported", "evidence": [1], "note": ""}]})

if FLAVOR == "claude":
    if mode == "tool":
        emit({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "WebFetch",
                                                            "input": {"url": "https://example.com"}}]}})
    emit({"type": "assistant", "message": {"content": [{"type": "text", "text": answer}]}})
    emit({"type": "result", "subtype": "success", "is_error": False, "result": answer, "usage": {"input_tokens": 30, "output_tokens": 9}})
    sys.exit(0)

emit({"type": "thread.started", "thread_id": "t1"})
if mode == "tool":
    emit({"type": "item.started", "item": {"id": "i0", "type": "web_search", "query": "quiz cache"}})
emit({"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": answer}})
emit({"type": "turn.completed", "usage": {"input_tokens": 20, "output_tokens": 7}})
if "-o" in args:
    Path(args[args.index("-o") + 1]).write_text(answer)
sys.exit(0)
