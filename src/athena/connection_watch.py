"""Tells the team when Athena can't see new tickets or chats, or is about to be cut off by a service's daily limit.

Every tick, for each helpdesk and live chat Athena polls: a connection that has failed, or been told "too many requests",
for ALERT_AFTER is reported once (notice kind `ops_alert`), and once more when it works again. Where the daily limit is
known (Connector.daily_limit), requests are counted per UTC day and WARN_AT of the limit is reported once that day. The
count is Athena's own server's: other tools that use the same token aren't in it.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from .connectors.base import BRANDS
from .db import now

if TYPE_CHECKING:
    from .runtime import Athena

NS = "connection_watch"  # connector -> {"since", "told"} while it fails; "calls:<connector>" -> {"day", "n", "told"}
ALERT_AFTER = timedelta(minutes=5)  # a restart or one slow answer isn't news
WARN_AT = 0.8


async def tick(athena: Athena, at: datetime | None = None) -> None:
    at = at or now()
    for conn in athena.connectors.with_capability("intake"):
        if conn.type not in BRANDS:
            continue
        brand = f"{BRANDS[conn.type]} ({conn.name})"
        await _limit(athena, conn, brand, at)
        poll = athena.db.kv_get("connector_poll", conn.name) or {}
        state = athena.db.kv_get(NS, conn.name)
        if not conn.slowed() and poll.get("ok") is not False:
            if state:
                athena.db.kv_set(NS, conn.name, None)
                if state["told"]:
                    await athena.dispatcher.notify_team(f"✅ Athena can read {brand} again.", kind="ops_alert")
            continue
        if not state:
            athena.db.kv_set(NS, conn.name, {"since": at.isoformat(), "told": False})
        elif not state["told"] and at - datetime.fromisoformat(state["since"]) >= ALERT_AFTER:
            athena.db.kv_set(NS, conn.name, {**state, "told": True})
            why = "it says Athena is asking too often" if conn.slowed() else str(poll.get("error") or "no answer")[:200]
            await athena.dispatcher.notify_team(f"⚠️ Athena can't read {brand}: {why}. New messages there won't reach you through "
                                                "Athena until it works again, so keep an eye on it. Athena keeps trying.", kind="ops_alert")


async def _limit(athena: Athena, conn, brand: str, at: datetime) -> None:  # type: ignore[no-untyped-def]
    limit = conn.daily_limit()
    if not limit or not conn.calls:
        return
    day = at.date().isoformat()
    row = athena.db.kv_get(NS, f"calls:{conn.name}") or {}
    if row.get("day") != day:
        row = {"day": day, "n": 0, "told": False}
    n, conn.calls = row["n"] + conn.calls, 0
    warn = n >= limit * WARN_AT and not row["told"]
    athena.db.kv_set(NS, f"calls:{conn.name}", {"day": day, "n": n, "told": row["told"] or warn})
    if warn:
        await athena.dispatcher.notify_team(f"⚠️ Athena has used {n:,} of the {limit:,} requests {brand} allows a day. Past the limit "
                                            "it can't see new messages there until the limit resets.", kind="ops_alert")
