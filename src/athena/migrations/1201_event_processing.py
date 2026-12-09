"""Round 11: an incoming event is done only once it was handled (events.py).

- events.processed_at: when intake finished handling the event. Empty while it hasn't: a failed attempt, or one cut
  short by a restart. Those are retried on the next ticks, and a redelivery of the same event is handled rather than
  skipped as a duplicate.
- events.attempts, events.last_error: how often handling failed, and why the last time. After five attempts Athena
  stops retrying and Health says so.

Every event already recorded counts as handled (it was, or it was lost long ago), so nothing old is replayed. Safe to
run twice: the second run finds every row marked already. Only events recorded before this migration started are
marked: `serve` and `acp` can migrate one database at once, and the first to finish may already be taking in new events
that must still be handled.
"""

from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.engine import Engine

from . import add_column, create_index


def upgrade(engine: Engine) -> None:
    cutoff = datetime.now(UTC).replace(tzinfo=None)  # naive UTC, like events.created_at
    add_column(engine, "events", "processed_at", "TIMESTAMP")
    add_column(engine, "events", "attempts", "INTEGER DEFAULT 0")
    add_column(engine, "events", "last_error", "VARCHAR(500)")
    create_index(engine, "ix_events_processed_at", "events", "processed_at")
    with engine.begin() as conn:
        conn.execute(text("UPDATE events SET processed_at = created_at WHERE processed_at IS NULL AND created_at < :cutoff"),
                     {"cutoff": cutoff})
        conn.execute(text("UPDATE events SET attempts = 0 WHERE attempts IS NULL"))
