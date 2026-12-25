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
- Redraft: a form asks what should change. The draft is rejected with that note, which the next run is given with the old
  text (rework.py), and a run starts at once as whoever asked. The new draft never sends itself.
- Edit: a form with the whole text. Saving makes a new revision, and the same cards show it; "Save and send" also approves
  it, as whoever edited it.
- Quick rewrite: one model call with no tools rewrites the draft (rewrites.py). The result is its next revision, with a card
  of its own; when nothing usable came back, the old card returns.
- Investigate: the draft stays, and a run starts as whoever asked that digs deeper, says what it found, and writes a new
  draft or says why this one holds (rework.py). Then the new draft's card follows, or this one's comes back.
- On a proposal to close without a reply: Write a reply instead (a redraft with a fixed note), and Closing reply (a rewrite).
- Close (spam, merged or duplicate, nothing to answer): the card asks first, and "Close it" closes the conversation in the
  helpdesk and here, through the proposal a person approves (no_reply.by_person) with every check that has. Nothing is
  sent. Leave open, no reply: the ticket is marked, its drafts are dismissed, and Athena leaves it alone until the
  customer writes again.
- Assign to: a person on the ticket's inbox owns it, as with the console's Assign, and the draft waits for them.
  "Someone else in FreeScout" gives it to a FreeScout user Athena doesn't know: its drafts are dismissed and Athena
  leaves the ticket to them.
- Teach a rule (teach.py): how replies are written, or which tickets Athena leaves alone, said once in a form.
While a ticket is skipped or snoozed, no reply on it is scheduled to send itself, and one that was is not sent
(autosend.py asks hands_off): a press that comes before auto-send has looked at the draft counts all the same. So does
opening Redraft or Edit, a rewrite and an assignment (rework.in_hand).

Who may: the chat user must be someone Athena knows, and must be able to approve that draft (a reviewer, the case in
their scope, the level within their cap: dispatcher.may_approve), whatever the button says about itself. Anyone else
changes nothing, is told so in a line only they see, and the try is in the audit log (card.unmapped_user, card.denied).
A press on a card whose draft no longer waits changes nothing either: the person is told the card is out of date, and
the card is closed with what became of its draft. Slack delivers a press twice now and then, so every action can run
twice: the second time it finds its work done, changes nothing, and gives the same line.

`press` and `submit` are the two ways in (ChatBot.on_action, ChatBot.on_dialog: everything whose id starts with PREFIX).
The actions themselves (`skip`, `draft_again`, `snooze`, `stop`) are plain functions that check who asks, do the work,
write the audit entry and return the line for the card, so another surface can call the same ones. ACTIONS and CHOICES
say which button and which menu choice does what: a new one gets a line there, and a form its handler in FORMS and what
is checked before it closes in CHECKS. A choice may carry a detail after a colon ("assign:<person>").

Kept in kv namespace "card_snoozes", one entry per snoozed draft: {"case_id", "revision", "until", "by", "at"}, gone
once its time has come. With the flag off no press does anything and no card comes back.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any
from weakref import WeakValueDictionary
from zoneinfo import ZoneInfo

from sqlalchemy import delete, select

from . import cards, closing, hands_off, no_reply, owner_sla, permissions, rework, rewrites
from .autosend import AutoSendError
from .connectors.chat_bot import Button, button_value, private
from .db import KV, Approval, AuditEvent, Case, Draft, now
from .db_autosend import AutoSend
from .db_inbound import has_reply_channel
from .dispatch import ANSWER_KINDS, WITHDRAWN, DispatchError
from .events import CUSTOMER_FACING_KINDS
from .helpdesk import freescout_user_id, helpdesk_users, parse_time
from .policy import Level
from .profile import get_profile
from .recheck import RecheckError

if TYPE_CHECKING:
    from .identity import Principal
    from .runtime import Athena

log = logging.getLogger("athena.card_actions")

PREFIX = "athena_card_"  # every action id and form of the new card starts with this (ChatBot.on_action, on_dialog)
SKIP, STOP, AGAIN, MORE = PREFIX + "skip", PREFIX + "stop", PREFIX + "again", PREFIX + "more"
CLOSE_IT, BACK = PREFIX + "close_it", PREFIX + "back"
ASSIGN_FORM = PREFIX + "assign_form"
REDRAFT, EDIT = PREFIX + "redraft", PREFIX + "edit"
REDRAFT_FORM, EDIT_FORM = PREFIX + "redraft_form", PREFIX + "edit_form"
DIG, QUICK = PREFIX + "dig", PREFIX + "quick"
INSTEAD, CLOSING = PREFIX + "reply_instead", PREFIX + "closing"
MENUS = (MORE, QUICK)  # ids of menus: what they send is "<choice>|<the draft's key>", and CHOICES says what the choice does
SNOOZE_1H, SNOOZE_3H, SNOOZE_TOMORROW = "snooze_1h", "snooze_3h", "snooze_tomorrow"
# How long each choice snoozes for; None is tomorrow at TOMORROW_AT, in the person's own time zone.
SNOOZES: dict[str, timedelta | None] = {SNOOZE_1H: timedelta(hours=1), SNOOZE_3H: timedelta(hours=3), SNOOZE_TOMORROW: None}
TOMORROW_AT = time(11, 0)
SNOOZE_NS = "card_snoozes"
TEACH_WRITING, TEACH_LEAVE = "teach_writing", "teach_leave"  # choices of the More menu, and with PREFIX the ids of their forms
REPLY_KINDS = (*ANSWER_KINDS, "followup")  # a reply to a customer: the drafts whose card gets the new actions
CARD_KINDS = (*REPLY_KINDS, no_reply.KIND)  # and a proposal to close without one, which gets a row of its own
SKIP_REASON = "I'll handle it myself"  # why a skipped draft was dismissed, as its record and its case say it
SKIPPED = "Skipped by {name}. Athena leaves this ticket to you until you have replied."
AGAIN_WORDS = "Draft it after all"
ON_ITS_WAY = "New draft on its way"
# Each Close choice of the menu, as the reason it is closed for (no_reply.PERSON_CATEGORIES) and how the card says it.
CLOSES = {"close_spam": ("spam", "spam"), "close_duplicate": ("duplicate", "merged or duplicate"),
          "close_nothing": ("customer_ended", "nothing to answer")}
GIVEN_REASON = "Assigned to {name} in FreeScout"  # why the drafts of a ticket given to a FreeScout user were dismissed
LEAVE_OPEN = "leave_open"
NO_REPLY_REASON = "No reply needed"
LEFT_OPEN = "No reply needed, marked by {name}. The ticket stays open."
ASSIGN, ASSIGN_ME, ASSIGN_ELSE = "assign", "assign:me", "assign_else"
MAX_NAMED = 8  # people named in the menu, "Assign to me" among them
MAX_LISTED = 100  # what Slack shows in one list
SHOW_DRAFT = "Show the draft"
MAX_EDIT = 3000  # characters a form's text field takes
SAVE, SEND = "save", "send"  # what the Edit form does with the text

