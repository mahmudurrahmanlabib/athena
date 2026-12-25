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
- the messages Athena sends by herself while a customer waits (`acknowledges`, HoldingReplies): no acknowledgment and no
  holding reply, on a ticket a person or a rule took from her (`handled`);
- two notices that would nag about it: the daily "A draft is waiting" (Supervisor._stalled_cases) and the count of long
  waits (RiskFlags._long_waits).

Two more reasons stand for as long as they are true, with no entry here to end (`_standing`):
- the helpdesk's owner (`policy.respect_helpdesk_owner`, off by default, with or without the flag): the helpdesk says
  someone Athena does not know owns the ticket. `follow_owner` records who, on every status the helpdesk reports
  (case.meta["helpdesk_assignee"]), whatever the setting says;
- a rule the team taught ("Leave tickets like this alone", rules.py).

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
- assigned: when the conversation is no longer that person's in the helpdesk (`follow_owner`), or after ASSIGNED_KEEP.
  The helpdesk's owner, above, has no such end: with that setting the ticket stays theirs for as long as it is.
- any hold: when the case is closed, or when a person lifts it (`lift`, audited as case.hold_lifted).
A hold that has ended is let go of by whoever asks next. With the flag off no hold counts and none is touched.

Kept in kv namespace "hands_off", one entry per case: {"why", "by", "at", "until", "wait", "waiting"}, "to" (the
helpdesk user an "assigned" ticket was given to), and "told" once the audit log has the row that says the loop left the
case alone. "wait" names the customer's last message when the hold was set, "waiting" says whether they were waiting for
an answer then.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, select

from . import rework, rules
from .connectors.base import BRANDS
from .db import KV, Case, Draft, now
from .helpdesk import display_name, helpdesk_users, parse_time, person_for

if TYPE_CHECKING:
    from .runtime import Athena

FLAG = "card_actions"  # the flag of cards.py and card_actions.py: the holds come from the card's buttons
NS = "hands_off"
# case.meta: {"id", "name"} of the helpdesk's owner, when Athena does not know that person, and "by": who gave it to them
# from a card, and "unsure" when nothing says who they are to Athena (`_known`). It says who
# the helpdesk says owns the ticket, so only the helpdesk, or someone taking it, changes it.
OWNER = "helpdesk_assignee"
TOLD_NS = "left_alone"  # case id -> what the audit log last said the loop left it alone for (the owner, or a rule)
SKIP_KEEP = timedelta(days=7)  # a skip nobody followed up on ends by itself
ASSIGNED_KEEP = timedelta(days=7)  # and so does a ticket that was given to someone in the helpdesk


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
    return since is None or at - since > ASSIGNED_KEEP or str((owner_of(case) or {}).get("id") or "") != entry.get("to")


def forget_owner(case: Case) -> None:
    """Someone took the ticket on in Athena: the note of a helpdesk owner she doesn't know (OWNER) goes, and with it an
    "assigned" hold. In the caller's session."""
    if OWNER in (case.meta or {}):
        case.meta = {k: v for k, v in case.meta.items() if k != OWNER}


# Every reason a case can be held for. A new reason is one more line here.
REASONS: dict[str, Reason] = {
    "skip": Reason(_skip_over, "{name} said they handle this ticket themselves.", handled=True),
    "snooze": Reason(_snooze_over, "{name} snoozed this ticket until {until}."),
    "no_reply": Reason(_no_reply_over, "{name} said this ticket needs no reply.", handled=True),
    "assigned": Reason(_assigned_over, "{name} assigned this ticket to someone else in the helpdesk.", handled=True),
}


def hold(athena: Athena, case: Case, *, why: str, by: str, until: datetime | None = None, to: str | None = None) -> dict[str, Any]:
    """Athena leaves this case alone from now on, because `by` said so: `why` is a key of REASONS, `until` the time a
    snooze ends, `to` the helpdesk user an "assigned" ticket was given to. One hold per case: a new one takes the place of the old. Returns the entry."""
    if why not in REASONS:
        raise ValueError(f"unknown reason to leave a case alone: '{why}'. Known: {', '.join(REASONS)}")
    from .runtime import _this_wait  # it imports this module

    entry = {"why": why, "by": by, "at": now().isoformat() + "Z", "until": until.isoformat() + "Z" if until is not None else None,
             "wait": _this_wait(case), "waiting": case.waiting_since is not None,
             **({"to": to} if to else {})}
    athena.db.kv_set(NS, case.id, entry)
    return entry


