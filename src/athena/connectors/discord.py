"""Discord bot (type: discord): customers' questions in the channels you choose, approvals in your team's channel.

- Reads only the channels, forums and threads in `channels:` (discord_intake.py), by asking for new messages.
- An approved reply goes in a thread on the customer's own message, or in the thread or forum post they wrote in. Athena
  never answers there by itself: no acknowledgment, nothing without a person's approval.
- Approval cards with Approve, Reject and Edit in console go to `channel`, the team's own channel, with a thread per
  case. Clicks come down a connection the bot opens (discord_gateway.py), so no public address is needed.
- People are known by the Discord user id on their account (`discord_user_id`). Anyone else is refused.
- A notice-only incoming webhook is still `type: chat_webhook` with `style: discord` (chatops.py).

    - type: discord
      name: discord-bot
      settings:
        bot_token: ${DISCORD_BOT_TOKEN}
        channel: "112233445566778899"        # the team's channel, for approvals and alerts
        channels:                             # what Athena reads: ids in quotes
          - {id: "223344556677889900", name: "#help", product: klasio}
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select

from ..db import Event, now
from ..events import InboundEvent
from ..redact import forget_known
from . import discord_api as dc
from .base import Delivery, DeliveryUnknown, SendRefused, register
from .chat_bot import TICKET_TOO_LONG, Button, ChatBot, Posted, Row, approval_key
from .discord_api import Api, DiscordError, RateLimited, TokenRefused, Unclear, clip, size, snowflake, split_message
from .discord_gateway import Gateway
from .discord_intake import Intake
from .telegram import web_address

log = logging.getLogger("athena.discord")

APPROVE, REJECT = "athena_approve", "athena_reject"
SENDS = ("reply", "info_request", "followup", "resolution")  # what a person approved; an automatic acknowledgment isn't here
MAX_PARTS = 5  # messages one reply may take
SUPPRESS_EMBEDS, EPHEMERAL = 1 << 2, 1 << 6
NOBODY: dict[str, Any] = {"parse": []}  # allowed_mentions: whatever the text says, nobody is pinged
STYLES = {"primary": 1, "danger": 4}
CLICK, FORM = 3, 5  # interaction types
_BIDI = re.compile("[\u202a-\u202e\u2066-\u2069]")
_LINE_START = re.compile(r"^([ \t>]*)(#{1,3} |-# |>>> )", re.MULTILINE)
LOOK_PAGES = 10  # hundreds of messages to look through for a reply whose send was never confirmed


@dataclass(frozen=True)
class Watched:
    """One channel, forum or thread Athena reads."""

    id: str
    name: str = ""
    product: str = ""


class PartRefused(DiscordError):
    """Discord clearly refused one message of a reply. The text says which parts went out before it."""


@dataclass
class Click:
    """The button press being handled: how to answer it, and whether Discord has had its first answer (due in 3 seconds)."""

    id: str
    token: str
    app: str
    user: str
    answered: bool = False


_CLICK: ContextVar[Click | None] = ContextVar("discord_click", default=None)


def watched_channels(raw: Any) -> list[Watched]:
    """`channels:` as a list, from ids alone or {id, name, product}. Anything that isn't a Discord id is left out."""
    out: dict[str, Watched] = {}
    for item in raw if isinstance(raw, list) else []:
        entry = item if isinstance(item, dict) else {"id": item}
        if cid := snowflake(entry.get("id")):
            out.setdefault(cid, Watched(cid, str(entry.get("name") or ""), str(entry.get("product") or "")))
    return list(out.values())


