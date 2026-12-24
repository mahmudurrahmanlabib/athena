"""Round 10: Athena keeps the state of a helpdesk conversation, not its text.

The helpdesk (FreeScout today) holds the conversation. Athena keeps who owns it, its status, when the customer started
waiting, and who replied when. Connectors report three things for every conversation:

- a customer wrote (`case.message.received`, as before)
- the team replied (`case.reply.sent`): no text, only who and when
- the status changed (`case.status.changed`): status, assignee, number, waiting since
- someone left an internal note (`case.note.added`, issue #87): with its text, kept as an internal message on the
  case, never a customer message or a team reply

This module holds what intake (events.py), sending (dispatch.py) and auto-send share about those: reading helpdesk
times, finding the Athena person behind a helpdesk user, and asking whether a teammate already answered.

A teammate's reply is stored as an outbound Message with an empty body (D1: Athena keeps no copy of the text). Athena's
own sends always carry their text, so `body == ""` on an outbound message with an external id is how a reply made in
the helpdesk is told apart from one Athena sent.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from .db import KV, Message

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from .db import Database

log = logging.getLogger("athena.helpdesk")

ATHENA = "athena"  # cases.last_reply_by when Athena sent the last reply


def parse_time(value: Any) -> datetime | None:
    """A helpdesk timestamp (ISO 8601, "Z" or an offset) as naive UTC, the way db.now() keeps times; None if unreadable."""
    if isinstance(value, datetime):
        return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC).replace(tzinfo=None) if parsed.tzinfo else parsed


def iso(value: datetime | None) -> str | None:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ") if value else None


def is_team_reply(m: Message) -> bool:
    """A reply a teammate made in the helpdesk (recorded without its text), not one Athena sent."""
    return m.direction == "outbound" and not (m.body or "") and bool(m.external_id)


def team_answered(s: Any, case_id: str, fallback: datetime) -> Message | None:
    """The reply a teammate made in the helpdesk after the customer's last message on this case, if any (session `s`).
    Then whatever Athena drafted for that message is already answered. Without a customer message, `fallback` (when
    the draft was written) is the line."""
    last_in = s.scalars(select(Message.created_at).where(Message.case_id == case_id, Message.direction == "inbound")
                        .order_by(Message.created_at.desc())).first()
    since = last_in or fallback
    rows = s.scalars(select(Message).where(Message.case_id == case_id, Message.direction == "outbound",
                                           Message.created_at >= since).order_by(Message.created_at))
    return next((m for m in rows if is_team_reply(m)), None)


def status_after(current: str, helpdesk_status: str | None) -> str | None:
    """The case status a helpdesk status leads to, or None when the case stays as it is.
    closed (or spam) there → closed here; pending there (waiting on the customer) → awaiting_customer; active there
    reopens a case that was resolved or closed here."""
    from .events import OPEN_STATUSES

    status = str(helpdesk_status or "").strip().lower()
    if status in ("closed", "spam"):
        return "closed" if current != "closed" else None
    if status == "pending":
        return "awaiting_customer" if current in OPEN_STATUSES and current != "awaiting_customer" else None
    if status == "active":
        return "investigating" if current in ("resolved", "closed") else None
    return None


BROUGHT_IN = "brought_in"  # case.meta: {"at"}, a ticket that was open before its mailbox was brought in (issue #180)


def brought_in_wait(case: Any) -> bool:
    """Whether the customer's current wait began before Athena brought the ticket in (helpdesk_sync.bring_in). Nothing
    automatic goes to the customer for that wait: no acknowledgment, no holding reply, no auto-send. A person answers
    it. Once the customer writes again after a reply, the new wait is an ordinary one. With no wait at all it says
    yes too, so a ticket brought in stays quiet until the customer starts a new wait."""
    mark = (getattr(case, "meta", None) or {}).get(BROUGHT_IN)
    if not isinstance(mark, dict):
        return False
    at = parse_time(mark.get("at"))
    waiting = getattr(case, "waiting_since", None)
    return at is None or waiting is None or waiting <= at


WROTE_AFTER = "wrote_after"  # in the brought-in mark: when the customer first wrote after the bring-in (events.py)
# In the brought-in mark: the helpdesk's time of the newest customer message the bring-in read in. A customer message
# the helpdesk dates later is a new word, whichever route stores it; helpdesk times are compared with helpdesk times,
# never with Athena's clock, which the helpdesk's may run ahead of.
NEWEST_READ = "newest"
# In the brought-in mark: the ids of customer messages the bring-in read in that have no time it can read. Those are
# old news by their id, since no time can say so (risk flags, stored_before).
UNTIMED_READ = "untimed"
# In the brought-in mark: the highest FreeScout thread id of a customer message the bring-in read in. FreeScout numbers
# threads in the order they are written, so a message with a higher id is one the bring-in never read: the customer
# writing again, whatever time either clock gives it. This decides first; the times above only for a mark without it.
LAST_READ = "last"


def _read_by_id(mark: dict[str, Any], external_id: str | None) -> bool | None:
    """Whether the bring-in read this customer message in, by its id; None when the mark can't tell that way."""
    if external_id is None:
        return None
    key = str(external_id)
    if key in (mark.get(UNTIMED_READ) or []):
        return True
    last = str(mark.get(LAST_READ) or "")
    return int(key) <= int(last) if key.isdigit() and last.isdigit() else None


