"""Approved answers a person has to post by hand, because the site has no reply API (marketplaces, PRD R4)."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, new_id, now


class PostQueueItem(Base):
    __tablename__ = "post_queue"  # created by migrations/0203_phase2_post_queue.py
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("post"))
    draft_id: Mapped[str] = mapped_column(String(40), unique=True)  # one queue item per approved draft
    case_id: Mapped[str | None] = mapped_column(String(40), index=True)
    connector: Mapped[str] = mapped_column(String(64))
    site: Mapped[str] = mapped_column(String(32), default="")  # appsumo, ...
    where: Mapped[str] = mapped_column(String(1000), default="")  # the page to post it on
    body: Mapped[str] = mapped_column(Text, default="")  # the approved text, exactly
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)  # queued | posted
    posted_by: Mapped[str | None] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    posted_at: Mapped[datetime | None] = mapped_column(DateTime)
