"""What is in a backup archive, and reading one back safely.

A backup is `athena-backup-<UTC time>-<random>.tar.gz` (`.enc` added when encrypted) holding:
- `database/athena.db` (SQLite) or `database/athena.dump` (pg_dump's custom format)
- `config/`: athena.yaml, and the console's changes (athena.override.yaml with its .trusted.json)
- `data/`: what Athena keeps in its data folder: uploaded originals, avatars, logos
- `manifest.json`, last: version, database type, applied migrations, time, and the SHA-256 of every file above

Never in it: the secret key, `.env` files, the live database files, people's own AI sign-ins (`ai/`: plain credentials),
the chat app's cache and earlier backups. A file that turns out to hold the secret key is refused, whatever its name.
"""

from __future__ import annotations

import contextlib
import gzip
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import struct
import tarfile
import tempfile
import time
import zlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any, BinaryIO

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from sqlalchemy import inspect, select
from sqlalchemy.engine import make_url

from . import __version__, migrations, postgres_tools
from .backup import BackupError, backup_sqlite, verify
from .config import Config, override_location
from .db import Base, Database, SchemaMigration, now
from .redact import remember

FORMAT = 1
CHUNK = 256 * 1024
KEY_ENV = "ATHENA_BACKUP_KEY"
MIN_KEY = 16
NAME = re.compile(r"athena-backup-(\d{8}T\d{6}Z)-[0-9a-f]{6}\.tar\.gz(\.enc)?")
TRUSTED = ".trusted.json"  # beside the override: which secrets are an Admin's (hashes only)
CONFIG_FILES = ("athena.yaml", "athena.override.yaml", "athena.override.yaml" + TRUSTED)
_MEMBERS = re.compile(r"(?:database/athena\.(?:db|dump)|config/(?:" + "|".join(re.escape(n) for n in CONFIG_FILES) + r")|data/.+|manifest\.json)")
_NOT_TOP = re.compile(r"ai|chat-ui|backups|before-restore-.*", re.IGNORECASE)  # right in the data folder. macOS takes AI for ai
_NOT_ANYWHERE = re.compile(r"\..*|secret\.key.*|.*\.env|.*\.db(?:-wal|-shm|-journal)?|athena\.running|athena(?:\.override)?\.yaml.*|athena-backup-.*",
                           re.IGNORECASE)


def new_name(encrypted: bool) -> str:
    return f"athena-backup-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{secrets.token_hex(3)}.tar.gz{'.enc' if encrypted else ''}"


def belongs(rel: str) -> bool:
    """Whether a file of the data folder (its path in it) goes into a backup, and may come out of one."""
    parts = rel.split("/")
    if any(p in ("", ".", "..") or "\\" in p or "\0" in p or _NOT_ANYWHERE.fullmatch(p) for p in parts):
        return False
    return not _NOT_TOP.fullmatch(parts[0])


# ----- encryption ------------------------------------------------------------------------------------------------------

_MAGIC = b"ATHENABK1\n"
_BLOCK = 1024 * 1024


def backup_key() -> str:
    """ATHENA_BACKUP_KEY. It lives outside the database, so a stolen archive can't bring its own key."""
    key = os.environ.get(KEY_ENV, "").strip()
    if len(key) < MIN_KEY:
        raise BackupError(f"{KEY_ENV} isn't set in Athena's environment (.env)" if not key else f"{KEY_ENV} needs at least {MIN_KEY} characters")
    remember(key)
    return key


def _cipher(key: str, salt: bytes) -> AESGCM:
    return AESGCM(Scrypt(salt=salt, length=32, n=2**15, r=8, p=1).derive(key.encode()))


