"""`athena` command line: an interactive session with no command, plus init, serve, acp, tick, ask, kb, doctor, demo."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import secrets
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from . import __version__
from .config import athena_home, config_path, load_config

EXAMPLE = Path(__file__).parent / "example_config.yaml"
ENV_TEMPLATE = """\
# Athena's secrets, read automatically from next to athena.yaml. Keep this file private.
# ANTHROPIC_API_KEY=            # for model.provider anthropic (or OPENROUTER_API_KEY / OPENAI_API_KEY)

# Web console / API passwords per reviewer (user names: lead, agent1)
ATHENA_LEAD_TOKEN={lead}
ATHENA_AGENT1_TOKEN={agent1}

# Inbound webhooks and intake
ATHENA_INTAKE_TOKEN={intake}
ATHENA_MONITORING_TOKEN={monitoring}

# Connector secrets go here too (FREESCOUT_API_KEY, CHATWOOT_API_TOKEN, ...): see .env.example in the repo.
"""


def _banner() -> None:
    """Athena's picture and name, for people at a terminal (never in service logs)."""
    if sys.stderr.isatty():
        from .banner import banner

        sys.stderr.write(banner())
        sys.stderr.flush()


def _athena(args: argparse.Namespace) -> Any:
    from . import running
    from .runtime import Athena

    cfg = load_config(args.config)
    _in_use(cfg.data_dir, running.announce)
    return Athena(cfg)


def _in_use(data_dir: str, announce: Any) -> Any:
    from .running import RunningError

    try:
        return announce(data_dir)
    except RunningError as e:
        sys.exit(f"athena can't start: {e}.")


def _clear_stale_run_folders(athena: Any) -> threading.Thread:
    """On start, remove the run folders earlier processes left in the temp directory (providers/cli.py). On its own
    thread: after a bad spell there can be tens of thousands, and Athena should answer while they go."""
    from .providers.cli import clear_stale_run_folders

    def clear() -> None:
        try:
            clear_stale_run_folders(athena.config)
        except Exception:  # noqa: BLE001  housekeeping never stops a start
            logging.getLogger("athena.cli").exception("clearing stale run folders failed")

    thread = threading.Thread(target=clear, name="athena-stale-run-folders", daemon=True)
    thread.start()
    return thread


def _init(target: Path) -> None:
    """Writes athena.yaml with its database beside it, plus a .env of fresh tokens if there isn't one."""
    from . import running
    from .runtime import Athena

    home = target.parent.resolve()
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    _in_use(os.environ.get("ATHENA_DATA_DIR") or str(home / "data"), running.announce)
    target.write_text(EXAMPLE.read_text().replace("data_dir: ./data", f"data_dir: {home / 'data'}", 1))
    env = home / ".env"
    if not env.exists():
        env.write_text(ENV_TEMPLATE.format(lead=secrets.token_hex(16), agent1=secrets.token_hex(16),
                                           intake=secrets.token_hex(24), monitoring=secrets.token_hex(24)))
        env.chmod(0o600)
    athena = Athena(load_config(target))
    print(f"Set up Athena in {home}: athena.yaml, .env, and the database at {athena.db.url}.")
    print(f"Next: pick model.provider in {target} (anthropic, openrouter, openai, claude-code, codex), put its key in")
    print(f"{env} or sign in to that CLI, then run `athena doctor`. Type `athena` in any terminal to talk to her.")


def cmd_init(args: argparse.Namespace) -> None:
    target = Path(args.config or os.environ.get("ATHENA_CONFIG") or athena_home() / "athena.yaml")
    if target.exists() and not args.force:
        sys.exit(f"{target} already exists (use --force to overwrite)")
    _banner()
    _init(target)


def cmd_chat(args: argparse.Namespace) -> None:
    """`athena` alone: an interactive session at a terminal, or a one-shot answer for piped input."""
    if not sys.stdin.isatty():
        args.prompt = []
        return cmd_ask(args)
    path = Path(args.config)
    _banner()
    if not path.exists():
        answer = input(f"Athena isn't set up on this device yet. Set her up in {path.parent}? [Y/n] ")
        if answer.strip().lower() not in ("", "y", "yes"):
            return
        _init(path)
        print()
    try:
        from . import tui
    except ImportError as e:  # installed before the TUI's dependencies: reinstall to get it
        print(f"(The terminal UI needs {e.name}: reinstall Athena, e.g. `pipx install --editable . --force`.)\n")
        tui = None
    if tui is not None and tui.available():
        tui.run(_athena(args))
    else:
        from .terminal import run

        run(_athena(args))


def cmd_serve(args: argparse.Namespace) -> None:
    import uvicorn

    from . import restart
    from .web.app import create_app

    athena = _athena(args)
    cfg = athena.config.web
    _banner()
    _clear_stale_run_folders(athena)
    server = uvicorn.Server(uvicorn.Config(create_app(athena, run_loop=not args.no_loop), host=args.host or cfg.host,
                                           port=args.port or cfg.port, log_level="info", proxy_headers=True,
                                           timeout_graceful_shutdown=restart.GRACE_SECONDS))
    restart.register_server(server)  # Settings → Configuration → Restart Athena stops it, then:
    server.run()
    if restart.requested():
        restart.exec_now()