HELD = "held_for_owner"  # in the brought-in mark: the bring-in left the half-built case's ticket to someone left out


def brought_in_quiet(case: Any) -> bool:
    """Whether the team hears nothing for each case about this ticket (issue #180): no first-response or stall alert,
    owner nudge, SLA digest line or approval card for a draft a background run wrote. Only while the customer still
    waits from before the bring-in and hasn't written since: once they write again, or the team has answered, the case
    alerts as any other. A case the bring-in left to an owner the connection's `assignees` leaves out (HELD) stays quiet
    while it is off the queue: its ticket is someone else's. brought_in_wait above decides what goes to the customer,
    and stays as it is."""
    mark = (getattr(case, "meta", None) or {}).get(BROUGHT_IN)
    waiting = getattr(case, "waiting_since", None)
    if isinstance(mark, dict) and mark.get(HELD) and waiting is None:
        return True  # left to an owner the connection leaves out: the wait was cleared for them, not answered
    if not isinstance(mark, dict) or mark.get(WROTE_AFTER) or waiting is None:
        return False
    at = parse_time(mark.get("at"))
    return at is None or waiting <= at


def plain_severity(case: Any) -> str | None:
    """How a person sees the severity of a ticket brought in already waiting whose customer hasn't written since (issue
    #180): a plain rating ("Sev 1") in a muted tone, never "Urgent" or the bad tone, since nothing about it is urgent yet.
    None for any other case: its usual words. None too for a customer case nobody has rated (no `severity_set_by`): it
    reads "Unrated" or its default's words, as before. The stored severity doesn't change; the model and integrations
    read it."""
    if not brought_in_quiet(case) or not getattr(case, "severity", None):
        return None
    if getattr(case, "kind", "customer") == "customer" and not getattr(case, "severity_set_by", None):
        return None  # unrated: never a rating it wasn't given
    return str(case.severity).upper().replace("SEV", "Sev ")


def wants_attention(case: Any) -> bool:
    """Whether a case reads as needing a person's attention now, wherever people see it (lists, counts, filters, the
    chat's /inbox): its flag is up, and it isn't a ticket brought in already waiting whose customer hasn't written since
    (issue #180). The background loop's own queue (Athena.attention_queue) still works such a case."""
    return bool(getattr(case, "needs_attention", False)) and not brought_in_quiet(case)


def note_wrote_after(case: Any, said: datetime | None, written: datetime, *, bring_in: bool,
                     external_id: str | None = None) -> None:
    """A customer message was stored on a brought-in case: when it is newer than anything the bring-in read in, the
    customer wrote after the bring-in, and from now on the case alerts the team as any other. `said` is the helpdesk's
    own time for the message (None when it gives none), `written` the stored one (never later than now), `bring_in`
    whether the bring-in itself read it (its first pass, an intake retry, or the pass that finishes a half-built case).
    By the message's id first (LAST_READ), so a live message in the same second as the newest one read in, or dated
    earlier by a helpdesk clock running behind, is still new."""
    mark = (case.meta or {}).get(BROUGHT_IN)
    if not isinstance(mark, dict) or mark.get(WROTE_AFTER):
        return
    newest = parse_time(mark.get(NEWEST_READ))
    if (read := _read_by_id(mark, external_id)) is not None:
        after = not read
    elif newest is not None and said is not None:
        after = said > newest
    else:  # a mark from before NEWEST_READ, or a message with no time: only a message the bring-in didn't read counts
        at = parse_time(mark.get("at"))
        after = not bring_in and at is not None and written > at
    if after:
        case.meta = {**(case.meta or {}), BROUGHT_IN: {**mark, WROTE_AFTER: written.isoformat()}}


