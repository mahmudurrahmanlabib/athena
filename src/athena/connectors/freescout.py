"""FreeScout helpdesk: conversations in, replies out, via the API & Webhooks module or via freescout-mcp."""

from __future__ import annotations

import asyncio
import hmac
import json
import re
from collections.abc import Mapping
from typing import Any

from ..config import McpServerConfig
from ..events import InboundEvent
from ..tooling import Tool, ToolContext, schema
from .base import Connector, Delivery, register
from .mcp import McpConnection

_TAGS = re.compile(r"<[^>]+>")
_MCP_KEYS = ("command", "args", "env", "url", "headers")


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
        # Which project a mailbox belongs to (Settings → Connections → FreeScout): {mailbox id: product name or slug}.
        product = (self.setting("mailbox_products") or {}).get(str(conv.get("mailboxId") or conv.get("mailbox_id") or ""))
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
                    **({"product": product} if product else {}),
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


@register
class FreeScoutMcp(Connector):
    """FreeScout through freescout-mcp (https://github.com/ma-04/freescout-mcp), for accounts without the API module.

    freescout-mcp works as a human agent's browser session and has no tool that sends a reply, so approved
    replies are saved as FreeScout reply drafts for that agent to send. There is no webhook: intake is polling.
    """

    type = "freescout_mcp"
    capabilities = frozenset({"intake", "deliver", "tools"})

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.server = McpServerConfig(name=self.name, **{k: self.settings[k] for k in _MCP_KEYS if k in self.settings})
        if not (self.server.command or self.server.url):
            raise ValueError(f"connector '{self.name}' ({self.type}) needs setting 'command' (stdio) or 'url' (HTTP)")
        self._conn: McpConnection | None = None
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        await self._connect()

    async def stop(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
        await super().stop()

    async def _connect(self) -> McpConnection:
        async with self._lock:
            if self._conn is None:
                conn = McpConnection(self.server)
                await conn.open()
                self._conn = conn
            return self._conn

    async def call(self, tool: str, arguments: dict[str, Any]) -> Any:
        conn = await self._connect()
        try:
            text = await conn.call(tool, arguments)
        except RuntimeError:
            raise  # freescout-mcp answered with a tool error (AuthError, PermissionError, ...): the session is fine
        except Exception:
            if self._conn is conn:  # the server process or HTTP session is gone: start a fresh one on the next call
                self._conn = None
                await conn.close()
            raise
        return json.loads(text)

    async def poll(self) -> list[InboundEvent]:
        if self.setting("mailbox_id"):
            mailboxes = [int(self.setting("mailbox_id"))]
        else:
            mailboxes = [m["id"] for m in (await self.call("list_mailboxes", {"include_folders": False}))["mailboxes"]]
        events: list[InboundEvent] = []
        seen: dict[str, int] = self.cursor("last_thread", {}) or {}
        counts: dict[str, int] = self.cursor("thread_count", {}) or {}
        for mailbox_id in mailboxes:
            for folder in self.setting("folders", ["unassigned", "mine", "assigned"]):
                listing = await self.call("list_conversations", {"mailbox_id": mailbox_id, "folder": folder})
                for row in listing.get("conversations", []):
                    cid, count = str(row["id"]), row.get("thread_count")
                    # each conversation is a page load, so skip the ones whose thread count has not moved
                    if row.get("status") != "active" or (count is not None and counts.get(cid) == count):
                        continue
                    conv = await self.call("get_conversation", {"id": row["id"]})
                    events += self._customer_threads(conv, after=seen.get(cid, 0))
                    ids = [t["thread_id"] for t in conv.get("threads", []) if t.get("thread_id")]
                    if ids:
                        seen[cid] = max(ids)
                    if count is not None:
                        counts[cid] = count
        self.save_cursor("last_thread", seen)
        self.save_cursor("thread_count", counts)
        return events

    def _customer_threads(self, conv: dict[str, Any], after: int = 0) -> list[InboundEvent]:
        out = []
        customer = conv.get("customer") or {}
        for t in sorted((t for t in conv.get("threads", []) if t.get("thread_id")), key=lambda t: t["thread_id"]):
            if t["thread_id"] <= after or t.get("type") != "customer":
                continue
            out.append(InboundEvent(
                event_type="case.message.received", source=self.name, idempotency_key=f"thread:{t['thread_id']}",
                payload={
                    "thread_ref": str(conv["id"]), "subject": conv.get("subject"), "body": t.get("body") or "",
                    "external_message_id": str(t["thread_id"]),
                    "customer": {"name": customer.get("name") or "", "email": customer.get("email"), "external_id": customer.get("id")},
                },
            ))
        return out

    async def deliver(self, d: Delivery) -> str:
        if not d.thread_ref:
            raise ValueError("no FreeScout conversation to draft a reply on")
        out = await self.call("save_draft", {"conversation_id": int(d.thread_ref), "body": d.body})
        return str(out["draft"]["thread_id"])

    def tools(self) -> list[Tool]:
        async def get_conversation(i: dict[str, Any], ctx: ToolContext) -> Any:
            c = await self.call("get_conversation", {"id": int(i["conversation_id"]), "max_body_chars": 3000})
            return {"id": c["id"], "subject": c.get("subject"), "status": c.get("status"),
                    "threads": [{"type": t.get("type"), "created": t.get("date"), "body": t.get("body") or ""}
                                for t in c.get("threads", [])]}

        return [Tool(f"{self.name}_get_conversation", "Read a full FreeScout conversation thread.",
                     schema({"conversation_id": {"type": "string"}}, ["conversation_id"]), get_conversation, 0, "read")]
