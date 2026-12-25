"""Approval cards in chat that keep up with their drafts (`features: {card_actions: true}`, off by default).

Athena posted a card for a draft and forgot where. A card whose draft was then approved in the console, replaced,
edited, sent automatically or withdrawn kept its live Approve and Reject buttons. With the flag on:

- `remember` keeps where each card was posted (ChatBot.notify posts through `post`).
- `settle` (a tick step) closes the cards of every draft that no longer waits: the buttons go and one line says what
  became of it (`outcome_line`), from what the database says. `close` does the same at once, with the caller's line.
- A card says more (`lines`): what the customer was already told, whether the draft sends itself or why auto-send held
  it, and what it reworks. Lines that change while the draft waits reach its cards in place, buttons kept
  (`on_review`, and `settle`).
- A draft edited in the console gets a card for its new revision (`edited`, `announce`); `repoint` moves a draft's
  cards to another draft and `refresh` shows them as that draft is now.
- A Slack card whose reply was cut says how much its Approve button approves (`approve_label`).
- A card shown again outside ChatBot.notify (for "approve it", or as a "Hello Athena" nudge) is posted through `show`,
  so it is remembered and closed like the rest. A card closed by a click on its own button is done with (`forget`):
  the tick closes the draft's other cards and leaves that one as the click wrote it.
- A button on a card (card_actions.py) closes the draft's cards at once with its own line, and may leave buttons on
  them (`close`); a press on a card whose draft no longer waits closes them with what became of it (`close_stale`).
  A question, or "being done now", takes the place of the buttons for a while (`pause`), and `refresh` ends it.

Kept in kv namespace "draft_cards", one entry per draft: a list of {"connector", "channel", "ts", "at"}, one per card,
with "shows" (a mark of what the card shows, to tell when that changed) and "failures" once an update was refused.
A card is forgotten when it is closed, after three refused updates, and after seven days. A chat surface that can't be
reached refuses nothing: its cards wait. With the flag off nothing is remembered and nothing is updated.

Not behind the flag: `placed` says where a card may show the email addresses and phone numbers in its reply. That is a
bot's own channel when the bot is set to `show_contact_details`, and nowhere else it posts.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from weakref import WeakValueDictionary
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import delete, func, select

from . import evidence
from .autosend import REASONS
from .connectors.chat_bot import MAX_BODY, Button, ChatBot, Posted, Row, private
from .connectors.discord_api import DiscordError
from .db import KV, Approval, AuditEvent, Case, Draft, Outbound, now
from .db_autosend import AutoSend
from .dispatch import AFTER_CLOSE_KINDS, AUTO_SEND, CUSTOMER_KINDS, IN_FLIGHT_GRACE, WITHDRAWN
from .events import SET_ASIDE, UNJUDGED
from .helpdesk import parse_time

if TYPE_CHECKING:
    from .runtime import Athena

log = logging.getLogger("athena.cards")

FLAG = "card_actions"
NS = "draft_cards"
KEEP = timedelta(days=7)  # a card older than this is forgotten as it is
MAX_UPDATES = 20  # cards one tick updates; the rest follow on the next
MAX_FAILURES = 3  # refused updates after which a card is given up
MAX_WORDS = 200  # characters of a person's or a customer's words in one line of a card
TOLD_KINDS = (*CUSTOMER_KINDS, *AFTER_CLOSE_KINDS)  # drafts that, once sent, are something the customer was told
# Audit entries in which auto-send says why a draft waits for a person: when it went to review, and when it came due.
HELD_ACTIONS = ("autosend.held", "autosend.skipped")
# Where an approval was made (approvals.via), as people say it.
PLACES = {"web": "the console", "api": "the console", "slack": "Slack", "mattermost": "Mattermost", "discord": "Discord",
          "telegram": "Telegram", "cli": "the terminal", "acp": "the chat app", "mcp": "their own AI"}
# On a described draft: its card is in its bot's own channel, where the reply may show contact details (`placed`).
WHOLE = "show_contact_details"
# A bot's cursor: its own channel under the id the surface gave it, {"asked": the `channel` setting, "channel": the id}.
OWN_CHANNEL = "own_channel"
# On a described draft: the buttons its closed card keeps (`close`), as chat_bot.Button. A surface that shows none ignores it.
BUTTONS = "closed_buttons"

# One at a time per draft: a click handled twice, or a tick beside a click, never updates the same card twice.
_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


class _Unreachable(Exception):
    """The connector gave no answer, or said "not now" (a timeout, no connection, HTTP 429 or 5xx). That is not the
    card's fault: it is not counted against the card, and the connector's other cards wait for the next tick."""


def enabled(athena: Athena) -> bool:
    return athena.config.feature(FLAG)


# ----- where the cards are --------------------------------------------------------------------------------------------


def remember(athena: Athena, draft_id: str, connector: str, channel: str, message_id: str, *, shows: str | None = None) -> None:
    """A card for this draft was posted there. The same message is kept once. Nothing is kept while the flag is off.
    `shows` is the mark of what the card shows, as `dressed` gave it to whoever posted the card: only such a card is
    brought up to date when its lines change."""
    if not enabled(athena) or not draft_id or not message_id:
        return
    cards = _cards(athena, draft_id)
    card = {"connector": connector, "channel": str(channel), "ts": str(message_id), "at": now().isoformat() + "Z",
            **({"shows": shows} if shows is not None else {})}
    if _key(card) not in {_key(c) for c in cards}:
        athena.db.kv_set(NS, draft_id, [*cards, card])


def forget(bot: Any, draft_id: str, channel: str, message_id: str) -> None:
    """This one message of `bot` is closed already, by whoever updated it (a click on its own button, ChatBot.decide).
    It is no longer one of the draft's remembered cards: the tick closes only the others, and never writes this one a
    second time in other words. Not while the draft still waits (the first of two approvals an L5 action needs): what
    the click wrote is not how that ends, so the message stays remembered and the tick closes it with what became of
    the draft."""
    athena = bot.ctx.runtime
    if athena is None or not enabled(athena):
        return
    draft = athena.dispatcher.get(draft_id)
    if draft is not None and draft.status == "pending":
        return
    cards = _cards(athena, draft_id)
    gone = (bot.name, str(channel), str(message_id))
    if any(_key(c) == gone for c in cards):
        _save(athena, draft_id, [c for c in cards if _key(c) != gone])


def _cards(athena: Athena, draft_id: str) -> list[dict[str, Any]]:
    held = athena.db.kv_get(NS, draft_id)
    return [dict(c) for c in held if isinstance(c, dict) and c.get("ts")] if isinstance(held, list) else []


def _key(card: dict[str, Any]) -> tuple[str, str, str]:
    """What makes two entries the same message."""
    return str(card.get("connector") or ""), str(card.get("channel") or ""), str(card.get("ts") or "")


def _save(athena: Athena, draft_id: str, cards: list[dict[str, Any]]) -> None:
    """Keep these cards for the draft; with none left its row goes, so the namespace holds only what is still out."""
    if cards:
        athena.db.kv_set(NS, draft_id, cards)
        return
    with athena.db.session() as s:
        s.execute(delete(KV).where(KV.namespace == NS, KV.key == draft_id))


def _lock(draft_id: str) -> asyncio.Lock:
    lock = _locks.get(draft_id)
    if lock is None:
        lock = _locks[draft_id] = asyncio.Lock()
    return lock


def _apply(athena: Athena, draft_id: str, results: dict[tuple[str, str, str], str], shows: str | None = None) -> None:
    """Write down what a pass did to a draft's cards. `results` says for each card it tried what went wrong ("" when
    nothing did). An updated card is forgotten, or with `shows` kept as showing that; a refused one is counted and given
    up at MAX_FAILURES. Read again first: a card remembered while the others were being updated stays."""
    kept = []
    for card in _cards(athena, draft_id):
        error = results.get(_key(card))
        if error is None:
            kept.append(card)
        elif not error:
            if shows is not None:
                kept.append({**{k: v for k, v in card.items() if k != "failures"}, "shows": shows})
        else:
            failures = int(card.get("failures") or 0) + 1
            gone = failures >= MAX_FAILURES
            # One line, and only the kind of error: its text could repeat the card, and with it the customer's words.
            log.warning("the card of draft %s on %s could not be updated (%s): %s", draft_id, card.get("connector"), error,
                        f"given up after {failures} tries" if gone else "it is tried again on the next tick")
            if not gone:
                kept.append({**card, "failures": failures})
    _save(athena, draft_id, kept)


def _mark(draft_id: Any, revision: Any, shown: list[str]) -> str:
    """What a card shows that can change while its draft waits: which draft, and its extra lines. Kept in place of the
    lines themselves, which quote what a customer was sent."""
    return hashlib.sha256("\n".join([f"{draft_id}:r{revision}", *shown]).encode()).hexdigest()[:16]


# ----- posting --------------------------------------------------------------------------------------------------------


async def post(bot: Any, channel: str, text: str, *, thread: str | None = None, draft: dict[str, Any] | None = None,
               rows: list[Row] | None = None) -> Posted:
    """How ChatBot.notify posts. For a notice that is no card this is `bot.post` and nothing more. A draft's card is
    posted as it may be shown in this channel (`placed`); with the flag off that is all. With it on, the card carries
    its extra lines (`lines`) and where it landed is remembered."""
    athena = bot.ctx.runtime
    if draft is None:
        return await bot.post(channel, text, thread=thread, draft=draft, rows=rows)
    described, shows = placed(bot, channel, draft), None
    if athena is not None and enabled(athena):
        described, shows = dressed(athena, described)
    posted = await bot.post(channel, text, thread=thread, draft=described, rows=rows)
    try:
        if shows is not None:
            remember(athena, str(draft.get("id") or ""), bot.name, posted.channel, posted.id, shows=shows)
        if described.get(WHOLE) and thread is None:
            _learn(bot, channel, posted)
    except Exception:  # noqa: BLE001 - the card is out either way; one that isn't remembered stays as cards always did
        log.exception("could not remember the card of draft %s on %s", draft.get("id"), bot.name)
    return posted


async def show(bot: Any, channel: str, text: str, *, thread: str | None = None, draft: dict[str, Any] | None = None) -> Posted:
    """A card shown outside ChatBot.notify: again for someone who wrote "approve it" (ChatBot.point_at_cards), or as a
    "Hello Athena" nudge (team.py). With the flag on it is posted like every card (`post`): placed, with its lines,
    remembered, and so closed with the draft's other cards. With the flag off it is the plain post it always was."""
    athena = bot.ctx.runtime
    if draft is not None and athena is not None and enabled(athena):
        return await post(bot, channel, text, thread=thread, draft=draft)
    return await bot.post(channel, text, thread=thread, draft=draft)


