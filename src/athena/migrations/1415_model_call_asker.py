"""Sprint task O (issue #110): who asked for a model call, so a person's asks can be counted in dollars (ledger.py)."""

from sqlalchemy.engine import Engine

from . import add_column, create_index


def upgrade(engine: Engine) -> None:
    add_column(engine, "model_calls", "asker", "VARCHAR(100)")
    create_index(engine, "ix_model_calls_asker", "model_calls", "asker")
