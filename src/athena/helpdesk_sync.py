"""Round 10: bring Athena's record of helpdesk conversations in line with the helpdesk (helpdesk.py).

`athena sync helpdesk` reads each case's conversation once and reports what Athena missed: replies the team made in
FreeScout, internal notes, the status, the owner, and since when the customer waits. The team's replies are kept
without their text; a note keeps its text (issue #87: a dashboard ticket's note says which site it is about). Customer
messages are never re-read into Athena here (they came in already); the rest goes through intake, so a sync and a poll
record things the same way and never twice. A sync is how cases taken in before notes were kept get theirs.

The same pass runs once a day for open cases (`tick`), capped, so a missed webhook or poll can't leave a case wrong
for long. Its last result shows on the Health page (health_report.py).

Issue #180, both ways, for the FreeScout API connector:
- An open case whose ticket was closed, deleted, or moved to a mailbox the connection doesn't bring in is closed here,
  with an internal note that says why. Only a "not found" answer means deleted: a timeout, a server error or a sign-in
  problem is counted as an error and closes nothing.
- `bring_in` lists the active and pending tickets of each mailbox the connection brings in and opens a case for each
  one Athena doesn't have, the way a poll would. It runs once when a mailbox is first brought in, then in the daily
  pass under the same cap and pacing; what the cap leaves out comes on the next pass. Closed history is never brought
  in. Nothing goes to the customer for it (helpdesk.brought_in_wait): a ticket where the team spoke last waits on the
  customer, off the queue; only one where the customer spoke last waits on the team. The open count of each mailbox,
  and how many have a case, are kept for the Health page, which never asks the helpdesk itself.

Reads only: nothing is ever written to the helpdesk.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from . import closing
from .db import Case, Draft, Event, Message, ScheduledJob, now
from .db_inbound import WEBHOOK_REF
from .events import CUSTOMER_FACING_KINDS, OPEN_STATUSES
from .helpdesk import BROUGHT_IN, parse_time, status_after
from .timefmt import iso_minutes as _iso

if TYPE_CHECKING:
    from .runtime import Athena

log = logging.getLogger("athena.helpdesk_sync")

NS = "helpdesk_sync"
DAILY_LIMIT = 300  # conversations read by the daily pass
BRING_IN_SHARE = 100  # of those, kept for open tickets Athena has no case for yet (issue #180)
FIRST_RETRY = 3600  # seconds before a failed first bring-in of a mailbox is tried again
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
    closed: str | None = None  # why the case is closed here (issue #180): the ticket was closed, deleted or moved

    @property
    def changed(self) -> bool:
        return bool(self.replies or self.notes or self.first_response or self.status or self.assignee or self.waiting_since
                    or self.number or self.closed)

    def line(self) -> str:
        parts = []
        if self.closed:
            parts.append(f"closed: {self.closed}")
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
    closed: int = 0  # open cases closed because their ticket was closed, deleted or moved (issue #180)
    errors: int = 0
    cases: list[CaseChange] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        return {"checked": self.checked, "changed": self.changed, "gone": self.gone, "closed": self.closed,
                "errors": self.errors}


def _connectors(athena: Athena) -> list[Any]:
    return [c for c in athena.connectors.all() if hasattr(c, "read_conversation") and hasattr(c, "sync_events")]


def _open_tickets(athena: Athena) -> bool:
    """features.helpdesk_open_tickets: the daily check brings in open tickets and closes cases whose ticket went."""
    return athena.config.feature("helpdesk_open_tickets")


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


async def sync(athena: Athena, *, open_only: bool = True, dry_run: bool = False, limit: int | None = None,
               pace: float | None = None) -> SyncResult:
    """Read each case's conversation and record what Athena missed (or, `dry_run`, only say what that would be)."""
    result = SyncResult()
    closes_gone = _open_tickets(athena)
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
            why = _gone_why(conn, conv) if case["status"] in OPEN_STATUSES and closes_gone else None
            if why is not None:  # deleted, or moved out of what the connection brings in: closed here, with a note
                change = CaseChange(case["id"], str(case["ref"]), case["title"], closed=why)
                if dry_run or close_case(athena, conn.name, case["id"], why):
                    result.changed += 1
                    result.closed += 1
                    result.cases.append(change)
                continue
            if conv is None:
                continue
            events = conn.sync_events(conv)
            closes = closes_gone and case["status"] in OPEN_STATUSES and str(conv.get("status") or "").lower() in ("closed", "spam")
            if dry_run:
                change = _predict(athena, case, events)
                if closes and change.status and change.status[1] == "closed":
                    change.closed = _closed_words(conv)
            else:
                # A reply or note already on the case is skipped here, so a daily sync doesn't hand intake every
                # one of them again (issue #87).
                for ev in events:
                    if ev.event_type in ("case.reply.sent", "case.note.added") \
                            and str(ev.payload.get("external_message_id") or "") in case["recorded"]:
                        continue
                    await athena.ingest(ev)
                change = _applied(athena, case)
                if closes and change.status and change.status[1] == "closed":
                    change.closed = _closed_words(conv)
                    _note(athena, case["id"], change.closed)
            if change.changed:
                result.changed += 1
                result.closed += 1 if change.closed else 0
                result.cases.append(change)
    return result


