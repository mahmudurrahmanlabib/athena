"""Goals per project (design 07b, "Goals and quests"). Created by migrations/0520_goals.py."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Float, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, new_id, now


class Goal(Base):
    """What good looks like for one project, measured from records (goals.METRICS). The model writes none of it."""

    __tablename__ = "goals"
    __table_args__ = (UniqueConstraint("org_id", "product_id", "metric", name="uq_goal_metric_per_project"),)
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("goal"))
    org_id: Mapped[str] = mapped_column(String(64), index=True)
    product_id: Mapped[str] = mapped_column(String(40), index=True)  # products.id: a goal belongs to one project
    metric: Mapped[str] = mapped_column(String(40))  # a key of goals.METRICS
    target: Mapped[float] = mapped_column(Float)  # in the metric's unit; counts are per week (scaled to longer periods)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[str] = mapped_column(String(100), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_by: Mapped[str] = mapped_column(String(100), default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)
