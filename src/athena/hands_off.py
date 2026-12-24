"""One gate for "Athena leaves this ticket alone" (`features: {card_actions: true}`, off by default).

A person can tell Athena, from an approval card, to leave a ticket alone (card_actions.py): Skip means "I'll handle
this one myself", Snooze means "not now". What they said is a hold on the case, and everything that would act on the
ticket by itself asks `reason` first:

- the loop: a held case leaves the queue like one nobody waits on (`sift`, Athena._worth_working);
- the automatic first reply (first_reply._one): a held ticket is neither taken nor greeted;
- two notices that would nag about it: the daily "A draft is waiting" (Supervisor._stalled_cases) and the count of long
  waits (RiskFlags._long_waits).

A person who asks for a draft themselves ("Draft a reply", Athena.queue_case) is not stopped: nothing there asks.

When a hold ends (REASONS, one line each):
- skip: once the team has replied since. For a customer who was waiting for an answer when it was skipped, that is
  read from the waiting clock (cases.waiting_since), which only an answer stops, a teammate's in the helpdesk or an
  approved reply: what the customer writes meanwhile does not end the hold, and neither does an acknowledgment Athena
  sends by itself. When nobody was waiting (a follow-up was skipped), it ends once anything has gone out to the
  customer since. Also after SKIP_KEEP.
- snooze: at its time, or as soon as the customer writes again.
- any hold: when the case is closed.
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

from .db import KV, Case, now
from .helpdesk import parse_time

if TYPE_CHECKING:
    from .runtime import Athena

FLAG = "card_actions"  # the flag of cards.py and card_actions.py: the holds come from the card's buttons
NS = "hands_off"
SKIP_KEEP = timedelta(days=7)  # a skip nobody followed up on ends by itself


@dataclass(frozen=True)
class Reason:
    """One reason to leave a case alone: whether a hold of this kind is over, and the sentence that says it stands."""

    over: Callable[[Case, dict[str, Any], datetime], bool]
    says: str  # with {name}, who asked, and {until}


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


# Every reason a case can be held for. A new reason is one more line here.
REASONS: dict[str, Reason] = {
    "skip": Reason(_skip_over, "{name} said they handle this ticket themselves."),
    "snooze": Reason(_snooze_over, "{name} snoozed this ticket until {until}."),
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


def reason(athena: Athena, case: Case, at: datetime | None = None) -> str | None:
    """Why Athena leaves this case alone now, in one short sentence, or None when it does not. `case` is the case as it
    is now; `at` is now. A hold that has ended is let go of here."""
    if not athena.config.feature(FLAG):
        return None
    entry = athena.db.kv_get(NS, case.id)
    if entry is None:
        return None
    why = entry.get("why") if isinstance(entry, dict) else None
    kind = REASONS.get(why) if isinstance(why, str) else None  # an entry nobody can read holds nothing
    if kind is None or case.status == "closed" or kind.over(case, entry, at or now()):
        release(athena, case.id)
        return None
    until = parse_time(entry.get("until"))
    return kind.says.format(name=_name(athena, entry.get("by")), until=f"{until:%Y-%m-%d %H:%M} UTC" if until is not None else "")


def sift(athena: Athena, cases: list[Case], at: datetime | None = None) -> list[Case]:
    """Athena._worth_working: the flagged cases the loop may still work. A held customer case leaves the queue the way
    one nobody waits on does: its flag goes off, so no run is started for it. The audit log gets one row for each
    hold, not one a tick ("told" on the entry remembers it)."""
    if not athena.config.feature(FLAG):
        return cases
    keep: list[Case] = []
    left: dict[str, str] = {}
    for c in cases:
        why = reason(athena, c, at) if c.kind == "customer" else None
        if why is None:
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
