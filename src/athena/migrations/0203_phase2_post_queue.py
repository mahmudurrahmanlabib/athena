"""Phase 2 §3: the queue of approved marketplace answers a person posts by hand."""

from sqlalchemy.engine import Engine

from . import create_tables

TABLES = ("post_queue",)


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
