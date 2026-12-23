"""Backups against real servers: PostgreSQL 16 with its own pg_dump, and an S3-compatible bucket (MinIO). CI starts both
and sets ATHENA_TEST_POSTGRES_URL and ATHENA_TEST_S3_ENDPOINT; without them these tests are skipped."""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

from athena.backup import BackupError
from athena.backup_archive import unpack
from athena.backup_restore import restore
from athena.config import S3Config, load_config
from athena.db import Database
from athena.runtime import Athena
from athena.storage import S3Storage

from conftest import FakeClient

POSTGRES = os.environ.get("ATHENA_TEST_POSTGRES_URL", "")
ENDPOINT = os.environ.get("ATHENA_TEST_S3_ENDPOINT", "")
needs_postgres = pytest.mark.skipif(not POSTGRES, reason="no PostgreSQL (ATHENA_TEST_POSTGRES_URL)")
needs_s3 = pytest.mark.skipif(not ENDPOINT, reason="no S3 server (ATHENA_TEST_S3_ENDPOINT)")


@pytest.fixture(autouse=True)
def _environment(monkeypatch):
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    for name in ("ATHENA_BACKUP_KEY", "ATHENA_DATABASE_URL", "ATHENA_OVERRIDE", "ATHENA_DATA_DIR"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def new_database():
    """Makes empty databases, and drops them after the test."""
    admin = create_engine(make_url(POSTGRES).set(drivername="postgresql+psycopg"), isolation_level="AUTOCOMMIT")
    made = []

    def make() -> str:
        name = f"athena_test_{uuid.uuid4().hex[:10]}"
        with admin.connect() as c:
            c.execute(text(f"CREATE DATABASE {name}"))
        made.append(name)
        return make_url(POSTGRES).set(database=name).render_as_string(hide_password=False)

    yield make
    with admin.connect() as c:
        for name in made:
            c.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))
    admin.dispose()


def _home(root: Path, url: str = "") -> Path:
    root.mkdir()
    (root / "athena.yaml").write_text(f"organization_id: test\ndata_dir: {root / 'data'}\nproducts: [Klasio]\n"
                                      "diagnostics_allow_private_targets: true\n" + (f"database_url: {url}\n" if url else ""))
    return root / "athena.yaml"


def _start(cfg: Path) -> Athena:
    return Athena(load_config(cfg), client=FakeClient([]))


def _make(athena: Athena):
    row = athena.backups.run(athena.backups.begin(trigger="manual", by="test"))
    assert row.status == "ok", row.error
    return row


def _seeds(athena: Athena) -> list[str]:
    with athena.db.engine.connect() as c:
        return sorted(c.execute(text("SELECT action FROM audit_events WHERE action LIKE 'seed.%'")).scalars())


@needs_postgres
def test_a_postgres_backup_restores_into_a_new_install_and_over_a_used_one(tmp_path, new_database):
    first = _home(tmp_path / "one", new_database())
    athena = _start(first)
    athena.db.audit("test", "test", "seed.before", None)
    row = _make(athena)
    archive = athena.backups.local.root / row.name
    assert unpack(archive)["database"] == "postgres"
    athena.db.audit("test", "test", "seed.after", None)
    with athena.db.engine.begin() as c:  # what a newer Athena might have added, pointing at a table that is replaced
        c.execute(text("CREATE TABLE not_athenas (id int)"))
    athena.db.engine.dispose()

    said: list[str] = []
    aside = restore(load_config(first), first, str(archive), say=said.append)
    again = _start(first)
    assert _seeds(again) == ["seed.before"] and (aside / "database" / "athena.dump").is_file()
    assert again.backups.get(row.id).status == "ok"
    with again.db.engine.connect() as c:
        assert c.execute(text("SELECT count(*) FROM not_athenas")).scalar() == 0  # somebody else's table is left alone
    again.db.audit("test", "test", "seed.sequences", None)  # new rows still get their numbers
    again.db.engine.dispose()

    second = _home(tmp_path / "two", new_database())
    (tmp_path / "two" / "athena.yaml").write_text(second.read_text())
    restore(load_config(second), second, str(archive), say=said.append)
    fresh = _start(second)
    assert _seeds(fresh) == ["seed.before"] and _make(fresh).status == "ok"
    with fresh.db.engine.begin() as c:  # the search index still follows its tables: its functions came back with them
        assert c.execute(text("SELECT count(*) FROM pg_trigger WHERE tgname LIKE 'search\\_%'")).scalar() == 8
        assert c.execute(text("SELECT athena_search_vec('back again') @@ to_tsquery('simple', 'again')")).scalar()
    fresh.db.engine.dispose()


@needs_postgres
def test_a_postgres_restore_is_refused_while_something_is_connected_and_undone_when_it_fails(tmp_path, new_database, monkeypatch):
    cfg = _home(tmp_path / "one", new_database())
    athena = _start(cfg)
    row = _make(athena)
    archive = str(athena.backups.local.root / row.name)
    athena.db.audit("test", "test", "seed.after", None)
    with athena.db.engine.connect() as c:
        c.execute(text("SELECT 1"))
        with pytest.raises(BackupError, match="connected to the database"):
            restore(load_config(cfg), cfg, archive, say=lambda _: None)
    athena.db.engine.dispose()
    real = Database.create_all
    monkeypatch.setattr(Database, "create_all", lambda self: (_ for _ in ()).throw(RuntimeError("a migration broke")))
    with pytest.raises(BackupError, match="Everything is as it was"):
        restore(load_config(cfg), cfg, archive, say=lambda _: None)
    monkeypatch.setattr(Database, "create_all", real)
    again = _start(cfg)
    assert _seeds(again) == ["seed.after"]
    again.db.engine.dispose()


