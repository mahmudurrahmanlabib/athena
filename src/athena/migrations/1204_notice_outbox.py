"""Round 11: the team notice outbox (db_notices.py). A notice that a team channel refused waits here and is tried
again, instead of being lost."""

from sqlalchemy.engine import Engine

from .. import db_notices  # noqa: F401  (the model)
from . import create_tables

TABLES = ("notices",)


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
