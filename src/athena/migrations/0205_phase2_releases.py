"""Phase 2 §5: releases matched against cases, and per-release readiness checklists."""

from sqlalchemy.engine import Engine

from . import create_tables

TABLES = ("releases", "release_checklists")


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
