"""Phase 4, routine work at set levels (PRD R10): n8n_tools and product_action_levels."""

from sqlalchemy.engine import Engine

from . import create_tables

TABLES = ("n8n_tools", "product_action_levels")


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