def placed(bot: Any, channel: Any, described: dict[str, Any]) -> dict[str, Any]:
    """A described draft as `bot` may show it in `channel`, for a card it posts or updates there: a copy, marked when the
    reply may show its email addresses and phone numbers in that place. That is the bot's own channel and nowhere else,
    on a bot set to `show_contact_details` (ChatBot.shows_contact_details). The same bot also posts in a product's
    channel, a route's, the alert channel and the conversation someone wrote to it in: there the reply stays hidden, as
    it does on a card that never came through here. The mark is decided here each time, never taken from the caller."""
    card = {k: v for k, v in described.items() if k != WHOLE}
    if getattr(bot, "shows_contact_details", False) is True and _own(bot, channel):
        card[WHOLE] = True
    return card


def _own(bot: Any, channel: Any) -> bool:
    """Whether `channel` is the bot's own (its `channel` setting): as the setting names it, or under the id the surface
    gave it when a card was posted there (`_learn`). Slack turns "#name" or a person's id into a channel id, and a card
    is updated and clicked under that id."""
    try:
        own = str(bot.channel or "")
    except ValueError:  # a bot that only posts what its routes send it may have no channel of its own
        return False
    channel = str(channel or "")
    if not own or not channel:
        return False
    if channel == own:
        return True
    known = bot.cursor(OWN_CHANNEL)
    # Only while the setting is still the one it was learnt for: a bot pointed at another channel starts again.
    return isinstance(known, dict) and known.get("asked") == own and known.get("channel") == channel


