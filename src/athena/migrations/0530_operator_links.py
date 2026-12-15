"""Redesign, agent onboarding: a person's own identity on a connector (their Crisp operator, their Slack member)."""

from sqlalchemy.engine import Engine

from .. import agent_setup  # noqa: F401  (the model)
from . import create_tables

TABLES = ("operator_links",)


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
