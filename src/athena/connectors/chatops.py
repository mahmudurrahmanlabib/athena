"""Team notifications via incoming webhooks (Slack, Mattermost, Discord, Google Chat), and manual intake."""

from __future__ import annotations

import hmac
import json
from collections.abc import Mapping
from typing import Any

from ..events import InboundEvent
from .base import Connector, Delivery, register
from .routing import Routes


@register
class ChatWebhook(Connector):
    """settings: url, style: slack|discord (Mattermost and Google Chat accept the slack style), routes (to other urls)."""

    type = "chat_webhook"
    capabilities = frozenset({"notify"})

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.routes = Routes(self, "url")

    async def notify(self, text: str, *, draft: dict[str, Any] | None = None, case: dict[str, Any] | None = None,
                     kind: str | None = None) -> None:
        if draft:
            text = f"{text}\nReview: {draft['console_url']}"
        key = "content" if self.setting("style", "slack") == "discord" else "text"
        url = self.routes.pick(case, kind) or self.setting("url", required=True)
        r = await self.http.post(url, json={key: text[:3900]})
        r.raise_for_status()


@register
class Manual(Connector):
    """Human-assisted intake for sources with no permitted API (e.g. Facebook Groups).

    Community managers POST items to /webhooks/<name>; nothing is scraped. Approved replies are
    queued for a person to post, since Athena has no permitted way to publish there itself.
    """

    type = "manual"
    capabilities = frozenset({"webhook", "deliver"})

    async def handle_webhook(self, body: bytes, headers: Mapping[str, str]) -> list[InboundEvent]:
        token = self.setting("token")
        if token and not hmac.compare_digest(headers.get("authorization", ""), f"Bearer {token}"):
            raise PermissionError("bad token")
        d = json.loads(body or b"{}")
        if d.get("kind", "community") == "community":
            return [InboundEvent(event_type="community.item", source=self.name, idempotency_key=d.get("id") or d.get("url") or d["body"][:200],
                                 payload={"platform": d.get("platform", "manual"), "url": d.get("url"), "author": d.get("author"),
                                          "title": d.get("title"), "body": d.get("body", ""), "submitted_by": d.get("submitted_by")})]
        return [InboundEvent(event_type="case.message.received", source=self.name, idempotency_key=d.get("id") or d["body"][:200],
                             payload={"thread_ref": d.get("thread_ref") or d.get("id"), "subject": d.get("title"), "body": d.get("body", ""),
                                      "customer": d.get("customer") or {}})]

    async def deliver(self, d: Delivery) -> str:
        queue = self.cursor("to_post", []) or []
        queue.append({"draft_id": d.draft_id, "where": d.thread_ref, "body": d.body})
        self.save_cursor("to_post", queue[-500:])
        return f"queued-for-manual-post:{d.draft_id}"