_NOT_CLOSED = re.compile(r"\A(?:RuntimeError: )?not closed: ")  # how the close tool starts a refusal: the card says that itself
PRESETS = rewrites.PRESETS
REWRITES_NS = "card_rewrites"  # kv: case id -> when its quick rewrites of the last hour were asked for
MAX_REWRITES = 10  # per ticket and hour
REPLY_INSTEAD = "Write a reply to the customer instead of closing without one."
CLOSING_INSTEAD = "A closing reply was asked for instead"  # why a proposal to close was dismissed
_rewriting: set[str] = set()  # drafts that are being rewritten now
# One press at a time per draft (`press`), and one change at a time per ticket for what waits on a helpdesk: a press that
# comes twice finds its work done.
_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


class Refused(Exception):
    """A press that changes nothing. The words are for the person who pressed, and only they see them."""


class Denied(Refused):
    """This person may not do that on this draft. Their press leaves the card as it is for everyone else."""


class OutOfDate(Refused):
    """The card's draft no longer waits for a person: it was decided, replaced or set aside since the card was shown."""


@dataclass(frozen=True)
class Input:
    """One field of a form: free text, or one pick from `choices` (the words, the value): a list, or radio buttons."""

    name: str
    label: str
    kind: str = "text"  # text | select | radio
    value: str = ""  # what it starts with
    choices: tuple[tuple[str, str], ...] = ()
    max_length: int | None = None
    hint: str = ""
    optional: bool = False
    multiline: bool = True  # free text: a box, or one line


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
    choice: str  # what a menu sent with it, or a button that says more than its draft; "" for the others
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
    now: bool = False  # don't wait for another press on the same draft: a form must open within seconds


# ----- which card, and what is on it --------------------------------------------------------------------------------------


def offered(athena: Athena, described: dict[str, Any]) -> bool:
    """Whether this draft's card gets the new actions: the flag is on, and it is a reply to a customer, or a
    proposal to close without one (CARD_KINDS), on a customer's ticket, below L5. Every other card keeps the row it has."""
    if not cards.enabled(athena):
        return False
    with athena.db.session() as s:
        case = s.get(Case, str(described.get("case_id") or ""))
    return _fits(described.get("kind"), described.get("level"), case)


def _fits(kind: Any, level: Any, case: Case | None, kinds: tuple[str, ...] = CARD_KINDS) -> bool:
    return kind in kinds and int(level or 0) < Level.RESTRICTED and case is not None and case.kind == "customer"


def scheduled(athena: Athena, described: dict[str, Any]) -> bool:
    """Whether Athena has this draft, at this revision, scheduled to send itself (autosend.py): then its card has Stop."""
    with athena.db.session() as s:
        return s.scalar(select(AutoSend.id).where(AutoSend.draft_id == str(described.get("id") or ""), AutoSend.status == "scheduled",
                                                  AutoSend.revision == described.get("revision")).limit(1)) is not None


# ----- the two ways in ------------------------------------------------------------------------------------------------------


async def press(bot: Any, *, user: str, action: str, value: str, channel: str, message_id: str, thread: str | None,
                trigger: str | None, does: Does | None = None) -> None:
    """ChatBot.on_action: someone pressed a button of the new card, or chose from one of its menus. Who they are is
    looked up first; what the button says about its draft is checked by the action itself. `does` is for a
    button only that surface has (telegram_cards.py); ACTIONS and CHOICES answer for the others."""
    athena = bot.ctx.runtime
    if athena is None or not cards.enabled(athena):
        return
    choice, key = "", value
    if action in MENUS or "|" in value:
        choice, _, key = value.partition("|")
    does = does or (CHOICES.get(choice.partition(":")[0]) if action in MENUS else ACTIONS.get(action))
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
    if does.now:
        await _run(click, does.run)
        return
    async with _turn(f"press:{draft_id}"):
        await _run(click, does.run)


async def _run(c: Click, work: Callable[[Click], Awaitable[None]]) -> None:
    """Do what was pressed or sent in. What an action refuses, only the person who asked is told."""
    try:
        await work(c)
    except OutOfDate:
        # The card that was pressed is closed with the draft's others, also when the tick had given it up before.
        cards.remember(c.athena, c.draft_id, c.bot.name, c.channel, c.message_id)
        became = await cards.close_stale(c.athena, c.draft_id)
        await _tell(c, f"This card is out of date. {became or ''}".strip())
    except Refused as e:
        await _tell(c, str(e))


async def _tell(c: Click, words: str) -> None:
    await c.bot.ephemeral(c.channel, c.user, c.bot.escape(words), thread=c.thread)


def _turn(key: str) -> asyncio.Lock:
    lock = _locks.get(key)
    if lock is None:
        lock = _locks[key] = asyncio.Lock()
    return lock


def check(callback: str, values: dict[str, str]) -> dict[str, str]:
    """What is wrong with a form of the new card, by field, before it closes: {} when nothing is."""
    found = CHECKS.get(callback)
    return found(values) if found is not None else {}


async def _open(c: Click, callback: str, title: str, inputs: list[Input], *, submit: str = "Save",
                more: dict[str, str] | None = None) -> None:
    """Open a form for the person who pressed. What it needs to find its card again travels in the form, with `more`."""
    from .connectors import slack_cards  # the one surface with forms like these

    meta = {"key": c.key, "channel": c.channel, "ts": c.message_id, "thread": c.thread, **(more or {})}
    try:
        if not c.trigger or c.bot.surface != "slack":
            raise ValueError("no form can be shown here")
        await slack_cards.open_form(c.bot, c.trigger, callback, title, inputs, meta, submit=submit)
    except Exception as e:  # noqa: BLE001 - Slack said no, or took too long: nothing has happened yet
        log.warning("could not open the form %s for draft %s (%s)", callback, c.draft_id, type(e).__name__)
        raise Refused("The form could not be opened. Press the button again, or use the console.") from None


def _saves(work: Callable[[Click, dict[str, str]], Awaitable[None]]) -> Callable[..., Awaitable[dict[str, str]]]:
    """A form's handler (FORMS) from what it does: the press it came from is put together again from the form's meta."""
    async def handler(bot: Any, *, person: Principal, user: str, values: dict[str, str], meta: dict[str, Any]) -> dict[str, str]:
        key = str(meta.get("key") or "")
        draft_id, revision, _ = button_value(key)
        if draft_id and revision.isdigit():
            click = Click(bot.ctx.runtime, bot, person, user, key, draft_id, int(revision), "", str(meta.get("channel") or ""),
                          str(meta.get("ts") or ""), meta.get("thread"), None)
            async with _turn(f"press:{draft_id}"):
                await _run(click, lambda c: work(c, values))
        return {}
    return handler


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


