"""Monitoring signals: Uptime Kuma, Prometheus Alertmanager, or any JSON webhook."""

from __future__ import annotations

import hmac
import json
from collections.abc import Mapping
from typing import Any

from ..events import InboundEvent
from .base import Connector, register


@register
class Monitoring(Connector):
    type = "monitoring"
    capabilities = frozenset({"webhook"})

    async def handle_webhook(self, body: bytes, headers: Mapping[str, str]) -> list[InboundEvent]:
        token = self.setting("token")
        if token and not (hmac.compare_digest(headers.get("authorization", ""), f"Bearer {token}")
                          or hmac.compare_digest(headers.get("x-athena-token", ""), token)):
            raise PermissionError("bad monitoring token")
        data = json.loads(body or b"{}")
        if "alerts" in data:
            return [self._alertmanager(a) for a in data["alerts"]]
        if "heartbeat" in data or "monitor" in data:
            return [ev for ev in [self._kuma(data)] if ev]
        return [self._generic(data)]

    def _event(self, *, key: str, resource: str, status: str, message: str, **extra: Any) -> InboundEvent:
        return InboundEvent(event_type="monitor.alert", source=self.name, idempotency_key=key,
                            payload={"resource": resource, "status": status, "message": message, **extra})

    def _kuma(self, data: dict[str, Any]) -> InboundEvent | None:
        hb, mon = data.get("heartbeat") or {}, data.get("monitor") or {}
        if not hb:
            return None  # Kuma's "test" notification
        status = "up" if hb.get("status") == 1 else "down"
        resource = mon.get("url") or mon.get("hostname") or mon.get("name") or "unknown"
        return self._event(key=f"kuma:{mon.get('id')}:{hb.get('time')}:{status}", resource=resource, status=status,
                           message=hb.get("msg") or data.get("msg") or "", group=(mon.get("tags") or [{}])[0].get("name") if mon.get("tags") else None,
                           title=f"{mon.get('name', resource)} is {status}")

    def _alertmanager(self, a: dict[str, Any]) -> InboundEvent:
        labels, ann = a.get("labels") or {}, a.get("annotations") or {}
        status = "down" if a.get("status") == "firing" else "up"
        resource = labels.get("instance") or labels.get("service") or labels.get("job") or "unknown"
        return self._event(key=f"am:{a.get('fingerprint')}:{a.get('startsAt')}:{status}", resource=resource, status=status,
                           message=ann.get("summary") or ann.get("description") or labels.get("alertname", ""),
                           signature=labels.get("alertname"), severity={"critical": "sev1", "warning": "sev3"}.get(labels.get("severity", ""), "sev2"),
                           title=ann.get("summary") or labels.get("alertname"))

    def _generic(self, d: dict[str, Any]) -> InboundEvent:
        return self._event(key=str(d.get("id") or f"{d.get('resource')}:{d.get('status')}:{d.get('time') or d.get('timestamp')}"),
                           resource=str(d.get("resource") or "unknown"), status=str(d.get("status") or "down"),
                           message=str(d.get("message") or ""), signature=d.get("signature"), severity=d.get("severity"),
                           title=d.get("title"))