class Encrypted(io.RawIOBase):
    """Writes AES-256-GCM in blocks. Each block's nonce holds its number and whether it is the last one, so a block that
    was changed, moved or cut off is noticed."""

    def __init__(self, out: BinaryIO, key: str):
        salt, self._nonce = secrets.token_bytes(16), secrets.token_bytes(7)
        self._head = _MAGIC + salt + self._nonce
        self._out, self._aes, self._n, self._held = out, _cipher(key, salt), 0, bytearray()
        out.write(self._head)

    def writable(self) -> bool:
        return True

    def write(self, data: Any) -> int:
        self._held += data
        while len(self._held) > _BLOCK:  # the last block is only known in close()
            self._seal(bytes(self._held[:_BLOCK]), last=False)
            del self._held[:_BLOCK]
        return len(data)

    def _seal(self, block: bytes, *, last: bool) -> None:
        self._out.write(self._aes.encrypt(self._nonce + struct.pack(">IB", self._n, last), block, self._head))
        self._n += 1

    def finish(self) -> None:
        self._seal(bytes(self._held), last=True)


class Decrypted(io.RawIOBase):
    def __init__(self, raw: BinaryIO, key: str):
        self._head = raw.read(len(_MAGIC) + 23)
        if len(self._head) != len(_MAGIC) + 23:
            raise BackupError("the archive is cut off")
        salt, self._nonce = self._head[len(_MAGIC):-7], self._head[-7:]
        self._raw, self._aes, self._n, self._last, self._held = raw, _cipher(key, salt), 0, False, b""
        self._next = raw.read(_BLOCK + 16)

    def readable(self) -> bool:
        return True

    def readinto(self, into: Any) -> int:
        if not self._held and not self._last:
            block, self._next = self._next, self._raw.read(_BLOCK + 16)
            self._last = not self._next
            try:
                self._held = self._aes.decrypt(self._nonce + struct.pack(">IB", self._n, self._last), block, self._head)
            except InvalidTag:
                raise BackupError(f"{KEY_ENV} isn't the key this backup was made with" if self._n == 0 else
                                  "the archive is damaged or cut off") from None
            self._n += 1
        n = min(len(into), len(self._held))
        into[:n] = self._held[:n]
        self._held = self._held[n:]
        return n


# ----- making one ------------------------------------------------------------------------------------------------------


class _Hashing(io.RawIOBase):
    """Passes writes on, and knows the checksum and size of what went through."""

    def __init__(self, out: BinaryIO):
        self._out, self.digest, self.size = out, hashlib.sha256(), 0

    def writable(self) -> bool:
        return True

    def write(self, data: Any) -> int:
        self._out.write(data)
        self.digest.update(data)
        self.size += len(data)
        return len(data)


def _server_keys(config: Config) -> list[bytes]:
    """The secrets that must not be in a backup: the server's keys and the backup's own."""
    raw = [*os.environ.get("ATHENA_SECRET_KEY", "").split(","), os.environ.get(KEY_ENV, "")]
    path = Path(config.data_dir).expanduser() / "secret.key"
    if path.is_file():
        raw.append(path.read_text())
    return [k.strip().encode() for k in raw if len(k.strip()) >= MIN_KEY]


def our_tables() -> set[str]:
    return set(Base.metadata.tables) | migrations.owned_tables()


def runtime_files(config: Config, leave_out: set[Path]) -> Iterator[tuple[str, Path]]:
    root = Path(config.data_dir).expanduser().resolve()
    for folder, dirs, files in os.walk(root):  # links are not followed, and linked files are left out below
        here = Path(folder)
        rel = here.relative_to(root)
        dirs[:] = sorted(d for d in dirs if belongs((rel / d).as_posix()) and (here / d) not in leave_out)
        for name in sorted(files):
            path = here / name
            if belongs((rel / name).as_posix()) and path not in leave_out and path.is_file() and not path.is_symlink():
                yield f"data/{(rel / name).as_posix()}", path


def _config_files(config: Config) -> Iterator[tuple[str, Path]]:
    if config.source_path:
        yield "config/athena.yaml", Path(config.source_path)
    # Looked up now: the console may have saved its first change after this Athena started.
    override = Path(config.override_path) if config.override_path else override_location(
        Path(config.source_path) if config.source_path else None, config._base_raw or {"data_dir": config.data_dir})
    if override.is_file():
        yield "config/athena.override.yaml", override
        if (trusted := override.with_name(override.name + TRUSTED)).is_file():
            yield "config/athena.override.yaml" + TRUSTED, trusted


