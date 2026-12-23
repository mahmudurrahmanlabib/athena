"""Settings → Backups (#48): whole archives on a schedule or on demand, who may see them, what is never in one, how long
they stay, and `athena backup restore` with everything it refuses. The bucket is a fake (fake_s3.py); CI also runs the
round trips against MinIO and PostgreSQL 16 (test_backups_servers.py)."""

from __future__ import annotations

import gzip
import io
import json
import os
import re
import shutil
import sqlite3
import tarfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena import backups as backups_module
from athena import cli, running
from athena.backup import BackupError
from athena.backup_archive import NAME, belongs, new_name, unpack
from athena.backup_restore import restore
from athena.backups import BackupBusy, latest_slot, next_slot
from athena.config import load_config
from athena.db import AuditEvent, now
from athena.db_accounts import UserSession
from athena.db_autosend import AutoSend
from athena.db_backups import Backup
from athena.identity import CLI
from athena.runtime import Athena
from athena.web.app import create_app
from fake_s3 import running as fake_bucket

from conftest import FakeClient

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
GOOD = "correct horse battery staple"
KEY = "k" * 40  # a fake server key
BACKUP_KEY = "a fake backup key for tests"
DHAKA = ZoneInfo("Asia/Dhaka")


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    """An install in a folder of its own, with athena.yaml, as an operator has it."""
    monkeypatch.setenv("ATHENA_SECRET_KEY", KEY)
    for name in ("ATHENA_BACKUP_KEY", "ATHENA_DATABASE_URL", "ATHENA_OVERRIDE", "ATHENA_DATA_DIR"):
        monkeypatch.delenv(name, raising=False)
    root = tmp_path / "home"
    root.mkdir()
    (root / "athena.yaml").write_text(
        f"organization_id: test\norganization_name: Test\ndata_dir: {root / 'data'}\ntimezone: Asia/Dhaka\nproducts: [Klasio, Dokan]\n"
        "features: {accounts: true, setup_ui: true}\ndiagnostics_allow_private_targets: true\n")
    return root


def _start(home: Path) -> Athena:
    athena = Athena(load_config(home / "athena.yaml"), client=FakeClient([]))
    if athena.accounts is not None:
        athena.accounts.hasher = FAST
    return athena


@pytest.fixture
def athena(home) -> Athena:
    return _start(home)


def _make(athena: Athena, **kw) -> Backup:
    return athena.backups.run(athena.backups.begin(trigger=kw.pop("trigger", "manual"), by="test", **kw))


def _archive(athena: Athena, row: Backup) -> Path:
    return athena.backups.local.root / row.name


def _members(path: Path) -> list[str]:
    with tarfile.open(path) as tar:
        return tar.getnames()


def _audits(athena: Athena, action: str) -> list[AuditEvent]:
    with athena.db.session() as s:
        return list(s.scalars(select(AuditEvent).where(AuditEvent.action == action)))


def _restore(home: Path, wanted, **kw):
    said: list[str] = []
    aside = restore(load_config(home / "athena.yaml"), home / "athena.yaml", str(wanted), say=said.append, **kw)
    return aside, "\n".join(said)


def _stop(athena: Athena) -> None:
    athena.db.engine.dispose()


def _schedule(athena: Athena, *, since: datetime, **values) -> None:
    athena.backups.save({"every": "daily", "time": "02:00", **values}, by="test")
    athena.db.kv_set("backups", "settings", {**athena.backups.settings(), "since": since.isoformat() + "Z"})


# ----- what is in one ---------------------------------------------------------------------------------------------------


def test_a_backup_holds_the_database_the_settings_and_the_files_but_never_a_key(athena, home):
    data = home / "data"
    (data / "avatars").mkdir()
    (data / "avatars" / "a.png").write_bytes(b"picture")
    for rel in ("secret.key", "secret.key.old", ".env", "prod.env", "ai/person/token.json", "chat-ui/cache", "backups/other.txt", "old.db"):
        (data / rel).parent.mkdir(parents=True, exist_ok=True)
        (data / rel).write_text("a fake secret that must stay")
    (data / "avatars" / "link").symlink_to(home / "athena.yaml")
    row = _make(athena)
    assert row.status == "ok", row.error
    archive = _archive(athena, row)
    names = _members(archive)
    assert set(names) == {"database/athena.db", "config/athena.yaml", "data/avatars/a.png", "manifest.json"}
    assert oct(archive.stat().st_mode & 0o777) == "0o600" and archive.stat().st_size == row.size
    manifest = unpack(archive)
    assert manifest["database"] == "sqlite" and "1502_backups" in manifest["migrations"] and manifest["athena"] and manifest["made_at"].endswith("Z")
    assert KEY not in json.dumps(manifest)
    assert [p.name for p in athena.backups.local.root.iterdir() if p.name.startswith(".")] == []  # no work folder is left


def test_a_file_that_holds_the_server_key_stops_the_backup(athena, home):
    (home / "data" / "notes").mkdir()
    (home / "data" / "notes" / "todo.txt").write_text("x" * 300_000 + KEY)
    row = _make(athena)
    assert row.status == "failed" and "secret key" in row.error and KEY not in row.error
    assert list(athena.backups.local.root.iterdir()) == []


