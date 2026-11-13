"""Numbered schema migrations, run by Database.create_all() on every start.

Files are named NNNN_what.py and run in order, once per database (recorded in `schema_migrations`):
- 00xx: the base schema and the shared contracts every phase builds on
- 01xx: Phase 1 (team chat), 02xx: Phase 2, and so on, so phases built in parallel don't collide

Each file defines:
- TABLES: the tables it creates. create_all() leaves those to it instead of creating them up front.
- upgrade(engine): the change itself. It must be safe to run twice, because `athena serve` and `athena acp` can start
  against one database at the same moment. Use the helpers below, which tolerate that race.
"""

from __future__ import annotations

import importlib
import logging
import pkgutil
import re
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING

from sqlalchemy import inspect, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError

if TYPE_CHECKING:
    from ..db import Database

log = logging.getLogger("athena.migrations")

_NAME = re.compile(r"^(\d{4})_[a-z0-9_]+$")


@dataclass(frozen=True)
class Migration:
    id: str
    module: ModuleType

    @property
    def tables(self) -> tuple[str, ...]:
        return tuple(getattr(self.module, "TABLES", ()))

    def upgrade(self, engine: Engine) -> None:
        self.module.upgrade(engine)


def discover() -> list[Migration]:
    names = sorted(m.name for m in pkgutil.iter_modules([str(Path(__file__).parent)]) if _NAME.match(m.name))
    numbers = [_NAME.match(n).group(1) for n in names]  # type: ignore[union-attr]
    clash = sorted({n for n in numbers if numbers.count(n) > 1})
    if clash:
        raise RuntimeError(f"two migrations share the number {', '.join(clash)}; renumber one of them")
    return [Migration(n, importlib.import_module(f"{__name__}.{n}")) for n in names]


def owned_tables() -> set[str]:
    return {t for m in discover() for t in m.tables}


def run(db: Database) -> list[str]:
    """Apply the migrations this database hasn't had. Returns their ids."""
    from ..db import SchemaMigration

    with db.session() as s:
        done = set(s.scalars(select(SchemaMigration.id)))
    applied = []
    for m in discover():
        if m.id in done:
            continue
        m.upgrade(db.engine)
        try:
            with db.session() as s:
                s.add(SchemaMigration(id=m.id))
        except IntegrityError:
            pass  # another process ran it at the same time
        log.info("applied migration %s", m.id)
        applied.append(m.id)
    return applied


# ----- helpers for migration files --------------------------------------------------


def _already(e: Exception) -> bool:
    msg = str(e).lower()
    return "already exists" in msg or "duplicate column" in msg


def create_tables(engine: Engine, *names: str) -> None:
    """Create tables (and their indexes) from the models in db.py, if they don't exist yet."""
    from ..db import Base

    for name in names:
        try:
            with engine.begin() as conn:
                Base.metadata.tables[name].create(conn, checkfirst=True)
        except (OperationalError, ProgrammingError) as e:
            if not _already(e):
                raise


def add_column(engine: Engine, table: str, column: str, ddl: str) -> None:
    """ALTER TABLE ... ADD COLUMN, unless the column is there already."""
    if column in {c["name"] for c in inspect(engine).get_columns(table)}:
        return
    try:
        with engine.begin() as conn:
            conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))
    except (OperationalError, ProgrammingError) as e:
        if not _already(e):
            raise


def create_index(engine: Engine, name: str, table: str, *columns: str) -> None:
    with engine.begin() as conn:
        conn.execute(text(f"CREATE INDEX IF NOT EXISTS {name} ON {table} ({', '.join(columns)})"))