def write_archive(config: Config, db: Database, target: Path, work: Path, *, encrypt: bool, backup_id: str, key_check: str | None,
                  bucket_files: list[dict[str, Any]], leave_out: set[Path]) -> tuple[str, int]:
    """Make the archive at `target`, with scratch files in `work`. Returns its SHA-256 and size."""
    key = backup_key() if encrypt else ""
    if db.is_sqlite:
        source = make_url(db.url).database
        if not source or source == ":memory:":
            raise BackupError("the database is only in memory")
        snapshot, kind = work / "athena.db", "sqlite"
        backup_sqlite(Path(source), snapshot)
        verify(snapshot)
        leave_out = {*leave_out, Path(source).resolve()}
    else:
        snapshot, kind = work / "athena.dump", "postgres"
        postgres_tools.dump(db.url, snapshot, our_tables() & set(inspect(db.engine).get_table_names()))
    with db.session() as s:
        applied = sorted(s.scalars(select(SchemaMigration.id)))
    server_keys = _server_keys(config)
    files: list[dict[str, Any]] = []
    with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as raw:
        whole = _Hashing(raw)  # type: ignore[arg-type]
        sealed = Encrypted(whole, key) if encrypt else None  # type: ignore[arg-type]
        with gzip.GzipFile(filename="", fileobj=sealed or whole, mode="wb", compresslevel=6) as gz, \
                tarfile.open(fileobj=gz, mode="w|", format=tarfile.PAX_FORMAT) as tar:

            def add(name: str, path: Path) -> None:
                # Copied first: a file that changes while it is read would break the archive.
                with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024, dir=work) as held:
                    digest, size, tail = hashlib.sha256(), 0, b""
                    try:
                        with path.open("rb") as f:
                            while chunk := f.read(CHUNK):
                                if any(k in tail + chunk for k in server_keys):
                                    raise BackupError(f"{path.name} holds the server's secret key, which must never be in a backup. "
                                                      "Keep the key in .env only")
                                tail = chunk[-512:]
                                held.write(chunk)
                                digest.update(chunk)
                                size += len(chunk)
                    except FileNotFoundError:
                        return  # deleted a moment ago
                    held.seek(0)
                    info = tarfile.TarInfo(name)
                    info.size, info.mode, info.mtime = size, 0o600, int(time.time())
                    tar.addfile(info, held)  # type: ignore[arg-type]
                    files.append({"path": name, "size": size, "sha256": digest.hexdigest()})

            add(f"database/{snapshot.name}", snapshot)
            for name, path in _config_files(config):
                add(name, path)
                leave_out = {*leave_out, path.resolve()}
            for name, path in runtime_files(config, leave_out):
                add(name, path)
            manifest = {"format": FORMAT, "backup": backup_id, "athena": __version__, "database": kind, "migrations": applied,
                        "made_at": now().isoformat(timespec="seconds") + "Z", "organization": config.organization_id, "key_check": key_check,
                        "files": files, "bucket_files": bucket_files}
            data = json.dumps(manifest, indent=1).encode()
            info = tarfile.TarInfo("manifest.json")
            info.size, info.mode, info.mtime = len(data), 0o600, int(time.time())
            tar.addfile(info, io.BytesIO(data))
        if sealed is not None:
            sealed.finish()
        raw.flush()
        os.fsync(raw.fileno())
        return whole.digest.hexdigest(), whole.size


# ----- reading one -----------------------------------------------------------------------------------------------------

_MANIFEST_MAX = 256 * 1024 * 1024
_FILES_MAX = 1_000_000
_AFTER_MAX = 1024 * 1024  # tar pads its end with a few empty blocks
_SPARE = 64 * 1024 * 1024  # what unpacking always leaves free on the disk


def is_encrypted(archive: Path) -> bool:
    with archive.open("rb") as f:
        return f.read(len(_MAGIC)) == _MAGIC


def free_bytes(folder: Path) -> int:
    return shutil.disk_usage(folder).free


