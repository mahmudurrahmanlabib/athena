"""`athena backup restore`: put a backup back. On the command line only, onto a stopped Athena.

In order: be alone with the data folder; unpack the archive next to it and check every byte; refuse the wrong database
type or a newer Athena; move what is there now to `before-restore-<time>/`; put the backup's files in place; run the
migrations an older backup lacks. When a step fails, everything goes back to where it was.

After it, nothing goes out by itself on the strength of old data: replies Athena had planned to send wait for a person
again, and everybody signs in again (a sign-in that was ended since the backup must not come back to life).
"""

from __future__ import annotations

import contextlib
import getpass
import logging
import os
import re
import secrets
import shutil
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

import yaml
from sqlalchemy import inspect, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from . import migrations, postgres_tools, running
from .backup import BackupError
from .backup_archive import CHUNK, KEY_ENV, NAME, TRUSTED, belongs, is_encrypted, our_tables, runtime_files, unpack
from .backups import DEAD_AFTER, NS, BackupService, iso, key_check
from .config import _ENV_PATTERN, Config, S3Config, override_location
from .db import Database, now
from .db_accounts import UserSession
from .db_autosend import AutoSend
from .db_backups import Backup
from .secretbox import ENV_KEY, SecretBox, SecretBoxError
from .storage import StorageError, StorageService, org_folder, sha256_of

log = logging.getLogger("athena.backups")
Say = Callable[[str], None]
T = TypeVar("T")


def restore(config: Config, config_file: Path, wanted: str, *, force: bool = False, say: Say = print) -> Path:
    """Restore `wanted` (a file, or the name of a backup in the backup folder or the bucket). Returns the folder with what
    was there before. Raises BackupError with nothing changed."""
    data = Path(config.data_dir).expanduser().resolve()
    data.mkdir(mode=0o700, parents=True, exist_ok=True)
    held = None
    try:
        held = running.alone(data)
    except running.RunningError as e:
        if not force:
            raise BackupError(f"{e}. (--force restores anyway: what the running Athena writes meanwhile is lost)") from None
        say(f"Warning: {e}. Going on because of --force.")
    except OSError as e:
        raise BackupError(f"{data / running.NAME} can't be locked ({e.strerror}), so it isn't clear whether Athena runs") from None
    db = Database(config.db_url)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    if (data / f"before-restore-{stamp}").exists():  # two in one second
        stamp += f"-{secrets.token_hex(2)}"
    work, aside = data / f".restore-{stamp}", data / f"before-restore-{stamp}"
    try:
        if not db.is_sqlite and not force:
            _nobody_connected(db)
        work.mkdir(mode=0o700)
        archive = _find(config, db, wanted, work)
        say(f"Checking {archive.name} ...")
        with archive.open("rb") as f:
            whole = sha256_of(iter(lambda: f.read(CHUNK), b""))
        if (made := _made(db, archive.name)) and made != whole[0]:
            raise BackupError(f"{archive.name} isn't the file Athena made under that name: its checksum is another one")
        if os.environ.get(KEY_ENV, "").strip() and not is_encrypted(archive):
            say(f"Warning: this backup isn't encrypted, although {KEY_ENV} is set. Nothing proves where it comes from.")
        (work / "files").mkdir(mode=0o700)
        manifest = unpack(archive, work / "files")
        _fits(manifest, db, work / "files")
        say(f"It is complete: Athena {manifest['athena']}, made {manifest['made_at']}, {len(manifest['files'])} files. Restoring ...")
        _swap(config, config_file, db, manifest, work, aside, say)
        _settle(db, manifest, whole, say)
        _advise(config, manifest, say)
        return aside
    finally:
        db.engine.dispose()
        shutil.rmtree(work, ignore_errors=True)
        _drop_empty(aside)
        if held is not None:
            held.close()


