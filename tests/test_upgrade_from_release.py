"""An upgrade from a real earlier release (plan 009). Production upgrades rewrite data in place (role renames, the
knowledge base per product, the waiting clock), so this loads a database made by an earlier version and opens it with
today's code, the way a deploy does.

tests/fixtures/athena-v0.2.sql is a `sqlite3 .dump` of a database created and seeded by commit 2dd5681 (the last one on
the remote's main, "v0.2" in the deploy notes) through that version's own API, with its test helpers: one product
(Klasio), the five yaml reviewers its test config imports plus an account for each v0.2 role that migration 1003
renames (admin, support_engineer, engineer at L0, operator), three cases (one open with the customer writing last and
a reply waiting for approval; one waiting on the customer after an approved, sent question; one resolved, followed up
and closed), and one verified knowledge entry labelled with the product's name only. Every address is @example.com.
When a newer release is deployed, add a second fixture from it rather than replacing this one.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import select

from athena.db import Case, Database, Knowledge, SchemaMigration
from athena.migrations import discover
from athena.runtime import Athena

from conftest import FakeClient, make_config

DUMP = Path(__file__).parent / "fixtures" / "athena-v0.2.sql"
COUNTED = ("cases", "messages", "users", "knowledge", "drafts", "customers", "products")
# What migration 1003_four_roles does to each v0.2 account: (role, approval level) before → after.
ROLES_AFTER = {
    "ada": ("admin", 5), "cto": ("admin", 5), "sec": ("admin", 5),
    "lead": ("lead", 4),
    "sue": ("engineer", 3), "agent": ("engineer", 3), "junior": ("engineer", 2),  # support engineers keep their level
    "eli": ("engineer", 3),  # an old Engineer (L0, never approved) gets the new role's most, like any new Engineer
    "ops": ("viewer", 0),  # an Operator sees everything and changes nothing
}


def unistr(text: str) -> str:
    """SQLite's unistr() (3.50 and later) for a SQLite that lacks it: \\XXXX, \\uXXXX, \\+XXXXXX and \\UXXXXXXXX are
    code points in hex, and \\\\ is a backslash."""
    return re.sub(
        r"\\(?:\\|u([0-9A-Fa-f]{4})|U([0-9A-Fa-f]{8})|\+([0-9A-Fa-f]{6})|([0-9A-Fa-f]{4}))",
        lambda m: chr(int(next(g for g in m.groups() if g), 16)) if any(m.groups()) else "\\",
        text,
    )


def load(path: Path) -> None:
    """The dump into a fresh SQLite file. It writes the full-text table's schema row directly (writable_schema), as
    `sqlite3 .dump` does for virtual tables."""
    conn = sqlite3.connect(path)
    if sqlite3.sqlite_version_info < (3, 50):  # the dump was written by a newer SQLite, which quotes newlines with unistr()
        conn.create_function("unistr", 1, unistr, deterministic=True)
    try:
        conn.executescript(DUMP.read_text())
    finally:
        conn.close()


def counts(path: Path) -> dict[str, int]:
    conn = sqlite3.connect(path)
    try:
        return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in COUNTED}
    finally:
        conn.close()


def snapshot(path: Path) -> tuple[list[tuple[str, str]], dict[str, list[tuple]]]:
    """The schema and every table's rows, to tell whether running the migrations again changed anything."""
    conn = sqlite3.connect(path)
    try:
        schema = conn.execute("SELECT name, COALESCE(sql, '') FROM sqlite_master ORDER BY name").fetchall()
        tables = [n for (n,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'knowledge_fts%'")]
        rows = {t: sorted(conn.execute(f'SELECT * FROM "{t}"').fetchall(), key=repr) for t in tables}
        return schema, rows
    finally:
        conn.close()


@pytest.fixture
def upgraded(tmp_path) -> tuple[Path, dict[str, int], Database]:
    path = tmp_path / "athena.db"
    load(path)
    before = counts(path)
    db = Database(f"sqlite:///{path}")
    db.create_all()
    return path, before, db


def cases_by_ref(db: Database) -> dict[str, Case]:
    with db.session() as s:
        return {c.thread_ref: c for c in s.scalars(select(Case))}


def test_the_fixture_is_the_old_schema(tmp_path):
    path = tmp_path / "athena.db"
    load(path)
    conn = sqlite3.connect(path)
    try:
        recorded = {m for (m,) in conn.execute("SELECT id FROM schema_migrations")}
        columns = {r[1] for r in conn.execute("PRAGMA table_info(cases)")}
        roles = {r for (r,) in conn.execute("SELECT DISTINCT role FROM users")}
    finally:
        conn.close()
    assert "1003_four_roles" not in recorded and "1101_helpdesk_state" not in recorded and "waiting_since" not in columns
    assert {"support_engineer", "operator", "engineer"} <= roles


def test_every_migration_runs_once_and_a_second_run_changes_nothing(upgraded):
    path, _, db = upgraded
    with db.session() as s:
        assert sorted(s.scalars(select(SchemaMigration.id))) == [m.id for m in discover()]
    first = snapshot(path)
    db.create_all()
    assert snapshot(path) == first


def test_no_rows_are_lost(upgraded):
    path, before, _ = upgraded
    assert before["cases"] == 3 and before["knowledge"] == 1
    assert counts(path) == before


def test_each_account_has_one_of_the_four_roles_as_migration_1003_maps_it(upgraded):
    _, _, db = upgraded
    with db.engine.connect() as conn:
        got = {r[0]: (r[1], r[2]) for r in conn.exec_driver_sql("SELECT id, role, max_level FROM users")}
    assert {role for role, _ in got.values()} <= {"admin", "lead", "engineer", "viewer"}
    assert got == ROLES_AFTER


def test_an_open_case_where_the_customer_wrote_last_is_waiting_and_a_closed_one_is_not(upgraded):
    _, _, db = upgraded
    cases = cases_by_ref(db)
    open_case, asked, closed = cases["ta"], cases["tb"], cases["tc"]
    assert open_case.status == "new" and open_case.last_inbound_at > open_case.last_outbound_at
    assert open_case.waiting_since == open_case.last_inbound_at
    assert asked.status == "awaiting_customer" and asked.waiting_since is None  # Athena wrote last
    assert closed.status == "closed" and closed.waiting_since is None


def test_the_knowledge_entry_belongs_to_its_product_and_is_found(upgraded, tmp_path, monkeypatch):
    _, _, db = upgraded
    with db.session() as s:
        entry = s.scalars(select(Knowledge)).one()
    klasio = entry.product_id
    assert entry.product == "Klasio" and klasio, "migration 1002 placed it from the product name it was labelled with"
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    athena = Athena(make_config(tmp_path, features={"accounts": True}, products=["Klasio"]), client=FakeClient([]), db=db)
    assert athena.products.get(klasio).slug == "klasio"
    hits = athena.knowledge.search("quiz export", product_id=klasio)
    assert [h["id"] for h in hits] == [entry.id]


def test_athena_starts_on_the_upgraded_database(upgraded, tmp_path, monkeypatch):
    _, _, db = upgraded
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    athena = Athena(make_config(tmp_path, features={"accounts": True}, products=["Klasio"]), client=FakeClient([]), db=db)
    cases, incidents = athena.attention_queue()
    assert incidents == []
    assert {c.thread_ref for c in cases} <= {"ta", "tb", "tc"}
    assert "tc" in {c.thread_ref for c in cases}, "the closed case's last pass to capture what it taught survives the upgrade"
    assert len(athena.dispatcher.pending()) == 1  # the reply on the open case still waits for a person
