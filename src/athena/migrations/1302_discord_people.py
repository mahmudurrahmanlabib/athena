"""Discord bot (#63): the Discord user id on each person's account, so their clicks on an approval card count as theirs."""

from __future__ import annotations

from sqlalchemy import Engine

from . import add_column, create_index


def upgrade(engine: Engine) -> None:
    add_column(engine, "users", "discord_user_id", "VARCHAR(100)")
    create_index(engine, "ix_users_discord_user_id", "users", "discord_user_id")