def cmd_acp(args: argparse.Namespace) -> None:
    from .acp.server import serve_stdio

    athena = _athena(args)
    _clear_stale_run_folders(athena)
    asyncio.run(serve_stdio(athena, proactive=args.proactive))


def cmd_ai_exec(args: argparse.Namespace) -> None:
    """Run a command as one person's own AI: their connected sign-in and their own folder, and none of the server's
    secrets in its environment. The chat app starts its per-person Claude Code agent this way
    (AGENT_CLAUDE_COMMAND=athena ai-exec --person {person} claude-code -- claude-agent-acp)."""
    import shutil

    from . import ai_connections as ai

    command = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
    if not command:
        sys.exit("athena ai-exec: give the command to run after --")
    if args.provider not in ai.PERSONAL:
        sys.exit(f"athena ai-exec: {args.provider} is not a personal AI ({', '.join(ai.PERSONAL)})")
    athena = _athena(args)
    user = athena.accounts.get(args.person) if athena.accounts is not None else None
    if athena.accounts is not None and (user is None or user.disabled):
        sys.exit(f"athena ai-exec: no account {args.person!r}, or it is turned off")
    try:
        env = ai.agent_env(athena, args.person, args.provider)
    except ai.PersonalAIError as exc:
        sys.exit(str(exc))
    exe = shutil.which(command[0], path=env.get("PATH"))
    if exe is None:
        sys.exit(f"athena ai-exec: {command[0]} was not found")
    sys.stdout.flush()
    os.execve(exe, command, env)


def cmd_mcp_serve(args: argparse.Namespace) -> None:
    if getattr(args, "http", False):
        _mcp_http(args)
        return
    from .mcp_server import bridged_from_env, serve, serve_bridged

    if (bridged := bridged_from_env()) is not None:  # under a Claude Code or Codex run: no configuration, no database
        asyncio.run(serve_bridged(*bridged))
        return
    asyncio.run(serve(_athena(args)))


def _mcp_http(args: argparse.Namespace) -> None:
    """The remote MCP server (PRD R17) on its own: /mcp, its OAuth routes, and the sign-in and consent pages, without
    the proactive loop (run `athena serve` for that)."""
    import uvicorn

    from . import running
    from .runtime import Athena
    from .web.app import create_app

    cfg = load_config(args.config)
    if not cfg.feature("accounts"):
        raise SystemExit("The remote MCP server signs people in with Athena accounts: set `features: {accounts: true}` first.")
    cfg.features["remote_mcp"] = True
    _in_use(cfg.data_dir, running.announce)
    athena = Athena(cfg)
    uvicorn.run(create_app(athena, run_loop=False), host=args.host or cfg.web.host, port=args.port or cfg.web.port,
                log_level="info", proxy_headers=True)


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
    from .terminal import TerminalListener

    async def go() -> None:
        athena = _athena(args)
        await athena.start()
        try:
            prompt = " ".join(args.prompt) or sys.stdin.read()
            result = await athena.ask(prompt, listener=TerminalListener())
            if result.queued_drafts:
                print(f"\nWaiting for approval: {', '.join(result.queued_drafts)}", file=sys.stderr)
        finally:
            await athena.stop()

    asyncio.run(go())


def cmd_jev_ask(args: argparse.Namespace) -> None:
    """One typed question to Jev (features.jev), for a smoke test: yes/no by default, --choice a,b,c or --score."""
    import json

    athena = _athena(args)
    text = args.text if args.text is not None else sys.stdin.read()
    why = athena.jev.unavailable_reason()
    if why is not None:
        print(f"Jev can't be asked: {why}", file=sys.stderr)
        sys.exit(1)

    async def go() -> Any:
        state = {"text": text}
        if args.choice:
            return await athena.jev.ask_choice(args.question, {o.strip(): None for o in args.choice.split(",") if o.strip()},
                                               state, purpose="cli")
        if args.score:
            return await athena.jev.ask_score(args.question, state, purpose="cli")
        return await athena.jev.ask_yes_no(args.question, state, purpose="cli")

    answer = asyncio.run(go())
    if answer is None:
        print(f"No answer: {athena.jev.status()['reason'] or 'Jev did not answer'}", file=sys.stderr)
        sys.exit(1)
    print(json.dumps({"value": answer.value, "confidence": answer.confidence, "reason": answer.reason,
                      "probabilities": answer.probabilities}, indent=1))


