"""The Health page (PRD R1): `athena doctor`'s checks, connector status, last poll per source, model and MCP access.

collect() is cheap and reads only what Athena already knows. Live checks (Test connection, webhook reachability) run
on demand from the page and are remembered in kv so the page shows when each was last checked.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

import httpx
from sqlalchemy import func, select

from .config import FEATURES
from .db import Event
from .events import MAX_ATTEMPTS

if TYPE_CHECKING:
    from .runtime import Athena


# The setting each webhook checks callers against (connectors/base.py webhook_secret). Without it the webhook answers
# 401. Slack and Mattermost sign with their own required settings, so they aren't listed. The check uses area "web",
# which the Health page shows under Webhooks (health_report.AREA_GROUP).
WEBHOOK_SECRETS = {"freescout": "webhook_secret", "chatwoot": "webhook_secret", "crisp": "webhook_secret",
                   "github": "webhook_secret", "elevenlabs": "webhook_secret", "monitoring": "token", "manual": "token"}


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
    if not athena.connectors.with_capability("notify"):
        checks.append(Check("warn", "connectors", "no team channel: approvals and alerts only show in the console"))
    if not athena.connectors.with_capability("deliver"):
        checks.append(Check("warn", "connectors", "no customer channel that can send replies"))
    checks.append(_intake(athena))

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
           "model": {"describe": brain.describe(), "available": brain.available, "reason": reason},
           "connectors": connectors, "mcp_servers": mcp,
           "features": {k: bool(cfg.features.get(k)) for k in FEATURES},
           "public_url": cfg.web.public_url, "webhooks": athena.db.kv_get("health", "webhooks")}
    from .health_report import report

    try:  # the Health page's groups, words first (health_report.py); never let it take the page down
        out.update(report(athena, out))
    except Exception:  # noqa: BLE001
        import logging

        logging.getLogger("athena.health").exception("health report failed")
    return out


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
