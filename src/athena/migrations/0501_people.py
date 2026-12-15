"""Redesign, people and projects: a profile on each account (hours, auto-send choice, photo), when a temporary
password was made (it expires unused), and direct project and inbox assignment per person."""

from sqlalchemy.engine import Engine

from .. import db_accounts  # noqa: F401  (the models)
from . import add_column, create_tables

TABLES = ("project_members", "inbox_members")


def upgrade(engine: Engine) -> None:
    add_column(engine, "users", "temp_password_at", "TIMESTAMP")
    add_column(engine, "users", "profile", "JSON")
    create_tables(engine, *TABLES)
