"""The connection that brings Athena button clicks from Discord.

Discord sends clicks either to a public address or down a connection the bot opens. Athena opens the connection: nothing
new faces the internet, and Discord has already checked who clicked. It asks for no events at all (`intents: 0`), so
only clicks come through here; messages are read by discord_intake.py.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit

from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import ConnectionClosed

from .discord_api import Api, DiscordError, RateLimited, TokenRefused, clean_token

log = logging.getLogger("athena.discord")
# The library's own logger prints every frame at debug level, and the first one carries the bot token.
_quiet = logging.getLogger("athena.discord.socket")
_quiet.setLevel(logging.INFO)

DISPATCH, HEARTBEAT, IDENTIFY, RESUME, RECONNECT, INVALID, HELLO, ACK = 0, 1, 2, 6, 7, 9, 10, 11
FATAL = {
    4004: "Discord refused the bot token: paste a new one on the Discord page",
    4010: "Discord refused the connection (invalid shard)",
    4011: "this bot is in too many servers for one connection",
    4012: "Discord no longer supports this version of its API: update Athena",
    4013: "Discord refused the connection (invalid intents)",
    4014: "Discord refused the connection (an intent that isn't allowed)",
}
START_OVER = (1000, 1001, 4003, 4007, 4009)  # closed for good: the old session can't be continued
FIRST_PAUSE, LONGEST_PAUSE = 1.0, 120.0
HELLO_WAIT = 30.0  # seconds a new connection has to get going before Athena hangs up and tries again
STEADY = 60.0  # seconds a connection has to last before the next pause starts small again


class Gateway:
    """Keeps one connection open. `on_click` gets each interaction; `state` and `problem` are for the Test button."""

    def __init__(self, api: Api, token: Callable[[], Any], on_click: Callable[[dict[str, Any]], None],
                 connect: Callable[..., Any] = ws_connect, sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
                 jitter: Callable[[], float] = random.random):
        self.api, self.token, self.on_click = api, token, on_click
        self._connect, self._sleep, self._jitter = connect, sleep, jitter
        self.state = "stopped"  # connecting | connected | stopped
        self.problem = ""
        self._session: str | None = None
        self._resume_url: str | None = None
        self._seq: int | None = None
        self._acked = True

    async def run(self) -> None:
        """Connect, and connect again whenever it drops, until the task is cancelled or Discord says never."""
        pause = FIRST_PAUSE
        self.problem = ""
        try:
            while True:
                self.state, started = "connecting", asyncio.get_running_loop().time()
                at_least = 0.0  # the wait Discord asked for, which chance never shortens
                try:
                    code = await self._once()
                    if code in FATAL:
                        self.problem = FATAL[code]
                        log.error("discord clicks stopped: %s", self.problem)
                        return
                    if code in START_OVER or self.state != "connected":  # a session that didn't come back won't next time
                        self._forget()
                    self.problem = f"the connection closed ({code or 'no code'})"
                except TokenRefused as e:
                    self.problem = str(e)
                    log.error("discord clicks stopped: %s", self.problem)
                    return
                except RateLimited as e:
                    self.problem, at_least = str(e), e.retry_after
                except DiscordError as e:
                    self.problem = str(e)
                except Exception as e:  # noqa: BLE001 - the network, or an answer that makes no sense: try again. Its text stays out
                    self.problem = f"could not connect ({type(e).__name__})"
                    self._forget()
                self.state = "connecting"
                if asyncio.get_running_loop().time() - started >= STEADY:
                    pause = FIRST_PAUSE
                wait = max(at_least, pause * (0.5 + self._jitter() / 2))
                log.info("discord clicks: %s; connecting again in %.0f s", self.problem, wait)
                await self._sleep(wait)
                pause = min(pause * 2, LONGEST_PAUSE)
        finally:
            self.state = "stopped"

    def _forget(self) -> None:
        self._session = self._resume_url = self._seq = None

    async def _address(self) -> str:
        if self._session and self._resume_url:
            return self._resume_url
        self._forget()
        data = await self.api.call("GET", "/gateway/bot")
        limit = data.get("session_start_limit") or {}
        if limit.get("remaining") == 0:  # Discord resets the token of a bot that signs in too often
            raise RateLimited(float(limit.get("reset_after") or 60000) / 1000)
        return self._discords(str(data.get("url") or ""))

    @staticmethod
    def _discords(url: str) -> str:
        """The bot token goes down this connection, so it only ever opens to Discord."""
        parts = urlsplit(url)
        host = parts.hostname or ""
        if parts.scheme != "wss" or not (host == "discord.gg" or host.endswith(".discord.gg")):
            raise DiscordError("Discord gave an address that isn't its own")
        return f"wss://{parts.netloc}/?v=10&encoding=json"

    async def _once(self) -> int | None:
        """One connection from hello to close. Returns the close code."""
        url = await self._address()
        async with self._connect(url, max_size=2**22, ping_interval=None, logger=_quiet) as ws:
            beat: asyncio.Task[Any] | None = None
            late = asyncio.ensure_future(self._hang_up(ws))
            try:
                async for raw in ws:
                    msg = json.loads(raw)
                    op, data = msg.get("op"), msg.get("d")
                    if msg.get("s") is not None:
                        self._seq = msg["s"]
                    if op == HELLO:
                        if beat is None:
                            self._acked = True
                            beat = asyncio.ensure_future(self._beat(ws, float(data["heartbeat_interval"]) / 1000))
                        await self._sign_in(ws)
                    elif op == HEARTBEAT:
                        await ws.send(json.dumps({"op": HEARTBEAT, "d": self._seq}))
                    elif op == ACK:
                        self._acked = True
                    elif op == RECONNECT:
                        await ws.close(4000)  # not 1000: that would end the session it is about to continue
                    elif op == INVALID:
                        if data is not True:
                            self._forget()
                            await self._sleep(1 + 4 * self._jitter())
                        await ws.close(4000)
                    elif op == DISPATCH:
                        self._event(msg.get("t"), data or {})
                        if self.state == "connected":
                            late.cancel()
            except ConnectionClosed:
                pass
            finally:
                running = [t for t in (late, beat) if t is not None]
                for t in running:
                    t.cancel()
                await asyncio.gather(*running, return_exceptions=True)
            return getattr(ws, "close_code", None)

    async def _sign_in(self, ws: Any) -> None:
        token = clean_token(self.token())
        if self._session:
            await ws.send(json.dumps({"op": RESUME, "d": {"token": token, "session_id": self._session, "seq": self._seq}}))
            return
        await ws.send(json.dumps({"op": IDENTIFY, "d": {"token": token, "intents": 0, "properties": {
            "os": "linux", "browser": "athena", "device": "athena"}}}))

    async def _hang_up(self, ws: Any) -> None:
        """A line that opened and then said nothing would be waited on for ever."""
        await self._sleep(HELLO_WAIT)
        await ws.close(4000)

    async def _beat(self, ws: Any, every: float) -> None:
        """Say "still here" as often as Discord asked. No answer to the last one means the line is dead: hang up."""
        await self._sleep(every * self._jitter())
        while True:
            if not self._acked:
                await ws.close(4000)
                return
            self._acked = False
            await ws.send(json.dumps({"op": HEARTBEAT, "d": self._seq}))
            await self._sleep(every)

    def _event(self, name: Any, data: dict[str, Any]) -> None:
        if name == "READY":
            self._session = data.get("session_id")
            try:
                self._resume_url = self._discords(str(data.get("resume_gateway_url") or ""))
            except DiscordError:
                self._resume_url = None
            self.state, self.problem = "connected", ""
        elif name == "RESUMED":
            self.state, self.problem = "connected", ""
        elif name == "INTERACTION_CREATE":
            self.on_click(data)
