"""Pages: L5 calls to reach a person urgently (connectors/pager.py). Created by migrations/1410_pager.py."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, new_id, now


class Page(Base):
    """One urgent page: who is on its ladder, who was reached when, and who acknowledged it."""

    __tablename__ = "pages"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("pg"))
    org_id: Mapped[str] = mapped_column(String(64), index=True)
    case_id: Mapped[str | None] = mapped_column(String(40), index=True)
    draft_id: Mapped[str | None] = mapped_column(String(40), index=True)  # the L5 action that is waiting, if any
    product_id: Mapped[str | None] = mapped_column(String(40))
    reason: Mapped[str] = mapped_column(Text, default="")
    ladder: Mapped[list[Any]] = mapped_column(default=list)  # person ids: on-call, backup, lead
    step: Mapped[int] = mapped_column(Integer, default=0)  # how many people have been paged so far (all rounds)
    status: Mapped[str] = mapped_column(String(16), default="open", index=True)  # open | acked | exhausted | cancelled
    created_by: Mapped[str] = mapped_column(String(100), default="athena")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    next_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)  # when the next person is paged, if nobody acks
    acked_by: Mapped[str | None] = mapped_column(String(100))
    acked_at: Mapped[datetime | None] = mapped_column(DateTime)
    attempts: Mapped[list[Any]] = mapped_column(default=list)  # [{person, at, channels: {slack: ok|error, phone: ...}}]