def _learn(bot: Any, channel: str, posted: Posted) -> None:
    """A card went to the bot's own channel as the setting names it: keep the id the surface answered with, so the
    same place is known when the card is updated or clicked (`_own`)."""
    own = bot.channel
    if str(channel) != own or not posted.channel or str(posted.channel) == own:
        return
    known = {"asked": own, "channel": str(posted.channel)}
    if bot.cursor(OWN_CHANNEL) != known:
        bot.save_cursor(OWN_CHANNEL, known)


async def announce(athena: Athena, draft: Draft) -> None:
    """Post a fresh approval card for a draft that waits, the way submitting it does. Nothing for a draft that doesn't
    wait any more, and nothing while the flag is off."""
    current = athena.dispatcher.get(draft.id) if enabled(athena) else None
    if current is None or current.status != "pending":
        return
    dispatcher = athena.dispatcher
    await dispatcher.notify_team(dispatcher._headline(current), draft=dispatcher.describe(current), kind="approval")


async def edited(athena: Athena, draft: Draft) -> None:
    """A person edited a draft in the console and `draft` is the new revision: it gets a card (`announce`). The old
    revision's card is closed by `settle`. A card that can't be posted never fails the edit."""
    try:
        await announce(athena, draft)
    except Exception:  # noqa: BLE001 - the edit is saved; the console shows the draft either way
        log.exception("could not post a card for the edited draft %s", draft.id)


