"""The new approval card on Telegram (`features: {card_actions: true}`): everything about it that is Telegram's own.

A reply to a customer gets these buttons (`KEYBOARDS`), and what a press does is card_actions.py's, as on Slack:

    [Approve] [Redraft] [Skip]     and [Stop] while the reply is scheduled to send itself
    [Investigate] [More]
    [Edit in console]

Telegram has no menus and no forms. Redraft, More and "Close without reply…" swap the card's keyboard for another one, and
Back and Cancel bring the first one back: that changes the keyboard and nothing else. "With a note" asks for the note in a
message of its own (a forced reply); the person's reply to it is the note. Assign, Edit and Teach stay in Slack and the
console, and so does "Draft it after all": a card that is closed here keeps no buttons.

A button sends `x:<two letters>[<one character>]:<draft>:<revision>:<start of its hash>` (`VERBS`), within Telegram's 64
bytes. Every other card keeps the buttons it always had. With the flag on, all cards are remembered (cards.py): they close
when their draft is decided, wherever that was.

Kept in kv namespace "telegram_prompts", one entry per "With a note" message: "<connector>:<chat>:<message id>" ->
{"key", "user", "card", "at"}, gone once it was answered, and after PROMPT_FOR.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import httpx
from sqlalchemy import delete

from ..db import KV, now
from ..helpdesk import parse_time
from .chat_bot import approval_key

if TYPE_CHECKING:
    from ..card_actions import Click

log = logging.getLogger("athena.telegram")

PREFIX = "x:"
APPROVE = "a"  # not one of VERBS: Approve keeps the callback it always had
ASK = "Reply to this message with what should change."
PROMPTS = "telegram_prompts"
PROMPT_FOR = timedelta(minutes=30)
SAME_PRESS = timedelta(seconds=10)  # a second press this soon is the same one: no second prompt
NOTE = "nt"
FIRST, REDRAFT, MORE, CLOSE, PROPOSAL = "first", "redraft", "more", "close", "proposal"

# Each keyboard, top to bottom: what a button says, and what it sends (VERBS, SWAPS, NOTE, or APPROVE).
KEYBOARDS: dict[str, tuple[tuple[tuple[str, str], ...], ...]] = {
    FIRST: ((("✅ Approve", APPROVE), ("Redraft", "kbr"), ("Skip", "sk"), ("Stop", "st")), (("Investigate", "dg"), ("More", "kbm"))),
    REDRAFT: ((("Shorter", "qrs"), ("Simpler", "qrm")), (("Ask first", "qra"), ("Closing", "qrc")), (("With a note", NOTE), ("Back", "kbb"))),
    MORE: ((("Snooze 1h", "sz1"), ("3h", "sz3"), ("Tomorrow 11:00", "szt")),
           (("No reply: leave open", "lo"), ("Close without reply…", "kbc")), (("Back", "kbb"),)),
    CLOSE: ((("Spam", "cls"), ("Merged or duplicate", "cld"), ("Nothing to answer", "cln")), (("Cancel", "kbb"),)),
    PROPOSAL: ((("✅ Close, no reply", APPROVE), ("Write a reply instead", "wr")), (("Closing reply", "cr"), ("Skip", "sk"))),
}
SWAPS = {"kbr": REDRAFT, "kbm": MORE, "kbc": CLOSE, "kbb": FIRST}
# What each button does: the end of its card_actions id, and the choice that goes with it. A Close choice goes straight to
# the closing: picking one from a keyboard of its own is the confirmation Slack asks for with another button.
VERBS: dict[str, tuple[str, str]] = {
    "sk": ("skip", ""), "st": ("stop", ""), "dg": ("dig", ""), "wr": ("reply_instead", ""), "cr": ("closing", ""),
    "qrs": ("quick", "shorter"), "qrm": ("quick", "simpler"), "qra": ("quick", "ask_first"), "qrc": ("quick", "closing"),
    "sz1": ("more", "snooze_1h"), "sz3": ("more", "snooze_3h"), "szt": ("more", "snooze_tomorrow"), "lo": ("more", "leave_open"),
    "cls": ("close_it", "close_spam"), "cld": ("close_it", "close_duplicate"), "cln": ("close_it", "close_nothing"),
}
SLOW = ("quick", "closing")  # a model call of up to a minute and a half, which the loop that polls must not wait for
_tasks: set[asyncio.Task[Any]] = set()


class TelegramError(RuntimeError):
    """Telegram refused a call. `status` is its HTTP status."""

    def __init__(self, words: str, status: int):
        super().__init__(words)
        self.status = status


def keys(name: str, key: str, *, stop: bool = False) -> list[list[dict[str, str]]]:
    """One of KEYBOARDS for the draft that `key` names (chat_bot.approval_key)."""
    return [[{"text": words, "callback_data": f"a:{key}" if verb == APPROVE else f"{PREFIX}{verb}:{key}"}
             for words, verb in row if verb != "st" or stop] for row in KEYBOARDS[name]]


class CardSurface:
    """What cards.py and card_actions.py need from a chat surface, for the Telegram connector."""

    surface = "telegram"

    # ----- the card ------------------------------------------------------------------------------------------------------

    def card_keyboard(self: Any, draft: dict[str, Any], today: list[list[dict[str, str]]]) -> list[list[dict[str, str]]]:
        """The buttons of a draft's card. `today` is what a card has always had, and all it has when the flag is off or
        the draft is no reply to a customer; its rows after the first (Edit in console) stay."""
        from .. import card_actions  # it imports the dispatcher, which imports the connectors

        athena = self.ctx.runtime
        if athena is None or not card_actions.offered(athena, draft):
            return today
        name = PROPOSAL if draft.get("kind") == "no_reply" else FIRST
        return keys(name, approval_key(draft), stop=card_actions.scheduled(athena, draft)) + today[1:]

    def dress(self: Any, draft: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        """The draft with its card's extra lines, and the mark to remember the card with; None while the flag is off."""
        from .. import cards

        athena = self.ctx.runtime
        return cards.dressed(athena, draft) if athena is not None and cards.enabled(athena) else (draft, None)

    def posted(self: Any, draft: dict[str, Any] | None, chat: int, message: Any, shows: str | None) -> None:
        """A card went out to this chat: remember it. One that can't be remembered stays as cards always did."""
        from .. import cards

        if draft is None or shows is None:
            return
        try:
            cards.remember(self.ctx.runtime, str(draft["id"]), self.name, str(chat), str(message["message_id"]), shows=shows)
        except Exception:  # noqa: BLE001 - the card is out: failing here would post it again
            log.exception("could not remember the card of draft %s on %s", draft.get("id"), self.name)

    async def update(self: Any, channel: str, message_id: str, text: str, *, draft: dict[str, Any], outcome: str | None = None) -> None:
        """cards.py: show a card as its draft is now, or close it: no buttons, and `outcome` as its last line."""
        from .telegram import card_text

        markup = None if outcome is not None else {"inline_keyboard": self.approval_keyboard(draft)}
        try:  # without a markup Telegram takes the keyboard away
            await self._edit("editMessageText", channel, message_id, text=card_text(text, draft, outcome or ""), reply_markup=markup,
                             link_preview_options={"is_disabled": True})
        except TelegramError as e:
            if e.status == 429 or e.status >= 500:  # "not now" is not this card's fault: cards.py tries it again
                raise httpx.TransportError(f"Telegram HTTP {e.status}") from None
            raise

    async def _edit(self: Any, method: str, channel: str, message_id: str, **changes: Any) -> None:
        try:
            await self._call(method, chat_id=int(channel), message_id=int(message_id), **changes)
        except RuntimeError as e:
            if "message is not modified" not in str(e):  # it shows that already
                raise

    # ----- who pressed, and what they are told -------------------------------------------------------------------------------

    def escape(self, text: str) -> str:
        return text  # cards are sent as plain text

    async def principal(self: Any, user: str) -> Any:
        return self.ctx.identity.find_by_chat("telegram", user) if self.ctx.identity else None

    def _unmapped(self) -> str:
        return "Not done: your Telegram account is not mapped to a reviewer"

    async def ephemeral(self: Any, channel: str, user: str, text: str, *, thread: str | None = None) -> None:
        """Telegram has no message only one person sees: it is said as a reply to what they pressed or wrote (`thread`)."""
        await self._say({"message": {"chat": {"id": int(channel)}, "message_id": int(thread) if thread else None}}, text)

    # ----- a press -------------------------------------------------------------------------------------------------------------

    async def card_pressed(self: Any, cq: dict[str, Any]) -> None:
        """A button of the new card. card_actions.press looks up who pressed and checks everything the button says."""
        from .. import card_actions as do

        verb, _, key = str(cq.get("data") or "").removeprefix(PREFIX).partition(":")
        message = cq.get("message") or {}
        chat, card = (message.get("chat") or {}).get("id"), message.get("message_id")
        quiet = verb in SWAPS or verb == NOTE
        try:  # first, as in _on_decision: a button can be answered only for a short while
            await self._call("answerCallbackQuery", callback_query_id=cq["id"], text=None if quiet else "Working on it…")
        except Exception as e:  # noqa: BLE001
            log.warning("Telegram couldn't answer button %s: %s", cq.get("id"), e)
        if chat is None or card is None:
            return
        action, choice = VERBS.get(verb, (verb, ""))
        does = do.Does("show", _swap(SWAPS[verb])) if verb in SWAPS else do.Does("redraft", _ask_note) if verb == NOTE else None
        pressed = do.press(self, user=str((cq.get("from") or {}).get("id") or ""), action=do.PREFIX + action,
                           value=f"{choice}|{key}" if choice else key, channel=str(chat), message_id=str(card), thread=str(card),
                           trigger=None, does=does)
        if action not in SLOW:
            await pressed
            return
        task = asyncio.create_task(_logged(pressed, verb))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)

    async def card_decided(self: Any, cq: dict[str, Any], person: Any) -> None:
        """After Approve or Reject on a card: it closes now, and does not wait for the tick, when its draft no longer waits.
        A press by someone Athena doesn't know changed nothing, and goes in the audit log."""
        from .. import cards

        athena = self.ctx.runtime
        if athena is None or not cards.enabled(athena):
            return
        verb, draft_id = (str(cq.get("data") or "").split(":") + [""])[:2]
        draft = athena.dispatcher.get(draft_id) if verb in ("a", "r") and draft_id else None
        if person is None:
            athena.db.audit(athena.config.organization_id, f"telegram:{(cq.get('from') or {}).get('id')}", "approval.unmapped_user",
                            draft.case_id if draft is not None else None, draft_id=draft_id,
                            verb="approve" if verb == "a" else "reject", via="telegram")
        elif draft is not None and draft.status != "pending":
            message = cq.get("message") or {}
            if (chat := (message.get("chat") or {}).get("id")) is not None and message.get("message_id"):
                cards.remember(athena, draft_id, self.name, str(chat), str(message["message_id"]))  # also one the tick gave up
            await cards.close_stale(athena, draft_id)

    # ----- With a note -----------------------------------------------------------------------------------------------------------

    async def note_given(self: Any, m: dict[str, Any]) -> bool:
        """Whether this message replies to a "With a note" prompt, which makes it nothing a customer wrote, whoever sent
        it. From the person who was asked, in time, it is the note: the draft is redrafted with it."""
        from .. import card_actions as do
        from .. import cards

        athena, asked = self.ctx.runtime, m.get("reply_to_message") or {}
        chat = (m.get("chat") or {}).get("id")
        if athena is None or not cards.enabled(athena) or not asked or chat is None:
            return False
        prompt = f"{self.name}:{chat}:{asked.get('message_id')}"
        entry = athena.db.kv_get(PROMPTS, prompt)
        if not isinstance(entry, dict):  # answered already, or too old
            return asked.get("text") == ASK and (asked.get("from") or {}).get("is_bot") is True
        user = str((m.get("from") or {}).get("id") or "")
        if _over(entry) or user != entry.get("user") or not m.get("text"):
            return True
        try:
            values = {"note": str(m["text"])}
            if (wrong := do.check(do.REDRAFT_FORM, values)):  # the prompt stays, for a better one
                await self.ephemeral(str(chat), user, wrong["note"], thread=str(m["message_id"]))
                return True
            _forget(athena, [prompt])  # first: a note is used once
            await do.submit(self, user=user, callback=do.REDRAFT_FORM, values=values,
                            meta={"key": entry["key"], "channel": str(chat), "ts": entry["card"], "thread": str(m["message_id"])})
        except Exception:
            log.exception("the note for a redraft on %s failed", self.name)
        return True


