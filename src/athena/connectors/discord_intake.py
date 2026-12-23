"""Reading Discord: the messages people write in the chosen channels and threads become cases.

Athena asks for new messages every `poll_seconds` (30 by default) instead of listening on Discord's live feed. Where it
got to is saved with the cases, so messages written while Athena was down are read when it is back, and an edited
message keeps its id and is never a second one. A channel is read from the moment it is chosen: old messages are left
alone, and so is everything said while it wasn't chosen.

What is one conversation:
- a thread or a forum post,
- a message in a channel, with what its author adds in the next ten minutes, and every Discord reply to those.
Athena's answer goes in a thread on the first message, and what the customer writes there joins the case.
"""

from __future__ import annotations

import copy
import logging
import re
import time
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from ..db import Case, Message
from ..events import InboundEvent
from ..helpdesk import parse_time
from .discord_api import (
    MESSAGE_CONTENT,
    POLL_WAIT,
    POST_ONLY,
    PRIVATE_THREAD,
    READABLE,
    THREADS,
    DiscordError,
    RateLimited,
    TokenRefused,
    at_time,
)

if TYPE_CHECKING:
    from .discord import Discord

log = logging.getLogger("athena.discord")

PAGE = 100  # Discord's most per request
PAGES = 5  # per channel or thread and poll; the rest waits for the next one
SWEEP_EVERY = 45 * 60.0  # seconds between looks at threads archived since the last look
SWEEP_PAGES = 20
SAME_TALK = 600.0  # seconds in which an author's next message in a channel still belongs to their last one
LOOK_AGAIN = 600.0  # seconds before a thread that came back empty is asked for again
KEEP_ANSWERS = 200  # teammates' replies remembered per channel
KEEP_CURSORS = 30 * 86400.0  # a thread quiet for this long is read from the channel's own mark again
USER_MESSAGE, REPLY = 0, 19  # the message types a person writes; the others are Discord's own notices
CONTENT_OFF = ("Discord hides what people write from this bot: turn on Message Content Intent under Bot in the Discord "
               "developer portal, then save. No message was skipped.")
_MENTION = re.compile(r"<@!?([0-9]+)>")


class ContentHidden(DiscordError):
    """Messages come back blank because the Message Content Intent is off."""


def name_of(user: dict[str, Any]) -> str:
    return str(user.get("global_name") or user.get("username") or "Discord user")[:100]


def said(message: dict[str, Any]) -> str:
    """What a person wrote, as text: people's names instead of ids, a forwarded message, and what files came with it."""
    names = {str(u.get("id")): name_of(u) for u in message.get("mentions") or []}
    parts = [str(message.get("content") or "")]
    for snap in message.get("message_snapshots") or []:
        inner = (snap or {}).get("message") or {}
        lines = [str(inner.get("content") or ""), *_extras(inner)]
        parts.append("(forwarded) " + "\n".join(x for x in lines if x.strip()))
    parts += _extras(message)
    text = "\n".join(p for p in parts if p.strip())
    return _MENTION.sub(lambda m: "@" + names.get(m[1], "someone"), text).strip()


def _extras(message: dict[str, Any]) -> list[str]:
    out = [f"[Attached: {a.get('filename') or 'a file'}]" for a in message.get("attachments") or []]
    out += [f"[Sticker: {s.get('name') or '?'}]" for s in message.get("sticker_items") or []]
    if isinstance(poll := message.get("poll"), dict):
        out.append(f"[Poll: {((poll.get('question') or {}).get('text')) or '?'}]")
    return out


def blank(message: dict[str, Any]) -> bool:
    return not said(message) and not message.get("embeds") and not message.get("components")


