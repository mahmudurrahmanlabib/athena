"""The Health page in groups, words before codes (design: Settings · Health).

`report(athena, collected)` takes what health.collect() gathered and adds:
- groups: model, supervisor, people, webhooks, connectors, MCP servers, companion services, database, secrets key,
  feature flags. Each has a status (ok | warn | bad), a word for it ("Ticking", "Not connected"), rows, and the checks
  it counts toward "n of N pass";
- summary: pass / warn / bad counts, a headline, and the first thing that needs a person (with where to fix it).
`run_all(athena)` is "Run all checks": every connector's test, the webhook check, each companion service's test, and
when it ran. All of it is read-only: nothing reaches customers or channels.
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select

from .db import AgentRun, Case, ScheduledJob, SchemaMigration, now
from .events import OPEN_STATUSES
from .health import down, time_words
from .helpdesk import brought_in_quiet
from .overview import ago, ago_iso, duty

if TYPE_CHECKING:
    from .runtime import Athena

AREA_GROUP = {"model": "model", "accounts": "people", "sign-in": "people", "reviewers": "people", "secrets": "secrets",
              "web": "webhooks", "features": "features", "connectors": "connectors", "mcp": "mcp", "supervisor": "supervisor"}
WORDS = {"ok": "OK", "warn": "Check", "bad": "Needs you"}


def _group(key: str, title: str) -> dict[str, Any]:
    return {"key": key, "title": title, "status": "ok", "word": "", "rows": [], "checks": [], "note": ""}


def _check(g: dict[str, Any], level: str, text: str, fix: str | None = None, fix_label: str | None = None) -> None:
    g["checks"].append({"level": level, "text": text, "fix": fix, "fix_label": fix_label})


def _row(g: dict[str, Any], title: str, meta: str = "", value: str = "", tone: str = "", **extra: Any) -> None:
    g["rows"].append({"title": title, "meta": meta, "value": value, "tone": tone, **extra})


def report(athena: Athena, collected: dict[str, Any]) -> dict[str, Any]:
    cfg = athena.config
    at = now()
    groups: dict[str, dict[str, Any]] = {}
    for key, title in (("model", "Model access"), ("supervisor", "Supervisor"), ("people", "People"),
                       ("webhooks", "Webhooks"), ("connectors", "Connectors"), ("mcp", "MCP servers"),
                       ("companions", "Companion services"), ("database", "Database"), ("secrets", "Secrets key"),
                       ("features", "Feature flags")):
        groups[key] = _group(key, title)

    # doctor's own checks land in their group (warnings and failures; its OK lines are covered by the rows below)
    for c in collected.get("checks", []):
        if c["level"] != "ok":
            _check(groups[AREA_GROUP.get(c["area"], "features")], c["level"], c["text"])

    # model
    g = groups["model"]
    model = collected["model"]
    g["available"] = bool(model["available"])
    meta = "The model Athena drafts and investigates with"
    if not model["available"] and model.get("reason"):
        meta = f"{model['reason']}" + (f" · since {ago_iso(model['since'], at)}" if model.get("since") else "")
    _row(g, model["describe"], meta, "Ready" if model["available"] else "No model access", "ok" if model["available"] else "bad")
    if model["available"]:
        _check(g, "ok", "a model is configured")
    # Owners' own AI (Background "Each owner's own AI", claim checks on it): whose works, so a dead team model isn't
    # read as "nothing drafts", nor a working team model as "every owner's AI works".
    for person in model.get("owners") or []:
        tone = {"ready": "ok", "failing": "bad", "over_cap": "warn"}.get(person["state"], "muted")
        _row(g, f"{person['name']}'s own AI", " · ".join(x for x in (person["provider"], person["detail"]) if x) or "Background drafts and claim checks",
             person["words"], tone)
    failing = [p["name"] for p in model.get("owners") or [] if p["state"] == "failing"]
    if failing:
        _check(g, "warn", f"own AI not working for {', '.join(failing)}: their tickets wait for them", "/account/ai", "Connect your AI")
    with athena.db.session() as s:
        last_run = s.scalars(select(AgentRun).order_by(AgentRun.started_at.desc()).limit(1)).first()
        runs_today = s.scalar(select(func.count()).select_from(AgentRun).where(
            AgentRun.started_at >= at.replace(hour=0, minute=0, second=0, microsecond=0))) or 0
        open_customer = list(s.execute(select(Case.created_at, Case.first_response_at, Case.meta, Case.waiting_since).where(
            Case.org_id == cfg.organization_id, Case.kind == "customer", Case.status.in_(OPEN_STATUSES))))
        followups = s.scalar(select(func.count()).select_from(ScheduledJob).where(
            ScheduledJob.status == "pending", ScheduledJob.due_at <= at.replace(hour=23, minute=59, second=59))) or 0
        applied = set(s.scalars(select(SchemaMigration.id)))
    if last_run is not None:
        tokens = (last_run.input_tokens or 0) + (last_run.output_tokens or 0)
        _row(g, "Last run", f"{last_run.case_id or last_run.origin} · {tokens:,} tokens" + (" · failed" if last_run.error else ""),
             ago(last_run.started_at, at), "bad" if last_run.error else "")
    else:
        _row(g, "Last run", "Athena hasn't worked a case yet", "None yet", "muted")
    from .runtime import MAX_RUNS_PER_HOUR

    _row(g, "Runaway guard", f"Each case is limited to {MAX_RUNS_PER_HOUR} runs an hour", f"{runs_today} run{'s' if runs_today != 1 else ''} today")

    # supervisor
    g = groups["supervisor"]
    d = duty(athena, at)
    tone = {"on": "ok", "waiting": "warn", "late": "bad"}[d["state"]]
    _row(g, "Last check", f"Every {int(d['interval'])} s, in plain code",
         ago_iso(d["last_tick"], at) if d["last_tick"] else "Not yet", tone)
    if d["state"] == "on":
        _check(g, "ok", "the supervisor is ticking")
    elif d["state"] == "waiting":
        _check(g, "warn", "the supervisor hasn't ticked since Athena started")
    else:
        _check(g, "bad", f"the supervisor's last check was {ago_iso(d['last_tick'], at)}: is `athena serve` running?")
    sla_minutes = cfg.policy.first_response_minutes
    waiting = [c for c in open_customer if c.first_response_at is None]
    # A ticket brought in already waiting (issue #180) counts as waiting, but not as late until the customer writes again
    breached = [c for c in waiting if (at - c.created_at).total_seconds() > sla_minutes * 60 and not brought_in_quiet(c)]
    _row(g, "Reply clocks", f"Open cases waiting for a first reply (SLA {sla_minutes:.0f} min)",
         f"{len(waiting)} waiting · {len(breached)} late", "warn" if breached else "")
    _row(g, "Follow-ups due today", "Promises Athena keeps on a schedule", str(followups))
    notify = [c.name for c in athena.connectors.with_capability("notify")]
    failing = {d["key"].removeprefix("notify:"): d["since"] for d in down(athena, at=at) if d["key"].startswith("notify:")}
    _row(g, "Alerts go to", "Even when the model is down" if not failing else "Undelivered notices wait and are tried again",
         ", ".join(f"{n}: not arriving since {time_words(failing[n], at)}" if n in failing else n for n in notify) if notify else "Only the console",
         "bad" if failing else "" if notify else "warn")

    # people
    g = groups["people"]
    accounts = getattr(athena, "accounts", None)
    if accounts is not None:
        users = accounts.list(include_disabled=False)
        admins = [u for u in users if u.role == "admin"]
        _row(g, f"{len(users)} account{'s' if len(users) != 1 else ''}",
             "Admins: " + (", ".join(u.name or u.email or u.id for u in admins) or "none"), href="/settings/users", href_label="People")
        if len(admins) == 1:
            _check(g, "warn", "only one Admin: if they're away or lose their two-factor, nobody can reset a password",
                   "/settings/users", "Add a second Admin")
        elif admins:
            _check(g, "ok", "more than one Admin")
        must = [u for u in users if u.must_change_password]
        expired = [u for u in must if accounts.temp_password_expired(u)]
        if must:
            _row(g, f"{len(must)} {'person has' if len(must) == 1 else 'people have'} a temporary password",
                 "Only an Admin resets passwords. Athena never emails one." + (f" {len(expired)} expired." if expired else ""),
                 tone="warn" if expired else "", href="/settings/users", href_label="Open People")
        if cfg.web.trusted_proxies:
            _row(g, "Trusted proxies set", "Sign-in limits count each person, not the proxy", "OK", "ok")
        access = getattr(athena, "access", None)
        if access is not None:
            teams = access.teams()
            _row(g, f"{len(teams)} team{'s' if len(teams) != 1 else ''}", "Teams are a shortcut for giving many people products",
                 href="/settings/teams", href_label="Teams")
    else:
        reviewers = cfg.reviewers
        _row(g, f"{len(reviewers)} reviewer{'s' if len(reviewers) != 1 else ''} in athena.yaml",
             "Accounts are off: people sign in with the tokens in athena.yaml")
        if reviewers:
            _check(g, "ok", "reviewers can approve")

    # webhooks
    g = groups["webhooks"]
    public = cfg.web.public_url
    hooks = collected.get("webhooks")
    _row(g, "Public address", public, "https" if public.startswith("https://") else "not https",
         "ok" if public.startswith("https://") else "warn")
    if hooks:
        _row(g, "Reachable from outside", "Fetched /healthz the way a webhook sender would",
             ("OK" if hooks.get("ok") else f"Not reachable · {hooks.get('status') or hooks.get('error')}") + f" · {ago_iso(hooks.get('checked_at'), at)}",
             "ok" if hooks.get("ok") else "bad", action="/settings/health/webhooks", action_label="Check again")
        if hooks.get("ok"):
            _check(g, "ok", "webhooks reach Athena")
        else:
            _check(g, "bad", f"senders can't reach {public}/healthz", "/settings/health/webhooks", "Check again")
    else:
        _row(g, "Reachable from outside", "Not checked yet", "Not checked", "muted", action="/settings/health/webhooks",
             action_label="Check now")
    g["note"] = "Approval links in Slack point at the public address, so it needs https in production."

    # connectors
    g = groups["connectors"]
    for c in collected.get("connectors", []):
        poll, test = c.get("last_poll"), c.get("last_test")
        bad = (poll and not poll.get("ok")) or (test and test.get("ok") is False)
        if not bad:
            _check(g, "ok", f"{c['name']} works")
        if not c["polls"]:
            poll_text = "Doesn't poll: events arrive by webhook" if c.get("webhook_url") else "Doesn't poll"
        elif poll:
            poll_text = (f"Last poll OK · {poll.get('events', 0)} new" if poll.get("ok") else f"Last poll failed · {poll.get('error')}") + f" · {ago_iso(poll.get('at'), at)}"
        else:
            poll_text = "Not polled yet"
        if test:
            verdict = "Test passed" if test.get("ok") else "Test failed" if test.get("ok") is False else "Test: n/a"
            test_text = " · ".join(x for x in (verdict, test.get("summary") or "", ago_iso(test.get("checked_at"), at)) if x)
        else:
            test_text = "Not tested yet"
        _row(g, c["name"], f"{c['type']} · {c['source']}", "Failing" if bad else ("OK" if (poll or test) else "Not checked"),
             "bad" if bad else ("ok" if (poll or test) else "muted"), poll=poll_text, test=test_text, connector=c["name"],
             brand=_brand(c["type"]), webhook_url=c.get("webhook_url"))

    # Round 10: the daily check that Athena's record matches the helpdesk (helpdesk_sync.py)
    from .helpdesk_sync import last_run as helpdesk_last_run

    if (synced := helpdesk_last_run(athena)) is not None:
        if synced.get("ok"):
            words = (f"Checked {synced.get('checked', 0)} open conversations · {synced.get('changed', 0)} corrected"
                     + (f" · {synced['closed']} closed" if synced.get("closed") else "")
                     + (f" · {synced['brought_in']} open tickets brought in" if synced.get("brought_in") else "")
                     + (f" · {synced['left']} left for the next pass" if synced.get("left") else "")
                     + (f" · {synced['errors']} couldn't be read" if synced.get("errors") else "")
                     + (" · FreeScout asked Athena to slow down: open tickets are brought in later" if synced.get("slowed") else ""))
            _row(g, "Daily helpdesk check", "Athena's record against FreeScout", "OK", "ok", poll=words,
                 test=ago_iso(synced.get("at"), at))
        else:
            _check(g, "warn", f"The daily helpdesk check failed: {synced.get('error')}")

    # Issue #180: per mailbox brought in, its open tickets at the last pass and how many have a case. Stored by that
    # pass: this page never asks the helpdesk.
    from .helpdesk_sync import NOT_BROUGHT_IN, not_brought_in, open_counts

    if cfg.feature("helpdesk_open_tickets"):
        for name in not_brought_in(athena):
            _row(g, f"Open tickets · {name}", "freescout-mcp", "Not brought in", "muted", poll=NOT_BROUGHT_IN)

    # With the flag off, nothing brings tickets in, so counts a pass stored before would only go stale here.
    for box in open_counts(athena) if cfg.feature("helpdesk_open_tickets") else []:
        listed, with_case = int(box.get("open") or 0), int(box.get("with_case") or 0)
        whole = "" if box.get("complete", True) else " (the newest ones; more are open)"
        missing = listed - with_case
        _row(g, f"Open tickets · {box.get('name') or 'Mailbox ' + str(box['mailbox'])}", f"{box['connector']} · mailbox {box['mailbox']}",
             "OK" if missing <= 0 else f"{missing} without a case", "ok" if missing <= 0 else "muted",
             poll=f"{listed} open in FreeScout{whole} · {with_case} with a case"
             + (f" · {others} more assigned to people this connection leaves out" if (others := int(box.get("others") or 0)) else ""),
             test=ago_iso(box.get("at"), at))

    # MCP servers
    g = groups["mcp"]
    for m in collected.get("mcp_servers", []):
        server = next((x for x in cfg.mcp_servers if x.name == m["name"]), None)
        how = "HTTP" if server is not None and server.url else "command"
        level = f" · level {server.level}" if server is not None else ""
        _row(g, m["name"], f"{how} · {m['tools']} tools{level}" if m["connected"] else f"{how} · not connected",
             "Running" if m["connected"] else "Not connected", "ok" if m["connected"] else "bad")
        if m["connected"]:
            _check(g, "ok", f"{m['name']} is connected")
    if cfg.feature("remote_mcp"):
        _row(g, "Athena's own MCP", "People reach Athena from their own Claude (OAuth with Athena accounts)", "On", "ok")
    if not g["rows"]:
        g["note"] = "No MCP servers. Add one in athena.yaml (mcp_servers) or in setup's Tools step."

    # companion services
    g = groups["companions"]
    services = getattr(athena, "services", None)
    if services is not None:
        from .companions import last_test

        n8n_tools = len(athena.n8n.offered()) if cfg.feature("n8n_tools") else None
        for name, href, extra in (("n8n", "/settings/services/n8n",
                                   f"{n8n_tools} workflow{'s' if n8n_tools != 1 else ''} offered as tools" if n8n_tools is not None else "workflow tools off"),
                                  ("uptime_kuma", "/settings/services/kuma",
                                   f"{len(athena.db.kv_get('kuma_monitors', 'by_url', {}) or {})} monitors created by Athena"),
                                  ("browser", "/settings/services/browser", "browser tools on" if cfg.feature("browser_tools") else "browser tools off")):
            row = services.row(name)
            test = last_test(athena, name) or {}
            if row["mode"] == "off":
                _row(g, row["label"], "Off", "Off", "muted", href=href, href_label="Set up")
                continue
            state = "ok" if test.get("ok") else ("bad" if test else "muted")
            _row(g, f"{row['label']} · {'bundled' if row['mode'] == 'bundled' else 'yours'}", f"{row['url']} · {extra}",
                 ("Up" if test.get("ok") else "Down") + f" · {ago_iso(test.get('at'), at)}" if test else "Not tested",
                 state, href=href, href_label="Open")
            if test.get("ok"):
                _check(g, "ok", f"{row['label']} answers")
            elif test:
                _check(g, "bad", f"{row['label']} didn't pass its last test", href, "Open")
    watches = getattr(athena, "watches", None)
    if watches is not None:
        from .companions import watch_mode

        pages = watches.all()
        failing = [p for p in pages if p.enabled and p.last_error]
        checked = max((p.last_checked_at for p in pages if p.last_checked_at), default=None)
        mode = watch_mode(athena.db)
        _row(g, "Page watch · built-in" if mode == "builtin" else f"Page watch · {'your detector' if mode == 'own' else 'off'}",
             f"{len(pages)} watched page{'s' if len(pages) != 1 else ''} · last check {ago(checked, at)}",
             f"{len(failing)} can't be read" if failing else ("Up" if checked else "Not checked"),
             "warn" if failing else ("ok" if checked else "muted"), href="/watched-pages", href_label="Open")
        if failing:
            _check(g, "warn", f"{len(failing)} watched page{'s' if len(failing) != 1 else ''} can't be read", "/watched-pages", "Open")
    if not g["rows"]:
        g["note"] = "n8n, Uptime Kuma and the page watch are off (features: companion_services, watched_pages)."

    # database
    g = groups["database"]
    engine = athena.db.engine
    dialect = engine.dialect.name
    version = ".".join(str(x) for x in (engine.dialect.server_version_info or ())[:2])
    _row(g, {"postgresql": "PostgreSQL", "sqlite": "SQLite"}.get(dialect, dialect) + (f" {version}" if version else ""),
         engine.url.render_as_string(hide_password=True).split("@")[-1])
    from .migrations import discover

    known = {m.id for m in discover()}
    missing = sorted(known - applied)
    _row(g, "Schema", "Migrations that ran on this database", "Up to date" if not missing else f"{len(missing)} pending",
         "ok" if not missing else "bad")
    _check(g, "ok" if not missing else "bad", "the schema is up to date" if not missing else f"migrations not applied: {', '.join(missing[:3])}")
    if cfg.feature("hybrid_search"):
        ready = dialect == "postgresql"
        _row(g, "Search by meaning", "Full text plus pgvector similarity", "Ready" if ready else "Needs PostgreSQL",
             "ok" if ready else "warn")
    _backups_row(g, athena, at)

    _storage_row(g, athena, at)

    # secrets
    g = groups["secrets"]
    box = getattr(athena, "_box", None)
    if box is not None or accounts is not None or getattr(athena, "connector_store", None) is not None:
        source = athena.secret_box.source
        _row(g, "ATHENA_SECRET_KEY is set" if source != "file" else "Key file next to the database",
             "From the environment" if source != "file" else "data/secret.key: set ATHENA_SECRET_KEY instead",
             "OK" if source != "file" else "Move it", "ok" if source != "file" else "warn")
        copy = athena.db.kv_get("health", "secret_key_copy")
        if copy:
            _row(g, "Copy confirmed", f"{copy.get('by')} stored a copy outside this server · {ago_iso(copy.get('at'), at)}", "OK", "ok")
            _check(g, "ok", "a copy of the secret key is kept elsewhere")
        else:
            _row(g, "Keep a copy outside this server", "Without it, encrypted secrets can't be read, even from a backup",
                 "Reminder", "warn", action="/settings/health/secret-key-copy", action_label="I've stored a copy")
            _check(g, "warn", "nobody has confirmed a copy of the secret key is kept outside this server")
    else:
        g["note"] = "Nothing is encrypted yet: no accounts, stored connectors or secrets."

    # feature flags
    g = groups["features"]
    flags = collected.get("features", {})
    on = sorted(k for k, v in flags.items() if v)
    off = sorted(k for k, v in flags.items() if not v)
    unknown = cfg.unknown_features()
    g["flags_on"], g["flags_off"] = on, off
    _row(g, f"{len(on)} of {len(flags)} on", "Flags live under features: in athena.yaml. Everything new starts off.",
         f"{len(unknown)} unknown" if unknown else "No unknown flags", "warn" if unknown else "ok")
    if not unknown:
        _check(g, "ok", "every flag is known")
    for name, needs in (collected.get("features_waiting") or {}).items():  # on, with nothing to work on yet (readiness.py)
        _row(g, name.replace("_", " ").capitalize(), "Waiting for " + " and ".join(needs), "Waiting", "muted")

    # statuses, summary
    order = {"bad": 0, "warn": 1, "ok": 2}
    for g in groups.values():
        levels = [c["level"] for c in g["checks"]] + [r["tone"] for r in g["rows"] if r["tone"] in ("bad", "warn")]
        g["status"] = "bad" if "bad" in levels else "warn" if "warn" in levels else "ok"
        g["word"] = _word(g)
    checks = [c | {"group": g["key"], "group_title": g["title"]} for g in groups.values() for c in g["checks"]]
    passing = sum(1 for c in checks if c["level"] == "ok")
    warns = sum(1 for c in checks if c["level"] == "warn")
    bads = [c for c in checks if c["level"] == "bad"]
    first = min(checks, key=lambda c: order[c["level"]]) if checks else None
    if bads:
        headline = "One thing needs you" if len(bads) == 1 else f"{len(bads)} things need you"
    elif warns:
        headline = "Working, with " + (f"{warns} warning" if warns == 1 else f"{warns} warnings")
    else:
        headline = "Everything works"
    return {"groups": list(groups.values()), "last_run": athena.db.kv_get("health", "last_run"),
            "summary": {"total": len(checks), "pass": passing, "warn": warns, "bad": len(bads), "headline": headline,
                        "needs_you": first if first and first["level"] != "ok" else None,
                        "attention": sum(1 for g in groups.values() if g["status"] != "ok")}}


def _backups_row(g: dict[str, Any], athena: Athena, at: Any) -> None:
    """Whether backups run, and when the last good one was. The reason of a failure is on the Admins' page."""
    now_in = athena.backups.state()
    good = now_in["last_good"]
    when = good.started_at if good else now_in["command_line_copy"]
    meta = f"Last good one {ago(when, at)}" if when else "None yet"
    _row(g, "Backups", meta + (f" · {now_in['schedule'].lower()}" if now_in["schedule"] != "Off" else ""), now_in["word"], now_in["level"],
         href="/settings/backups", href_label="Open")
    if now_in["level"] == "bad":
        _check(g, "bad", f"backups: {now_in['word'][:1].lower()}{now_in['word'][1:]}", "/settings/backups", "Open Backups")
    elif now_in["level"] == "warn":
        _check(g, "warn", "no backup is scheduled", "/settings/backups", "Set up backups")
    else:
        _check(g, "ok", "backups run")


