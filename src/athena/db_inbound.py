"""Managed inbound webhook endpoints (issue #78): one URL and secret per sender, bound to one inbox.

Created by migrations/1303_inbound_webhooks.py. The service is inbound.py; the HTTP side is web/inbound_api.py.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, new_id, now

WEBHOOK_REF = "in:"  # a case made by a custom endpoint has a thread_ref of in:<endpoint id>:<ref>: no helpdesk or chat id looks like that
NO_REPLY_CHANNEL = "no_reply_channel"  # case.meta flag: the case came from a webhook and there is nowhere to send a reply


def webhook_ref(thread_ref: str | None) -> bool:
    """True for a thread_ref a custom endpoint made. Nothing in the helpdesk or chat tool is called with it."""
    return bool(thread_ref) and str(thread_ref).startswith(WEBHOOK_REF)


def has_reply_channel(thread_ref: str | None, meta: dict[str, Any] | None) -> bool:
    """False for a case that came in through a custom webhook endpoint: its sender chose what the case calls itself, so it
    is never delivered, closed, assigned or looked up in the connector."""
    return not (meta or {}).get(NO_REPLY_CHANNEL) and not webhook_ref(thread_ref)


class WebhookEndpoint(Base):
    __tablename__ = "webhook_endpoints"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("whe"))  # unguessable: it is in the URL
    name: Mapped[str] = mapped_column(String(64), unique=True)
    connector: Mapped[str] = mapped_column(String(64), index=True)  # the inbox: a connector name; everything it takes lands there
    product_id: Mapped[str | None] = mapped_column(String(40))  # optional: cases are stamped with this product
    team_id: Mapped[str | None] = mapped_column(String(40))  # optional owning team (who may manage the endpoint)
    preset: Mapped[str | None] = mapped_column(String(32))  # crisp | chatwoot | message, or None with a mapping
    mapping: Mapped[dict[str, Any]] = mapped_column(default=dict)  # field -> JSON path(s), when there is no preset
    signature: Mapped[str] = mapped_column(String(24), default="none")  # none | crisp | chatwoot | github | hmac_sha256
    tolerance_seconds: Mapped[int] = mapped_column(Integer, default=300)  # signed timestamps older than this are replays; 0 = unchecked
    rate_limit_per_minute: Mapped[int] = mapped_column(Integer, default=60)
    max_body_bytes: Mapped[int] = mapped_column(Integer, default=262144)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    secret: Mapped[str] = mapped_column(Text, default="")  # secretbox-encrypted
    secret_rotated_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    created_by: Mapped[str] = mapped_column(String(100), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)
    last_delivery_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_status: Mapped[int | None] = mapped_column(Integer)
    last_outcome: Mapped[str] = mapped_column(String(32), default="")
    last_error: Mapped[str] = mapped_column(Text, default="")


class WebhookDelivery(Base):
    """One authenticated delivery: what happened to it. Never the body or any secret."""

    __tablename__ = "webhook_deliveries"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("whd"))
    endpoint_id: Mapped[str] = mapped_column(String(40), index=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)
    status: Mapped[int] = mapped_column(Integer)
    outcome: Mapped[str] = mapped_column(String(32))  # accepted | duplicate | ignored | invalid_json | mapping_error | ...
    deduped: Mapped[bool] = mapped_column(Boolean, default=False)
    case_id: Mapped[str | None] = mapped_column(String(40))
    bytes: Mapped[int] = mapped_column(Integer, default=0)
    detail: Mapped[str] = mapped_column(Text, default="")
