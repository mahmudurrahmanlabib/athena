"""Phase 2 §6: reviewers' edits to drafts, for learning style, saved replies, and corrections."""

from sqlalchemy.engine import Engine

from . import create_tables

TABLES = ("draft_edits",)


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
