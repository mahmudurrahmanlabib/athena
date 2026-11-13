"""Connectors set up from the UI (PRD R1): their settings, and their secrets encrypted with the server key.

Created by migrations/0303_connectors.py. The service is connector_store.py.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, new_id, now


class ConnectorRecord(Base):
    __tablename__ = "connectors"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("con"))
    name: Mapped[str] = mapped_column(String(64), unique=True)
    type: Mapped[str] = mapped_column(String(64))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    settings: Mapped[dict[str, Any]] = mapped_column(default=dict)  # everything that isn't a secret
    secrets: Mapped[str | None] = mapped_column(Text)  # secretbox-encrypted JSON of the secret settings
    owner_user_id: Mapped[str | None] = mapped_column(String(100), index=True)  # a personal connector (PRD R18)
    shared_with_team_id: Mapped[str | None] = mapped_column(String(40))
    product_id: Mapped[str | None] = mapped_column(String(40))  # the product a customer channel belongs to
    created_by: Mapped[str] = mapped_column(String(100), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)
