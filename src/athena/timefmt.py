"""Small time helpers several modules share. The database keeps naive UTC; pages and APIs show ISO with a Z or words.

Modules whose wording or edge cases differ on purpose keep their own: overview.ago (seconds, "never"), morning.ago,
inbox_stats.ago_words, web/knowledge.ago, and the two greetings in morning.py and overview.py.
"""

from __future__ import annotations

from datetime import UTC, datetime

from .db import now


def aware(at: datetime) -> datetime:
    """A naive time as UTC; an aware one as it is."""
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def naive_utc(at: datetime) -> datetime:
    """An aware time as naive UTC, the way the database keeps it; a naive one as it is."""
    return at.astimezone(UTC).replace(tzinfo=None) if at.tzinfo else at


def iso_z(value: datetime | None) -> str | None:
    """ISO-8601 for browsers: a naive (UTC) time gets a Z, an aware one keeps its offset."""
    if not value:
        return None
    return value.isoformat() + "Z" if value.tzinfo is None else value.isoformat()


def iso_minutes(value: datetime | None) -> str | None:
    """ISO-8601 to the minute, for the model's tools and logs."""
    return value.isoformat(timespec="minutes") if value else None


def ago(at: datetime | None) -> str:
    """'just now', '12 min ago', '3 h ago', 'yesterday', '4 days ago' for a naive-UTC time; '' for none."""
    if not at:
        return ""
    minutes = int((now() - at).total_seconds() // 60)
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes} min ago"
    if minutes < 24 * 60:
        return f"{minutes // 60} h ago"
    days = minutes // (24 * 60)
    return "yesterday" if days == 1 else f"{days} days ago"
