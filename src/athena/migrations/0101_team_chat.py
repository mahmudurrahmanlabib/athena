"""Phase 1, team chat: the people who opted in to Athena's DMs (team_members), and their daily quests (quest_log)."""

from sqlalchemy.engine import Engine

from . import create_tables

TABLES = ("team_members", "quest_log")


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
