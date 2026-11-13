"""Releases and their readiness checklists (PRD R13)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, new_id, now


class Release(Base):
    __tablename__ = "releases"  # created by migrations/0205_phase2_releases.py
    __table_args__ = (UniqueConstraint("repo", "tag", name="uq_release_repo_tag"),)
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("rel"))
    product_id: Mapped[str | None] = mapped_column(String(40), index=True)
    repo: Mapped[str] = mapped_column(String(200), default="")
    tag: Mapped[str] = mapped_column(String(100), default="")
    name: Mapped[str] = mapped_column(String(300), default="")
    url: Mapped[str] = mapped_column(String(500), default="")
    notes: Mapped[str] = mapped_column(Text, default="")
    case_id: Mapped[str | None] = mapped_column(String(40))  # the internal release case intake opened
    status: Mapped[str] = mapped_column(String(16), default="published", index=True)  # published | deployed
    # what the notes fixed: {"issue_urls": [...], "case_ids": [...], "knowledge_ids": [...]}
    matched: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    deployed_at: Mapped[datetime | None] = mapped_column(DateTime)
    deployed_by: Mapped[str | None] = mapped_column(String(100))


class ReleaseChecklistItem(Base):
    __tablename__ = "release_checklists"  # created by migrations/0205_phase2_releases.py
    __table_args__ = (UniqueConstraint("release_id", "key", name="uq_release_checklist_item"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    release_id: Mapped[str] = mapped_column(String(40), index=True)
    product_id: Mapped[str | None] = mapped_column(String(40), index=True)
    key: Mapped[str] = mapped_column(String(40))
    label: Mapped[str] = mapped_column(String(200), default="")
    automatic: Mapped[bool] = mapped_column(Boolean, default=False)  # checked by code from the records, not by a person
    done: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    done_by: Mapped[str | None] = mapped_column(String(100))
    done_at: Mapped[datetime | None] = mapped_column(DateTime)