def test_settings_first_saved_in_the_console_since_the_start_are_in_the_backup(athena, home):
    (home / "athena.override.yaml").write_text("timezone: UTC\n")
    (home / "athena.override.yaml.trusted.json").write_text("{}")
    names = _members(_archive(athena, _make(athena)))
    assert {"config/athena.override.yaml", "config/athena.override.yaml.trusted.json"} <= set(names)


def test_an_encrypted_backup_opens_only_with_its_own_key(athena, monkeypatch, tmp_path):
    with pytest.raises(BackupError, match="ATHENA_BACKUP_KEY"):
        athena.backups.save({"encrypt": True}, by="test")
    monkeypatch.setenv("ATHENA_BACKUP_KEY", BACKUP_KEY)
    athena.backups.save({"encrypt": True}, by="test")
    row = _make(athena)
    archive = _archive(athena, row)
    assert row.status == "ok" and row.name.endswith(".enc") and b"SQLite" not in archive.read_bytes()
    assert unpack(archive)["backup"] == row.id
    whole = archive.read_bytes()
    for n, damaged in enumerate((whole[:-1], whole[:-20], whole[:200] + bytes([whole[200] ^ 1]) + whole[201:], whole[:20])):
        (tmp_path / f"{n}").write_bytes(damaged)
        with pytest.raises(BackupError):
            unpack(tmp_path / f"{n}")
    monkeypatch.setenv("ATHENA_BACKUP_KEY", BACKUP_KEY + "x")
    with pytest.raises(BackupError, match="isn't the key"):
        unpack(archive)


@pytest.mark.parametrize("rel", ["../x", "a/../b", "/etc/passwd", "secret.key", "a/secret.key", "ai/x", "chat-ui/x", "backups/x", "athena.db-wal",
                                 "x/.ssh", "before-restore-1/x", "athena.running", "athena.yaml", "a\\b", "SECRET.KEY", "AI/x", "Chat-UI/x"])
def test_files_that_never_go_in_never_come_out_either(rel):
    assert not belongs(rel)


# ----- one at a time, and failures ---------------------------------------------------------------------------------------


def test_only_one_backup_runs_at_a_time_and_a_dead_one_lets_go(athena):
    first = athena.backups.begin(trigger="manual", by="test")
    with pytest.raises(BackupBusy):
        athena.backups.begin(trigger="manual", by="test")
    with athena.db.session() as s:
        s.get(Backup, first.id).heartbeat_at = now() - timedelta(minutes=10)
    assert _make(athena).status == "ok"
    assert athena.backups.get(first.id).status == "failed" and "cut short" in athena.backups.get(first.id).error


