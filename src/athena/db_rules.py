"""Rules the team taught Athena (rules.py): how replies are written, and which tickets she leaves alone. Created by
migrations/1901_team_rules.py."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, new_id, now


class TeamRule(Base):
    __tablename__ = "team_rules"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("rule"))
    org_id: Mapped[str] = mapped_column(String(64), index=True)
    product_id: Mapped[str | None] = mapped_column(String(40), index=True)  # products.id; empty: every product
    kind: Mapped[str] = mapped_column(String(16))  # writing | leave_alone
    text: Mapped[str] = mapped_column(Text, default="")  # the person's words, or a sentence built from `match`
    match: Mapped[dict[str, Any]] = mapped_column(default=dict)  # leave_alone: one matcher (rules.MATCHERS)
    created_by: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    hits: Mapped[int] = mapped_column(Integer, default=0)  # leave_alone: how many times a customer's wait was left alone for it
    last_hit_at: Mapped[datetime | None] = mapped_column(DateTime)
