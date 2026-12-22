"""Discord's REST API as the Discord connector uses it: one client that waits when Discord says wait, and errors that
say how to fix them.

The bot token only ever goes to Discord's own address, which is fixed here and never a setting: nobody who may edit a
connector can send the stored token somewhere else. No error here carries the token or an address with a secret in it.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable
from typing import Any

import httpx

API = "https://discord.com/api/v10"
SITE = "https://discord.com"
USER_AGENT = "DiscordBot (https://github.com/mahmudurrahmanlabib/athena, 1.0)"

log = logging.getLogger("athena.discord")

# Channel types
TEXT, ANNOUNCEMENT, FORUM, MEDIA = 0, 5, 15, 16
THREADS = (10, 11, 12)  # announcement, public and private threads
PRIVATE_THREAD = 12
POST_ONLY = (FORUM, MEDIA)  # no messages of their own: every post is a thread
READABLE = (TEXT, ANNOUNCEMENT, FORUM, MEDIA)

# Permissions (bits of the invite link's number and of a channel's overwrites)
ADMINISTRATOR = 1 << 3
VIEW_CHANNEL = 1 << 10
SEND_MESSAGES = 1 << 11
EMBED_LINKS = 1 << 14
READ_MESSAGE_HISTORY = 1 << 16
CREATE_PUBLIC_THREADS = 1 << 35
SEND_MESSAGES_IN_THREADS = 1 << 38
PERMISSION_NAMES = {VIEW_CHANNEL: "View Channels", SEND_MESSAGES: "Send Messages", EMBED_LINKS: "Embed Links",
                    READ_MESSAGE_HISTORY: "Read Message History", CREATE_PUBLIC_THREADS: "Create Public Threads",
                    SEND_MESSAGES_IN_THREADS: "Send Messages in Threads"}
INVITE_PERMISSIONS = sum(PERMISSION_NAMES)
READ_PERMISSIONS = (VIEW_CHANNEL, READ_MESSAGE_HISTORY)
TEAM_PERMISSIONS = (VIEW_CHANNEL, SEND_MESSAGES, EMBED_LINKS, READ_MESSAGE_HISTORY, CREATE_PUBLIC_THREADS, SEND_MESSAGES_IN_THREADS)

# The application flags that say the Message Content Intent is on (the second one: an app in fewer than 100 servers)
MESSAGE_CONTENT = (1 << 18) | (1 << 19)

# Error codes
UNKNOWN_CHANNEL, UNKNOWN_MESSAGE = 10003, 10008
THREAD_EXISTS = 160004
FIXES = {
    10003: "that channel or thread doesn't exist any more, or the bot can't see it",
    10008: "that message was deleted",
    50001: "the bot can't see that channel: give its role View Channels there",
    50013: "the bot's role is missing a permission in that channel; press Test on the Discord page to see which",
    50083: "that thread is archived",
    160005: "that thread is locked",
    200000: "the server's AutoMod blocked the message",
    200001: "the server's AutoMod blocked the message",
}

POLL_WAIT = 5.0  # seconds a poll sits out a rate limit before leaving the rest to the next poll
SEND_WAIT = 10.0  # seconds a reply or a team post waits
TRIES = 3
_TOKEN = re.compile(r"[\w.-]+")
_ID = re.compile(r"[0-9]{17,20}")


class DiscordError(Exception):
    """Discord said no. `code` is Discord's own error number (0 when it gave none)."""

    def __init__(self, message: str, *, status: int = 0, code: int = 0):
        super().__init__(message)
        self.status, self.code = status, code


class TokenRefused(DiscordError):
    """Discord doesn't accept the bot token. Nothing more is asked until it changes: refused calls get an address banned."""


class RateLimited(DiscordError):
    """Discord asked for a longer pause than this call may take. Nothing was done."""

    def __init__(self, retry_after: float):
        super().__init__(f"Discord asked Athena to slow down; try again in {max(1, round(retry_after))} seconds", status=429)
        self.retry_after = retry_after


class Unclear(DiscordError):
    """No clear answer came back, so the call may or may not have worked."""