async def on_review(athena: Athena, draft: Draft) -> None:
    """dispatcher.on_review, after auto-send's own hook. A card is posted before auto-send looks at its draft
    (Dispatcher.submit), so "Sends itself at" and "Auto-send held" arrive after it: the draft's cards are updated in
    place when their lines changed, buttons kept. Returns nothing, so it never counts as a scheduled send."""
    if not enabled(athena):
        return
    async with _lock(draft.id):
        current = athena.dispatcher.get(draft.id)
        if current is not None and current.status == "pending":
            await _show(athena, current, now(), changed_only=True)


def approve_label(bot: Any, draft: dict[str, Any]) -> str:
    """What a Slack card's Approve button says when the draft has no label of its own. With the flag on and a reply
    longer than the card shows, it says how much is being approved."""
    size = len(draft.get("body") or "")
    return f"Approve all {size:,} characters" if size > MAX_BODY and bot.ctx.config.feature(FLAG) else "Approve"


# ----- what a card shows ----------------------------------------------------------------------------------------------


def lines(athena: Athena, described: dict[str, Any], at: datetime | None = None) -> list[str]:
    """Extra lines for a draft's card, each short and safe for a team channel: what the customer was already told
    since they last wrote, whether the draft sends itself or why auto-send held it (only while it waits), and what it
    reworks. `described` names the draft (its "id"); `at` is now. Nothing to say: no lines."""
    at = at or now()
    found: list[str] = []
    with athena.db.session() as s:
        draft = s.get(Draft, str(described.get("id") or ""))
        if draft is None:
            return found
        case = s.get(Case, draft.case_id) if draft.case_id else None
        if case is not None:
            # The latest message that went to the customer and still stands as the last word to them: the fixed first
            # reply, a holding reply, an acknowledgment, an answer. Never this draft itself, once it is sent.
            told = select(Draft.body, Outbound.sent_at).join(Outbound, Outbound.draft_id == Draft.id).where(
                Draft.case_id == case.id, Draft.id != draft.id, Draft.status == "sent", Draft.kind.in_(TOLD_KINDS),
                Outbound.status == "sent", Outbound.sent_at.is_not(None))
            if case.last_inbound_at is not None:
                told = told.where(Outbound.sent_at >= case.last_inbound_at)
            last = s.execute(told.order_by(Outbound.sent_at.desc()).limit(1)).first()
            if last is not None and (said := _words(last.body)):
                found.append(f"Customer was told {_clock(athena, last.sent_at, at)}: “{said}”")
        if draft.status == "pending":
            # Only of a draft that still waits. A planned send stays "scheduled" until it comes due, also after a person
            # approved or rejected the draft (autosend.py ends it then as "not pending"): a closed card must not go on
            # saying that a rejected reply sends itself, or that auto-send held one a person already decided.
            plan = s.execute(select(AutoSend.status, AutoSend.due_at, AutoSend.decided_by).where(
                AutoSend.draft_id == draft.id, AutoSend.revision == draft.revision)).first()
            if plan is not None and plan.status == "scheduled":
                found.append(f"Sends itself at {_clock(athena, plan.due_at, at)}")
            elif plan is not None and plan.status == "cancelled":  # a person stopped it: Stop or Snooze on a card, or the console
                found.append(stopped_line(athena, plan.decided_by))
            elif (why := _held(s, draft)):
                found.append(f"Auto-send held: {why}")
        meta = draft.meta or {}
        if meta.get("rework_of"):  # set by the run that was given a reviewer's reject or note (rework.carried)
            old = s.get(Draft, str(meta["rework_of"]))
            asked = _words(meta.get("rework_note"))
            if asked:
                found.append(f"Reworked from r{old.revision}: {asked}" if old is not None else f"Reworked: {asked}")
            else:
                found.append("Reworked after a reject")
    return found