def release(athena: Athena, case_id: str) -> None:
    """Athena may work this case again. The entry goes, so the namespace holds only what is still held."""
    with athena.db.session() as s:
        s.execute(delete(KV).where(KV.namespace == NS, KV.key == case_id))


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
        return None
    return entry


def reason(athena: Athena, case: Case, at: datetime | None = None, *, handled: bool = False) -> str | None:
    """Why Athena leaves this case alone now, in one short sentence, or None when it does not. `case` is the case as it
    is now; `at` is now. A hold that has ended is let go of here. With `handled`, only a hold by which a person took
    the ticket on themselves (a skip), the helpdesk's owner or a rule: for whoever would drop what was scheduled for the ticket. A snooze says "not
    now" about one draft, and gives None then."""
    entry = held(athena, case, at)
    if entry is None or (handled and not REASONS[entry["why"]].handled):
        standing = _standing(athena, case)
        return standing[1] if standing is not None else None
    until = parse_time(entry.get("until"))
    return REASONS[entry["why"]].says.format(name=_name(athena, entry.get("by")),
                                             until=f"{until:%Y-%m-%d %H:%M} UTC" if until is not None else "")


def acknowledges(athena: Athena, case_id: str) -> bool:
    """Whether an automatic acknowledgment may go to this ticket's customer: not on one Athena leaves to someone else (a
    skip, the helpdesk's owner, a rule). Asked right before it is written; one that is held back is audited."""
    with athena.db.session() as s:
        case = s.get(Case, case_id)
    why = reason(athena, case, handled=True) if case is not None else None
    if why is not None:
        athena.db.audit(athena.config.organization_id, "athena", "case.ack_skipped", case_id, reason=why)
    return why is None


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
    athena.db.audit(athena.config.organization_id, by, "case.hold_lifted", case_id, why=entry.get("why"), held_by=entry.get("by"),
                    **({"via": via} if via else {}))
    return True


def sift(athena: Athena, cases: list[Case], at: datetime | None = None) -> list[Case]:
    """Athena._worth_working: the flagged cases the loop may still work. A held customer case leaves the queue the way
    one nobody waits on does: its flag goes off, so no run is started for it. The audit log gets one row for each
    hold, not one a tick ("told" on the entry remembers it). A held case stays in the queue while a reviewer's
    instruction waits that no run has tried (a reject with a note, rework.untried): they asked for that rework
    themselves, and it gets its one run."""
    if not athena.config.feature(FLAG) and not athena.config.policy.respect_helpdesk_owner:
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
            entry = athena.db.kv_get(NS, case_id) if athena.config.feature(FLAG) else None
            if entry is None:  # the helpdesk's owner, or a rule: once for as long as it is the same one
                if athena.db.kv_get(TOLD_NS, case_id) != why:
                    athena.db.kv_set(TOLD_NS, case_id, why)
                    athena.db.audit(athena.config.organization_id, "athena", "case.left_alone", case_id, reason=why)
            elif isinstance(entry, dict) and not entry.get("told"):
                athena.db.kv_set(NS, case_id, {**entry, "told": now().isoformat() + "Z"})  # first, so it is never written twice
                athena.db.audit(athena.config.organization_id, "athena", "case.left_alone", case_id, why=entry.get("why"),
                                by=entry.get("by"), reason=why)
    return keep


# ----- the helpdesk's owner, and the team's rules ------------------------------------------------------------------------


def owner_of(case: Case) -> dict[str, Any] | None:
    """Who the helpdesk says owns this ticket, when that is someone Athena does not know: {"id", "name"}, or None."""
    found = (case.meta or {}).get(OWNER)
    return found if isinstance(found, dict) and found.get("id") else None


def brand(athena: Athena, case: Case) -> str:
    """The helpdesk this ticket lives in, as people call it."""
    conn = athena.connectors.get(case.connector) if case.connector else None
    return BRANDS.get(conn.type if conn is not None else "", "the helpdesk")


def _standing(athena: Athena, case: Case) -> tuple[str, str] | None:
    """Why Athena leaves this ticket alone for as long as something about it is true: ("owner" | "rule", the sentence)."""
    if case.status == "closed" or case.kind != "customer":
        return None
    owner = owner_of(case)
    if owner is not None and athena.config.policy.respect_helpdesk_owner and not _maybe_ours(athena, case, owner):
        where = brand(athena, case)
        return "owner", f"{where[0].upper()}{where[1:]} says {owner.get('name') or 'someone else'} owns this ticket."
    rule = rules.leave_alone(athena, case)
    if rule is None:
        return None
    from .connectors.chat_bot import private  # this sentence reaches cards and the audit log: no address in it

    rules.count(athena, rule, case)
    return "rule", f"A rule leaves tickets like this alone: {private(rule.text)}"


