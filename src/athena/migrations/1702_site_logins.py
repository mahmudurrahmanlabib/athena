"""Issue #49, phase 2: the logins Athena's browser signs in to sites with (db_site_logins.py)."""

from sqlalchemy.engine import Engine

from .. import db_site_logins  # noqa: F401  (the model)
from . import create_tables

TABLES = ("site_logins",)


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