def _closed_words(conv: dict[str, Any]) -> str:
    return "its ticket is marked as spam in the helpdesk" if str(conv.get("status") or "").lower() == "spam" \
        else "its ticket was closed in the helpdesk"


def _gone_why(conn: Any, conv: dict[str, Any] | None) -> str | None:
    """Why the case of this conversation should be closed without reading its events (issue #180), or None. Only for a
    connector that lists open tickets (the FreeScout API): it is the one that says "not found" for a deleted ticket and
    tells which mailbox a ticket sits in. A closed ticket closes through its status event, as a poll's does."""
    if not hasattr(conn, "open_conversations"):
        return None
    if conv is None:
        return "its ticket is gone from the helpdesk (deleted)"
    if str(conv.get("state") or "").lower() == "deleted":
        return "its ticket was deleted in the helpdesk"
    box = str(conv.get("mailboxId") or "")
    wanted = conn.mailboxes_wanted()
    if box and wanted and box not in wanted:
        name = conn.mailbox_name(box) if hasattr(conn, "mailbox_name") else None
        return f"its ticket moved to a mailbox this connection doesn't bring in ({name or 'mailbox ' + box})"
    return None


def _note(athena: Athena, case_id: str, why: str) -> None:
    with athena.db.session() as s:
        s.add(Message(case_id=case_id, direction="internal", author="athena",
                      body=f"Closed by the helpdesk check: {why}."))


def close_case(athena: Athena, source: str, case_id: str, why: str) -> bool:
    """Close an open case whose ticket the helpdesk no longer has open where Athena looks, the way a close in the
    helpdesk does (events._on_status): its drafts set aside, its jobs cancelled, and an internal note that says why.
    False when the case wasn't open."""
    with athena.db.session() as s:
        case = s.get(Case, case_id)
        if case is None or case.status not in OPEN_STATUSES:
            return False
        # The helpdesk is the record: there, a person deleted the ticket or moved it out of these mailboxes.
        closing.close(case, actor=f"{closing.HELPDESK}{source}", identity=None)
        case.waiting_since, case.needs_attention, case.last_activity_at = None, False, now()
        for d in s.scalars(select(Draft).where(Draft.case_id == case_id, Draft.status == "pending",
                                               Draft.kind.in_(CUSTOMER_FACING_KINDS))):
            d.status = "superseded"
        for job in s.scalars(select(ScheduledJob).where(ScheduledJob.case_id == case_id, ScheduledJob.status == "pending")):
            job.status = "cancelled"
    _note(athena, case_id, why)
    athena.db.audit(athena.config.organization_id, source, "case.closed_from_helpdesk", case_id, reason=why)
    return True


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


# ----- open tickets Athena has no case for (issue #180) ----------------------------------------------------------------


@dataclass
class BringInResult:
    brought: list[str] = field(default_factory=list)  # ticket numbers brought in (in a dry run: that would be)
    left: int = 0  # missing tickets the cap left for the next pass
    skipped: int = 0  # no customer message to open a case with, or no longer open when read
    errors: int = 0
    mailboxes: dict[str, dict[str, Any]] = field(default_factory=dict)  # "<connector>:<mailbox>" -> its counts

    def summary(self) -> dict[str, Any]:
        return {"brought_in": len(self.brought), "left": self.left, "skipped": self.skipped, "errors": self.errors}


def _bring_in_connectors(athena: Athena) -> list[Any]:
    return [c for c in _connectors(athena) if hasattr(c, "open_conversations")]