def _swap(name: str) -> Any:
    async def swap(c: Click) -> None:
        """Another keyboard on the card that was pressed. Nothing else changes, and nothing is decided by it."""
        from .. import card_actions as do

        draft, _ = do._allowed(c.athena, c.draft_id, c.person, "show", c.via)
        do._waiting(draft, c.revision)
        rows = keys(name, c.key) if name != FIRST else c.bot.approval_keyboard(c.athena.dispatcher.describe(draft))
        await c.bot._edit("editMessageReplyMarkup", c.channel, c.message_id, reply_markup={"inline_keyboard": rows})
    return swap


async def _ask_note(c: Click) -> None:
    """With a note: ask this person for it. Until they answer the draft only stops sending itself."""
    from .. import card_actions as do

    draft, _ = do._allowed(c.athena, c.draft_id, c.person, "redraft", c.via)
    do._may_work(c.athena, draft, c.person, "redraft", c.via)
    do._waiting(draft, c.revision)
    kept = {k: v for k, v in c.athena.db.kv_items(PROMPTS).items() if isinstance(v, dict)}
    mine = [k for k, v in kept.items() if k.startswith(f"{c.bot.name}:{c.channel}:") and (v.get("key"), v.get("user")) == (c.key, c.user)]
    if any(now() - parse_time(kept[k]["at"]) < SAME_PRESS for k in mine):
        return
    await do.ask(c, draft, "redraft", lambda: _prompt(c, kept, mine))


