"""Redesign round 5: each person's own FreeScout sign-in for the team's freescout-mcp (freescout_people.py)."""

from sqlalchemy.engine import Engine

from .. import freescout_people  # noqa: F401  (the model)
from . import create_tables

TABLES = ("freescout_people",)


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
