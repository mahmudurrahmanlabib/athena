"""What the buttons of the new approval card do (`features: {card_actions: true}`, off by default), the same on every
chat surface. connectors/slack_cards.py lays the buttons out; this is what a press does.

A reply to a customer used to have Approve and Reject, and a reject always meant "write it again". Several rejects
meant something else, and now have a button of their own:

- Skip ("I'll handle this one myself"): every customer-facing draft that waits on the ticket is dismissed. That is not
  a reject: nothing is reworked and no rejection is counted. Athena leaves the ticket alone until the team has replied
  (hands_off.py). The card closes with one button, Draft it after all, which lifts that skip and starts a draft as
  whoever pressed it. That button stays on the card for as long as nobody presses it: it lifts a skip and no other
  hold, so a snooze a teammate set on the ticket later stands.
- Snooze ("not now"): the draft stays as it is. An automatic send planned for it is cancelled, the ticket is left alone
  until the time chosen, and then the draft gets a fresh card (`tick`), unless it was decided or the customer wrote
  again meanwhile.
- Stop: an automatic send planned for the draft is cancelled. The card stays, and says who stopped it (cards.lines).
While a ticket is skipped or snoozed, no reply on it is scheduled to send itself, and one that was is not sent
(autosend.py asks hands_off): a press that comes before auto-send has looked at the draft counts all the same.

Who may: the chat user must be someone Athena knows, and must be able to approve that draft (a reviewer, the case in
their scope, the level within their cap: dispatcher.may_approve), whatever the button says about itself. Anyone else
changes nothing, is told so in a line only they see, and the try is in the audit log (card.unmapped_user, card.denied).
A press on a card whose draft no longer waits changes nothing either: the person is told the card is out of date, and
the card is closed with what became of its draft. Slack delivers a press twice now and then, so every action can run
twice: the second time it finds its work done, changes nothing, and gives the same line.

`press` and `submit` are the two ways in (ChatBot.on_action, ChatBot.on_dialog: everything whose id starts with PREFIX).
The actions themselves (`skip`, `draft_again`, `snooze`, `stop`) are plain functions that check who asks, do the work,
write the audit entry and return the line for the card, so another surface can call the same ones. ACTIONS and CHOICES
say which button and which menu choice does what: a new one gets a line there, and a form its handler in FORMS.

Kept in kv namespace "card_snoozes", one entry per snoozed draft: {"case_id", "revision", "until", "by", "at"}, gone
once its time has come. With the flag off no press does anything and no card comes back.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from sqlalchemy import delete, select

from . import cards, hands_off, owner_sla, permissions
from .autosend import AutoSendError
from .connectors.chat_bot import Button, button_value, private
from .db import KV, Case, Draft, now
from .db_autosend import AutoSend
from .dispatch import ANSWER_KINDS, WITHDRAWN, DispatchError
from .events import CUSTOMER_FACING_KINDS
from .helpdesk import parse_time
from .policy import Level
from .profile import get_profile
from .recheck import RecheckError

if TYPE_CHECKING:
    from .identity import Principal
    from .runtime import Athena

log = logging.getLogger("athena.card_actions")

PREFIX = "athena_card_"  # every action id and form of the new card starts with this (ChatBot.on_action, on_dialog)
SKIP, STOP, AGAIN, MORE = PREFIX + "skip", PREFIX + "stop", PREFIX + "again", PREFIX + "more"
MENUS = (MORE,)  # ids of menus: what they send is "<choice>|<the draft's key>", and CHOICES says what the choice does
SNOOZE_1H, SNOOZE_3H, SNOOZE_TOMORROW = "snooze_1h", "snooze_3h", "snooze_tomorrow"
# How long each choice snoozes for; None is tomorrow at TOMORROW_AT, in the person's own time zone.
SNOOZES: dict[str, timedelta | None] = {SNOOZE_1H: timedelta(hours=1), SNOOZE_3H: timedelta(hours=3), SNOOZE_TOMORROW: None}
TOMORROW_AT = time(11, 0)
SNOOZE_NS = "card_snoozes"
REPLY_KINDS = (*ANSWER_KINDS, "followup")  # a reply to a customer: the drafts whose card gets the new actions
SKIP_REASON = "I'll handle it myself"  # why a skipped draft was dismissed, as its record and its case say it
SKIPPED = "Skipped by {name}. Athena leaves this ticket to you until you have replied."
AGAIN_WORDS = "Draft it after all"
ON_ITS_WAY = "New draft on its way"


class Refused(Exception):
    """A press that changes nothing. The words are for the person who pressed, and only they see them."""


class OutOfDate(Refused):
    """The card's draft no longer waits for a person: it was decided, replaced or set aside since the card was shown."""


