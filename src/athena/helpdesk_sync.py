"""Round 10: bring Athena's record of helpdesk conversations in line with the helpdesk (helpdesk.py).

`athena sync helpdesk` reads each case's conversation once and reports what Athena missed: replies the team made in
FreeScout, internal notes, the status, the owner, and since when the customer waits. The team's replies are kept
without their text; a note keeps its text (issue #87: a dashboard ticket's note says which site it is about). Customer
messages are never re-read into Athena here (they came in already); the rest goes through intake, so a sync and a poll
record things the same way and never twice. A sync is how cases taken in before notes were kept get theirs.

The same pass runs once a day for open cases (`tick`), capped, so a missed webhook or poll can't leave a case wrong
for long. Its last result shows on the Health page (health_report.py).

Reads only: nothing is ever written to the helpdesk.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from .db import Case, Event, Message, now
from .db_inbound import WEBHOOK_REF
from .events import OPEN_STATUSES
from .helpdesk import parse_time, status_after

if TYPE_CHECKING:
    from .runtime import Athena

log = logging.getLogger("athena.helpdesk_sync")

NS = "helpdesk_sync"
DAILY_LIMIT = 300  # conversations read by the daily pass
_DAILY: dict[str, asyncio.Task[Any]] = {}


@dataclass
class CaseChange:
    case_id: str
    ref: str
    title: str
    replies: int = 0  # team replies Athena hadn't recorded
    notes: int = 0  # internal notes Athena hadn't recorded (issue #87)
    first_response: str | None = None  # the first response time it would record ("" when unchanged)
    status: tuple[str, str] | None = None  # (from, to)
    assignee: tuple[str | None, str | None] | None = None
    waiting_since: tuple[str | None, str | None] | None = None
    number: str | None = None

    @property
    def changed(self) -> bool:
        return bool(self.replies or self.notes or self.first_response or self.status or self.assignee or self.waiting_since or self.number)

    def line(self) -> str:
        parts = []
        if self.number:
            parts.append(f"#{self.number}")
        if self.replies:
            parts.append(f"{self.replies} team repl{'y' if self.replies == 1 else 'ies'}")
        if self.notes:
            parts.append(f"{self.notes} note{'' if self.notes == 1 else 's'}")
        if self.first_response:
            parts.append(f"first response {self.first_response}")
        if self.status:
            parts.append(f"status {self.status[0]} → {self.status[1]}")
        if self.assignee:
            parts.append(f"owner {self.assignee[0] or '(none)'} → {self.assignee[1] or '(none)'}")
        if self.waiting_since:
            parts.append(f"waiting since {self.waiting_since[1] or '(not waiting)'}")
        return f"{self.case_id} {self.ref} {self.title[:50]!r}: " + ", ".join(parts)


@dataclass
class SyncResult:
    checked: int = 0
    changed: int = 0
    gone: int = 0
    errors: int = 0
    cases: list[CaseChange] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        return {"checked": self.checked, "changed": self.changed, "gone": self.gone, "errors": self.errors}


def _connectors(athena: Athena) -> list[Any]:
    return [c for c in athena.connectors.all() if hasattr(c, "read_conversation") and hasattr(c, "sync_events")]


def _snapshot(c: Case) -> dict[str, Any]:
    return {"status": c.status, "assignee": c.assignee, "first_response_at": c.first_response_at,
            "waiting_since": c.waiting_since, "external_number": c.external_number, "last_reply_by": c.last_reply_by}


def _recorded(s: Any, case_ids: list[str]) -> dict[str, dict[str, Any]]:
    """For each case, in one query: the helpdesk thread ids already on it, and how many are teammates' replies (kept
    without text, helpdesk.is_team_reply) and helpdesk notes."""
    out: dict[str, dict[str, Any]] = {cid: {"ids": set(), "team_replies": 0, "notes": 0} for cid in case_ids}
    rows = s.execute(select(Message.case_id, Message.direction, Message.body, Message.connector, Message.external_id)
                     .where(Message.case_id.in_(case_ids), Message.external_id.is_not(None))) if case_ids else []
    for case_id, direction, body, connector, ext in rows:
        seen = out[case_id]
        seen["ids"].add(str(ext))
        if direction == "outbound" and not (body or ""):
            seen["team_replies"] += 1
        elif direction == "internal" and connector:
            seen["notes"] += 1
    return out


def _cases(athena: Athena, connector: str, *, open_only: bool, limit: int | None) -> list[dict[str, Any]]:
    with athena.db.session() as s:
        stmt = select(Case).where(Case.org_id == athena.config.organization_id, Case.kind == "customer",
                                  Case.source == connector, Case.thread_ref.is_not(None),
                                  ~Case.thread_ref.startswith(WEBHOOK_REF))
        if open_only:
            stmt = stmt.where(Case.status.in_(OPEN_STATUSES))
        stmt = stmt.order_by(Case.last_activity_at.desc())
        if limit:
            stmt = stmt.limit(limit)
        cases = list(s.scalars(stmt))
        recorded = _recorded(s, [c.id for c in cases])
        return [{"id": c.id, "ref": c.thread_ref, "title": c.title, "recorded": recorded[c.id]["ids"],
                 "team_replies": recorded[c.id]["team_replies"], "notes": recorded[c.id]["notes"], **_snapshot(c)}
                for c in cases]


def _predict(athena: Athena, case: dict[str, Any], events: list[Any]) -> CaseChange:
    """What intake would change, worked out without writing anything (a dry run)."""
    change = CaseChange(case["id"], str(case["ref"]), case["title"])
    with athena.db.session() as s:
        recorded = {str(x) for x in s.scalars(select(Message.external_id).where(Message.case_id == case["id"],
                                                                                 Message.external_id.is_not(None)))}
        seen_keys = {k for k in s.scalars(select(Event.idempotency_key).where(
            Event.idempotency_key.in_([f"{e.source}:{e.idempotency_key}" for e in events])))}
    identity = getattr(athena.dispatcher, "identity", None)
    from .helpdesk import person_for

    new_replies = [e for e in events if e.event_type == "case.reply.sent"
                   and str(e.payload.get("external_message_id")) not in recorded
                   and f"{e.source}:{e.idempotency_key}" not in seen_keys]
    change.replies = len(new_replies)
    change.notes = sum(1 for e in events if e.event_type == "case.note.added" and (e.payload.get("body") or "").strip()
                       and str(e.payload.get("external_message_id")) not in recorded
                       and f"{e.source}:{e.idempotency_key}" not in seen_keys)
    if case["first_response_at"] is None and new_replies:
        first = min((parse_time(e.payload.get("at")) or now()) for e in new_replies)
        change.first_response = first.isoformat(timespec="minutes")
    for e in events:
        if e.event_type != "case.status.changed":
            continue
        p = e.payload
        target = status_after(case["status"], p.get("status"))
        if target:
            change.status = (case["status"], target)
        if p.get("number") not in (None, "") and str(p["number"]) != (case["external_number"] or ""):
            change.number = str(p["number"])
        if isinstance(p.get("assignee"), dict):
            who = person_for(athena.db, identity, e.source, p["assignee"])
            if who is not None and who != case["assignee"]:
                change.assignee = (case["assignee"], who)
        elif "assignee" in p and p.get("assignee") is None and case["assignee"] is not None:
            change.assignee = (case["assignee"], None)
        if "waiting_since" in p and (target or case["status"]) != "closed":
            waiting = parse_time(p.get("waiting_since"))
            if waiting != case["waiting_since"]:
                change.waiting_since = (_iso(case["waiting_since"]), _iso(waiting))
    return change


def _iso(value: datetime | None) -> str | None:
    return value.isoformat(timespec="minutes") if value else None


async def sync(athena: Athena, *, open_only: bool = True, dry_run: bool = False, limit: int | None = None,
               pace: float | None = None) -> SyncResult:
    """Read each case's conversation and record what Athena missed (or, `dry_run`, only say what that would be)."""
    result = SyncResult()
    for conn in _connectors(athena):
        gap = pace if pace is not None else float(conn.setting("pace_seconds", 0.25) or 0)
        for case in _cases(athena, conn.name, open_only=open_only, limit=limit):
            if limit and result.checked >= limit:
                break
            result.checked += 1
            try:
                conv = await conn.read_conversation(str(case["ref"]))
            except Exception as e:  # noqa: BLE001 - one conversation failing never stops the rest
                log.warning("sync: reading %s %s failed: %s", conn.name, case["ref"], e)
                result.errors += 1
                continue
            if gap:
                await asyncio.sleep(gap)
            if conv is None:
                result.gone += 1
                continue
            events = conn.sync_events(conv)
            if dry_run:
                change = _predict(athena, case, events)
            else:
                # A reply or note already on the case is skipped here, so a daily sync doesn't hand intake every
                # one of them again (issue #87).
                for ev in events:
                    if ev.event_type in ("case.reply.sent", "case.note.added") \
                            and str(ev.payload.get("external_message_id") or "") in case["recorded"]:
                        continue
                    await athena.ingest(ev)
                change = _applied(athena, case)
            if change.changed:
                result.changed += 1
                result.cases.append(change)
    return result


