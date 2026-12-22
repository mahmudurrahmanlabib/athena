"""Attachments: pictures kept with a case (today: the browser's screenshots). The file itself is under `data_dir`
(attachments.py); this row says whose case it is, what it shows and who made it. Created by migrations/1701_attachments.py."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, new_id, now


class Attachment(Base):
    """One file on a case. Only people who can see the case can open it, and nothing sends it anywhere by itself."""

    __tablename__ = "attachments"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("att"))
    org_id: Mapped[str] = mapped_column(String(64), index=True)
    case_id: Mapped[str] = mapped_column(String(40), index=True)
    run_id: Mapped[str | None] = mapped_column(String(40))
    kind: Mapped[str] = mapped_column(String(20), default="screenshot")
    key: Mapped[str] = mapped_column(String(300))  # where the file is (attachments.files)
    content_type: Mapped[str] = mapped_column(String(80), default="image/png")
    size: Mapped[int] = mapped_column(Integer, default=0)
    sha256: Mapped[str] = mapped_column(String(64), default="")
    caption: Mapped[str] = mapped_column(Text, default="")
    source_url: Mapped[str] = mapped_column(Text, default="")  # the page, with secrets in its address hidden
    created_by: Mapped[str] = mapped_column(String(100), default="athena")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