def cmd_kb_add(args: argparse.Namespace) -> None:
    """Markdown files as verified knowledge of one product (--product: its slug, name or id)."""
    athena = _athena(args)
    product = athena.products.find(args.product)
    if product is None:
        names = ", ".join(p.slug for p in athena.products.all())
        sys.exit(f"athena kb add: no product “{args.product}”. Every knowledge entry belongs to a product: "
                 + (f"use one of {names}." if names else "add one first (`products:` in athena.yaml, or in the console)."))
    n = 0
    for raw in args.paths:
        for path in sorted(Path(raw).rglob("*.md")) if Path(raw).is_dir() else [Path(raw)]:
            text = path.read_text(errors="replace")
            title = next((ln.lstrip("# ").strip() for ln in text.splitlines() if ln.startswith("#")), path.stem)
            athena.knowledge.add(title, text, kind=args.kind, source=str(path), product_id=product.id, version=args.version,
                                 status="verified", created_by="cli")
            n += 1
    print(f"Added {n} verified knowledge entries to {product.name or product.slug}.")


def cmd_team(args: argparse.Namespace) -> None:
    """`athena team invite <reviewer>` and `athena team list`: people who said "Hello Athena"."""
    athena = _athena(args)
    if args.team_command == "invite":
        try:
            code = athena.team.invite(args.reviewer)
        except ValueError as e:
            sys.exit(str(e))
        print(f"Invite code for {args.reviewer}: {code}")
        print("They DM the Athena bot `hello athena`, then `code " + code + "`. It works once, for 7 days.")
        return
    members = athena.team.members()
    if not members:
        print("Nobody has said Hello Athena yet.")
    for m in members:
        state = "opted in" if m.opted_in_at else f"setup: {(m.setup or {}).get('step', '-')}"
        print(f"{m.principal_id or '(unlinked)'} · {m.surface} {m.chat_user_id} · {state} · {m.timezone} "
              f"{m.work_start}-{m.work_end} · notify {m.notify_level}{' · paused' if m.paused_until else ''}")
def _product(args: argparse.Namespace, *, needs_onboarding: bool = True) -> tuple[Any, Any]:
    athena = _athena(args)
    if needs_onboarding and not athena.config.feature("product_onboarding"):
        sys.exit("Products are off. Turn them on with `features: {product_onboarding: true}` in athena.yaml.")
    if getattr(args, "slug", None) is None:
        return athena, None
    product = athena.products.resolve(args.slug) or athena.products.get(args.slug)
    if product is None:
        sys.exit(f"No product '{args.slug}'. Known: {', '.join(p.slug for p in athena.products.all()) or 'none (add products: to athena.yaml)'}")
    return athena, product


def cmd_product_list(args: argparse.Namespace) -> None:
    athena, _ = _product(args)
    for p in athena.products.all():
        status = athena.onboarding.status(p.id).get("status") or "not onboarded"
        print(f"{p.slug:24} {p.name:30} {len(athena.sources.list(p.id))} source(s)  {status}")


def cmd_product_add_source(args: argparse.Namespace) -> None:
    from .sources import SourceError

    athena, product = _product(args)
    settings = json.loads(args.settings) if args.settings else {}
    if args.tool:
        settings["tool"] = args.tool
    try:
        src = athena.sources.add(product.id, kind=args.kind, url=args.url, mcp_server=args.mcp_server, trust=args.trust,
                                 schedule=args.schedule, settings=settings, actor="cli")
    except SourceError as e:
        sys.exit(str(e))
    print(f"Added {src.kind} source {src.id} to {product.name}. Run `athena product sync {product.slug}` or onboard it.")


async def _with_mcp(athena: Any, work: Any) -> Any:
    """MCP-backed sources need their servers connected, as `athena serve` does."""
    await athena.start()
    try:
        return await work
    finally:
        await athena.stop()


def cmd_product_sync(args: argparse.Namespace) -> None:
    athena, product = _product(args)
    for report in asyncio.run(_with_mcp(athena, athena.sources.sync_product(product.id, actor="cli"))):
        print(report.summary())


def cmd_product_onboard(args: argparse.Namespace) -> None:
    athena, product = _product(args)
    summary = asyncio.run(_with_mcp(athena, athena.onboarding.run(product.id, actor="cli")))
    for line in summary["notes"]:
        print(line)
    print(f"{summary['extracted']} proposed knowledge entries. Settings proposal {summary['proposal_id']} waits for a lead: "
          f"{athena.config.web.public_url.rstrip('/')}/drafts/{summary['draft_id']}")


def cmd_product_import(args: argparse.Namespace) -> None:
    from .sources import SourceError

    athena, product = _product(args)
    for raw in args.paths:
        try:
            entry = asyncio.run(athena.sources.import_upload(product.id, Path(raw).name, Path(raw).read_bytes(),
                                                              visibility="public" if args.public else "internal", actor="cli"))
        except (SourceError, OSError) as e:
            sys.exit(f"{raw}: {e}")
        print(f"{raw}: {entry.id} ({entry.visibility})")


