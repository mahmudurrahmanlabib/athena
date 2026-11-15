"""Tables for a person's everyday pages (redesign, `everyday` slice): knowledge versions and calendars.

Created by migrations/0540_everyday.py.
- knowledge_versions: every text a knowledge entry has had, plus changes proposed by people who can't verify. The entry
  keeps its id through every version, so replies that cite it keep resolving (knowledge.py).
- calendar_sources: a person's private iCal addresses (Google Calendar's "Secret address in iCal format", or any other
  .ics feed), stored encrypted with the server key; calendar_events: the single events found in the next days (calendar.py).
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, new_id, now

# live: the entry's current text · past: an earlier text · pending: a change someone proposed that waits for a lead ·
# rejected: a proposed change a lead turned down (kept, never deleted)
VERSION_STATES = ("live", "past", "pending", "rejected")


class KnowledgeVersion(Base):
    __tablename__ = "knowledge_versions"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("kbv"))
    org_id: Mapped[str] = mapped_column(String(64), index=True)
    knowledge_id: Mapped[str] = mapped_column(String(40), index=True)
    version: Mapped[int] = mapped_column(Integer, default=0)  # 1, 2, 3… for live and past texts; 0 while pending
    state: Mapped[str] = mapped_column(String(16), default="live", index=True)
    title: Mapped[str] = mapped_column(String(500))
    body: Mapped[str] = mapped_column(Text)
    visibility: Mapped[str] = mapped_column(String(16), default="public")
    kind: Mapped[str] = mapped_column(String(32), default="doc")
    changed_by: Mapped[str] = mapped_column(String(100), default="")  # who wrote this text (a person id, or source:<id>)
    note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    decided_by: Mapped[str | None] = mapped_column(String(100))  # for pending changes: the lead who applied or rejected it
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)


class CalendarSource(Base):
    __tablename__ = "calendar_sources"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("cal"))
    user_id: Mapped[str] = mapped_column(String(100), index=True)
    kind: Mapped[str] = mapped_column(String(16), default="ics")  # google | ics
    label: Mapped[str] = mapped_column(String(200), default="")
    url_secret: Mapped[str] = mapped_column(Text)  # the private address, encrypted with the server key (secretbox)
    url_hash: Mapped[str] = mapped_column(String(64), index=True)  # sha256 of the address, to refuse duplicates
    url_hint: Mapped[str] = mapped_column(String(200), default="")  # host and the last characters: safe to show
    created_by: Mapped[str] = mapped_column(String(100), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    last_fetch_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_ok_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str] = mapped_column(Text, default="")
    event_count: Mapped[int] = mapped_column(Integer, default=0)
    skipped_recurring: Mapped[int] = mapped_column(Integer, default=0)  # repeating events the last read left out


class CalendarEvent(Base):
    __tablename__ = "calendar_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_id: Mapped[str] = mapped_column(String(40), index=True)
    user_id: Mapped[str] = mapped_column(String(100), index=True)
    uid: Mapped[str] = mapped_column(String(300), default="")
    title: Mapped[str] = mapped_column(String(300), default="")  # "Busy" when the person keeps details in their calendar
    start_at: Mapped[datetime] = mapped_column(DateTime, index=True)  # naive UTC, like every time in the database
    end_at: Mapped[datetime] = mapped_column(DateTime)
    join_url: Mapped[str] = mapped_column(String(500), default="")
    via: Mapped[str] = mapped_column(String(32), default="")  # Google Meet | Zoom | Microsoft Teams
    booked_via: Mapped[str] = mapped_column(String(32), default="")  # TidyCal, when TidyCal wrote the booking
    busy: Mapped[bool] = mapped_column(Boolean, default=True)  # False for events marked "free" (TRANSP:TRANSPARENT)
    reminded_at: Mapped[datetime | None] = mapped_column(DateTime)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=now)