def stopped_line(athena: Athena, by: Any) -> str:
    """What a waiting draft's card says once a person stopped its automatic send (AutoSender.cancel)."""
    return f"Automatic send stopped by {_name(athena, by)}."


def _held(s: Any, draft: Draft) -> str:
    """Why auto-send left this revision to a person, in its own fixed sentence (autosend.REASONS): from the latest time
    it decided so, when the draft went to review or when a scheduled send came due. "" when it never looked, or never
    said. The entry's own detail is not used: it can quote the customer."""
    if not draft.case_id:
        return ""
    for detail in s.scalars(select(AuditEvent.detail).where(AuditEvent.case_id == draft.case_id, AuditEvent.action.in_(HELD_ACTIONS))
                            .order_by(AuditEvent.id.desc()).limit(50)):
        if (detail or {}).get("draft_id") == draft.id and (detail or {}).get("revision") == draft.revision:
            return REASONS.get(str(detail.get("reason") or ""), "")
    return ""


def dressed(athena: Athena, described: dict[str, Any], at: datetime | None = None) -> tuple[dict[str, Any], str]:
    """A described draft as its card shows it now: a copy with its extra lines as `card_lines` (no key when there are
    none), and the mark of what that card shows, to hand to `remember`. The caller's own dict is left as it is: a
    notice kept for a retry stays what it was. With the flag off the draft comes back as it was given: no lines."""
    if not enabled(athena):
        return described, ""
    try:
        shown = lines(athena, described, at)
    except Exception:  # noqa: BLE001 - a card without its extra lines is still the card
        log.exception("could not work out the lines for the card of draft %s", described.get("id"))
        shown = []
    card = {k: v for k, v in described.items() if k != "card_lines"}
    if shown:
        card["card_lines"] = shown
    return card, _mark(described.get("id"), described.get("revision"), shown)


# ----- what became of a draft -----------------------------------------------------------------------------------------


def outcome_line(athena: Athena, draft: Draft, at: datetime | None = None) -> str:
    """One plain line that says what became of a draft that no longer waits, from what the database says. `at` is now."""
    at = at or now()
    meta = draft.meta or {}
    with athena.db.session() as s:
        if draft.status == "sent":
            last = s.scalars(select(Approval).where(Approval.draft_id == draft.id, Approval.decision == "approve")
                             .order_by(Approval.created_at.desc(), Approval.id.desc())).first()
            if last is not None and last.via != AUTO_SEND:
                return f"Approved by {_name(athena, last.approver)} in {PLACES.get(last.via, last.via)} (r{last.revision}): sent"
            # Athena approved it for a person who let it (autosend.py, first_reply.py), or policy needed no approval.
            sent = s.scalar(select(func.max(Outbound.sent_at)).where(Outbound.draft_id == draft.id, Outbound.status == "sent"))
            return f"Sent automatically at {_clock(athena, sent, at)}" if sent is not None else "Sent automatically"
        if draft.status == "rejected":
            last = s.scalars(select(Approval).where(Approval.draft_id == draft.id, Approval.decision == "reject")
                             .order_by(Approval.created_at.desc(), Approval.id.desc())).first()
            who = _name(athena, last.approver) if last is not None else "a reviewer"
            return f"Rejected by {who}: {_words(last.note if last is not None else '') or 'no reason given'}"
        if draft.status == "failed":
            unsure = s.scalar(select(Outbound.id).where(Outbound.draft_id == draft.id, Outbound.status == "unknown").limit(1))
            if unsure is not None:  # "not sent" would invite a second send of something that may have arrived
                return "Not confirmed: it may or may not have reached the customer. Check the conversation before sending again."
            return "Not sent: delivery failed. The console has the details."
        if draft.status == "superseded":
            record = meta.get(WITHDRAWN)
            if isinstance(record, dict):  # it left review by a person's or a check's decision, whatever was drafted later
                why = _words(record.get("reason")) or "no reason given"
                return f"Dismissed by {_name(athena, record.get('by'))}: {why}" if record.get("dismissed") else f"Withdrawn: {why}"
            wrote = ": the customer wrote again" if SET_ASIDE in meta else ""
            newer = s.scalars(select(Draft).where(Draft.thread_key == draft.thread_key, Draft.revision > draft.revision)
                              .order_by(Draft.revision).limit(1)).first()
            if newer is not None:
                edited = f" (edited by {_name(athena, newer.created_by)})" if (newer.meta or {}).get("edited_from") == draft.id else ""
                return f"Replaced by r{newer.revision}{edited}{wrote}"
            if wrote:
                return f"No longer waiting{wrote}"
    return f"No longer waiting ({draft.status})."