async def _prompt(c: Click, kept: dict[str, dict[str, Any]], mine: list[str]) -> None:
    # Telegram opens the reply only for people the message mentions (`selective`), so the first word is a mention of them.
    sent = await c.bot._call("sendMessage", chat_id=int(c.channel), text=ASK, reply_to_message_id=int(c.message_id),
                             reply_markup={"force_reply": True, "selective": True},
                             entities=[{"type": "text_mention", "offset": 0, "length": len("Reply"),
                                        "user": {"id": int(c.user), "is_bot": False, "first_name": c.person.display_name}}])
    _forget(c.athena, [*mine, *(k for k, v in kept.items() if _over(v))])
    c.athena.db.kv_set(PROMPTS, f"{c.bot.name}:{c.channel}:{sent['message_id']}",
                       {"key": c.key, "user": c.user, "card": c.message_id, "at": now().isoformat() + "Z"})


def _over(entry: dict[str, Any]) -> bool:
    asked = parse_time(entry.get("at"))
    return asked is None or now() - asked > PROMPT_FOR


def _forget(athena: Any, prompts: list[str]) -> None:
    with athena.db.session() as s:
        s.execute(delete(KV).where(KV.namespace == PROMPTS, KV.key.in_(prompts)))


async def _logged(work: Any, verb: str) -> None:
    try:
        await work
    except Exception:
        log.exception("Telegram button %s failed", verb)
