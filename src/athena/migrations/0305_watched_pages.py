"""Phase 3 §4, change detection (PRD R4): pages the built-in webwatch connector checks, managed from the console."""

from sqlalchemy.engine import Engine

from .. import db_watch  # noqa: F401  (the model)
from . import create_tables

TABLES = ("watched_pages",)


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
