"""Watched pages kept in the database (PRD R4 change detection): what the built-in webwatch connector checks.

Created by migrations/0305_watched_pages.py. The service is watch.py; the connector is connectors/webwatch.py.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, new_id, now


class WatchedPage(Base):
    __tablename__ = "watched_pages"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("wp"))
    url: Mapped[str] = mapped_column(String(1000), unique=True)
    label: Mapped[str] = mapped_column(String(200), default="")
    product_id: Mapped[str | None] = mapped_column(String(40), index=True)
    connector: Mapped[str] = mapped_column(String(64), default="webwatch")  # the webwatch connector that checks it
    every_minutes: Mapped[int] = mapped_column(Integer, default=60)
    css: Mapped[str] = mapped_column(String(300), default="")  # region to compare, as a CSS selector
    region_regex: Mapped[str] = mapped_column(String(500), default="")  # ...or a regex (group 1 if it has one)
    ignore_regex: Mapped[str] = mapped_column(String(500), default="")  # noise to drop before comparing (dates, counters)
    min_changed_chars: Mapped[int] = mapped_column(Integer, default=40)
    render_js: Mapped[bool] = mapped_column(Boolean, default=False)  # fetch with a headless browser (features.webwatch_js)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    source: Mapped[str] = mapped_column(String(32), default="manual")  # manual | product
    created_by: Mapped[str] = mapped_column(String(100), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_changed_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str] = mapped_column(Text, default="")
