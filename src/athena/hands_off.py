"""One gate for "Athena leaves this ticket alone" (`features: {card_actions: true}`, off by default).

A person can tell Athena, from an approval card, to leave a ticket alone (card_actions.py): Skip means "I'll handle
this one myself", Snooze means "not now", "Leave open, no reply" means nothing needs saying, and "Someone else in
FreeScout" means a person Athena doesn't know has it. What they said is a hold on the case, and everything that would act on the
ticket by itself asks `reason` first:

- the loop: a held case leaves the queue like one nobody waits on (`sift`, Athena._worth_working);
- the automatic first reply (first_reply._one): a held ticket is neither taken nor greeted;
- auto-send (AutoSender.evaluate): no reply on a held ticket is scheduled to send itself, and one scheduled before
  the hold is not sent when it comes due. It waits for a person;
- the scheduled follow-ups after a resolution (Supervisor._run_job): none is drafted for a ticket a person handles
  themselves (a skip, `handled`). A snooze is "not now" about one draft and drops nothing that was scheduled;
- two notices that would nag about it: the daily "A draft is waiting" (Supervisor._stalled_cases) and the count of long
  waits (RiskFlags._long_waits).

A person who asks is not stopped by a hold. "Draft a reply" (Athena.queue_case) starts its run whatever the hold says,
and when that run cannot start at once the hold is lifted, so the loop writes the draft when it can (`lift`). A
reviewer who rejects a draft with a note has asked for a rework: the loop gives it its one run (`sift`).

When a hold ends (REASONS, one line each):
- skip: once the team has replied since. For a customer who was waiting for an answer when it was skipped, that is
  read from the waiting clock (cases.waiting_since), which only an answer stops, a teammate's in the helpdesk or an
  approved reply: what the customer writes meanwhile does not end the hold, and neither does an acknowledgment Athena
  sends by itself. When nobody was waiting (a follow-up was skipped), it ends once anything has gone out to the
  customer since. Also after SKIP_KEEP.
- snooze: at its time, or as soon as the customer writes again.
- no_reply: as soon as the customer writes again.
- assigned: when the conversation is no longer that person's in the helpdesk (`owner_changed`), or after ASSIGNED_KEEP.
- any hold: when the case is closed, or when a person lifts it (`lift`, audited as case.hold_lifted).
When an "assigned" hold ends, the case's note of who has it (HELPDESK_ASSIGNEE) goes with it.
A hold that has ended is let go of by whoever asks next. With the flag off no hold counts and none is touched.

Kept in kv namespace "hands_off", one entry per case: {"why", "by", "at", "until", "wait", "waiting"}, and "told" once
the audit log has the row that says the loop left the case alone. "wait" names the customer's last message when the
hold was set, "waiting" says whether they were waiting for an answer then.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, select

from . import rework
from .db import KV, Case, now
from .helpdesk import parse_time

if TYPE_CHECKING:
    from .runtime import Athena

FLAG = "card_actions"  # the flag of cards.py and card_actions.py: the holds come from the card's buttons
NS = "hands_off"
SKIP_KEEP = timedelta(days=7)  # a skip nobody followed up on ends by itself
ASSIGNED_KEEP = timedelta(days=7)  # and so does a ticket that was given to someone in the helpdesk
# On a case (meta): who it was given to in the helpdesk from a card, someone Athena doesn't know: {"id", "name"}.
HELPDESK_ASSIGNEE = "helpdesk_assignee"


@dataclass(frozen=True)
class Reason:
    """One reason to leave a case alone: whether a hold of this kind is over, and the sentence that says it stands."""

    over: Callable[[Case, dict[str, Any], datetime], bool]
    says: str  # with {name}, who asked, and {until}
    handled: bool = False  # the person handles the ticket themselves from here: what was scheduled for it is dropped too


def _skip_over(case: Case, entry: dict[str, Any], at: datetime) -> bool:
    since = parse_time(entry.get("at"))
    if since is None or at - since > SKIP_KEEP:
        return True
    if entry.get("waiting"):
        # The wait they were in is over: nobody waits now, or the wait they are in began after the skip. Only an answer
        # ends a wait, so an acknowledgment Athena sends by itself doesn't count, and a reply the helpdesk dates a moment
        # before the skip does (cases.last_outbound_at would say the opposite both times).
        return case.waiting_since is None or case.waiting_since > since
    return case.last_outbound_at is not None and case.last_outbound_at > since  # nobody was waiting: anything sent since


def _snooze_over(case: Case, entry: dict[str, Any], at: datetime) -> bool:
    from .runtime import _this_wait  # it imports this module

    until = parse_time(entry.get("until"))
    return until is None or at >= until or _this_wait(case) != entry.get("wait")


def _no_reply_over(case: Case, entry: dict[str, Any], at: datetime) -> bool:
    from .runtime import _this_wait  # it imports this module

    return _this_wait(case) != entry.get("wait")


def _assigned_over(case: Case, entry: dict[str, Any], at: datetime) -> bool:
    since = parse_time(entry.get("at"))
    return since is None or at - since > ASSIGNED_KEEP or not (case.meta or {}).get(HELPDESK_ASSIGNEE)


def owner_changed(case: Case, owner: dict[str, Any] | None = None) -> None:
    """Whoever owns the conversation in the helpdesk now is `owner` ({"external_user_id", ...}, None for nobody, or for
    someone who took it on in Athena). A ticket that was given to someone Athena doesn't know (HELPDESK_ASSIGNEE) and is
    no longer theirs loses that note, and with it the hold. In the caller's session."""
    kept = (case.meta or {}).get(HELPDESK_ASSIGNEE)
    if kept and str((owner if isinstance(owner, dict) else {}).get("external_user_id") or "") != str(kept.get("id")):
        case.meta = {k: v for k, v in (case.meta or {}).items() if k != HELPDESK_ASSIGNEE}


