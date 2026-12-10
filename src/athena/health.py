"""The Health page (PRD R1): `athena doctor`'s checks, connector status, last poll per source, model and MCP access.

collect() is cheap and reads only what Athena already knows. Live checks (Test connection, webhook reachability) run
on demand from the page and are remembered in kv so the page shows when each was last checked.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx
from sqlalchemy import func, select

from .config import FEATURES
from .db import Event
from .events import MAX_ATTEMPTS
from .readiness import readiness

if TYPE_CHECKING:
    from .runtime import Athena


# The setting each webhook checks callers against (connectors/base.py webhook_secret). Without it the webhook answers
# 401. Slack and Mattermost sign with their own required settings, so they aren't listed. The check uses area "web",
# which the Health page shows under Webhooks (health_report.AREA_GROUP).
WEBHOOK_SECRETS = {"freescout": "webhook_secret", "chatwoot": "webhook_secret", "crisp": "webhook_secret",
                   "github": "webhook_secret", "elevenlabs": "webhook_secret", "monitoring": "token", "manual": "token"}


BELL_AFTER = timedelta(minutes=10)  # down() for the bell: how long something is down before Admins hear of it


@dataclass
class Check:
    level: str  # ok | warn | bad
    area: str
    text: str


def collect(athena: Athena) -> dict[str, Any]:
    cfg = athena.config
    checks: list[Check] = []
    brain = athena.brain
    reason = brain.provider.unavailable_reason
    checks.append(Check("ok", "model", f"{brain.describe()} is configured") if reason is None else
                  Check("bad", "model", f"no model access: {reason}. Athena runs supervisor-only until it's fixed."))
    if cfg.feature("jev"):
        jev = athena.jev.status()
        if jev["reachable"] is False:
            checks.append(Check("warn", "model", f"Jev can't answer: {jev['reason'] or 'no reason given'}. Everything that asks it "
                                                 "uses its own rules meanwhile."))
        else:
            checks.append(Check("ok", "model", f"Jev ({jev['model']} on {jev['endpoint']}) "
                                               f"{'answers' if jev['reachable'] else 'is ready'}; "
                                               f"${jev['spent_today']:.4f} of ${jev['budget']:.2f} spent today"))
    if athena.accounts is not None:
        admins = athena.accounts.admins()
        n = athena.accounts.count()
        checks.append(Check("ok", "accounts", f"{n} account{'s' if n != 1 else ''}, Admins: {', '.join(a.id for a in admins)}") if admins
                      else Check("bad", "accounts", "no Admin: run `athena users add you@example.com --role admin` or the setup wizard"))
        if not cfg.web.trusted_proxies:
            checks.append(Check("warn", "sign-in", "web.trusted_proxies is empty: behind Agent WebUI or nginx every sign-in counts "
                                                   "against the proxy's address"))
    elif not cfg.reviewers:
        checks.append(Check("bad", "reviewers", "no reviewers: nobody can approve customer messages"))
    if athena._box is not None or athena.accounts is not None or athena.connector_store is not None:
        if athena.secret_box.source == "file":
            checks.append(Check("warn", "secrets", "ATHENA_SECRET_KEY isn't set: secrets are encrypted with data/secret.key, "
                                                   "next to the database"))
        else:
            checks.append(Check("ok", "secrets", "secrets are encrypted with ATHENA_SECRET_KEY"))
    if not cfg.web.public_url.startswith("https://"):
        checks.append(Check("warn", "web", f"public_url is {cfg.web.public_url}: links in chat and cookies need https in production"))
    for name in cfg.unknown_features():
        checks.append(Check("warn", "features", f"features.{name} isn't a feature this version knows (typo?)"))
    for name, flag in athena.connectors.gated.items():
        checks.append(Check("warn", "connectors", f"{name} is off until `features: {{{flag}: true}}`"))
    waiting = {name: r["waiting_for"] for name, r in readiness(athena).items() if not r["ready"]}
    for name, needs in waiting.items():  # information, never a failure: the feature simply has nothing to work on yet
        checks.append(Check("ok", "features", f"{name} is on but waiting for {' and '.join(needs)}"))
    if not athena.connectors.with_capability("notify"):
        checks.append(Check("warn", "connectors", "no team channel: approvals and alerts only show in the console"))
    if not athena.connectors.with_capability("deliver"):
        checks.append(Check("warn", "connectors", "no customer channel that can send replies"))
    checks.append(_intake(athena))

    for d in down(athena):  # the same conditions the bell shows Admins (notifications._system), here at once
        checks.append(Check("bad", d["area"], f"{d['title']}: {d['detail']}"))

    connectors = []
    for c in athena.connectors.all():
        poll = athena.db.kv_get("connector_poll", c.name)
        test = athena.db.kv_get("connector_test", c.name)
        if poll and not poll.get("ok"):
            checks.append(Check("bad", "connectors", f"{c.name}: last poll failed ({poll.get('error')})"))
        if test and test.get("ok") is False:
            checks.append(Check("bad", "connectors", f"{c.name}: last test failed ({test.get('summary')})"))
        key = WEBHOOK_SECRETS.get(c.type)
        if key and "webhook" in c.capabilities and not c.setting(key):
            checks.append(Check("warn", "web", f"{c.name}: no webhook secret, so its webhook is closed"))
        connectors.append({"name": c.name, "type": c.type, "capabilities": sorted(c.capabilities),
                           "source": "database" if athena.connector_store and athena.connector_store.get(c.name) else "athena.yaml",
                           "webhook_url": f"{cfg.web.public_url.rstrip('/')}/webhooks/{c.name}" if "webhook" in c.capabilities else None,
                           "polls": "intake" in c.capabilities, "poll_seconds": c.poll_seconds if "intake" in c.capabilities else None,
                           "last_poll": poll, "last_test": test})
    mcp = [{"name": conn.cfg.name, "tools": len(conn.tools or []), "connected": True} for conn in athena.mcp.connections]
    for server in cfg.mcp_servers:
        if server.name not in {m["name"] for m in mcp}:
            mcp.append({"name": server.name, "tools": 0, "connected": False})
            checks.append(Check("bad", "mcp", f"MCP server {server.name} isn't connected"))
    order = {"bad": 0, "warn": 1, "ok": 2}
    out = {"checks": [asdict(c) for c in sorted(checks, key=lambda c: order[c.level])],
           "model": _model(athena),
           "connectors": connectors, "mcp_servers": mcp,
           "features": {k: bool(cfg.features.get(k)) for k in FEATURES}, "features_waiting": waiting,
           "public_url": cfg.web.public_url, "webhooks": athena.db.kv_get("health", "webhooks")}
    from .health_report import report

    try:  # the Health page's groups, words first (health_report.py); never let it take the page down
        out.update(report(athena, out))
    except Exception:  # noqa: BLE001
        import logging

        logging.getLogger("athena.health").exception("health report failed")
    return out


def down(athena: Athena, *, at: datetime | None = None, bell: bool = False) -> list[dict[str, Any]]:
    """What is down right now, worded for a person: a team channel whose notices aren't arriving, the team's AI being
    unreachable (runtime.brain_down), a background step failing (runtime._step). Each: {key, area, title, detail, since}.

    For the bell (`bell=True`) a channel or the AI counts once it has been down for BELL_AFTER, so a blip isn't news,
    and a step once it failed within BELL_AFTER (a failing step fails again every tick; an older entry is stale)."""
    from .db import now

    at = at or now()
    out: list[dict[str, Any]] = []
    for c in athena.connectors.with_capability("notify"):
        state = athena.dispatcher.notify_health(c.name)
        since = _when(state.get("failing_since"))
        if since is None or (bell and at - since < BELL_AFTER):
            continue
        waiting = athena.dispatcher.notices_waiting(c.name)
        out.append({"key": f"notify:{c.name}", "area": "connectors", "since": since,
                    "title": f"Team notices aren't arriving on {c.name}",
                    "detail": f"{waiting} waiting since {time_words(since, at)} · {state.get('last_error') or 'no reason given'}"})
    brain = athena.db.kv_get("health", "brain_down") or {}
    since = _when(brain.get("since"))
    if since is not None and not (bell and at - since < BELL_AFTER):
        n = int(brain.get("waiting") or 0)
        out.append({"key": "brain_down", "area": "model", "since": since,
                    "title": f"Athena's AI has been unreachable since {time_words(since, at)}",
                    "detail": f"{n} ticket{'s' if n != 1 else ''} waiting for it · {brain.get('reason') or 'no reason given'}"})
    if since is None:  # the tick didn't find it down, but runs on it fail (a sign-in that stopped working: issue #84)
        from .model_health import NS, RUNS_KEY

        failing = (athena.db.kv_get(NS, RUNS_KEY) or {}).get(athena.brain.describe()) or {}
        when = _when(failing.get("since"))
        if when is not None and not (bell and at - when < BELL_AFTER):
            out.append({"key": "team_model_failing", "area": "model", "since": when,
                        "title": f"Runs on the team's AI have failed since {time_words(when, at)}",
                        "detail": str(failing.get("reason") or "no reason given")})
    for step, err in sorted((athena.db.kv_get("health", "tick_errors") or {}).items()):
        when = _when((err or {}).get("at"))
        if when is None or (bell and at - when > BELL_AFTER):
            continue
        out.append({"key": f"step:{step}", "area": "supervisor", "since": when, "title": f"A background step is failing: {step}",
                    "detail": str((err or {}).get("error") or "no reason given")})
    return out


def _model(athena: Athena) -> dict[str, Any]:
    """The team's model as the Health page shows it, and, when anything runs on owners' own AI, whose works."""
    from . import model_health

    team = model_health.team_model(athena)
    out = {"describe": team["model"], "available": team["available"], "reason": team["reason"], "words": team["words"],
           "since": team["since"]}
    if model_health.owners_in_use(athena):
        out["owners"] = model_health.owners(athena)
    return out


def _when(value: Any) -> datetime | None:
    """A kv timestamp ("2026-11-20T10:00:00Z") as naive UTC, or None."""
    try:
        return datetime.fromisoformat(str(value).removesuffix("Z")) if value else None
    except ValueError:
        return None


def time_words(when: datetime, at: datetime) -> str:
    """'14:05 UTC' today, '20 Nov 14:05 UTC' before."""
    return when.strftime("%H:%M UTC") if when.date() == at.date() else when.strftime("%d %b %H:%M UTC").lstrip("0")


def _intake(athena: Athena) -> Check:
    """Incoming events intake couldn't handle (events.py): given up after the last retry, or waiting for the next."""
    unhandled = Event.processed_at.is_(None)
    given_up = func.coalesce(Event.attempts, 0) >= MAX_ATTEMPTS
    with athena.db.session() as s:
        lost = s.scalar(select(func.count()).select_from(Event).where(unhandled, given_up)) or 0
        latest = list(s.execute(select(Event.source, Event.event_type, Event.last_error).where(unhandled, given_up)
                                .order_by(Event.created_at.desc()).limit(5)))
        stuck = s.scalar(select(func.count()).select_from(Event).where(
            unhandled, func.coalesce(Event.attempts, 0) >= 1, ~given_up)) or 0
    if lost:
        detail = "; ".join(f"{r.source} {r.event_type}: {r.last_error or 'no error kept'}" for r in latest)
        return Check("bad", "intake", f"{lost} incoming event(s) could not be processed; open Settings → Health for details "
                                      f"({detail}{'; and more' if lost > 5 else ''})")
    if stuck:
        return Check("warn", "intake", f"{stuck} incoming event(s) failed and will be tried again shortly")
    return Check("ok", "intake", "every incoming event was handled")


async def test_connector(athena: Athena, name: str, *, send: bool = False) -> dict[str, Any]:
    from .redact import forget_known

    conn = athena.connectors.get(name)
    if conn is None:
        raise KeyError(name)
    result = await conn.test(send=send)
    result.summary = forget_known(result.summary)
    row = result.row()
    athena.db.kv_set("connector_test", name, row)
    athena.db.audit(athena.config.organization_id, "health", "connector.tested", name=name, ok=result.ok, send=send)
    return row


async def check_webhooks(athena: Athena) -> dict[str, Any]:
    """Can the outside world reach Athena? Fetches public_url/healthz the way a webhook sender would."""
    from .db import now

    url = f"{athena.config.web.public_url.rstrip('/')}/healthz"
    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as http:
            r = await http.get(url)
        row = {"url": url, "ok": r.status_code == 200, "status": r.status_code}
    except Exception as e:
        row = {"url": url, "ok": False, "error": type(e).__name__}
    row["checked_at"] = now().isoformat() + "Z"
    athena.db.kv_set("health", "webhooks", row)
    return row
