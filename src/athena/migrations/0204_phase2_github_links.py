"""Phase 2 §4: per-person GitHub links for filing issues as yourself."""

from sqlalchemy.engine import Engine

from . import create_tables

TABLES = ("github_links",)


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