def test_a_full_disk_leaves_nothing_behind_and_says_so(athena, monkeypatch):
    def full(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(backups_module, "write_archive", full)
    row = _make(athena)
    assert (row.status, row.error, row.lock) == ("failed", "the disk is full", None)
    assert list(athena.backups.local.root.iterdir()) == []
    assert athena.backups.state()["level"] == "bad" and len(_audits(athena, "backup.failed")) == 1


# ----- the schedule -----------------------------------------------------------------------------------------------------


def test_scheduled_times_follow_the_installs_time_zone():
    daily = {"every": "daily", "time": "02:00", "weekday": 6}
    at = datetime(2026, 12, 23, 12, 0)  # a Wednesday, 18:00 in Dhaka
    assert latest_slot(daily, DHAKA, at) == datetime(2026, 12, 22, 20, 0) and next_slot(daily, DHAKA, at) == datetime(2026, 12, 23, 20, 0)
    weekly = {**daily, "every": "weekly"}
    assert latest_slot(weekly, DHAKA, at) == datetime(2026, 12, 19, 20, 0) and next_slot(weekly, DHAKA, at) == datetime(2026, 12, 26, 20, 0)
    hourly = {**daily, "every": "hourly", "time": "00:15"}
    assert latest_slot(hourly, DHAKA, at) == datetime(2026, 12, 23, 11, 15) and next_slot(hourly, DHAKA, at) == datetime(2026, 12, 23, 12, 15)
    assert latest_slot({**daily, "every": "off"}, DHAKA, at) is None


async def test_a_scheduled_backup_runs_from_athenas_loop_with_nobody_signed_in(athena, monkeypatch):
    if athena.background is not None:
        monkeypatch.setattr(type(athena.background), "paused", lambda *a, **k: True, raising=False)
    slot = latest_slot({"every": "daily", "time": "02:00"}, DHAKA, now())
    at = slot + timedelta(minutes=1)
    _schedule(athena, since=slot - timedelta(hours=1))
    monkeypatch.setattr(backups_module, "now", lambda: at)
    await athena.tick()
    athena.backups.wait()
    await athena.tick()  # the same time is done once
    athena.backups.wait()
    rows = athena.backups.rows()
    assert [(r.status, r.trigger, r.created_by, r.slot) for r in rows] == [("ok", "schedule", "athena", slot)]
    assert athena.backups.state()["word"] == "Backups are on"


def test_turning_the_schedule_on_does_not_count_earlier_times_as_missed(athena):
    athena.backups.save({"every": "daily", "time": "00:00"}, by="test")
    athena.backups.tick()
    assert athena.backups.rows() == [] and athena.backups.state()["level"] == "ok"


async def test_a_missed_or_failed_backup_alerts_the_team_once_and_shows_on_health(athena, monkeypatch):
    slot = latest_slot({"every": "daily", "time": "02:00"}, DHAKA, now())
    _schedule(athena, since=slot - timedelta(hours=1))
    monkeypatch.setattr(backups_module, "now", lambda: slot + timedelta(hours=3))
    monkeypatch.setattr(backups_module, "write_archive", lambda *a, **k: (_ for _ in ()).throw(BackupError("the bucket is on fire")))
    told: list[tuple[str, str]] = []

    async def tell(text, **kw):
        told.append((text, kw.get("kind")))

    monkeypatch.setattr(athena.dispatcher, "notify_team", tell)
    await athena._backups()
    athena.backups.wait()
    await athena._backups()
    await athena._backups()
    texts = " ".join(t for t, _ in told)
    assert len(told) == 2 and {k for _, k in told} == {"backup_failed"} and "missed" in texts and "on fire" in texts
    app = create_app(athena)
    _person(athena, "admin", "ada")
    page = _client(app, "ada").get("/settings/health").text
    assert "Backups" in page and "The last backup failed" in page and "on fire" not in page  # the reason is on the Admins' page


async def test_an_alert_that_could_not_be_sent_is_tried_again(athena, monkeypatch):
    monkeypatch.setattr(backups_module, "write_archive", lambda *a, **k: (_ for _ in ()).throw(BackupError("no")))
    _make(athena)

    async def broken(*a, **k):
        raise RuntimeError("Slack is down")

    monkeypatch.setattr(athena.dispatcher, "notify_team", broken)
    with pytest.raises(RuntimeError):
        await athena._backups()
    assert len(athena.backups.alerts()) == 1


async def test_one_alert_that_fails_does_not_lose_the_others(athena, monkeypatch):
    monkeypatch.setattr(backups_module, "write_archive", lambda *a, **k: (_ for _ in ()).throw(BackupError("no")))
    _make(athena)
    _make(athena)
    told = []

    async def first_only(words, **k):
        if told:
            raise RuntimeError("Slack is down")
        told.append(words)

    monkeypatch.setattr(athena.dispatcher, "notify_team", first_only)
    _make(athena)
    with pytest.raises(RuntimeError):
        await athena._backups()
    assert len(told) == 1 and len(athena.backups.alerts()) == 2


# ----- keeping and removing ---------------------------------------------------------------------------------------------


def _age(athena: Athena, row: Backup, days: int) -> None:
    with athena.db.session() as s:
        s.get(Backup, row.id).started_at = now() - timedelta(days=days)


def test_old_backups_go_but_never_the_last_good_one_or_a_file_athena_did_not_make(athena):
    root = athena.backups.local.root
    old = [_make(athena) for _ in range(3)]
    for n, row in enumerate(old):
        _age(athena, row, 30 + n)
    stranger = root / new_name(False)
    stranger.write_bytes(b"named like ours, but no row says Athena made it")
    (root / "athena-20260101T000000Z.db").write_bytes(b"the nightly job's copy")
    athena.backups.save({"keep_last": 1, "keep_days": 7}, by="test")
    assert len(athena.backups.prune("local")) == 2  # the newest good one stays, however old
    assert _archive(athena, old[0]).is_file() and stranger.is_file() and (root / "athena-20260101T000000Z.db").is_file()
    athena.backups.save({"keep_last": 0, "keep_days": 1}, by="test")
    assert athena.backups.prune("local") == [] and _archive(athena, old[0]).is_file()


def test_a_newer_backup_that_is_gone_does_not_let_the_last_real_one_go(athena):
    real, lost = _make(athena), _make(athena)
    _age(athena, real, 30)
    _archive(athena, lost).unlink()
    athena.backups.save({"keep_last": 1, "keep_days": 0}, by="test")
    assert athena.backups.prune("local") == [] and _archive(athena, real).is_file()
    assert athena.backups.get(lost.id).status == "missing"


def test_a_failed_backup_deletes_nothing(athena, monkeypatch):
    kept = [_make(athena), _make(athena)]
    athena.backups.save({"keep_last": 1}, by="test")
    monkeypatch.setattr(backups_module, "write_archive", lambda *a, **k: (_ for _ in ()).throw(BackupError("no")))
    _make(athena)
    assert all(_archive(athena, r).is_file() for r in kept)


# ----- who may see them -------------------------------------------------------------------------------------------------


def _person(athena: Athena, role: str, name: str) -> str:
    user, temp = athena.accounts.create(email=f"{name}@example.com", role=role, name=name.title(), by=CLI)
    athena.accounts.change_password(user.id, temp, GOOD)
    return user.id


def _client(app, name: str) -> TestClient:
    c = TestClient(app)
    r = c.post("/api/auth/login", json={"email": f"{name}@example.com", "password": GOOD})
    assert r.status_code == 200, r.text
    c.headers["X-CSRF-Token"] = r.json().get("csrf", "")
    return c


def test_only_an_admin_sees_downloads_or_changes_backups(athena):
    row = _make(athena)
    app = create_app(athena)
    asks = [("GET", "/settings/backups"), ("GET", f"/settings/backups/{row.id}/download"), ("POST", "/settings/backups"),
            ("POST", "/settings/backups/run"), ("GET", "/api/backups"), ("GET", f"/api/backups/{row.id}/download"),
            ("PUT", "/api/backups/settings"), ("POST", "/api/backups")]
    for role in ("lead", "engineer", "viewer"):
        _person(athena, role, role)
        c = _client(app, role)
        for method, url in asks:
            assert c.request(method, url, json={} if method == "PUT" else None, follow_redirects=False).status_code == 403, (role, method, url)
        assert "/settings/backups\"" not in c.get("/account").text
    out = TestClient(app)
    assert all(out.request(m, u, follow_redirects=False).status_code in (303, 401, 403) for m, u in asks)
    assert len(athena.backups.rows()) == 1 and _audits(athena, "backup.downloaded") == []

    _person(athena, "admin", "ada")
    got = _client(app, "ada").get(f"/settings/backups/{row.id}/download")
    assert got.content == _archive(athena, row).read_bytes() and got.headers["content-length"] == str(row.size)
    assert got.headers["content-disposition"].startswith("attachment") and "no-store" in got.headers["cache-control"]
    assert len(_audits(athena, "backup.downloaded")) == 1


def test_the_page_saves_a_schedule_and_backs_up_now(athena):
    _person(athena, "admin", "ada")
    app = create_app(athena)
    c = _client(app, "ada")
    empty = c.get("/settings/backups").text
    assert "No backup is scheduled" in empty and "No backups yet" in empty and "Keep the secret key somewhere else" in empty
    token = re.search(r'name="token" value="([^"]+)"', empty).group(1)
    form = {"token": token, "every": "weekly", "time": "03:30", "weekday": "4", "to": "local", "keep_last": "5", "keep_days": "60"}
    assert c.post("/settings/backups", data={**form, "token": "wrong"}, follow_redirects=False).status_code == 403
    assert c.post("/settings/backups", data=form, follow_redirects=False).status_code == 303
    saved = athena.backups.settings()
    assert (saved["every"], saved["time"], saved["weekday"], saved["keep_last"], saved["keep_days"]) == ("weekly", "03:30", 4, 5, 60)
    bad = c.post("/settings/backups", data={**form, "keep_last": "many"})
    assert bad.status_code == 400 and "must be a number" in bad.text and athena.backups.settings()["keep_last"] == 5
    assert c.post("/settings/backups", data={**form, "every": "hourly", "minute": "5"}, follow_redirects=False).status_code == 303
    assert athena.backups.settings()["time"] == "00:05"
    assert c.post("/settings/backups/run", data={"token": token}, follow_redirects=False).status_code == 303
    athena.backups.wait()
    page = c.get("/settings/backups").text
    assert "Backups are on" in page and "Download" in page and "just now" in page
    assert len(_audits(athena, "backup.created")) == 1 and len(_audits(athena, "backup.settings_changed")) == 2
    running_one = athena.backups.begin(trigger="manual", by="test")
    page = c.get("/settings/backups").text
    assert "A backup is running" in page and 'http-equiv="refresh"' in page
    assert c.post("/settings/backups/run", data={"token": token}).status_code == 409 and c.post("/api/backups").status_code == 409
    athena.backups.run(running_one)


# ----- restoring --------------------------------------------------------------------------------------------------------


def test_a_fresh_install_gets_everything_back(athena, home, tmp_path, monkeypatch):
    user = _person(athena, "admin", "ada")
    athena.db.audit("test", "test", "seed.before", None)
    athena.secret_box  # noqa: B018 - this install uses its key
    (home / "data" / "avatars").mkdir()
    (home / "data" / "avatars" / "a.png").write_bytes(b"picture")
    _client(create_app(athena), "ada")  # a sign-in that must not come back to life
    with athena.db.session() as s:
        columns = {c.name for c in AutoSend.__table__.columns}
        planned = {"org_id": "test", "status": "scheduled"}
        needed = {c.name: 1 if "INT" in str(c.type) else (now() if "DATE" in str(c.type) else "x") for c in AutoSend.__table__.columns
                  if not c.nullable and c.default is None and c.name not in planned}
        assert "status" in columns
        s.add(AutoSend(**needed, **planned))
    row = _make(athena)
    archive = tmp_path / row.name
    shutil.copy(_archive(athena, row), archive)
    _stop(athena)
    shutil.rmtree(home / "data")

    _, said = _restore(home, archive)
    again = _start(home)
    assert again.accounts.get(user).email == "ada@example.com" and len(_audits(again, "seed.before")) == 1
    assert (home / "data" / "avatars" / "a.png").read_bytes() == b"picture"
    with again.db.session() as s:
        assert s.scalars(select(AutoSend)).one().status == "cancelled"  # nothing goes out on old data
        assert all(x.revoked_at for x in s.scalars(select(UserSession)))
    mine = again.backups.get(row.id)
    assert (mine.status, mine.sha256, mine.size, mine.lock) == ("ok", row.sha256, row.size, None)
    assert len(_audits(again, "backup.restored")) == 1 and "secret key" not in said and "wait" in said


def test_another_secret_key_is_said_plainly(athena, home, monkeypatch):
    row = _make(athena)
    _stop(athena)
    monkeypatch.setenv("ATHENA_SECRET_KEY", "z" * 40)
    _, said = _restore(home, row.name)
    assert "secret key isn't the one" in said
    monkeypatch.setenv("ATHENA_SECRET_KEY", f"{'z' * 40},{KEY}")  # rotated, with the old key still listed
    assert "secret key" not in _restore(home, row.name)[1]


def test_what_was_there_is_kept_aside(athena, home):
    row = _make(athena)
    athena.db.audit("test", "test", "seed.after", None)
    (home / "data" / "avatars").mkdir()
    (home / "data" / "avatars" / "new.png").write_bytes(b"newer")
    _stop(athena)
    aside, _ = _restore(home, row.name)
    assert (aside / "data" / "avatars" / "new.png").read_bytes() == b"newer" and not (home / "data" / "avatars" / "new.png").exists()
    kept = sqlite3.connect(aside / "database" / "athena.db")
    assert kept.execute("SELECT count(*) FROM audit_events WHERE action = 'seed.after'").fetchone()[0] == 1
    kept.close()
    assert _audits(_start(home), "seed.after") == [] and (home / "data" / "backups" / row.name).is_file()


def _rewrite(archive: Path, target: Path, change) -> Path:
    """The same archive with its members changed by `change(name, data) -> (name, data) | None`."""
    with tarfile.open(archive) as old, tarfile.open(target, "w:gz") as new:
        for m in old.getmembers():
            got = change(m.name, old.extractfile(m).read())
            if got is None:
                continue
            info = tarfile.TarInfo(got[0])
            info.size = len(got[1])
            new.addfile(info, io.BytesIO(got[1]))
    return target


def _manifest(**over):
    return lambda n, d: (n, json.dumps({**json.loads(d), **over}).encode()) if n == "manifest.json" else (n, d)


@pytest.mark.parametrize(("change", "why"), [
    (lambda n, d: (n, d.replace(b"Klasio", b"Klasi0")) if n.endswith("athena.yaml") else (n, d), "checksum"),
    (lambda n, d: ("data/../../evil", d) if n.endswith("athena.yaml") else (n, d), "doesn't put in a backup"),
    (lambda n, d: ("data/secret.key", d) if n.endswith("athena.yaml") else (n, d), "doesn't put in a backup"),
    (lambda n, d: None if n.endswith("athena.yaml") else (n, d), "doesn't hold what"),
    (lambda n, d: None if n == "manifest.json" else (n, d), "no manifest"),
    (_manifest(database="postgres"), "no database"),
    (_manifest(migrations=["9999_from_the_future"]), "newer Athena"),
    (_manifest(format=99), "newer Athena"),
])
def test_a_wrong_archive_changes_nothing(athena, home, tmp_path, change, why):
    row = _make(athena)
    athena.db.audit("test", "test", "seed.after", None)
    bad = _rewrite(_archive(athena, row), tmp_path / new_name(False), change)
    _stop(athena)
    with pytest.raises(BackupError, match=why):
        _restore(home, bad)
    assert not list((home / "data").glob("before-restore-*")) and not (tmp_path / "evil").exists()
    assert not list((home / "data").glob(".restore-*")) and len(_audits(_start(home), "seed.after")) == 1


def test_a_backup_of_the_other_database_type_is_refused(athena, home, tmp_path):
    row = _make(athena)

    def postgres(name, data):
        if name == "manifest.json":
            m = json.loads(data)
            m["database"] = "postgres"
            m["files"] = [{**f, "path": f["path"].replace("athena.db", "athena.dump")} for f in m["files"]]
            return name, json.dumps(m).encode()
        return name.replace("athena.db", "athena.dump"), data

    other = _rewrite(_archive(athena, row), tmp_path / new_name(False), postgres)
    _stop(athena)
    with pytest.raises(BackupError, match="postgres database, and this Athena uses sqlite"):
        _restore(home, other)


def test_a_link_in_an_archive_is_refused(tmp_path):
    with tarfile.open(tmp_path / "a.tar.gz", "w:gz") as tar:
        info = tarfile.TarInfo("data/link")
        info.type, info.linkname = tarfile.SYMTYPE, "/etc/passwd"
        tar.addfile(info)
    with pytest.raises(BackupError, match="doesn't put in a backup"):
        unpack(tmp_path / "a.tar.gz", tmp_path)


def test_restore_refuses_while_athena_runs_and_athena_waits_for_a_restore(athena, home, capsys):
    row = _make(athena)
    _stop(athena)
    serving = running.hold(home / "data")
    with pytest.raises(BackupError, match="Athena is running"):
        _restore(home, row.name)
    _, said = _restore(home, row.name, force=True)
    assert "--force" in said
    serving.close()
    restoring = running.alone(home / "data")
    with pytest.raises(SystemExit, match="being restored"):
        cli.main(["--config", str(home / "athena.yaml"), "backup", "create"])
    restoring.close()
    _restore(home, row.name)


def test_a_restore_that_stops_before_the_database_moves_leaves_its_unmerged_changes(athena, home, monkeypatch):
    row = _make(athena)
    _stop(athena)
    wal = home / "data" / "athena.db-wal"

    def stop(*a, **k):
        wal.write_bytes(b"changes SQLite has not merged yet")  # as after a crash of the old Athena
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("athena.backup_restore._put_config", stop)
    with pytest.raises(BackupError, match="Everything is as it was"):
        _restore(home, home / "data" / "backups" / row.name)
    assert wal.read_bytes() == b"changes SQLite has not merged yet"


def test_a_link_where_a_restored_file_goes_is_back_after_an_undo(athena, home, monkeypatch):
    (home / "data" / "avatars").mkdir()
    picture = home / "data" / "avatars" / "a.png"
    picture.write_bytes(b"picture")
    row = _make(athena)
    _stop(athena)
    picture.unlink()
    picture.symlink_to(home / "elsewhere.png")
    (home / "elsewhere.png").write_bytes(b"another disk")
    from athena.db import Database

    monkeypatch.setattr(Database, "create_all", lambda self: (_ for _ in ()).throw(RuntimeError("a migration broke")))
    with pytest.raises(BackupError, match="Everything is as it was"):
        _restore(home, home / "data" / "backups" / row.name)
    assert picture.is_symlink() and picture.read_bytes() == b"another disk"


def test_a_folder_that_is_now_a_link_to_a_file_does_not_stop_the_undo(athena, home):
    data = home / "data"
    (data / "avatars").mkdir()
    (data / "avatars" / "a.png").write_bytes(b"old")
    row = _make(athena)
    shutil.rmtree(data / "avatars")
    (data / "avatars").symlink_to(home / "athena.yaml")
    (data / "note.txt").write_text("live")
    _stop(athena)
    with pytest.raises(BackupError, match="Everything is as it was before"):
        _restore(home, row.name)
    assert (data / "note.txt").read_text() == "live" and (data / "avatars").is_symlink()


def test_what_cannot_be_put_back_is_said_and_the_rest_still_goes_back(athena, home, monkeypatch):
    data = home / "data"
    for name in ("a.txt", "b.txt"):
        (data / name).write_text("live")
    row = _make(athena)
    _stop(athena)
    real = shutil.move

    def move(source, target):
        if "before-restore-" in str(source) and str(source).endswith("b.txt"):
            raise PermissionError(13, "Permission denied")
        return real(source, target)

    monkeypatch.setattr(shutil, "move", move)
    monkeypatch.setattr("athena.db.Database.create_all", lambda self: (_ for _ in ()).throw(RuntimeError("a migration broke")))
    with pytest.raises(BackupError, match=r"b\.txt.*before-restore-"):
        _restore(home, row.name)
    assert (data / "a.txt").read_text() == "live" and (data / "athena.db").is_file()


def test_looking_for_a_backup_never_makes_a_server_key(in_bucket, home, monkeypatch):
    in_bucket.backups.save({"every": "daily", "destination": "s3"}, by="test")
    _stop(in_bucket)
    monkeypatch.delenv("ATHENA_SECRET_KEY")
    with pytest.raises(BackupError, match="couldn't be read from the bucket"):
        _restore(home, new_name(False))
    assert not (home / "data" / "secret.key").exists()


def test_as_root_the_consoles_settings_go_where_athenas_own_user_can_write(athena, home, monkeypatch):
    (home / "athena.override.yaml").write_text("organization_name: Changed\n")
    row = _make(athena)
    _stop(athena)
    (home / "athena.override.yaml").unlink()
    access = os.access
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "access", lambda path, mode, **kw: True)  # root may write anywhere
    home.chmod(0o555)
    try:
        _restore(home, row.name)
    finally:
        home.chmod(0o755)
    monkeypatch.setattr(os, "access", access)
    assert "Changed" in (home / "data" / "athena.override.yaml").read_text() and not (home / "athena.override.yaml").exists()


