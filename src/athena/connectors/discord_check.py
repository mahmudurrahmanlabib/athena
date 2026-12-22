"""The Test button and the channel picker of the Discord page: what the bot can see, and what to fix when it can't."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from . import discord_api as dc
from .discord_api import DiscordError, RateLimited, TokenRefused, missing, permissions_in, snowflake
from .discord_intake import CONTENT_OFF

if TYPE_CHECKING:
    from .discord import Discord

KINDS = {dc.TEXT: "channel", dc.ANNOUNCEMENT: "announcements", dc.FORUM: "forum", dc.MEDIA: "media"}
MAX_SERVERS = 10  # a support bot is in one or two; the page must not hang on a bot that is in hundreds


class Server:
    """One Discord server as the bot sees it: its channels, and what the bot and everyone may do in each."""

    def __init__(self, guild: str, me: str, my_roles: list[str], roles: list[dict[str, Any]], channels: list[dict[str, Any]]):
        self.id, self.me, self.my_roles, self.roles = guild, me, my_roles, roles
        self.channels = {str(c.get("id")): c for c in channels}

    @classmethod
    async def load(cls, conn: Discord, guild: str, me: str) -> Server:
        async def get(path: str) -> Any:
            return await conn.api.call("GET", f"/guilds/{guild}{path}", again=True)

        channels, roles, member = await asyncio.gather(get("/channels"), get("/roles"), get(f"/members/{me}"))
        return cls(guild, me, [str(r) for r in member.get("roles") or []], roles, channels)

    def mine(self, channel: dict[str, Any]) -> int:
        return permissions_in(self.id, self.me, self.my_roles, self.roles, channel)

    def public(self, channel: dict[str, Any]) -> bool:
        """Every member of the server can read it."""
        return bool(permissions_in(self.id, "", [], self.roles, channel) & dc.VIEW_CHANNEL)


async def pick_list(conn: Discord) -> list[dict[str, Any]]:
    """The channels to choose from, server by server, each with what the bot still needs there."""
    me = str((await conn.api.call("GET", "/users/@me", again=True)).get("id"))
    guilds = (await conn.api.call("GET", "/users/@me/guilds", again=True))[:MAX_SERVERS]
    out = []
    for g in guilds:
        server = await Server.load(conn, str(g.get("id")), me)
        for c in sorted(server.channels.values(), key=lambda c: (c.get("position") or 0, str(c.get("name")))):
            if c.get("type") not in KINDS:
                continue
            have = server.mine(c)
            out.append({"id": str(c["id"]), "name": str(c.get("name") or c["id"]), "kind": KINDS[c["type"]], "server": str(g.get("name") or ""),
                        "team": c["type"] == dc.TEXT, "visible": bool(have & dc.VIEW_CHANNEL), "public": server.public(c),
                        "needs": missing(have, dc.reading_permissions(c["type"]))})
    return out


async def check(conn: Discord, send: bool) -> tuple[bool, str, dict[str, Any]]:
    """(works, what to say, details). Everything wrong is named at once, each with what to do about it."""
    api = conn.api
    app = await api.call("GET", "/applications/@me", again=True)
    me = await api.call("GET", "/users/@me")
    bot, my_id, app_id = str(me.get("username") or "the bot"), str(me.get("id")), str(app.get("id") or "")
    details: dict[str, Any] = {"bot": bot, "app_id": app_id, "invite": dc.invite_url(app_id)}
    guilds = await api.call("GET", "/users/@me/guilds")
    if not guilds:
        return False, f"signed in as {bot}, but the bot isn't in a server yet: open the invite link on the Discord page and add it", details
    wrong: list[str] = []
    notes: list[str] = []
    if conn.watched and not int(app.get("flags") or 0) & dc.MESSAGE_CONTENT:
        wrong.append(CONTENT_OFF)
    if app.get("interactions_endpoint_url") and conn.listens:
        wrong.append("Discord sends the buttons' clicks to a web address instead of to Athena: empty Interactions Endpoint URL under "
                     "General Information in the Discord developer portal")
    servers: dict[str, Server] = {}

    async def look(channel: str, label: str, wanted: tuple[int, ...] | None, kinds: tuple[int, ...], choose: str) -> tuple[Server, dict[str, Any]] | None:
        try:
            info = await conn.channel_info(channel, fresh=True)
            guild = info["guild"]
            if info["type"] not in kinds:
                wrong.append(f"{label} is the wrong kind of channel: choose {choose}")
                return None
            if guild not in servers:
                servers[guild] = await Server.load(conn, guild, my_id)
        except (RateLimited, TokenRefused):
            raise
        except DiscordError as e:
            wrong.append(f"{label}: {e}")
            return None
        server = servers[guild]
        holder = server.channels.get(info["parent"] if info["type"] in dc.THREADS else channel)
        if holder is None:
            wrong.append(f"{label}: the bot can't see it. Give the bot's role View Channels there")
            return None
        if needs := missing(server.mine(holder), wanted or dc.reading_permissions(info["type"])):
            wrong.append(f"{label}: allow the bot's role {', '.join(needs)} there (Edit Channel, Permissions)")
        return server, holder

    for w in conn.watched:
        await look(w.id, w.name or f"channel {w.id}", None, (*dc.READABLE, *dc.THREADS), "a text, announcement or forum channel, or a thread")
    for key, label in (("channel", "the team channel"), ("alert_channel", "the alerts channel")):
        channel = snowflake(conn.setting(key))
        if conn.setting(key) and not channel:
            wrong.append(f"{label} isn't a Discord channel id, a number of 17 to 20 digits")
        if not channel or (key == "alert_channel" and channel == conn.channel):
            continue
        found = await look(channel, label, dc.TEAM_PERMISSIONS, (dc.TEXT,), "an ordinary text channel")
        if found is None:
            continue
        try:
            await conn._for_the_team(channel)
        except (RateLimited, TokenRefused):
            raise
        except DiscordError as e:
            wrong.append(f"{label}: {e}")
        if found[0].public(found[1]):
            notes.append(f"everyone in the server can read {label}, and it shows what customers wrote: make it private")
    if conn.listens:
        conn.listen()  # the saved token works now, whatever Discord said to it before
        for _ in range(20):
            if conn.gateway.state != "connecting":  # an earlier problem stays shown while it connects again
                break
            await asyncio.sleep(0.25)
        if conn.gateway.state != "connected":
            wrong.append("the connection that brings button clicks isn't open" + (f": {conn.gateway.problem}" if conn.gateway.problem else
                         " yet: test again in a minute"))
    if not conn.watched and not conn.channel:
        notes.append("nothing is chosen yet: pick the channels Athena reads and your team's channel")
    details["problems"], details["notes"] = wrong, notes
    if wrong:
        return False, f"signed in as {bot}. To fix: " + "; ".join(wrong), details
    if send and conn.channel:
        await conn.post(conn.channel, "Athena connection test: approvals and alerts come here.")
    did = [f"reads {len(conn.watched)} channel{'s' if len(conn.watched) != 1 else ''}"] if conn.watched else []
    did += ["team channel ready"] if conn.channel else []
    return True, f"signed in as {bot}" + "".join(f"; {x}" for x in (*did, *notes)), details
