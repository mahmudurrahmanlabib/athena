"""Phase 2 tables: where a product's knowledge comes from (PRD R5–R7), and the settings onboarding proposes."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, new_id, now

SOURCE_KINDS = ("website", "docs", "internal_kb", "changelog", "status", "pricing", "marketplace", "github_repo")
CRAWLED_KINDS = ("website", "docs", "changelog", "status", "pricing")
TRUST_LEVELS = ("official", "internal")
SCHEDULES = ("hourly", "nightly", "weekly", "manual")


class ProductSource(Base):
    """One place a product's knowledge comes from: a site to crawl, an internal KB, a repo, a marketplace listing."""

    __tablename__ = "product_sources"  # created by migrations/0201_phase2_products.py
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("src"))
    product_id: Mapped[str] = mapped_column(String(40), index=True)
    kind: Mapped[str] = mapped_column(String(32))  # SOURCE_KINDS
    url: Mapped[str | None] = mapped_column(String(1000))
    mcp_server: Mapped[str | None] = mapped_column(String(100))  # an mcp_servers name, for internal_kb
    trust: Mapped[str] = mapped_column(String(16), default="official")  # official | internal
    schedule: Mapped[str] = mapped_column(String(16), default="nightly")
    settings: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)  # page_cap, delay_seconds, path_prefix, tool, ...
    status: Mapped[str] = mapped_column(String(16), default="new")  # new | syncing | ok | failed
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str] = mapped_column(String(100), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


def approved(src: ProductSource) -> bool:
    """Whether Athena may use this source: not one somebody proposed that still waits (Knowledge → Sources)."""
    return not (src.settings or {}).get("pending_approval")


class SourcePage(Base):
    """A page or document a source produced, and the knowledge entry holding it. The hash tells a re-sync what changed."""

    __tablename__ = "source_pages"  # created by migrations/0201_phase2_products.py
    __table_args__ = (UniqueConstraint("source_id", "url", name="uq_source_page_url"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_id: Mapped[str] = mapped_column(String(40), index=True)
    url: Mapped[str] = mapped_column(String(1000))
    title: Mapped[str] = mapped_column(String(500), default="")
    content_hash: Mapped[str] = mapped_column(String(64), default="")
    knowledge_id: Mapped[str | None] = mapped_column(String(40), index=True)
    status: Mapped[str] = mapped_column(String(16), default="live")  # live | gone
    first_seen: Mapped[datetime] = mapped_column(DateTime, default=now)
    last_seen: Mapped[datetime] = mapped_column(DateTime, default=now)
    changed_at: Mapped[datetime | None] = mapped_column(DateTime)


class ProductProposal(Base):
    """Settings onboarding proposes for a product. A lead approves them through the Dispatcher (an L4 action draft)."""

    __tablename__ = "product_proposals"  # created by migrations/0201_phase2_products.py
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("prp"))
    product_id: Mapped[str] = mapped_column(String(40), index=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)  # pending | applied | superseded | rejected
    settings: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    draft_id: Mapped[str | None] = mapped_column(String(40))
    note: Mapped[str] = mapped_column(Text, default="")  # why it looks the way it does (what the model suggested, what was dropped)
    created_by: Mapped[str] = mapped_column(String(100), default="athena")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)


class KnowledgeReview(Base):
    """A review task: knowledge that depends on a page that changed or disappeared (PRD R7). Assigned to the product lead."""

    __tablename__ = "knowledge_reviews"  # created by migrations/0202_phase2_reviews.py
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("rev"))
    product_id: Mapped[str | None] = mapped_column(String(40), index=True)
    knowledge_id: Mapped[str] = mapped_column(String(40), index=True)
    reason: Mapped[str] = mapped_column(String(32))  # page_changed | page_gone
    page_url: Mapped[str] = mapped_column(String(1000), default="")
    assignee: Mapped[str | None] = mapped_column(String(100), index=True)  # a principal id (athena.identity)
    status: Mapped[str] = mapped_column(String(16), default="open", index=True)  # open | done
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime)
    outcome: Mapped[str | None] = mapped_column(String(16))  # the entry's status when it closed: verified | deprecated | rejected
