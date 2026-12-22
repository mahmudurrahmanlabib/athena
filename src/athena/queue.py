"""The queue for the next shift (sprint task E, issue #98): what Athena held while nobody was on shift.

While a product is alone (coverage.py), work at a stalled level (off_hours.stall_levels, L3 and L4) is not done: its
draft or tool call waits here with a reason, and the next person on shift sees it first. This module only keeps the
rows; the parts that fill and show the queue (holding replies, shift-start cards, the L5 path) build on it.

    add(athena, case_id=..., kind=..., level=..., ...) -> QueuedAction   # one open row per (case, kind)
    pending(athena, product=None) -> list[QueuedAction]                  # L5, L4, L3 ..., then priority, then oldest
    mark(athena, item_id, state, by=...) -> QueuedAction                 # pending -> shown -> done | withdrawn
    get(athena, item_id) -> QueuedAction | None

States: `pending` (not seen yet), `shown` (on someone's card), `done` (a person dealt with it), `withdrawn` (no longer
applies: the case was answered or closed, the draft was replaced). done and withdrawn are final.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from .db import Case, now
from .db_queue import QueuedAction

if TYPE_CHECKING:
    from .runtime import Athena

STATES = ("pending", "shown", "done", "withdrawn")
OPEN = ("pending", "shown")
FINAL = ("done", "withdrawn")


class QueueError(ValueError):
    pass


def _product_id(athena: Athena, product: str | None) -> str | None:
    """A product id from an id or a slug; an unknown one is kept as given, so it matches nothing rather than everything."""
    if not product:
        return None
    found = athena.products.get(product) or athena.products.resolve(product)
    return found.id if found is not None else product


def add(athena: Athena, *, case_id: str | None, kind: str, level: int, reason: str = "", draft_id: str | None = None,
        tool_call: dict[str, Any] | None = None, priority: int = 0, product: str | None = None, by: str = "athena",
        detail: dict[str, Any] | None = None) -> QueuedAction:
    """Queue something for the next person on shift. A case has at most one open row per kind: adding again updates it
    (the newer draft or tool call, the higher level and priority, the newer reason) instead of adding a second card."""
    kind = (kind or "").strip()[:40]
    if not kind:
        raise QueueError("a queued action needs a kind")
    if not 0 <= int(level) <= 5:
        raise QueueError("level is 0 to 5")
    org = athena.config.organization_id
    at = now()
    with athena.db.session() as s:
        product_id = _product_id(athena, product)
        if product_id is None and case_id:
            case = s.get(Case, case_id)
            product_id = case.product_id if case is not None else None
        row = None
        if case_id:
            row = s.scalars(select(QueuedAction).where(QueuedAction.org_id == org, QueuedAction.case_id == case_id,
                                                       QueuedAction.kind == kind, QueuedAction.state.in_(OPEN))
                            .order_by(QueuedAction.created_at)).first()
        if row is None:
            row = QueuedAction(org_id=org, case_id=case_id, product_id=product_id, kind=kind, level=int(level),
                               draft_id=draft_id, tool_call=tool_call, priority=int(priority), reason=(reason or "")[:2000],
                               detail=dict(detail or {}), created_by=by, updated_by=by, created_at=at, updated_at=at)
            s.add(row)
            s.flush()
            action = "queue.added"
        else:
            if row.state == "shown" and ((draft_id and draft_id != row.draft_id) or (tool_call is not None and tool_call != row.tool_call)):
                row.state = "pending"  # its card showed something else: the next shift gets a new one
            row.level = max(row.level, int(level))
            row.priority = max(row.priority, int(priority))
            if draft_id:
                row.draft_id = draft_id
            if tool_call is not None:
                row.tool_call = tool_call
            if reason:
                row.reason = reason[:2000]
            if detail:
                row.detail = {**(row.detail or {}), **detail}
            row.product_id = row.product_id or product_id
            row.updated_by, row.updated_at = by, at
            action = "queue.updated"
        item_id, level_now = row.id, row.level
    athena.db.audit(org, by, action, case_id, item_id=item_id, kind=kind, level=level_now, draft_id=draft_id,
                    reason=(reason or "")[:300])
    found = get(athena, item_id)
    assert found is not None
    return found


def settle(athena: Athena, item_id: str, state: str, *, by: str, note: str = "") -> bool:
    """mark(), for a row that something else may have finished in the meantime: then nothing changes and it says False."""
    try:
        mark(athena, item_id, state, by=by, note=note)
    except QueueError:
        return False
    return True


def get(athena: Athena, item_id: str) -> QueuedAction | None:
    with athena.db.session() as s:
        row = s.get(QueuedAction, item_id)
        return row if row is not None and row.org_id == athena.config.organization_id else None


def pending(athena: Athena, product: str | None = None, *, case_id: str | None = None,
            states: tuple[str, ...] = OPEN, limit: int = 500) -> list[QueuedAction]:
    """What still waits for a person (pending and shown by default), for one product (id or slug) or all: the highest
    level first (L5, L4, L3, ...), then the higher priority, then the oldest."""
    stmt = select(QueuedAction).where(QueuedAction.org_id == athena.config.organization_id, QueuedAction.state.in_(states))
    if product:
        stmt = stmt.where(QueuedAction.product_id == _product_id(athena, product))
    if case_id:
        stmt = stmt.where(QueuedAction.case_id == case_id)
    stmt = stmt.order_by(QueuedAction.level.desc(), QueuedAction.priority.desc(), QueuedAction.created_at,
                         QueuedAction.id).limit(limit)
    with athena.db.session() as s:
        return list(s.scalars(stmt))


def mark(athena: Athena, item_id: str, state: str, *, by: str, note: str = "") -> QueuedAction:
    """Move a queued action on: pending -> shown -> done or withdrawn. Marking it with the state it has changes nothing;
    done and withdrawn are final."""
    if state not in STATES:
        raise QueueError(f"unknown state '{state}'. Known: {', '.join(STATES)}")
    with athena.db.session() as s:
        row = s.get(QueuedAction, item_id)
        if row is None or row.org_id != athena.config.organization_id:
            raise QueueError(f"no queued action {item_id}")
        was, case_id = row.state, row.case_id
        if was == state:
            return row
        if was in FINAL:
            raise QueueError(f"queued action {item_id} is already {was}")
        if state == "pending" and was != "pending":
            raise QueueError(f"queued action {item_id} was already shown")
        row.state, row.updated_by, row.updated_at = state, by, now()
    athena.db.audit(athena.config.organization_id, by, f"queue.{state}", case_id, item_id=item_id, was=was, note=note[:300])
    found = get(athena, item_id)
    assert found is not None
    return found
