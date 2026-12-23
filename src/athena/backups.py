"""Settings → Backups: backups on a schedule or on demand, kept on this server or in the bucket of Settings → Storage.

What always holds
- One backup at a time per install (a unique lock in the database), and one per scheduled time, however many processes
  share the database.
- An archive is made in a hidden work folder, read back in full, and only then given its name. A failed one leaves nothing.
- Old archives go only when Athena made them, a rule says so, and a newer good one is really there.
- The secret key is never in one (backup_archive.py). Restoring is on the command line only (backup_restore.py).

`athena backup` without a word after it, and deploy/backup/, are the older command-line copies of the database alone.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from . import backup_archive
from .backup import BackupError
from .backup_archive import NAME, backup_key, new_name, write_archive
from .config import Config
from .db import Database, now
from .db_backups import Backup
from .db_storage import StoredFile
from .redact import forget_known
from .secretbox import ENV_KEY, SecretBox
from .storage import BACKENDS, LocalStorage, Storage, StorageError, StorageService, copy_checked, delete_or_say, org_folder, sha256_of

log = logging.getLogger("athena.backups")

NS = "backups"
EVERY = {"off": "Off", "hourly": "Every hour", "daily": "Every day", "weekly": "Every week"}
DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
DEFAULTS: dict[str, Any] = {"every": "off", "time": "02:00", "weekday": 6, "to": "local", "keep_last": 14, "keep_days": 0, "encrypt": False}
BEAT = 20.0  # seconds between a running backup's signs of life
DEAD_AFTER = timedelta(minutes=5)  # a running backup without one for this long was cut short
LATE = timedelta(minutes=15)  # a scheduled time found this late means Athena wasn't running
OVERDUE = timedelta(hours=1)  # after this, a scheduled time with no backup is a problem of its own
RECONCILE_EVERY = timedelta(hours=1)
COPY_FRESH = timedelta(hours=26)  # a nightly command-line copy counts as working this long
BUSY = "a backup is already running"


class BackupBusy(BackupError):
    pass


def iso(at: datetime | None) -> str | None:
    return at.isoformat(timespec="seconds") + "Z" if at else None


def size_words(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" or size >= 100 else f"{size:.1f} {unit}"
        size /= 1024
    return ""


def latest_slot(cfg: dict[str, Any], tz: ZoneInfo, at: datetime) -> datetime | None:
    """The last scheduled time at or before `at` (both UTC, without a time zone, like the database)."""
    if cfg["every"] == "off":
        return None
    hour, minute = (int(x) for x in cfg["time"].split(":"))
    local = at.replace(tzinfo=UTC).astimezone(tz)
    if cfg["every"] == "hourly":
        slot = at - timedelta(minutes=(local.minute - minute) % 60, seconds=at.second, microseconds=at.microsecond)
        return slot
    for back in range(9):
        slot = _on(local.date() - timedelta(days=back), hour, minute, tz)
        if slot <= at and (cfg["every"] == "daily" or (local.date() - timedelta(days=back)).weekday() == cfg["weekday"]):
            return slot
    return None  # unreachable: nine days hold every weekday


def next_slot(cfg: dict[str, Any], tz: ZoneInfo, at: datetime) -> datetime | None:
    if cfg["every"] == "off":
        return None
    if cfg["every"] == "hourly":
        return latest_slot(cfg, tz, at) + timedelta(hours=1)  # type: ignore[operator]
    hour, minute = (int(x) for x in cfg["time"].split(":"))
    today = at.replace(tzinfo=UTC).astimezone(tz).date()
    for ahead in range(9):
        day = today + timedelta(days=ahead)
        slot = _on(day, hour, minute, tz)
        if slot > at and (cfg["every"] == "daily" or day.weekday() == cfg["weekday"]):
            return slot
    return None


def _on(day: date, hour: int, minute: int, tz: ZoneInfo) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz).astimezone(UTC).replace(tzinfo=None)


class BackupService:
    """Makes, lists, keeps and hands out backups. Works without a running Athena (the command line)."""

    def __init__(self, db: Database, config: Config, box: Callable[[], SecretBox], storage: StorageService):
        self.db, self.config, self._box, self.storage = db, config, box, storage
        self.org_id = config.organization_id
        self.local = LocalStorage(Path(config.backups.dir).expanduser() if config.backups.dir else Path(config.data_dir).expanduser() / "backups")
        self.tz = ZoneInfo(config.timezone)
        self._thread: threading.Thread | None = None
        self._looking: threading.Thread | None = None

    # ----- settings ------------------------------------------------------------------------------------------------

    def settings(self) -> dict[str, Any]:
        return {**DEFAULTS, **(self.db.kv_get(NS, "settings") or {})}

    def save(self, values: dict[str, Any], *, by: str) -> dict[str, Any]:
        """Check and save the schedule. A setting that could not work (a bucket that doesn't answer, encryption without a
        key) is refused now, not at two in the morning."""
        old = self.settings()
        v = {k: values.get(k, old[k]) for k in DEFAULTS}
        if v["every"] not in EVERY:
            raise BackupError(f"the schedule is one of {', '.join(EVERY)}")
        if v["to"] not in BACKENDS:
            raise BackupError("backups go to local or s3")
        if not isinstance(v["time"], str) or not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", v["time"]):
            raise BackupError("the time is hours and minutes, like 02:00")
        for key, name, top in (("weekday", "the weekday", 6), ("keep_last", "how many to keep", 1000), ("keep_days", "how many days to keep", 3650)):
            try:
                v[key] = int(str(v[key]).strip() or 0)
            except ValueError:
                raise BackupError(f"{name} must be a number") from None
            if not 0 <= v[key] <= top:
                raise BackupError(f"{name} must be between 0 and {top}")
        if not isinstance(v["encrypt"], bool):
            raise BackupError("encrypt is true or false")
        if v["encrypt"]:
            backup_key()
        if v["to"] == "s3":
            try:
                self.storage.open_s3(self.storage.settings().s3).check()
            except StorageError as e:
                raise BackupError(f"the bucket can't be used: {e}") from None
        when = ("every", "time", "weekday")
        # A new schedule starts at its next time. Without this, saving "daily at 02:00" at noon would count as ten hours late.
        since = old.get("since") if old["every"] != "off" and all(v[k] == old[k] for k in when) else iso(now())
        self.db.kv_set(NS, "settings", {**v, "since": since, "by": by, "at": iso(now())})
        self.db.audit(self.org_id, by, "backup.settings_changed", **v)
        return v

    # ----- where they are ------------------------------------------------------------------------------------------

    def _place(self, destination: str) -> tuple[Storage, str]:
        """A destination's storage, and the folder of its archives in it."""
        if destination == "local":
            return self.local, ""
        return self.storage.open_s3(self.storage.settings().s3), f"{org_folder(self.org_id)}/backups/"

    def archives(self, destination: str) -> dict[str, int]:
        """Every archive that is really there, with its size. Anything not named by Athena is left out."""
        store, folder = self._place(destination)
        if destination == "local" and not self.local.root.is_dir() and self.config.backups.dir:
            raise StorageError("the backup folder isn't there (a disk that isn't mounted?)")
        return {f.key[len(folder):]: f.size for f in store.list(folder.rstrip("/")) if NAME.fullmatch(f.key[len(folder):])}

    def open(self, destination: str, name: str) -> Iterator[bytes]:
        if not NAME.fullmatch(name):
            raise BackupError("that isn't the name of a backup")
        store, folder = self._place(destination)
        return store.get(folder + name)

    def get(self, backup_id: str) -> Backup | None:
        with self.db.session() as s:
            row = s.get(Backup, backup_id)
            return row if row is not None and row.org_id == self.org_id else None

    def rows(self, limit: int = 50) -> list[Backup]:
        with self.db.session() as s:
            return list(s.scalars(select(Backup).where(Backup.org_id == self.org_id).order_by(Backup.started_at.desc()).limit(limit)))

    def reconcile(self, destination: str) -> dict[str, int]:
        """Compare the list with what is there: an archive someone removed is "missing", and is good again once it's back."""
        there = self.archives(destination)
        with self.db.session() as s:
            for row in s.scalars(select(Backup).where(Backup.org_id == self.org_id, Backup.destination == destination,
                                                      Backup.status.in_(("ok", "missing")))):
                row.status = "ok" if there.get(row.name) == row.size else "missing"
        return there

    def unlisted(self, destination: str) -> list[tuple[str, int]]:
        """Archives with no row: from before a restore, or copied in by hand. They can be restored; Athena never deletes them."""
        there = self.archives(destination)
        with self.db.session() as s:
            known = set(s.scalars(select(Backup.name).where(Backup.org_id == self.org_id)))
        return sorted(((n, size) for n, size in there.items() if n not in known), reverse=True)

    # ----- making one ----------------------------------------------------------------------------------------------

    def begin(self, *, trigger: str, by: str, slot: datetime | None = None) -> Backup:
        """Take the lock. Raises BackupBusy while another backup runs, here or in another process."""
        self.clear_dead()
        cfg = self.settings()
        row = Backup(org_id=self.org_id, trigger=trigger, created_by=by[:100], slot=slot, lock=self.org_id, destination=cfg["to"],
                     encrypted=cfg["encrypt"], name=new_name(cfg["encrypt"]))
        try:
            with self.db.session() as s:
                s.add(row)
        except IntegrityError:
            raise BackupBusy(BUSY) from None
        return row

    def start(self, *, trigger: str, by: str, slot: datetime | None = None) -> Backup:
        """Make a backup in the background."""
        row = self.begin(trigger=trigger, by=by, slot=slot)
        self._thread = threading.Thread(target=self.run, args=(row,), name="athena-backup", daemon=True)
        self._thread.start()
        return row

    def wait(self, seconds: float = 60) -> None:
        """Until the backup this process started is done (tests and the command line)."""
        if self._thread is not None:
            self._thread.join(seconds)

    def run(self, row: Backup) -> Backup:
        """Make the backup `row` stands for. Never raises: how it ended is in the row."""
        started, done = time.monotonic(), threading.Event()

        def beat() -> None:
            while not done.wait(BEAT):
                try:
                    with self.db.session() as s:
                        s.execute(update(Backup).where(Backup.id == row.id).values(heartbeat_at=now()))
                except Exception:  # noqa: BLE001 - a busy database: the next beat tries again
                    log.warning("backup %s couldn't note that it is alive", row.id)

        threading.Thread(target=beat, name="athena-backup-beat", daemon=True).start()
        values: dict[str, Any]
        try:
            sha256, size = self._make(row)
            values = {"status": "ok", "sha256": sha256, "size": size, "error": ""}
        except Exception as e:  # noqa: BLE001 - every failure must end up on the page and with the team
            values = {"status": "failed", "error": self._words(e)}
            if not isinstance(e, (BackupError, StorageError)):
                log.exception("backup %s failed", row.id)
        finally:
            done.set()
        values |= {"seconds": round(time.monotonic() - started, 1), "finished_at": now(), "lock": None}
        with self.db.session() as s:
            s.execute(update(Backup).where(Backup.id == row.id).values(**values))
        ok = values["status"] == "ok"
        self.db.audit(self.org_id, row.created_by, "backup.created" if ok else "backup.failed", backup=row.id, name=row.name, trigger=row.trigger,
                      destination=row.destination, **({"size": values["size"], "encrypted": row.encrypted} if ok else {"error": values["error"]}))
        if ok:
            try:
                self.prune(row.destination)
            except Exception as e:  # noqa: BLE001 - the backup itself is fine; the next one prunes
                log.warning("old backups weren't removed: %s", self._words(e))
        return self.get(row.id) or row

    @staticmethod
    def _words(e: Exception) -> str:
        if isinstance(e, OSError):
            text = "the disk is full" if e.errno == 28 else f"couldn't write the backup: {e.strerror or type(e).__name__}"
        elif isinstance(e, (BackupError, StorageError)):
            text = str(e)
        else:
            text = f"something went wrong ({type(e).__name__}). Athena's log has the details"
        return forget_known(text)[:500]

    def _make(self, row: Backup) -> tuple[str, int]:
        work = self.local.root / f".work-{row.id}"
        try:
            work.mkdir(mode=0o700, parents=True)
            made = work / row.name
            root = self.local.root
            with self.db.session() as s:
                originals = [{"key": f.key, "size": f.size, "sha256": f.sha256} for f in s.scalars(
                    select(StoredFile).where(StoredFile.org_id == self.org_id, StoredFile.backend == "s3").order_by(StoredFile.key))]
            sha256, size = write_archive(self.config, self.db, made, work, encrypt=row.encrypted, backup_id=row.id,
                                         key_check=key_check(self.config, self._box), bucket_files=originals, leave_out={root})
            backup_archive.unpack(made)  # read it all back: a backup nobody can read is worse than a failed one
            store, folder = self._place(row.destination)
            if row.destination == "local":
                os.replace(made, self.local.path(row.name))
            else:
                key = folder + row.name
                try:
                    with made.open("rb") as f:
                        store.put(key, f, size, "application/octet-stream")
                    if sha256_of(store.get(key)) != (sha256, size):
                        raise StorageError("the copy in the bucket isn't what was sent")
                except BaseException:
                    with contextlib.suppress(StorageError):
                        store.delete(key)
                    raise
            return sha256, size
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def clear_dead(self) -> None:
        """A backup that was cut short (Athena stopped, the server went down) frees its lock and its work folder."""
        with self.db.session() as s:
            dead = list(s.scalars(select(Backup).where(Backup.org_id == self.org_id, Backup.lock.is_not(None),
                                                       Backup.heartbeat_at < now() - DEAD_AFTER)))
            for row in dead:
                row.status, row.lock, row.finished_at = "failed", None, now()
                row.error = "it was cut short: Athena or the server stopped while it ran"
        for row in dead:
            shutil.rmtree(self.local.root / f".work-{row.id}", ignore_errors=True)
            self.db.audit(self.org_id, row.created_by, "backup.failed", backup=row.id, name=row.name, trigger=row.trigger, error=row.error)

    # ----- keeping and removing ------------------------------------------------------------------------------------

    def prune(self, destination: str) -> list[str]:
        """Delete the archives no rule keeps. Only ones Athena made and listed, whose file is still what it wrote, and never
        the newest good one. When the destination can't be listed nothing is deleted."""
        cfg = self.settings()
        self.reconcile(destination)
        if not cfg["keep_last"] and not cfg["keep_days"]:
            return []
        oldest = now() - timedelta(days=cfg["keep_days"])
        with self.db.session() as s:
            good = list(s.scalars(select(Backup).where(Backup.org_id == self.org_id, Backup.destination == destination, Backup.status == "ok")
                                  .order_by(Backup.started_at.desc())))
        store, folder = self._place(destination)
        gone = []
        for n, row in enumerate(good):
            if n == 0 or n < cfg["keep_last"] or (cfg["keep_days"] and row.started_at >= oldest) or not NAME.fullmatch(row.name):
                continue
            store.delete(folder + row.name)
            with self.db.session() as s:
                if (old := s.get(Backup, row.id)) is not None:
                    s.delete(old)
            self.db.audit(self.org_id, "athena", "backup.deleted", backup=row.id, name=row.name, destination=destination, made=iso(row.started_at))
            gone.append(row.name)
        return gone

    def migrate(self, to: str, *, by: str = "cli", remove_source: bool = False, say: Callable[[str], None] = lambda _: None) -> dict[str, int]:
        """Copy every listed archive to the other place, as `athena storage migrate` does with uploads. The schedule's own
        destination stays what Settings → Backups says."""
        with self.db.session() as s:
            rows = list(s.scalars(select(Backup).where(Backup.org_id == self.org_id, Backup.destination != to, Backup.status == "ok")))
        done = failed = 0
        target, folder = self._place(to) if rows else (self.local, "")
        for row in rows:
            try:
                source, its_folder = self._place(row.destination)
                copy_checked(source, target, its_folder + row.name, row.sha256, to_key=folder + row.name)
            except StorageError as e:
                failed += 1
                say(f"{row.name}: {e}")
                continue
            with self.db.session() as s:
                still = s.execute(update(Backup).where(Backup.id == row.id).values(destination=to)).rowcount  # type: ignore[attr-defined]
            if not still:  # rotated away meanwhile: the copy goes too
                delete_or_say(target, folder + row.name, row.name, say)
                continue
            done += 1
            if remove_source:
                delete_or_say(source, its_folder + row.name, row.name, say)
        if rows:
            self.db.audit(self.org_id, by, "backup.migrated", to=to, archives=done, failed=failed, removed_source=remove_source)
        return {"moved": done, "failed": failed}

    # ----- the schedule --------------------------------------------------------------------------------------------

    def tick(self) -> None:
        """Called every minute by Athena's loop, whatever Settings → Background says."""
        self.clear_dead()
        self._look()
        cfg, at = self.settings(), now()
        slot = latest_slot(cfg, self.tz, at)
        if slot is None or slot <= self._covered(cfg):
            return
        late = at - slot > LATE
        try:
            if late:  # Athena was down. Say so, and make one now rather than wait for the next time.
                with self.db.session() as s:
                    s.add(Backup(org_id=self.org_id, status="missed", trigger="schedule", created_by="athena", slot=slot, started_at=slot,
                                 finished_at=at, destination=cfg["to"], error=f"Athena wasn't running at {self.local_time(slot)}"))
                self.db.audit(self.org_id, "athena", "backup.missed", slot=iso(slot))
            self.start(trigger="schedule", by="athena", slot=None if late else slot)
        except BackupBusy:
            pass  # the one that is running now covers this time
        except IntegrityError:
            pass  # another process that shares the database took this time
        self.db.kv_set(NS, "covered", iso(slot))

    def _covered(self, cfg: dict[str, Any]) -> datetime:
        """Scheduled times up to this one are dealt with."""
        marks = [m for m in (cfg.get("since"), self.db.kv_get(NS, "covered")) if m]
        return max((datetime.fromisoformat(m.rstrip("Z")) for m in marks), default=now())

    def _look(self) -> None:
        """Once an hour, check the archives are still there. On its own thread: a dead bucket must not hold the loop."""
        last = self.db.kv_get(NS, "looked")
        if (last and now() - datetime.fromisoformat(last.rstrip("Z")) < RECONCILE_EVERY) or (self._looking and self._looking.is_alive()):
            return
        with self.db.session() as s:
            places = set(s.scalars(select(Backup.destination).where(Backup.org_id == self.org_id, Backup.status.in_(("ok", "missing")))))
        if not places:
            return
        self.db.kv_set(NS, "looked", iso(now()))

        def look() -> None:
            for place in places:
                try:
                    self.reconcile(place)
                except Exception as e:  # noqa: BLE001 - it may be back in an hour; a backup that fails says so itself
                    log.warning("the backups in %s couldn't be checked: %s", BACKENDS[place], self._words(e))

        self._looking = threading.Thread(target=look, name="athena-backup-look", daemon=True)
        self._looking.start()

    def alerts(self) -> list[tuple[str, str]]:
        """What the team hasn't been told yet: (backup id, text). Each is claimed, so two processes don't both tell it;
        unclaim() gives one back when telling failed."""
        with self.db.session() as s:
            rows = list(s.scalars(select(Backup).where(Backup.org_id == self.org_id, Backup.status.in_(("failed", "missed")),
                                                       Backup.alerted.is_(False)).order_by(Backup.started_at)))
        out = []
        for row in rows:
            with self.db.session() as s:
                mine = s.execute(update(Backup).where(Backup.id == row.id, Backup.alerted.is_(False)).values(alerted=True)).rowcount  # type: ignore[attr-defined]
            if not mine:
                continue
            good = self.last_good()
            last = f"The last good one is from {self.local_time(good.started_at)}." if good else "There is no good backup yet."
            text = (f"A scheduled backup was missed: {row.error}. Athena makes one now." if row.status == "missed" else
                    f"Athena's backup failed: {row.error}.")
            out.append((row.id, f"{text} {last} An Admin can look in Settings → Backups."))
        return out

    def unclaim(self, backup_id: str) -> None:
        with self.db.session() as s:
            s.execute(update(Backup).where(Backup.id == backup_id).values(alerted=False))

    # ----- how it is going -----------------------------------------------------------------------------------------

    def local_time(self, at: datetime) -> str:
        return at.replace(tzinfo=UTC).astimezone(self.tz).strftime("%-d %b %Y, %H:%M")

    def last_good(self) -> Backup | None:
        with self.db.session() as s:
            return s.scalars(select(Backup).where(Backup.org_id == self.org_id, Backup.status == "ok").order_by(Backup.started_at.desc())).first()

    def command_line_copy(self) -> datetime | None:
        """When `athena backup` (the nightly job in deploy/backup/) last wrote a copy of the database."""
        beside = Path(self.config.source_path).parent / "backups" if self.config.source_path else None
        found = [p.stat().st_mtime for folder in {self.local.root, Path(self.config.data_dir).expanduser() / "backups", beside} if folder
                 for p in folder.glob("athena-[0-9]*T[0-9]*Z.db") if p.is_file()]
        return datetime.fromtimestamp(max(found), UTC).replace(tzinfo=None) if found else None

    def state(self) -> dict[str, Any]:
        """Are backups working? For Settings → Backups and Health: {level: ok|warn|bad, word, detail, …}."""
        cfg, at = self.settings(), now()
        good, copy = self.last_good(), self.command_line_copy()
        with self.db.session() as s:
            newest = s.scalars(select(Backup).where(Backup.org_id == self.org_id, Backup.status.in_(("ok", "failed", "missed", "missing")))
                               .order_by(Backup.started_at.desc())).first()
            running = s.scalars(select(Backup).where(Backup.org_id == self.org_id, Backup.lock.is_not(None))).first()
        if running is not None and running.heartbeat_at < at - DEAD_AFTER:
            running = None  # cut short; the next tick records it
        slot = latest_slot(cfg, self.tz, at)
        overdue = slot is not None and slot > self._covered(cfg) and at - slot > OVERDUE
        fresh_copy = copy is not None and at - copy < COPY_FRESH
        if newest is not None and newest.status in ("failed", "missed") and not (cfg["every"] == "off" and copy and copy > newest.started_at):
            level, word, detail = "bad", "The last backup failed" if newest.status == "failed" else "A backup was missed", newest.error
        elif newest is not None and newest.status == "missing" and good is None and cfg["every"] != "off":
            level, word, detail = "bad", "The backups are gone", "their files aren't where Athena put them"
        elif overdue:
            level, word, detail = "bad", "A backup is overdue", "the schedule is on, but nothing ran. Is Athena's loop (athena serve) running?"
        elif cfg["every"] != "off":
            level, word, detail = "ok", "Backups are on", "" if good else "the first one hasn't run yet"
        elif fresh_copy:
            level, word, detail = "ok", "The nightly job works", "its copies hold the database and the console's changes, not uploaded files"
        else:
            level, word, detail = "warn", "No backup is scheduled", ""
        return {"level": level, "word": word, "detail": detail, "running": running, "last_good": good, "next": next_slot(cfg, self.tz, at),
                "command_line_copy": copy, "schedule": self.schedule_words(cfg)}

    def schedule_words(self, cfg: dict[str, Any]) -> str:
        return {"off": "Off", "hourly": f"Every hour, at {cfg['time'][3:]} past", "daily": f"Every day at {cfg['time']}",
                "weekly": f"Every {DAYS[cfg['weekday']]} at {cfg['time']}"}[cfg["every"]]


def key_check(config: Config, box: Callable[[], SecretBox]) -> str | None:
    """A mark of the secret key, so a restore can say when the key is another one. It can't be turned back into the key.
    None when this install has no key yet (a backup never makes one)."""
    if not os.environ.get(ENV_KEY, "").strip() and not (Path(config.data_dir).expanduser() / "secret.key").is_file():
        return None
    return box().derive("backup key check").hex()[:16]