async def bring_in(athena: Athena, *, mailbox: str | None = None, dry_run: bool = False, limit: int | None = None,
                   pace: float | None = None, connectors: list[Any] | None = None,
                   only: dict[str, set[str]] | None = None) -> BringInResult:
    """Open a case for each active or pending ticket, in the mailboxes the connection brings in, that Athena has none
    for. At most `limit` tickets are read; the rest wait for the next pass. A dry run writes nothing and only says
    which tickets it would bring in. `only` keeps a connector to some of its mailboxes (a first bring-in)."""
    result = BringInResult()
    reads = 0
    for conn in connectors if connectors is not None else _bring_in_connectors(athena):
        gap = pace if pace is not None else float(conn.setting("pace_seconds", 0.25) or 0)
        if dry_run:  # the cached mailbox list, or FreeScout's, without keeping it: a dry run writes nothing
            cached = (athena.db.kv_get("connections", f"freescout:{conn.name}") or {}).get("mailboxes") or {}
            names = {str(k): str(v) for k, v in cached.items()} or await _listed(conn)
        else:
            names = await conn.mailbox_names()
        boxes = conn.mailboxes_brought_in(names)
        if mailbox is not None:
            boxes = [b for b in boxes if b == str(mailbox)]
        if only is not None:
            boxes = [b for b in boxes if b in only.get(conn.name, set())]
        known = conn.known_conversations()
        counts = dict(athena.db.kv_get(NS, f"open:{conn.name}") or {})
        for box in boxes:
            try:
                rows, complete = await conn.open_conversations(box)
            except Exception as e:  # noqa: BLE001 - one mailbox failing never stops the rest
                log.warning("bring in: listing %s mailbox %s failed: %s", conn.name, box, e)
                result.errors += 1
                continue
            entry = {"name": names.get(box) or f"Mailbox {box}", "open": len(rows), "complete": complete,
                     "at": now().isoformat() + "Z"}
            for row in rows:
                if row["id"] in known:
                    continue
                number = str(row.get("number") or row["id"])
                if limit is not None and reads >= limit:
                    result.left += 1
                    continue
                reads += 1
                if dry_run:
                    result.brought.append(number)
                    continue
                if await _bring_in_one(athena, conn, row["id"], names, result):
                    result.brought.append(number)
                    known.add(row["id"])
                if gap:
                    await asyncio.sleep(gap)
            entry["with_case"] = sum(1 for row in rows if row["id"] in known)
            entry["complete"] = complete
            result.mailboxes[f"{conn.name}:{box}"] = entry
            counts[box] = entry
        if not dry_run and boxes:
            athena.db.kv_set(NS, f"open:{conn.name}", counts)
    return result


async def _listed(conn: Any) -> dict[str, str]:
    try:
        return await conn.list_mailboxes()
    except Exception:  # noqa: BLE001 - the ticked mailboxes still work without names
        return {}


async def _bring_in_one(athena: Athena, conn: Any, cid: str, names: dict[str, str], result: BringInResult) -> bool:
    """Read one ticket and take it in the way a poll would, marked as brought in so nothing goes to the customer for
    it (helpdesk.brought_in_wait). Then it waits on whoever has to speak next: the customer when the team spoke last."""
    try:
        conv = await conn.read_conversation(cid)
    except Exception as e:  # noqa: BLE001 - the next pass tries again
        log.warning("bring in: reading %s %s failed: %s", conn.name, cid, e)
        result.errors += 1
        return False
    if conv is None or str(conv.get("status") or "").lower() not in ("active", "pending") \
            or str(conv.get("state") or "").lower() == "deleted":
        result.skipped += 1
        return False
    mark = {BROUGHT_IN: {"at": now().isoformat()}}
    # A fresh `seen` and no `reported`: the poll's own cursors stay as they are; intake skips anything taken in twice.
    events = conn.conversation_events(conv, {}, None, names=names)
    if not any(e.event_type == "case.message.received" for e in events):
        result.skipped += 1  # the team wrote first and the customer never answered: no message to open a case with
        return False
    for ev in events:
        if ev.event_type == "case.message.received":
            ev.payload["case_meta"] = mark
        await athena.ingest(ev)
    with athena.db.session() as s:
        case = s.scalars(select(Case).where(Case.source == conn.name, Case.thread_ref == cid)
                         .order_by(Case.created_at.desc())).first()
        if case is None:
            result.errors += 1
            return False
        if case.status in OPEN_STATUSES:
            if case.waiting_since is None:  # the team spoke last: the customer has the next word
                case.status, case.needs_attention = "awaiting_customer", False
            else:  # the customer spoke last: the team owes an answer, whatever the helpdesk's status says
                if case.status == "awaiting_customer":
                    case.status = "new"
                case.needs_attention = True
        case_id, status, waiting = case.id, case.status, case.waiting_since is not None
    athena.db.audit(athena.config.organization_id, conn.name, "case.brought_in", case_id, ticket=cid,
                    number=str(conv.get("number") or ""), status=status, customer_waiting=waiting)
    return True


