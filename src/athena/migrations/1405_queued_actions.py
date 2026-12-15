"""Sprint task E (issue #98): queued_actions, the work held for the next person on shift while Athena is alone (queue.py).

`downgrade` is never run on start; it rolls this one table back by hand (Athena has no down migrations) and forgets that
it ran, so the next start creates the table again.
"""

from sqlalchemy import text
from sqlalchemy.engine import Engine

from .. import db_queue  # noqa: F401  (the models)
from . import create_tables

TABLES = ("queued_actions",)


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)


def downgrade(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS queued_actions"))  # its indexes go with it
        conn.execute(text("DELETE FROM schema_migrations WHERE id = '1405_queued_actions'"))