def _rules_author(athena: Any, who: str, product: Any) -> str:
    """The person --as names (an id or a sign-in email), as long as they could save these rules on the console: they
    add and edit products and can see this one. A Viewer's name can't be put on a save they couldn't make."""
    from . import permissions
    from .identity import read_only
    from .policy import Level
    from .scope import scope_for

    person = athena.identity.get(who) or athena.identity.find_by_email(who)
    if person is None:
        sys.exit(f"Nobody called '{who}' can sign in here.")
    may = permissions.allows(person, "products") or (athena.accounts is None and person.max_level >= Level.PRIVILEGED
                                                     and not read_only(person))
    if not may or not scope_for(person).allows(product.id):
        sys.exit(f"{person.name or person.id} can't change {product.name}'s reply rules: that takes a Lead or Admin "
                 "who can see the product.")
    return person.id


def cmd_product_rules(args: argparse.Namespace) -> None:
    """The team's reply rules for one product: print them, an earlier version, or save new ones. A save is the CLI's
    own (actor "cli") unless --as names a person; it is audited and the text it replaces is kept."""
    from . import product_voice

    athena, product = _product(args, needs_onboarding=False)
    if not athena.config.feature("product_reply_rules"):
        sys.exit("Reply rules are off. Turn them on with `features: {product_reply_rules: true}` in athena.yaml.")
    record = product_voice.rules_record(product)
    if args.previous:
        if not record["previous"]:
            sys.exit(f"{product.name} has no earlier reply rules.")
        for n, old in enumerate(record["previous"]):
            print(f"--- {n} (--hash {old['hash']}): saved by {old.get('saved_by') or 'unknown'} {old.get('saved_at') or ''}".rstrip())
            print(old.get("text") or "(empty)")
        return
    if args.file is None and args.restore is None:
        if not record["rules"]:
            print(f"{product.name} has no reply rules.", file=sys.stderr)
            return
        print(record["rules"])
        if record["warning"]:
            print(record["warning"], file=sys.stderr)
        return
    actor = "cli"
    if args.actor:
        actor = _rules_author(athena, args.actor, product)
    if args.restore is not None:
        # The number alone could name another version by now (a save since --previous shifts them): the hash says which.
        if not args.hash:
            sys.exit(f"Say which version with --hash too, as `athena product rules {product.slug} --previous` shows it.")
        if not 0 <= args.restore < len(record["previous"]) or record["previous"][args.restore]["hash"] != args.hash:
            sys.exit(f"Earlier version {args.restore} with hash {args.hash} isn't kept any more (the rules may have been "
                     f"saved since). See `athena product rules {product.slug} --previous`.")
        text, via = record["previous"][args.restore]["text"], "cli (put back)"
    else:
        try:
            text = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
        except UnicodeDecodeError:
            sys.exit(f"{args.file} isn't UTF-8 text. Save it as UTF-8 and try again.")
        except OSError as e:
            sys.exit(f"{args.file}: {e}")
        via = "cli"
    try:
        changed = product_voice.save_rules(athena.db, athena.config.organization_id, product.id, text, actor=actor, via=via)
    except product_voice.VoiceError as e:
        sys.exit(str(e))
    if not changed:
        print(f"{product.name}'s reply rules were already that text.")
        return
    saved = athena.products.get(product.id)
    print(f"Saved {product.name}'s reply rules ({len(saved.reply_rules or '') if saved else 0:,} characters). "
          f"The earlier text is kept: `athena product rules {product.slug} --previous`.")
    if saved is not None and (warning := product_voice.code_block_problem(saved.reply_rules)):
        print(warning, file=sys.stderr)


def cmd_sync_helpdesk(args: argparse.Namespace) -> None:
    """Round 10: record what Athena missed in the helpdesk (team replies, status, owner), reading only."""
    from .helpdesk_sync import sync

    async def go() -> None:
        athena = _athena(args)
        try:
            result = await sync(athena, open_only=not args.all, dry_run=args.dry_run, limit=args.limit)
        finally:
            for conn in athena.connectors.all():
                with contextlib.suppress(Exception):
                    await conn.stop()
        verb = "Would change" if args.dry_run else "Changed"
        for change in result.cases:
            print(change.line())
        print(f"{verb} {result.changed} of {result.checked} cases"
              + (f"; {result.gone} no longer in the helpdesk" if result.gone else "")
              + (f"; {result.errors} couldn't be read" if result.errors else "") + ".")

    asyncio.run(go())


