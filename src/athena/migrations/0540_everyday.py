"""Redesign, everyday pages: knowledge versions (edit with history, changes proposed for a lead) and a person's calendars
(private iCal addresses and the single events read from them)."""

from sqlalchemy.engine import Engine

from .. import db_everyday  # noqa: F401  (the models)
from . import create_tables

TABLES = ("knowledge_versions", "calendar_sources", "calendar_events")


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