async def _redraft(c: Click) -> None:
    draft, _ = _allowed(c.athena, c.draft_id, c.person, "redraft", c.via)
    _may_work(c.athena, draft, c.person, "redraft", c.via)
    _waiting(draft, c.revision)
    inputs = [Input("note", "What should change?", max_length=rework.MAX_NOTE, hint="Athena writes a new draft from this. Nothing is sent.")]
    await ask(c, draft, "redraft", lambda: _open(c, REDRAFT_FORM, "Redraft", inputs))


def _check_note(values: dict[str, str]) -> dict[str, str]:
    note = (values.get("note") or "").strip()
    if not note:
        return {"note": "Say what should change."}
    return {"note": f"Keep it under {rework.MAX_NOTE:,} characters."} if len(note) > rework.MAX_NOTE else {}


async def _redraft_saved(c: Click, values: dict[str, str]) -> None:
    if (wrong := _check_note(values)):
        raise Refused(wrong["note"])
    note = values["note"].strip()
    twice = _done_before(c, lambda draft: _redrafted(c.athena, draft, note))
    line = await redraft(c.athena, c.draft_id, c.revision, c.person, note, via=c.via)
    _its_card(c, twice)
    await cards.close(c.athena, c.draft_id, line)


async def _edit(c: Click) -> None:
    draft, _ = _allowed(c.athena, c.draft_id, c.person, "edit", c.via)
    _waiting(draft, c.revision)
    if len(draft.body) > MAX_EDIT:
        raise Refused(f"This draft is too long to edit here. Edit it in the console: {c.athena.dispatcher.describe(draft)['console_url']}")
    inputs = [Input("body", "Reply to the customer", value=draft.body, max_length=MAX_EDIT),
              Input("then", "Then", "radio", value=SAVE, choices=(("Just save", SAVE), ("Save and send", SEND)))]
    await ask(c, draft, "edit", lambda: _open(c, EDIT_FORM, "Edit the reply", inputs))


def _check_edit(values: dict[str, str]) -> dict[str, str]:
    return {} if (values.get("body") or "").strip() else {"body": "The reply can't be empty."}


async def _edit_saved(c: Click, values: dict[str, str]) -> None:
    if (wrong := _check_edit(values)):
        raise Refused(wrong["body"])
    _its_card(c, _done_before(c, lambda draft: _edited(c.athena, draft, c.person.id, values["body"])))
    await edit(c.athena, c.draft_id, c.revision, c.person, values["body"], send=values.get("then") == SEND, via=c.via)


async def _reply_instead(c: Click) -> None:
    twice = _done_before(c, lambda draft: _redrafted(c.athena, draft, REPLY_INSTEAD))
    line = await redraft(c.athena, c.draft_id, c.revision, c.person, REPLY_INSTEAD, via=c.via, preset="reply_instead")
    _its_card(c, twice)
    await cards.close(c.athena, c.draft_id, line)


async def _rewrite(c: Click) -> None:
    draft = c.athena.dispatcher.get(c.draft_id)
    _its_card(c, draft is None or draft.status != "pending")
    await rewrite(c.athena, c.draft_id, c.revision, c.person, c.choice or "closing", via=c.via)


async def _dig(c: Click) -> None:
    twice = _done_before(c, lambda draft: _digging(c.athena, draft))
    line = investigate(c.athena, c.draft_id, c.revision, c.person, via=c.via)
    _its_card(c, twice)
    if not twice:
        await cards.close(c.athena, c.draft_id, line)


async def _ask_close(c: Click) -> None:
    """A Close choice closes nothing: the card asks first."""
    draft, case = _allowed(c.athena, c.draft_id, c.person, "close", c.via)
    _may_work(c.athena, draft, c.person, "close", c.via)
    _waiting(draft, c.revision)
    cards.remember(c.athena, c.draft_id, c.bot.name, c.channel, c.message_id)
    question = f"Close {_ticket(c.athena, case)} without a reply? ({CLOSES[c.choice][1]})"
    await cards.pause(c.athena, c.draft_id, question, only=(c.bot.name, c.channel, c.message_id),
                      buttons=[Button("Close it", CLOSE_IT, f"{c.choice}|{c.key}", style="danger"), Button("Cancel", BACK, c.key)])


async def _close_it(c: Click) -> None:
    twice = _done_before(c, lambda draft: _closed_line(c.athena, draft.case_id))
    try:
        line = await close_without_reply(c.athena, c.draft_id, c.revision, c.person, c.choice, via=c.via)
    except (Denied, OutOfDate):
        raise
    except Refused:
        _its_card(c, False)
        await cards.refresh(c.athena, c.draft_id)
        raise
    _its_card(c, twice)
    await cards.close(c.athena, c.draft_id, line)


async def _back(c: Click) -> None:
    """Cancel under a question, or Show the draft on the card of a ticket that was assigned: the card as it was."""
    draft, _ = _allowed(c.athena, c.draft_id, c.person, "show", c.via)
    _waiting(draft, c.revision)
    _its_card(c, False)
    await cards.refresh(c.athena, c.draft_id)


async def _leave_open(c: Click) -> None:
    twice = _done_before(c, lambda draft: _dismissed_by(draft, NO_REPLY_REASON))
    line = leave_open(c.athena, c.draft_id, c.revision, c.person, via=c.via)
    _its_card(c, twice)
    await cards.close(c.athena, c.draft_id, line)


async def _assign(c: Click) -> None:
    to = c.choice.partition(":")[2]
    to = c.person.id if to == "me" else to
    twice = _done_before(c, lambda draft: _owned(c.athena, draft.case_id, to))
    line = await assign(c.athena, c.draft_id, c.revision, c.person, to, via=c.via)
    _its_card(c, twice)
    await cards.close(c.athena, c.draft_id, line, buttons=[Button(SHOW_DRAFT, BACK, c.key)])


async def _assign_else(c: Click) -> None:
    draft, case = _allowed(c.athena, c.draft_id, c.person, "assign", c.via)
    _may_work(c.athena, draft, c.person, "assign", c.via)
    _waiting(draft, c.revision)
    people = helpdesk_people(c.athena, case)
    if not people:
        raise Refused("Athena knows nobody else in FreeScout to give it to.")
    listed = tuple((name, user_id) for user_id, name in people[:MAX_LISTED])
    await _open(c, ASSIGN_FORM, "Assign in FreeScout", [Input("user", "Who takes this ticket?", "select", choices=listed)])


