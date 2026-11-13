"""Tables for routine work at set levels (PRD R10): n8n workflow tools and per-product action levels.
Created by migrations/0402_routine_work.py."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, new_id, now


class N8nTool(Base):
    """An n8n webhook workflow registered as an Athena tool. Secrets stay in the environment: only the variable's name
    is stored here."""

    __tablename__ = "n8n_tools"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("n8n"))
    org_id: Mapped[str] = mapped_column(String(64), index=True)
    name: Mapped[str] = mapped_column(String(60), unique=True)  # the tool is n8n_<name>
    description: Mapped[str] = mapped_column(Text, default="")
    input_schema: Mapped[dict[str, Any]] = mapped_column(default=dict)
    url: Mapped[str] = mapped_column(String(500))
    level: Mapped[int] = mapped_column(Integer, default=3)
    changes_customer_data: Mapped[bool] = mapped_column(Boolean, default=False)  # refunds, licences: at least L4
    product_id: Mapped[str | None] = mapped_column(String(40), index=True)  # None: any product
    auth_header: Mapped[str | None] = mapped_column(String(100))  # e.g. X-N8N-Token (n8n's Header Auth)
    secret_env: Mapped[str | None] = mapped_column(String(100))  # the env var holding that header's value
    timeout_seconds: Mapped[float] = mapped_column(default=30.0)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[str] = mapped_column(String(100), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)


class ProductActionLevel(Base):
    """A lead's override of one action's autonomy level for one product."""

    __tablename__ = "product_action_levels"
    __table_args__ = (UniqueConstraint("product_id", "action", name="uq_product_action_level"),)
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("lvl"))
    product_id: Mapped[str] = mapped_column(String(40), index=True)
    action: Mapped[str] = mapped_column(String(120))  # a tool name, or draft:<kind>
    level: Mapped[int] = mapped_column(Integer)
    note: Mapped[str] = mapped_column(Text, default="")
    updated_by: Mapped[str] = mapped_column(String(100), default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)
