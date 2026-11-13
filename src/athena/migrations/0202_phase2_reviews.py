"""Phase 2 §2: review tasks for knowledge whose source page changed or disappeared (PRD R7)."""

from sqlalchemy.engine import Engine

from . import create_tables

TABLES = ("knowledge_reviews",)


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