# Every reason a case can be held for. A new reason is one more line here.
REASONS: dict[str, Reason] = {
    "skip": Reason(_skip_over, "{name} said they handle this ticket themselves.", handled=True),
    "snooze": Reason(_snooze_over, "{name} snoozed this ticket until {until}."),
    "no_reply": Reason(_no_reply_over, "{name} said this ticket needs no reply.", handled=True),
    "assigned": Reason(_assigned_over, "{name} assigned this ticket to someone else in the helpdesk.", handled=True),
}


def hold(athena: Athena, case: Case, *, why: str, by: str, until: datetime | None = None) -> dict[str, Any]:
    """Athena leaves this case alone from now on, because `by` said so: `why` is a key of REASONS, `until` the time a
    snooze ends. One hold per case: a new one takes the place of the old. Returns the entry."""
    if why not in REASONS:
        raise ValueError(f"unknown reason to leave a case alone: '{why}'. Known: {', '.join(REASONS)}")
    from .runtime import _this_wait  # it imports this module

    entry = {"why": why, "by": by, "at": now().isoformat() + "Z", "until": until.isoformat() + "Z" if until is not None else None,
             "wait": _this_wait(case), "waiting": case.waiting_since is not None}
    athena.db.kv_set(NS, case.id, entry)
    return entry


def release(athena: Athena, case_id: str) -> None:
    """Athena may work this case again. The entry goes, so the namespace holds only what is still held."""
    with athena.db.session() as s:
        s.execute(delete(KV).where(KV.namespace == NS, KV.key == case_id))


def _forget_assignee(athena: Athena, case_id: str, entry: Any) -> None:
    """A hold that has ended was for a ticket given to someone in the helpdesk: the note of who has it goes too."""
    if not isinstance(entry, dict) or entry.get("why") != "assigned":
        return
    with athena.db.session() as s:
        if (case := s.get(Case, case_id)) is not None:
            owner_changed(case)