def test_an_archive_with_more_after_its_end_is_refused(athena, home, tmp_path):
    archive = _archive(athena, _make(athena))
    bomb = tmp_path / new_name(False)
    bomb.write_bytes(gzip.compress(gzip.decompress(archive.read_bytes()) + bytes(3 * 1024 * 1024)))
    with pytest.raises(BackupError, match="after its end"):
        unpack(bomb)


def test_the_page_opens_after_a_restore_and_after_a_backup_that_was_cut_short(athena, home):
    row = _make(athena)
    _stop(athena)
    _restore(home, row.name)
    again = _start(home)
    with again.db.session() as s:
        s.add(Backup(org_id="test", trigger="manual", created_by="x", lock="test", destination="local", name=new_name(False),
                     heartbeat_at=now() - timedelta(hours=1)))
    again.backups.clear_dead()
    _person(again, "admin", "ada")
    page = _client(create_app(again), "ada").get("/settings/backups")
    assert page.status_code == 200 and "cut short" in page.text


def test_a_plain_archive_in_the_place_of_an_encrypted_one_is_refused(athena, home, tmp_path, monkeypatch):
    plain = _archive(athena, _make(athena))
    swapped = tmp_path / new_name(True)
    shutil.copy(plain, swapped)
    monkeypatch.setenv("ATHENA_BACKUP_KEY", BACKUP_KEY)
    _stop(athena)
    with pytest.raises(BackupError, match="isn't encrypted"):
        _restore(home, swapped)
    _, said = _restore(home, plain)  # one that never claimed to be encrypted: allowed, and said
    assert "isn't encrypted" in said


