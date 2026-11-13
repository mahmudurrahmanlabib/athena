"""VIP and risk flags on cases and their customers (PRD R22). Created by migrations/0406_case_flags.py."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, new_id, now


class CaseFlag(Base):
    """An internal badge with its reason and evidence. It routes the case to a person; it never changes what is sent."""

    __tablename__ = "case_flags"
    __table_args__ = (UniqueConstraint("case_id", "type", name="uq_case_flag_type"),)
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("flg"))
    org_id: Mapped[str] = mapped_column(String(64), index=True)
    case_id: Mapped[str] = mapped_column(String(40), index=True)
    customer_id: Mapped[str | None] = mapped_column(String(40), index=True)
    type: Mapped[str] = mapped_column(String(16))  # vip | at_risk | refund | angry | legal
    reason: Mapped[str] = mapped_column(Text, default="")
    evidence: Mapped[list[Any]] = mapped_column(default=list)  # quotes and facts that triggered it
    source: Mapped[str] = mapped_column(String(16))  # rule | model | person | crm
    created_by: Mapped[str] = mapped_column(String(100), default="athena")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    routed_to: Mapped[str | None] = mapped_column(String(100))  # who was told
    cleared_at: Mapped[datetime | None] = mapped_column(DateTime)
    cleared_by: Mapped[str | None] = mapped_column(String(100))
