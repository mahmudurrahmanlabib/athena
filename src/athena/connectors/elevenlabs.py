"""ElevenLabs voice agent: post-call transcripts in (HMAC-verified). Mid-call tools live at /voice/tools/*."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections.abc import Mapping

from ..events import InboundEvent
from .base import Connector, register


@register
class ElevenLabs(Connector):
    type = "elevenlabs"
    capabilities = frozenset({"webhook"})

    def verify(self, body: bytes, header: str, tolerance: int = 1800) -> None:
        secret = self.setting("webhook_secret", required=True)
        parts = dict(p.split("=", 1) for p in header.split(",") if "=" in p)
        ts, sig = parts.get("t", ""), parts.get("v0", "")
        if not ts.isdigit() or abs(time.time() - int(ts)) > tolerance:
            raise PermissionError("stale or missing ElevenLabs timestamp")
        expected = hmac.new(secret.encode(), f"{ts}.{body.decode()}".encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig):
            raise PermissionError("bad ElevenLabs signature")

    async def handle_webhook(self, body: bytes, headers: Mapping[str, str]) -> list[InboundEvent]:
        self.verify(body, headers.get("elevenlabs-signature", ""))
        data = json.loads(body or b"{}")
        if data.get("type") != "post_call_transcription":
            return []
        d = data.get("data") or {}
        turns = d.get("transcript") or []
        transcript = "\n".join(f"{'Caller' if t.get('role') == 'user' else 'Athena voice'}: {t.get('message') or ''}" for t in turns)
        analysis = d.get("analysis") or {}
        dyn = (d.get("conversation_initiation_client_data") or {}).get("dynamic_variables") or {}
        return [InboundEvent(
            event_type="voice.call.completed", source=self.name, idempotency_key=f"call:{d.get('conversation_id')}",
            payload={"conversation_id": d.get("conversation_id"), "transcript": transcript[:30000],
                     "reply_connector": self.setting("reply_connector"),
                     "summary": analysis.get("transcript_summary"), "case_id": dyn.get("case_id"),
                     "caller": {"name": dyn.get("customer_name"), "email": dyn.get("customer_email"),
                                "external_id": dyn.get("caller_id") or (d.get("metadata") or {}).get("phone_call", {}).get("external_number")}},
        )]