async def _assign_saved(c: Click, values: dict[str, str]) -> None:
    to = str(values.get("user") or "")
    twice = _done_before(c, lambda draft: _given(c.athena, draft, to))
    line = await assign_in_helpdesk(c.athena, c.draft_id, c.revision, c.person, to, via=c.via)
    _its_card(c, twice)
    await cards.close(c.athena, c.draft_id, line)


async def _teach(c: Click) -> None:
    from . import teach  # it imports this module

    await teach.open_form(c)


async def _taught(bot: Any, **sent: Any) -> dict[str, str]:
    from . import teach

    return await teach.save(bot, **sent)


def _teachable(values: dict[str, str]) -> dict[str, str]:
    from . import teach

    return teach.check(values)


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
ACTIONS: dict[str, Does] = {SKIP: Does("skip", _skip), STOP: Does("stop", _stop), AGAIN: Does("draft_again", _again),
                            REDRAFT: Does("redraft", _redraft, now=True), EDIT: Does("edit", _edit, now=True),
                            DIG: Does("investigate", _dig), INSTEAD: Does("redraft", _reply_instead),
                            CLOSING: Does("rewrite", _rewrite, now=True),
                            CLOSE_IT: Does("close", _close_it), BACK: Does("show", _back)}
CHOICES: dict[str, Does] = {**{choice: Does("snooze", _snooze) for choice in SNOOZES},
                            **{choice: Does("rewrite", _rewrite, now=True) for choice in PRESETS},
                            **{choice: Does("close", _ask_close) for choice in CLOSES},
                            LEAVE_OPEN: Does("leave_open", _leave_open), ASSIGN: Does("assign", _assign),
                            ASSIGN_ELSE: Does("assign", _assign_else, now=True),
                            TEACH_WRITING: Does("teach_writing", _teach, now=True), TEACH_LEAVE: Does("teach_leave", _teach, now=True)}
# What each form does once it is sent in, by callback id: it is called with the bot, person, user, values and meta, and
# returns field errors to show, or {} to close the form.
FORMS: dict[str, Callable[..., Awaitable[dict[str, str]]]] = {
    ASSIGN_FORM: _saves(_assign_saved), REDRAFT_FORM: _saves(_redraft_saved), EDIT_FORM: _saves(_edit_saved),
    PREFIX + TEACH_WRITING: partial(_taught, kind=TEACH_WRITING), PREFIX + TEACH_LEAVE: partial(_taught, kind=TEACH_LEAVE)}
# What is checked before a form closes, by callback id: from its values, the errors to show by field.
CHECKS: dict[str, Callable[[dict[str, str]], dict[str, str]]] = {
    REDRAFT_FORM: _check_note, EDIT_FORM: _check_edit, PREFIX + TEACH_WRITING: _teachable, PREFIX + TEACH_LEAVE: _teachable}


# ----- who may --------------------------------------------------------------------------------------------------------------


# The guard of every action on a draft is these two, in this order: `_allowed` (may this person press this button on
# this card), then `_waiting` (does the draft still wait, at the revision the button carries). An action whose work can
# be found done already looks for that in between, so a press that arrives twice is not called out of date.


def _allowed(athena: Athena, draft_id: str, person: Principal, verb: str, via: str,
             kinds: tuple[str, ...] = REPLY_KINDS) -> tuple[Draft, Case]:
    """The draft and the customer's ticket it answers, when this person could approve it: it exists, its case is in
    their scope, they are a reviewer and its level is within their cap (dispatcher.may_approve). Otherwise nothing
    changes and the try is in the audit log. `kinds`: the drafts whose card has the button. A draft whose card never had the new buttons is refused too: whoever
    sent that press made it up."""
    draft = athena.dispatcher.get(draft_id)
    try:
        athena.dispatcher.may_approve(draft_id, person.id)
        if draft is None:  # it came to be this instant: as good as not there
            raise DispatchError("draft not found")
    except DispatchError as e:
        _denied(athena, draft, draft_id, person, verb, str(e), via)
        raise Denied(f"Not done: {e}") from None
    with athena.db.session() as s:
        case = s.get(Case, draft.case_id) if draft.case_id else None
    if case is None or not _fits(draft.kind, draft.required_level, case, kinds):
        raise Denied("That button doesn't belong on this draft's card.")
    return draft, case


def _may_work(athena: Athena, draft: Draft, person: Principal, verb: str, via: str) -> None:
    """The person may work cases, which the console asks for as well before it closes, assigns or drafts."""
    if permissions.lacks(person, "work_cases"):
        _denied(athena, draft, draft.id, person, verb, "may not work cases", via)
        raise Denied(f"Not done: {permissions.only_words('work_cases')}.")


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
    draft, case = _allowed(athena, draft_id, person, "skip", via, CARD_KINDS)
    if (by := _skipped_by(draft)) is not None:
        return SKIPPED.format(name=_name(athena, by))  # pressed twice: nothing is left to do
    _waiting(draft, revision)
    dismissed = _dismiss(athena, draft, person, SKIP_REASON, via)
    hands_off.hold(athena, case, why="skip", by=person.id)
    athena.db.audit(athena.config.organization_id, person.id, "case.skipped", case.id, draft_id=draft.id, dismissed=dismissed, via=via)
    try:
        owner_sla.claim(athena, case.id, person.id)
    except owner_sla.SlaError:
        pass  # nobody waits on it, or it is not in their inboxes: there is nothing to take on, and that is fine
    return SKIPPED.format(name=_name(athena, person.id))


def _skipped_by(draft: Draft) -> str | None:
    """Who skipped this draft's ticket, when that is how the draft left review."""
    return _dismissed_by(draft, SKIP_REASON)


def _dismissed_by(draft: Draft, reason: str) -> str | None:
    """Who dismissed this draft for that very reason, when that is how it left review."""
    record = (draft.meta or {}).get(WITHDRAWN)
    if draft.status == "superseded" and isinstance(record, dict) and record.get("dismissed") and record.get("reason") == reason:
        return str(record.get("by") or "")
    return None


def _dismiss(athena: Athena, draft: Draft, person: Principal, reason: str, via: str) -> int:
    """Dismiss every customer-facing draft that waits on this draft's ticket, for one reason. Returns how many."""
    with athena.db.session() as s:
        others = list(s.scalars(select(Draft.id).where(Draft.case_id == draft.case_id, Draft.id != draft.id, Draft.status == "pending",
                                                       Draft.kind.in_(CUSTOMER_FACING_KINDS)).order_by(Draft.created_at)))
    try:
        # The card's own draft first: when someone decided it at this very moment, nothing else is touched.
        if not athena.recheck.dismiss([draft.id], actor=person.id, reason=reason, via=via).withdrawn:
            raise OutOfDate
        return 1 + athena.recheck.dismiss(others, actor=person.id, reason=reason, via=via).withdrawn
    except RecheckError as e:
        raise Refused(f"Not done: {e}") from None


