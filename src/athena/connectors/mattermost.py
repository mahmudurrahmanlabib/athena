"""Mattermost bot (type: mattermost): the same team chat behaviour as Slack (chat_bot.py) over Mattermost's transport.

- Posts, threads (`root_id`), edits and ephemeral messages through REST API v4, as a bot account.
- Mentions and DMs arrive over the WebSocket API (`posted` events), which also covers DMs, where outgoing webhooks
  don't fire.
- `/athena` is a custom slash command, and buttons and forms are interactive message actions and dialogs.
  Both call POST /webhooks/<name>. Slash requests carry the command's token. Buttons and dialogs carry
  `action_token`, which Athena puts in each integration's context and checks on every call.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import re
from collections import deque
from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qs

from .base import WebhookReply, register
from .chat_bot import TICKET_TOO_LONG, Button, ChatBot, ChatMessage, Field, Posted, Row, approval_key

log = logging.getLogger("athena.mattermost")

APPROVE, REJECT = "athena_approve", "athena_reject"
REJECT_DIALOG = "athena_reject"


@register
class Mattermost(ChatBot):
    type = "mattermost"
    surface = "mattermost"
    label = "Mattermost"
    feature = "mattermost_bot"

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._seen: deque[str] = deque(maxlen=500)
        self._me: str | None = self.setting("bot_user_id")
        self._listener: asyncio.Task[Any] | None = None

    # ----- REST API v4 ---------------------------------------------------------------------

    @property
    def base(self) -> str:
        return str(self.setting("url", required=True)).rstrip("/")

    @property
    def _auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.setting('bot_token', required=True)}"}

    async def api(self, method: str, path: str, **kwargs: Any) -> Any:
        r = await self.http.request(method, f"{self.base}/api/v4{path}", headers=self._auth, **kwargs)
        r.raise_for_status()
        return r.json() if r.content else {}

    async def me(self) -> str:
        if not self._me:
            self._me = (await self.api("GET", "/users/me"))["id"]
        return self._me

    @property
    def action_url(self) -> str:
        return f"{self.ctx.config.web.public_url.rstrip('/')}/webhooks/{self.name}"

    def _integration(self, action: str, value: str) -> dict[str, Any]:
        return {"url": self.action_url, "context": {"action": action, "value": value, "token": self.setting("action_token", required=True)}}

    # ----- transport -----------------------------------------------------------------------

    def escape(self, text: str) -> str:
        """No @channel/@here/@user pings and no Markdown links from untrusted text."""
        return text.replace("@", "@​").replace("[", "\\[").replace("]", "\\]")

    def plain(self, text: str) -> str:
        """Every Markdown mark escaped. The backslash first: `\\[words](address)` would otherwise come out as a live link. The
        angle brackets become look-alikes, because Mattermost also reads Slack's <address|words>."""
        text = re.sub(r"([\\`*~\[\]|!#]|(?<![A-Za-z0-9])_|_(?![A-Za-z0-9]))", r"\\\1", text.replace("<", "‹").replace(">", "›"))
        return re.sub(r"@(?!\u200b)", "@\u200b", text)

    def _button(self, b: Button) -> dict[str, Any] | None:
        if b.url:
            return None  # Mattermost buttons can't open links: they go in the text instead
        out = {"id": re.sub(r"[^A-Za-z0-9]", "", b.action + b.value)[:60] or "action", "name": b.label,
               "integration": self._integration(b.action, b.value)}
        if b.style:
            out["style"] = b.style
        return out

    def card(self, draft: dict[str, Any], outcome: str | None = None) -> list[dict[str, Any]]:
        summary, body = self.card_text(draft)
        edit = f"\n\n[Edit in console]({draft['console_url']})" if draft.get("console_url") else ""
        body = body[:4000]
        room = max(6998 - len(body) - len(edit), 1)  # the reply and the way to the console have their room first
        shown = summary if len(summary) <= room else summary[:room - 1] + "…"
        text = f"{shown}\n\n{body}{edit}"
        attachment: dict[str, Any] = {"fallback": self.headline(draft), "text": text}
        if found := self.evidence_block(draft, 3000):  # its own field, below the text: long evidence can't cut the reply
            attachment["fields"] = [{"title": found[0], "value": found[1], "short": False}]
        if outcome:
            attachment["text"] += f"\n\n{outcome}"
        else:
            value = approval_key(draft)
            approve = {"id": "approve", "name": draft.get("approve_label") or "Approve", "style": "primary",
                       "integration": self._integration(APPROVE, value)}
            if not self.ticket_fits(shown, draft):  # issue 178: no Approve for a ticket change the card cuts off (not the reply's)
                approve = None
                note = TICKET_TOO_LONG + (f" [Open the draft]({draft['console_url']})" if draft.get("console_url") else "")
                attachment["text"] = f"{note}\n\n{text}"[:7000]
            attachment["actions"] = [a for a in (approve, {"id": "reject", "name": "Reject", "style": "danger",
                                                           "integration": self._integration(REJECT, value)}) if a]
        return [attachment]

    def attachments(self, rows: list[Row]) -> list[dict[str, Any]]:
        out = []
        for row in rows[:20]:
            links = " · ".join(f"[{b.label}]({b.url})" for b in row.buttons if b.url)
            actions = [a for a in (self._button(b) for b in row.buttons) if a]
            item: dict[str, Any] = {"text": " ".join(x for x in (row.text, links) if x)}
            if actions:
                item["actions"] = actions
            out.append(item)
        return out

    def _props(self, draft: dict[str, Any] | None, outcome: str | None, rows: list[Row] | None) -> dict[str, Any]:
        if draft:
            return {"attachments": self.card(draft, outcome)}
        if rows:
            return {"attachments": self.attachments(rows)}
        return {}

    async def post(self, channel: str, text: str, *, thread: str | None = None, draft: dict[str, Any] | None = None,
                   rows: list[Row] | None = None) -> Posted:
        body: dict[str, Any] = {"channel_id": channel, "message": "" if draft else text[:16000], "props": self._props(draft, None, rows)}
        if thread:
            body["root_id"] = thread
        data = await self.api("POST", "/posts", json=body)
        return Posted(channel=data.get("channel_id") or channel, id=data["id"])

    async def update(self, channel: str, message_id: str, text: str, *, draft: dict[str, Any] | None = None,
                     outcome: str | None = None, rows: list[Row] | None = None) -> None:
        await self.api("PUT", f"/posts/{message_id}/patch",
                       json={"message": "" if draft else text[:16000], "props": self._props(draft, outcome, rows)})

    async def ephemeral(self, channel: str, user: str, text: str, *, thread: str | None = None) -> None:
        post: dict[str, Any] = {"channel_id": channel, "message": text[:4000]}
        if thread:
            post["root_id"] = thread
        await self.api("POST", "/posts/ephemeral", json={"user_id": user, "post": post})

    async def history(self, channel: str, thread: str | None, *, limit: int = 20) -> list[tuple[str, str, str]]:
        data = await self.api("GET", f"/posts/{thread}/thread") if thread else \
            await self.api("GET", f"/channels/{channel}/posts", params={"per_page": limit})
        posts = sorted((data.get("posts") or {}).values(), key=lambda p: p.get("create_at", 0))[-limit:]
        me = await self.me()
        return [(p.get("id", ""), "" if p.get("user_id") == me or (p.get("props") or {}).get("from_bot") == "true" else p.get("user_id", ""),
                 p.get("message", "")) for p in posts]

    async def lookup_email(self, user: str) -> str | None:
        """The email Mattermost reports, when the server verified it and the user isn't a guest. An unverified
        address is only what someone typed, so it can't say who they are in Athena."""
        u = await self.api("GET", f"/users/{user}")
        if not u.get("email_verified") or "system_guest" in str(u.get("roles") or "").split():
            return None
        return u.get("email") or None

    async def open_reject_dialog(self, trigger: str, value: str, channel: str, message_id: str, thread: str | None) -> bool:
        return await self.open_dialog(trigger, REJECT_DIALOG, "Reject draft",
                                      [Field("reason", "Why? Athena reworks it from this.")],
                                      {"value": value, "channel": channel, "ts": message_id, "thread": thread})

    async def open_dialog(self, trigger: str, callback: str, title: str, fields: list[Field], meta: dict[str, Any]) -> bool:
        state = json.dumps({**meta, "token": self.setting("action_token", required=True)})
        await self.api("POST", "/actions/dialogs/open", json={"trigger_id": trigger, "url": self.action_url, "dialog": {
            "callback_id": callback, "title": title[:24], "submit_label": "Save", "state": state,
            "elements": [{"display_name": f.label, "name": f.name, "type": "textarea" if f.name == "reason" else "text",
                          "default": f.value, "help_text": f.hint, "optional": False} for f in fields]}})
        return True

    # ----- inbound: WebSocket (mentions and DMs) ------------------------------------------------

    async def start(self) -> None:
        if self.setting("websocket", True):
            self._listener = asyncio.create_task(self._listen())

    async def stop(self) -> None:
        if self._listener is not None:
            self._listener.cancel()
            await asyncio.gather(self._listener, return_exceptions=True)
        await super().stop()

    async def _listen(self) -> None:
        """Mattermost's WebSocket API, reconnecting with backoff. Each `posted` event goes to on_ws_event."""
        from websockets.asyncio.client import connect

        url = re.sub(r"^http", "ws", self.base) + "/api/v4/websocket"
        delay = 1.0
        while True:
            try:
                async with connect(url, additional_headers=self._auth, max_size=2**22) as ws:
                    delay = 1.0
                    async for raw in ws:
                        self.on_ws_event(json.loads(raw))
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("%s: WebSocket dropped; reconnecting in %.0fs", self.name, delay, exc_info=True)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)

    def on_ws_event(self, event: dict[str, Any]) -> None:
        if event.get("event") != "posted":
            return
        data = event.get("data") or {}
        try:
            post = json.loads(data.get("post") or "{}")
        except ValueError:
            return
        self.spawn(self._on_post(post, data))

    async def _on_post(self, post: dict[str, Any], data: dict[str, Any]) -> None:
        if not post.get("id") or post["id"] in self._seen:
            return
        self._seen.append(post["id"])
        me = await self.me()
        if post.get("user_id") in (None, "", me) or post.get("type") or (post.get("props") or {}).get("from_bot") == "true":
            return  # Athena's own posts, system messages, other bots
        dm = data.get("channel_type") == "D"
        mentions = json.loads(data.get("mentions") or "[]") if isinstance(data.get("mentions"), str) else data.get("mentions") or []
        if not dm and me not in mentions:
            return
        text = re.sub(r"^\s*@[\w.-]+\s*", "", post.get("message") or "") if not dm else post.get("message") or ""
        await self.on_message(ChatMessage(user=post["user_id"], channel=post.get("channel_id", ""), text=text.strip(),
                                          id=post["id"], thread=post.get("root_id") or None, dm=dm))

    # ----- inbound: slash command, buttons, dialogs -------------------------------------------------

    def _token_ok(self, given: Any, setting: str) -> bool:
        expected = self.setting(setting, required=True)
        return isinstance(given, str) and hmac.compare_digest(given, expected)

    async def handle_webhook(self, body: bytes, headers: Mapping[str, str]) -> WebhookReply:
        if headers.get("content-type", "").startswith("application/json"):
            p = json.loads(body or b"{}")
            if p.get("type") == "dialog_submission":
                return self._on_dialog(p)
            return self._on_action(p)
        form = {k: v[0] for k, v in parse_qs(body.decode(), keep_blank_values=True).items()}
        if not form.get("command"):
            raise ValueError("not a Mattermost command, action, or dialog")
        if not self._token_ok(form.get("token"), "command_token"):
            raise PermissionError("bad Mattermost slash command token")
        url = form.get("response_url", "")
        self.spawn(self.command(form.get("user_id", ""), form.get("text", ""), lambda text: self._respond(url, text)))
        return WebhookReply({"response_type": "ephemeral", "text": "On it…"})

    def _on_action(self, p: dict[str, Any]) -> WebhookReply:
        ctx = p.get("context") or {}
        if not self._token_ok(ctx.get("token"), "action_token"):
            raise PermissionError("bad Mattermost action token")
        user, channel, post_id = p.get("user_id", ""), p.get("channel_id", ""), p.get("post_id", "")
        action, value = ctx.get("action", ""), ctx.get("value", "")
        if action == APPROVE:
            self.spawn(self.decide(user=user, verb="approve", value=value, channel=channel, message_id=post_id))
        elif action == REJECT:
            self.spawn(self.reject_clicked(user=user, value=value, channel=channel, message_id=post_id, thread=None,
                                           trigger=p.get("trigger_id")))
        else:
            self.spawn(self.on_action(user=user, action_id=action, value=value, channel=channel, message_id=post_id,
                                      thread=None, trigger=p.get("trigger_id")))
        return WebhookReply({})

    def _on_dialog(self, p: dict[str, Any]) -> WebhookReply:
        try:
            state = json.loads(p.get("state") or "{}")
        except ValueError:
            state = {}
        if not self._token_ok(state.pop("token", None), "action_token"):
            raise PermissionError("bad Mattermost dialog token")
        if p.get("cancelled"):
            return WebhookReply({})
        values = {k: str(v or "") for k, v in (p.get("submission") or {}).items()}
        user, callback = p.get("user_id", ""), p.get("callback_id", "")
        if callback == REJECT_DIALOG:
            self.spawn(self.decide(user=user, verb="reject", value=state.get("value", ""), channel=state.get("channel", ""),
                                   message_id=state.get("ts", ""), thread=state.get("thread"), note=values.get("reason", "").strip()))
            return WebhookReply({})
        errors = self.team.check_dialog(callback, values) if self.team is not None else {}
        if errors:
            return WebhookReply({"errors": errors})
        self.spawn(self.on_dialog(user=user, callback=callback, values=values, meta=state))
        return WebhookReply({})

    async def _respond(self, url: str, text: str) -> None:
        if not url.startswith(self.base + "/"):
            log.warning("%s: ignoring a response_url outside %s", self.name, self.base)
            return
        r = await self.http.post(url, json={"response_type": "ephemeral", "text": text})
        r.raise_for_status()
