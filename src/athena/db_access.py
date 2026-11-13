"""Per-team access (PRD R18): teams, who is in them, which products they own, and per-product approval levels.

Tables are created by migrations/0302_access.py. The service that uses them is access.py.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, new_id, now


class Team(Base):
    __tablename__ = "teams"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("team"))
    slug: Mapped[str] = mapped_column(String(100), unique=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    created_by: Mapped[str] = mapped_column(String(100), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class TeamUser(Base):
    __tablename__ = "team_users"
    team_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(100), primary_key=True, index=True)
    added_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class TeamProduct(Base):
    """A team owns a product: its people see that product's cases, customers, knowledge, metrics and approvals."""

    __tablename__ = "team_products"
    team_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    product_id: Mapped[str] = mapped_column(String(40), primary_key=True, index=True)
    added_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class ProductLevel(Base):
    """On one product, a person or a team may approve up to a different level than usual (still within the role's cap).
    A person's own row wins over their teams' rows; across teams the highest counts."""

    __tablename__ = "product_levels"
    __table_args__ = (UniqueConstraint("product_id", "subject", name="uq_product_level_subject"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    product_id: Mapped[str] = mapped_column(String(40), index=True)
    subject: Mapped[str] = mapped_column(String(160))  # "user:<id>" or "team:<id>"
    max_level: Mapped[int] = mapped_column(Integer)
    created_by: Mapped[str] = mapped_column(String(100), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