def test_an_archive_that_is_not_the_one_athena_made_is_refused(athena, home, tmp_path):
    row = _make(athena)
    other = _rewrite(_archive(athena, row), tmp_path / "other.tar.gz", lambda n, d: (n, d))  # complete, but other bytes
    shutil.copy(other, _archive(athena, row))
    _stop(athena)
    with pytest.raises(BackupError, match="isn't the file Athena made"):
        _restore(home, row.name)


def test_looking_for_a_backup_that_is_not_there_makes_no_database(athena, home):
    _stop(athena)
    shutil.rmtree(home / "data")
    with pytest.raises(BackupError, match="couldn't be read from the bucket"):
        _restore(home, new_name(False))
    assert not (home / "data" / "athena.db").exists()


def test_a_damaged_database_does_not_stop_a_restore_by_name(athena, home):
    athena.db.audit("test", "test", "seed.before", None)
    row = _make(athena)
    _stop(athena)
    for end in ("-wal", "-shm"):
        (home / "data" / f"athena.db{end}").unlink(missing_ok=True)
    (home / "data" / "athena.db").write_bytes(b"not a database any more" * 500)
    _restore(home, row.name)
    assert len(_audits(_start(home), "seed.before")) == 1


def test_an_archive_bigger_than_the_free_disk_is_refused_before_it_fills_it(athena, home, monkeypatch):
    row = _make(athena)
    _stop(athena)
    monkeypatch.setattr("athena.backup_archive.free_bytes", lambda folder: 1000)
    with pytest.raises(BackupError, match="isn't enough free disk"):
        _restore(home, row.name)
    monkeypatch.undo()
    monkeypatch.setattr("athena.backup_archive._FILES_MAX", 1)
    with pytest.raises(BackupError, match="more files"):
        unpack(home / "data" / "backups" / row.name)