@register
class Discord(ChatBot):
    type = "discord"
    capabilities = frozenset({"intake", "deliver", "notify", "approve"})
    surface = "discord"
    label = "Discord"
    feature = "discord_bot"
    auto_acknowledge = False  # a public channel gets a real answer, never an automatic one

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.poll_seconds = max(10.0, float(self.settings.get("poll_seconds") or 30))
        self.watched = watched_channels(self.setting("channels"))
        self.api = Api(lambda: self.http, lambda: self.setting("bot_token"))
        self.intake = Intake(self)
        self.gateway = Gateway(self.api, lambda: self.setting("bot_token"), self.on_interaction)
        self._listener: asyncio.Task[Any] | None = None
        self._clicks: deque[str] = deque(maxlen=500)
        self._channels: dict[str, dict[str, Any]] = {}  # what Discord said about a channel since Athena started
        self._kinds: dict[str, int] | None = None  # channel id -> type, kept for links

    # ----- lifecycle -----------------------------------------------------------------------

    @property
    def listens(self) -> bool:
        """Clicks only happen on cards, and cards only go to a team channel."""
        return bool(self.setting("bot_token") and (self.channel or snowflake(self.setting("alert_channel")) or self.routes.routes))

    def listen(self) -> None:
        if self.listens and (self._listener is None or self._listener.done()):
            self.gateway.state, self.gateway.problem = "connecting", ""  # from now on, not from when the task gets its turn
            self._listener = asyncio.ensure_future(self.gateway.run())

    async def start(self) -> None:
        self.listen()

    async def stop(self) -> None:
        if self._listener is not None:
            self._listener.cancel()
            await asyncio.gather(self._listener, return_exceptions=True)
            self._listener = None
        await super().stop()

    # ----- channels ------------------------------------------------------------------------

    @property
    def channel(self) -> str:
        """The team's channel, or "" when this bot only reads and replies."""
        return snowflake(self.setting("channel"))

    def page_channel(self, wanted: str | None) -> str | None:
        """A page's channel may name one on another surface (a Slack id): then it goes to this bot's own."""
        return snowflake(wanted) or snowflake(self.setting("alert_channel")) or self.channel or None

    def _route(self, case: dict[str, Any] | None, kind: str | None) -> tuple[str, bool]:
        """An alerts channel that isn't a Discord id would lose the notice: then it goes to the team's channel."""
        channel, shared = super()._route(case, kind)
        return (channel, shared) if snowflake(channel) else (self.channel, True)

    def product_alert_channel(self, case: dict[str, Any]) -> str | None:
        return snowflake(super().product_alert_channel(case)) or None

    async def channel_info(self, channel: str, *, fresh: bool = False) -> dict[str, Any]:
        """A channel's type, server, parent and name. Asked once; none of these change without a new channel."""
        if fresh or channel not in self._channels:
            c = await self.api.call("GET", f"/channels/{channel}", wait=dc.POLL_WAIT)
            self._channels[channel] = {"type": c.get("type"), "guild": str(c.get("guild_id") or ""), "parent": str(c.get("parent_id") or ""),
                                       "name": str(c.get("name") or "")}
            if any(channel == w.id for w in self.watched) and self._known_kinds().get(channel) != c.get("type"):
                self._kinds = {**self._known_kinds(), channel: c.get("type")}
                self.save_cursor("kinds", self._kinds)
        return self._channels[channel]

    def _known_kinds(self) -> dict[str, Any]:
        if self._kinds is None:
            self._kinds = dict(self.cursor("kinds") or {})
        return self._kinds

    async def _for_the_team(self, channel: str) -> None:
        """Cards and notices show customers' words and Athena's drafts: never post them where customers read. That is a
        channel Athena reads, a thread in one, and a channel with a single thread in it that Athena reads."""
        if not snowflake(channel):
            raise DiscordError("no team channel is chosen: pick one on the Discord page")
        customers = {w.id for w in self.watched}
        for w in self.watched:
            if self._known_kinds().get(w.id) in dc.READABLE:
                continue  # not a thread: nothing to ask
            try:
                info = await self.channel_info(w.id)
            except DiscordError as e:
                if e.status in (403, 404):
                    continue  # gone, or the bot isn't let in: nobody writes to Athena there
                raise
            if info["type"] in dc.THREADS:
                customers.add(info["parent"])
        here = {channel} if channel in customers else {channel, (await self.channel_info(channel))["parent"]}
        if here & customers:
            raise DiscordError("that is a channel customers write in: team notices need a channel of their own")

    def url_for(self, thread_ref: str) -> str | None:
        guild, channel, root = self._parts(thread_ref) or ("", "", "")
        if not guild:
            return None
        if channel != root and self._known_kinds().get(channel) not in dc.POST_ONLY:
            return f"{dc.SITE}/channels/{guild}/{channel}/{root}"
        return f"{dc.SITE}/channels/{guild}/{root}"

    def link_label(self, thread_ref: str, number: str | None = None) -> str:
        return "Discord thread"

    @staticmethod
    def _parts(thread_ref: str | None) -> tuple[str, str, str] | None:
        """(server, channel, thread) of a case, or None when it isn't one of ours."""
        parts = str(thread_ref or "").split("/")
        return (parts[0], parts[1], parts[2]) if len(parts) == 3 and all(snowflake(p) for p in parts) else None

    # ----- reading -------------------------------------------------------------------------

    async def poll(self) -> list[InboundEvent]:
        if not self.watched:
            return []
        return await self.intake.gather()

    async def ingested(self, events: list[InboundEvent]) -> None:
        """What a poll found is stored: remember where it got to. When a message couldn't be stored, the same ones are read
        again at the next poll, and those stored already aren't taken twice."""
        keys = [f"{e.source}:{e.idempotency_key}" for e in events]
        with self.ctx.db.session() as s:
            stored = sum(len(s.scalars(select(Event.id).where(Event.idempotency_key.in_(keys[i:i + 500]))).all()) for i in range(0, len(keys), 500))
        if stored < len(set(keys)):
            self._poll_failed(f"{len(set(keys)) - stored} messages could not be stored; Athena reads them again")
            return
        self.intake.keep()
        if events and self.intake.problems:  # some channels were read and others weren't: Health says which
            self._poll_failed(self.intake.trouble())

    def _poll_failed(self, error: str) -> None:
        self.ctx.db.kv_set("connector_poll", self.name, {"at": now().isoformat() + "Z", "ok": False, "error": forget_known(error)[:300]})

    # ----- replying to the customer -----------------------------------------------------------

    async def deliver(self, d: Delivery) -> str:
        key = f"sent:{d.idempotency_key}"
        progress = dict(self.cursor(key) or {})
        try:
            return await self._deliver(d, key, progress)
        except PartRefused:
            raise  # it says itself what went out
        except (SendRefused, DiscordError) as e:
            if not progress.get("ids") and not progress.get("after"):
                raise
            # This try stopped before sending, but an earlier one didn't: "refused" or "failed" would say nothing was sent.
            unsure = DeliveryUnknown if progress.get("after") else DiscordError
            raise unsure(f"{e}. An earlier try may have put some of this reply in the conversation: read it there first. "
                               "An edited draft is sent whole") from None

    async def _deliver(self, d: Delivery, key: str, progress: dict[str, Any]) -> str:
        if d.kind not in SENDS:
            raise SendRefused(f"Discord takes replies a person approved, not '{d.kind}'")
        where = self._parts(d.thread_ref)
        if where is None:
            raise SendRefused("this case has no Discord conversation to answer in")
        guild, channel, root = where
        if channel not in {w.id for w in self.watched}:
            raise SendRefused("Athena no longer reads that Discord channel: choose it again on the Discord page to reply there")
        parts = split_message(d.body)
        if not parts:
            raise SendRefused("the reply is empty")
        if len(parts) > MAX_PARTS:
            raise SendRefused(f"the reply is too long for Discord ({len(parts)} messages, at most {MAX_PARTS}): shorten it")
        done = list(progress.get("ids") or [])
        if len(done) >= len(parts):
            return done[-1]
        thread, newest = await self._thread_for(guild, channel, root)
        if progress.get("after"):  # an earlier try ended without an answer: look before sending it again
            if (landed := await self._landed(thread, parts[len(done)], str(progress["after"]))) is not None:
                done.append(landed)
                self.save_cursor(key, {"ids": done})
        for i in range(len(done), len(parts)):
            self.save_cursor(key, {"ids": done, "after": done[-1] if done else newest})
            nonce = hashlib.sha256(f"{self.name}:{d.idempotency_key}:{i}".encode()).hexdigest()[:24]
            try:
                sent = await self.api.call("POST", f"/channels/{thread}/messages", json={
                    "content": parts[i], "nonce": nonce, "enforce_nonce": True, "allowed_mentions": NOBODY, "flags": SUPPRESS_EMBEDS})
                message_id = str(sent["id"])
            except (Unclear, KeyError, TypeError) as e:
                why = str(e) if isinstance(e, Unclear) else "Discord's answer didn't name the message"
                raise DeliveryUnknown(f"{why}. {self._progress(i, len(parts), 'may or may not be there')}".strip()) from None
            except DiscordError as e:
                self.save_cursor(key, {"ids": done})  # a clear no: this part was not sent
                raise PartRefused(f"{e}. {self._progress(i, len(parts), 'was not sent')}".strip(), status=e.status, code=e.code) from None
            done.append(message_id)
            self.save_cursor(key, {"ids": done})
        return done[-1]

    @staticmethod
    def _progress(sent: int, of: int, last: str) -> str:
        if of == 1:
            return ""
        return f"Part {sent + 1} of {of} {last}" + (f"; the {sent} before it went out, and sending again skips them" if sent else "")

    async def _landed(self, thread: str, text: str, after: str) -> str | None:
        """The id of our own message with this text, written after the thread's newest message when it was tried. An older
        reply with the same words is before that mark, so it isn't mistaken for this one."""
        me = str((await self.api.call("GET", "/users/@me")).get("id"))
        for _ in range(LOOK_PAGES):
            page = await self.api.call("GET", f"/channels/{thread}/messages", params={"after": after, "limit": 100})
            for m in sorted(page, key=lambda m: int(m["id"])):
                if str((m.get("author") or {}).get("id")) == me and str(m.get("content") or "").strip() == text.strip():
                    return str(m["id"])
                after = str(m["id"])
            if len(page) < 100:
                return None
        raise DeliveryUnknown("too much was written in the thread since to tell whether the reply is there: look for it, and answer there "
                              "by hand if it isn't")

    async def _thread_for(self, guild: str, channel: str, root: str) -> tuple[str, str]:
        """(the conversation's own thread, its newest message). The thread is made on the customer's message the first
        time. Raises before anything is sent."""
        try:
            t = await self.api.call("GET", f"/channels/{root}")
        except DiscordError as e:
            if e.code != dc.UNKNOWN_CHANNEL:
                raise
        else:
            if str(t.get("guild_id") or "") != guild or (root != channel and str(t.get("parent_id") or "") != channel):
                raise SendRefused("that thread isn't in the channel this case came from")
            if (t.get("thread_metadata") or {}).get("locked"):
                raise SendRefused("the Discord thread is locked: unlock it to reply there")
            return root, snowflake(t.get("last_message_id")) or root
        try:
            source = await self.api.call("GET", f"/channels/{channel}/messages/{root}")
        except DiscordError as e:
            if e.code in (dc.UNKNOWN_MESSAGE, dc.UNKNOWN_CHANNEL):
                raise SendRefused("the customer's Discord message was deleted, so there is nowhere to reply") from None
            raise
        author = source.get("author") or {}
        name = clip(f"Support: {author.get('global_name') or author.get('username') or 'your question'}", 100)
        try:
            thread = str((await self.api.call("POST", f"/channels/{channel}/messages/{root}/threads",
                                              json={"name": name, "auto_archive_duration": 10080}))["id"])
        except DiscordError as e:
            if e.code != dc.THREAD_EXISTS:
                raise
            thread = root
        try:  # so the thread shows up for the customer; the reply is there either way
            await self.api.call("PUT", f"/channels/{thread}/thread-members/{author.get('id')}")
        except DiscordError as e:
            log.info("%s: could not add the customer to their thread: %s", self.name, e)
        return thread, root

    # ----- the team's channel ------------------------------------------------------------------

    def escape(self, text: str) -> str:
        """Untrusted text, made inert: no pings, no links that hide where they go, no big headings, hidden text or code
        blocks that swallow the rest of the card, no characters that turn the text around."""
        text = _BIDI.sub("", text).replace("@", "@\u200b").replace("<", "<\u200b").replace("](", "]\u200b(")
        text = text.replace("\\", "\\\\").replace("`", "\\`")
        text = re.sub(r"\|(?=\|)", "|\u200b", text)
        return _LINE_START.sub("\\1\u200b\\2", text)

    async def notify(self, text: str, *, draft: dict[str, Any] | None = None, case: dict[str, Any] | None = None,
                     kind: str | None = None) -> None:
        if not self.routes_only and not self._route(case, kind)[0]:
            return  # no team channel: this bot only reads and replies
        await super().notify(text, draft=draft, case=case, kind=kind)

    def _button(self, b: Button) -> dict[str, Any] | None:
        if b.url:
            return {"type": 2, "style": 5, "label": clip(b.label, 80), "url": b.url[:512]} if web_address(b.url) else None
        custom = f"{b.action}|{b.value}"
        if len(custom) > 100:
            log.warning("%s: a button's value is too long for Discord: %s", self.name, b.action)
            return None
        return {"type": 2, "style": STYLES.get(b.style or "", 2), "label": clip(b.label, 80), "custom_id": custom}

    def _message(self, text: str, draft: dict[str, Any] | None, rows: list[Row] | None, outcome: str | None = None) -> dict[str, Any]:
        """What Discord is sent for a notice, an approval card, or a card that was decided."""
        lines, bars, embeds = [text], [], []
        if draft is not None:
            summary, body = self.card_text(draft)
            summary = summary.partition("\n")[2]  # its first line is the headline, which `text` already says
            url = str(draft.get("console_url") or "")
            if not web_address(url) and url:
                body += f"\n\n{self.markup(f'[Edit in console]({url})')}"
            if size(body) > 3700:
                body = clip(body, 3600) + "\n_(truncated: the console shows the full text)_"
            shown = clip(summary, 1900)
            embeds = [{"description": shown}, {"description": body}]
            if outcome:
                lines.append(outcome)
            else:
                value = approval_key(draft)
                fits = self.ticket_fits(shown, draft)  # issue 178: no Approve for a ticket change the card cuts off
                if not fits:
                    lines.append(TICKET_TOO_LONG)
                approve = Button(draft.get("approve_label") or "Approve", APPROVE, value, style="primary") if fits else None
                bars.append([b for b in (approve, Button("Reject", REJECT, value, style="danger"),
                                         Button("Edit in console", "", url=url or None)) if b])
        for row in rows or []:
            if row.text:
                lines.append(row.text)
            bars += [row.buttons[i:i + 5] for i in range(0, len(row.buttons), 5)]
        built = [[b for b in (self._button(b) for b in bar if b.url or b.action) if b] for bar in bars]
        out: dict[str, Any] = {"content": clip("\n".join(x for x in lines if x), 1900), "embeds": embeds, "allowed_mentions": NOBODY,
                               "components": [{"type": 1, "components": bar} for bar in built if bar][:5]}
        if not embeds:
            out["flags"] = SUPPRESS_EMBEDS
        return out

    async def post(self, channel: str, text: str, *, thread: str | None = None, draft: dict[str, Any] | None = None,
                   rows: list[Row] | None = None) -> Posted:
        await self._for_the_team(channel)
        message = self._message(text, draft, rows)
        if not thread or thread == channel:
            return Posted(channel, str((await self.api.call("POST", f"/channels/{channel}/messages", json=message))["id"]))
        into = thread  # a thread has the id of the message it was started on
        try:
            sent = await self.api.call("POST", f"/channels/{into}/messages", json=message)
        except (RateLimited, TokenRefused, Unclear):
            raise
        except DiscordError as e:
            into = await self._start_thread(channel, thread) if e.code == dc.UNKNOWN_CHANNEL else channel
            sent = await self.api.call("POST", f"/channels/{into}/messages", json=message)
        return Posted(channel, str(sent["id"]))

    async def _start_thread(self, channel: str, root: str) -> str:
        """The case's thread under its first message; the channel itself when that can't be, so no approval gets lost."""
        try:
            await self.api.call("POST", f"/channels/{channel}/messages/{root}/threads",
                                json={"name": clip(f"Case {self.case_for_thread(channel, root) or 'updates'}", 100), "auto_archive_duration": 10080})
        except (RateLimited, TokenRefused):
            raise
        except DiscordError as e:
            if e.code != dc.THREAD_EXISTS:
                log.warning("%s: could not start a case thread, posting in the channel: %s", self.name, e)
                return channel
        return root

    async def update(self, channel: str, message_id: str, text: str, *, draft: dict[str, Any] | None = None,
                     outcome: str | None = None, rows: list[Row] | None = None) -> None:
        await self._for_the_team(channel)
        await self.api.call("PATCH", f"/channels/{channel}/messages/{message_id}", json=self._message(text, draft, rows, outcome))

    async def ephemeral(self, channel: str, user: str, text: str, *, thread: str | None = None) -> None:
        """Only the person who clicked sees it. Discord allows that only as the answer to a click."""
        click = _CLICK.get()
        if click is None:
            log.info("%s: nothing to answer privately, so nothing was said", self.name)
            return
        message = {"content": clip(text, 1900), "flags": EPHEMERAL | SUPPRESS_EMBEDS, "allowed_mentions": NOBODY}
        if click.answered:
            await self.api.call("POST", f"/webhooks/{click.app}/{click.token}", json=message, auth=False)
        else:
            await self._answer(click, {"type": 4, "data": message})

    def _unmapped(self) -> str:
        """Discord has no email to match by, so say the id an Admin needs. Only the person who clicked sees it."""
        click = _CLICK.get()
        which = f"add your Discord user id, {click.user}," if click is not None else "add your Discord user id"
        return ("Athena doesn't know your Discord account yet, so it can't take that from you. Ask an Admin to "
                f"{which} to your account: Settings → Connections → Discord, People.")

    # ----- clicks --------------------------------------------------------------------------------

    async def _answer(self, click: Click, body: dict[str, Any]) -> bool:
        """The first answer to a click. False when Discord didn't take it: too late, or another Athena was faster."""
        try:
            await self.api.call("POST", f"/interactions/{click.id}/{click.token}/callback", json=body, auth=False, wait=1.0)
        except DiscordError as e:
            log.warning("%s: a click could not be answered: %s", self.name, e)
            return False
        click.answered = True
        return True

    def on_interaction(self, data: dict[str, Any]) -> None:
        """A click or a filled-in form, from the bot's own connection to Discord, which says who it was."""
        cid = str(data.get("id") or "")
        if not cid or cid in self._clicks or data.get("type") not in (CLICK, FORM):
            return
        self._clicks.append(cid)
        self.spawn(self._clicked(data))

    async def _clicked(self, data: dict[str, Any]) -> None:
        user = snowflake(((data.get("member") or {}).get("user") or {}).get("id"))
        click = Click(str(data["id"]), str(data.get("token") or ""), str(data.get("application_id") or ""), user)
        _CLICK.set(click)  # this task's own: spawn() gave it a context to itself
        message_id, channel = snowflake((data.get("message") or {}).get("id")), snowflake(data.get("channel_id"))
        if not (user and message_id and channel):
            return  # not a click on a card in a server
        pressed = data.get("data") or {}
        action, _, value = str(pressed.get("custom_id") or "").partition("|")
        if data["type"] == CLICK and action == REJECT:
            await self.reject_clicked(user=user, value=value, channel=channel, message_id=message_id, thread=None, trigger=click.id)
            return
        # Nothing is done for a click Discord no longer takes an answer to: the person saw it fail, and presses again.
        if not await self._answer(click, {"type": 6}):
            return
        try:
            await self._for_the_team(channel)
        except DiscordError as e:  # a card from before customers were let in: deciding there would show them the outcome
            await self.ephemeral(channel, user, f"Not done: {e}. Decide it in the console.")
            return
        if data["type"] == FORM:
            if action == REJECT:
                await self.decide(user=user, verb="reject", value=value, channel=channel, message_id=message_id, note=self._reason(pressed))
        elif action == APPROVE:
            await self.decide(user=user, verb="approve", value=value, channel=channel, message_id=message_id)
        else:
            await self.on_action(user=user, action_id=action, value=value, channel=channel, message_id=message_id, thread=None,
                                 trigger=click.id)

    @staticmethod
    def _reason(form: dict[str, Any]) -> str:
        for item in form.get("components") or []:
            for field in [item.get("component") or {}, *(item.get("components") or [])]:
                if field.get("custom_id") == "reason":
                    return str(field.get("value") or "").strip()[:1000]
        return ""

    async def open_reject_dialog(self, trigger: str, value: str, channel: str, message_id: str, thread: str | None) -> bool:
        """Ask why. Always True: when the form can't open nothing is rejected, and the person presses again."""
        click = _CLICK.get()
        if click is not None:
            await self._answer(click, {"type": 9, "data": {"custom_id": f"{REJECT}|{value}"[:100], "title": "Reject this draft", "components": [
                {"type": 18, "label": "What should Athena change?", "component": {
                    "type": 4, "custom_id": "reason", "style": 2, "required": False, "max_length": 1000,
                    "placeholder": "Your note goes to Athena, never to the customer."}}]}})
        return True
