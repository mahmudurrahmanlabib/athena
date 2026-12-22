"""Sprint task M (issue #108): indexes for the metrics, which read a time window of tables that only grow.

Drafts, approvals, sent messages and pages by when they happened, and the audit log by who acted (the off-hours
automatic actions). Without them each scrape of /metrics would read those tables from end to end. Safe to run twice.
"""

from sqlalchemy.engine import Engine

from . import create_index


def upgrade(engine: Engine) -> None:
    create_index(engine, "ix_drafts_created_at", "drafts", "created_at")
    create_index(engine, "ix_approvals_created_at", "approvals", "created_at")
    create_index(engine, "ix_outbound_sent_at", "outbound", "sent_at")
    create_index(engine, "ix_pages_created_at", "pages", "created_at")
    create_index(engine, "ix_audit_events_actor_at", "audit_events", "org_id", "actor", "created_at")