def cmd_backup(args: argparse.Namespace) -> None:
    """A consistent copy of Athena's SQLite database (and the console's override file with its record of trusted secrets),
    safe while Athena runs.
    Never copies .env: it holds the secrets, so it is backed up separately (docs/DEPLOYMENT.md, Backups).
    With a word after it (create, list, restore) it is about whole archives instead: cmd_backup_archive."""
    if args.what:
        return cmd_backup_archive(args)
    if args.force:
        sys.exit("--force goes with: athena backup restore")
    import time

    from sqlalchemy.engine import make_url

    from . import running
    from .backup import BackupError, backup_sqlite, copy_private, prune, verify

    cfg = load_config(args.config)
    url = make_url(cfg.db_url)  # never printed whole: a Postgres URL can carry its password
    if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:":
        sys.exit(f"athena backup copies SQLite databases only; this one is {url.get_backend_name()}, so back it up "
                 "with pg_dump (docs/DEPLOYMENT.md, Backups).")
    if args.keep < 1:
        sys.exit("--keep must be 1 or more")
    _in_use(cfg.data_dir, running.announce)  # not in the middle of a restore: the copy would be half of each
    out = Path(args.out) if args.out else Path(args.config).resolve().parent / "backups"
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    target = out / f"athena-{stamp}.db"
    try:
        backup_sqlite(Path(url.database), target)
        if args.verify:
            try:
                verify(target)
            except BackupError:
                target.unlink(missing_ok=True)  # a bad copy must not count as one of the newest when pruning
                raise
    except BackupError as e:
        sys.exit(f"athena backup failed: {e}")
    copied = [target]
    if cfg.override_path and Path(cfg.override_path).is_file():
        override = Path(cfg.override_path)
        copied.append(copy_private(override, out / f"athena.override-{stamp}.yaml"))
        # Which secrets are an Admin's and where they go (hashes only): restored with the override (config_layer.TrustRecord).
        record = override.with_name(override.name + ".trusted.json")
        if record.is_file():
            copied.append(copy_private(record, out / f"athena.override-{stamp}.trusted.json"))
    # Only names this command writes are rotated, so backups made by hand in the same folder are left alone.
    prune(out, "athena-[0-9]*T[0-9]*Z.db", args.keep)
    prune(out, "athena.override-[0-9]*T[0-9]*Z.yaml", args.keep)
    prune(out, "athena.override-[0-9]*T[0-9]*Z.trusted.json", args.keep)
    for path in copied:
        print(path)


@contextlib.contextmanager
def _backups(args: argparse.Namespace) -> Iterator[Any]:
    """The backup service without the rest of Athena, holding the data folder so a restore can't start meanwhile."""
    from . import running
    from .backups import BackupService
    from .db import Database
    from .secretbox import SecretBox
    from .storage import StorageService

    cfg = load_config(args.config)
    held = _in_use(cfg.data_dir, running.hold)
    db = Database(cfg.db_url)
    try:
        db.create_all()

        def box() -> SecretBox:
            return SecretBox.from_env(cfg.data_dir)

        yield BackupService(db, cfg, box, StorageService(db, cfg, box))
    finally:
        db.engine.dispose()
        if held is not None:
            held.close()


def cmd_backup_archive(args: argparse.Namespace) -> None:
    """athena backup create | list | restore <archive>: whole archives, as in Settings → Backups."""
    from .backup import BackupError
    from .storage import BACKENDS, StorageError

    if args.what != "restore" and (args.archive or args.force):
        sys.exit("an archive's name and --force go with: athena backup restore")
    if args.what == "restore":
        from .backup_restore import restore

        if not args.archive:
            sys.exit("which one? athena backup restore <file or name> (`athena backup list` shows them)")
        try:
            aside = restore(load_config(args.config), Path(args.config), args.archive, force=args.force)
        except BackupError as e:
            sys.exit(f"athena backup restore failed: {e}")
        print("Restored. " + (f"What was here before is in {aside}: delete it once all is well. " if aside.exists() else "") + "Start Athena now.")
        return
    with _backups(args) as service:
        if args.what == "create":
            try:
                row = service.run(service.begin(trigger="cli", by="cli"))
            except BackupError as e:
                sys.exit(f"athena backup create failed: {e}")
            if row.status != "ok":
                sys.exit(f"athena backup create failed: {row.error}")
            print(f"{row.name} ({_size(row.size)}, {row.seconds:.0f} s) · {BACKENDS[row.destination]}")
            return
        for place in BACKENDS:
            if place == "s3" and not service.storage.public()["s3"]["bucket"]:
                continue
            try:
                service.reconcile(place)
                for name, size in service.unlisted(place):
                    print(f"{name}  {_size(size):>9}  found    {BACKENDS[place]}")
            except StorageError as e:
                print(f"{BACKENDS[place]} can't be listed: {e}", file=sys.stderr)
        rows = service.rows(200)
        for row in rows:
            print(f"{row.name or '-'}  {_size(row.size) if row.size else '-':>9}  {row.status:<8} {BACKENDS[row.destination]}"
                  + (f" · {service.local_time(row.started_at)}" if row.started_at else "") + (f" · {row.error}" if row.error else ""))
        if not rows:
            print("No backup was made yet: athena backup create", file=sys.stderr)


def _size(n: int) -> str:
    from .backups import size_words

    return size_words(n)


