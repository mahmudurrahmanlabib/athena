"""What reviewers changed in Athena's drafts before approving them (PRD R20). Personal data is scrubbed before storing."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, Float, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, new_id, now


class DraftEdit(Base):
    __tablename__ = "draft_edits"  # created by migrations/0206_phase2_draft_edits.py
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("edt"))
    draft_id: Mapped[str] = mapped_column(String(40), unique=True)  # the revision that was sent
    original_draft_id: Mapped[str] = mapped_column(String(40))  # Athena's revision the reviewer started from
    case_id: Mapped[str | None] = mapped_column(String(40), index=True)
    product_id: Mapped[str | None] = mapped_column(String(40), index=True)
    kind: Mapped[str] = mapped_column(String(32), default="reply")
    editor: Mapped[str] = mapped_column(String(100), default="")
    original: Mapped[str] = mapped_column(Text, default="")  # redacted
    final: Mapped[str] = mapped_column(Text, default="")  # redacted
    tags: Mapped[list[Any]] = mapped_column(JSON, default=list)  # tone | factual | policy | length | structure | saved_reply
    similarity: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)
