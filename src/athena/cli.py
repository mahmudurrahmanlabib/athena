"""`athena` command line: init, serve, acp, tick, ask, kb, doctor, demo."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import shutil
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .config import load_config

EXAMPLE = Path(__file__).parent / "example_config.yaml"


def _athena(args: argparse.Namespace) -> Any:
    from .runtime import Athena

    return Athena(load_config(args.config))


class _PrintListener:
    async def thought(self, text: str) -> None:
        print(f"\033[2m· {text.strip()}\033[0m", file=sys.stderr)

    async def text(self, text: str) -> None:
        print(text)

    async def tool_start(self, call_id: str, tool: Any, name: str, tool_input: dict[str, Any]) -> None:
        print(f"\033[36m→ {name}\033[0m {json.dumps(tool_input, default=str)[:160]}", file=sys.stderr)

    async def tool_end(self, call_id: str, name: str, output: str, is_error: bool) -> None:
        if is_error:
            print(f"\033[31m  ✗ {output[:300]}\033[0m", file=sys.stderr)


def cmd_init(args: argparse.Namespace) -> None:
    target = Path(args.config)
    if target.exists() and not args.force:
        sys.exit(f"{target} already exists (use --force to overwrite)")
    shutil.copy(EXAMPLE, target)
    athena = _athena(args)
    print(f"Wrote {target} and created the database at {athena.db.url}.")
    print("Next: pick model.provider (anthropic, openrouter, openai, claude-code, codex) and set its key or sign in,")
    print("add a reviewer token, enable connectors, then `athena doctor` and `athena serve`. See docs/PROVIDERS.md.")


def cmd_serve(args: argparse.Namespace) -> None:
    import uvicorn

    from .web.app import create_app

    athena = _athena(args)
    cfg = athena.config.web
    uvicorn.run(create_app(athena, run_loop=not args.no_loop), host=args.host or cfg.host, port=args.port or cfg.port,
                log_level="info", proxy_headers=True)


def cmd_acp(args: argparse.Namespace) -> None:
    from .acp.server import serve_stdio

    asyncio.run(serve_stdio(_athena(args), proactive=args.proactive))


def cmd_mcp_serve(args: argparse.Namespace) -> None:
    from .mcp_server import serve

    asyncio.run(serve(_athena(args)))


def cmd_tick(args: argparse.Namespace) -> None:
    async def go() -> None:
        athena = _athena(args)
        await athena.start()
        try:
            print(json.dumps(await athena.tick(wait=True, force_poll=True), indent=1))
        finally:
            await athena.stop()

    asyncio.run(go())


def cmd_ask(args: argparse.Namespace) -> None:
    async def go() -> None:
        athena = _athena(args)
        await athena.start()
        try:
            prompt = " ".join(args.prompt) or sys.stdin.read()
            result = await athena.ask(prompt, listener=_PrintListener())
            if result.queued_drafts:
                print(f"\nWaiting for approval: {', '.join(result.queued_drafts)}", file=sys.stderr)
        finally:
            await athena.stop()

    asyncio.run(go())


def cmd_kb_add(args: argparse.Namespace) -> None:
    athena = _athena(args)
    n = 0
    for raw in args.paths:
        for path in sorted(Path(raw).rglob("*.md")) if Path(raw).is_dir() else [Path(raw)]:
            text = path.read_text(errors="replace")
            title = next((ln.lstrip("# ").strip() for ln in text.splitlines() if ln.startswith("#")), path.stem)
            athena.knowledge.add(title, text, kind=args.kind, source=str(path), product=args.product, version=args.version,
                                 status="verified", created_by="cli")
            n += 1
    print(f"Added {n} verified knowledge entries.")


def cmd_doctor(args: argparse.Namespace) -> None:
    from .connectors import REGISTRY

    cfg = load_config(args.config)
    ok = True
    print(f"Athena {__version__} · config {args.config} ({'found' if Path(args.config).exists() else 'missing, using defaults'})")
    print(f"Database: {cfg.db_url}")
    athena = _athena(args)
    print(f"Model: {athena.brain.describe()} (effort {cfg.model.effort})")
    reason = athena.brain.provider.unavailable_reason
    if reason is None:
        print("  ✓ model access configured")
        login = _cli_login_status(cfg.model.provider, athena.brain.provider)
        if login:
            signed_in, line = login
            ok = ok and signed_in
            print(f"  {'✓' if signed_in else '✗'} {line}")
    else:
        ok = False
        print(f"  ✗ {reason} (Athena runs supervisor-only until this is fixed)")
    if not cfg.reviewers:
        ok = False
        print("  ✗ no reviewers: nobody can approve customer messages")
    for r in cfg.reviewers:
        print(f"  reviewer {r.id}: up to L{r.max_level}{' · web token set' if r.token else ' · NO web token'}"
              f"{' · telegram' if r.telegram_id else ''}{' · ACP operator' if r.acp else ''}")
    print(f"Connectors ({len(cfg.connectors)}); available types: {', '.join(sorted(REGISTRY))}")
    for c in athena.connectors.all():
        print(f"  ✓ {c.name} ({c.type}): {', '.join(sorted(c.capabilities))}")
    if cfg.mcp_servers:
        async def check() -> None:
            tools = await athena.mcp.start(cfg.mcp_servers)
            print(f"MCP: {len(athena.mcp.connections)}/{len(cfg.mcp_servers)} servers up, {len(tools)} tools")
            await athena.mcp.stop()
        asyncio.run(check())
    print("Ready." if ok else "Fix the ✗ items above.")


def _cli_login_status(provider_name: str, provider: Any) -> tuple[bool, str] | None:
    """For CLI providers, ask the CLI itself whether it's signed in."""
    import subprocess

    command = {"claude-code": ["auth", "status"], "codex": ["login", "status"]}.get(provider_name)
    if not command:
        return None
    try:
        out = subprocess.run([provider.executable(), *command], capture_output=True, text=True, timeout=20)
    except Exception as e:
        return False, f"couldn't check {provider.binary} sign-in: {e}"
    raw = (out.stdout + out.stderr).strip()
    try:  # `claude auth status` prints JSON
        info = json.loads(out.stdout)
        if info.get("loggedIn"):
            return True, f"{provider.binary}: signed in via {info.get('authMethod', 'unknown')}"
        return False, f"{provider.binary}: not signed in (run `{provider.login_hint}`)"
    except (ValueError, AttributeError):
        pass
    first = raw.splitlines()[0] if raw else "no output"
    if out.returncode != 0 or "not logged in" in raw.lower():
        return False, f"{provider.binary}: {first} (run `{provider.login_hint}`)"
    return True, f"{provider.binary}: {first}"


