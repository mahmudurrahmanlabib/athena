"""Restarting Athena in place (Settings → Configuration → Restart Athena).

The server finishes the response, shuts down gracefully (the proactive loop and connectors stop), and the same process
then re-executes itself with the command line it was started with, so a new config is read from scratch:
- `athena serve` (and Docker's `CMD ["athena", "serve"]`, systemd's ExecStart): cli.cmd_serve registers its uvicorn
  server here and execs once `server.run()` returns. The process keeps its PID, so Docker and systemd see no exit.
- uvicorn started some other way: the running uvicorn.Server is found and told to exit; an atexit hook execs.
- no uvicorn at all: exec straight away.
Variables that load_env took from a .env file are dropped before the exec, so the new process reads the files again
and sees changed secrets.
"""

from __future__ import annotations

import atexit
import gc
import logging
import os
import secrets
import sys
from typing import Any

from .config import FILE_ENV

log = logging.getLogger("athena.restart")

BOOT_ID = secrets.token_hex(8)  # changes with every start: the console's "Restarting…" page waits for a new one
GRACE_SECONDS = 10  # open streams (chat) get this long to finish before the server stops anyway
DELAY_SECONDS = 1.0  # after the response: the browser gets its answer before the server stops listening

_server: Any = None
_requested = False


def register_server(server: Any) -> None:
    """`athena serve`'s uvicorn.Server: told to exit on a restart; cmd_serve then calls exec_now()."""
    global _server
    _server = server


def requested() -> bool:
    return _requested


def command() -> list[str]:
    """The command line this process was started with (`python -m athena serve` stays a -m start)."""
    argv = list(getattr(sys, "orig_argv", None) or [sys.executable, *sys.argv])
    return [sys.executable, *argv[1:]]


def environment() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in FILE_ENV}


def exec_now() -> None:
    """Replace this process with a fresh start of the same command."""
    log.warning("Restarting Athena: %s", " ".join(command()))
    logging.shutdown()
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:  # noqa: BLE001,S110  (a closed stream can't stop the restart)
            pass
    os.execve(sys.executable, command(), environment())


def _running_uvicorn() -> Any:
    try:
        import uvicorn
    except ImportError:
        return None
    return next((o for o in gc.get_objects() if isinstance(o, uvicorn.Server) and getattr(o, "started", False)), None)


def request() -> None:
    """Restart once the current response is out (run it as the response's background task)."""
    global _requested
    if _requested:
        return
    _requested = True
    server = _server or _running_uvicorn()
    if server is None:
        exec_now()
        return
    if getattr(server.config, "timeout_graceful_shutdown", None) is None:
        server.config.timeout_graceful_shutdown = GRACE_SECONDS
    if server is not _server:
        atexit.register(exec_now)
    server.should_exit = True
