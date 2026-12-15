"""Round 11: indexes for the tables that only grow (plan 021).

- audit_events (org_id, action, created_at): the reply numbers read one kind of event over a time window; without it
  that is a scan of the whole audit log, which is never pruned.
- cases (created_at) and messages (created_at): "new today" and other counts over a time window.

Cheap at today's size; they keep those reads quick as the tables grow. Safe to run twice (CREATE INDEX IF NOT EXISTS).
"""

from sqlalchemy.engine import Engine

from . import create_index


def upgrade(engine: Engine) -> None:
    create_index(engine, "ix_audit_events_action_at", "audit_events", "org_id", "action", "created_at")
    create_index(engine, "ix_cases_created_at", "cases", "created_at")
    create_index(engine, "ix_messages_created_at", "messages", "created_at")