def _drop_empty(folder: Path) -> None:
    """Remove a folder that holds no file (after an undo, or a restore onto nothing)."""
    for here, _, _ in os.walk(folder, topdown=False):
        with contextlib.suppress(OSError):
            os.rmdir(here)


def _nobody_connected(db: Database) -> None:
    try:
        with db.engine.connect() as c:
            n = c.execute(text("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid() "
                               "AND backend_type = 'client backend'")).scalar()
    except Exception as e:
        raise BackupError(f"the database can't be reached ({type(e).__name__})") from None
    if n:
        raise BackupError(f"{n} other program{'s are' if n != 1 else ' is'} connected to the database. Stop Athena, the chat app and anything "
                          "else that uses it first (--force restores anyway)")


def _ask(db: Database, question: Callable[[], T], otherwise: T) -> T:
    """An answer from the database as it is now. It may be empty, damaged or not there, which is what a restore is for, and
    looking must not make one."""
    if db.is_sqlite and not Path(make_url(db.url).database or "").expanduser().is_file():
        return otherwise
    try:
        return question()
    except (SQLAlchemyError, sqlite3.Error):
        return otherwise
    finally:
        db.engine.dispose()


def _made(db: Database, name: str) -> str:
    """The checksum noted when the backup of this name was made, if this database knows it."""
    def look() -> str:
        with db.session() as s:
            return s.scalar(select(Backup.sha256).where(Backup.name == name, Backup.status.in_(("ok", "missing")))) or ""

    return _ask(db, look, "")


def _find(config: Config, db: Database, wanted: str, work: Path) -> Path:
    path = Path(wanted).expanduser()
    if path.is_file():
        return path.resolve()
    if not NAME.fullmatch(wanted):
        raise BackupError(f"there is no backup at {wanted}")

    def box() -> SecretBox:  # from_env() makes a key when there is none, and looking must not change anything
        if not os.environ.get(ENV_KEY, "").strip() and not (Path(config.data_dir).expanduser() / "secret.key").is_file():
            raise SecretBoxError(f"neither {ENV_KEY} nor secret.key is here")
        return SecretBox.from_env(config.data_dir)

    def saved() -> S3Config:
        try:
            return storage.settings().s3
        except StorageError:
            if config.storage.s3.bucket:
                return config.storage.s3
            raise

    storage = StorageService(db, config, box)
    try:
        if (local := BackupService(db, config, box, storage).local.path(wanted)).is_file():
            return local
        bucket = storage.open_s3(_ask(db, saved, config.storage.s3))  # a new install only has athena.yaml's
        target = work / wanted
        with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
            for chunk in bucket.get(f"{org_folder(config.organization_id)}/backups/{wanted}"):
                out.write(chunk)
        return target
    except StorageError as e:
        raise BackupError(f"{wanted} isn't in the backup folder, and couldn't be read from the bucket: {e}") from None


def _fits(manifest: dict[str, Any], db: Database, files: Path) -> None:
    kind = "sqlite" if db.is_sqlite else "postgres"
    if manifest["database"] != kind:
        raise BackupError(f"the backup is of a {manifest['database']} database, and this Athena uses {kind}. Set database_url to match it first")
    applied = set(manifest["migrations"])
    if db.is_sqlite:  # ask the copy itself too, not only what the manifest says about it
        copy = sqlite3.connect(f"{(files / 'database/athena.db').as_uri()}?mode=ro&immutable=1", uri=True)
        try:
            if copy.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise BackupError("the database in the backup is damaged")
            applied |= {r[0] for r in copy.execute("SELECT id FROM schema_migrations")}
        except sqlite3.Error as e:
            raise BackupError(f"the database in the backup can't be read: {e}") from None
        finally:
            copy.close()
    newer = sorted(applied - {m.id for m in migrations.discover()})
    if newer:
        raise BackupError(f"the backup was made by a newer Athena ({manifest['athena']}): this one doesn't know {', '.join(newer[:3])}. "
                          "Update Athena first, then restore")