def draft_again(athena: Athena, draft_id: str, person: Principal, *, via: str) -> str:
    """Draft it after all, on the card of a skipped ticket: the skip is lifted (hands_off.lift, which writes who ended
    whose) and a draft is started now, as `person` (Athena.queue_case, like "Draft a reply" in the console). Returns
    the card's line: a draft is on its way, or why none could start (the ticket then stays flagged, and the loop
    drafts it when it can). Only on the card of a draft that was skipped. The button stays on that card for as long
    as nobody presses it, so the ticket may have moved on: a hold someone set since for another reason (a teammate
    snoozed its new draft) is theirs to end, and the press is refused."""
    draft, case = _allowed(athena, draft_id, person, "draft_again", via, CARD_KINDS)
    if _skipped_by(draft) is None:
        raise Refused("That button doesn't belong on this draft's card.")
    _may_work(athena, draft, person, "draft_again", via)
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


def _take_over(athena: Athena, draft: Draft, person: Principal, note: str, *, to: str) -> str:
    """This person is deciding the draft now, so it no longer sends itself: the send planned for it is cancelled, and none
    is planned later. A card is out before auto-send looks at its draft (Dispatcher.submit), so there may be no plan yet
    to cancel. Refused when the reply is going out already. Returns what `_stop_send` does."""
    ended = _stop_send(athena, draft, person, note)
    if ended in ("sending", "sent"):
        raise Refused(f"Too late to {to}: this reply is going out now.")
    rework.take_in_hand(athena, draft, person.id)
    return ended


async def ask(c: Click, draft: Draft, to: str, opens: Callable[[], Awaitable[None]]) -> None:
    """Open what this person types their note or edit in. The draft must not send itself while they type, and it goes on
    waiting for a person when they send nothing in. The cards say so when a send was stopped."""
    stopped = _take_over(c.athena, draft, c.person, f"{to} opened from {c.via}", to=to)
    try:
        await opens()
    finally:
        if stopped:
            _its_card(c, False)
            await cards.refresh(c.athena, c.draft_id, changed_only=True)


# ----- Redraft, and Edit ------------------------------------------------------------------------------------------------------


async def redraft(athena: Athena, draft_id: str, revision: int, person: Principal, note: str, *, via: str,
                  preset: str | None = None) -> str:
    """Redraft: the draft is rejected with `note`, and a run starts now as `person` that is given the note and the old
    text (rework.py). What it writes waits for a person, always. `preset` is kept with the note. Returns the card's line,
    which says a draft is on its way, or why none could start: then the note waits for the next run on the ticket."""
    draft, case = _allowed(athena, draft_id, person, "redraft", via, CARD_KINDS)
    _may_work(athena, draft, person, "redraft", via)
    note = note.strip()
    if not note or len(note) > rework.MAX_NOTE:
        raise Refused(_check_note({"note": note})["note"])
    async with _turn(f"case:{case.id}"):
        draft = athena.dispatcher.get(draft_id) or draft
        if (by := _redrafted(athena, draft, note)) is not None:  # sent in twice: its run was started the first time
            return _asked_line(athena, by, note)
        _waiting(draft, revision)
        before = athena.db.kv_get(rework.NS, case.id)
        rework.note(athena, draft, person.id, note, preset=preset)  # first: it reads the wait the reject could end
        try:
            await athena.dispatcher.reject(draft.id, person.id, note=f"Redraft: {note}", via=via)
        except DispatchError as e:
            athena.db.kv_set(rework.NS, case.id, before)
            raise Refused(f"Not done: {e}") from None
        answer = athena.queue_case(case.id, person.id)
    athena.db.audit(athena.config.organization_id, person.id, "draft.redraft_asked", case.id, draft_id=draft.id, preset=preset,
                    queued=bool(answer.get("queued")), ai=answer.get("with"), via=via)
    return f"{_asked_line(athena, person.id, note)} {_started(answer)}"


def _asked_line(athena: Athena, by: Any, note: str) -> str:
    return f"Redraft asked by {_name(athena, by)}: “{cards._words(note)}”."


def _started(answer: dict[str, Any]) -> str:
    """What became of the run that was asked for (Athena.queue_case), for a card in a team channel."""
    if answer.get("queued"):
        ai = str(answer.get("with") or "")
        return f"{ON_ITS_WAY} ({'their own ' + ai.removeprefix('Your ') if ai.startswith('Your ') else ai})."
    return f"No new draft yet: {private(str(answer.get('reason') or 'it could not start'))}"


def _redrafted(athena: Athena, draft: Draft, note: str) -> str | None:
    """Who asked for this very redraft, when that is how the draft left review."""
    if draft.status != "rejected":
        return None
    with athena.db.session() as s:
        return s.scalar(select(Approval.approver).where(Approval.draft_id == draft.id, Approval.decision == "reject",
                                                        Approval.note == f"Redraft: {note}").limit(1))


async def edit(athena: Athena, draft_id: str, revision: int, person: Principal, text: str, *, send: bool, via: str) -> str:
    """Edit: `text` becomes a new revision by `person` (Dispatcher.edit), and the draft's cards show it, with buttons that
    approve it. With `send` that revision is approved by them and sent, and the cards close. When the dispatcher refuses
    to send it, the edit stays saved and they are told why (Refused). Returns what was done."""
    draft, case = _allowed(athena, draft_id, person, "edit", via)
    text = text.replace("\r\n", "\n")
    if not text.strip():
        raise Refused("The reply can't be empty.")
    async with _turn(f"case:{case.id}"):
        draft = athena.dispatcher.get(draft_id) or draft
        if (made := _edited(athena, draft, person.id, text)) is not None:
            return f"Saved as r{made.revision}."  # sent in twice: the first one saved it, and sent it when asked to
        _waiting(draft, revision)
        changed = text.strip() != draft.body.replace("\r\n", "\n").strip()
        if not changed and not send:
            raise Refused("Nothing changed.")
        if changed:
            try:
                new = athena.dispatcher.edit(draft.id, body=text, editor=person.id)
            except DispatchError as e:
                raise Refused(f"Not saved: {e}") from None
            cards.repoint(athena, draft.id, new.id)
            athena.db.audit(athena.config.organization_id, person.id, "draft.edited", case.id, draft_id=new.id, edited_from=draft.id,
                            revision=new.revision, via=via)
        else:
            new = draft
        if not send:
            await cards.refresh(athena, new.id)
            return f"Saved as r{new.revision}."
        try:
            done = await athena.dispatcher.approve(new.id, person.id, revision=new.revision, content_hash=new.content_hash, via=via)
            why = "" if done.status == "sent" else "it needs another person's approval too"
        except DispatchError as e:
            why = str(e)
        if why:
            await cards.refresh(athena, new.id)  # it still waits: the cards show the edit
            await cards.close_stale(athena, new.id)  # or it doesn't (a teammate answered, delivery failed): they say so
            saved = f"Saved as r{new.revision}, but not sent" if changed else "Not sent"
            raise Refused(f"{saved}: {private(why)}")
    line = f"{'Edited and approved' if changed else 'Approved'} by {_name(athena, person.id)} (r{new.revision}): sent"
    await cards.close(athena, new.id, line)
    return line