@dataclass
class Click:
    """One press, once it is known who pressed: the person, the draft the button names, and where the card is."""

    athena: Athena
    bot: Any
    person: Principal  # who the chat user is
    user: str  # their id on the chat surface, for a line only they see
    key: str  # what the button carried: the draft, its revision and the start of its hash (chat_bot.approval_key)
    draft_id: str
    revision: int
    choice: str  # what a menu sent with it; "" for a button
    channel: str
    message_id: str
    thread: str | None
    trigger: str | None  # what a surface needs to open a form

    @property
    def via(self) -> str:
        return self.bot.surface


@dataclass(frozen=True)
class Does:
    """What a button or a menu's choice does: its name in the audit log, and the handler a press runs."""

    verb: str
    run: Callable[[Click], Awaitable[None]]


# ----- which card, and what is on it --------------------------------------------------------------------------------------


def offered(athena: Athena, described: dict[str, Any]) -> bool:
    """Whether this draft's card gets the new actions: the flag is on, and it is a reply to a customer (REPLY_KINDS)
    on a customer's ticket, below L5. Every other card keeps the row it has."""
    if not cards.enabled(athena):
        return False
    with athena.db.session() as s:
        case = s.get(Case, str(described.get("case_id") or ""))
    return _fits(described.get("kind"), described.get("level"), case)


def _fits(kind: Any, level: Any, case: Case | None) -> bool:
    return kind in REPLY_KINDS and int(level or 0) < Level.RESTRICTED and case is not None and case.kind == "customer"


def scheduled(athena: Athena, described: dict[str, Any]) -> bool:
    """Whether Athena has this draft, at this revision, scheduled to send itself (autosend.py): then its card has Stop."""
    with athena.db.session() as s:
        return s.scalar(select(AutoSend.id).where(AutoSend.draft_id == str(described.get("id") or ""), AutoSend.status == "scheduled",
                                                  AutoSend.revision == described.get("revision")).limit(1)) is not None


# ----- the two ways in ------------------------------------------------------------------------------------------------------


async def press(bot: Any, *, user: str, action: str, value: str, channel: str, message_id: str, thread: str | None,
                trigger: str | None) -> None:
    """ChatBot.on_action: someone pressed a button of the new card, or chose from one of its menus. Who they are is
    looked up first; what the button says about its draft is checked by the action itself."""
    athena = bot.ctx.runtime
    if athena is None or not cards.enabled(athena):
        return
    choice, key = "", value
    if action in MENUS:
        choice, _, key = value.partition("|")
    does = CHOICES.get(choice) if action in MENUS else ACTIONS.get(action)
    draft_id, revision, _ = button_value(key)
    person = await bot.principal(user)
    if person is None:
        draft = athena.dispatcher.get(draft_id) if draft_id else None
        athena.db.audit(athena.config.organization_id, f"{bot.surface}:{user}", "card.unmapped_user", draft.case_id if draft else None,
                        draft_id=draft_id, verb=does.verb if does is not None else (choice or action.removeprefix(PREFIX))[:40],
                        via=bot.surface)
        await bot.ephemeral(channel, user, bot._unmapped(), thread=thread)
        return
    if not draft_id or not revision.isdigit():
        await bot.ephemeral(channel, user, "That button doesn't name a draft. Open the console instead.", thread=thread)
        return
    if does is None:
        await bot.ephemeral(channel, user, "That choice isn't on this card any more.", thread=thread)
        return
    click = Click(athena, bot, person, user, key, draft_id, int(revision), choice, channel, message_id, thread, trigger)
    try:
        await does.run(click)
    except OutOfDate:
        # The card that was pressed is closed with the draft's others, also when the tick had given it up before.
        cards.remember(athena, draft_id, bot.name, channel, message_id)
        became = await cards.close_stale(athena, draft_id)
        await bot.ephemeral(channel, user, bot.escape(f"This card is out of date. {became or ''}".strip()), thread=thread)
    except Refused as e:
        await bot.ephemeral(channel, user, bot.escape(str(e)), thread=thread)