def cmd_demo(args: argparse.Namespace) -> None:
    """Seed a sample ticket, a burst of correlated alerts, and a knowledge entry to try Athena locally."""
    from .events import InboundEvent

    async def go() -> None:
        athena = _athena(args)
        athena.knowledge.add(
            "Backups fail with 'disk quota exceeded'",
            "Symptom: scheduled backups fail with 'disk quota exceeded'.\nCause: local backup archives are kept on the "
            "server and fill the disk.\nFix: 1) Settings → Backups → set retention to 3. 2) Run 'Clean old archives'. "
            "3) Trigger a manual backup and confirm it completes.",
            kind="known_issue", product="hosting", source="demo", status="verified", created_by="demo")
        r = await athena.ingest(InboundEvent(
            event_type="case.message.received", source="demo", idempotency_key="demo-ticket-1",
            payload={"thread_ref": "demo-1", "subject": "Backups failing since Monday",
                     "body": "Hi, our nightly backups for shop.example.com have failed three nights in a row. The log says "
                             "'disk quota exceeded'. We changed nothing. Can you help? — Priya",
                     "customer": {"name": "Priya Raman", "email": "priya@example.com"}}))
        print(f"Ticket → {r.case_id}")
        for n in range(1, 4):
            r = await athena.ingest(InboundEvent(
                event_type="monitor.alert", source="demo", idempotency_key=f"demo-alert-{n}",
                payload={"resource": f"site{n}.example.net", "status": "down", "message": f"HTTP 502 Bad Gateway from site{n}.example.net"}))
        print(f"3 alerts → 1 incident {r.incident_id}")
        print("Run `athena tick` to let Athena work them, then open the console with `athena serve`.")

    asyncio.run(go())


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="athena", description="Athena: one proactive AI agent for your whole support desk.")
    parser.add_argument("-c", "--config", default=os.environ.get("ATHENA_CONFIG", "athena.yaml"))
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--version", action="version", version=f"athena {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="write athena.yaml and create the database")
    p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_init)

    p = sub.add_parser("serve", help="run the proactive loop, webhooks, and the approval console")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.add_argument("--no-loop", action="store_true", help="serve HTTP only; run the loop elsewhere")
    p.set_defaults(fn=cmd_serve)

    p = sub.add_parser("acp", help="speak Agent Client Protocol on stdio (for Zed, JetBrains, other ACP clients)")
    p.add_argument("--proactive", action="store_true", help="also run the proactive loop in this process")
    p.set_defaults(fn=cmd_acp)

    p = sub.add_parser("mcp-serve", help="expose Athena's tools as a stdio MCP server (used by the claude-code and codex providers)")
    p.set_defaults(fn=cmd_mcp_serve)

    p = sub.add_parser("tick", help="run one proactive cycle and wait for it")
    p.set_defaults(fn=cmd_tick)

    p = sub.add_parser("ask", help="ask Athena something from the terminal")
    p.add_argument("prompt", nargs="*")
    p.set_defaults(fn=cmd_ask)

    p = sub.add_parser("kb", help="knowledge base")
    kb = p.add_subparsers(dest="kb_command", required=True)
    k = kb.add_parser("add", help="add markdown files or folders as verified knowledge")
    k.add_argument("paths", nargs="+")
    k.add_argument("--product")
    k.add_argument("--version")
    k.add_argument("--kind", default="doc", choices=["doc", "procedure", "known_issue", "policy"])
    k.set_defaults(fn=cmd_kb_add)

    p = sub.add_parser("doctor", help="check configuration, credentials, connectors")
    p.set_defaults(fn=cmd_doctor)

    p = sub.add_parser("demo", help="seed sample data to try Athena locally")
    p.set_defaults(fn=cmd_demo)

    args = parser.parse_args(argv)
    logging.basicConfig(stream=sys.stderr, level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    args.fn(args)


if __name__ == "__main__":
    main()
