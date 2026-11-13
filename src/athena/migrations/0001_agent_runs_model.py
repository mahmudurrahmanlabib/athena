"""agent_runs.model: which provider and model ran each run (added with per-chat model choice)."""

from sqlalchemy.engine import Engine

from . import add_column

TABLES: tuple[str, ...] = ()


def upgrade(engine: Engine) -> None:
    add_column(engine, "agent_runs", "model", "VARCHAR(160) NOT NULL DEFAULT ''")