@needs_postgres
@pytest.mark.parametrize("used", [True, False], ids=["over a used database with somebody else's table", "into an empty database"])
def test_a_failed_postgres_restore_leaves_exactly_the_tables_there_were(tmp_path, new_database, monkeypatch, used):
    first = _home(tmp_path / "one", new_database())
    athena = _start(first)
    archive = str(athena.backups.local.root / _make(athena).name)
    athena.db.audit("test", "test", "seed.after", None)
    athena.db.engine.dispose()
    cfg = first if used else _home(tmp_path / "two", new_database())
    db = Database(load_config(cfg).db_url)
    with db.engine.begin() as c:
        c.execute(text("CREATE TABLE not_athenas (id int)"))
        c.execute(text("INSERT INTO not_athenas VALUES (7)"))
    tables = set(inspect(db.engine).get_table_names())
    db.engine.dispose()
    real = Database.create_all
    monkeypatch.setattr(Database, "create_all", lambda self: (_ for _ in ()).throw(RuntimeError("a migration broke")))
    with pytest.raises(BackupError, match="Everything is as it was"):
        restore(load_config(cfg), cfg, archive, say=lambda _: None)
    monkeypatch.setattr(Database, "create_all", real)
    assert set(inspect(db.engine).get_table_names()) == tables
    with db.engine.connect() as c:
        assert c.execute(text("SELECT id FROM not_athenas")).scalars().all() == [7]
        if used:
            assert c.execute(text("SELECT count(*) FROM audit_events WHERE action = 'seed.after'")).scalar() == 1
    db.engine.dispose()


@needs_postgres
def test_somebody_elses_tables_are_not_in_a_backup_and_stay_after_a_restore(tmp_path, new_database):
    cfg = _home(tmp_path / "one", new_database())
    athena = _start(cfg)
    with athena.db.engine.begin() as c:
        for line in ('CREATE TABLE "Not Athenas" (id int)', 'INSERT INTO "Not Athenas" VALUES (1)', "CREATE SCHEMA other",
                     "CREATE TABLE other.things (id int)", "CREATE TYPE mood AS ENUM ('ok')", 'CREATE VIEW theirs AS SELECT * FROM "Not Athenas"'):
            c.execute(text(line))
    archive = str(athena.backups.local.root / _make(athena).name)
    with athena.db.engine.begin() as c:
        c.execute(text('UPDATE "Not Athenas" SET id = 2'))
    athena.db.engine.dispose()
    restore(load_config(cfg), cfg, archive, say=lambda _: None)
    again = _start(cfg)
    with again.db.engine.connect() as c:
        assert c.execute(text("SELECT id FROM theirs")).scalars().all() == [2]
    again.db.engine.dispose()


@needs_postgres
def test_the_database_password_is_never_shown(tmp_path, new_database):
    url = make_url(new_database()).set(password="a-fake-password", port=1).render_as_string(hide_password=False)
    from athena import postgres_tools

    with pytest.raises(BackupError) as e:
        postgres_tools.dump(url, tmp_path / "x", {"cases"})
    assert "a-fake-password" not in str(e.value)


@needs_postgres
def test_a_sqlite_backup_does_not_go_into_postgres(tmp_path, new_database):
    lite = _start(_home(tmp_path / "lite"))
    row = _make(lite)
    lite.db.engine.dispose()
    cfg = _home(tmp_path / "pg", new_database())
    with pytest.raises(BackupError, match="sqlite database, and this Athena uses postgres"):
        restore(load_config(cfg), cfg, str(lite.backups.local.root / row.name), say=lambda _: None)


@needs_s3
def test_a_backup_goes_to_minio_and_comes_back(tmp_path):
    values = {"endpoint": ENDPOINT, "region": "us-east-1", "bucket": f"athena-test-{uuid.uuid4().hex[:10]}", "prefix": "athena/",
              "access_key_id": os.environ.get("ATHENA_TEST_S3_KEY", ""), "secret_access_key": os.environ.get("ATHENA_TEST_S3_SECRET", "")}
    S3Storage(S3Config(**values), allow_private=True).client.make_bucket(bucket_name=values["bucket"])
    cfg = _home(tmp_path / "one")
    athena = _start(cfg)
    athena.storage.save({"backend": "s3", "s3": values}, by="test")
    athena.backups.save({"to": "s3", "keep_last": 1}, by="test")
    athena.db.audit("test", "test", "seed.before", None)
    old, row = _make(athena), _make(athena)
    assert athena.backups.archives("s3") == {row.name: row.size} and athena.backups.get(old.id) is None
    athena.db.audit("test", "test", "seed.after", None)
    athena.db.engine.dispose()
    restore(load_config(cfg), cfg, row.name, say=lambda _: None)
    assert _seeds(_start(cfg)) == ["seed.before"]
