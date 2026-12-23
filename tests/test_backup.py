"""`athena backup`: a consistent, private, verified copy of the SQLite database, rotated; Postgres goes to pg_dump."""

from __future__ import annotations

import os
import sqlite3
import stat
import threading
import time
from pathlib import Path

import pytest

from athena import cli
from athena.backup import BackupError, backup_sqlite, prune, verify
from athena.runtime import Athena


def _db_path(athena: Athena) -> Path:
    return Path(str(athena.db.engine.url.database))


def test_backup_is_a_healthy_copy_while_athena_writes(athena: Athena, tmp_path: Path) -> None:
    for i in range(50):
        athena.db.audit("test", "tester", "backup.seed", None, n=i)
    stop = threading.Event()
    written = 0

    def keep_writing() -> None:
        nonlocal written
        while not stop.is_set():
            athena.db.audit("test", "tester", "backup.during", None, n=written)
            written += 1

    writer = threading.Thread(target=keep_writing)
    writer.start()
    try:
        while written < 20:  # the copy starts once Athena is busy writing
            time.sleep(0.01)
        copies = [backup_sqlite(_db_path(athena), tmp_path / f"copy-{n}.db") for n in range(3)]
    finally:
        stop.set()
        writer.join()
    assert written > 20
    for copy in copies:
        verify(copy)
        assert stat.S_IMODE(copy.stat().st_mode) == 0o600
        assert not copy.with_name(copy.name + ".partial").exists()
        db = sqlite3.connect(copy)
        try:
            assert db.execute("SELECT count(*) FROM audit_events WHERE action = 'backup.seed'").fetchone()[0] == 50
        finally:
            db.close()


def test_the_command_writes_a_private_verified_copy_and_the_override_but_never_env(tmp_path: Path, capsys,
                                                                                    monkeypatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / "athena.yaml").write_text(f"organization_id: test\ndata_dir: {home / 'data'}\n")
    (home / ".env").write_text("ATHENA_BACKUP_TEST_SECRET=not-a-real-key\n")
    # Already set, so loading that .env changes nothing that outlives this test (variables in the environment win).
    monkeypatch.setenv("ATHENA_BACKUP_TEST_SECRET", "set-by-the-test")
    monkeypatch.setenv("ATHENA_OVERRIDE", str(home / "athena.override.yaml"))
    (home / "athena.override.yaml").write_text("organization_name: Test Desk\n")
    (home / "athena.override.yaml.trusted.json").write_text('{"version": 2, "pairs": {}, "pasted": []}')
    Athena(cli.load_config(home / "athena.yaml"))  # creates the database and its tables

    cli.main(["-c", str(home / "athena.yaml"), "backup", "--verify"])

    printed = capsys.readouterr().out.split()
    folder = home / "backups"
    assert [Path(p).parent for p in printed] == [folder, folder, folder]
    db, override, trusted = map(Path, printed)  # athena-backup.sh reads them in this order
    assert db.name.startswith("athena-") and db.name.endswith("Z.db")
    assert override.name.startswith("athena.override-") and override.read_text() == "organization_name: Test Desk\n"
    assert trusted.name == override.name.replace(".yaml", ".trusted.json") and '"version": 2' in trusted.read_text()
    assert stat.S_IMODE(trusted.stat().st_mode) == 0o600
    verify(db)
    assert stat.S_IMODE(db.stat().st_mode) == 0o600 and stat.S_IMODE(override.stat().st_mode) == 0o600
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert not [p for p in folder.iterdir() if ".env" in p.name or "not-a-real-key" in p.read_bytes().decode("latin-1")]


def test_verify_refuses_a_truncated_file(athena: Athena, tmp_path: Path) -> None:
    for i in range(200):
        athena.db.audit("test", "tester", "backup.seed", None, text="x" * 200, n=i)
    good = backup_sqlite(_db_path(athena), tmp_path / "good.db")
    verify(good)
    truncated = tmp_path / "truncated.db"
    data = good.read_bytes()
    truncated.write_bytes(data[: len(data) // 3])
    with pytest.raises(BackupError):
        verify(truncated)
    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")
    with pytest.raises(BackupError):
        verify(empty)
    not_athena = tmp_path / "other.db"
    sqlite3.connect(not_athena).execute("CREATE TABLE t (x)").connection.commit()
    with pytest.raises(BackupError, match="cases"):
        verify(not_athena)


def test_prune_keeps_the_newest(tmp_path: Path) -> None:
    now = time.time()
    for n in range(5):
        p = tmp_path / f"athena-2026110{n}T203000Z.db"
        p.write_text("x")
        os.utime(p, (now - (5 - n) * 86400, now - (5 - n) * 86400))  # day 4 is the newest
    (tmp_path / "athena-before-r10.db").write_text("made by hand")
    gone = prune(tmp_path, "athena-*T*Z.db", keep=2)
    assert sorted(p.name for p in gone) == [f"athena-2026110{n}T203000Z.db" for n in range(3)]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["athena-20261103T203000Z.db", "athena-20261104T203000Z.db",
                                                         "athena-before-r10.db"]
    assert prune(tmp_path, "athena-*T*Z.db", keep=2) == []


def test_postgres_is_pointed_to_pg_dump(tmp_path: Path, capsys) -> None:
    cfg = tmp_path / "athena.yaml"
    cfg.write_text("organization_id: test\ndatabase_url: postgresql://athena:fake-password@db/athena\n"
                   f"data_dir: {tmp_path / 'data'}\n")
    with pytest.raises(SystemExit) as exit_:
        cli.main(["-c", str(cfg), "backup"])
    message = str(exit_.value.code)
    assert "pg_dump" in message and "fake-password" not in message
    assert not (tmp_path / "backups").exists()
