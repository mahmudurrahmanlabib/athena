"""Settings → Connections → Discord: the bot (reads chosen channels, approvals, replies) or a notice-only webhook.

connections.py owns the hub and lends its helpers (`kit`), so both save, test and report the same way. The channel
picker asks Discord what the bot can see; ids can still be typed, for a single thread or while Discord is out of reach.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, Response

from ..accounts import AccountError
from ..connectors.discord import Discord, Watched, watched_channels
from ..connectors.discord_api import PERMISSION_NAMES, DiscordError, clean_token, snowflake
from ..identity import Principal
from ..redact import forget_known

if TYPE_CHECKING:
    from ..runtime import Athena

log = logging.getLogger("athena.discord")

HERE = "/settings/connections/discord"
HOOKS = f"{HERE}?mode=webhook"
BOT_NAME = "discord-bot"
MAX_CHANNELS = 50  # each one is asked for on every poll


async def channels_to_pick(conn: Any) -> tuple[list[dict[str, Any]], str | None]:
    """(what the bot can be pointed at, why not)."""
    from ..connectors.discord_check import pick_list

    if not isinstance(conn, Discord):
        return [], None
    try:
        return await asyncio.wait_for(pick_list(conn), timeout=10), None
    except DiscordError as e:
        return [], forget_known(str(e))[:200]
    except Exception as e:  # too slow, or an answer that makes no sense: the page still opens
        log.warning("%s: could not list channels: %s", conn.name, type(e).__name__)
        return [], "Discord didn't answer in time"


def settings_from(data: dict[str, Any], known: set[str], *, creating: bool) -> dict[str, Any]:
    """The bot's settings from the posted form. ValueError says what to fix. Ids stay text: they are too long for a number."""
    out: dict[str, Any] = {}
    if token := str(data.get("bot_token") or "").strip():
        try:
            out["bot_token"] = clean_token(token)
        except DiscordError:
            raise ValueError("That isn't a bot token. In the Discord developer portal open Bot, press Reset Token and copy it.") from None
    elif creating:
        raise ValueError("Paste the bot token from the Discord developer portal.")
    if data.get("channels_shown") != "1":
        return out  # the first save: only the token, so Athena can ask Discord which channels there are
    ticked = data.get("watch") or []
    ids = [ticked] if isinstance(ticked, str) else list(ticked)
    for item in re.split(r"[\s,]+", str(data.get("more_channels") or "").strip()):
        # A link to a channel or thread ends in its id: https://discord.com/channels/<server>/<channel>
        if item and not snowflake(item.rstrip("/").rsplit("/", 1)[-1]):
            raise ValueError(f"“{item[:60]}” isn't a Discord channel. Paste its link or its id, a number of 17 to 20 digits.")
        if item:
            ids.append(item.rstrip("/").rsplit("/", 1)[-1])
    rows: dict[str, dict[str, str]] = {}
    for raw in ids:
        if cid := snowflake(raw):
            product = str(data.get(f"product_{cid}") or data.get("more_product") or "").strip()
            if product and product not in known:
                raise ValueError("Choose a product from the list.")
            rows.setdefault(cid, {"id": cid, "name": str(data.get(f"name_{cid}") or "").strip()[:100], "product": product})
    if len(rows) > MAX_CHANNELS:
        raise ValueError(f"Choose at most {MAX_CHANNELS} channels.")
    out["channels"] = list(rows.values())
    for key, label in (("channel", "team channel"), ("alert_channel", "alerts channel")):
        value = str(data.get(key) or "").strip()
        if value and not snowflake(value):
            raise ValueError(f"The {label} is a Discord channel id, a number of 17 to 20 digits.")
        if value in rows:
            raise ValueError(f"The {label} can't also be one Athena reads: customers would see drafts and approvals there.")
        out[key] = value
    return out