def _applied(athena: Athena, before: dict[str, Any]) -> CaseChange:
    """What the sync changed on one case, compared with how it was before."""
    change = CaseChange(before["id"], str(before["ref"]), before["title"])
    with athena.db.session() as s:
        c = s.get(Case, before["id"])
        after = _snapshot(c) if c else before
        if c is not None:
            now_recorded = _recorded(s, [c.id])[c.id]
            change.replies = now_recorded["team_replies"] - before["team_replies"]
            change.notes = now_recorded["notes"] - before["notes"]
    if before["first_response_at"] is None and after["first_response_at"] is not None:
        change.first_response = _iso(after["first_response_at"])
    if after["status"] != before["status"]:
        change.status = (before["status"], after["status"])
    if after["assignee"] != before["assignee"]:
        change.assignee = (before["assignee"], after["assignee"])
    if after["waiting_since"] != before["waiting_since"]:
        change.waiting_since = (_iso(before["waiting_since"]), _iso(after["waiting_since"]))
    if after["external_number"] != before["external_number"]:
        change.number = after["external_number"]
    return change


# ----- once a day, for open cases ---------------------------------------------------------------------------------------


async def daily(athena: Athena) -> dict[str, Any]:
    started = now()
    athena.db.kv_set(NS, "daily", started.date().isoformat())
    try:
        result = await sync(athena, open_only=True, limit=DAILY_LIMIT)
        last = {"at": started.isoformat() + "Z", "ok": True, **result.summary()}
    except Exception as e:  # noqa: BLE001 - tomorrow's pass tries again
        log.exception("daily helpdesk sync failed")
        last = {"at": started.isoformat() + "Z", "ok": False, "error": f"{type(e).__name__}: {e}"[:300]}
    athena.db.kv_set(NS, "last", last)
    return last


def tick(athena: Athena) -> str | None:
    """From the main tick: start today's pass in the background when it's due. Returns 'started' or None."""
    if not _connectors(athena) or athena.db.kv_get(NS, "daily") == now().date().isoformat():
        return None
    key = str(athena.config.data_dir)
    running = _DAILY.get(key)
    if running is not None and not running.done():
        return None
    task = asyncio.create_task(daily(athena))
    _DAILY[key] = task
    task.add_done_callback(lambda t, k=key: _DAILY.pop(k, None) if _DAILY.get(k) is t else None)
    return "started"


def last_run(athena: Athena) -> dict[str, Any] | None:
    """The daily pass's last result, for the Health page."""
    return athena.db.kv_get(NS, "last")
