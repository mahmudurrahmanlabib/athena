"""Sprint task D (issue #97): the model-call ledger, one row per model call with its cost (ledger.py)."""

from sqlalchemy.engine import Engine

from .. import db_ledger  # noqa: F401  (the models)
from . import create_tables

TABLES = ("model_calls",)


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
