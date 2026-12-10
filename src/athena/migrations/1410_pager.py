"""Sprint task J (issue #99): pages, the L5 call or pager that reaches a person urgently (connectors/pager.py)."""

from sqlalchemy.engine import Engine

from .. import db_pager  # noqa: F401  (the models)
from . import create_tables

TABLES = ("pages",)


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