def cmd_storage_test(args: argparse.Namespace) -> None:
    from .storage import BACKENDS, StorageError

    try:
        with _backups(args) as backups:
            got = backups.storage.test()
    except StorageError as e:
        sys.exit(f"storage test failed: {e}")
    print(f"{BACKENDS[got['backend']]}: works ({got['ms']} ms"
          + (f", encrypted with {got['encryption']}, bucket versioning {'on' if got['versioning'] else 'off'}" if got["encryption"] else "") + ")")


def cmd_storage_migrate(args: argparse.Namespace) -> None:
    """Copy managed files between this server and the bucket. Safe to run again: it only takes what isn't there yet."""
    from .storage import StorageError

    try:
        with _backups(args) as backups:
            how: dict[str, Any] = {"remove_source": args.remove_source, "say": lambda m: print(m, file=sys.stderr)}
            uploads, archives = backups.storage.migrate(args.to, **how), backups.migrate(args.to, **how)
            got = {k: uploads[k] + archives[k] for k in uploads}
    except StorageError as e:
        sys.exit(f"storage migrate failed: {e}")
    print(f"Moved {got['moved']} file{'' if got['moved'] == 1 else 's'} to {args.to}, each checked against its checksum.")
    if got["failed"]:
        sys.exit(f"{got['failed']} couldn't be moved and stay where they were. Run it again once that is fixed.")


def cmd_doctor(args: argparse.Namespace) -> None:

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
    if athena.accounts is not None:  # people approve with their own accounts (Settings → People), not athena.yaml
        approvers = [u for u in athena.accounts.list() if not u.disabled and u.max_level > 0]
        if not approvers:
            ok = False
            print("  ✗ no account approves anything: nobody can approve customer messages")
        else:
            print(f"  ✓ {len(approvers)} account{'s' if len(approvers) != 1 else ''} approve customer messages "
                  f"(up to L{max(u.max_level for u in approvers)})")
    elif not cfg.reviewers:
        ok = False
        print("  ✗ no reviewers: nobody can approve customer messages")
    for r in cfg.reviewers:
        print(f"  reviewer {r.id}: up to L{r.max_level}{' · web token set' if r.token else ' · NO web token'}"
              f"{' · telegram' if r.telegram_id else ''}{' · ACP operator' if r.acp else ''}")
    if athena.accounts is not None:  # features.accounts
        admins = athena.accounts.admins()
        ok = ok and bool(admins)
        print(f"Accounts: {athena.accounts.count()}, Admins: {', '.join(a.id for a in admins) or 'none'}")
        if not admins:
            print("  ✗ no Admin: athena users add you@example.com --role admin")
        if athena.access is not None:
            print(f"Teams: {len(athena.access.teams())} (per-team access is on)")
        if not cfg.web.trusted_proxies:
            print("  ! web.trusted_proxies is empty: behind Agent WebUI or nginx, every sign-in counts against the proxy's address")
        if athena.accounts.box.source == "file":
            print("  ! ATHENA_SECRET_KEY is not set: secrets are encrypted with data/secret.key, next to the database")
    for c in athena.connectors.all():
        print(f"  ✓ {c.name} ({c.type}): {', '.join(sorted(c.capabilities))}")
    for name, flag in athena.connectors.gated.items():
        print(f"  - {name}: off until `features: {{{flag}: true}}`")
    on = sorted(k for k, v in cfg.features.items() if v and k not in cfg.unknown_features())
    if on:
        print(f"Features on: {', '.join(on)}")
    for name in cfg.unknown_features():
        print(f"  ? features.{name} is not a feature this version knows (typo?)")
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
        athena.products.sync(["Hosting"])  # the demo's knowledge belongs to a product, like all knowledge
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


def cmd_readiness(args: argparse.Namespace) -> None:
    from .product_readiness import report

    athena = _athena(args)
    slugs = args.product or [p.slug for p in athena.products.all()]
    text, ok = report(athena, slugs)
    print(text)
    raise SystemExit(0 if ok else 1)
def cmd_eval_replay(args: argparse.Namespace) -> None:
    from . import evals

    athena = _athena(args)
    report = asyncio.run(evals.Replay(athena).run(since=evals.parse_since(args.since), change=args.change))
    print(report.text())
    if args.post:
        asyncio.run(evals.post(athena, report))
        print("Posted to the team for a person to approve.")


def cmd_eval_approve(args: argparse.Namespace) -> None:
    from . import evals

    report = evals.approve(_athena(args), args.report, args.person)
    print(report.text())


