"""Phase 4, tech and vulnerability watch (PRD R14): vuln_items, one row per advisory checked against a product's package."""

from sqlalchemy.engine import Engine

from . import create_tables

TABLES = ("vuln_items",)


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
