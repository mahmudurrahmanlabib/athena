"""Redesign, routines: goals per project, measured from records (goals.py)."""

from sqlalchemy.engine import Engine

from .. import db_goals  # noqa: F401  (the model)
from . import create_tables

TABLES = ("goals",)


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