def _name(athena: Athena, person: Any) -> str:
    who = athena.identity.get(str(person)) if person else None
    return (who.display_name if who is not None else "") or str(person or "someone")


def _words(text: Any) -> str:
    """Words a person typed or a customer was sent, for one line of a card in a team channel: on one line, contact
    details hidden, cut at MAX_WORDS."""
    return evidence.clip(private(" ".join(str(text or "")[:evidence.MAX_READ].split())), MAX_WORDS)


def _clock(athena: Athena, when: datetime, at: datetime) -> str:
    """A stored time as the team reads it (config.timezone): HH:MM, with the day when that is not today."""
    try:
        zone = ZoneInfo(athena.config.timezone or "UTC")
    except Exception:  # noqa: BLE001 - an unknown zone reads as UTC
        zone = ZoneInfo("UTC")
    local, today = when.replace(tzinfo=UTC).astimezone(zone), at.replace(tzinfo=UTC).astimezone(zone)
    return f"{local:%H:%M}" if local.date() == today.date() else f"{local.day} {local:%b %H:%M}"


# ----- keeping up -----------------------------------------------------------------------------------------------------


async def settle(athena: Athena, at: datetime | None = None) -> int:
    """The tick step: close the cards of every draft that no longer waits. Each loses its buttons and gains one line
    that says what happened, then it is forgotten. A waiting draft's cards are left alone, unless what they show has
    changed since (`_mark`): those are shown as the draft is now, buttons kept. At most MAX_UPDATES cards a tick, the
    closing first; a card that can't be updated is tried again on later ticks and given up after MAX_FAILURES. Returns
    how many cards were updated. A connector that can't be reached is tried once a tick, and its cards wait."""
    if not enabled(athena):
        return 0
    at = at or now()
    room, updated = MAX_UPDATES, 0
    waiting: list[str] = []
    down: set[str] = set()  # connectors that gave no answer in this pass: one try each, so a hanging one can't hold the tick up
    for draft_id in _remembered(athena, at):
        if room <= 0:
            break
        try:
            async with _lock(draft_id):
                draft = athena.dispatcher.get(draft_id)
                if draft is None:  # deleted with its case (retention.py): nothing is left to say on its card
                    _save(athena, draft_id, [])
                    continue
                if draft.status == "pending":
                    waiting.append(draft_id)
                    continue
                if _undecided(athena, draft, at):
                    continue
                tried, done = await _show(athena, draft, at, line=outcome_line(athena, draft, at), room=room, down=down)
        except Exception:  # noqa: BLE001 - one draft's cards never stop the others, or the tick
            log.exception("settling the cards of draft %s failed", draft_id)
            continue
        room, updated = room - tried, updated + done
    for draft_id in waiting:
        if room <= 0:
            break
        try:
            async with _lock(draft_id):
                draft = athena.dispatcher.get(draft_id)
                if draft is None or draft.status != "pending":
                    continue  # decided while the others were being closed: the next tick closes it
                tried, done = await _show(athena, draft, at, changed_only=True, room=room, down=down)
        except Exception:  # noqa: BLE001 - as above
            log.exception("bringing the cards of draft %s up to date failed", draft_id)
            continue
        room, updated = room - tried, updated + done
    return updated


async def close(athena: Athena, draft_id: str, outcome: str, buttons: list[Button] | None = None) -> None:
    """Close every remembered card of this draft now: the buttons go and `outcome`, one plain line, says what happened.
    Then they are forgotten, so a second call changes nothing. For a button whose action sets a draft aside, so its card
    doesn't wait for the tick. A card that can't be updated now stays remembered, and the tick closes it. `buttons` stay
    on the closed card, under the line, where the surface can show them (a way back from what was just done); the tick
    never adds any."""
    if not enabled(athena):
        return
    async with _lock(draft_id):
        draft = athena.dispatcher.get(draft_id) if _cards(athena, draft_id) else None
        if draft is not None:  # a card closed with no words would keep its buttons, so it always gets some
            await _show(athena, draft, now(), line=outcome.strip() or "No longer waiting.", buttons=buttons)