def held(athena: Athena, case: Case, at: datetime | None = None) -> dict[str, Any] | None:
    """The hold on this case now, as it is kept ({"why", "by", ...}), or None when Athena does not leave the case alone.
    `case` is the case as it is now; `at` is now. A hold that has ended is let go of here."""
    if not athena.config.feature(FLAG):
        return None
    entry = athena.db.kv_get(NS, case.id)
    if entry is None:
        return None
    why = entry.get("why") if isinstance(entry, dict) else None
    kind = REASONS.get(why) if isinstance(why, str) else None  # an entry nobody can read holds nothing
    if kind is None or case.status == "closed" or kind.over(case, entry, at or now()):
        release(athena, case.id)
        _forget_assignee(athena, case.id, entry)
        return None
    return entry


def reason(athena: Athena, case: Case, at: datetime | None = None, *, handled: bool = False) -> str | None:
    """Why Athena leaves this case alone now, in one short sentence, or None when it does not. `case` is the case as it
    is now; `at` is now. A hold that has ended is let go of here. With `handled`, only a hold by which a person took
    the ticket on themselves (a skip): for whoever would drop what was scheduled for the ticket. A snooze says "not
    now" about one draft, and gives None then."""
    entry = held(athena, case, at)
    if entry is None or (handled and not REASONS[entry["why"]].handled):
        return None
    until = parse_time(entry.get("until"))
    return REASONS[entry["why"]].says.format(name=_name(athena, entry.get("by")),
                                             until=f"{until:%Y-%m-%d %H:%M} UTC" if until is not None else "")


def lift(athena: Athena, case_id: str, by: str, *, via: str = "") -> bool:
    """A person ends the hold on this case themselves, because they ask Athena for a draft on it after all: with the
    card's "Draft it after all", or with "Draft a reply" when that run cannot start at once and the loop has to write
    it later (Athena.queue_case). The audit log says who ended whose hold (case.hold_lifted), once: with no hold that
    still stands there is nothing to lift and nothing is written. Returns whether one was lifted."""
    if not athena.config.feature(FLAG):
        return False
    with athena.db.session() as s:
        case = s.get(Case, case_id)
    entry = held(athena, case) if case is not None else None
    if entry is None:
        return False
    with athena.db.session() as s:  # only the one that takes the entry away writes the row, also when two ask at once
        if not s.execute(delete(KV).where(KV.namespace == NS, KV.key == case_id)).rowcount:
            return False
    _forget_assignee(athena, case_id, entry)
    athena.db.audit(athena.config.organization_id, by, "case.hold_lifted", case_id, why=entry.get("why"), held_by=entry.get("by"),
                    **({"via": via} if via else {}))
    return True


def sift(athena: Athena, cases: list[Case], at: datetime | None = None) -> list[Case]:
    """Athena._worth_working: the flagged cases the loop may still work. A held customer case leaves the queue the way
    one nobody waits on does: its flag goes off, so no run is started for it. The audit log gets one row for each
    hold, not one a tick ("told" on the entry remembers it). A held case stays in the queue while a reviewer's
    instruction waits that no run has tried (a reject with a note, rework.untried): they asked for that rework
    themselves, and it gets its one run."""
    if not athena.config.feature(FLAG):
        return cases
    keep: list[Case] = []
    left: dict[str, str] = {}
    for c in cases:
        why = reason(athena, c, at) if c.kind == "customer" else None
        if why is None or rework.untried(athena, c.id):
            keep.append(c)
        else:
            left[c.id] = why
    if left:
        with athena.db.session() as s:
            for row in s.scalars(select(Case).where(Case.id.in_(list(left)))):
                row.needs_attention = False
        for case_id, why in left.items():
            entry = athena.db.kv_get(NS, case_id)
            if isinstance(entry, dict) and not entry.get("told"):
                athena.db.kv_set(NS, case_id, {**entry, "told": now().isoformat() + "Z"})  # first, so it is never written twice
                athena.db.audit(athena.config.organization_id, "athena", "case.left_alone", case_id, why=entry.get("why"),
                                by=entry.get("by"), reason=why)
    return keep


def _name(athena: Athena, person: Any) -> str:
    who = athena.identity.get(str(person)) if person else None
    return (who.display_name if who is not None else "") or str(person or "someone")
