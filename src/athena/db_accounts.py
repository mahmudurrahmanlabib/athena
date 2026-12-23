"""Accounts (PRD R15): the people who sign in, their sessions, and every sign-in attempt.

Tables are created by migrations/0301_accounts.py. The service that uses them is accounts.py.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, now


class User(Base):
    """One person. Admins create them (there is no sign-up); reviewers in athena.yaml are copied in once at startup."""

    __tablename__ = "users"
    # Approvals and the audit log name people by this id, so it never changes. Copied reviewers keep their yaml id.
    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    email: Mapped[str | None] = mapped_column(String(320), unique=True)  # lowercase; None for a copied reviewer without one
    name: Mapped[str] = mapped_column(String(200), default="")
    role: Mapped[str] = mapped_column(String(32), default="engineer")  # identity.ROLES
    max_level: Mapped[int] = mapped_column(Integer, default=3)  # highest level they may approve, within their role's cap
    password_hash: Mapped[str | None] = mapped_column(String(300))  # argon2id; None: can't sign in with a password yet
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=True)
    password_changed_at: Mapped[datetime | None] = mapped_column(DateTime)
    slack_user_id: Mapped[str | None] = mapped_column(String(100), index=True)
    mattermost_user_id: Mapped[str | None] = mapped_column(String(100), index=True)
    telegram_id: Mapped[str | None] = mapped_column(String(32), index=True)
    discord_user_id: Mapped[str | None] = mapped_column(String(100), index=True)
    github_login: Mapped[str | None] = mapped_column(String(100))
    totp_secret: Mapped[str | None] = mapped_column(Text)  # encrypted with the server key (secretbox)
    totp_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    totp_last_step: Mapped[int] = mapped_column(Integer, default=0)  # the last code's time step, so it can't be reused
    disabled: Mapped[bool] = mapped_column(Boolean, default=False)
    source: Mapped[str] = mapped_column(String(32), default="console")  # console | api | cli | athena.yaml
    created_by: Mapped[str] = mapped_column(String(100), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime)
    # Added by migrations/0501_people.py.
    temp_password_at: Mapped[datetime | None] = mapped_column(DateTime)  # when the current temporary password was made
    profile: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=dict)  # profile.Profile: hours, auto-send, avatar


class UserSession(Base):
    """A signed-in browser or client. Only the token's SHA-256 is stored."""

    __tablename__ = "user_sessions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # sha256(token) hex
    user_id: Mapped[str] = mapped_column(String(100), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    ip: Mapped[str] = mapped_column(String(64), default="")
    user_agent: Mapped[str] = mapped_column(String(300), default="")
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime)


class LoginEvent(Base):
    """Every sign-in attempt, good or bad: the login audit log, and what the rate limit counts."""

    __tablename__ = "login_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(320), default="", index=True)  # as typed, lowercased
    user_id: Mapped[str | None] = mapped_column(String(100), index=True)
    ip: Mapped[str] = mapped_column(String(64), default="", index=True)
    user_agent: Mapped[str] = mapped_column(String(300), default="")
    success: Mapped[bool] = mapped_column(Boolean, default=False)
    # ok | bad_credentials | disabled | otp_required | bad_otp | rate_limited | logout | password_changed
    reason: Mapped[str] = mapped_column(String(32), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)


class ProjectMember(Base):
    """A person assigned to a project (a product) directly by an Admin. Teams are a shortcut on top of this."""

    __tablename__ = "project_members"  # created by migrations/0501_people.py
    product_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(100), primary_key=True, index=True)
    added_by: Mapped[str] = mapped_column(String(100), default="")
    added_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class InboxMember(Base):
    """An inbox (a connector by name) a person works. A person with none works every inbox of their projects."""

    __tablename__ = "inbox_members"  # created by migrations/0501_people.py
    user_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    connector: Mapped[str] = mapped_column(String(100), primary_key=True, index=True)
    added_by: Mapped[str] = mapped_column(String(100), default="")
    added_at: Mapped[datetime] = mapped_column(DateTime, default=now)
