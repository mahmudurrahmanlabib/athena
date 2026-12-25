"""Slack bot (type: slack): the team's own Slack app, from deploy/slack-app-manifest.yaml.

Everything Slack sends arrives at POST /webhooks/<name>: Events API (url_verification, app_mention, message.im),
interactivity (block_actions, view_submission), and the /athena slash command. Each request is checked against the
signing secret (v0 HMAC-SHA256, 5-minute window), answered at once, and worked in the background, because Slack
gives up after 3 seconds. Behaviour shared with Mattermost lives in chat_bot.py.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import time
from collections import deque
from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qs

from . import slack_cards
from .base import WebhookReply, register
from .chat_bot import SLASH_COMMANDS, Button, ChatBot, ChatMessage, Field, Posted, Row, approval_key

log = logging.getLogger("athena.slack")

API = "https://slack.com/api"
APPROVE, REJECT, CONSOLE = "athena_approve", "athena_reject", "athena_console"
REJECT_VIEW = "athena_reject"


def mrkdwn(md: str) -> str:
    """Markdown (already escaped) to Slack mrkdwn: bold, headings, bullets, links, and quotes."""
    out, code = [], False
    for line in md.split("\n"):
        if line.lstrip().startswith("```"):
            code = not code
            out.append(line)
            continue
        if not code:
            line = re.sub(r"^#{1,6}\s+(.+)$", r"**\1**", line)
            line = re.sub(r"^&gt; ?", "> ", line)
            line = re.sub(r"^(\s*)[*-] ", r"\1• ", line)
            line = re.sub(r"\*\*(.+?)\*\*", r"*\1*", line)
            line = re.sub(r"__(.+?)__", r"_\1_", line)
            line = re.sub(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)", r"<\2|\1>", line)
        out.append(line)
    return "\n".join(out)


@register
class Slack(ChatBot):
    type = "slack"
    surface = "slack"
    label = "Slack"
    feature = "slack_bot"

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._seen: deque[str] = deque(maxlen=500)
        self._teams: set[str] = set()  # the workspaces this app is installed in, from the events Slack sends

    # ----- the Web API ---------------------------------------------------------------------

    @property
    def _auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.setting('bot_token', required=True)}"}

    async def call(self, method: str, **payload: Any) -> dict[str, Any]:
        r = await self.http.post(f"{API}/{method}", headers={**self._auth, "Content-Type": "application/json; charset=utf-8"},
                                 json={k: v for k, v in payload.items() if v is not None})
        return self._check(method, r)

    async def read(self, method: str, **params: Any) -> dict[str, Any]:
        r = await self.http.get(f"{API}/{method}", headers=self._auth, params={k: v for k, v in params.items() if v is not None})
        return self._check(method, r)

    # A person's own Slack (slack_people.py): the same Web API with their user token instead of the bot's. The token is
    # only ever a header here; it is never logged, and errors carry only Slack's error code.

    async def call_with(self, token: str, method: str, **payload: Any) -> dict[str, Any]:
        r = await self.http.post(f"{API}/{method}", headers={"Authorization": f"Bearer {token}",
                                                             "Content-Type": "application/json; charset=utf-8"},
                                 json={k: v for k, v in payload.items() if v is not None})
        return self._check(method, r)

    async def read_with(self, token: str, method: str, **params: Any) -> dict[str, Any]:
        r = await self.http.get(f"{API}/{method}", headers={"Authorization": f"Bearer {token}"},
                                params={k: v for k, v in params.items() if v is not None})
        return self._check(method, r)

    async def exchange_code(self, *, client_id: str, client_secret: str, code: str, redirect_uri: str) -> dict[str, Any]:
        """OAuth v2: the code Slack sent the person back with, for their tokens (a form POST, as Slack requires)."""
        r = await self.http.post(f"{API}/oauth.v2.access", data={"client_id": client_id, "client_secret": client_secret,
                                                                  "code": code, "redirect_uri": redirect_uri})
        return self._check("oauth.v2.access", r)

    @staticmethod
    def _check(method: str, r: Any) -> dict[str, Any]:
        r.raise_for_status()
        data = r.json()
        if not data.get("ok"):
            raise RuntimeError(f"Slack {method}: {data.get('error')}")
        return data

    # ----- transport -----------------------------------------------------------------------

    def escape(self, text: str) -> str:
        return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    def markup(self, markdown: str) -> str:
        return mrkdwn(markdown)

    def plain(self, text: str) -> str:
        """Slack has no escape for its bold, strike and code marks, so they become look-alikes. An underscore inside a word
        (kb_12ab, WP_DEBUG) means nothing to Slack and stays."""
        text = text.replace("*", "∗").replace("~", "∼").replace("`", "'")
        return self.escape(re.sub(r"(?<![A-Za-z0-9])_|_(?![A-Za-z0-9])", "ˍ", text))

    def web_link(self, url: str, words: str) -> str:
        return f"<{self.escape(url)}|{self.plain(words)}>"

    def blocks(self, draft: dict[str, Any], outcome: str | None = None) -> list[dict[str, Any]]:
        from .. import cards  # what Approve says when the reply was cut (features.card_actions); it imports the dispatcher

        summary, body = self.card_text(draft)
        blocks: list[dict[str, Any]] = [
            {"type": "section", "text": {"type": "mrkdwn", "text": summary[:2900]}},
            {"type": "section", "text": {"type": "mrkdwn", "text": body[:2900]}},
        ]
        if found := self.evidence_block(draft, 2400):  # its own block, so long evidence can't cut the reply or the buttons
            title, shown = found
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"*{title}*\n{shown}", "verbatim": True}})
        if outcome:
            blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": outcome[:2900]}]})
            return blocks + slack_cards.closed(self, draft)  # a button cards.close left on it (features.card_actions)
        value = approval_key(draft)
        buttons: list[dict[str, Any]] = [
            {"type": "button", "action_id": APPROVE, "style": "primary", "value": value,
             "text": {"type": "plain_text", "text": draft.get("approve_label") or cards.approve_label(self, draft)}},
            {"type": "button", "action_id": REJECT, "style": "danger", "value": value,
             "text": {"type": "plain_text", "text": "Reject"}},
        ]
        if draft.get("console_url"):
            buttons.append({"type": "button", "action_id": CONSOLE, "url": draft["console_url"],
                            "text": {"type": "plain_text", "text": "Edit in console"}})
        link = draft.get("case_link") or {}
        if str(link.get("url") or "").startswith("http"):  # round 10: the ticket where it lives
            buttons.append({"type": "button", "action_id": f"{CONSOLE}_ext", "url": link["url"],
                            "text": {"type": "plain_text", "text": f"{link.get('title') or 'Open'} {link.get('label') or ''}".strip()[:75]}})
        # A reply to a customer gets the new card's rows around these buttons (features.card_actions); otherwise this row.
        blocks += slack_cards.rows(self, draft, buttons) or [{"type": "actions", "block_id": "athena_draft", "elements": buttons}]
        return blocks

    @staticmethod
    def button(b: Button) -> dict[str, Any]:
        out: dict[str, Any] = {"type": "button", "action_id": b.action, "text": {"type": "plain_text", "text": b.label[:75]}}
        if b.url:
            out["url"] = b.url
        if b.value:
            out["value"] = b.value
        if b.style:
            out["style"] = b.style
        return out

    def row_blocks(self, text: str, rows: list[Row]) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = [{"type": "section", "text": {"type": "mrkdwn", "text": text[:2900]}}] if text else []
        for i, row in enumerate(rows[:20]):
            if row.text:
                blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": row.text[:2900]}})
            if row.buttons:
                blocks.append({"type": "actions", "block_id": f"row{i}", "elements": [self.button(b) for b in row.buttons[:5]]})
        return blocks

    async def post(self, channel: str, text: str, *, thread: str | None = None, draft: dict[str, Any] | None = None,
                   rows: list[Row] | None = None) -> Posted:
        blocks = self.blocks(draft) if draft else self.row_blocks(text, rows) if rows else None
        data = await self.call("chat.postMessage", channel=channel, text=text[:12000], thread_ts=thread,
                               blocks=blocks, unfurl_links=False, unfurl_media=False)
        return Posted(channel=data.get("channel") or channel, id=data["ts"])

    async def update(self, channel: str, message_id: str, text: str, *, draft: dict[str, Any] | None = None,
                     outcome: str | None = None, rows: list[Row] | None = None) -> None:
        blocks = self.blocks(draft, outcome) if draft else self.row_blocks(text, rows) if rows is not None else []
        await self.call("chat.update", channel=channel, ts=message_id, text=text[:12000], blocks=blocks)

    async def ephemeral(self, channel: str, user: str, text: str, *, thread: str | None = None) -> None:
        await self.call("chat.postEphemeral", channel=channel, user=user, text=text[:3000], thread_ts=thread)

    async def history(self, channel: str, thread: str | None, *, limit: int = 20) -> list[tuple[str, str, str]]:
        if thread:
            msgs = (await self.read("conversations.replies", channel=channel, ts=thread, limit=limit)).get("messages", [])
        else:
            msgs = list(reversed((await self.read("conversations.history", channel=channel, limit=limit)).get("messages", [])))
        return [(m.get("ts", ""), "" if m.get("bot_id") else m.get("user", ""), m.get("text", "")) for m in msgs]

    async def lookup_email(self, user: str) -> str | None:
        """The email Slack reports for a member of this workspace. None for a guest or someone from another
        organization (Slack Connect): their email says who they are elsewhere, not who they are in Athena."""
        data = await self.read("users.info", user=user)
        u = data.get("user") or {}
        if u.get("is_restricted") or u.get("is_ultra_restricted") or u.get("is_stranger"):
            return None
        if u.get("team_id") and self._teams and u["team_id"] not in self._teams:
            return None
        return (u.get("profile") or {}).get("email")

    async def open_reject_dialog(self, trigger: str, value: str, channel: str, message_id: str, thread: str | None) -> bool:
        meta = json.dumps({"value": value, "channel": channel, "ts": message_id, "thread": thread})
        await self.call("views.open", trigger_id=trigger, view={
            "type": "modal", "callback_id": REJECT_VIEW, "private_metadata": meta,
            "title": {"type": "plain_text", "text": "Reject draft"},
            "submit": {"type": "plain_text", "text": "Reject"},
            "close": {"type": "plain_text", "text": "Cancel"},
            "blocks": [{"type": "input", "block_id": "reason", "label": {"type": "plain_text", "text": "Why? Athena reworks it from this."},
                        "element": {"type": "plain_text_input", "action_id": "reason", "multiline": True}}],
        })
        return True

    async def open_dialog(self, trigger: str, callback: str, title: str, fields: list[Field], meta: dict[str, Any]) -> bool:
        await self.call("views.open", trigger_id=trigger, view={
            "type": "modal", "callback_id": callback, "private_metadata": json.dumps(meta),
            "title": {"type": "plain_text", "text": title[:24]},
            "submit": {"type": "plain_text", "text": "Save"},
            "close": {"type": "plain_text", "text": "Cancel"},
            "blocks": [{"type": "input", "block_id": f.name, "label": {"type": "plain_text", "text": f.label[:2000]},
                        **({"hint": {"type": "plain_text", "text": f.hint}} if f.hint else {}),
                        "element": {"type": "plain_text_input", "action_id": f.name, **({"initial_value": f.value} if f.value else {})}}
                       for f in fields],
        })
        return True

    # ----- inbound -------------------------------------------------------------------------

    def verify(self, body: bytes, headers: Mapping[str, str], tolerance: int = 300) -> None:
        secret = self.setting("signing_secret", required=True)
        ts, sig = headers.get("x-slack-request-timestamp", ""), headers.get("x-slack-signature", "")
        if not ts.isdigit() or abs(time.time() - int(ts)) > tolerance:
            raise PermissionError("stale or missing Slack timestamp")
        expected = "v0=" + hmac.new(secret.encode(), f"v0:{ts}:".encode() + body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig):
            raise PermissionError("bad Slack signature")

    async def handle_webhook(self, body: bytes, headers: Mapping[str, str]) -> WebhookReply:
        self.verify(body, headers)
        if headers.get("x-slack-retry-num"):
            return WebhookReply()  # the first delivery was answered in time and its work is already under way
        if headers.get("content-type", "").startswith("application/json"):
            data = json.loads(body or b"{}")
            if data.get("type") == "url_verification":
                return WebhookReply({"challenge": data.get("challenge", "")})
            if data.get("type") == "event_callback":
                self._on_event(data)
            return WebhookReply()
        form = {k: v[0] for k, v in parse_qs(body.decode(), keep_blank_values=True).items()}
        if "payload" in form:
            return self._on_interaction(json.loads(form["payload"]))
        if form.get("command"):
            # /athena <sub> …, or a sub-command registered as its own slash command (/monitor flywp).
            name = str(form["command"]).lstrip("/").lower()
            text = form.get("text", "") if name not in SLASH_COMMANDS else f"{name} {form.get('text', '')}".strip()
            self.spawn(self.command(form.get("user_id", ""), text,
                                    lambda text: self._respond(form.get("response_url", ""), text)))
            return WebhookReply()
        raise ValueError("not a Slack event, interaction, or command")

    def _on_event(self, data: dict[str, Any]) -> None:
        ev = data.get("event") or {}
        event_id = data.get("event_id") or f"{ev.get('channel')}:{ev.get('ts')}"
        if event_id in self._seen:
            return
        self._seen.append(event_id)
        me = {a.get("user_id") for a in data.get("authorizations") or [] if a.get("is_bot")}
        self._teams.update(a["team_id"] for a in data.get("authorizations") or [] if a.get("is_bot") and a.get("team_id"))
        if ev.get("bot_id") or ev.get("subtype") or not ev.get("user") or ev.get("user") in me:
            return  # Athena's own posts, edits, joins and other bots
        if ev.get("type") == "app_mention":
            dm = False
        elif ev.get("type") == "message" and ev.get("channel_type") == "im":
            dm = True
        else:
            return
        text = re.sub(r"^\s*<@[A-Z0-9]+>\s*", "", ev.get("text") or "")
        for bot in me:
            text = text.replace(f"<@{bot}>", "Athena")
        self.spawn(self.on_message(ChatMessage(user=ev["user"], channel=ev.get("channel", ""), text=text.strip(),
                                               id=ev.get("ts", ""), thread=ev.get("thread_ts"), dm=dm)))

    def _on_interaction(self, p: dict[str, Any]) -> WebhookReply:
        user = (p.get("user") or {}).get("id", "")
        if p.get("type") == "block_actions":
            container = p.get("container") or {}
            channel = container.get("channel_id") or (p.get("channel") or {}).get("id", "")
            message_id = container.get("message_ts") or (p.get("message") or {}).get("ts", "")
            thread = (p.get("message") or {}).get("thread_ts")
            for action in p.get("actions") or []:
                aid, value = action.get("action_id"), slack_cards.value_of(action)  # a menu sends what was chosen in it
                if aid == APPROVE:
                    self.spawn(self.decide(user=user, verb="approve", value=value, channel=channel, message_id=message_id, thread=thread))
                elif aid == REJECT:
                    self.spawn(self.reject_clicked(user=user, value=value, channel=channel, message_id=message_id, thread=thread,
                                                   trigger=p.get("trigger_id")))
                elif aid != CONSOLE and not action.get("url"):
                    self.spawn(self.on_action(user=user, action_id=aid or "", value=value, channel=channel,
                                              message_id=message_id, thread=thread, trigger=p.get("trigger_id")))
            return WebhookReply()
        view = p.get("view") or {}
        if p.get("type") != "view_submission":
            return WebhookReply()
        meta = json.loads(view.get("private_metadata") or "{}")
        values = {block: slack_cards.value_of(next(iter(fields.values()), {}) or {})  # what was typed, or chosen
                  for block, fields in ((view.get("state") or {}).get("values") or {}).items()}
        if view.get("callback_id") == REJECT_VIEW:
            self.spawn(self.decide(user=user, verb="reject", value=meta.get("value", ""), channel=meta.get("channel", ""),
                                   message_id=meta.get("ts", ""), thread=meta.get("thread"), note=values.get("reason", "").strip()))
            return WebhookReply()  # an empty 200 closes a modal
        return self._dialog_reply(user, view.get("callback_id") or "", values, meta)

    def _dialog_reply(self, user: str, callback: str, values: dict[str, str], meta: dict[str, Any]) -> WebhookReply:
        """Other forms are checked in code first, so a bad value is shown on the form instead of closing it."""
        errors = self.check_dialog(callback, values)
        if errors:
            return WebhookReply({"response_action": "errors", "errors": errors})
        self.spawn(self.on_dialog(user=user, callback=callback, values=values, meta=meta))
        return WebhookReply()

    def check_dialog(self, callback: str, values: dict[str, str]) -> dict[str, str]:
        from .. import card_actions  # the new card's forms (features.card_actions); it imports the dispatcher

        if callback.startswith(card_actions.PREFIX):
            return card_actions.check(callback, values)
        if self.team is not None:
            return self.team.check_dialog(callback, values)
        return {}

    async def _respond(self, url: str, text: str) -> None:
        if not url.startswith("https://hooks.slack.com/"):
            log.warning("%s: ignoring a response_url outside hooks.slack.com", self.name)
            return
        r = await self.http.post(url, json={"response_type": "ephemeral", "text": text})
        r.raise_for_status()
