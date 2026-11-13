"""Tables for customer feedback (PRD R21): survey answers and review invites. Created by migrations/0405_feedback.py."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, new_id, now


class CsatResponse(Base):
    """One satisfaction survey per case: sent, then answered (or not)."""

    __tablename__ = "csat_responses"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("csat"))
    org_id: Mapped[str] = mapped_column(String(64), index=True)
    case_id: Mapped[str] = mapped_column(String(40), unique=True)  # at most one survey per case
    customer_id: Mapped[str | None] = mapped_column(String(40), index=True)
    product_id: Mapped[str | None] = mapped_column(String(40), index=True)
    token: Mapped[str] = mapped_column(String(64), unique=True)  # the unguessable part of the rating links
    draft_id: Mapped[str | None] = mapped_column(String(40))
    sent_at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)
    score: Mapped[int | None] = mapped_column(Integer)  # 1-5, None until answered
    comment: Mapped[str] = mapped_column(Text, default="")
    answered_via: Mapped[str | None] = mapped_column(String(16))  # link | reply
    answered_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)


class ReviewInvite(Base):
    """A review invite considered for one closed case. Whether it went out never depends on satisfaction or mood."""

    __tablename__ = "review_invites"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("rvw"))
    org_id: Mapped[str] = mapped_column(String(64), index=True)
    case_id: Mapped[str] = mapped_column(String(40), unique=True)  # each closed case is considered once
    customer_id: Mapped[str | None] = mapped_column(String(40), index=True)
    product_id: Mapped[str | None] = mapped_column(String(40), index=True)
    status: Mapped[str] = mapped_column(String(16), index=True)  # drafted | sent | rejected | skipped
    reason: Mapped[str] = mapped_column(Text, default="")  # why it was skipped
    draft_id: Mapped[str | None] = mapped_column(String(40))
    token: Mapped[str | None] = mapped_column(String(64), unique=True)  # the opt-out link
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)