def _edited(athena: Athena, draft: Draft, by: str, text: str) -> Draft | None:
    """The revision this person made of this draft with that very text, when that is how the draft left review."""
    if draft.status != "superseded":
        return None
    with athena.db.session() as s:
        newer = s.scalars(select(Draft).where(Draft.thread_key == draft.thread_key, Draft.revision > draft.revision, Draft.created_by == by))
        return next((d for d in newer if (d.meta or {}).get("edited_from") == draft.id and d.body == text.replace("\r\n", "\n")), None)


# ----- Quick rewrite, and Investigate -----------------------------------------------------------------------------------------


async def rewrite(athena: Athena, draft_id: str, revision: int, person: Principal, preset: str, *, via: str) -> str:
    """Quick rewrite: one model call rewrites the draft the way `preset` says (PRESETS), and the result takes its place as
    a draft of its own that waits for a person, with its claim check and its card (Dispatcher.submit). Meanwhile the old
    cards say it is being rewritten. When the call fails, or its text may not be used, they come back and Refused says
    why. From a proposal to close without a reply, "closing" writes the reply and the proposal is dismissed. Returns the
    line the old cards close with."""
    draft, case = _allowed(athena, draft_id, person, "rewrite", via, CARD_KINDS)
    _may_work(athena, draft, person, "rewrite", via)
    proposal = draft.kind == no_reply.KIND
    if preset not in PRESETS or (proposal and preset != "closing"):
        raise Refused("That choice isn't on this card any more.")
    if draft.id in _rewriting:
        raise Refused("Already rewriting.")
    _waiting(draft, revision)
    _count_rewrite(athena, case.id)
    _take_over(athena, draft, person, f"rewritten from {via}", to="rewrite")
    label, name = PRESETS[preset].label, _name(athena, person.id)
    _rewriting.add(draft.id)
    try:
        await cards.pause(athena, draft.id, f"Rewriting ({label}) for {name}…", comes_back=True)
        try:
            text = await rewrites.compose(athena, draft, person.id, PRESETS[preset])
        except Exception as e:  # noqa: BLE001 - whatever went wrong, the draft still waits and its card has to come back
            await cards.refresh(athena, draft.id)
            if not isinstance(e, rewrites.CannotRewrite):
                log.exception("rewriting draft %s failed", draft.id)
            raise Refused(f"Not rewritten: {private(str(e)) if isinstance(e, rewrites.CannotRewrite) else 'something went wrong.'}") from None
        # From here to the new draft nothing is awaited: a draft decided or overtaken during the call is not written over.
        draft = athena.dispatcher.get(draft.id) or draft
        _waiting(draft, revision)
        if proposal:
            try:
                if not athena.recheck.dismiss([draft.id], actor=person.id, reason=CLOSING_INSTEAD, via=via).withdrawn:
                    raise OutOfDate
            except RecheckError as e:
                raise Refused(f"Not done: {e}") from None
        new = rewrites.make(athena, draft, person.id, preset, text)
        athena.db.audit(athena.config.organization_id, person.id, "draft.rewritten", case.id, preset=preset, to=new.id, via=via,
                        **{"from": draft.id})
        line = f"Rewritten ({label}) for {name}: r{new.revision} has its own card."
        await cards.close(athena, draft.id, line)
        await athena.dispatcher.submit(new)
        return line
    finally:
        _rewriting.discard(draft_id)


def _count_rewrite(athena: Athena, case_id: str) -> None:
    """One more quick rewrite on this ticket, unless it has had its share of this hour."""
    since = (now() - timedelta(hours=1)).isoformat()
    recent = [t for t in athena.db.kv_get(REWRITES_NS, case_id) or [] if isinstance(t, str) and t >= since]
    if len(recent) >= MAX_REWRITES:
        raise Refused(f"This ticket had {MAX_REWRITES} quick rewrites in the last hour. Use Redraft or Edit, or try again later.")
    athena.db.kv_set(REWRITES_NS, case_id, [*recent, now().isoformat()])


def investigate(athena: Athena, draft_id: str, revision: int, person: Principal, *, via: str) -> str:
    """Investigate: a run starts now as `person` that digs deeper and says what it found (rework.DIG). The draft stays as
    it is meanwhile, and no longer sends itself. Returns the card's line. When no run can start nothing changes, and
    Refused says why."""
    draft, case = _allowed(athena, draft_id, person, "investigate", via)
    _may_work(athena, draft, person, "investigate", via)
    line = "Investigating deeper for {name}. The draft is kept; a new card follows."
    if (by := _digging(athena, draft)) is not None:
        return line.format(name=_name(athena, by))  # pressed twice: its run is going
    _waiting(draft, revision)
    if f"case:{case.id}" in athena._tasks:  # asked first: a person's refused start leaves the ticket on the queue
        raise Refused("Athena is already working this ticket. Try again when it is done.")
    if _stop_send(athena, draft, person, f"investigating from {via}") in ("sending", "sent"):
        raise Refused("Too late to investigate: this reply is going out now.")
    before = athena.db.kv_get(rework.NS, case.id)
    rework.note(athena, draft, person.id, "", preset=rework.INVESTIGATE)
    answer = athena.queue_case(case.id, person.id)
    if not answer.get("queued"):
        athena.db.kv_set(rework.NS, case.id, before)
        raise Refused(f"Not started: {answer.get('reason') or 'it could not start'}")
    athena.db.audit(athena.config.organization_id, person.id, "case.investigate_asked", case.id, draft_id=draft.id, ai=answer.get("with"),
                    via=via)
    return line.format(name=_name(athena, person.id))


def _digging(athena: Athena, draft: Draft) -> str | None:
    """Who asked for the deeper look at this draft that is going on now."""
    entry = rework.pending(athena, draft.case_id) if draft.case_id else None
    going = entry is not None and rework.wants_deep(entry) and entry["draft_id"] == draft.id and f"case:{draft.case_id}" in athena._tasks
    return str(entry.get("by") or "") if going else None


# ----- Close without a reply, and Leave open ----------------------------------------------------------------------------------