class Intake:
    """One connector's reading. `gather()` returns the new events and holds back where it got to until `keep()`."""

    def __init__(self, conn: Discord):
        self.conn = conn
        self._next: dict[str, Any] | None = None
        self._empty: dict[str, tuple[str, float]] = {}  # thread -> (its last message id, when it came back empty)
        self._looked: set[str] = set()  # channels whose archived threads were looked at since Athena started
        self._looking: set[str] = set()  # the same, for this poll: counts once what it found is stored
        self._content_ok = False  # asked once a poll: someone may turn the intent off later
        self.problems: dict[str, str] = {}  # channel id -> what went wrong in the last poll

    # ----- where it got to -----------------------------------------------------------------

    def _load(self) -> dict[str, Any]:
        saved = copy.deepcopy(self.conn.cursor("intake") or {})
        old, clock = saved.get("channels") or {}, time.time()
        channels = {}
        for w in self.conn.watched:  # a channel no longer chosen is forgotten: chosen again, it starts from then
            channels[w.id] = old.get(w.id) or {"baseline": str(at_time(clock)), "after": str(at_time(clock)), "threads": {},
                                               "recent": {}, "swept": clock}
        return {"channels": channels}

    def keep(self) -> None:
        if self._next is not None:
            self.conn.save_cursor("intake", self._next)
            self._next = None
            self._looked |= self._looking

    def trouble(self) -> str:
        """What went wrong in the last poll, channel by channel, or ""."""
        names = {w.id: w.name or w.id for w in self.conn.watched}
        return "; ".join(f"{names.get(k, k)}: {v}" for k, v in self.problems.items())[:280]

    # ----- one poll ------------------------------------------------------------------------

    async def gather(self) -> list[InboundEvent]:
        state = self._next = self._load()
        self.problems, self._content_ok, self._looking = {}, False, set()
        found: list[tuple[int, InboundEvent]] = []
        batch: dict[str, tuple[str, str]] = {}  # message id -> (conversation, who started it), for what isn't a case yet
        active: dict[str, list[dict[str, Any]]] = {}  # server -> its open threads
        stopped: DiscordError | None = None
        for w in self.conn.watched:
            try:
                await self._channel(w, state["channels"][w.id], found, batch, active)
            except (RateLimited, TokenRefused) as e:
                stopped = e  # the same answer waits for every other channel: leave them to the next poll
                self.problems[w.id] = str(e)
                break
            except DiscordError as e:
                self.problems[w.id] = str(e)
                log.warning("%s: reading %s failed: %s", self.conn.name, w.name or w.id, e)
        events = [e for _, e in sorted(found, key=lambda pair: pair[0])]
        if self.problems and not events:
            self.keep()  # what was read holds nothing for a case, so nothing is lost by moving past it
            if isinstance(stopped, RateLimited):
                raise stopped
            raise DiscordError(self.trouble())
        return events

    async def _channel(self, w: Any, state: dict[str, Any], found: list[tuple[int, InboundEvent]], batch: dict[str, tuple[str, str]],
                       active: dict[str, list[dict[str, Any]]]) -> None:
        info = await self.conn.channel_info(w.id)
        kind, guild = info["type"], info["guild"]
        if not guild or kind not in (*READABLE, *THREADS):
            raise DiscordError("Athena can't read this kind of channel: choose a text, announcement or forum channel, or a thread")
        if kind in THREADS:
            async for m in self._new(w.id, state, "after"):
                self._take(m, f"{guild}/{w.id}/{w.id}", w, info["name"], found, batch)
            state.pop("more", None)
            return
        whole = True
        if kind not in POST_ONLY:
            async for m in self._new(w.id, state, "after"):
                ref = self._conversation(m, guild, w, state, batch)
                self._take(m, ref, w, "", found, batch)
            whole = not state.pop("more", False)
        if guild not in active:
            data = await self.conn.api.call("GET", f"/guilds/{guild}/threads/active", wait=POLL_WAIT)
            active[guild] = data.get("threads") or []
        threads = [t for t in active[guild] if str(t.get("parent_id")) == w.id]
        sweep = None
        if time.time() - float(state.get("swept") or 0) >= SWEEP_EVERY or w.id not in self._looked:
            sweep = time.time()
            old, all_seen = await self._archived(w.id, float(state.get("swept") or 0))
            threads += old
            whole = whole and all_seen
        chosen = {x.id for x in self.conn.watched}
        for t in threads:
            tid, last = str(t.get("id")), str(t.get("last_message_id") or "")
            if t.get("type") == PRIVATE_THREAD or tid in chosen or not last:
                continue
            cursors = state["threads"]
            after = cursors.get(tid) or str(max(int(tid) - 1, int(state["baseline"])))
            seen, when = self._empty.get(tid, ("", 0.0))
            if int(last) <= int(after) or (seen == last and time.monotonic() - when < LOOK_AGAIN):
                continue
            here, got = {"at": after}, False
            try:
                async for m in self._new(tid, here, "at"):
                    got = True
                    self._take(m, f"{guild}/{w.id}/{tid}", w, str(t.get("name") or ""), found, batch)
            except DiscordError as e:
                if e.status != 404:
                    raise
                got = True  # deleted a moment ago: the other threads still count
            finally:  # a page that was read stays read, even when the next one failed
                if here["at"] != after:
                    cursors[tid] = here["at"]
            whole = whole and not here.get("more")
            if not got:
                self._empty[tid] = (last, time.monotonic())
        if sweep is not None:
            if whole:
                self._looking.add(w.id)
                state["swept"] = sweep
                old_mark = at_time(sweep - KEEP_CURSORS)
                if old_mark > int(state["baseline"]):  # everything before it was read: its threads need no mark of their own
                    state["baseline"] = str(old_mark)
                    state["threads"] = {k: v for k, v in state["threads"].items() if int(v) > old_mark}

    async def _new(self, channel: str, marks: dict[str, Any], key: str) -> AsyncIterator[dict[str, Any]]:
        """New messages in a channel or thread, oldest first. The mark moves past each one after it was handled."""
        for _ in range(PAGES):
            data = await self.conn.api.call("GET", f"/channels/{channel}/messages", params={"after": marks[key], "limit": PAGE}, wait=POLL_WAIT)
            for m in sorted(data, key=lambda m: int(m["id"])):
                if self._from_a_person(m) and blank(m):
                    await self._check_content()
                yield m
                marks[key] = str(m["id"])
            if len(data) < PAGE:
                return
        marks["more"] = True

    async def _check_content(self) -> None:
        """A message with nothing in it: either there really is nothing, or the bot isn't allowed to see it."""
        if self._content_ok:
            return
        app = await self.conn.api.call("GET", "/applications/@me", wait=POLL_WAIT)
        if not int(app.get("flags") or 0) & MESSAGE_CONTENT:
            raise ContentHidden(CONTENT_OFF)
        self._content_ok = True

    async def _archived(self, channel: str, since: float) -> tuple[list[dict[str, Any]], bool]:
        """Public threads archived since the last look (someone closed them before Athena read the last message)."""
        out: list[dict[str, Any]] = []
        before: str | None = None
        for _ in range(SWEEP_PAGES):
            params = {"limit": PAGE, **({"before": before} if before else {})}
            data = await self.conn.api.call("GET", f"/channels/{channel}/threads/archived/public", params=params, wait=POLL_WAIT)
            threads = data.get("threads") or []
            for t in threads:
                before = str((t.get("thread_metadata") or {}).get("archive_timestamp") or "")
                at = parse_time(before)
                if at is not None and (at - parse_time("1970-01-01T00:00:00Z")).total_seconds() < since - 60:  # type: ignore[operator]
                    return out, True
                out.append(t)
            if not data.get("has_more") or not threads or not before:
                return out, True
        log.warning("%s: more threads were archived in %s than one look reads", self.conn.name, channel)
        return out, False

    # ----- one message ---------------------------------------------------------------------

    def _from_a_person(self, m: dict[str, Any]) -> bool:
        """Not a bot (Athena included), a webhook or one of Discord's own notices."""
        author = m.get("author") or {}
        return not (author.get("bot") or author.get("system") or m.get("webhook_id")) and m.get("type", 0) in (USER_MESSAGE, REPLY)

    def _from_the_team(self, m: dict[str, Any]) -> bool:
        ids = self.conn.ctx.identity
        return ids is not None and ids.find_by_chat("discord", (m.get("author") or {}).get("id")) is not None

    def _conversation(self, m: dict[str, Any], guild: str, w: Any, state: dict[str, Any], batch: dict[str, tuple[str, str]]) -> str:
        """The conversation a message in the channel itself belongs to: the one it replies to, its author's last one of
        the past ten minutes, or a new one."""
        own = f"{guild}/{w.id}/{m['id']}"
        if not self._from_a_person(m):
            return own
        author, at = str((m.get("author") or {}).get("id")), int(m["id"]) / (1 << 22) / 1000
        recent = {k: v for k, v in state["recent"].items() if at - v[1] < SAME_TALK}
        asked = str((m.get("message_reference") or {}).get("message_id") or "") if m.get("type") == REPLY else ""
        answers = state.setdefault("answers", {})  # a teammate's reply to a customer -> that conversation
        if asked:
            ref = (batch[asked][0] if asked in batch else answers.get(asked) or self._case_of(asked, f"{guild}/{w.id}/{asked}")) or own
        if self._from_the_team(m):  # never read, but the customer's reply to it belongs to the same conversation
            if asked and ref != own:
                state["answers"] = dict(sorted({**answers, str(m["id"]): ref}.items(), key=lambda kv: int(kv[0]))[-KEEP_ANSWERS:])
            return own
        if not asked:
            ref = recent[author][0] if author in recent else own
        root = ref.rsplit("/", 1)[1]
        starter = author if ref == own else batch[root][1] if root in batch else self._started_by(ref)
        if starter in (None, author):  # helping in someone else's conversation doesn't make their next question part of it
            recent[author] = [ref, at]
        state["recent"] = recent
        return ref

    def _case_of(self, message_id: str, ref: str) -> str | None:
        """The conversation of a message that is on a case already."""
        with self.conn.ctx.db.session() as s:
            mine = select(Case.thread_ref).where(Case.org_id == self.conn.ctx.config.organization_id, Case.source == self.conn.name)
            return s.scalars(mine.where(Case.thread_ref == ref).limit(1)).first() or s.scalars(
                mine.join(Message, Message.case_id == Case.id).where(Message.direction == "inbound", Message.external_id == message_id)
                .limit(1)).first()

    def _started_by(self, ref: str) -> str | None:
        with self.conn.ctx.db.session() as s:
            meta = s.scalars(select(Case.meta).where(Case.org_id == self.conn.ctx.config.organization_id, Case.source == self.conn.name,
                                                     Case.thread_ref == ref).order_by(Case.created_at.desc()).limit(1)).first()
        return (meta or {}).get("discord_author")

    def _take(self, m: dict[str, Any], ref: str, w: Any, title: str, found: list[tuple[int, InboundEvent]],
              batch: dict[str, tuple[str, str]]) -> None:
        """Turn one message into an event, unless nobody outside the team wrote it."""
        if not self._from_a_person(m) or self._from_the_team(m) or not (text := said(m)):
            return
        author, mid, root = m.get("author") or {}, str(m["id"]), ref.rsplit("/", 1)[1]
        started = (batch[root][1] if root in batch else self._started_by(ref)) or str(author.get("id"))
        batch.setdefault(root, (ref, started))
        batch[mid] = (ref, started)
        subject = title or text.splitlines()[0]
        quoted = m.get("referenced_message") or {}
        if m.get("type") == REPLY and mid == root and (before := said(quoted)):
            text = f"(replying to {name_of(quoted.get('author') or {})}: {before[:200]})\n{text}"
        if started != str(author.get("id")):
            text = f"{name_of(author)} wrote:\n{text}"
        found.append((int(mid), InboundEvent(
            event_type="case.message.received", source=self.conn.name, idempotency_key=f"msg:{ref.split('/')[1]}:{mid}",
            payload={"thread_ref": ref, "subject": subject[:80], "body": text, "external_message_id": mid, "at": m.get("timestamp"),
                     "customer": {"name": name_of(author), "external_id": str(author.get("id"))}, "product": w.product or None,
                     "case_meta": {"discord_author": started}})))
