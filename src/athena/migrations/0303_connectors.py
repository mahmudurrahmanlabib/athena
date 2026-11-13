"""Phase 3, setup from the UI (PRD R1): connectors with encrypted secrets."""

from sqlalchemy.engine import Engine

from .. import db_connectors  # noqa: F401  (the model)
from . import create_tables

TABLES = ("connectors",)


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