def test_a_restore_as_root_leaves_a_lock_athena_can_still_open(tmp_path, monkeypatch):
    given = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "fchown", lambda fd, uid, gid: given.append((uid, gid)))
    running.alone(tmp_path).close()
    assert given == [(tmp_path.stat().st_uid, tmp_path.stat().st_gid)]


def test_a_lock_that_cannot_be_opened_stops_a_restore_in_plain_words(athena, home):
    row = _make(athena)
    _stop(athena)
    (home / "data" / "athena.running").unlink(missing_ok=True)
    (home / "data" / "athena.running").symlink_to(home / "elsewhere")
    with pytest.raises(BackupError, match="athena.running"):
        _restore(home, row.name)


def test_every_command_that_opens_the_database_holds_the_data_folder(athena, home, monkeypatch):
    import uvicorn

    _stop(athena)
    where = ["--config", str(home / "athena.yaml")]
    seen = []

    def serve(*a, **k):
        with pytest.raises(running.RunningError):
            running.alone(home / "data")
        seen.append("mcp")

    monkeypatch.setattr(uvicorn, "run", serve)
    cli.main([*where, "mcp-serve", "--http"])
    assert seen == ["mcp"]
    while running._held:
        running._held.pop().close()
    restoring = running.alone(home / "data")
    for command in (["storage", "test"], ["users", "list"], ["backup", "--out", str(home / "copies")], ["init", "--force"]):
        with pytest.raises(SystemExit, match="being restored"):
            cli.main([*where, *command])
    restoring.close()


