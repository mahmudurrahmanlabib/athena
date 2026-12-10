"""Redesign, auto-send: the replies Athena sends for a person after a 60-second delay (autosend.py)."""

from sqlalchemy.engine import Engine

from .. import db_autosend  # noqa: F401  (the model)
from . import create_tables

TABLES = ("auto_sends",)


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