# ----- changing things -------------------------------------------------------------------------------------------------


class _Swap:
    """Moves files aside and puts others in their place, and can take it all back."""

    def __init__(self, data: Path, aside: Path):
        self.data, self.aside = data, aside
        self._moved: list[tuple[Path, Path]] = []
        self._placed: list[Path] = []

    def out(self, path: Path, rel: str) -> None:
        if path.is_file() or path.is_symlink():
            kept = self.aside / rel
            _folder(kept.parent, self.data)
            shutil.move(path, kept)
            self._moved.append((kept, path))

    def put(self, source: Path, target: Path) -> None:
        if os.path.lexists(target):  # never over something: back() deletes what was placed
            raise BackupError(f"{target} is in the way")
        _folder(target.parent, self.data)
        self._placed.append(target)
        shutil.move(source, target)
        target.chmod(0o600)
        _own(target, self.data)

    def back(self) -> list[str]:
        """One file that can't go back must not keep the others from it. Returns what is still in the wrong place."""
        stuck = []
        for path in self._placed:
            try:
                path.unlink(missing_ok=True)
            except NotADirectoryError:  # it was never placed: a file is where its folder should be
                pass
            except OSError as e:
                stuck.append(f"{path} ({e.strerror})")
        for kept, path in reversed(self._moved):
            try:
                shutil.move(kept, path)
            except OSError as e:
                stuck.append(f"{path} ({e.strerror})")
        return stuck


def _own(path: Path, data: Path) -> None:
    """Run as root, the files must still belong to whoever Athena runs as: the owner of the data folder."""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        owner = data.stat()
        os.chown(path, owner.st_uid, owner.st_gid)


def _athena_may_write(folder: Path, data: Path) -> bool:
    """Root may write anywhere, so it asks for the user Athena runs as: the owner of the data folder."""
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        return True
    owner, there = data.stat(), folder.stat()
    if owner.st_uid in (0, there.st_uid):
        return owner.st_uid == 0 or bool(there.st_mode & 0o200)
    return bool(there.st_mode & (0o020 if owner.st_gid == there.st_gid else 0o002))


def _folder(folder: Path, data: Path) -> None:
    missing: list[Path] = []
    while not folder.exists():
        missing.append(folder)
        folder = folder.parent
    for new in reversed(missing):
        new.mkdir(mode=0o700)
        _own(new, data)


def _swap(config: Config, config_file: Path, db: Database, manifest: dict[str, Any], work: Path, aside: Path, say: Say) -> None:
    data, files = aside.parent, work / "files"
    backups = Path(config.backups.dir).expanduser().resolve() if config.backups.dir else data / "backups"
    aside.mkdir(mode=0o700)
    _own(aside, data)
    swap, undo_db, db_moved = _Swap(data, aside), None, False
    try:
        for rel, path in list(runtime_files(config, {backups})):
            swap.out(path, rel)
        for source in sorted(p for p in (files / "data").rglob("*") if p.is_file()):
            rel = source.relative_to(files / "data").as_posix()
            if belongs(rel):
                swap.out(data / rel, f"data/{rel}")  # a link, which runtime_files() leaves out
                swap.put(source, data / rel)
        _put_config(config, config_file, files / "config", swap, say)
        db.engine.dispose()
        if db.is_sqlite:
            target = Path(str(make_url(db.url).database)).expanduser().resolve()
            for end in ("", "-wal", "-shm", "-journal"):  # the old -wal would be replayed over the restored copy
                swap.out(target.with_name(target.name + end), f"database/{target.name}{end}")
            db_moved = True
            swap.put(files / "database/athena.db", target)
        else:
            undo_db = _swap_postgres(db, files / "database/athena.dump", work, aside)
        db.create_all()
    except BaseException as e:
        db.engine.dispose()
        if db_moved:  # what create_all() may have left beside the copy. Before the move, these are the database's own changes
            target = Path(str(make_url(db.url).database)).expanduser().resolve()
            for end in ("-wal", "-shm", "-journal"):
                target.with_name(target.name + end).unlink(missing_ok=True)
        stuck = swap.back()
        if undo_db is not None:
            try:
                undo_db()
            except BackupError as again:
                raise BackupError(f"the restore stopped ({e}), and putting the database back failed too ({again}). "
                                  f"The database as it was is in {aside / 'database/athena.dump'}") from e
        if stuck:
            raise BackupError(f"the restore stopped ({e}), and these couldn't be put back: {', '.join(stuck[:5])}. "
                              f"What was there is in {aside}: move it back by hand") from e
        if isinstance(e, BackupError):
            raise BackupError(f"{e}. Everything is as it was before") from None
        if isinstance(e, Exception):
            log.exception("restore failed")
            raise BackupError(f"the restore stopped ({type(e).__name__}: {str(e)[:200]}). Everything is as it was before") from e
        raise