def test_a_restore_that_fails_half_way_puts_everything_back(athena, home, monkeypatch):
    row = _make(athena)
    athena.db.audit("test", "test", "seed.after", None)
    (home / "data" / "avatars").mkdir()
    (home / "data" / "avatars" / "new.png").write_bytes(b"newer")
    _stop(athena)
    from athena.db import Database

    monkeypatch.setattr(Database, "create_all", lambda self: (_ for _ in ()).throw(RuntimeError("a migration broke")))
    with pytest.raises(BackupError, match="Everything is as it was"):
        _restore(home, home / "data" / "backups" / row.name)
    monkeypatch.undo()
    monkeypatch.setenv("ATHENA_SECRET_KEY", KEY)
    assert (home / "data" / "avatars" / "new.png").read_bytes() == b"newer" and not list((home / "data").glob("before-restore-*"))
    assert len(_audits(_start(home), "seed.after")) == 1


def test_an_older_backup_gets_the_migrations_it_lacks(athena, home, tmp_path):
    row = _make(athena)

    def older(name, data):
        if name == "database/athena.db":
            (tmp_path / "old.db").write_bytes(data)
            c = sqlite3.connect(tmp_path / "old.db")
            c.execute("DROP TABLE backups")
            c.execute("DELETE FROM schema_migrations WHERE id = '1502_backups'")
            c.commit()
            c.close()
            return name, (tmp_path / "old.db").read_bytes()
        return name, data

    first = _rewrite(_archive(athena, row), tmp_path / "x.tar.gz", older)
    import hashlib

    db = (tmp_path / "old.db").read_bytes()
    old = _rewrite(first, tmp_path / new_name(False), lambda n, d: (n, json.dumps({**(m := json.loads(d)), "migrations": [
        x for x in m["migrations"] if x != "1502_backups"], "files": [{**f, "size": len(db), "sha256": hashlib.sha256(db).hexdigest()}
                                                                    if f["path"].endswith(".db") else f for f in m["files"]]}).encode())
                   if n == "manifest.json" else (n, d))
    _stop(athena)
    _restore(home, old)
    assert _make(_start(home)).status == "ok"


def test_a_read_only_athena_yaml_is_left_alone_with_a_warning(athena, home, monkeypatch):
    row = _make(athena)
    _stop(athena)
    mine = (home / "athena.yaml").read_text() + "\n# changed since\n"
    (home / "athena.yaml").write_text(mine)
    monkeypatch.setattr("athena.backup_restore._writable", lambda p: False)
    _, said = _restore(home, row.name)
    assert (home / "athena.yaml").read_text() == mine and "read-only" in said
    assert "changed since" not in (home / "data" / "athena.yaml.from-backup").read_text()


# ----- the command line -------------------------------------------------------------------------------------------------