def clean_token(value: Any) -> str:
    """The bot token as Discord wants it. Pasted spaces and a leading "Bot " go; anything else odd is refused here, without
    quoting it, because an HTTP library's own complaint about a bad header repeats the header."""
    token = str(value or "").strip()
    if token[:4].lower() == "bot ":
        token = token[4:].strip()
    if not token:
        raise TokenRefused("there is no bot token: copy it from Bot, Reset Token in the Discord developer portal", status=401)
    if not _TOKEN.fullmatch(token) or not token.isascii():
        raise TokenRefused("the saved bot token has characters a token never has: copy it again from the Discord developer portal",
                           status=401)
    return token


def snowflake(value: Any) -> str:
    """A Discord id as text, or "" when it isn't one. Always text: JavaScript and YAML both round numbers this long."""
    text = str(value if value is not None else "").strip()
    return text if _ID.fullmatch(text) else ""


def at_time(seconds: float) -> int:
    """The smallest id something made at this moment can have (ids carry their time)."""
    return max(0, int(seconds * 1000) - 1420070400000) << 22


class Api:
    """`http` gives the HTTP client, `token` the saved token: both are asked for on every call."""

    def __init__(self, http: Callable[[], httpx.AsyncClient], token: Callable[[], Any]):
        self._http, self._token = http, token
        self._paused: dict[str, float] = {}  # route (or "" for everything) -> when it may be used again
        self.refused = False

    @staticmethod
    def _route(method: str, path: str) -> str:
        """Limits are kept per route and per channel or server: every id after the first is the same route."""
        head, _, tail = path.lstrip("/").partition("/")
        first, _, rest = tail.partition("/")
        return f"{method} {head}/{first}/" + re.sub(r"\d{15,}", ":id", rest)

    async def _sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)

    async def _wait(self, route: str, patience: float) -> float:
        """Sit out what Discord asked for, or raise when it is longer than this call may take."""
        while True:
            clock = time.monotonic()
            self._paused = {k: t for k, t in self._paused.items() if t > clock}
            waited = {k: self._paused[k] for k in (route, "") if k in self._paused}
            if not waited:
                return patience
            due = max(waited.values()) - clock
            if due > patience:
                raise RateLimited(due)
            await self._sleep(due)
            patience -= due
            for k, t in waited.items():  # only what was sat out: another call may have been told to wait longer meanwhile
                if self._paused.get(k) == t:
                    del self._paused[k]

    def _pause(self, route: str, seconds: float) -> None:
        self._paused[route] = max(self._paused.get(route, 0.0), time.monotonic() + seconds)

    async def call(self, method: str, path: str, *, json: Any = None, params: dict[str, Any] | None = None, auth: bool = True,
                   wait: float = SEND_WAIT, again: bool = False) -> Any:
        """One API call. `auth=False` for calls a click's own token allows. `again`: ask even after the token was refused."""
        headers = {"User-Agent": USER_AGENT}
        if auth:
            if self.refused and not again:
                raise TokenRefused("Discord refused the bot token: paste a new one on the Discord page", status=401)
            headers["Authorization"] = f"Bot {clean_token(self._token())}"
        route = self._route(method, path)
        for attempt in range(TRIES):
            wait = await self._wait(route, wait)
            try:
                r = await self._http().request(method, API + path, json=json, params=params, headers=headers, follow_redirects=False)
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.UnsupportedProtocol) as e:
                raise DiscordError(f"could not reach Discord ({type(e).__name__})") from None
            except httpx.HTTPError as e:
                raise Unclear(f"Discord didn't answer ({type(e).__name__})") from None
            pause = self._limits(route, r)
            if r.status_code == 429:
                if attempt + 1 < TRIES:
                    continue  # the pause it asked for is waited out, or raised, at the top
                raise RateLimited(pause)
            return self._read(r, auth)
        raise RateLimited(1.0)  # pragma: no cover - the loop returns or raises

    def _limits(self, route: str, r: httpx.Response) -> float:
        """Remember what the answer says about when this route may be used again."""
        def number(value: Any) -> float:
            try:
                return max(0.0, float(value))
            except (TypeError, ValueError):
                return 0.0

        if r.status_code == 429:
            try:
                body = r.json()
            except ValueError:
                body = {}
            body = body if isinstance(body, dict) else {}
            pause = max(number(body.get("retry_after")), number(r.headers.get("Retry-After")), 0.5)
            everything = bool(body.get("global")) or "X-RateLimit-Global" in r.headers
            self._pause("" if everything else route, pause)
            return pause
        if r.headers.get("X-RateLimit-Remaining") == "0":
            self._pause(route, number(r.headers.get("X-RateLimit-Reset-After")))
        return 0.0

    def _read(self, r: httpx.Response, auth: bool) -> Any:
        if r.status_code >= 500:
            raise Unclear(f"Discord had a problem of its own (HTTP {r.status_code})", status=r.status_code)
        try:
            body = r.json() if r.content else {}
        except ValueError:
            if r.is_success:
                raise Unclear("Discord's answer made no sense", status=r.status_code) from None
            body = {}
        if r.is_success:
            if auth:
                self.refused = False
            return body
        if r.status_code == 401 and auth:
            self.refused = True
            raise TokenRefused("Discord refused the bot token: paste a new one on the Discord page", status=401)
        body = body if isinstance(body, dict) else {}
        code = body.get("code") if isinstance(body.get("code"), int) else 0
        said = str(body.get("message") or f"HTTP {r.status_code}")[:200]
        fix = FIXES.get(code)
        raise DiscordError(f"Discord said: {said}" + (f" ({fix})" if fix else ""), status=r.status_code, code=code)


