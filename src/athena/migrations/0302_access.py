"""Phase 3, per-team access (PRD R18): teams, team_users, team_products, product_levels."""

from sqlalchemy.engine import Engine

from .. import db_access  # noqa: F401  (the models)
from . import create_tables

TABLES = ("teams", "team_users", "team_products", "product_levels")


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
