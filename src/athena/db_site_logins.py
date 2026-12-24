"""Site logins: user names and passwords Athena's browser signs in with (site_logins.py). The password and the two-factor key are
encrypted with the server key (secretbox). Created by migrations/1702_site_logins.py."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, new_id, now


class SiteLogin(Base):
    """One account on one site. Everyone's, one product's, or one person's (and a team they share it with)."""

    __tablename__ = "site_logins"
    __table_args__ = (UniqueConstraint("org_id", "key", name="uq_site_logins_key"),)
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("login"))
    org_id: Mapped[str] = mapped_column(String(64), index=True)
    name: Mapped[str] = mapped_column(String(80))
    key: Mapped[str] = mapped_column(String(80))  # the name in lower case: how a run asks for it
    login_url: Mapped[str] = mapped_column(Text)
    username: Mapped[str] = mapped_column(String(300), default="")
    secrets: Mapped[str] = mapped_column(Text)  # {"password", "totp"}, encrypted
    allowed_domains: Mapped[list[Any]] = mapped_column(JSON, default=list)
    owner_user_id: Mapped[str | None] = mapped_column(String(100), index=True)
    shared_with_team_id: Mapped[str | None] = mapped_column(String(40))
    product_id: Mapped[str | None] = mapped_column(String(40))
    code_step: Mapped[int] = mapped_column(Integer, default=0)  # the last code's time step: a site refuses a code it has seen
    refusals: Mapped[int] = mapped_column(Integer, default=0)  # in a row; a few, and it waits for an Admin
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_problem: Mapped[str] = mapped_column(Text, default="")  # "" when the last sign-in worked
    created_by: Mapped[str] = mapped_column(String(100), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)