async def submit(bot: Any, *, user: str, callback: str, values: dict[str, str], meta: dict[str, Any]) -> dict[str, str]:
    """ChatBot.on_dialog: a form of the new card was sent in. Returns field errors to show, or {} to close it. Someone
    Athena doesn't know changes nothing with it, and neither does a form nothing answers for."""
    athena = bot.ctx.runtime
    if athena is None or not cards.enabled(athena):
        return {}
    person = await bot.principal(user)
    if person is None:
        athena.db.audit(athena.config.organization_id, f"{bot.surface}:{user}", "card.unmapped_user", None,
                        verb=callback.removeprefix(PREFIX)[:40], via=bot.surface)
        if meta.get("channel"):
            await bot.ephemeral(str(meta["channel"]), user, bot._unmapped(), thread=meta.get("thread"))
        return {}
    form = FORMS.get(callback)
    return await form(bot, person=person, user=user, values=values, meta=meta) if form is not None else {}


async def _skip(c: Click) -> None:
    twice = _done_before(c, _skipped_by)
    line = skip(c.athena, c.draft_id, c.revision, c.person, via=c.via)
    _its_card(c, twice)
    await cards.close(c.athena, c.draft_id, line, buttons=[Button(AGAIN_WORDS, AGAIN, c.key)])


async def _again(c: Click) -> None:
    line = draft_again(c.athena, c.draft_id, c.person, via=c.via)
    # The card that was pressed was closed, and forgotten, when the ticket was skipped: its line changes, its button goes.
    cards.remember(c.athena, c.draft_id, c.bot.name, c.channel, c.message_id)
    await cards.close(c.athena, c.draft_id, line)


async def _snooze(c: Click) -> None:
    twice = _done_before(c, lambda draft: _snoozed(c.athena, draft, now()))
    line = snooze(c.athena, c.draft_id, c.revision, c.person, c.choice, via=c.via)
    _its_card(c, twice)
    await cards.close(c.athena, c.draft_id, line)


async def _stop(c: Click) -> None:
    twice = _done_before(c, lambda draft: _stopped(c.athena, draft))
    stop(c.athena, c.draft_id, c.revision, c.person, via=c.via)
    _its_card(c, twice)
    # The same cards: their line changed, and Stop is gone. A press that came twice finds them so, and leaves them.
    await cards.refresh(c.athena, c.draft_id, changed_only=twice)


def _done_before(c: Click, found: Callable[[Draft], Any]) -> bool:
    """Whether the work of this press was done before it came (`found` gives something for its draft): the press was
    delivered twice, or someone else did the same a moment ago. Asked before the action runs."""
    draft = c.athena.dispatcher.get(c.draft_id)
    return draft is not None and found(draft) is not None


def _its_card(c: Click, twice: bool) -> None:
    """The card that was pressed is one of its draft's cards, and is written with them, also when the tick had given
    it up (older than cards.KEEP, or refused too often): otherwise the press would do its work and show nothing. Not
    for a press that came twice: the first one wrote that card, and it stays as it is."""
    if not twice:
        cards.remember(c.athena, c.draft_id, c.bot.name, c.channel, c.message_id)


# What each button does, by action id, and each choice of a menu (MENUS). A new button or choice gets its line here.
ACTIONS: dict[str, Does] = {SKIP: Does("skip", _skip), STOP: Does("stop", _stop), AGAIN: Does("draft_again", _again)}
CHOICES: dict[str, Does] = {choice: Does("snooze", _snooze) for choice in SNOOZES}
# What each form does once it is sent in, by callback id: it is called with the bot, person, user, values and meta, and
# returns field errors to show, or {} to close the form.
FORMS: dict[str, Callable[..., Awaitable[dict[str, str]]]] = {}


# ----- who may --------------------------------------------------------------------------------------------------------------


# The guard of every action on a draft is these two, in this order: `_allowed` (may this person press this button on
# this card), then `_waiting` (does the draft still wait, at the revision the button carries). An action whose work can
# be found done already looks for that in between, so a press that arrives twice is not called out of date.


