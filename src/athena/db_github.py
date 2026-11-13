"""Per-person GitHub links (PRD R12): who files an issue "as me". Tokens are encrypted at rest (athena.secretbox)."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, now


class GitHubLink(Base):
    __tablename__ = "github_links"  # created by migrations/0204_phase2_github_links.py
    # A principal id (athena.identity): a reviewer today, a users.id once accounts land (Phase 3), which keeps the same ids.
    principal_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    login: Mapped[str] = mapped_column(String(100), default="")
    token: Mapped[str] = mapped_column(Text)  # SecretBox ciphertext, never the token itself
    method: Mapped[str] = mapped_column(String(16), default="token")  # token | device
    scopes: Mapped[str] = mapped_column(String(300), default="")
    linked_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime)
