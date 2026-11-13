"""Phase 3, accounts (PRD R15): users, their sessions, and the login audit log."""

from sqlalchemy.engine import Engine

from .. import db_accounts  # noqa: F401  (the models)
from . import create_tables

TABLES = ("users", "user_sessions", "login_events")


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