def cmd_eval_list(args: argparse.Namespace) -> None:
    from sqlalchemy import select

    from .db_evals import EvalCase

    athena = _athena(args)
    with athena.db.session() as s:
        for ev in s.scalars(select(EvalCase).order_by(EvalCase.created_at.desc()).limit(args.limit)):
            print(f"{ev.id}  {ev.created_at:%Y-%m-%d %H:%M}  {ev.kind:6}  {ev.case_id or '-'}  {(ev.note or ev.expected)[:60]!r}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="athena", description="Athena: one proactive AI agent for your whole support desk.")
    parser.add_argument("-c", "--config", help="athena.yaml to use (default: $ATHENA_CONFIG, ./athena.yaml, then ~/.athena)")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--version", action="version", version=f"athena {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="command", help="or none: talk to Athena in this terminal")

    p = sub.add_parser("init", help="set up ~/.athena (or -c PATH): athena.yaml, .env, and the database")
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

    p = sub.add_parser("ai-exec", help="run a command as a person's own Claude Code or Codex (the chat app's own agent)")
    p.add_argument("--person", required=True, help="their account id")
    p.add_argument("provider", help="claude-code or codex")
    p.add_argument("argv", nargs=argparse.REMAINDER, help="-- then the command")
    p.set_defaults(fn=cmd_ai_exec)

    p = sub.add_parser("mcp-serve", help="expose Athena's tools as a stdio MCP server (used by the claude-code and codex providers)")
    p.add_argument("--http", action="store_true", help="serve the remote MCP endpoint (/mcp, OAuth) for people's own Claude apps instead")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.set_defaults(fn=cmd_mcp_serve)

    p = sub.add_parser("tick", help="run one proactive cycle and wait for it")
    p.set_defaults(fn=cmd_tick)

    p = sub.add_parser("ask", help="ask Athena something from the terminal")
    p.add_argument("prompt", nargs="*")
    p.set_defaults(fn=cmd_ask)

    p = sub.add_parser("jev", help="ask Jev a typed question (features.jev), e.g. a smoke test of the key")
    jev_sub = p.add_subparsers(dest="jev_command", required=True)
    k = jev_sub.add_parser("ask", help="athena jev ask \"Is this spam?\" --text \"...\"")
    k.add_argument("question")
    k.add_argument("--text", help="the text the question is about (default: stdin)")
    k.add_argument("--choice", help="comma-separated options: a Choice instead of yes/no")
    k.add_argument("--score", action="store_true", help="a Score from 0 to 1 instead of yes/no")
    k.set_defaults(fn=cmd_jev_ask)

    p = sub.add_parser("kb", help="knowledge base")
    kb = p.add_subparsers(dest="kb_command", required=True)
    k = kb.add_parser("add", help="add markdown files or folders as verified knowledge")
    k.add_argument("paths", nargs="+")
    k.add_argument("--product", required=True, help="the product they belong to: its slug, name or id")
    k.add_argument("--version")
    k.add_argument("--kind", default="doc", choices=["doc", "procedure", "known_issue", "policy"])
    k.set_defaults(fn=cmd_kb_add)

    p = sub.add_parser("team", help="\"Hello Athena\" DMs: invite codes and who has opted in")
    team = p.add_subparsers(dest="team_command", required=True)
    t = team.add_parser("invite", help="a one-time code that links someone's chat account to a reviewer")
    t.add_argument("reviewer")
    t.set_defaults(fn=cmd_team)
    t = team.add_parser("list", help="people who said Hello Athena, their hours and settings")
    t.set_defaults(fn=cmd_team)
    p = sub.add_parser("readiness", help="is each product ready: models, Jev, alone mode, pager test, n8n, knowledge, metrics")
    p.add_argument("--product", action="append", help="a product slug (repeat for several); default: every product")
    p.set_defaults(fn=cmd_readiness)
    p = sub.add_parser("eval", help="eval cases from rejects and edits; replay a change on them (features: eval_cases)")
    ev = p.add_subparsers(dest="eval_command", required=True)
    k = ev.add_parser("replay", help="draft past eval cases in shadow with today's setup and a changed one; report per case")
    k.add_argument("--since", default="7d", help="how far back: 7d, 12h, 30m (default 7d)")
    k.add_argument("--change", required=True, help="model=<model id> or prompt=<file of extra instructions>")
    k.add_argument("--post", action="store_true", help="post the report to the team for a person to approve")
    k.set_defaults(fn=cmd_eval_replay)
    k = ev.add_parser("approve", help="a person approves a replay report (recorded; the operator ships the change)")
    k.add_argument("report")
    k.add_argument("--as", dest="person", required=True, help="your person id")
    k.set_defaults(fn=cmd_eval_approve)
    k = ev.add_parser("list", help="recent eval cases")
    k.add_argument("--limit", type=int, default=30)
    k.set_defaults(fn=cmd_eval_list)
    p = sub.add_parser("product", help="products: sources, sync, onboarding (features: product_onboarding), reply rules")
    prod = p.add_subparsers(dest="product_command", required=True)
    k = prod.add_parser("list", help="products, their sources, and onboarding status")
    k.set_defaults(fn=cmd_product_list)
    k = prod.add_parser("add-source", help="add a knowledge source to a product")
    k.add_argument("slug")
    k.add_argument("--kind", required=True, choices=["website", "docs", "internal_kb", "changelog", "status", "pricing",
                                                     "marketplace", "github_repo"])
    k.add_argument("--url", help="the page, site, or (internal_kb) GitHub folder")
    k.add_argument("--mcp-server", help="internal_kb: an mcp_servers name")
    k.add_argument("--tool", help="internal_kb via MCP: the read tool that returns the documents")
    k.add_argument("--trust", choices=["official", "internal"])
    k.add_argument("--schedule", default="nightly", choices=["hourly", "nightly", "weekly", "manual"])
    k.add_argument("--settings", help='JSON, e.g. \'{"page_cap": 50, "path_prefix": "/docs/"}\'')
    k.set_defaults(fn=cmd_product_add_source)
    k = prod.add_parser("sync", help="sync every source of a product now")
    k.add_argument("slug")
    k.set_defaults(fn=cmd_product_sync)
    k = prod.add_parser("onboard", help="sync, extract knowledge, write the brief, and propose settings")
    k.add_argument("slug")
    k.set_defaults(fn=cmd_product_onboard)
    k = prod.add_parser("import", help="import markdown, text, or PDF files as internal knowledge")
    k.add_argument("slug")
    k.add_argument("paths", nargs="+")
    k.add_argument("--public", action="store_true", help="customer-quotable rather than internal")
    k.set_defaults(fn=cmd_product_import)
    k = prod.add_parser("rules", help="print or save the team's reply rules for a product (Lead or Admin work; audited)")
    k.add_argument("slug")
    how = k.add_mutually_exclusive_group()
    how.add_argument("--show", action="store_true", help="print the rules (the default)")
    how.add_argument("--file", metavar="F", help="save the rules from this file, or - for standard input")
    how.add_argument("--previous", action="store_true", help="print the earlier versions, newest first")
    how.add_argument("--restore", type=int, metavar="N", help="put back earlier version N (0 is the newest); needs --hash")
    k.add_argument("--hash", metavar="H", help="with --restore: the version's hash, as --previous prints it")
    k.add_argument("--as", dest="actor", help="the person making the change, for the audit log (default: cli)")
    k.set_defaults(fn=cmd_product_rules)

    p = sub.add_parser("sync", help="bring Athena's record in line with another system")
    sync_sub = p.add_subparsers(dest="sync_command", required=True)
    k = sync_sub.add_parser("helpdesk", help="record replies, status and owners made in FreeScout (reads only)")
    k.add_argument("--open", dest="all", action="store_false", default=False, help="open cases only (the default)")
    k.add_argument("--all", dest="all", action="store_true", help="every case, closed ones too")
    k.add_argument("--dry-run", action="store_true", help="say what would change, change nothing")
    k.add_argument("--limit", type=int, default=None, help="at most this many conversations")
    k.set_defaults(fn=cmd_sync_helpdesk)

    p = sub.add_parser("backup", help="a consistent copy of the SQLite database, safe while Athena runs (not .env); "
                                      "or whole backups: create, list, restore")
    p.add_argument("what", nargs="?", choices=("create", "list", "restore"),
                   help="create a whole backup as Settings → Backups does, list them, or restore one. Leave out for a copy of the database alone")
    p.add_argument("archive", nargs="?", help="with restore: the archive's file, or its name from `athena backup list`")
    p.add_argument("--force", action="store_true", help="with restore: even while Athena runs")
    p.add_argument("--out", help="folder for the copies (default: backups/ beside athena.yaml)")
    p.add_argument("--keep", type=int, default=14, help="how many copies to keep in that folder (default 14)")
    p.add_argument("--verify", action="store_true", help="check the copy opens and passes SQLite's integrity check")
    p.set_defaults(fn=cmd_backup)

    p = sub.add_parser("storage", help="where uploaded files are kept: test it, or move them (Settings → Storage)")
    st = p.add_subparsers(dest="storage_command", required=True)
    k = st.add_parser("test", help="write, read back and delete a tiny file in the storage in use")
    k.set_defaults(fn=cmd_storage_test)
    k = st.add_parser("migrate", help="copy Athena's files to the other storage, checking every copy")
    k.add_argument("--to", choices=("local", "s3"), required=True)
    k.add_argument("--remove-source", action="store_true", help="delete each file from the old storage once its copy is checked")
    k.set_defaults(fn=cmd_storage_migrate)

    p = sub.add_parser("doctor", help="check configuration, credentials, connectors")
    p.set_defaults(fn=cmd_doctor)

    p = sub.add_parser("demo", help="seed sample data to try Athena locally")
    p.set_defaults(fn=cmd_demo)

    from .cli_accounts import register as register_accounts

    register_accounts(sub)  # athena users ..., athena secret-key

    args = parser.parse_args(argv)
    if args.config is None and args.command != "init":  # init picks its own target
        args.config = str(config_path())
    quiet = args.command in (None, "ai-exec")  # a session, or an agent's stdio: keep service logs out of it
    logging.basicConfig(stream=sys.stderr, level=logging.DEBUG if args.verbose else logging.WARNING if quiet else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    getattr(args, "fn", cmd_chat)(args)


if __name__ == "__main__":
    main()
