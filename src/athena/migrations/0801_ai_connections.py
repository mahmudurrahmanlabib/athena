"""Redesign round 4, personal AI: each person's own Claude Code or Codex connection (ai_connections.py)."""

from sqlalchemy.engine import Engine

from .. import ai_connections  # noqa: F401  (the model)
from . import create_tables

TABLES = ("ai_connections",)


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
