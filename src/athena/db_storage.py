"""Files Athena keeps outside the database: the originals of knowledge uploads (storage.py)."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, new_id, now


class StoredFile(Base):
    __tablename__ = "stored_files"  # created by migrations/1501_storage.py
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("fil"))
    org_id: Mapped[str] = mapped_column(String(64), index=True)
    knowledge_id: Mapped[str | None] = mapped_column(String(40), index=True)  # None for a moment, while its upload is read
    backend: Mapped[str] = mapped_column(String(16))  # local | s3: where this file is, whatever new uploads use
    key: Mapped[str] = mapped_column(String(300), unique=True)  # made by Athena, never the uploaded name
    filename: Mapped[str] = mapped_column(String(300), default="")  # what the person called it, for the download
    content_type: Mapped[str] = mapped_column(String(100), default="application/octet-stream")
    size: Mapped[int] = mapped_column(Integer, default=0)
    sha256: Mapped[str] = mapped_column(String(64), default="")
    created_by: Mapped[str] = mapped_column(String(100), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
