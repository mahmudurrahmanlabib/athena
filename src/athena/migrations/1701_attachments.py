"""Issue #49: attachments, the screenshots Athena's browser keeps with a case (db_attachments.py)."""

from sqlalchemy.engine import Engine

from .. import db_attachments  # noqa: F401  (the model)
from . import create_tables

TABLES = ("attachments",)


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
