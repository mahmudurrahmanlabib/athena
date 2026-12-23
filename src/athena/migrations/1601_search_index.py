"""Global search (issue #45): search_docs, its full-text index, and the triggers that keep both in step.

The database fills the index itself: every insert, change and delete on the tables below updates search_docs in the same
transaction, whichever process or bulk statement made it. Only what can be found is in there: internal notes but not
the customer's messages, drafts while they wait for approval, knowledge that isn't rejected or retired.

SQLite searches it with FTS5 (search_fts), PostgreSQL with a GIN index over athena_search_vec(). A later migration that
rebuilds one of the source tables must create its triggers again (call upgrade()).
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from .. import db_search  # noqa: F401  (the model)
from . import create_index, create_tables

TABLES = ("search_docs",)
LOCK = 1601045  # PostgreSQL: two processes starting at once take turns


@dataclass(frozen=True)
class Source:
    """One table's rows as search text. `{r}` is the row (NEW in a trigger, the table when filling the index)."""

    kind: str
    table: str
    columns: tuple[str, ...]  # a change to one of these updates the index
    title: str
    body: str = "''"
    parent: str = "NULL"
    when: str = "1 = 1"  # which rows are searchable at all

    def fill(self, expression: str, row: str) -> str:
        return expression.replace("{r}", row)

    def select(self, row: str) -> str:
        """The index row's columns, from this source row."""
        ref = f"CAST({row}.id AS VARCHAR(64))"
        return f"'{self.kind}', {ref}, {self.fill(self.parent, row)}, {self.fill(self.title, row)}, {self.fill(self.body, row)}"


def _join(*columns: str) -> str:
    return " || '\n' || ".join(f"coalesce({{r}}.{c}, '')" for c in columns)


SOURCES = (
    Source("case", "cases", ("title", "external_number", "summary", "root_cause", "resolution"), _join("title"),
           _join("id", "external_number", "summary", "root_cause", "resolution"), parent="{r}.id"),
    Source("customer", "customers", ("name", "email"), _join("name"), _join("email")),
    Source("note", "messages", ("direction", "body", "case_id"), "''", _join("body"), parent="{r}.case_id",
           when="{r}.direction = 'internal'"),
    Source("draft", "drafts", ("status", "subject", "destination", "body", "case_id"), _join("subject"),
           _join("destination", "body"), parent="{r}.case_id", when="{r}.status = 'pending'"),
    Source("incident", "incidents", ("title",), _join("title"), _join("id"), parent="{r}.id"),
    Source("resource", "incident_resources", ("resource", "incident_id"), "''", _join("resource"), parent="{r}.incident_id"),
    Source("issue", "dev_issues", ("title", "url", "case_id"), _join("title"), _join("url"), parent="{r}.case_id"),
    Source("knowledge", "knowledge", ("title", "body", "status"), _join("title"), _join("body"),
           when="{r}.status NOT IN ('rejected', 'deprecated')"),
)
_INTO = "INSERT INTO search_docs (kind, ref, parent, title, body)"
_UPDATE = "ON CONFLICT (kind, ref) DO UPDATE SET parent = excluded.parent, title = excluded.title, body = excluded.body"


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
    create_index(engine, "ix_cases_customer_id", "cases", "customer_id")  # a customer's name finds their cases
    if engine.dialect.name == "sqlite":
        with engine.begin() as conn:
            _sqlite(conn)
    else:
        _postgresql(engine)


def _backfill(conn: Connection, source: Source) -> None:
    """Everything already there. After the triggers exist, so a row written meanwhile is never missed or overwritten."""
    conn.execute(text(f"{_INTO} SELECT {source.select(source.table)} FROM {source.table} "
                      f"WHERE {source.fill(source.when, source.table)} ON CONFLICT (kind, ref) DO NOTHING"))


