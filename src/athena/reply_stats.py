"""Round 10: who replied when, and how fast, counted from the audit log (nothing new is stored).

Every reply that answers a waiting customer leaves one audit event:
- `case.replied_in_helpdesk`: a teammate replied in FreeScout (events.py): `by` (their Athena id, or their helpdesk
  name), `name`, `at` (the helpdesk's time) and `waited_min` (how long the customer had waited)
- `dispatch.sent` of an answer (dispatch.ANSWER_KINDS): Athena sent what a person approved (`actor`), with `waited_min`

From those: replies per person, the median wait they answered, and how many were inside the SLA target
(owner_sla.target_minutes). Used by the morning page ("You answered 14 …"), the overview's "Who's on what", and
/api/metrics.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from .db import AuditEvent, Case, Product, now
from .helpdesk import parse_time
from .owner_sla import minutes_words, target_minutes

if TYPE_CHECKING:
    from .runtime import Athena

ACTIONS = ("case.replied_in_helpdesk", "dispatch.sent")
ANSWERS = ("reply", "info_request", "resolution", "community_reply")


@dataclass
class Reply:
    case_id: str
    who: str  # an Athena account id when known, else the helpdesk name
    name: str
    at: datetime
    waited_min: float | None
    via: str  # helpdesk | athena
    within_target: bool | None = None


def replies(athena: Athena, since: datetime, until: datetime | None = None, *, product_id: str | None = None,
            case_ids: set[str] | None = None) -> list[Reply]:
    until = until or now()
    with athena.db.session() as s:
        rows = list(s.scalars(select(AuditEvent).where(
            AuditEvent.org_id == athena.config.organization_id, AuditEvent.action.in_(ACTIONS),
            AuditEvent.created_at >= since - timedelta(days=1), AuditEvent.case_id.is_not(None))))
        ids = {r.case_id for r in rows}
        cases = {c.id: c for c in s.scalars(select(Case).where(Case.id.in_(ids)))} if ids else {}
        pids = {c.product_id for c in cases.values() if c.product_id}
        products = {p.id: p for p in s.scalars(select(Product).where(Product.id.in_(pids)))} if pids else {}
    out = []
    for r in rows:
        d = r.detail or {}
        case = cases.get(r.case_id or "")
        if case is None or (product_id and case.product_id != product_id) or (case_ids is not None and case.id not in case_ids):
            continue
        if r.action == "dispatch.sent":
            if d.get("kind") not in ANSWERS:
                continue
            who, name, at, via = r.actor, r.actor, r.created_at, "athena"
        else:
            who, name, via = str(d.get("by") or ""), str(d.get("name") or d.get("by") or ""), "helpdesk"
            at = parse_time(d.get("at")) or r.created_at
        if not (since <= at <= until):
            continue
        waited = d.get("waited_min")
        waited = float(waited) if isinstance(waited, int | float) else None
        within = None
        if waited is not None:
            within = waited <= target_minutes(athena, case, products.get(case.product_id or ""))
        out.append(Reply(case.id, who, name, at, waited, via, within))
    return out


def by_person(athena: Athena, rs: list[Reply]) -> list[dict[str, Any]]:
    """[{who, name, replies, median_wait, median_words, within_pct}], most replies first."""
    groups: dict[str, list[Reply]] = {}
    for r in rs:
        groups.setdefault(r.who, []).append(r)
    out = []
    for who, items in groups.items():
        person = athena.identity.get(who) if who else None
        waits = [r.waited_min for r in items if r.waited_min is not None]
        judged = [r.within_target for r in items if r.within_target is not None]
        median = round(statistics.median(waits), 1) if waits else None
        out.append({"who": who, "name": (person.name or person.id) if person is not None else (items[0].name or who),
                    "replies": len(items), "median_wait": median, "median_words": minutes_words(median) if median is not None else "",
                    "within_pct": round(100 * sum(judged) / len(judged)) if judged else None})
    out.sort(key=lambda x: (-x["replies"], x["name"]))
    return out


def for_person(athena: Athena, user_id: str, *, hours: float = 24, at: datetime | None = None) -> dict[str, Any]:
    """One person's last `hours`: {"replies", "median_wait", "median_words"} (the morning page)."""
    at = at or now()
    mine = [r for r in replies(athena, at - timedelta(hours=hours), at) if r.who == user_id]
    waits = [r.waited_min for r in mine if r.waited_min is not None]
    median = round(statistics.median(waits), 1) if waits else None
    return {"replies": len(mine), "median_wait": median, "median_words": minutes_words(median) if median is not None else ""}