def _storage_row(g: dict[str, Any], athena: Athena, at: Any) -> None:
    """Where uploaded files are kept and whether it answers. No bucket name or address: Leads and Viewers read Health."""
    from .storage import BACKENDS

    now_in = athena.storage.public()
    last = athena.storage.last_check()
    if last and last["backend"] != now_in["backend"]:
        last = None
    good = not now_in["problem"] and (last["ok"] if last else True)
    when = f"checked {ago_iso(last['at'], at)}" if last else ""
    _row(g, "File storage", "Original uploads" + (f" · {when}" if when else ""),
         BACKENDS[now_in["backend"]] + ("" if good else " · not reachable"), "ok" if good else "bad", href="/settings/storage", href_label="Open")
    if not good:
        _check(g, "bad", "file storage doesn't work: uploads are refused until it does", "/settings/storage", "Open Storage")
    elif last or now_in["backend"] == "local":
        _check(g, "ok", "file storage answers")


def _word(g: dict[str, Any]) -> str:
    key, status = g["key"], g["status"]
    if key == "model":
        if not g.get("available"):
            return "No model access"
        return "Ready" if status == "ok" else "Last run failed" if status == "bad" else "Check"
    if key == "supervisor":
        return {"ok": "Ticking", "warn": "Starting", "bad": "Stopped"}[status]
    if key == "webhooks":
        return {"ok": "Reachable from outside", "warn": "Check", "bad": "Not reachable"}[status]
    if key == "mcp":
        up = sum(1 for r in g["rows"] if r["tone"] == "ok")
        return f"{up} of {len(g['rows'])} up" if g["rows"] else "None"
    if key == "connectors":
        n = len(g["rows"])
        bad = sum(1 for r in g["rows"] if r["tone"] == "bad")
        return f"{n - bad} OK" + (f" · {bad} failing" if bad else "") if n else "None yet"
    if key == "companions":
        live = [r for r in g["rows"] if r["tone"] != "muted"]
        if status == "bad":
            return "Down"
        if not live:
            return "Not set up" if g["rows"] else "Off"
        return "All up" if status == "ok" else "Check"
    if key == "database":
        return {"ok": "Healthy", "warn": "Healthy", "bad": "Needs you"}[status]
    if key == "secrets":
        return {"ok": "OK", "warn": "Reminder", "bad": "Needs you"}[status]
    if key == "people":
        return {"ok": "OK", "warn": "Waiting on people", "bad": "Needs you"}[status]
    if key == "features":
        return f"{len(g.get('flags_on', []))} on"
    return WORDS[status]


def _brand(kind: str) -> str | None:
    from .web.brands import BRANDS

    slug = {"monitoring": "uptime-kuma", "webwatch": "changedetection"}.get(kind, kind)
    return slug if slug in BRANDS else None


async def run_all(athena: Athena, *, by: str) -> dict[str, Any]:
    """Run all checks: each connector's test, the webhook check, each companion service's test. Read-only."""
    from . import health
    from .companions import check_service

    started = time.monotonic()
    count = 0
    for c in athena.connectors.all():
        await health.test_connector(athena, c.name)
        count += 1
    await health.check_webhooks(athena)
    count += 1
    await asyncio.to_thread(athena.storage.check)
    count += 1
    services = getattr(athena, "services", None)
    if services is not None:
        for name in ("n8n", "uptime_kuma", "browser"):
            if services.row(name)["mode"] != "off":
                await check_service(athena, services, name)
                count += 1
    row = {"at": now().isoformat() + "Z", "by": by, "tests": count, "seconds": round(time.monotonic() - started, 1)}
    athena.db.kv_set("health", "last_run", row)
    return row
