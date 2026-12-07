"""Issue #78: managed inbound webhook endpoints and their delivery log."""

from sqlalchemy.engine import Engine

from .. import db_inbound  # noqa: F401  (the models)
from . import create_tables

TABLES = ("webhook_endpoints", "webhook_deliveries")


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
