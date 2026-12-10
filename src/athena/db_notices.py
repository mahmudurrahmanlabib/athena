"""The team notice outbox (dispatch.notify_team): one row per notice per team channel. Created by
migrations/1204_notice_outbox.py.

A notice is recorded before it is tried, so one that fails is kept and tried again later (dispatch.drain_notices)
instead of being logged and thrown away. Rows end as sent, failed (a retry was refused for good) or dropped (too old
to be worth sending: a day for alerts, three days for approval requests).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, new_id, now

STATUSES = ("pending", "sent", "failed", "dropped")


class Notice(Base):
    __tablename__ = "notices"
    __table_args__ = (Index("ix_notices_status_next_try_at", "status", "next_try_at"),)
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("ntc"))
    org_id: Mapped[str] = mapped_column(String(64), index=True)
    connector: Mapped[str] = mapped_column(String(120), index=True)  # the team channel it goes to
    kind: Mapped[str | None] = mapped_column(String(40))  # dispatch.NOTICE_KINDS
    text: Mapped[str] = mapped_column(Text, default="")
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSON)  # {"draft": ..., "case": the case brief}
    status: Mapped[str] = mapped_column(String(16), default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(String(300))
    next_try_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)
