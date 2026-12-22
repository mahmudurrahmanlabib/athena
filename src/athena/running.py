"""Whether an Athena uses this data folder right now. Every process that opens it (`athena serve`, the chat app's
`athena acp`, the command line) holds a shared lock on `<data_dir>/athena.running`; a restore needs it alone. The lock
goes with the process, however it ends, so a crash never leaves a stale one. Containers that share the volume see it too."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import IO

try:
    import fcntl
except ImportError:  # Windows: no such locks, so a restore there relies on the person having stopped Athena
    fcntl = None  # type: ignore[assignment]

log = logging.getLogger("athena.running")
NAME = "athena.running"
_held: list[IO[bytes]] = []  # kept open for the life of the process


class RunningError(Exception):
    """Somebody else has the data folder: an Athena, or a restore."""


def _lock(data_dir: str | os.PathLike[str], how: int) -> IO[bytes] | None:
    folder = Path(data_dir).expanduser()
    folder.mkdir(parents=True, exist_ok=True)
    f = os.fdopen(os.open(folder / NAME, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o660), "r+b")
    if os.geteuid() == 0 and os.fstat(f.fileno()).st_size == 0:  # made as root, Athena's own user must still be able to lock it
        owner = folder.stat()
        os.fchown(f.fileno(), owner.st_uid, owner.st_gid)
    try:
        fcntl.flock(f, how | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        return None
    except OSError as e:  # a file system without locks
        log.warning("%s can't be locked (%s), so a restore can't tell whether Athena runs", folder / NAME, e.strerror)
    return f


def announce(data_dir: str | os.PathLike[str]) -> None:
    """Say that this process uses the data folder, until it ends. Raises RunningError while a restore replaces it."""
    if (f := hold(data_dir)) is not None:
        _held.append(f)


def hold(data_dir: str | os.PathLike[str]) -> IO[bytes] | None:
    """The same for one short command: close what it returns to let go."""
    if fcntl is None:
        return None
    try:
        f = _lock(data_dir, fcntl.LOCK_SH)
    except OSError as e:  # a read-only folder: the database is elsewhere
        log.warning("%s wasn't locked (%s), so a restore can't tell that Athena runs", NAME, e.strerror)
        return None
    if f is None:
        raise RunningError("a backup is being restored into this data folder. Start Athena when that is done")
    return f


def alone(data_dir: str | os.PathLike[str]) -> IO[bytes] | None:
    """The lock a restore holds (close it to let go), or None on a system without locks. RunningError when Athena runs."""
    if fcntl is None:
        return None
    f = _lock(data_dir, fcntl.LOCK_EX)
    if f is None:
        raise RunningError("Athena is running (`athena serve`, or the chat app's `athena acp`). Stop both first")
    return f