def _place(name: str, into: Path | None, said: io.BytesIO) -> Any:
    """Where a member's bytes go: the manifest is kept in memory, the rest in `into`, or nowhere for a check."""
    if name == "manifest.json":
        return contextlib.nullcontext(said)
    if into is None:
        return open(os.devnull, "wb")
    target = into / name
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")


def unpack(archive: Path, into: Path | None = None) -> dict[str, Any]:
    """Read an archive to its end and check it completely, unpacking it into an empty folder when one is given. Returns
    its manifest. Raises BackupError for anything that isn't exactly what Athena writes: other names, links, a wrong
    checksum, a file too many or too few."""
    found: dict[str, tuple[str, int]] = {}
    said = io.BytesIO()  # the manifest
    try:
        sealed = is_encrypted(archive)
        if archive.name.endswith(".enc") and not sealed:  # else a forged file could take the place of an encrypted one
            raise BackupError("the archive's name says it is encrypted, but it isn't encrypted: it is not the file Athena made")
        with archive.open("rb") as raw:
            source: Any = io.BufferedReader(Decrypted(raw, backup_key()), _BLOCK) if sealed else raw
            with gzip.GzipFile(fileobj=source, mode="rb") as gz:
                with tarfile.open(fileobj=gz, mode="r|") as tar:
                    for member in tar:
                        name = member.name
                        if not member.isreg() or not _MEMBERS.fullmatch(name) or (name.startswith("data/") and not belongs(name[5:])):
                            raise BackupError(f"the archive holds something Athena doesn't put in a backup: {name[:100]!r}")
                        if name in found:
                            raise BackupError(f"the archive holds {name[:100]!r} twice")
                        if name == "manifest.json" and member.size > _MANIFEST_MAX:
                            raise BackupError("the archive's manifest can't be read")
                        if len(found) >= _FILES_MAX:
                            raise BackupError("the archive holds more files than Athena puts in a backup")
                        if into is not None and member.size > free_bytes(into) - _SPARE:
                            raise BackupError(f"there isn't enough free disk space to unpack it: {name[:100]} needs {member.size // 1024**2} MB")
                        digest, size = hashlib.sha256(), 0
                        data = tar.extractfile(member)
                        assert data is not None
                        with _place(name, into, said) as out:
                            while chunk := data.read(CHUNK):
                                out.write(chunk)
                                digest.update(chunk)
                                size += len(chunk)
                        found[name] = (digest.hexdigest(), size)
                after = 0
                while chunk := gz.read(CHUNK):  # to the end, so gzip checks its own checksum too
                    after += len(chunk)
                    if after > _AFTER_MAX:
                        raise BackupError("the archive goes on after its end, so Athena didn't make it")
    except (tarfile.TarError, zlib.error, EOFError, gzip.BadGzipFile, ValueError) as e:
        raise BackupError(f"the archive can't be read: it is damaged, cut off or not a backup ({type(e).__name__})") from e
    except OSError as e:
        raise BackupError(f"the archive can't be unpacked: {e.strerror or e}") from e
    if "manifest.json" not in found:
        raise BackupError("the archive has no manifest, so it isn't a complete backup")
    try:
        manifest = json.loads(said.getvalue())
        listed = {f["path"]: (f["sha256"], f["size"]) for f in manifest["files"]}
        fmt, kind = int(manifest["format"]), manifest["database"]
        migrations = [str(m) for m in manifest["migrations"]]
    except (ValueError, KeyError, TypeError) as e:
        raise BackupError("the archive's manifest can't be read") from e
    if fmt > FORMAT:
        raise BackupError("the backup was made by a newer Athena. Update Athena first")
    del found["manifest.json"]
    if set(listed) != set(found):
        odd = sorted(set(listed) ^ set(found))
        raise BackupError(f"the archive doesn't hold what its manifest lists: {odd[0][:100]}")
    for name, value in listed.items():
        if value != found[name]:
            raise BackupError(f"{name[:100]} doesn't match its checksum: the archive is damaged")
    if f"database/athena.{'db' if kind == 'sqlite' else 'dump'}" not in found:
        raise BackupError("the archive has no database")
    return {**manifest, "migrations": migrations}
