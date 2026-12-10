"""Sprint task N (issue #109): eval cases, rejected and edited drafts kept for replay (evals.py)."""

from sqlalchemy.engine import Engine

from .. import db_evals  # noqa: F401  (the models)
from . import create_tables

TABLES = ("eval_cases",)


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