async def close_without_reply(athena: Athena, draft_id: str, revision: int, person: Principal, choice: str, *, via: str) -> str:
    """Close it: the conversation is closed in the helpdesk as `person`, and in Athena, and nothing is sent. It goes the
    way an approved "no reply needed" proposal goes (no_reply.by_person, Dispatcher.approve), so everything that path
    checks is checked: the customer wrote since, a teammate replied, the helpdesk can't say. `choice` is a key of CLOSES.
    Returns the card's line. Raises Refused, with the ticket open and its draft still waiting, when it was not closed."""
    draft, case = _allowed(athena, draft_id, person, "close", via)
    _may_work(athena, draft, person, "close", via)
    if choice not in CLOSES:
        raise Refused("That choice isn't on this card any more.")
    category, _ = CLOSES[choice]
    async with _turn(f"case:{case.id}"):
        if (line := _closed_line(athena, case.id)) is not None:
            return line  # pressed twice: nothing is left to close
        draft = athena.dispatcher.get(draft_id) or draft
        _waiting(draft, revision)
        try:
            proposal, made = no_reply.by_person(athena, case.id, category, by=person.id, read_at=draft.created_at,
                                                reason=f"{_name(athena, person.id)} said so on the approval card")
        except ValueError as e:
            raise Refused(f"Not closed: {e}.") from None
        try:
            done = await athena.dispatcher.approve(proposal.id, person.id, revision=proposal.revision, via=via,
                                                   content_hash=proposal.content_hash)
            why = "" if done.status == "sent" else "it needs another person's approval too"
        except DispatchError as e:
            why = _NOT_CLOSED.sub("", str(e))
        if why:
            if made:  # nobody else was asked, so nothing of it is left waiting
                athena.dispatcher.withdraw(proposal.id, actor=person.id, code="not_closed", reason=f"not closed: {why}"[:300], via=via)
            raise Refused(f"Not closed: {private(why)}")
    athena.db.audit(athena.config.organization_id, person.id, "case.no_reply_closed", case.id, draft_id=draft.id, category=category,
                    via=via)
    return _closed_line(athena, case.id) or f"Closed by {_name(athena, person.id)} without a reply."


def _closed_line(athena: Athena, case_id: str | None) -> str | None:
    """What a card says once its ticket was closed without a reply; None while it isn't."""
    with athena.db.session() as s:
        case = s.get(Case, str(case_id or ""))
    record = (case.meta or {}).get("no_reply") if case is not None and case.status == "closed" else None
    if not isinstance(record, dict):
        return None
    category = str(record.get("category") or "")
    said = next((words for known, words in CLOSES.values() if known == category), category.replace("_", " "))
    return f"Closed by {_name(athena, record.get('by'))} without a reply: {said}."


def leave_open(athena: Athena, draft_id: str, revision: int, person: Principal, *, via: str) -> str:
    """Leave open, no reply: the ticket is marked "No reply needed", what waits for the customer on it is dismissed, and
    Athena leaves it alone until the customer writes again (hands_off: "no_reply"). Nothing is closed. Returns the card's
    line."""
    draft, case = _allowed(athena, draft_id, person, "leave_open", via)
    _may_work(athena, draft, person, "leave_open", via)
    if (by := _dismissed_by(draft, NO_REPLY_REASON)) is not None:
        return LEFT_OPEN.format(name=_name(athena, by))
    _waiting(draft, revision)
    dismissed = _dismiss(athena, draft, person, NO_REPLY_REASON, via)
    with athena.db.session() as s:
        closing.mark(s.get(Case, case.id), "no_reply", reason=f"marked from {via}", by=person.id)
    hands_off.hold(athena, case, why="no_reply", by=person.id)
    athena.db.audit(athena.config.organization_id, person.id, "case.no_reply_marked", case.id, draft_id=draft.id, dismissed=dismissed,
                    via=via)
    return LEFT_OPEN.format(name=_name(athena, person.id))


# ----- Assign -------------------------------------------------------------------------------------------------------------------


def assignees(athena: Athena, described: dict[str, Any]) -> list[tuple[str, str]]:
    """The Assign choices of a card, as (the words, the choice). A card is read by everyone in its channel, so whoever
    presses is "me", first, and then the people on this ticket's inbox by name."""
    with athena.db.session() as s:
        case = s.get(Case, str(described.get("case_id") or ""))
    if case is None:
        return []
    named = _on_inbox(athena, case)
    found = [("Assign to me", ASSIGN_ME), *((f"Assign to {p.name}", f"{ASSIGN}:{p.id}") for p in named)] if named else []
    if helpdesk_people(athena, case):
        found.append(("Someone else in FreeScout…", ASSIGN_ELSE))
    return found


def _on_inbox(athena: Athena, case: Case) -> list[owner_sla.Person]:
    return sorted(owner_sla.workers_for(case, owner_sla.people(athena)), key=lambda p: p.name.casefold())[:MAX_NAMED - 1]


def helpdesk_people(athena: Athena, case: Case) -> list[tuple[str, str]]:
    """Who else this ticket can be given to in its helpdesk: (user id, name), by name, without the people the menu names.
    Empty when the connector can't assign, has no conversation for the ticket, or has not read its users yet."""
    conn = athena.connectors.get(case.connector) if case.connector else None
    if getattr(conn, "assign", None) is None or not case.thread_ref or not has_reply_channel(case.thread_ref, case.meta):
        return []
    known = {freescout_user_id(athena.db, conn.name, p.id) for p in _on_inbox(athena, case)}
    users = [(user_id, u.get("name") or f"FreeScout user {user_id}") for user_id, u in helpdesk_users(athena.db, conn.name).items()
             if user_id not in known]
    return sorted(users, key=lambda u: u[1].casefold())


async def assign(athena: Athena, draft_id: str, revision: int, person: Principal, to: str, *, via: str) -> str:
    """Assign to: `to` owns the ticket, as with the console's Assign (owner_sla.assign_to), and is told in their own DM
    when they have one. The draft keeps waiting, now for them: an automatic send planned for it is cancelled. Returns the
    card's line."""
    draft, case = _allowed(athena, draft_id, person, "assign", via)
    _may_work(athena, draft, person, "assign", via)
    line = f"Assigned to {_name(athena, to)} by {_name(athena, person.id)}. The draft waits for them."
    async with _turn(f"case:{case.id}"):
        draft = athena.dispatcher.get(draft_id) or draft
        _waiting(draft, revision)
        if athena.identity.get(to) is None:
            raise Refused("Athena doesn't know that person any more.")
        # Before anything is awaited, and also when they own the ticket already: the card says the draft waits.
        stopped = _take_over(athena, draft, person, f"assigned from {via}", to="assign")
        if _owned(athena, case.id, to):
            return line  # pressed twice, or they took it already: they are not told again
        try:
            await owner_sla.assign_to(athena, case.id, to, person.id)
        except owner_sla.SlaError as e:
            also = " The automatic send is stopped, so the draft waits for a person." if stopped else ""
            raise Refused(f"Not assigned: {e}{also}") from None
    if to != person.id:
        await owner_sla.send_private(athena, to, f"{_name(athena, person.id)} assigned you {_ticket(athena, case)}: {case.title}\n"
                                                 f"A draft waits for you: {athena.dispatcher.describe(draft)['console_url']}")
    with athena.db.session() as s:  # what taking it did in the helpdesk (owner_sla.take)
        took = s.scalars(select(AuditEvent.detail).where(AuditEvent.case_id == case.id, AuditEvent.action == "sla.taken")
                         .order_by(AuditEvent.id.desc())).first() or {}
    conn = athena.connectors.get(case.connector) if case.connector else None
    there_too = getattr(conn, "assign", None) is not None and not took.get("in_helpdesk")
    return line + (" Assign it in FreeScout too." if there_too else "")


