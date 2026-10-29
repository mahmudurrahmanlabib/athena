"""Crisp live chat: visitor messages in (webhook), operator replies out."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from collections.abc import Mapping

from ..events import InboundEvent
from .base import Connector, Delivery, register

API = "https://api.crisp.chat/v1"


@register
class Crisp(Connector):
    type = "crisp"
    capabilities = frozenset({"deliver", "webhook"})

    @property
    def headers(self) -> dict[str, str]:
        token = base64.b64encode(f"{self.setting('identifier', required=True)}:{self.setting('key', required=True)}".encode()).decode()
        return {"Authorization": f"Basic {token}", "X-Crisp-Tier": self.setting("tier", "plugin")}

    async def handle_webhook(self, body: bytes, headers: Mapping[str, str]) -> list[InboundEvent]:
        secret = self.setting("webhook_secret")
        if secret:
            ts, sig = headers.get("x-crisp-request-timestamp", ""), headers.get("x-crisp-signature", "")
            expected = hmac.new(secret.encode(), f"[{ts};{body.decode()}]".encode(), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(expected, sig):
                raise PermissionError("bad Crisp signature")
        data = json.loads(body or b"{}")
        if data.get("event") != "message:send":
            return []
        msg = data.get("data") or {}
        if msg.get("from") != "user" or msg.get("type") != "text":
            return []
        user = msg.get("user") or {}
        return [InboundEvent(
            event_type="case.message.received", source=self.name,
            idempotency_key=f"{msg.get('session_id')}:{msg.get('fingerprint') or msg.get('timestamp')}",
            payload={"thread_ref": msg.get("session_id"), "body": msg.get("content", ""), "subject": None,
                     "external_message_id": str(msg.get("fingerprint", "")),
                     "customer": {"name": user.get("nickname"), "email": user.get("email"), "external_id": user.get("user_id")}},
        )]

    async def deliver(self, d: Delivery) -> str:
        website = self.setting("website_id", required=True)
        r = await self.http.post(f"{API}/website/{website}/conversation/{d.thread_ref}/message", headers=self.headers,
                                 json={"type": "text", "from": "operator", "origin": "chat", "content": d.body})
        r.raise_for_status()
        return str((r.json().get("data") or {}).get("fingerprint", r.status_code))