def _allowed(athena: Athena, draft_id: str, person: Principal, verb: str, via: str) -> tuple[Draft, Case]:
    """The draft and the customer's ticket it answers, when this person could approve it: it exists, its case is in
    their scope, they are a reviewer and its level is within their cap (dispatcher.may_approve). Otherwise nothing
    changes and the try is in the audit log. A draft whose card never had the new buttons is refused too: whoever
    sent that press made it up."""
    draft = athena.dispatcher.get(draft_id)
    try:
        athena.dispatcher.may_approve(draft_id, person.id)
        if draft is None:  # it came to be this instant: as good as not there
            raise DispatchError("draft not found")
    except DispatchError as e:
        _denied(athena, draft, draft_id, person, verb, str(e), via)
        raise Refused(f"Not done: {e}") from None
    with athena.db.session() as s:
        case = s.get(Case, draft.case_id) if draft.case_id else None
    if case is None or not _fits(draft.kind, draft.required_level, case):
        raise Refused("That button doesn't belong on this draft's card.")
    return draft, case


def _denied(athena: Athena, draft: Draft | None, draft_id: str, person: Principal, verb: str, why: str, via: str) -> None:
    athena.db.audit(athena.config.organization_id, person.id, "card.denied", draft.case_id if draft is not None else None,
                    draft_id=draft_id, verb=verb, reason=why, via=via)


def _waiting(draft: Draft, revision: int) -> None:
    """The draft still waits for a person, at the revision the button carries."""
    if draft.status != "pending":
        raise OutOfDate
    if draft.revision != revision:
        raise Refused("That button doesn't match its draft. Open the console instead.")


# ----- Skip, and Draft it after all -------------------------------------------------------------------------------------------


def skip(athena: Athena, draft_id: str, revision: int, person: Principal, *, via: str) -> str:
    """Skip: `person` handles this ticket themselves. Every customer-facing draft that waits on it is dismissed, the
    ticket is held (hands_off: "skip") and taken on in their name, so nobody else is nudged about it. Returns the
    card's line. Raises Refused when nothing was done."""
    draft, case = _allowed(athena, draft_id, person, "skip", via)
    if (by := _skipped_by(draft)) is not None:
        return SKIPPED.format(name=_name(athena, by))  # pressed twice: nothing is left to do
    _waiting(draft, revision)
    with athena.db.session() as s:
        others = list(s.scalars(select(Draft.id).where(Draft.case_id == case.id, Draft.id != draft.id, Draft.status == "pending",
                                                       Draft.kind.in_(CUSTOMER_FACING_KINDS)).order_by(Draft.created_at)))
    try:
        # The card's own draft first: when someone decided it at this very moment, nothing else is touched.
        if not athena.recheck.dismiss([draft.id], actor=person.id, reason=SKIP_REASON, via=via).withdrawn:
            raise OutOfDate
        dismissed = 1 + athena.recheck.dismiss(others, actor=person.id, reason=SKIP_REASON, via=via).withdrawn
    except RecheckError as e:
        raise Refused(f"Not done: {e}") from None
    hands_off.hold(athena, case, why="skip", by=person.id)
    athena.db.audit(athena.config.organization_id, person.id, "case.skipped", case.id, draft_id=draft.id, dismissed=dismissed, via=via)
    try:
        owner_sla.claim(athena, case.id, person.id)
    except owner_sla.SlaError:
        pass  # nobody waits on it, or it is not in their inboxes: there is nothing to take on, and that is fine
    return SKIPPED.format(name=_name(athena, person.id))


def _skipped_by(draft: Draft) -> str | None:
    """Who skipped this draft's ticket, when that is how the draft left review."""
    record = (draft.meta or {}).get(WITHDRAWN)
    if draft.status == "superseded" and isinstance(record, dict) and record.get("dismissed") and record.get("reason") == SKIP_REASON:
        return str(record.get("by") or "")
    return None