def test_create_list_and_restore_on_the_command_line(home, capsys):
    def run(*words: str) -> str:
        cli.main(["--config", str(home / "athena.yaml"), "backup", *words])
        return capsys.readouterr().out

    made = run("create").split()[0]
    assert NAME.fullmatch(made) and made in run("list")
    assert "Restored" in run("restore", made) and made in run("list")
    for wrong in (["restore"], ["restore", "nothing"], ["create", "x"], ["--force"]):
        with pytest.raises(SystemExit):
            run(*wrong)


def test_the_nightly_scripts_copy_counts_as_a_working_backup(athena, home, capsys):
    assert athena.backups.state()["level"] == "warn"
    cli.main(["--config", str(home / "athena.yaml"), "backup", "--out", str(home / "data" / "backups"), "--keep", "14", "--verify"])
    assert Path(capsys.readouterr().out.splitlines()[0]).is_file()
    assert athena.backups.state()["word"] == "The nightly job works"
    old = time.time() - 3 * 86400
    for p in (home / "data" / "backups").glob("*.db"):
        os.utime(p, (old, old))
    assert athena.backups.state()["level"] == "warn"


# ----- in the bucket ----------------------------------------------------------------------------------------------------


@pytest.fixture
def s3():
    with fake_bucket() as fake:
        yield fake


@pytest.fixture
def in_bucket(athena, s3) -> Athena:
    """An install that keeps its backups in the bucket."""
    athena.storage.save({"backend": "s3", "s3": s3.settings()}, by="test")
    athena.backups.save({"to": "s3"}, by="test")
    return athena


def test_a_backup_goes_to_the_bucket_is_downloaded_through_athena_and_restored_from_it(in_bucket, home, s3):
    row = _make(in_bucket)
    assert row.status == "ok", row.error
    key = f"athena/test/backups/{row.name}"
    assert key in s3.objects and len(s3.objects[key]) == row.size and not _archive(in_bucket, row).exists()
    assert not any(KEY.encode() in body for body in s3.objects.values())
    _person(in_bucket, "admin", "ada")
    assert _client(create_app(in_bucket), "ada").get(f"/api/backups/{row.id}/download").content == s3.objects[key]
    _stop(in_bucket)
    _restore(home, row.name)
    assert _start(home).backups.get(row.id).status == "ok"


def test_retention_in_the_bucket_leaves_other_objects_alone(in_bucket, s3):
    s3.objects["athena/test/backups/notes.txt"] = b"a person's"
    s3.objects[f"athena/test/backups/{new_name(False)}"] = b"another install's"
    in_bucket.backups.save({"keep_last": 1}, by="test")
    first, second = _make(in_bucket), _make(in_bucket)
    left = [k for k in s3.objects if "/backups/" in k]
    assert len(left) == 3 and not any(first.name in k for k in left) and any(second.name in k for k in left)


def test_a_bucket_that_is_down_fails_the_backup_and_the_page_still_opens(in_bucket, s3):
    good = _make(in_bucket)
    s3.down = True
    row = _make(in_bucket)
    assert row.status == "failed" and s3.settings()["secret_access_key"] not in row.error
    _person(in_bucket, "admin", "ada")
    page = _client(create_app(in_bucket), "ada").get("/settings/backups")
    assert page.status_code == 200 and "Couldn’t look there" in page.text and in_bucket.backups.get(good.id).status == "ok"


def test_storage_migrate_moves_the_archives_both_ways(in_bucket, home, s3, capsys):
    row = _make(in_bucket)
    cli.main(["--config", str(home / "athena.yaml"), "storage", "migrate", "--to", "local", "--remove-source"])
    assert "Moved 1 file" in capsys.readouterr().out
    assert _archive(in_bucket, row).is_file() and not any(row.name in k for k in s3.objects)
    cli.main(["--config", str(home / "athena.yaml"), "storage", "migrate", "--to", "s3"])
    assert any(row.name in k for k in s3.objects) and in_bucket.backups.get(row.id).destination == "s3"


def test_migrate_goes_on_when_an_old_copy_cannot_be_deleted(in_bucket, home, monkeypatch, capsys):
    from athena.storage import S3Storage, StorageError

    rows = [_make(in_bucket), _make(in_bucket)]
    monkeypatch.setattr(S3Storage, "delete", lambda self, key: (_ for _ in ()).throw(StorageError("no permission to delete")))
    cli.main(["--config", str(home / "athena.yaml"), "storage", "migrate", "--to", "local", "--remove-source"])
    said = capsys.readouterr()
    assert "Moved 2 files" in said.out and said.err.count("no permission to delete") == 2
    assert {in_bucket.backups.get(r.id).destination for r in rows} == {"local"}


def test_bucket_credentials_that_cannot_be_read_do_not_hide_the_other_backups(in_bucket, home, monkeypatch, capsys):
    in_bucket.backups.save({"to": "local"}, by="test")
    row = _make(in_bucket)
    _person(in_bucket, "admin", "ada")
    _stop(in_bucket)
    monkeypatch.setenv("ATHENA_SECRET_KEY", "z" * 40)
    again = _start(home)
    c = _client(create_app(again), "ada")
    page = c.get("/settings/backups")
    assert page.status_code == 200 and "credentials can" in page.text
    assert [b["id"] for b in c.get("/api/backups").json()["backups"]] == [row.id]
    cli.main(["--config", str(home / "athena.yaml"), "backup", "list"])
    said = capsys.readouterr()
    assert row.name in said.out and "credentials can't be read" in said.err
