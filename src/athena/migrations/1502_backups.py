"""Issue #48: the backups Athena makes on a schedule or on demand (backups.py)."""

from sqlalchemy.engine import Engine

from .. import db_backups  # noqa: F401  (the models)
from . import create_tables

TABLES = ("backups",)


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