def _swap_postgres(db: Database, dump: Path, work: Path, aside: Path) -> Callable[[], None]:
    before = aside / "database/athena.dump"
    _folder(before.parent, aside.parent)
    replaced = our_tables() | postgres_tools.tables_in(dump, db.url)
    there = replaced & set(inspect(db.engine).get_table_names())
    db.engine.dispose()
    if there:  # only what the restore replaces: somebody else's tables stay where they are, also in an undo
        postgres_tools.dump_tables(db.url, before, there)
        _own(before, aside.parent)
    postgres_tools.restore(dump, db.url, replaced, work)

    def undo() -> None:
        postgres_tools.restore(before if there else None, db.url, replaced, work)

    return undo


# ----- athena.yaml and the console's changes ---------------------------------------------------------------------------


def _settings(path: Path) -> dict[str, Any]:
    try:
        raw = yaml.safe_load(path.read_text()) if path.is_file() else {}
    except (yaml.YAMLError, OSError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _put_config(config: Config, config_file: Path, files: Path, swap: _Swap, say: Say) -> None:
    """athena.yaml goes back only where it can be written and still names this data folder and database. Otherwise it is
    put beside the database for a person to compare."""
    current = _settings(config_file)

    def elsewhere(raw: dict[str, Any], base: dict[str, Any]) -> bool:
        return any(raw.get(k, base.get(k)) != current.get(k) for k in ("data_dir", "database_url"))

    def keep_for_a_person(source: Path, name: str, why: str) -> None:
        target = swap.data / f"{name}.from-backup"
        swap.out(target, f"config/{target.name}")
        swap.put(source, target)
        say(f"Warning: {name} wasn't replaced: {why}. The backup's copy is {target}: compare it by hand.")

    archived, base = files / "athena.yaml", current
    if archived.is_file():
        if config_file.is_file() and archived.read_bytes() == config_file.read_bytes():
            pass
        elif elsewhere(_settings(archived), {}):
            keep_for_a_person(archived, "athena.yaml", "it names another data folder or database")
        elif not _writable(config_file):
            keep_for_a_person(archived, "athena.yaml", f"{config_file} is read-only here (Docker mounts it that way)")
        else:
            base = _settings(archived)
            try:
                swap.out(config_file, "config/athena.yaml")
                swap.put(archived, config_file)
            except OSError as e:
                raise BackupError(f"athena.yaml couldn't be replaced: {e.strerror}") from e
    override = override_location(config_file if config_file.exists() else None, current)
    if not os.environ.get("ATHENA_OVERRIDE") and not override.exists() and not _athena_may_write(override.parent, swap.data):
        override = swap.data / override.name  # where Athena itself will look and save
    new, trusted = files / "athena.override.yaml", files / ("athena.override.yaml" + TRUSTED)
    if new.is_file() and elsewhere(_settings(new), base):
        return keep_for_a_person(new, "athena.override.yaml", "it names another data folder or database")
    # The console's changes belong to the database: with none in the backup, today's don't stay either.
    swap.out(override, "config/athena.override.yaml")
    swap.out(override.with_name(override.name + TRUSTED), "config/athena.override.yaml" + TRUSTED)
    if new.is_file():
        swap.put(new, override)
        if trusted.is_file():
            swap.put(trusted, override.with_name(override.name + TRUSTED))


def _writable(path: Path) -> bool:
    return os.access(path.parent, os.W_OK) and (not path.exists() or (os.access(path, os.W_OK) and not path.is_mount()))


# ----- after it --------------------------------------------------------------------------------------------------------


def _settle(db: Database, manifest: dict[str, Any], whole: tuple[str, int], say: Say) -> None:
    """Make the restored database fit today. Not part of the undo: the restore itself has worked by now."""
    org = str(manifest["organization"])
    sha256, size = whole
    with db.session() as s:
        planned = s.execute(update(AutoSend).where(AutoSend.status.in_(("scheduled", "sending"))).values(
            status="cancelled", reason="a backup was restored: a person looks first", done_at=now())).rowcount  # type: ignore[attr-defined]
        s.execute(update(UserSession).where(UserSession.revoked_at.is_(None)).values(revoked_at=now()))
        # The backup's own row was still "running" when the database was copied.
        s.execute(update(Backup).where(Backup.lock.is_not(None), Backup.id != manifest["backup"]).values(
            lock=None, status="failed", alerted=True, finished_at=now(), error="it was running when a backup was made"))
        s.execute(update(Backup).where(Backup.id == manifest["backup"]).values(
            lock=None, status="ok", sha256=sha256, size=size, finished_at=now(), heartbeat_at=now() - DEAD_AFTER))
    if (saved := db.kv_get(NS, "settings")) is not None:
        db.kv_set(NS, "settings", {**saved, "since": iso(now())})  # the times since the backup were not missed
    db.kv_set(NS, "looked", None)
    db.audit(org, "cli", "backup.restored", backup=manifest["backup"], made=manifest["made_at"], athena=manifest["athena"], server_user=_who())
    if planned:
        say(f"{planned} repl{'ies' if planned != 1 else 'y'} Athena had planned to send {'wait' if planned != 1 else 'waits'} for a person again.")


def _who() -> str:
    try:
        return getpass.getuser()
    except (KeyError, OSError):  # a container user with no name
        return ""


def _advise(config: Config, manifest: dict[str, Any], say: Say) -> None:
    """What the person has to look at now."""
    mark = manifest.get("key_check")
    keys = [k.strip() for k in os.environ.get(ENV_KEY, "").split(",") if k.strip()]  # old keys count while they are still listed
    marks = {key_check(config, lambda k=k: SecretBox([k])) for k in keys} or {key_check(config, lambda: SecretBox.from_env(config.data_dir))}
    if mark and mark not in marks:
        say("Warning: this server's secret key isn't the one the backup was made with, so saved tokens, API keys and 2FA can't be read. "
            "Put the original ATHENA_SECRET_KEY (or data/secret.key) back before you start Athena.")
    if manifest.get("bucket_files"):
        say(f"{len(manifest['bucket_files'])} uploaded files are in the bucket, not in the backup. Check they are still there: "
            "a bucket with versioning can bring deleted ones back.")
    folder = Path(config.data_dir).expanduser()
    names: set[str] = set()
    for path in {Path(config.source_path or ""), folder / "athena.yaml.from-backup", override_location(
            Path(config.source_path) if config.source_path else None, _settings(Path(config.source_path or "")))}:
        if path.is_file():
            names |= {m.group(1) for m in _ENV_PATTERN.finditer(re.sub(r"(?m)^\s*#.*$", "", path.read_text())) if m.group(2) is None}
    if missing := sorted(n for n in names if not os.environ.get(n)):
        say(f"Not set in this environment, but named in the settings: {', '.join(missing)}. .env is never in a backup: bring it from your password manager.")
