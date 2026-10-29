"""FreeScout helpdesk (API & Webhooks module): conversations in, replies out."""

from __future__ import annotations

import hmac
import json
import re
from collections.abc import Mapping
from typing import Any

from ..events import InboundEvent
from ..tooling import Tool, ToolContext, schema
from .base import Connector, Delivery, register

_TAGS = re.compile(r"<[^>]+>")


def _text(html: str | None) -> str:
    return re.sub(r"\n{3,}", "\n\n", _TAGS.sub("", (html or "").replace("<br>", "\n").replace("</p>", "\n"))).strip()


@register
class FreeScout(Connector):
    type = "freescout"
    capabilities = frozenset({"intake", "deliver", "webhook", "tools"})

    @property
    def base(self) -> str:
        return str(self.setting("url", required=True)).rstrip("/")

    @property
    def headers(self) -> dict[str, str]:
        return {"X-FreeScout-API-Key": self.setting("api_key", required=True), "Accept": "application/json"}

    async def poll(self) -> list[InboundEvent]:
        params: dict[str, Any] = {"status": "active", "sortField": "updatedAt", "sortOrder": "desc", "pageSize": 30}
        if self.setting("mailbox_id"):
            params["mailboxId"] = self.setting("mailbox_id")
        r = await self.http.get(f"{self.base}/api/conversations", params=params, headers=self.headers)
        r.raise_for_status()
        events: list[InboundEvent] = []
        seen: dict[str, int] = self.cursor("last_thread", {}) or {}
        for conv in (r.json().get("_embedded") or {}).get("conversations", []):
            cid = str(conv["id"])
            detail = await self.http.get(f"{self.base}/api/conversations/{cid}", params={"embed": "threads"}, headers=self.headers)
            detail.raise_for_status()
            events += self._customer_threads(detail.json(), after=seen.get(cid, 0))
            threads = (detail.json().get("_embedded") or {}).get("threads", [])
            if threads:
                seen[cid] = max(int(t["id"]) for t in threads)
        self.save_cursor("last_thread", seen)
        return events

    def _customer_threads(self, conv: dict[str, Any], after: int = 0) -> list[InboundEvent]:
        out = []
        customer = conv.get("customer") or {}
        for t in sorted((conv.get("_embedded") or {}).get("threads", []), key=lambda t: int(t["id"])):
            if int(t["id"]) <= after or t.get("type") != "customer":
                continue
            out.append(InboundEvent(
                event_type="case.message.received", source=self.name, idempotency_key=f"thread:{t['id']}",
                payload={
                    "thread_ref": str(conv["id"]), "subject": conv.get("subject"), "body": _text(t.get("body")),
                    "external_message_id": str(t["id"]),
                    "customer": {"name": " ".join(filter(None, [customer.get("firstName"), customer.get("lastName")])),
                                 "email": customer.get("email"), "external_id": customer.get("id")},
                },
            ))
        return out

    async def handle_webhook(self, body: bytes, headers: Mapping[str, str]) -> list[InboundEvent]:
        secret = self.setting("webhook_secret")
        if secret and not hmac.compare_digest(headers.get("x-athena-secret", ""), secret):
            raise PermissionError("bad webhook secret")
        data = json.loads(body or b"{}")
        conv = data.get("conversation") or data
        if "id" not in conv:
            return []
        if not (conv.get("_embedded") or {}).get("threads"):
            r = await self.http.get(f"{self.base}/api/conversations/{conv['id']}", params={"embed": "threads"}, headers=self.headers)
            r.raise_for_status()
            conv = r.json()
        threads = (conv.get("_embedded") or {}).get("threads", [])
        latest = [max(threads, key=lambda t: int(t["id"]))] if threads else []
        return self._customer_threads({**conv, "_embedded": {"threads": latest}})

    async def deliver(self, d: Delivery) -> str:
        if not d.thread_ref:
            raise ValueError("no FreeScout conversation to reply to")
        payload = {"type": "message", "text": d.body.replace("\n", "<br>"), "user": int(self.setting("user_id", required=True)),
                   "status": "pending" if d.kind == "info_request" else "active"}
        r = await self.http.post(f"{self.base}/api/conversations/{d.thread_ref}/threads", json=payload, headers=self.headers)
        r.raise_for_status()
        return r.headers.get("Resource-ID") or str(r.status_code)

    def tools(self) -> list[Tool]:
        async def get_conversation(i: dict[str, Any], ctx: ToolContext) -> Any:
            r = await self.http.get(f"{self.base}/api/conversations/{i['conversation_id']}", params={"embed": "threads"}, headers=self.headers)
            r.raise_for_status()
            c = r.json()
            return {"id": c["id"], "subject": c.get("subject"), "status": c.get("status"),
                    "threads": [{"type": t.get("type"), "created": t.get("createdAt"), "body": _text(t.get("body"))[:3000]}
                                for t in (c.get("_embedded") or {}).get("threads", [])]}

        return [Tool(f"{self.name}_get_conversation", "Read a full FreeScout conversation thread.",
                     schema({"conversation_id": {"type": "string"}}, ["conversation_id"]), get_conversation, 0, "read")]
