"""Tables for the tech and vulnerability watch (PRD R14). Created by migrations/0404_tech_watch.py."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, new_id, now


class VulnItem(Base):
    """One advisory checked against one package of one product, and what Athena decided about it."""

    __tablename__ = "vuln_items"
    __table_args__ = (UniqueConstraint("product_id", "advisory_id", "ecosystem", "package", name="uq_vuln_item"),)
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("vln"))
    org_id: Mapped[str] = mapped_column(String(64), index=True)
    product_id: Mapped[str] = mapped_column(String(40), index=True)
    advisory_id: Mapped[str] = mapped_column(String(120), index=True)  # the CVE if any, else GHSA, else the source's id
    source: Mapped[str] = mapped_column(String(16))  # osv | ghsa | nvd | feed
    source_ids: Mapped[list[Any]] = mapped_column(default=list)  # every id the sources used for it
    ecosystem: Mapped[str] = mapped_column(String(32))
    package: Mapped[str] = mapped_column(String(300))
    version: Mapped[str | None] = mapped_column(String(100))  # ours, when Athena checked
    affected_range: Mapped[str] = mapped_column(Text, default="")
    fixed_version: Mapped[str | None] = mapped_column(String(100))
    affected: Mapped[dict[str, Any]] = mapped_column(default=dict)  # techwatch.advisories.Affected, to re-check later
    severity: Mapped[str] = mapped_column(String(16), default="unknown")  # critical | high | medium | low | unknown
    title: Mapped[str] = mapped_column(String(500), default="")
    url: Mapped[str] = mapped_column(String(500), default="")
    # applies | not_applicable | needs_review | resolved (applied once, no longer does: upgraded or removed)
    status: Mapped[str] = mapped_column(String(16), index=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    case_id: Mapped[str | None] = mapped_column(String(40), index=True)
    published_at: Mapped[str | None] = mapped_column(String(40))
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)