def _known(db: Any, source: str, by: dict[str, Any]) -> bool:
    """Whether "Athena does not know this helpdesk user" can be told at all: their email is known, from the event or from
    the user list the connector read. Without one, a teammate looks the same as a stranger."""
    return bool(by.get("email") or helpdesk_users(db, source).get(str(by.get("external_user_id") or ""), {}).get("email"))


def _maybe_ours(athena: Athena, case: Case, owner: dict[str, Any]) -> bool:
    """The owner was kept without knowing who they are to Athena, and the user list read since doesn't call them a stranger."""
    by = {"external_user_id": owner["id"]}
    return bool(owner.get("unsure")) and (not _known(athena.db, case.source, by)
                                          or person_for(athena.db, athena.identity, case.source, by) is not None)


def follow_owner(intake: Any, s: Any, case: Case, ev: Any, person: str | None) -> dict[str, Any] | None:
    """Intake._on_status, in its session: keep who the helpdesk says owns this ticket when Athena does not know them
    (`person` is None then), and forget it when it is someone she knows, the connector's own user, or nobody.

    With `policy.respect_helpdesk_owner` a change of owner counts at once. Theirs now: Athena's stale assignee goes and
    the drafts that wait for approval are withdrawn. Handed back: the ticket is on the queue again when its customer
    waits. Only a change does this, so a draft someone asks for later on such a ticket stays. Returns what to audit
    after the commit (`audit_owner`), or None. An owner nobody can place (`_known`) may be a teammate: they are kept as
    "unsure", and nothing else changes."""
    from .events import CUSTOMER_FACING_KINDS, OPEN_STATUSES

    p = ev.payload
    if "assignee" not in p:
        return None  # this helpdesk doesn't say
    by = p["assignee"] if isinstance(p["assignee"], dict) else {}
    found, before = str(by.get("external_user_id") or ""), owner_of(case)
    conn = intake.dispatcher.connectors.get(ev.source)
    own = str(conn.setting("user_id") or "") if conn is not None else ""
    if not found or person is not None or found == own or by.get("own"):
        if before is None:
            return None
        case.meta = {k: v for k, v in case.meta.items() if k != OWNER}
        kept = s.scalar(select(KV.value).where(KV.namespace == NS, KV.key == case.id)) if intake.config.feature(FLAG) else None
        given = isinstance(kept, dict) and kept.get("why") == "assigned"  # from a card, whatever the setting says
        if (given or intake.config.policy.respect_helpdesk_owner) and case.waiting_since is not None and case.status in OPEN_STATUSES:
            case.needs_attention = True
        return None
    name = display_name(intake.db, ev.source, by)
    same, known = before is not None and str(before["id"]) == found, _known(intake.db, ev.source, by)
    if same and (before.get("by") or not known):
        owner = before  # given from a card: who gave it is kept. And what was known of them stays known
    else:
        owner = {"id": found, "name": name, **({} if known else {"unsure": True})}
        same = same and not before.get("unsure")  # who they are is only known now: it counts from here
    if before != owner:
        case.meta = {**(case.meta or {}), OWNER: owner}
    if not intake.config.policy.respect_helpdesk_owner or same or not known:
        return None
    was, case.assignee = case.assignee, None
    where = BRANDS.get(conn.type if conn is not None else "", "The helpdesk")
    s.flush()
    waiting = list(s.scalars(select(Draft).where(Draft.case_id == case.id, Draft.status == "pending", Draft.kind.in_(CUSTOMER_FACING_KINDS))))
    done = [intake.dispatcher.withdraw_in(s, d, actor="athena", code="reassigned", reason=f"{where} assigned this to {name}",
                                          via=ev.source) for d in waiting]
    return {"owner": owner, "was": was, "withdrawn": [d for d in done if d is not None]}


def audit_owner(intake: Any, ev: Any, case_id: str, left: dict[str, Any] | None) -> None:
    """After the commit: the audit entries for what `follow_owner` did."""
    if left is None:
        return
    intake.db.audit(intake.org_id, ev.source, "case.left_to_helpdesk_owner", case_id, owner=left["owner"], assignee_was=left["was"],
                    withdrawn=len(left["withdrawn"]))
    for done in left["withdrawn"]:
        intake.dispatcher.audit_withdrawn(done)


def _name(athena: Athena, person: Any) -> str:
    who = athena.identity.get(str(person)) if person else None
    return (who.display_name if who is not None else "") or str(person or "someone")
