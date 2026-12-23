"""Issue #47: the original files of knowledge uploads, in the data folder or an S3-compatible bucket (storage.py)."""

from sqlalchemy.engine import Engine

from .. import db_storage  # noqa: F401  (the models)
from . import create_tables

TABLES = ("stored_files",)


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
