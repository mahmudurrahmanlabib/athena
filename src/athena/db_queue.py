"""Queued actions: work Athena held for the next person on shift (queue.py). Created by migrations/1405_queued_actions.py."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, new_id, now


class QueuedAction(Base):
    """One thing that waits for a person: a drafted reply or a tool call Athena did not run alone, with its level and
    why. Shown at shift start, highest level first, then oldest. States: pending -> shown -> done | withdrawn."""

    __tablename__ = "queued_actions"
    __table_args__ = (Index("ix_queued_actions_open", "org_id", "state", "level"),)
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("qa"))
    org_id: Mapped[str] = mapped_column(String(64), index=True)
    case_id: Mapped[str | None] = mapped_column(String(40), index=True)
    product_id: Mapped[str | None] = mapped_column(String(40), index=True)  # from the case when not given
    kind: Mapped[str] = mapped_column(String(40))  # reply | action | holding_reply | page | ... (free text, one per case)
    level: Mapped[int] = mapped_column(Integer, default=3)  # the action level, 0 to 5
    draft_id: Mapped[str | None] = mapped_column(String(40), index=True)  # the draft that waits, when there is one
    tool_call: Mapped[dict[str, Any] | None] = mapped_column(JSON)  # {"tool": name, "input": {...}} when no draft holds it
    priority: Mapped[int] = mapped_column(Integer, default=0)  # higher first within a level (a customer chasing raises it)
    reason: Mapped[str] = mapped_column(Text, default="")  # one line for the person: why it waits
    state: Mapped[str] = mapped_column(String(16), default="pending")  # pending | shown | done | withdrawn
    detail: Mapped[dict[str, Any]] = mapped_column(default=dict)  # anything else a caller keeps with it
    created_by: Mapped[str] = mapped_column(String(100), default="athena")
    updated_by: Mapped[str | None] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now)