def draft_again(athena: Athena, draft_id: str, person: Principal, *, via: str) -> str:
    """Draft it after all, on the card of a skipped ticket: the skip is lifted (hands_off.lift, which writes who ended
    whose) and a draft is started now, as `person` (Athena.queue_case, like "Draft a reply" in the console). Returns
    the card's line: a draft is on its way, or why none could start (the ticket then stays flagged, and the loop
    drafts it when it can). Only on the card of a draft that was skipped. The button stays on that card for as long
    as nobody presses it, so the ticket may have moved on: a hold someone set since for another reason (a teammate
    snoozed its new draft) is theirs to end, and the press is refused."""
    draft, case = _allowed(athena, draft_id, person, "draft_again", via)
    if _skipped_by(draft) is None:
        raise Refused("That button doesn't belong on this draft's card.")
    if permissions.lacks(person, "work_cases"):  # what "Draft a reply" in the console asks for
        _denied(athena, draft, draft_id, person, "draft_again", "may not work cases", via)
        raise Refused(f"Not done: {permissions.only_words('work_cases')}.")
    hold = hands_off.held(athena, case)
    if hold is not None and hold.get("why") != "skip":
        raise Refused(f"Not done: {hands_off.reason(athena, case)}")
    hands_off.lift(athena, case.id, person.id, via=via)
    answer = athena.queue_case(case.id, person.id)
    if answer.get("queued"):
        athena.db.audit(athena.config.organization_id, person.id, "case.draft_asked", case.id, draft_id=draft.id, ai=answer.get("with"),
                        via=via)
        return ON_ITS_WAY
    why = str(answer.get("reason") or "it could not start")
    if "already working" in why:  # pressed twice, or a run was going anyway: its draft is the one on its way
        return ON_ITS_WAY
    return f"No new draft: {private(why)}"


# ----- Snooze, and Stop -------------------------------------------------------------------------------------------------------


def snooze(athena: Athena, draft_id: str, revision: int, person: Principal, choice: str, *, via: str,
           at: datetime | None = None) -> str:
    """Snooze: not now. The draft stays as it is; an automatic send planned for it is cancelled; the ticket is held
    until the time `choice` names (SNOOZES; hands_off: "snooze"), and then `tick` brings the draft's card back. Returns
    the card's line. `at` is now."""
    at = at or now()
    draft, case = _allowed(athena, draft_id, person, "snooze", via)
    if (kept := _snoozed(athena, draft, at)) is not None:
        return _snoozed_line(athena, kept, at)  # pressed twice: the first snooze stands
    _waiting(draft, revision)
    until = _until(athena, person, choice, at)
    if until is None:
        raise Refused("That choice isn't on this card any more.")
    if _stop_send(athena, draft, person, f"snoozed from {via}") in ("sending", "sent"):
        raise Refused("Too late to snooze: this reply is going out now.")
    hands_off.hold(athena, case, why="snooze", by=person.id, until=until)
    kept = {"case_id": case.id, "revision": draft.revision, "until": until.isoformat() + "Z", "by": person.id, "at": at.isoformat() + "Z"}
    athena.db.kv_set(SNOOZE_NS, draft.id, kept)
    athena.db.audit(athena.config.organization_id, person.id, "case.snoozed", case.id, draft_id=draft.id, revision=draft.revision,
                    until=kept["until"], choice=choice, via=via)
    return _snoozed_line(athena, kept, at)


def _snoozed(athena: Athena, draft: Draft, at: datetime) -> dict[str, Any] | None:
    """The snooze this draft is in now, while it waits: its entry, or None."""
    kept = athena.db.kv_get(SNOOZE_NS, draft.id)
    until = parse_time(kept.get("until")) if isinstance(kept, dict) else None
    if until is None or until <= at or draft.status != "pending" or kept.get("revision") != draft.revision:
        return None
    return kept


def _snoozed_line(athena: Athena, kept: dict[str, Any], at: datetime) -> str:
    """The time is said in the zone it was chosen in: "Tomorrow 11:00" is 11:00 for the person who chose it."""
    zone = _zone(athena, kept.get("by"))
    local, today = parse_time(kept["until"]).replace(tzinfo=UTC).astimezone(zone), at.replace(tzinfo=UTC).astimezone(zone)
    when = f"{local:%H:%M}" if local.date() == today.date() else f"{local.day} {local:%b %H:%M}"
    return f"Snoozed by {_name(athena, kept.get('by'))} until {when}."


def _until(athena: Athena, person: Principal, choice: str, at: datetime) -> datetime | None:
    """When a snooze chosen at `at` ends, as the database keeps times (naive UTC); None for a choice nobody offered."""
    if choice not in SNOOZES:
        return None
    if (step := SNOOZES[choice]) is not None:
        return at + step
    zone = _zone(athena, person.id)
    tomorrow = at.replace(tzinfo=UTC).astimezone(zone).date() + timedelta(days=1)
    return datetime.combine(tomorrow, TOMORROW_AT, tzinfo=zone).astimezone(UTC).replace(tzinfo=None)


