"""Plan 031: each person's own Slack user token for their own chat (slack_people.py)."""

from sqlalchemy.engine import Engine

from .. import slack_people  # noqa: F401  (the model)
from . import create_tables

TABLES = ("slack_people",)


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
