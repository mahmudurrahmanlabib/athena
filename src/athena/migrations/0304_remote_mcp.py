"""Phase 3, bring your own Claude (PRD R17): OAuth clients, consent requests, codes and tokens for the remote MCP server."""

from sqlalchemy.engine import Engine

from .. import db_mcp  # noqa: F401  (the models)
from . import create_tables

TABLES = ("oauth_clients", "oauth_requests", "oauth_codes", "oauth_tokens")


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