def stop(athena: Athena, draft_id: str, revision: int, person: Principal, *, via: str) -> str:
    """Stop: the automatic send planned for this draft is cancelled, as `person` (AutoSender.cancel, which writes the
    audit entry). The draft waits for a person as usual. Returns the line its card then shows. Too late, or nothing
    planned: Refused, and nothing changes."""
    draft, _ = _allowed(athena, draft_id, person, "stop", via)
    if (plan := _stopped(athena, draft)) is not None:
        return cards.stopped_line(athena, plan.decided_by)  # pressed twice, or stopped somewhere else: nothing left to stop
    _waiting(draft, revision)
    ended = _stop_send(athena, draft, person, f"stopped from {via}")
    if ended in ("sending", "sent"):
        raise Refused("Too late to stop: this reply is going out now.")
    if ended != "cancelled":
        raise Refused("Nothing is scheduled to send for this draft.")
    return cards.stopped_line(athena, _plan(athena, draft.id).decided_by)


def _plan(athena: Athena, draft_id: str) -> AutoSend | None:
    """The automatic send Athena planned for this draft, however it ended. A draft is one revision, so there is one."""
    with athena.db.session() as s:
        return s.scalars(select(AutoSend).where(AutoSend.draft_id == draft_id).order_by(AutoSend.created_at.desc())).first()


def _stopped(athena: Athena, draft: Draft) -> AutoSend | None:
    """The plan a person cancelled, for a draft that still waits at that revision: its automatic send is stopped."""
    plan = _plan(athena, draft.id)
    stopped = draft.status == "pending" and plan is not None and plan.status == "cancelled" and plan.revision == draft.revision
    return plan if stopped else None


def _stop_send(athena: Athena, draft: Draft, person: Principal, note: str) -> str:
    """Cancel the automatic send planned for this draft, as this person. Returns how the plan stands afterwards:
    "cancelled" when it is stopped, "" when there was none, else the state it had already moved on to."""
    try:
        athena.supervisor.autosend.cancel(draft.id, person.id, note=note)
    except AutoSendError:  # nothing was planned, or it is no longer waiting out its delay
        plan = _plan(athena, draft.id)
        return plan.status if plan is not None else ""
    return "cancelled"


# ----- the tick: a snooze that is due ---------------------------------------------------------------------------------------


async def tick(athena: Athena, at: datetime | None = None) -> int:
    """The tick step: each snooze whose time has come ends. A draft that still waits at the snoozed revision gets a
    fresh card, posted like a new draft's; one that was decided, replaced or set aside meanwhile gets none. Either way
    the snooze is forgotten first, and only the tick that took it away goes on with it: a tick that runs twice, or two
    at once (the loop's and one started by hand, in this process or another), never bring one card back twice. Returns
    how many cards came back. `at` is now."""
    if not cards.enabled(athena):
        return 0
    at = at or now()
    back = 0
    for draft_id, kept in athena.db.kv_items(SNOOZE_NS).items():
        until = parse_time(kept.get("until")) if isinstance(kept, dict) else None
        if until is not None and until > at:
            continue
        with athena.db.session() as s:
            mine = s.execute(delete(KV).where(KV.namespace == SNOOZE_NS, KV.key == draft_id)).rowcount
            case = s.get(Case, str(kept.get("case_id") or "")) if until is not None else None
        if not mine:
            continue  # another tick took this one while this tick was posting a card: that tick brings it back
        if case is not None:
            hands_off.reason(athena, case, at)  # the ticket's hold for this snooze is over by now: asking lets go of it
        draft = athena.dispatcher.get(draft_id) if until is not None else None
        if draft is None or draft.status != "pending" or draft.revision != kept.get("revision"):
            continue
        athena.db.audit(athena.config.organization_id, "athena", "case.snooze_ended", draft.case_id, draft_id=draft.id,
                        revision=draft.revision, by=kept.get("by"))
        try:
            await cards.announce(athena, draft)
            back += 1
        except Exception:  # noqa: BLE001 - one card that can't be posted never keeps the others from coming back
            log.exception("could not bring back the card of snoozed draft %s", draft.id)
    return back


# ----- helpers --------------------------------------------------------------------------------------------------------------


def _name(athena: Athena, person: Any) -> str:
    who = athena.identity.get(str(person)) if person else None
    return (who.display_name if who is not None else "") or str(person or "someone")


def _zone(athena: Athena, person: Any) -> ZoneInfo:
    """The person's own time zone (their profile's); the team's (config.timezone) when they never chose one."""
    return get_profile(athena.db, str(person or ""), default_timezone=athena.config.timezone).zone()