def install(app: FastAPI, athena: Athena, manager: Callable[..., Principal], kit: SimpleNamespace) -> None:
    accounts = athena.accounts
    assert accounts is not None  # connections.py checked

    def bots_and_hooks() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        rows = kit.inventory()
        return kit.of_types(("discord",), rows), [r for r in kit.of_types(("chat_webhook",), rows) if "discord" in r["kinds"]]

    def channel_rows(saved: list[Watched], found: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Every channel to tick: what Discord listed, then chosen ones it didn't (a thread, or a channel now hidden)."""
        chosen = {w.id: w for w in saved}
        rows = [{**c, "listed": True, "on": c["id"] in chosen, "product": chosen[c["id"]].product if c["id"] in chosen else ""} for c in found]
        seen = {c["id"] for c in found}
        return rows + [{"id": w.id, "name": w.name or w.id, "kind": "", "server": "", "team": False, "visible": True, "public": False, "needs": [],
                        "listed": False, "on": True, "product": w.product} for w in saved if w.id not in seen]

    @app.get(HERE, response_class=HTMLResponse, include_in_schema=False)
    async def discord_page(request: Request, mode: str = "", p: Principal = Depends(manager)) -> HTMLResponse:
        bots, hooks = bots_and_hooks()
        mode = mode if mode in ("bot", "webhook") else ("webhook" if hooks and not bots else "bot")
        current, name, read_only = kit.editable(bots if mode == "bot" else hooks, BOT_NAME if mode == "bot" else "discord")
        ctx: dict[str, Any] = {}
        if mode == "bot":
            live = athena.connectors.get(name)
            found, error = await channels_to_pick(live) if current else ([], None)
            settings = (current or {}).get("settings") or {}
            ctx = {"channels": channel_rows(watched_channels(settings.get("channels")), found), "team_channels": [c for c in found if c["team"]],
                   "servers": sorted({c["server"] for c in found}), "channel_error": error, "live": isinstance(live, Discord),
                   "invite": (((current or {}).get("test") or {}).get("details") or {}).get("invite"),
                   "users": accounts.list(include_disabled=False), "products": kit.products(),
                   "permissions": list(PERMISSION_NAMES.values())}
        return kit.kind_page(request, p, "connections_discord.html", "discord", mode=mode, conn=current, cname=name, read_only=read_only,
                             feature_on=athena.config.feature("discord_bot"), **ctx)

    @app.post(HERE, include_in_schema=False)
    async def discord_save(request: Request, p: Principal = Depends(manager)) -> Response:
        data = await kit.form_of(request, p)
        bots, hooks = bots_and_hooks()
        if data.get("mode") != "bot":
            current, name, _ = kit.editable(hooks, "discord")
            url = str(data.get("set_url") or "").strip()
            if url and not url.startswith("https://"):
                return kit.back(HOOKS, error="The webhook URL starts with https://")
            if not url and current is None:
                return kit.back(HOOKS, error="Webhook URL is required")
            problem = await kit.save("chat_webhook", name, {"style": "discord", **({"url": url} if url else {})}, p.id)
            if problem:
                return kit.back(HOOKS, error=problem)
            await kit.test(name)
            return kit.back(HOOKS, done="saved")
        current, name, _ = kit.editable(bots, BOT_NAME)
        try:
            settings = settings_from(data, {x.slug for x in kit.products()}, creating=current is None)
        except ValueError as e:
            return kit.back(f"{HERE}?mode=bot", error=str(e))
        remove = [k for k in ("channel", "alert_channel") if settings.get(k) == ""]
        settings = {k: v for k, v in settings.items() if k not in remove}
        problem = await kit.save("discord", name, settings, p.id, remove=remove if current else None)
        if problem:
            return kit.back(f"{HERE}?mode=bot", error=problem)
        await kit.test(name)
        return kit.back(f"{HERE}?mode=bot", done="saved", anchor="#channels" if current is None else "#test")

    @app.post(f"{HERE}/people", include_in_schema=False)
    async def discord_people(request: Request, p: Principal = Depends(manager)) -> Response:
        """Each person's Discord user id. accounts.update refuses what this person may not change: a Lead, an Admin's."""
        data = await kit.form_of(request, p)
        for u in accounts.list(include_disabled=False):
            key = f"discord_{u.id}"
            if key not in data or str(data[key] or "").strip() == (u.discord_user_id or ""):
                continue
            try:
                accounts.update(u.id, by=p.id, discord_user_id=str(data[key] or "").strip() or None)
            except AccountError as e:
                return kit.back(f"{HERE}?mode=bot", error=f"{u.name or u.email or u.id}: {e}", anchor="#people")
        return kit.back(f"{HERE}?mode=bot", done="saved", anchor="#people")
