"""Rules the team taught Athena, for replies and for tickets she leaves alone (db_rules.py, rules.py)."""

from sqlalchemy.engine import Engine

from .. import db_rules  # noqa: F401  (the model)
from . import create_tables

TABLES = ("team_rules",)


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
