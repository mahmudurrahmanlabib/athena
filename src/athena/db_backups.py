"""Every backup Athena made or should have made (backups.py)."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, Float, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, new_id, now


class Backup(Base):
    __tablename__ = "backups"  # created by migrations/1502_backups.py
    __table_args__ = (UniqueConstraint("org_id", "slot", name="uq_backup_slot"),)
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("bak"))
    org_id: Mapped[str] = mapped_column(String(64), index=True)
    # running | ok | failed | missed (Athena wasn't running when it was due) | missing (its file is gone)
    status: Mapped[str] = mapped_column(String(16), default="running", index=True)
    trigger: Mapped[str] = mapped_column(String(16), default="manual")  # manual | schedule | cli
    created_by: Mapped[str] = mapped_column(String(100), default="")
    slot: Mapped[datetime | None] = mapped_column(DateTime)  # the scheduled time this one is for: one backup per time
    lock: Mapped[str | None] = mapped_column(String(64), unique=True)  # the organization while it runs, so two can't overlap
    heartbeat_at: Mapped[datetime] = mapped_column(DateTime, default=now)  # moves while it runs; an old one = it was stopped
    destination: Mapped[str] = mapped_column(String(16), default="local")  # local | s3
    name: Mapped[str] = mapped_column(String(100), default="")  # the archive's file name, made by Athena
    size: Mapped[int] = mapped_column(BigInteger, default=0)
    sha256: Mapped[str] = mapped_column(String(64), default="")
    encrypted: Mapped[bool] = mapped_column(Boolean, default=False)
    seconds: Mapped[float | None] = mapped_column(Float)
    error: Mapped[str] = mapped_column(Text, default="")
    alerted: Mapped[bool] = mapped_column(Boolean, default=False)  # the team was told it failed
    started_at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
