"""Round 10: bring Athena's record of helpdesk conversations in line with the helpdesk (helpdesk.py).

`athena sync helpdesk` reads each case's conversation once and reports what Athena missed: replies the team made in
FreeScout, internal notes, the status, the owner, and since when the customer waits. The team's replies are kept
without their text; a note keeps its text (issue #87: a dashboard ticket's note says which site it is about). Customer
messages are never re-read into Athena here (they came in already); the rest goes through intake, so a sync and a poll
record things the same way and never twice. A sync is how cases taken in before notes were kept get theirs.

The same pass runs once a day for open cases (`tick`), capped, so a missed webhook or poll can't leave a case wrong
for long. Its last result shows on the Health page (health_report.py).

Issue #180, both ways, for the FreeScout API connector (features.helpdesk_open_tickets):
- An open case whose ticket was closed, deleted, merged, or moved out of the mailboxes the connection brings in is
  closed here, with an internal note that says why. Only FreeScout's own "not found" means deleted: a timeout, a server
  error, a sign-in problem or a page that isn't FreeScout's answer is counted as an error and closes nothing. Closes for
  a deleted, moved or merged ticket are capped per pass (_CloseGuard), and "not found" closes only when FreeScout says
  it again a day later, so a helpdesk that answers wrongly for a while can't close every case at once. With the flag,
  the cases read longest ago are read first, so the cap reaches every open case in turn. A case closed that way is
  reopened when its ticket shows up open again.
- `bring_in` lists the active and pending tickets of each mailbox the connection brings in and opens a case for each
  one Athena doesn't have, the way a poll would. It runs once when a mailbox is first brought in, then in the daily
  pass under the same cap and pacing; what the cap leaves out comes on the next pass, and a ticket read and not
  brought in is read again only once it changes (_Passed). Closed history is never brought in. Nothing goes to the customer for it (helpdesk.brought_in_wait): a ticket where the team spoke last waits on the
  customer, off the queue; only one where the customer spoke last waits on the team. The open count of each mailbox,
  and how many have an open case, are kept for the Health page, which never asks the helpdesk itself.

A freescout-mcp connection has no listing of a mailbox's open tickets, so the bring-in reads nothing from it, writes
none of its marks for it, and says so (not_brought_in); its own poll takes in what changes there.

Reads only: nothing is ever written to the helpdesk.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeVar

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from . import closing
from .db import KV, Case, Draft, Event, Message, ScheduledJob, now
from .db_inbound import WEBHOOK_REF
from .events import CUSTOMER_FACING_KINDS, OPEN_STATUSES
from .helpdesk import (
    BROUGHT_IN,
    CLOSED_BY_CHECK,
    HELD,
    LAST_READ,
    NEWEST_READ,
    SYNC_NS,
    UNTIMED_READ,
    WROTE_AFTER,
    closed_by_check,
    parse_time,
    status_after,
)
from .timefmt import iso_minutes as _iso

if TYPE_CHECKING:
    from .runtime import Athena

log = logging.getLogger("athena.helpdesk_sync")

NS = SYNC_NS
DAILY_LIMIT = 300  # conversations read by the daily pass
BRING_IN_SHARE = 100  # of those, kept for open tickets Athena has no case for yet (issue #180)
FIRST_RETRY = 3600  # seconds before a failed first bring-in of a mailbox is tried again
GONE_MAX = 10  # closes for a deleted, moved or merged ticket in one pass, at most (_CloseGuard)
GONE_SHARE = 0.25  # ... and no more than this share of the cases checked, plus GONE_ALLOW
GONE_ALLOW = 2
GONE_CONFIRM = 20 * 3600  # seconds: "not found" closes a case only when FreeScout said so again this long after
RETRY_AFTER_MAX = 30.0  # seconds: FreeScout asking for a longer pause stops the pass instead
REOPENS = ("deleted", "moved", "merged")  # closes undone when the ticket shows up open again in a mailbox brought in
HOLDING_KINDS = ("ack", "holding")  # Athena's own holding replies (connectors/freescout.py): set aside on a close too
LEASE = 900  # seconds a bring-in's lease lasts without being renewed (_lease); each read renews it
BUSY_RETRY = 600  # seconds before a bring-in that found another one running tries again
UNTIMED_KEEP = 50  # ids of untimed customer messages a brought-in mark keeps; a ticket rarely has more than a few
PASSED_MAX = 5000  # tickets per connection remembered as not to bring in as they stand (_Passed)
POLL_WAIT = 3600.0  # seconds a ticket the poll has yet to reach is left to it, and the poll must run twice in them (_left_to_poll)
FAIL_WAIT = 20 * 3600  # seconds before a ticket whose read failed is read again; doubles each time, up to FAIL_WAIT_MAX
FAIL_WAIT_MAX = 7 * 86400
_DAILY: dict[str, asyncio.Task[Any]] = {}
T = TypeVar("T")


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
    closed: int = 0  # open cases closed because their ticket was closed, deleted, merged or moved (issue #180)
    held: int = 0  # closes for a deleted, moved or merged ticket held back by _CloseGuard, for a later pass
    not_found: int = 0  # FreeScout said "not found" for the first time, or too recently to close (GONE_CONFIRM)
    errors: int = 0
    cases: list[CaseChange] = field(default_factory=list)
    careful: bool = False  # features.helpdesk_open_tickets was on for this pass: its counts are part of the summary
    slowed: bool = False  # FreeScout asked to slow down (a long 429) on some connection, and the pass stopped there

    def summary(self) -> dict[str, Any]:
        out = {"checked": self.checked, "changed": self.changed, "gone": self.gone, "errors": self.errors}
        if self.careful:  # issue #180's counts; without the flag the summary reads as it always did
            out.update(closed=self.closed, held=self.held, not_found=self.not_found)
        return out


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


def _cases(athena: Athena, connector: str, *, open_only: bool, limit: int | None,
           checked: dict[str, float] | None = None) -> list[dict[str, Any]]:
    """The cases a pass reads, most recently active first. With `checked` (issue #180), the ones checked longest ago
    come first instead, never-checked ones before all, so under the cap every open case is reached in turn."""
    with athena.db.session() as s:
        stmt = select(Case).where(Case.org_id == athena.config.organization_id, Case.kind == "customer",
                                  Case.source == connector, Case.thread_ref.is_not(None),
                                  ~Case.thread_ref.startswith(WEBHOOK_REF))
        if open_only:
            stmt = stmt.where(Case.status.in_(OPEN_STATUSES))
        if checked is not None:
            ids = s.execute(stmt.with_only_columns(Case.id).order_by(Case.last_activity_at.desc())).scalars().all()
            ids = sorted(ids, key=lambda i: checked.get(i, 0.0))[:limit or None]  # a stable sort: activity breaks ties
            order = {i: n for n, i in enumerate(ids)}
            cases = sorted(s.scalars(select(Case).where(Case.id.in_(ids))), key=lambda c: order[c.id]) if ids else []
        else:
            stmt = stmt.order_by(Case.last_activity_at.desc())
            if limit:
                stmt = stmt.limit(limit)
            cases = list(s.scalars(stmt))
        recorded = _recorded(s, [c.id for c in cases])
        return [{"id": c.id, "ref": c.thread_ref, "title": c.title, "recorded": recorded[c.id]["ids"],
                 "team_replies": recorded[c.id]["team_replies"], "notes": recorded[c.id]["notes"],
                 "mailbox_id": c.mailbox_id, **_snapshot(c)}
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


class RateLimited(RuntimeError):
    """FreeScout asked Athena to slow down for longer than a pass waits: the pass stops for that connection."""


def _retry_after(e: BaseException) -> float | None:
    """For FreeScout's "too many requests" (429): the seconds it asks to wait. None for any other error."""
    response = getattr(e, "response", None)
    if getattr(response, "status_code", None) != 429:
        return None
    raw = response.headers.get("retry-after") if getattr(response, "headers", None) is not None else None
    if raw is None:
        return 5.0
    try:
        return max(0.0, float(raw))
    except ValueError:
        return float("inf")  # an HTTP date: far enough off that this pass stops


async def _careful(call: Callable[[], Awaitable[T]]) -> T:
    """One request to the helpdesk. Asked to slow down (429) for a short while, it waits and tries once more; asked for
    longer, or twice, it raises RateLimited so the pass stops instead of pressing on."""
    try:
        return await call()
    except Exception as e:
        wait = _retry_after(e)
        if wait is None:
            raise
        if wait > RETRY_AFTER_MAX:
            raise RateLimited(f"FreeScout asked for a pause of {wait:g} seconds") from e
    await asyncio.sleep(wait)
    try:
        return await call()
    except Exception as e:
        if _retry_after(e) is not None:
            raise RateLimited("FreeScout still asks Athena to slow down") from e
        raise


async def _helpdesk_answers(conn: Any) -> set[str] | None:
    """The mailboxes the helpdesk lists, when it answers as itself: its mailbox list reads and still holds a mailbox
    this connection brings in. None otherwise: a "not found" from such a helpdesk is no proof a ticket was deleted."""
    try:
        names = await _careful(conn.list_mailboxes)
    except RateLimited:
        raise  # asked to slow down: the pass stops, it doesn't carry on reading
    except Exception as e:  # noqa: BLE001 - not answering is the answer
        log.warning("sync: the mailbox list of %s didn't read: %s", conn.name, e)
        return None
    wanted = conn.mailboxes_wanted()
    listed = {str(b) for b in names or ()}
    return listed if listed and (wanted is None or any(str(b) in listed for b in wanted)) else None


@dataclass
class _CloseGuard:
    """Closes for a deleted, moved or merged ticket in one pass of one connection (issue #180). A helpdesk that answers
    wrongly for a while (an upgrade, a proxy's error page, a mailbox renumbered, the address pointing at another
    FreeScout) must not close every case at once:
    - before the first such close the helpdesk has to answer as itself (_helpdesk_answers);
    - "not found" closes nothing until a conversation read fine in the same pass, and closes only when FreeScout said
      so on two passes GONE_CONFIRM apart (sync);
    - past GONE_MAX closes, or past GONE_SHARE of the cases checked plus GONE_ALLOW, the rest wait for the next pass.
    A real mass delete then closes over several passes, or with `athena sync helpdesk --no-close-limit`, which lifts the
    count caps only. Closes for a ticket closed or marked as spam in the helpdesk are not counted: that is its status,
    read as a poll reads it."""

    athena: Athena
    conn: Any
    limited: bool = True
    dry_run: bool = False
    gap: float = 0.0
    closes: int = 0
    ready: bool | None = None
    held: str | None = None
    listed: set[str] = field(default_factory=set)  # the mailboxes the helpdesk listed (_helpdesk_answers)
    unlisted: set[str] = field(default_factory=set)  # mailboxes off that list whose "not found" was held, this pass

    async def allows(self, checked: int, mailbox: str | None = None) -> bool:
        """`mailbox`: the case's own, for a "not found". Its tickets prove nothing while the helpdesk doesn't list it
        (renumbered, or the API key no longer sees it), however well another mailbox answers."""
        if self.held is not None:
            return False
        if self.ready is None:
            try:
                listed = await _helpdesk_answers(self.conn)
                self.ready, self.listed = listed is not None, listed or set()
            except RateLimited as e:
                self.hold(f"FreeScout asked Athena to slow down ({e})", checked)
                raise
            if self.gap:
                await asyncio.sleep(self.gap)
            if not self.ready:
                return self.hold("the helpdesk's mailbox list didn't read, or no longer holds a mailbox this connection "
                                 "brings in", checked)
        if mailbox is not None and str(mailbox) not in self.listed:
            if str(mailbox) not in self.unlisted and not self.dry_run:  # one audit line a mailbox a pass
                self.athena.db.audit(self.athena.config.organization_id, "athena", "helpdesk.closes_held", None,
                                     connector=self.conn.name, mailbox=str(mailbox), closed=self.closes, checked=checked,
                                     why="the helpdesk's mailbox list doesn't hold this case's mailbox")
            self.unlisted.add(str(mailbox))
            return False
        if self.limited and (self.closes >= GONE_MAX or self.closes + 1 > GONE_SHARE * checked + GONE_ALLOW):
            return self.hold(f"{self.closes} cases were closed for a deleted, moved or merged ticket out of {checked} "
                             "checked; the rest wait for the next pass", checked)
        self.closes += 1
        return True

    def hold(self, why: str, checked: int) -> bool:
        if self.held is None:  # one audit line and one warning a pass
            self.held = why
            log.warning("sync: closes held for %s: %s", self.conn.name, why)
            if not self.dry_run:
                self.athena.db.audit(self.athena.config.organization_id, "athena", "helpdesk.closes_held", None,
                                     connector=self.conn.name, why=why, closed=self.closes, checked=checked)
        return False


async def sync(athena: Athena, *, open_only: bool = True, dry_run: bool = False, limit: int | None = None,
               pace: float | None = None, close_limit: bool = True) -> SyncResult:
    """Read each case's conversation and record what Athena missed (or, `dry_run`, only say what that would be).
    `close_limit` False lifts _CloseGuard's count caps for this run (the CLI's --no-close-limit)."""
    careful = _open_tickets(athena)  # issue #180: closes from the helpdesk, and care with what it answers
    result = SyncResult(careful=careful)
    for conn in _connectors(athena):
        gap = pace if pace is not None else float(conn.setting("pace_seconds", 0.25) or 0)
        strict = careful and hasattr(conn, "open_conversations") and hasattr(conn, "read_strictly")
        guard = _CloseGuard(athena, conn, limited=close_limit, dry_run=dry_run, gap=gap)
        # Issue #180: when each case was last checked, so the cap reaches every open case in turn, and the cases
        # FreeScout said "not found" for, with when it first did.
        checked_at = {k: float(v) for k, v in (athena.db.kv_get(NS, f"checked:{conn.name}") or {}).items()} \
            if careful and open_only else None
        missing = {k: float(v) for k, v in (athena.db.kv_get(NS, f"not_found:{conn.name}") or {}).items()} if strict else {}
        cases = _cases(athena, conn.name, open_only=open_only, limit=limit, checked=checked_at)
        read_fine = False
        not_found: list[dict[str, Any]] = []  # decided after the pass, once a conversation read fine
        started = time.time()
        here = [0]  # cases checked on this connection: the close share is of these, not of every connection's
        before = dict(checked_at or {})
        slowed = False
        case: dict[str, Any] | None = None
        try:
            for n, case in enumerate(cases):
                if limit and result.checked >= limit:
                    break
                result.checked += 1
                here[0] += 1
                if checked_at is not None:
                    checked_at[case["id"]] = started + n * 1e-6  # the order matters, not the time itself
                ref = str(case["ref"])
                try:
                    conv = await (_careful(lambda c=conn, r=ref: c.read_strictly(r)) if strict else conn.read_conversation(ref))
                except RateLimited as e:
                    log.warning("sync: %s stopped for this pass: %s", conn.name, e)
                    result.errors += 1
                    slowed = True
                    break
                except Exception as e:  # noqa: BLE001 - one conversation failing never stops the rest
                    log.warning("sync: reading %s %s failed: %s", conn.name, ref, e)
                    result.errors += 1
                    if careful and gap:  # the pause holds after a failure too (issue #180); without the flag, as before
                        await asyncio.sleep(gap)
                    continue
                if gap:
                    await asyncio.sleep(gap)
                if conv is None:
                    result.gone += 1
                    if strict and case["status"] in OPEN_STATUSES:
                        not_found.append(case)
                    continue
                read_fine = True
                missing.pop(case["id"], None)  # found after all: a later "not found" starts over
                gone = _gone_why(conn, conv, case) if strict and case["status"] in OPEN_STATUSES else None
                if gone is not None:  # deleted, merged, or moved out of what the connection brings in: closed with a note
                    if await guard.allows(here[0]):
                        _close_gone(athena, conn, case, gone, result, dry_run)
                    else:
                        # Held for a later pass: the case is left as it is, not closed another way (a "closed" status
                        # would lose why) and given nothing from a mailbox it moved to.
                        result.held += 1
                    continue
                await _take_events(athena, conn, case, conv, result, careful=careful, dry_run=dry_run)
            if not_found and not slowed:  # FreeScout asked to slow down: not one more call, the mailbox list included
                await _not_found(athena, conn, guard, not_found, missing, result, here[0], read_fine=read_fine, dry_run=dry_run)
        except RateLimited as e:  # from the close guard's check of the mailbox list
            log.warning("sync: %s stopped for this pass: %s", conn.name, e)
            result.errors += 1
            slowed = True
        finally:
            result.slowed = result.slowed or slowed
            if slowed and checked_at is not None:
                # The case the 429 came on wasn't checked, nor were the "not found" ones left undecided: they keep
                # their place, so the next pass reads them first.
                for left in [case, *not_found] if case is not None else not_found:
                    if left["id"] in before:
                        checked_at[left["id"]] = before[left["id"]]
                    else:
                        checked_at.pop(left["id"], None)
            if not dry_run and (checked_at is not None or strict):
                still = _open_case_ids(athena, conn.name)
                if checked_at is not None:
                    athena.db.kv_set(NS, f"checked:{conn.name}", {k: v for k, v in checked_at.items() if k in still})
                if strict:
                    athena.db.kv_set(NS, f"not_found:{conn.name}", {k: v for k, v in missing.items() if k in still})
    return result


def _open_case_ids(athena: Athena, connector: str) -> set[str]:
    with athena.db.session() as s:
        return set(s.scalars(select(Case.id).where(Case.source == connector, Case.status.in_(OPEN_STATUSES))))


def _close_gone(athena: Athena, conn: Any, case: dict[str, Any], gone: tuple[str, str], result: SyncResult,
                dry_run: bool) -> None:
    kind, why = gone
    if dry_run or close_case(athena, conn.name, case["id"], why, kind=kind):
        result.changed += 1
        result.closed += 1
        result.cases.append(CaseChange(case["id"], str(case["ref"]), case["title"], closed=why))


async def _not_found(athena: Athena, conn: Any, guard: _CloseGuard, cases: list[dict[str, Any]], missing: dict[str, float],
                     result: SyncResult, checked: int, *, read_fine: bool, dry_run: bool) -> None:
    """Cases whose ticket FreeScout said "not found" for in this pass. None closes unless another conversation read fine
    in the same pass (a helpdesk answering "not found" to everything is not this one), and only the second time, a
    GONE_CONFIRM apart: the first time is kept and audited, and a read that finds the ticket in between forgets it."""
    if not read_fine:
        guard.hold("no conversation read fine in this pass, so a \"not found\" proves nothing", checked)
        result.held += len(cases)
        return
    for case in cases:
        first = missing.get(case["id"])
        if first is None:
            result.not_found += 1
            if not dry_run:
                missing[case["id"]] = time.time()
                athena.db.audit(athena.config.organization_id, conn.name, "helpdesk.ticket_not_found", case["id"],
                                ticket=str(case["ref"]), closes_after_hours=GONE_CONFIRM // 3600)
            continue
        if time.time() - first < GONE_CONFIRM:
            result.not_found += 1
            continue
        if await guard.allows(checked, case.get("mailbox_id")):
            _close_gone(athena, conn, case, ("deleted", "its ticket is gone from the helpdesk (deleted)"), result, dry_run)
            if not dry_run:
                missing.pop(case["id"], None)
        else:
            result.held += 1


async def _take_events(athena: Athena, conn: Any, case: dict[str, Any], conv: dict[str, Any], result: SyncResult, *,
                       careful: bool, dry_run: bool) -> None:
    events = conn.sync_events(conv)
    status = str(conv.get("status") or "").lower()
    closes = careful and case["status"] in OPEN_STATUSES and status in ("closed", "spam")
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
            _closed_here(athena, conn.name, case["id"], status, change.closed)
    if change.changed:
        result.changed += 1
        result.closed += 1 if change.closed else 0
        result.cases.append(change)


def _closed_words(conv: dict[str, Any]) -> str:
    return "its ticket is marked as spam in the helpdesk" if str(conv.get("status") or "").lower() == "spam" \
        else "its ticket was closed in the helpdesk"


def _gone_why(conn: Any, conv: dict[str, Any] | None, case: dict[str, Any]) -> tuple[str, str] | None:
    """(kind, why) when this case should be closed without reading its events (issue #180), or None. Only for a
    connector that lists open tickets (the FreeScout API): it is the one that says "not found" for a deleted ticket and
    tells which mailbox a ticket sits in. A closed ticket closes through its status event, as a poll's does.

    Moved means the ticket left the mailbox Athena last saw it in (case.mailbox_id, kept by every poll) for one this
    connection doesn't bring in. A mailbox unticked in the settings moves nothing: its cases stay open, and close when
    their ticket is closed in the helpdesk."""
    if not hasattr(conn, "open_conversations") or conv is None:  # "not found" is _not_found's to decide
        return None
    if str(conv.get("state") or "").lower() == "deleted":
        return "deleted", "its ticket was deleted in the helpdesk"
    if hasattr(conn, "merged") and conn.merged(conv):
        return "merged", "its ticket was merged into another one in the helpdesk"
    box, was = str(conv.get("mailboxId") or ""), str(case.get("mailbox_id") or "")
    wanted = conn.mailboxes_wanted()
    if box and was and box != was and wanted is not None and was in wanted and box not in wanted:
        name = conn.mailbox_name(box) if hasattr(conn, "mailbox_name") else None
        return "moved", f"its ticket moved to a mailbox this connection doesn't bring in ({name or 'mailbox ' + box})"
    return None


def _note(athena: Athena, case_id: str, why: str, *, verb: str = "Closed") -> None:
    with athena.db.session() as s:
        s.add(Message(case_id=case_id, direction="internal", author="athena",
                      body=f"{verb} by the helpdesk check: {why}."))


def _mark_closed(case: Case, kind: str, why: str) -> None:
    """Why the check closed this case, kept on it while the close stands (helpdesk.closed_by_check): a review isn't
    asked for a ticket that was deleted, moved, merged or spam, and such a close is undone if the ticket comes back."""
    case.meta = {**(case.meta or {}), CLOSED_BY_CHECK: {
        "reason": kind, "why": why, "at": case.closed_at.isoformat() if case.closed_at else None}}


def _closed_here(athena: Athena, source: str, case_id: str, kind: str, why: str) -> None:
    """A case the check closed because its ticket is closed or spam in the helpdesk: the mark, the note and the audit."""
    with athena.db.session() as s:
        case = s.get(Case, case_id)
        if case is None or case.status != "closed":
            return
        _mark_closed(case, kind, why)
    _note(athena, case_id, why)
    athena.db.audit(athena.config.organization_id, source, "case.closed_from_helpdesk", case_id, reason=why, kind=kind)


def close_case(athena: Athena, source: str, case_id: str, why: str, *, kind: str = "deleted") -> bool:
    """Close an open case whose ticket the helpdesk no longer has open where Athena looks, the way a close in the
    helpdesk does (events._on_status): its drafts set aside (Athena's holding replies too), its jobs cancelled, and an
    internal note that says why. False when the case wasn't open."""
    with athena.db.session() as s:
        case = s.get(Case, case_id)
        if case is None or case.status not in OPEN_STATUSES:
            return False
        # The helpdesk is the record: there, a person deleted the ticket, merged it or moved it out of these mailboxes.
        closing.close(case, actor=f"{closing.HELPDESK}{source}", identity=None)
        case.waiting_since, case.needs_attention, case.last_activity_at = None, False, now()
        _mark_closed(case, kind, why)
        case.meta = {k: v for k, v in case.meta.items() if k != "awaiting_approval"}  # no draft waits on a closed case
        for d in s.scalars(select(Draft).where(Draft.case_id == case_id, Draft.status == "pending",
                                               Draft.kind.in_(CUSTOMER_FACING_KINDS + HOLDING_KINDS))):
            d.status = "superseded"
        for job in s.scalars(select(ScheduledJob).where(ScheduledJob.case_id == case_id, ScheduledJob.status == "pending")):
            job.status = "cancelled"
    _note(athena, case_id, why)
    athena.db.audit(athena.config.organization_id, source, "case.closed_from_helpdesk", case_id, reason=why, kind=kind)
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
    skipped: int = 0  # no customer message to open a case with, no longer open when read, or taken in meanwhile
    passed: int = 0  # not read again: skipped or failed before and unchanged since (_Passed)
    others: int = 0  # left to their owner: assigned to someone the connection's `assignees` leaves out (#168)
    errors: int = 0
    reopened: int = 0  # of `brought`, cases the check had closed as deleted, moved or merged, open again
    busy: str | None = None  # another bring-in holds the lease (_lease): who, and since when
    slowed: bool = False  # FreeScout asked to slow down (a 429) and a connection stopped: tried again later (`tick`)
    mailboxes: dict[str, dict[str, Any]] = field(default_factory=dict)  # "<connector>:<mailbox>" -> its counts
    mark: str | None = field(default=None, repr=False)  # the mark of the last ticket left UNFINISHED
    owner: int | None = field(default=None, repr=False)  # the owner of the last ticket left to its OWNER

    def summary(self) -> dict[str, Any]:
        return {"brought_in": len(self.brought), "reopened": self.reopened, "left": self.left, "skipped": self.skipped,
                "passed": self.passed, "errors": self.errors, **({"others": self.others} if self.others else {}),
                **({"busy": self.busy} if self.busy else {})}


class LeaseLost(RuntimeError):
    """Another process took the bring-in's lease over (this one stalled past LEASE): this one stops."""


# What _bring_in_one made of a ticket. DROPPED: a half-built case a person closed meanwhile, left as they left it. OWNER:
# assigned to someone the connection's `assignees` leaves out, by its read.
BROUGHT, PASS, FAILED, UNFINISHED, RACED, DROPPED, OWNER = "brought", "pass", "failed", "unfinished", "raced", "dropped", "owner"


def _owner(conv: dict[str, Any]) -> int | None:
    from .connectors.freescout import owner_id

    return owner_id(conv)


def _takes(conn: Any, conv: dict[str, Any]) -> bool:
    """Whether the connection works this ticket by its owner (setting `assignees`, #168): the poll's own rule, so an
    owner FreeScout doesn't name is taken."""
    return not hasattr(conn, "takes") or bool(conn.takes(_owner(conv)))


@dataclass
class _Passed:
    """Tickets a bring-in read and didn't bring in, so the next pass doesn't spend its cap on them again (issue #180):
    one with no customer message, or no longer open, is read again only once FreeScout shows it changed (`updatedAt`);
    one whose read failed waits FAIL_WAIT, doubling each time. A first message that didn't land is finished on a later
    pass (`unfinished`). Kept per connection in the key-value table; tickets gone from their mailbox's listing are
    dropped, and no more than PASSED_MAX are kept."""

    athena: Athena
    conn: Any
    dry_run: bool
    seen: dict[str, dict[str, Any]] = field(default_factory=dict)
    unfinished: dict[str, dict[str, Any]] = field(default_factory=dict)
    listed: dict[str, set[str]] = field(default_factory=dict)  # mailbox -> the tickets its listing showed this pass

    @classmethod
    def load(cls, athena: Athena, conn: Any, dry_run: bool) -> _Passed:
        kept = athena.db.kv_get(NS, f"passed:{conn.name}") or {}
        return cls(athena, conn, dry_run, dict(kept.get("seen") or {}), dict(kept.get("unfinished") or {}))

    def skip(self, row: dict[str, Any]) -> bool:
        """Whether this listed ticket is left alone this pass."""
        got = self.seen.get(row["id"]) or self.unfinished.get(row["id"])
        if got is None:
            return False
        if "owner" in got:
            # Left to its owner by its read: read again once it changes, or once the setting takes that owner in (a
            # change of `assignees` doesn't move `updatedAt`), or the listing names another owner (FreeScout may give
            # no `updatedAt`, or a new owner in the same second). A ticket with no such time is read each pass.
            return self.left_to_owner(row) and got.get("u") is not None and got.get("u") == row.get("updatedAt")
        if got.get("next") is not None:
            return time.time() < float(got["next"])
        return got.get("u") is not None and got.get("u") == row.get("updatedAt")

    def left_to_owner(self, row: dict[str, Any]) -> bool:
        """Whether this listed ticket is, as far as is known, someone's the connection leaves out: its read said so, the
        setting still leaves that owner out, and the listing names no other owner."""
        got = self.seen.get(row["id"]) or self.unfinished.get(row["id"]) or {}
        if "owner" not in got or not hasattr(self.conn, "takes") or self.conn.takes(got["owner"]):
            return False
        return (listed := _owner(row)) is None or listed == got["owner"]

    def note(self, row: dict[str, Any], box: str, outcome: str, mark: str | None, owner: int | None = None) -> None:
        ref, was = row["id"], self.seen.get(row["id"]) or self.unfinished.get(row["id"]) or {}
        self.seen.pop(ref, None)
        self.unfinished.pop(ref, None)
        entry: dict[str, Any] = {"box": box, "u": row.get("updatedAt"), "at": time.time()}
        if outcome == OWNER:
            entry["owner"] = owner
            if was.get("mark"):  # a half-built case: finished if its ticket comes back to someone on the list
                entry.update(mark=was["mark"], told=was.get("told"))
                self.unfinished[ref] = entry
            else:
                self.seen[ref] = entry
        elif outcome == PASS:
            self.seen[ref] = entry
        elif outcome in (FAILED, UNFINISHED):
            fails = int(was.get("fails") or 0) + 1
            entry.update(fails=fails, next=time.time() + min(FAIL_WAIT * 2 ** (fails - 1), FAIL_WAIT_MAX))
            if outcome == UNFINISHED or (outcome == FAILED and was.get("mark")):
                # A half-built case keeps its mark through a failed read too, so a later pass still finishes it.
                entry["mark"] = (mark if outcome == UNFINISHED else None) or was.get("mark")
                self.unfinished[ref] = entry
            else:
                self.seen[ref] = entry
        # BROUGHT and RACED: nothing to remember

    def mark_of(self, ref: str) -> str | None:
        return (self.unfinished.get(ref) or {}).get("mark")

    def save(self) -> None:
        if self.dry_run:
            return

        def kept(d: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
            out = {k: v for k, v in d.items() if v.get("box") not in self.listed or k in self.listed[v["box"]]}
            newest = sorted(out.items(), key=lambda kv: float(kv[1].get("at") or 0), reverse=True)[:PASSED_MAX]
            return dict(newest)

        self.athena.db.kv_set(NS, f"passed:{self.conn.name}", {"seen": kept(self.seen), "unfinished": kept(self.unfinished)})


@dataclass
class _Known:
    id: str
    open: bool
    closed: str | None  # helpdesk.closed_by_check


def _bring_in_connectors(athena: Athena) -> list[Any]:
    return [c for c in _connectors(athena) if hasattr(c, "open_conversations")]


# Issue #180: why a freescout-mcp connection's open tickets aren't brought in. Shown on the Health page, the FreeScout
# settings page and by `athena sync helpdesk --missing`, so the bring-in never skips a connection without a word.
NOT_BROUGHT_IN = ("Open tickets from before it was connected aren't brought in: freescout-mcp can't list a mailbox's open "
                  "tickets yet. Its own check takes in conversations in its folders as they change. Connect FreeScout "
                  "through its API module to bring in the rest.")


def not_brought_in(athena: Athena) -> list[str]:
    """The FreeScout connections the bring-in leaves alone (a freescout-mcp one has no listing of open tickets), by name."""
    return [c.name for c in _connectors(athena) if not hasattr(c, "open_conversations")]


def _latest_cases(athena: Athena, source: str, refs: list[str]) -> dict[str, _Known]:
    """Each conversation's latest case, if it has one."""
    out: dict[str, _Known] = {}
    with athena.db.session() as s:
        for i in range(0, len(refs), 500):
            for case in s.scalars(select(Case).where(Case.source == source, Case.thread_ref.in_(refs[i:i + 500]))
                                  .order_by(Case.created_at)):
                out[str(case.thread_ref)] = _Known(case.id, case.status in OPEN_STATUSES, closed_by_check(case))
    return out


def _wanted(known: _Known | None) -> bool:
    """A ticket open in the helpdesk to bring in: no case yet, or its case was closed by the check as deleted, moved or
    merged (that close is undone). A case closed any other way stays closed: a new message from the customer reopens it,
    as it always does."""
    return known is None or (not known.open and known.closed in REOPENS)


def _me() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


LEASE_KEY = "bring_in_lease"


def _lease_row(athena: Athena) -> tuple[dict[str, Any], Any]:
    """The lease as it stands, with the row's version (its updated_at; None when there is no row yet)."""
    with athena.db.session() as s:
        row = s.get(KV, (NS, LEASE_KEY))
        return (dict(row.value or {}) if row is not None else {}), (row.updated_at if row is not None else None)


def _lease_write(athena: Athena, version: Any, value: dict[str, Any]) -> bool:
    """Write the lease only if nobody wrote it since it was read (compare and set on the row's updated_at), so two
    processes taking it at the same moment can't both think they hold it. False: someone else wrote it first."""
    try:
        with athena.db.session() as s:
            if version is None:
                s.add(KV(namespace=NS, key=LEASE_KEY, value=value))
                s.flush()
                return True
            done = s.execute(update(KV).where(KV.namespace == NS, KV.key == LEASE_KEY, KV.updated_at == version)
                             .values(value=value, updated_at=now()))
            return bool(done.rowcount)
    except IntegrityError:  # the other process made the row first
        return False


def _holder(held: dict[str, Any]) -> str:
    return f"{held.get('by') or 'another run'} since " \
           f"{time.strftime('%H:%M', time.localtime(float(held.get('since') or held.get('at') or time.time())))}"


def _lease(athena: Athena, take: bool) -> str | None:
    """One bring-in at a time across processes (the server's daily pass and `athena sync helpdesk --missing`), so two
    don't read and take in the same tickets side by side. Returns who holds it when that is someone else. A lease not
    renewed for LEASE seconds (its process died) is taken over."""
    held, version = _lease_row(athena)
    if held.get("by") not in (None, _me()) and time.time() - float(held.get("at") or 0) < LEASE:
        return _holder(held)
    if take:
        if not _lease_write(athena, version, {"by": _me(), "at": time.time(), "since": time.time()}):
            return _holder(_lease_row(athena)[0])  # another process took it between the read and the write
    elif held.get("by") == _me():
        _lease_write(athena, version, {})
    return None


def _renew(athena: Athena) -> None:
    """Keep the lease while the bring-in runs; stop when another process took it over meanwhile."""
    held, version = _lease_row(athena)
    if held.get("by") != _me() or not _lease_write(athena, version, {**held, "at": time.time()}):
        raise LeaseLost(f"{_lease_row(athena)[0].get('by') or 'nobody'} holds the bring-in's lease now")


async def bring_in(athena: Athena, *, mailbox: str | None = None, dry_run: bool = False, limit: int | None = None,
                   pace: float | None = None, connectors: list[Any] | None = None,
                   only: dict[str, set[str]] | None = None) -> BringInResult:
    """Open a case for each active or pending ticket, in the mailboxes the connection brings in, that Athena has none
    for. At most `limit` tickets are read; the rest wait for the next pass. A dry run writes nothing and only says
    which tickets it would bring in. `only` keeps a connector to some of its mailboxes (a first bring-in)."""
    result = BringInResult()
    if not dry_run:
        result.busy = _lease(athena, True)
        if result.busy is not None:
            log.warning("bring in: another run holds it (%s)", result.busy)
            return result
    try:
        reads = [0]
        for conn in connectors if connectors is not None else _bring_in_connectors(athena):
            try:
                await _bring_in_connector(athena, conn, result, reads, mailbox=mailbox, dry_run=dry_run, limit=limit,
                                          pace=pace, only=only)
            except RateLimited as e:
                log.warning("bring in: %s stopped for this pass: %s", conn.name, e)
                result.errors += 1
                result.slowed = True
    except LeaseLost as e:
        log.warning("bring in stopped: %s", e)
        result.errors += 1
    finally:
        if not dry_run:
            _lease(athena, False)
    return result


async def _bring_in_connector(athena: Athena, conn: Any, result: BringInResult, reads: list[int], *, mailbox: str | None,
                              dry_run: bool, limit: int | None, pace: float | None,
                              only: dict[str, set[str]] | None) -> None:
    gap = pace if pace is not None else float(conn.setting("pace_seconds", 0.25) or 0)
    if dry_run:  # the cached mailbox list, or FreeScout's, without keeping it: a dry run writes nothing
        cached = (athena.db.kv_get("connections", f"freescout:{conn.name}") or {}).get("mailboxes") or {}
        names = {str(k): str(v) for k, v in cached.items()} or await _listed(conn)
    else:
        names = await conn.mailbox_names()
        if hasattr(conn, "users"):  # teammates' names, so a brought-in reply is put to the right person
            try:
                await conn.users()
            except Exception as e:  # noqa: BLE001 - the replies still come in, unnamed
                log.warning("bring in: %s users didn't read: %s", conn.name, e)
    boxes = conn.mailboxes_brought_in(names)
    if mailbox is not None:
        boxes = [b for b in boxes if b == str(mailbox)]
    if only is not None:
        boxes = [b for b in boxes if b in only.get(conn.name, set())]
    counts = dict(athena.db.kv_get(NS, f"open:{conn.name}") or {})
    passed = _Passed.load(athena, conn, dry_run)
    lost = False
    try:
        for i, box in enumerate(boxes):
            if limit is not None and reads[0] >= limit:
                break  # the cap is used: the other mailboxes are listed on a later pass
            if i and gap:
                await asyncio.sleep(gap)
            try:
                rows, complete = await conn.open_conversations(box, careful=_careful)
            except RateLimited:
                raise
            except Exception as e:  # noqa: BLE001 - one mailbox failing never stops the rest
                log.warning("bring in: listing %s mailbox %s failed: %s", conn.name, box, e)
                result.errors += 1
                continue
            if not dry_run:  # a listing can be long (many pages, a slow helpdesk): renewed after it too, not only a read
                _renew(athena)
            if complete:
                passed.listed[box] = {row["id"] for row in rows}
            # Someone else's tickets (`assignees`, #168) are never read, cost none of the cap, and aren't counted as open
            # tickets missing a case. A half-built case among them takes nothing more in (_hold_for_owner).
            theirs = [row for row in rows if not _takes(conn, row)]
            rows = [row for row in rows if _takes(conn, row)]
            result.others += len(theirs)
            if not dry_run:
                for row in theirs:
                    if (finishing := passed.mark_of(row["id"])) is not None:
                        _hold_for_owner(athena, conn, passed, row, box, finishing, _owner(row))
            entry = {"name": names.get(box) or f"Mailbox {box}", "open": len(rows), "others": len(theirs),
                     "complete": complete, "at": now().isoformat() + "Z"}
            refs = [row["id"] for row in rows]
            known = _latest_cases(athena, conn.name, refs)
            poll = _poll_reach(athena, conn, box)
            try:
                for row in rows:
                    ref = row["id"]
                    finishing = passed.mark_of(ref)
                    if finishing is None and (not _wanted(known.get(ref)) or (hasattr(conn, "merged") and conn.merged(row))):
                        continue
                    if finishing is None and ref not in known and _left_to_poll(poll, row):
                        # The poll has yet to reach it: it takes it in as a live ticket, notices and all. Not a ticket
                        # whose case the check closed: only the bring-in undoes that close (_reopen), the poll never does.
                        continue
                    if passed.skip(row):
                        result.passed += 1
                        continue
                    number = str(row.get("number") or ref)
                    if limit is not None and reads[0] >= limit:
                        result.left += 1
                        continue
                    if dry_run:
                        reads[0] += 1
                        result.brought.append(number)
                        continue
                    # Looked up again just before the read: a poll may have taken the ticket in meanwhile.
                    now_known = _latest_cases(athena, conn.name, [ref]).get(ref)
                    if finishing is None and not _wanted(now_known):
                        result.skipped += 1
                        continue
                    reads[0] += 1
                    try:
                        outcome = await _bring_in_one(athena, conn, ref, names, result,
                                                      None if finishing else now_known, mark_at=finishing)
                        if outcome == BROUGHT:
                            result.brought.append(number)
                        passed.note(row, box, outcome, result.mark, result.owner)
                        if outcome == OWNER and finishing is not None:
                            _hold_for_owner(athena, conn, passed, row, box, finishing, result.owner)
                    finally:
                        _renew(athena)
                        if gap:
                            await asyncio.sleep(gap)
            finally:
                # A ticket whose read found it someone else's, the listing not saying so, counts with theirs too.
                owned = {row["id"] for row in rows if passed.left_to_owner(row)}
                entry["open"], entry["others"] = len(rows) - len(owned), len(theirs) + len(owned)
                after = _latest_cases(athena, conn.name, refs)
                entry["with_case"] = sum(1 for ref in refs if ref not in owned and (k := after.get(ref)) is not None and k.open)
                result.mailboxes[f"{conn.name}:{box}"] = entry
                counts[box] = entry
    except LeaseLost:
        lost = True
        raise
    finally:
        stopped: LeaseLost | None = None
        if not lost and not dry_run:  # held up since the last renewal: checked once more before anything is written
            try:
                _renew(athena)
            except LeaseLost as e:
                stopped, lost = e, True
        if not lost:  # the process that took the lease over keeps its own memory: this one writes nothing more
            passed.save()
            if not dry_run and result.mailboxes:
                athena.db.kv_set(NS, f"open:{conn.name}", counts)
    if stopped is not None:
        raise stopped  # the whole bring-in stops (bring_in), the other connections too


def _hold_for_owner(athena: Athena, conn: Any, passed: _Passed, row: dict[str, Any], box: str, mark_at: str,
                    owner: int | None) -> None:
    """A half-built case whose ticket went to someone the connection's `assignees` leaves out (#168): the bring-in takes
    nothing more in for it, and the case comes off the queue (no wait, no attention), so no draft is run for a ticket
    that is someone else's. What it holds stays. It is finished if the ticket comes back to someone on the list.
    Audited as `case.bring_in_dropped`, once per owner."""
    ref = row["id"]
    was = passed.unfinished.get(ref) or {}
    kept = {k: v for k, v in was.items() if k != "next"}
    passed.unfinished[ref] = {**kept, "box": box, "u": row.get("updatedAt"), "at": time.time(), "mark": mark_at, "owner": owner}
    case_id = None
    with athena.db.session() as s:
        case = s.scalars(select(Case).where(Case.source == conn.name, Case.thread_ref == ref)
                         .order_by(Case.created_at.desc())).first()
        if case is not None and ((case.meta or {}).get(BROUGHT_IN) or {}).get("at") == mark_at:
            case_id = case.id
            if case.status in OPEN_STATUSES and (case.waiting_since is not None or case.needs_attention):
                case.waiting_since, case.needs_attention = None, False
            if not (mark := (case.meta or {}).get(BROUGHT_IN) or {}).get(HELD):
                # So the cleared wait doesn't read as the team having answered: no alert, nudge or quest for it.
                case.meta = {**(case.meta or {}), BROUGHT_IN: {**mark, HELD: True}}
    if was.get("told") == owner:  # once per owner, however often the case came back on the queue meanwhile
        return
    passed.unfinished[ref]["told"] = owner
    athena.db.audit(athena.config.organization_id, conn.name, "case.bring_in_dropped", case_id, ticket=ref, owner=owner,
                    why="the ticket is assigned to someone the connection's assignees setting leaves out: nothing more is "
                        "taken in, and the case is off the queue until the ticket is back with someone on the list")


def _poll_reach(athena: Athena, conn: Any, box: str) -> list[tuple[str, set[str]]] | None:
    """Where the mailbox's poll has reached (its cursor, or the one kept for all mailboxes from when FreeScout listed
    none: the FreeScout time of the newest change it read, and the tickets changed in that second), while a poll is coming: it runs at least twice in POLL_WAIT and its last run, within
    POLL_WAIT, went fine. None otherwise: nothing is left to a poll that isn't coming (it is off, failing or rare)."""
    if 2 * float(getattr(conn, "poll_seconds", 60) or 60) > POLL_WAIT or not hasattr(conn, "cursor"):
        return None
    last = athena.db.kv_get("connector_poll", conn.name) or {}
    ran = parse_time(last.get("at"))
    if not last.get("ok") or ran is None or (now() - ran).total_seconds() > POLL_WAIT:
        return None
    state = conn.cursor("mailboxes", {}) or {}
    return [(str(mark["since"]), {str(i) for i in mark.get("ids") or []})
            for mark in [state.get(box) or state.get("*") or {}] if mark.get("since")] or None


def _left_to_poll(reach: list[tuple[str, set[str]]] | None, row: dict[str, Any]) -> bool:
    """An active ticket FreeScout created or changed after where the poll has reached: the poll reads it next and takes
    it in as a live ticket, with its notices (a customer writing on an old ticket too). Both sides are FreeScout's own
    times. For no more than POLL_WAIT after that change, by Athena's clock: one the poll hasn't read by then is the
    bring-in's. A pending ticket is never left: the poll reads none it has no case for. One with no readable time
    isn't either."""
    if reach is None or str(row.get("status") or "").lower() != "active":
        return False
    times = [t for key in ("createdAt", "updatedAt") if (t := parse_time(row.get(key))) is not None]
    if not times or (now() - max(times)).total_seconds() >= POLL_WAIT:
        return False
    newest = max(times)
    for since, ids in reach:
        reached = parse_time(since)
        if reached is not None and (newest > reached or (newest == reached and str(row["id"]) not in ids)):
            return True
    return False


async def _listed(conn: Any) -> dict[str, str]:
    try:
        return await conn.list_mailboxes()
    except Exception:  # noqa: BLE001 - the ticked mailboxes still work without names
        return {}


def _reopen(athena: Athena, conn: Any, case_id: str, conv: dict[str, Any], mark: dict[str, Any]) -> str | None:
    """Undo the check's close of a case whose ticket is open again in a mailbox brought in: the ticket was restored,
    moved back, or unmerged. The case comes back marked as brought in, so nothing goes to the customer for the wait
    that was already there; an internal note and the audit say why. Returns the close it undid, or None."""
    with athena.db.session() as s:
        case = s.get(Case, case_id)
        kind = closed_by_check(case) if case is not None else None
        if case is None or kind not in REOPENS:
            return None
        case.status, case.resolved_at, case.closed_at = "investigating", None, None
        case.meta = {**{k: v for k, v in (case.meta or {}).items() if k != CLOSED_BY_CHECK}, BROUGHT_IN: mark}
        box = str(conv.get("mailboxId") or "")
        if box:
            case.mailbox_id, case.mailbox = box[:40], (conn.mailbox_name(box) or case.mailbox or f"Mailbox {box}")[:200]
        case.last_activity_at = now()
    _note(athena, case_id, f"its ticket is open again in the helpdesk (it was closed here as {kind})", verb="Reopened")
    athena.db.audit(athena.config.organization_id, conn.name, "case.reopened_from_helpdesk", case_id,
                    ticket=str(conv.get("id") or ""), was=kind)
    return kind


def _closed_meanwhile(athena: Athena, conn: Any, cid: str, mark_at: str) -> tuple[str, str] | None:
    """The half-built case this pass would finish, when a person closed or resolved it meanwhile: (its id, its status).
    Finishing it would take its later messages in, and a message reopens a closed case; the bring-in never does that."""
    with athena.db.session() as s:
        case = s.scalars(select(Case).where(Case.source == conn.name, Case.thread_ref == cid)
                         .order_by(Case.created_at.desc())).first()
        if case is None or ((case.meta or {}).get(BROUGHT_IN) or {}).get("at") != mark_at or case.status in OPEN_STATUSES:
            return None
        return case.id, case.status


async def _bring_in_one(athena: Athena, conn: Any, cid: str, names: dict[str, str], result: BringInResult,
                        known: _Known | None = None, *, mark_at: str | None = None) -> str:
    """Read one ticket and take it in the way a poll would, marked as brought in so nothing goes to the customer for
    it (helpdesk.brought_in_wait). Then it waits on whoever has to speak next: the customer when the team spoke last.
    `known` is the case the check had closed as deleted, moved or merged: it is reopened instead of a new one.
    `mark_at` finishes a ticket whose first message didn't land on an earlier pass, with that pass's mark. Returns
    BROUGHT, PASS (not one to bring in as it stands), FAILED (the read failed or said not found), UNFINISHED, RACED,
    DROPPED (the case to finish was closed meanwhile) or OWNER (someone else's, by `assignees`)."""
    try:
        conv = await _careful(lambda: conn.read_strictly(cid)) if hasattr(conn, "read_strictly") \
            else await conn.read_conversation(cid)
    except RateLimited:
        raise
    except Exception as e:  # noqa: BLE001 - a later pass tries again
        log.warning("bring in: reading %s %s failed: %s", conn.name, cid, e)
        result.errors += 1
        return FAILED
    if conv is None:
        # Listed as open a moment ago, now "not found": deleted meanwhile, or a helpdesk answering wrongly for a while.
        # Read again after FAIL_WAIT like a failed read, rather than remembered as passed until it changes.
        log.warning("bring in: %s %s was listed but its read said not found", conn.name, cid)
        result.errors += 1
        return FAILED
    wanted = conn.mailboxes_brought_in(names) if hasattr(conn, "mailboxes_brought_in") else None
    if str(conv.get("status") or "").lower() not in ("active", "pending") \
            or str(conv.get("state") or "published").lower() != "published" or (hasattr(conn, "merged") and conn.merged(conv)) \
            or (wanted is not None and str(conv.get("mailboxId") or "") not in wanted):  # moved since it was listed
        result.skipped += 1
        return PASS
    if not _takes(conn, conv):  # given to someone the connection leaves out since it was listed (#168)
        result.others += 1
        result.owner = _owner(conv)
        return OWNER
    # Hidden or deleted customer threads are no message to take in, and no sign the customer spoke last.
    conv = conn.published_only(conv) if hasattr(conn, "published_only") else conv
    mark = {"at": mark_at or now().isoformat()}
    at = parse_time(mark["at"]) or now()
    # A fresh `seen` and no `reported`: the poll's own cursors stay as they are; intake skips anything taken in twice.
    events = conn.conversation_events(conv, {}, None, names=names)
    if not any(e.event_type == "case.message.received" for e in events):
        result.skipped += 1  # the team wrote first and the customer never answered: no message to open a case with
        return PASS
    # The helpdesk's time of the newest customer message read in now: one it dates later, however it arrives, is the
    # customer writing after the bring-in (helpdesk.note_wrote_after). A pass that finishes a case leaves the mark its
    # first pass made as it is; only if that case isn't there yet does this mark make it, from what was there by then.
    said = [t for e in events if e.event_type == "case.message.received" and (t := parse_time(e.payload.get("at")))
            and (mark_at is None or t <= at)]
    if said:
        mark[NEWEST_READ] = max(said).isoformat()
    untimed = [str(e.payload.get("external_message_id")) for e in events if e.event_type == "case.message.received"
               and e.payload.get("external_message_id") and parse_time(e.payload.get("at")) is None]
    if untimed:  # no time to tell them by: their ids say they were read in (helpdesk.stored_before)
        mark[UNTIMED_READ] = untimed[-UNTIMED_KEEP:]
    # The highest id of those read in, the same ones as above: FreeScout numbers threads as they are written, so a
    # customer message with a higher id came after, whatever time either clock gives it (helpdesk.LAST_READ).
    read = [int(key) for e in events if e.event_type == "case.message.received"
            and (key := str(e.payload.get("external_message_id") or "")).isdigit()
            and (mark_at is None or key in untimed or ((t := parse_time(e.payload.get("at"))) is not None and t <= at))]
    if read:
        mark[LAST_READ] = str(max(read))
    if mark_at is not None and (closed := _closed_meanwhile(athena, conn, cid, mark_at)) is not None:
        athena.db.audit(athena.config.organization_id, conn.name, "case.bring_in_dropped", closed[0], ticket=cid,
                        status=closed[1], why="the case was closed before the bring-in finished it")
        result.skipped += 1
        return DROPPED
    reopened = None
    if known is not None and (reopened := _reopen(athena, conn, known.id, conv, mark)) is None:
        result.skipped += 1  # changed meanwhile: reopened by a message, or closed by a person
        return RACED
    opened = False
    for ev in events:
        first = ev.event_type == "case.message.received" and not opened
        ev.payload["bring_in"] = True  # old messages read in, not the customer writing after the bring-in (events.py)
        if first:
            ev.payload["case_meta"] = {BROUGHT_IN: mark}
        taken = await athena.ingest(ev)
        if first:
            opened = True
            if getattr(taken, "failed", False):
                # Intake keeps the message and retries it, and its case comes with this mark; the team's replies and
                # the status come when a later pass finishes the ticket with the same mark.
                result.errors += 1
                result.mark = mark["at"]
                return UNFINISHED
    with athena.db.session() as s:
        case = s.scalars(select(Case).where(Case.source == conn.name, Case.thread_ref == cid)
                         .order_by(Case.created_at.desc())).first()
        if case is None:
            result.errors += 1
            result.mark = mark["at"]
            return UNFINISHED
        if ((case.meta or {}).get(BROUGHT_IN) or {}).get("at") != mark["at"]:
            result.skipped += 1  # another process took this ticket in meanwhile: its case is its own
            return RACED
        if (held := (case.meta or {}).get(BROUGHT_IN) or {}).get(HELD):  # back with someone on the list
            case.meta = {**(case.meta or {}), BROUGHT_IN: {k: v for k, v in held.items() if k != HELD}}
        if case.status in OPEN_STATUSES:
            spoke_last = conn.customer_spoke_last(conv) if hasattr(conn, "customer_spoke_last") else case.waiting_since is not None
            if spoke_last and (case.waiting_since is None or reopened is not None):
                # The wait as the threads show it (the customer's first message after the team's last reply), as a poll
                # reads it; only when that message has no time, the ticket's own, then now.
                waits = conn.customer_waits_since(conv) if hasattr(conn, "customer_waits_since") else None
                case.waiting_since = waits or case.waiting_since or parse_time(conv.get("createdAt")) or at
            if not spoke_last:  # the team spoke last: the customer has the next word
                case.status, case.needs_attention, case.waiting_since = "awaiting_customer", False, None
            else:  # the customer spoke last: the team owes an answer, whatever the helpdesk's status says
                if case.status == "awaiting_customer":
                    case.status = "new" if reopened is None else "investigating"
                case.needs_attention = True
        # The wait that was there when Athena brought the ticket in is the person's to answer, even when the helpdesk's
        # clock runs ahead of Athena's (its times aren't clamped to now): the mark is never earlier than that wait. Only
        # on the first pass: when a later pass finishes the case, a later wait is a new one (the customer wrote again),
        # and what the mark already says (wrote_after) stays.
        if mark_at is None and case.waiting_since is not None and case.waiting_since > at:
            had = (case.meta or {}).get(BROUGHT_IN)
            case.meta = {**(case.meta or {}), BROUGHT_IN: {**(had if isinstance(had, dict) else {}), "at": case.waiting_since.isoformat()}}
        elif mark_at is not None and case.waiting_since is not None and case.waiting_since > at:
            # A pass that finishes the case keeps the first pass's mark. A wait the threads date after it is still the
            # one from before when the customer hasn't written since (by the message's id, helpdesk.LAST_READ): the
            # helpdesk's clock runs ahead, or intake's retry stored the message at its own time.
            had = (case.meta or {}).get(BROUGHT_IN)
            if isinstance(had, dict) and not had.get(WROTE_AFTER) and (made := parse_time(had.get("at"))) is not None:
                case.waiting_since = min(case.waiting_since, made)
        case_id, status, waiting = case.id, case.status, case.waiting_since is not None
    if reopened is not None:
        result.reopened += 1
    athena.db.audit(athena.config.organization_id, conn.name, "case.brought_in", case_id, ticket=cid,
                    number=str(conv.get("number") or ""), status=status, customer_waiting=waiting,
                    **({"reopened_from": reopened} if reopened else {}), **({"finished": True} if mark_at else {}))
    return BROUGHT


def _first_bring_in_due(athena: Athena) -> dict[str, set[str]]:
    """Mailboxes brought in that haven't had their open tickets brought in yet, per connector."""
    due: dict[str, set[str]] = {}
    retry_after = time.time() - FIRST_RETRY
    for conn in _bring_in_connectors(athena):
        swept = athena.db.kv_get(NS, f"swept:{conn.name}") or {}
        boxes = {b for b in conn.mailboxes_brought_in()
                 if not (swept.get(b) or {}).get("done") and float((swept.get(b) or {}).get("tried") or 0) < retry_after}
        if boxes:
            due[conn.name] = boxes
    return due


def _mark_swept(athena: Athena, result: BringInResult, due: dict[str, set[str]] | None = None) -> None:
    """A mailbox whose open tickets were listed has had its first bring-in; one that failed is tried again later."""
    tried = time.time()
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
    listing was read; what the cap left out comes with the daily pass. One that fails is tried again in an hour."""
    try:
        result = await bring_in(athena, limit=DAILY_LIMIT, only=due)
    except Exception:  # noqa: BLE001 - FIRST_RETRY tries again
        log.exception("first bring-in failed")
        result = BringInResult(errors=1)
    _mark_swept(athena, result, due)
    if result.slowed:  # every bring-in waits ten minutes, then one pass for all mailboxes (`tick`); Health says why
        athena.db.kv_set(NS, "bring_in_due", time.time() + BUSY_RETRY)
        athena.db.kv_set(NS, "last", {**(athena.db.kv_get(NS, "last") or {}), "slowed": True})
    athena.db.audit(athena.config.organization_id, "athena", "helpdesk.brought_in", None,
                    mailboxes=sorted(f"{c}:{b}" for c, bs in due.items() for b in bs), **result.summary())
    return result.summary()


# ----- once a day, for open cases ---------------------------------------------------------------------------------------


async def daily(athena: Athena) -> dict[str, Any]:
    started = now()
    athena.db.kv_set(NS, "daily", started.date().isoformat())
    try:
        if _open_tickets(athena):
            # Issue #180: the same cap covers both. Cases first, leaving a share for tickets Athena has no case for yet.
            result = await sync(athena, open_only=True, limit=DAILY_LIMIT - BRING_IN_SHARE)
            last = {"at": started.isoformat() + "Z", "ok": True, **result.summary()}
            if result.slowed:
                # FreeScout asked to slow down: the bring-in waits too, and `tick` starts it a little later. Every
                # connection's waits, not only the one told to slow down; the retry is one pass for them all.
                last = {**_with_bring_in(last, BringInResult(), result.errors), "slowed": True}
                athena.db.kv_set(NS, "bring_in_due", time.time() + BUSY_RETRY)
            else:
                brought = await bring_in(athena, limit=max(DAILY_LIMIT - result.checked, BRING_IN_SHARE))
                last = {**_with_bring_in(last, brought, result.errors), **({"slowed": True} if brought.slowed else {})}
                _after_bring_in(athena, brought)
        else:
            result = await sync(athena, open_only=True, limit=DAILY_LIMIT)
            last = {"at": started.isoformat() + "Z", "ok": True, **result.summary()}
    except Exception as e:  # noqa: BLE001 - tomorrow's pass tries again
        log.exception("daily helpdesk sync failed")
        last = {"at": started.isoformat() + "Z", "ok": False, "error": f"{type(e).__name__}: {e}"[:300]}
    athena.db.kv_set(NS, "last", last)
    return last


def _with_bring_in(last: dict[str, Any], brought: BringInResult, sync_errors: int) -> dict[str, Any]:
    """The day's summary with the bring-in's counts. Both parts' errors are kept, each on its own and as a total."""
    out = {**last, **brought.summary()}
    out.update(errors=sync_errors + brought.errors, sync_errors=sync_errors, bring_in_errors=brought.errors)
    return out


def _after_bring_in(athena: Athena, brought: BringInResult) -> None:
    """A bring-in that found another one running is tried again a little later (`tick`), and audited; one that ran
    marks the mailboxes it listed as swept. One FreeScout asked to slow down is tried again a little later too."""
    if brought.busy is None:
        athena.db.kv_set(NS, "bring_in_due", time.time() + BUSY_RETRY if brought.slowed else None)
        _mark_swept(athena, brought)
        return
    athena.db.kv_set(NS, "bring_in_due", time.time() + BUSY_RETRY)
    athena.db.audit(athena.config.organization_id, "athena", "helpdesk.bring_in_busy", None, held_by=brought.busy,
                    retry_in_minutes=BUSY_RETRY // 60)


def _bring_in_waits(athena: Athena) -> bool:
    """Whether the bring-in was put off until later (FreeScout asked to slow down, or another one was running): a
    mailbox's first bring-in waits for that too."""
    due = athena.db.kv_get(NS, "bring_in_due")
    return due is not None and time.time() < float(due)


def _bring_in_due(athena: Athena) -> bool:
    due = athena.db.kv_get(NS, "bring_in_due")
    return due is not None and time.time() >= float(due)


async def bring_in_again(athena: Athena) -> dict[str, Any]:
    """The day's bring-in, again, after it found another one running. Its result goes into the day's summary."""
    try:
        brought = await bring_in(athena, limit=BRING_IN_SHARE)
    except Exception:  # noqa: BLE001 - tried again later
        log.exception("bring-in retry failed")
        athena.db.kv_set(NS, "bring_in_due", time.time() + BUSY_RETRY)
        return BringInResult(errors=1).summary()
    _after_bring_in(athena, brought)
    last = {k: v for k, v in (athena.db.kv_get(NS, "last") or {}).items() if k not in ("busy", "slowed")}
    last = _with_bring_in(last, brought, int(last.get("sync_errors", 0) or 0))
    athena.db.kv_set(NS, "last", {**last, "slowed": True} if brought.slowed else last)
    return brought.summary()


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
    elif _open_tickets(athena) and _bring_in_due(athena):
        # The put-off pass first: it lists every mailbox, a new one too, so one pass after the wait, not two in a row
        task = asyncio.create_task(bring_in_again(athena))
        state = "bringing in"
    elif _open_tickets(athena) and not _bring_in_waits(athena) and (due := _first_bring_in_due(athena)):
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