def _sqlite(conn: Connection) -> None:
    conn.execute(text("CREATE VIRTUAL TABLE IF NOT EXISTS search_fts USING fts5("
                      "title, body, content='search_docs', content_rowid='id', tokenize='unicode61')"))
    add = "INSERT INTO search_fts (rowid, title, body) VALUES (NEW.id, NEW.title, NEW.body);"
    drop = "INSERT INTO search_fts (search_fts, rowid, title, body) VALUES ('delete', OLD.id, OLD.title, OLD.body);"
    for name, event, body in (("ai", "INSERT", add), ("ad", "DELETE", drop), ("au", "UPDATE OF title, body", drop + " " + add)):
        conn.execute(text(f"CREATE TRIGGER IF NOT EXISTS search_docs_{name} AFTER {event} ON search_docs BEGIN {body} END"))
    for s in SOURCES:
        gone = f"DELETE FROM search_docs WHERE kind = '{s.kind}' AND ref = CAST(OLD.id AS VARCHAR(64))"
        put = f"{_INTO} SELECT {s.select('NEW')} WHERE {s.fill(s.when, 'NEW')} {_UPDATE}"
        for name, event, body in (("ai", "INSERT", f"{put};"), ("ad", "DELETE", f"{gone};"),
                                  ("au", f"UPDATE OF {', '.join(s.columns)}",
                                   f"{gone} AND NOT ({s.fill(s.when, 'NEW')}); {put};")):
            conn.execute(text(f"CREATE TRIGGER IF NOT EXISTS search_{s.kind}_{name} AFTER {event} ON {s.table} BEGIN {body} END"))
        _backfill(conn, s)


# Words as SQLite's index sees them: punctuation separates, so "priya@example.com" is three words in a row on both.
# The typographic marks are listed because a database with the C locale counts every character beyond ASCII as a letter.
# Cut at 100,000 characters: PostgreSQL refuses a row whose word list passes 1 MB.
PG_VECTOR = r"""
CREATE OR REPLACE FUNCTION athena_search_vec(t text) RETURNS tsvector LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $fn$
  SELECT to_tsvector('pg_catalog.simple'::regconfig,
                     translate(left(t, 100000), '!"#$%&''()*+,-./:;<=>?@[\]^_`{|}~“”„‘’‚«»‹›–—…·•¿¡' || chr(160), repeat(' ', 50)))
$fn$"""


def _pg_trigger_function(s: Source) -> str:
    gone = f"DELETE FROM search_docs WHERE kind = '{s.kind}' AND ref = CAST(OLD.id AS VARCHAR(64))"
    put = f"{_INTO} SELECT {s.select('NEW')} WHERE {s.fill(s.when, 'NEW')} {_UPDATE}"
    return f"""
CREATE OR REPLACE FUNCTION athena_search_{s.kind}() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
  IF TG_OP = 'DELETE' THEN
    {gone};
    RETURN NULL;
  END IF;
  IF TG_OP = 'UPDATE' THEN
    {gone} AND NOT ({s.fill(s.when, 'NEW')});
  END IF;
  {put};
  RETURN NULL;
END
$fn$"""


def pg_functions() -> list[str]:
    """The functions the index and the triggers call. A dump of tables has the triggers but no functions, so a restore
    makes these first (postgres_tools.restore)."""
    return [PG_VECTOR, *(_pg_trigger_function(s) for s in SOURCES)]


def _postgresql(engine: Engine) -> None:
    def locked(conn: Connection) -> None:
        conn.execute(text("SELECT pg_advisory_xact_lock(:n)"), {"n": LOCK})

    with engine.begin() as conn:
        locked(conn)
        conn.exec_driver_sql(PG_VECTOR.replace("%", "%%") if engine.dialect.paramstyle in ("format", "pyformat") else PG_VECTOR)
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_search_docs_vec ON search_docs "
                          "USING GIN (athena_search_vec(title || ' ' || body))"))
    for s in SOURCES:  # one transaction each, so no more than one busy table is locked at a time
        with engine.begin() as conn:
            locked(conn)
            conn.execute(text(_pg_trigger_function(s)))
            there = conn.execute(text("SELECT 1 FROM pg_trigger WHERE tgname = :n AND tgrelid = CAST(:t AS regclass)"),
                                 {"n": f"search_{s.kind}", "t": s.table}).first()
            if there is None:
                conn.execute(text(f"CREATE TRIGGER search_{s.kind} AFTER INSERT OR DELETE OR UPDATE OF {', '.join(s.columns)} "
                                  f"ON {s.table} FOR EACH ROW EXECUTE FUNCTION athena_search_{s.kind}()"))
            _backfill(conn, s)