def _owned(athena: Athena, case_id: str | None, to: str) -> bool | None:
    """True once this person took this wait on and is the ticket's owner, which is what assigning it does; else None."""
    with athena.db.session() as s:
        case = s.get(Case, str(case_id or ""))
    took = owner_sla.claim_of(athena, case) if case is not None else None
    return True if took is not None and case.assignee == to == took.get("user") and took.get("how") == "take" else None


async def assign_in_helpdesk(athena: Athena, draft_id: str, revision: int, person: Principal, to: str, *, via: str) -> str:
    """Someone else in FreeScout: the conversation is given to that FreeScout user (`to`, their id there). Then the case
    remembers them, what waits for the customer on it is dismissed, and Athena leaves the ticket to them (hands_off:
    "assigned"). FreeScout first: when it says no, nothing changes here. Returns the card's line."""
    draft, case = _allowed(athena, draft_id, person, "assign", via)
    _may_work(athena, draft, person, "assign", via)
    async with _turn(f"case:{case.id}"):
        draft = athena.dispatcher.get(draft_id) or draft
        if (given := _given(athena, draft, to)) is not None:
            return _given_line(athena, given)
        _waiting(draft, revision)
        name = dict(helpdesk_people(athena, case)).get(to)
        if name is None:
            raise Refused("Not assigned: pick someone from the list.")
        _take_over(athena, draft, person, f"assigned from {via}", to="assign")
        conn = athena.connectors.get(case.connector)
        try:
            await conn.assign(case.thread_ref, to)  # type: ignore[attr-defined]
        except Exception as e:  # noqa: BLE001 - FreeScout said no, or can't be reached
            log.warning("assigning %s in the helpdesk failed (%s)", case.id, type(e).__name__)
            raise Refused(f"Not assigned: FreeScout did not take the change ({type(e).__name__}). Nothing changed.") from None
        given = {"id": to, "name": name, "by": person.id}
        with athena.db.session() as s:
            row = s.get(Case, case.id)
            row.assignee, row.meta = None, {**(row.meta or {}), hands_off.OWNER: given}
        hands_off.hold(athena, case, why="assigned", by=person.id, to=to)
        try:
            dismissed = _dismiss(athena, draft, person, GIVEN_REASON.format(name=name), via)
        except Refused:  # someone decided the draft while FreeScout was asked: the ticket is theirs all the same
            dismissed = 0
        athena.db.audit(athena.config.organization_id, person.id, "case.assigned", case.id, to=name, helpdesk_user=to, in_helpdesk=True,
                        draft_id=draft.id, dismissed=dismissed, via=via)
    return _given_line(athena, given)


def _given(athena: Athena, draft: Draft, to: str) -> dict[str, Any] | None:
    """Who has this ticket and who gave it to them, when giving it to that helpdesk user is done already: this draft was
    dismissed for it, or the ticket is held for them and nothing waits for the customer. A note about them alone is not
    enough: Athena may have worked the ticket, and written this draft, since."""
    with athena.db.session() as s:
        case = s.get(Case, str(draft.case_id or ""))
        waits = s.scalar(select(Draft.id).where(Draft.case_id == draft.case_id, Draft.status == "pending",
                                                Draft.kind.in_(CUSTOMER_FACING_KINDS)).limit(1)) is not None
    if case is None or not to:
        return None
    kept = (case.meta or {}).get(hands_off.OWNER)
    kept = kept if isinstance(kept, dict) and str(kept.get("id")) == to else None
    name = kept.get("name") if kept is not None else dict(helpdesk_people(athena, case)).get(to)
    if name and (by := _dismissed_by(draft, GIVEN_REASON.format(name=name))) is not None:
        return {"id": to, "name": name, "by": by}
    hold = hands_off.held(athena, case) if kept is not None and not waits else None
    return kept if hold is not None and hold.get("why") == "assigned" else None


def _given_line(athena: Athena, given: dict[str, Any]) -> str:
    return f"Assigned to {given.get('name')} in FreeScout by {_name(athena, given.get('by'))}. Athena leaves it to them."


# ----- the tick: a snooze that is due, a look that was cut off ------------------------------------------------------------


async def tick(athena: Athena, at: datetime | None = None) -> int:
    """The tick step: each snooze whose time has come ends. A draft that still waits at the snoozed revision gets a
    fresh card, posted like a new draft's; one that was decided, replaced or set aside meanwhile gets none. Either way
    the snooze is forgotten first, and only the tick that took it away goes on with it: a tick that runs twice, or two
    at once (the loop's and one started by hand, in this process or another), never bring one card back twice. A draft
    whose Investigate was cut off gets its card back too (`_cut_off`). Returns how many snoozed cards came back. `at` is
    now."""
    if not cards.enabled(athena):
        return 0
    at = at or now()
    await _cut_off(athena)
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


async def _cut_off(athena: Athena) -> None:
    """Investigate closed its draft's cards, and Athena was restarted before the run ended: nothing else would bring one
    back. A tick started by hand beside a running Athena (`athena tick`) can't see that one's runs and takes them for cut
    off: the card is then back early, and what the run finds stays on the case."""
    for case_id, entry in athena.db.kv_items(rework.NS).items():
        if isinstance(entry, dict) and rework.wants_deep(entry) and f"case:{case_id}" not in athena._tasks:
            await rework.broke_off(athena, case_id)


# ----- helpers --------------------------------------------------------------------------------------------------------------


def _ticket(athena: Athena, case: Case) -> str:
    """The ticket as people know it: its number in the helpdesk, else the case."""
    link = athena.connectors.case_link(case)
    return str(link["label"]) if link else case.id


def _name(athena: Athena, person: Any) -> str:
    who = athena.identity.get(str(person)) if person else None
    return (who.display_name if who is not None else "") or str(person or "someone")


def _zone(athena: Athena, person: Any) -> ZoneInfo:
    """The person's own time zone (their profile's); the team's (config.timezone) when they never chose one."""
    return get_profile(athena.db, str(person or ""), default_timezone=athena.config.timezone).zone()