def brought_in_at(case: Any) -> datetime | None:
    """When Athena brought this case's ticket in from the helpdesk (issue #180), or None for any other case."""
    mark = (getattr(case, "meta", None) or {}).get(BROUGHT_IN)
    return parse_time(mark.get("at")) if isinstance(mark, dict) else None


RESOLVED_UNSEEN = "resolved_unseen"  # in the brought-in mark: a background run resolved the case while it was still quiet


def resolved_unseen(case: Any) -> bool:
    """Whether a background run resolved this brought-in case while it was still quiet, with no person having acted on it
    since the bring-in (issue #180): no survey and no follow-up goes to its customer on the AI's word alone."""
    mark = (getattr(case, "meta", None) or {}).get(BROUGHT_IN)
    return isinstance(mark, dict) and bool(mark.get(RESOLVED_UNSEEN))


def clear_resolved_unseen(case: Any) -> None:
    """A person acted on the case (approved an answer that went out, or replied in the helpdesk): the survey and the
    follow-ups go as for any case resolved, from here on."""
    mark = (case.meta or {}).get(BROUGHT_IN)
    if isinstance(mark, dict) and RESOLVED_UNSEEN in mark:
        case.meta = {**case.meta, BROUGHT_IN: {k: v for k, v in mark.items() if k != RESOLVED_UNSEEN}}


SYNC_NS = "helpdesk_sync"  # where the helpdesk check and the bring-in keep what they remember (helpdesk_sync.NS)


def held_for_owner(s: Session, connector: str, ref: str | None, case: Any) -> bool:
    """Whether the bring-in left this brought-in case's ticket to an owner the connection's `assignees` leaves out
    while the case was still to be finished (helpdesk_sync._hold_for_owner, issue #180). A case intake's retry makes for
    it then stays off the queue: the ticket is someone else's to answer, until it comes back to someone on the list."""
    mark = (getattr(case, "meta", None) or {}).get(BROUGHT_IN)
    if not ref or not isinstance(mark, dict) or not mark.get("at"):
        return False
    row = s.get(KV, (SYNC_NS, f"passed:{connector}"))
    entry = (((row.value if row is not None else None) or {}).get("unfinished") or {}).get(str(ref)) or {}
    return "owner" in entry and entry.get("mark") == mark["at"]


def read_in_before(case: Any, said: datetime | None, external_id: str | None = None) -> bool:
    """Whether a customer message on a brought-in case is one the bring-in had already read (issue #180): by its id
    (LAST_READ, UNTIMED_READ), or for a mark without them, the helpdesk dates it no later than the newest message the
    bring-in read in (helpdesk time against helpdesk time, never Athena's clock). With no mark, or nothing to tell by,
    the message counts as new: it reopens and alerts as any other."""
    mark = (getattr(case, "meta", None) or {}).get(BROUGHT_IN)
    if isinstance(mark, dict) and (read := _read_by_id(mark, external_id)) is not None:
        return read
    newest = parse_time(mark.get(NEWEST_READ)) if isinstance(mark, dict) else None
    return newest is not None and said is not None and said <= newest


def stored_before(case: Any, stored: datetime, external_id: str | None = None) -> bool:
    """read_in_before for a message already stored, by its stored time (risk flags). That time is the helpdesk's, or
    Athena's clock when the helpdesk's ran ahead of it, so an old message's is never later than `newest`. A new message
    whose time was cut back that way is still caught: the first one set `wrote_after` (note_wrote_after, which had the
    helpdesk's time), and no new message is stored earlier than that. A message the bring-in read in with no time is
    known by its id (UNTIMED_READ): it was stored at Athena's time, after the mark."""
    mark = (getattr(case, "meta", None) or {}).get(BROUGHT_IN)
    if not isinstance(mark, dict):
        return False
    if (read := _read_by_id(mark, external_id)) is not None:  # by its id first, as note_wrote_after decides
        return read
    wrote = parse_time(mark.get(WROTE_AFTER))
    if wrote is not None and stored >= wrote:
        return False
    newest = parse_time(mark.get(NEWEST_READ)) or parse_time(mark.get("at"))  # a mark from before NEWEST_READ: its own time
    return newest is not None and stored <= newest


