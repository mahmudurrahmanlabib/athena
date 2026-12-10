"""`athena backup`: consistent copies of Athena's SQLite database, checked and rotated. Postgres uses pg_dump instead."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path


class BackupError(Exception):
    """A backup that could not be made, or a copy that is not a healthy database."""


def backup_sqlite(source: Path, target: Path) -> Path:
    """A consistent copy of a SQLite database, safe while Athena runs (SQLite's online backup)."""
    if not source.is_file():
        raise BackupError(f"no database at {source}")
    partial = target.with_name(target.name + ".partial")  # never mistaken for a finished backup, nor pruned as one
    partial.unlink(missing_ok=True)
    os.close(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))  # private from the first byte
    try:
        live = sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True)  # reads only: never writes the live file
        try:
            copy = sqlite3.connect(partial)
            try:
                live.backup(copy)
            finally:
                copy.close()
        finally:
            live.close()
        partial.chmod(0o600)
        partial.replace(target)
    except sqlite3.Error as e:
        partial.unlink(missing_ok=True)
        raise BackupError(f"couldn't copy {source}: {e}") from e
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    return target


def verify(path: Path) -> None:
    """Raise if the copy isn't a healthy database: `PRAGMA integrity_check` must answer 'ok' and `cases` must be readable."""
    if not path.is_file() or path.stat().st_size == 0:
        raise BackupError(f"{path} is missing or empty")
    try:
        # immutable: nobody writes a finished backup, so read it without locks or a -wal/-shm beside it
        db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
        try:
            rows = db.execute("PRAGMA integrity_check").fetchall()
            if [r[0] for r in rows] != ["ok"]:
                raise BackupError(f"{path} failed its integrity check: {'; '.join(str(r[0]) for r in rows[:3])}")
            db.execute("SELECT count(*) FROM cases").fetchone()
        finally:
            db.close()
    except sqlite3.Error as e:
        raise BackupError(f"{path} is not a healthy Athena database: {e}") from e


def prune(folder: Path, pattern: str, keep: int) -> list[Path]:
    """Delete all but the newest `keep` files matching `pattern`; return what was deleted."""
    files = sorted((p for p in folder.glob(pattern) if p.is_file()), key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    gone = files[max(keep, 0):]
    for p in gone:
        p.unlink(missing_ok=True)
    return gone


def copy_private(source: Path, target: Path) -> Path:
    """Copy a small file so that only its owner can read the copy (mode 0600 from the start)."""
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(source.read_bytes())
    return target