def _first_bring_in_due(athena: Athena) -> dict[str, set[str]]:
    """Mailboxes brought in that haven't had their open tickets brought in yet, per connector."""
    due: dict[str, set[str]] = {}
    for conn in _bring_in_connectors(athena):
        swept = athena.db.kv_get(NS, f"swept:{conn.name}") or {}
        retry_after = now().timestamp() - FIRST_RETRY
        boxes = {b for b in conn.mailboxes_brought_in()
                 if not (swept.get(b) or {}).get("done") and float((swept.get(b) or {}).get("tried") or 0) < retry_after}
        if boxes:
            due[conn.name] = boxes
    return due


def _mark_swept(athena: Athena, result: BringInResult, due: dict[str, set[str]] | None = None) -> None:
    """A mailbox whose open tickets were listed has had its first bring-in; one that failed is tried again later."""
    tried = now().timestamp()
    for conn in _bring_in_connectors(athena):
        boxes = due.get(conn.name, set()) if due is not None else set(conn.mailboxes_brought_in())
        if not boxes:
            continue
        swept = dict(athena.db.kv_get(NS, f"swept:{conn.name}") or {})
        for box in boxes:
            done = f"{conn.name}:{box}" in result.mailboxes or bool((swept.get(box) or {}).get("done"))
            swept[box] = {"done": done, "tried": tried}
        athena.db.kv_set(NS, f"swept:{conn.name}", swept)


async def first_bring_in(athena: Athena, due: dict[str, set[str]]) -> dict[str, Any]:
    """A mailbox's first bring-in, as soon as it is brought in, under the daily cap. A mailbox is done once its whole
    listing was read; what the cap left out comes with the daily pass."""
    result = await bring_in(athena, limit=DAILY_LIMIT, only=due)
    _mark_swept(athena, result, due)
    athena.db.audit(athena.config.organization_id, "athena", "helpdesk.brought_in", None,
                    mailboxes=sorted(f"{c}:{b}" for c, bs in due.items() for b in bs), **result.summary())
    return result.summary()


# ----- once a day, for open cases ---------------------------------------------------------------------------------------


async def daily(athena: Athena) -> dict[str, Any]:
    started = now()
    athena.db.kv_set(NS, "daily", started.date().isoformat())
    try:
        # Issue #180: the same cap covers both. Cases first, leaving a share for tickets Athena has no case for yet.
        result = await sync(athena, open_only=True, limit=DAILY_LIMIT - BRING_IN_SHARE)
        last = {"at": started.isoformat() + "Z", "ok": True, **result.summary()}
        if _open_tickets(athena):
            brought = await bring_in(athena, limit=max(DAILY_LIMIT - result.checked, BRING_IN_SHARE))
            last.update(brought.summary())
            _mark_swept(athena, brought)
    except Exception as e:  # noqa: BLE001 - tomorrow's pass tries again
        log.exception("daily helpdesk sync failed")
        last = {"at": started.isoformat() + "Z", "ok": False, "error": f"{type(e).__name__}: {e}"[:300]}
    athena.db.kv_set(NS, "last", last)
    return last


def tick(athena: Athena) -> str | None:
    """From the main tick: start today's pass in the background when it's due, or a mailbox's first bring-in as soon as
    it is brought in (issue #180). Returns 'started', 'bringing in' or None."""
    if not _connectors(athena):
        return None
    key = str(athena.config.data_dir)
    running = _DAILY.get(key)
    if running is not None and not running.done():
        return None
    if athena.db.kv_get(NS, "daily") != now().date().isoformat():
        task = asyncio.create_task(daily(athena))
        state = "started"
    elif _open_tickets(athena) and (due := _first_bring_in_due(athena)):
        task = asyncio.create_task(first_bring_in(athena, due))
        state = "bringing in"
    else:
        return None
    _DAILY[key] = task
    task.add_done_callback(lambda t, k=key: _DAILY.pop(k, None) if _DAILY.get(k) is t else None)
    return state


def last_run(athena: Athena) -> dict[str, Any] | None:
    """The daily pass's last result, for the Health page."""
    return athena.db.kv_get(NS, "last")


def open_counts(athena: Athena) -> list[dict[str, Any]]:
    """Per mailbox brought in: its open tickets at the last pass and how many have a case, as stored (issue #180). For
    the Health page, which never asks the helpdesk itself."""
    out = []
    for conn in _bring_in_connectors(athena):
        counts = athena.db.kv_get(NS, f"open:{conn.name}") or {}
        for box in conn.mailboxes_brought_in():
            if (entry := counts.get(box)) is not None:
                out.append({"connector": conn.name, "mailbox": box, **entry})
    return out
