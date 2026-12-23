"""Owners for waiting tickets nobody owns, without any AI (routine `auto_assign`).

Each tick, the oldest waiting tickets with no owner (at most `BATCH`) get one person: on the ticket's inbox, on shift,
with the fewest waiting tickets, picked the way the SLA nudges pick (owner_sla.pick), so both draw from one pool.
Nobody on shift: the ticket is left alone and tried again next tick. Nobody is given another ticket while they hold
`policy.auto_assign_max_open` waiting ones, so a backlog is spread over the team.

Per product (`product.settings.auto_assign`, else `policy.auto_assign`, default "suggest"):
- off: nothing.
- suggest: the pick is kept on the case (kv `suggested_owner`) for that wait and shown there with an Assign button;
  nobody is assigned and nobody is messaged.
- assign: the pick is assigned the way "Take it" does (owner_sla.take): in Athena, and in FreeScout when Athena knows
  their FreeScout user.
A product whose routine is switched off on the Routines page counts as off. A ticket someone pressed "I'm on it" for
is left alone: somebody already has it. So is a ticket brought in from the helpdesk while already waiting (issue #180),
until its customer writes again.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import or_, select

from . import owner_sla, routines
from .db import KV, Case, Product, now
from .events import OPEN_STATUSES
from .helpdesk import brought_in_quiet

if TYPE_CHECKING:
    from .runtime import Athena

log = logging.getLogger("athena.assign")

ROUTINE = "auto_assign"
MODES = ("off", "suggest", "assign")
NS = "suggested_owner"  # case id -> {"user", "wait": the wait it was suggested for (owner_sla's), "at": iso}
BATCH = 50  # tickets looked at per tick, oldest wait first


def mode_of(athena: Athena, product: Product | None, off: dict[str, frozenset[str]]) -> str:
    """off, suggest or assign for one product (None: tickets with no product, which follow the policy)."""
    if product is not None and ROUTINE in off.get(product.id, ()):
        return "off"
    chosen = (product.settings or {}).get("auto_assign") if product is not None else None
    return chosen if chosen in MODES else athena.config.policy.auto_assign


def _unowned(case: Case) -> bool:
    return not case.assignee


async def tick(athena: Athena, at: datetime | None = None) -> dict[str, int] | None:
    """Give waiting tickets nobody owns an owner: on the ticket's inbox, on shift, fewest waiting. Per product:
    off, suggest (shown on the case, nobody is assigned) or assign (also assigned in the helpdesk)."""
    at = at or now()
    off = routines.all_switched_off(athena.db)
    with athena.db.session() as s:
        products = {p.id: p for p in s.scalars(select(Product))}
    modes = {pid: mode_of(athena, p, off) for pid, p in products.items()}
    if all(m == "off" for m in modes.values()) and athena.config.policy.auto_assign == "off":
        return None
    stats = {"suggested": 0, "assigned": 0}
    everyone = owner_sla.people(athena, {})
    if not everyone:
        return stats
    with athena.db.session() as s:
        waiting = list(s.scalars(select(Case).where(
            Case.org_id == athena.config.organization_id, Case.kind == "customer", Case.status.in_(OPEN_STATUSES),
            Case.status != "awaiting_customer", Case.waiting_since.is_not(None)).order_by(Case.waiting_since, Case.id)))
    # how much each person already carries: the waiting tickets they own or took on (as the SLA nudges count it)
    load: dict[str, int] = {}
    claimed: set[str] = set()
    for case in waiting:
        found = owner_sla.claim_of(athena, case)
        if found:
            claimed.add(case.id)
        holder = (found or {}).get("user") or case.assignee
        if holder:
            load[holder] = load.get(holder, 0) + 1
    cap = max(1, int(athena.config.policy.auto_assign_max_open))
    default = mode_of(athena, None, off)
    # A ticket brought in while already waiting (issue #180) is left alone until its customer writes again: no owner
    # in the helpdesk, no suggestion, and no room in the batch taken from the tickets that came in since
    candidates = [c for c in waiting if _unowned(c) and c.id not in claimed and modes.get(c.product_id or "", default) != "off"
                  and not brought_in_quiet(c)]
    by_id = {p.id: p for p in everyone}
    for case in candidates[:BATCH]:
        mode = modes.get(case.product_id or "", default)
        full = {pid for pid, n in load.items() if n >= cap}
        wait = owner_sla._wait(case)
        before = athena.db.kv_get(NS, case.id)
        before = before if isinstance(before, dict) and before.get("wait") == wait else None
        kept = by_id.get(str((before or {}).get("user") or ""))
        # the person suggested for this wait stays suggested while they still can take it, so the case doesn't flip
        person = (owner_sla.pick([kept], case, at, load, full, {}) if kept is not None else None) \
            or owner_sla.pick(everyone, case, at, load, full, {})
        if person is None:
            continue  # nobody on shift with room: tried again next tick
        load[person.id] = load.get(person.id, 0) + 1
        if mode == "suggest":
            if before is None or before.get("user") != person.id:
                athena.db.kv_set(NS, case.id, {"user": person.id, "wait": wait, "at": owner_sla._naive(at).isoformat()})
                athena.db.audit(athena.config.organization_id, "athena", "case.owner_suggested", case.id, to=person.id,
                                inbox=owner_sla.inbox_of(case), load=load[person.id] - 1)
                stats["suggested"] += 1
            continue
        try:
            said = await owner_sla.take(athena, case.id, person.id)
        except Exception as e:  # noqa: BLE001 - one ticket's failure doesn't stop the others
            log.exception("assigning %s to %s failed", case.id, person.id)
            athena.db.audit(athena.config.organization_id, "athena", "case.auto_assign_failed", case.id, to=person.id,
                            error=str(e)[:300])
            continue
        with athena.db.session() as s:
            assignee = getattr(s.get(Case, case.id), "assignee", None)
        if assignee != person.id:  # someone took it between the read and the take: theirs stands
            load[person.id] -= 1
            athena.db.audit(athena.config.organization_id, "athena", "case.auto_assign_failed", case.id, to=person.id,
                            error=said[:300])
            continue
        athena.db.audit(athena.config.organization_id, "athena", "case.auto_assigned", case.id, to=person.id,
                        inbox=owner_sla.inbox_of(case), load=load[person.id] - 1)
        stats["assigned"] += 1
    return stats


# ----- what people see ---------------------------------------------------------------------------------------------------


def _stands(case: Case, row: Any) -> str | None:
    """The suggested account while the suggestion still stands: nobody owns the ticket, and it is the same wait."""
    if not _unowned(case) or case.waiting_since is None or case.status not in OPEN_STATUSES or case.status == "awaiting_customer":
        return None
    if not isinstance(row, dict) or row.get("wait") != owner_sla._wait(case):
        return None
    return str(row.get("user") or "") or None


def suggested_owner(athena: Athena, case: Case | None) -> str | None:
    """The account suggested for this ticket's current wait, while nobody owns it; else None."""
    return _stands(case, athena.db.kv_get(NS, case.id)) if case is not None else None


def suggested_to(athena: Athena, user_id: str) -> set[str]:
    """The tickets suggested to this person that still stand."""
    with athena.db.session() as s:
        rows: dict[str, Any] = {r.key: r.value for r in s.scalars(select(KV).where(KV.namespace == NS))}
        ids = sorted(cid for cid, v in rows.items() if isinstance(v, dict) and v.get("user") == user_id)
        cases = list(s.scalars(select(Case).where(Case.id.in_(ids), or_(Case.assignee.is_(None), Case.assignee == "")))) if ids else []
    return {c.id for c in cases if _stands(c, rows[c.id]) == user_id}