async def pause(athena: Athena, draft_id: str, line: str, *, buttons: list[Button] | None = None,
                only: tuple[str, str, str] | None = None, comes_back: bool = False) -> None:
    """Show `line` in place of the buttons on the cards of a draft that still waits, with `buttons` under it: a question
    before something is done, or that it is being done. Nothing is decided by it, so the cards stay remembered: they
    close with the draft like any other, and `refresh` puts their own buttons back. `only` is one card, as (connector,
    channel, message id). With `comes_back` the tick puts the buttons back too, for work that could be cut off midway."""
    if not enabled(athena):
        return
    async with _lock(draft_id):
        draft = athena.dispatcher.get(draft_id)
        cards = [c for c in _cards(athena, draft_id) if only is None or _key(c) == only]
        if draft is None or draft.status != "pending" or not cards:
            return
        described = {**dressed(athena, athena.dispatcher.describe(draft))[0], BUTTONS: list(buttons or [])}
        shown = set()
        for card in cards:
            try:
                if not await _update(athena, card, described, line):
                    shown.add(_key(card))
            except _Unreachable as e:
                log.warning("%s gave no answer (%s): its card stays as it is", card.get("connector"), e)
        kept = []
        for card in _cards(athena, draft_id):
            if _key(card) in shown:
                card = {k: v for k, v in card.items() if k != "shows"} | ({"shows": ""} if comes_back else {})
            kept.append(card)
        _save(athena, draft_id, kept)


async def refresh(athena: Athena, draft_id: str, *, changed_only: bool = False) -> int:
    """Show every remembered card of a draft that waits as the draft is now: its text, its lines, and buttons that
    carry its revision. For a card that was moved to another draft (`repoint`), and with `changed_only` for one whose
    lines or buttons just changed (an automatic send was stopped): then a card that already shows the draft as it is
    stays untouched, so a second call updates nothing. Returns how many were updated."""
    if not enabled(athena):
        return 0
    async with _lock(draft_id):
        draft = athena.dispatcher.get(draft_id)
        if draft is None or draft.status != "pending":
            return 0  # a decided draft's card is closed by `settle`; buttons are never put back on it
        return (await _show(athena, draft, now(), changed_only=changed_only))[1]


async def close_stale(athena: Athena, draft_id: str, at: datetime | None = None) -> str | None:
    """Someone pressed a button on a card whose draft no longer waits. Close the draft's remembered cards now, the way
    `settle` would on its next pass, and return the line that says what became of the draft, for telling that person.
    A draft that may wait again in a moment (it is being sent, or the customer just wrote and the callback is still
    deciding) keeps its cards, and the line says so. None for a draft that still waits, or is gone."""
    if not enabled(athena):
        return None
    at = at or now()
    async with _lock(draft_id):
        draft = athena.dispatcher.get(draft_id)
        if draft is None or draft.status == "pending":
            return None
        if _undecided(athena, draft, at):
            return "It is being decided right now: the card says how that ended in a moment."
        line = outcome_line(athena, draft, at)
        if _cards(athena, draft_id):
            await _show(athena, draft, at, line=line)
        return line


def repoint(athena: Athena, old_draft_id: str, new_draft_id: str) -> None:
    """The remembered cards of one draft now belong to another (a draft edited from its card keeps its message). They
    still show the old draft: `refresh` shows the new one now, and the tick does at the latest."""
    moved = _cards(athena, old_draft_id)
    if not enabled(athena) or not moved or old_draft_id == new_draft_id:
        return
    have = _cards(athena, new_draft_id)
    seen = {_key(c) for c in have}
    _save(athena, new_draft_id, have + [c for c in moved if _key(c) not in seen])
    _save(athena, old_draft_id, [])


def _remembered(athena: Athena, at: datetime) -> list[str]:
    """The drafts that have cards out, the longest out first. Cards older than KEEP are dropped here, as they are."""
    found = []
    for draft_id, held in athena.db.kv_items(NS).items():
        cards = [c for c in held if isinstance(c, dict)] if isinstance(held, list) else []
        fresh = [c for c in cards if (posted := parse_time(c.get("at"))) is not None and at - posted <= KEEP]
        if len(fresh) != len(cards) or not fresh:
            _save(athena, draft_id, fresh)
        if fresh:
            found.append((min(str(c["at"]) for c in fresh), draft_id))
    return [draft_id for _, draft_id in sorted(found)]