def permissions_in(guild_id: str, me: str, my_roles: list[str], roles: list[dict[str, Any]], channel: dict[str, Any]) -> int:
    """What the bot may do in a channel, worked out as Discord documents it. A thread has its parent channel's."""
    granted = {str(r.get("id")): int(r.get("permissions") or 0) for r in roles}
    allowed = granted.get(guild_id, 0)
    for role in my_roles:
        allowed |= granted.get(str(role), 0)
    if allowed & ADMINISTRATOR:
        return ~0
    overwrites = {str(o.get("id")): (int(o.get("allow") or 0), int(o.get("deny") or 0)) for o in channel.get("permission_overwrites") or []}
    allow, deny = overwrites.get(guild_id, (0, 0))
    allowed = allowed & ~deny | allow
    allow = deny = 0
    for role in my_roles:
        a, d = overwrites.get(str(role), (0, 0))
        allow, deny = allow | a, deny | d
    allowed = allowed & ~deny | allow
    allow, deny = overwrites.get(me, (0, 0))
    allowed = allowed & ~deny | allow
    return allowed if allowed & VIEW_CHANNEL else 0


def reading_permissions(kind: Any) -> tuple[int, ...]:
    """What the bot needs in a channel it reads and answers in. Only an ordinary channel needs a thread opened: a forum
    post or a chosen thread is one already."""
    opens = (CREATE_PUBLIC_THREADS,) if kind in (TEXT, ANNOUNCEMENT) else ()
    return (*READ_PERMISSIONS, *opens, SEND_MESSAGES_IN_THREADS)


def missing(have: int, wanted: tuple[int, ...]) -> list[str]:
    return [PERMISSION_NAMES[p] for p in wanted if not have & p]


def invite_url(app_id: str) -> str:
    return f"{SITE}/oauth2/authorize?client_id={app_id}&scope=bot&permissions={INVITE_PERMISSIONS}"


def size(text: str) -> int:
    """Length as Discord counts it: an emoji is two."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def clip(text: str, limit: int) -> str:
    """At most `limit` characters by Discord's count, never half an emoji."""
    if size(text) <= limit:
        return text
    cut = text.encode("utf-16-le", "surrogatepass")[:(limit - 1) * 2].decode("utf-16-le", "ignore")
    return cut + "…"


def split_message(text: str, limit: int = 1900) -> list[str]:
    """A long message as several, cut at a blank line, a line end or a space. A code block cut in two is closed and
    opened again, so each part reads right on its own."""
    parts: list[str] = []
    rest, reopen = text.strip(), ""
    while rest:
        room = limit - size(reopen) - 4  # 4: the closing fence
        if size(rest) <= room:
            parts.append(reopen + rest)
            break
        window = rest.encode("utf-16-le", "surrogatepass")[:room * 2].decode("utf-16-le", "ignore")
        cut = next((i for sep in ("\n\n", "\n", " ") if (i := window.rfind(sep)) >= len(window) // 3), len(window))
        head, rest = rest[:cut], rest[cut:].lstrip("\n" if rest[cut:cut + 1] == "\n" else " ")
        whole = reopen + head
        fences = re.findall(r"^[ \t]*```([\w+-]*)[^\n`]*$", whole, re.MULTILINE)
        inside = len(fences) % 2 == 1
        parts.append(whole.rstrip() + ("\n```" if inside else ""))
        reopen = f"```{fences[-1][:20]}\n" if inside else ""
    return parts