CLOSED_BY_CHECK = "closed_by_check"  # case.meta: {"reason", "why", "at"}, closed by the daily helpdesk check (issue #180)
NOBODY_TO_ASK = ("spam", "deleted", "moved", "merged")  # such a close invites no review: the ticket isn't one to rate


def closed_by_check(case: Any) -> str | None:
    """Why the helpdesk check closed this case (closed, spam, deleted, moved, merged), while that close still stands;
    None once it was reopened, or for a case it never closed."""
    mark = (getattr(case, "meta", None) or {}).get(CLOSED_BY_CHECK)
    closed_at = getattr(case, "closed_at", None)
    if not isinstance(mark, dict) or getattr(case, "status", None) != "closed" or closed_at is None:
        return None
    if mark.get("at") != closed_at.isoformat():
        return None  # closed again since, some other way
    return str(mark.get("reason") or "") or None


def helpdesk_users(db: Database, connector: str) -> dict[str, dict[str, str]]:
    """FreeScout's user list as the connector last read it: {user id: {"name", "email"}} (connectors/freescout.py)."""
    found = db.kv_get("connections", f"freescout:{connector}") or {}
    return {str(k): dict(v) for k, v in (found.get("users") or {}).items() if isinstance(v, dict)}


def person_for(db: Database, identity: Any, source: str, by: dict[str, Any] | None) -> str | None:
    """The Athena person behind a helpdesk user, or None.

    `by` is what the connector knows: {"external_user_id", "name", "email"}. In order:
    1. someone who connected their own FreeScout as that user (freescout_people.fs_user.id)
    2. an Athena account or reviewer with that email (the event's email, else the connector's cached user list)
    """
    by = by or {}
    ext = str(by.get("external_user_id") or "").strip()
    if ext:
        try:
            from .freescout_people import FreeScoutPerson

            with db.session() as s:
                for row in s.scalars(select(FreeScoutPerson)):
                    if str((row.fs_user or {}).get("id") or "") == ext:
                        return row.user_id
        except Exception:  # noqa: BLE001 - no freescout_people table (accounts off): fall back to the email
            log.debug("freescout_people not available for %s", ext)
    email = str(by.get("email") or "").strip().lower()
    if not email and ext:
        email = str(helpdesk_users(db, source).get(ext, {}).get("email") or "").strip().lower()
    if email and identity is not None:
        try:
            person = identity.find_by_email(email)
        except Exception:  # noqa: BLE001 - an identity provider without email lookup
            person = None
        if person is not None:
            return str(person.id)
    return None


def freescout_user_id(db: Database, connector: str, user_id: str | None) -> str | None:
    """The FreeScout user id of an Athena person, to send or assign as them (round 10), or None: the user they connected
    their own FreeScout as (freescout_people), else the FreeScout user with their account's email (the cached list)."""
    if not user_id:
        return None
    try:
        from .freescout_people import FreeScoutPerson

        with db.session() as s:
            row = s.get(FreeScoutPerson, user_id)
            if row is not None and (row.fs_user or {}).get("id") is not None:
                return str(row.fs_user["id"])
    except Exception:  # noqa: BLE001 - no freescout_people table (accounts off): fall back to the email
        log.debug("freescout_people not available for %s", user_id)
    try:
        from .db_accounts import User

        with db.session() as s:
            account = s.get(User, user_id)
            email = (account.email or "").strip().lower() if account is not None else ""
    except Exception:  # noqa: BLE001 - no accounts table
        email = ""
    if not email:
        return None
    return next((uid for uid, u in helpdesk_users(db, connector).items() if str(u.get("email") or "").strip().lower() == email), None)


def display_name(db: Database, source: str, by: dict[str, Any] | None) -> str:
    """How to name the helpdesk user who replied, for the case record."""
    by = by or {}
    name = str(by.get("name") or "").strip()
    if not name and by.get("external_user_id"):
        name = str(helpdesk_users(db, source).get(str(by["external_user_id"]), {}).get("name") or "").strip()
    return (name or f"{source} user {by.get('external_user_id') or ''}".strip())[:200]