def _undecided(athena: Athena, draft: Draft, at: datetime) -> bool:
    """A draft that is not pending this minute, and may be again the next. Its card waits for the tick that knows."""
    with athena.db.session() as s:
        if draft.status == "approved":
            # Being sent right now: it ends as sent, failed, or back in review when the helpdesk refuses it.
            approved = s.scalar(select(func.max(Approval.created_at)).where(Approval.draft_id == draft.id,
                                                                            Approval.decision == "approve"))
            return approved is not None and at - approved < IN_FLIGHT_GRACE
        if draft.status == "superseded" and SET_ASIDE in (draft.meta or {}) and draft.case_id:
            # The customer wrote a moment ago and, in alone mode, the callback is still deciding whether this draft
            # fits after all. It puts one that does back in review, with its cards as they are (callback.py, as
            # offhours._outcome waits for the same).
            case = s.get(Case, draft.case_id)
            recent = (at - IN_FLIGHT_GRACE).isoformat()
            return case is not None and any(str(m.get("at") or "") > recent for m in (case.meta or {}).get(UNJUDGED) or [])
    return False


async def _show(athena: Athena, draft: Draft, at: datetime, *, line: str | None = None, changed_only: bool = False,
                room: int | None = None, down: set[str] | None = None, buttons: list[Button] | None = None) -> tuple[int, int]:
    """Update a draft's cards in place, at most `room` of them. With `line` they are closed: the buttons go, the line
    says what happened, and they are forgotten; `buttons` are the ones a closed card keeps (`close`). Without `line`
    they are shown as the draft is now, buttons kept; with `changed_only`, only those known to show something else.
    `down` names the connectors that gave no answer: their cards are left for later, and one that gives none here is
    added. Returns (updates tried, cards updated)."""
    down = set() if down is None else down
    cards = [c for c in _cards(athena, draft.id) if c.get("connector") not in down]
    described = {"id": draft.id, "revision": draft.revision, "case_id": draft.case_id}
    if changed_only:  # the cheap part first: most ticks find every waiting card as it should be
        shows = dressed(athena, described, at)[1]
        cards = [c for c in cards if isinstance(c.get("shows"), str) and c["shows"] != shows]
    cards = cards if room is None else cards[:room]
    if not cards:
        return 0, 0
    described, shows = dressed(athena, athena.dispatcher.describe(draft), at)
    if line is not None and buttons:
        described = {**described, BUTTONS: list(buttons)}
    tried, results = 0, {}
    for card in cards:
        if card.get("connector") in down:
            continue
        tried += 1
        try:
            results[_key(card)] = await _update(athena, card, described, line)
        except _Unreachable as e:
            down.add(card.get("connector"))
            log.warning("%s gave no answer (%s): its cards are tried again on the next tick", card.get("connector"), e)
    _apply(athena, draft.id, results, None if line is not None else shows)
    return tried, sum(1 for error in results.values() if not error)


async def _update(athena: Athena, card: dict[str, Any], described: dict[str, Any], line: str | None) -> str:
    """One card, updated in place the way ChatBot.decide does it. Returns what went wrong as the kind of error, never
    its text; "" when nothing did. Raises _Unreachable when the connector gave no answer at all."""
    bot = athena.connectors.get(card.get("connector"))
    update = getattr(bot, "update", None)
    if update is None:
        return "no such connector"
    escape = getattr(bot, "escape", str)
    closing = {} if line is None else {"outcome": escape(line)}
    described = placed(bot, card.get("channel"), described)  # each card as it may be shown where it is
    try:
        await update(card["channel"], card["ts"], escape(ChatBot.headline(described)), draft=described, **closing)
    except httpx.TransportError as e:
        raise _Unreachable(type(e).__name__) from None
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 429 or e.response.status_code >= 500:
            raise _Unreachable(f"HTTP {e.response.status_code}") from None
        return f"HTTP {e.response.status_code}"
    except DiscordError as e:
        # Discord's own client has already made its errors of a lost connection, a timeout, a 5xx and a 429
        # (discord_api.Api.call), so httpx's never arrive from it. Only a 4xx answer is Discord's no to this card.
        if 400 <= e.status < 500 and e.status != 429:
            return type(e).__name__
        raise _Unreachable(type(e).__name__) from None
    except Exception as e:  # noqa: BLE001 - the surface said no to this card (deleted, not allowed): counted, tried again
        return type(e).__name__
    return ""
