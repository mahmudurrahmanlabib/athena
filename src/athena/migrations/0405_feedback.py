"""Phase 4, customer feedback (PRD R21): csat_responses (one survey per case) and review_invites (one per closed case)."""

from sqlalchemy.engine import Engine

from . import create_tables

TABLES = ("csat_responses", "review_invites")


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
