"""Phase 4, VIP and risk flags (PRD R22): case_flags, one row per case and flag type."""

from sqlalchemy.engine import Engine

from . import create_tables

TABLES = ("case_flags",)


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
