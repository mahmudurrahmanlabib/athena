"""Remote MCP (PRD R17): OAuth clients, consent requests, authorization codes and tokens.

Codes and tokens are stored as SHA-256 hashes; a client secret from dynamic registration is encrypted with the server
key. Created by migrations/0304_remote_mcp.py. The service is remote_mcp.py.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, now


class OAuthClient(Base):
    """A registered MCP client (claude.ai, Claude Desktop, Claude Code, ...): RFC 7591 metadata."""

    __tablename__ = "oauth_clients"
    client_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    info: Mapped[dict[str, Any]] = mapped_column(default=dict)  # OAuthClientInformationFull without the secret
    secret: Mapped[str | None] = mapped_column(Text)  # secretbox-encrypted client_secret, if it has one
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class OAuthRequest(Base):
    """An /authorize request waiting for the person to sign in and consent."""

    __tablename__ = "oauth_requests"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    client_id: Mapped[str] = mapped_column(String(100))
    params: Mapped[dict[str, Any]] = mapped_column(default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    used: Mapped[bool] = mapped_column(Boolean, default=False)


class OAuthCode(Base):
    __tablename__ = "oauth_codes"
    code_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    client_id: Mapped[str] = mapped_column(String(100), index=True)
    user_id: Mapped[str] = mapped_column(String(100))
    grant_id: Mapped[str] = mapped_column(String(40), index=True)  # tokens issued from this code share it
    params: Mapped[dict[str, Any]] = mapped_column(default=dict)  # scopes, code_challenge, redirect_uri, resource
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    used_at: Mapped[datetime | None] = mapped_column(DateTime)


class OAuthToken(Base):
    __tablename__ = "oauth_tokens"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))  # access | refresh
    client_id: Mapped[str] = mapped_column(String(100), index=True)
    user_id: Mapped[str] = mapped_column(String(100), index=True)
    grant_id: Mapped[str] = mapped_column(String(40), index=True)  # one sign-in's tokens, revoked together
    scopes: Mapped[list[Any]] = mapped_column(default=list)
    resource: Mapped[str | None] = mapped_column(String(500))
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
