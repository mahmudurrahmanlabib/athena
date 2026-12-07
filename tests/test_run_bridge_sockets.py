"""Plan 033 (issue 50): however many runs open at once, the run bridge listens on one socket, and every way a run can end
closes what it opened. Before this, runs that opened in the same moment each started a socket and only the last was
ever closed; the rest kept listening until the backend ran out of file descriptors.

The counts here are taken from the process's own descriptors, the way the leak was seen in production."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import stat
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from athena import run_bridge
from athena.config import Config, Reviewer
from athena.providers import BrainUnavailable
from athena.providers.base import NullListener, RunRequest, RunResult
from athena.providers.cli import ClaudeCodeProvider, CodexProvider
from athena.run_bridge import RunBridge
from athena.runtime import Athena
from athena.tooling import ToolContext

pytestmark = pytest.mark.skipif(not os.path.isdir("/dev/fd"), reason="needs /dev/fd to count this process's descriptors")

LOOPS = ["asyncio", "uvloop"]  # the backend runs on uvloop (uvicorn's default); tests and `athena acp` on asyncio
CTX = ToolContext(origin="acp", operator="lead")


def open_descriptors() -> list[int]:
    found = []
    for name in os.listdir("/dev/fd"):
        try:
            os.fstat(int(name))
        except OSError:  # the descriptor that listed the directory, closed again by now
            continue
        found.append(int(name))
    return found


def loopback_listeners() -> set[int]:
    """Ports this process is listening on at 127.0.0.1."""
    ports: set[int] = set()
    for fd in open_descriptors():
        try:
            if not stat.S_ISSOCK(os.fstat(fd).st_mode):
                continue
            sock = socket.socket(fileno=fd)
        except OSError:
            continue
        try:
            if sock.family != socket.AF_INET or sock.type != socket.SOCK_STREAM or sock.getsockname()[0] != "127.0.0.1":
                continue
            if sys.platform == "linux":
                listening = bool(sock.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN))
            else:  # macOS can't be asked; a bound TCP socket with nobody at the other end is one that listens
                try:
                    sock.getpeername()
                    listening = False
                except OSError:
                    listening = True
            if listening:
                ports.add(sock.getsockname()[1])
        except OSError:
            pass
        finally:
            sock.detach()  # only looked at: the descriptor stays its owner's
    return ports


def run_on(loop: str, main: Callable[[], Awaitable[Any]]) -> Any:
    if loop == "uvloop":
        factory = pytest.importorskip("uvloop").new_event_loop
    else:
        factory = asyncio.new_event_loop
    with asyncio.Runner(loop_factory=factory) as runner:
        return runner.run(main())  # type: ignore[arg-type]


async def tools_listed(port: int, token: str) -> bool:
    """Whether the bridge at this port answers this run's token with its tools."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port, limit=16 * run_bridge.MAX_LINE)
    try:
        writer.write(json.dumps({"id": 1, "token": token, "op": "list"}).encode() + b"\n")
        await writer.drain()
        return "tools" in json.loads(await asyncio.wait_for(reader.readline(), 10))
    finally:
        writer.close()
        await writer.wait_closed()


async def settle() -> None:
    """Let connections that were just closed finish closing."""
    for _ in range(5):
        await asyncio.sleep(0.01)


async def back_to(count: int, *, within: float = 5.0) -> int:
    """The number of open descriptors, once it is back down to `count` or `within` seconds have passed (a loaded
    machine closes a connection a little later; a leak never comes back). It can end below `count`: descriptors that
    earlier tests in the same worker left for the garbage collector may be closed while this test runs."""
    deadline = time.monotonic() + within
    while (now := len(open_descriptors())) > count and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    return now


@pytest.mark.parametrize("loop", LOOPS)
def test_many_runs_opening_at_once_share_one_listening_socket_and_none_is_left_when_they_close(athena, loop):
    async def main() -> None:
        before = loopback_listeners()
        b = RunBridge()
        for _ in range(3):  # and again: the socket closes with the last run and a new one starts with the next
            opened = await asyncio.gather(*(b.open(athena.toolbox, CTX, None, None) for _ in range(25)))
            assert len({port for _, port, _ in opened}) == 1
            assert len(loopback_listeners() - before) == 1
            assert all(await asyncio.gather(*(tools_listed(port, token) for _, port, token in opened)))
            await asyncio.gather(*(b.close(token) for _, _, token in opened))
            assert loopback_listeners() == before

    run_on(loop, main)


@pytest.mark.parametrize("loop", LOOPS)
def test_runs_that_open_while_the_last_run_closes_get_a_socket_that_works(athena, loop):
    async def main() -> None:
        before = loopback_listeners()
        b = RunBridge()
        _, _, first = await b.open(athena.toolbox, CTX, None, None)
        closing = asyncio.ensure_future(b.close(first))
        opened = await asyncio.gather(*(b.open(athena.toolbox, CTX, None, None) for _ in range(10)))
        await closing
        assert len({port for _, port, _ in opened}) == 1 and len(loopback_listeners() - before) == 1
        assert all(await asyncio.gather(*(tools_listed(port, token) for _, port, token in opened)))
        for _, _, token in opened:
            await b.close(token)
        assert loopback_listeners() == before

    run_on(loop, main)


@pytest.mark.parametrize("loop", LOOPS)
def test_an_open_that_is_cancelled_part_way_leaves_no_socket_behind(athena, loop):
    async def main() -> None:
        before = loopback_listeners()
        b = RunBridge()
        for steps in range(12):  # cancelled a little later each time, so every point where open() waits is tried
            opening = [asyncio.ensure_future(b.open(athena.toolbox, CTX, None, None)) for _ in range(3)]
            for _ in range(steps):
                await asyncio.sleep(0)
            opening[0].cancel()
            for done in await asyncio.gather(*opening, return_exceptions=True):
                if not isinstance(done, BaseException):
                    await b.close(done[2])
            assert loopback_listeners() == before, f"a socket was left after cancelling at step {steps}"
        _, port, token = await b.open(athena.toolbox, CTX, None, None)  # and the bridge still works afterwards
        assert await tools_listed(port, token)
        await b.close(token)
        assert loopback_listeners() == before

    run_on(loop, main)


async def test_a_bridge_that_could_not_start_listening_works_again_on_the_next_run(athena, monkeypatch):
    before = loopback_listeners()
    real = asyncio.start_server
    failures = [OSError(24, "Too many open files")]

    async def start_server(*args: Any, **kwargs: Any) -> Any:
        if failures:
            raise failures.pop()
        return await real(*args, **kwargs)

    monkeypatch.setattr(asyncio, "start_server", start_server)
    b = RunBridge()
    refused, (_, port, token) = await asyncio.gather(b.open(athena.toolbox, CTX, None, None),
                                                     b.open(athena.toolbox, CTX, None, None), return_exceptions=True)
    assert isinstance(refused, OSError)
    assert await tools_listed(port, token) and len(loopback_listeners() - before) == 1
    await b.close(token)
    assert loopback_listeners() == before


async def test_a_run_that_ends_drops_its_helpers_connection_and_ending_it_twice_changes_nothing(athena):
    before = loopback_listeners()
    b = RunBridge()
    _, port, ended = await b.open(athena.toolbox, CTX, None, None)
    _, _, working = await b.open(athena.toolbox, CTX, None, None)
    reader, writer = await asyncio.open_connection("127.0.0.1", port, limit=16 * run_bridge.MAX_LINE)
    writer.write(json.dumps({"id": 1, "token": ended, "op": "list"}).encode() + b"\n")
    await writer.drain()
    assert "tools" in json.loads(await asyncio.wait_for(reader.readline(), 10))

    await b.close(ended)
    assert await asyncio.wait_for(reader.read(), 10) == b""  # the helper of a run that ended holds no connection open
    writer.close()
    await b.close(ended)
    assert await tools_listed(port, working) and len(loopback_listeners() - before) == 1  # the other run is untouched
    await b.close(working)
    await b.close(working)
    assert loopback_listeners() == before


async def test_a_connection_that_never_named_a_run_does_not_hold_the_socket_open(athena):
    before = loopback_listeners()
    b = RunBridge()
    _, port, token = await b.open(athena.toolbox, CTX, None, None)
    reader, writer = await asyncio.open_connection("127.0.0.1", port)  # connects and says nothing
    await asyncio.sleep(0.05)
    started = time.monotonic()
    await b.close(token)
    assert time.monotonic() - started < run_bridge.CLOSE_WAIT_SECONDS / 2  # close() waited for the socket, not for a timeout
    assert await asyncio.wait_for(reader.read(), 10) == b""
    writer.close()
    assert loopback_listeners() == before


async def test_a_run_that_opens_while_the_socket_is_still_closing_gets_a_new_one_that_works(athena, monkeypatch):
    before = loopback_listeners()
    gate = asyncio.Event()
    real = asyncio.base_events.Server.wait_closed

    async def held_open(self: Any) -> None:
        await gate.wait()
        await real(self)

    monkeypatch.setattr(asyncio.base_events.Server, "wait_closed", held_open)
    b = RunBridge()
    _, old_port, first = await b.open(athena.toolbox, CTX, None, None)
    closing = asyncio.ensure_future(b.close(first))
    await settle()
    assert not closing.done()  # still waiting for the old socket
    _, port, token = await b.open(athena.toolbox, CTX, None, None)
    assert port != old_port and await tools_listed(port, token)
    gate.set()
    await closing
    assert loopback_listeners() - before == {port}  # the old socket is gone, the new run's works
    await b.close(token)
    assert loopback_listeners() == before


async def test_a_close_that_is_cancelled_while_it_waits_still_leaves_no_socket(athena, monkeypatch):
    before = loopback_listeners()

    async def never(self: Any) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(asyncio.base_events.Server, "wait_closed", never)
    b = RunBridge()
    _, _, token = await b.open(athena.toolbox, CTX, None, None)
    closing = asyncio.ensure_future(b.close(token))
    await settle()
    closing.cancel()
    await asyncio.gather(closing, return_exceptions=True)
    assert loopback_listeners() == before


@pytest.mark.parametrize("failure", [OSError(24, "Too many open files"), asyncio.CancelledError()])
async def test_a_socket_that_fails_to_start_serving_is_closed(athena, monkeypatch, failure):
    before, descriptors = loopback_listeners(), len(open_descriptors())

    async def start_serving(self: Any) -> None:
        raise failure

    b = RunBridge()
    with monkeypatch.context() as m:
        m.setattr(asyncio.base_events.Server, "start_serving", start_serving)
        with pytest.raises(type(failure)):
            await b.open(athena.toolbox, CTX, None, None)
    assert await back_to(descriptors) <= descriptors and loopback_listeners() == before  # bound, never listening: closed too
    _, port, token = await b.open(athena.toolbox, CTX, None, None)
    assert await tools_listed(port, token)
    await b.close(token)


@pytest.mark.parametrize("loop", LOOPS)
def test_a_long_soak_of_overlapping_runs_keeps_the_descriptor_count_flat(athena, loop):
    async def one_run(b: RunBridge, n: int) -> None:
        await asyncio.sleep(0.001 * (n % 4))  # some open together, some while others are working or closing
        _, port, token = await b.open(athena.toolbox, CTX, None, None)
        try:
            assert await tools_listed(port, token)
            await asyncio.sleep(0.001 * (n % 3))
            if n % 5 == 0:
                raise RuntimeError("this run failed")
        finally:
            await b.close(token)

    async def main() -> None:
        b = RunBridge()
        await asyncio.gather(*(one_run(b, n) for n in range(8)), return_exceptions=True)  # warm up: the loop's own descriptors
        await settle()
        before, listening = len(open_descriptors()), loopback_listeners()
        for _ in range(60):
            await asyncio.gather(*(one_run(b, n) for n in range(8)), return_exceptions=True)
        assert await back_to(before) <= before
        assert loopback_listeners() == listening

    run_on(loop, main)


# ----- a whole run on a person's own Claude Code or Codex -----------------------------------------------------------

NOT_SIGNED_IN = """
import sys
sys.stdin.read()
sys.stderr.write("Not logged in. Please run /login\\n")
sys.exit(1)
"""

WORKS_FOREVER = """
import sys, time
sys.stdin.read()
open(%r, "a").write("started\\n")
time.sleep(600)
"""

NEVER_READS = """
import os, time
open(%r, "w").write(str(os.getpid()))
time.sleep(600)
"""


def write_cli(tmp_path: Path, name: str, body: str) -> str:
    script = tmp_path / f"{name}.py"
    script.write_text(body)
    wrapper = tmp_path / name
    wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} {script} \"$@\"\n")
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IEXEC)
    return str(wrapper)


def personal_provider(tmp_path: Path, flavor: str, cli: str) -> tuple[Any, Callable[[], RunRequest]]:
    cfg = Config(organization_id="test", data_dir=str(tmp_path / "data"),
                 reviewers=[Reviewer(id="agent", max_level=3, token="t")], proactive={"daily_briefing_hour": None})
    hub = Athena(cfg)
    provider = (ClaudeCodeProvider if flavor == "claude" else CodexProvider)(hub.config, hub.toolbox, "")
    provider.personal, provider.locate = True, lambda: cli
    folder = tmp_path / "data" / "ai" / "sam" / flavor
    run_env = {"CLAUDE_CONFIG_DIR": str(folder)} if flavor == "claude" else {"CODEX_HOME": str(folder)}

    def request(task: str = "hello") -> RunRequest:
        return RunRequest(task=task, ctx=ToolContext(origin="proactive", operator="sam"), history=[],
                          listener=NullListener(), permission=None, cancel=None, extra_tools=None, env=run_env)

    return provider, request


@pytest.fixture
def run_folders_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The temp directory runs make their folders in, alone for this test."""
    folder = tmp_path / "tmp"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    return folder


@pytest.mark.parametrize("flavor", ["claude", "codex"])
async def test_runs_that_fail_at_sign_in_leave_no_listening_socket_and_no_folders(tmp_path, run_folders_dir, flavor):
    provider, request = personal_provider(tmp_path, flavor, write_cli(tmp_path, flavor, NOT_SIGNED_IN))
    before = loopback_listeners()
    for _ in range(3):  # three ticks of three runs each, as the proactive loop starts them
        failed = await asyncio.gather(*(provider.run(request(), RunResult(text="", stop_reason="end_turn")) for _ in range(3)),
                                      return_exceptions=True)
        assert all(isinstance(e, BrainUnavailable) for e in failed), failed
        assert loopback_listeners() == before
    assert list(run_folders_dir.iterdir()) == []


async def test_a_run_whose_cli_cannot_be_started_leaves_no_listening_socket_and_no_folders(tmp_path, run_folders_dir):
    provider, request = personal_provider(tmp_path, "claude", str(tmp_path / "no-such-claude"))
    before = loopback_listeners()
    failed = await asyncio.gather(*(provider.run(request(), RunResult(text="", stop_reason="end_turn")) for _ in range(3)),
                                  return_exceptions=True)
    assert all(isinstance(e, FileNotFoundError) for e in failed), failed
    assert loopback_listeners() == before and list(run_folders_dir.iterdir()) == []


async def test_runs_cancelled_while_their_cli_is_working_leave_no_listening_socket_and_no_folders(tmp_path, run_folders_dir):
    started = tmp_path / "started"
    provider, request = personal_provider(tmp_path, "claude", write_cli(tmp_path, "claude", WORKS_FOREVER % str(started)))
    before, descriptors = loopback_listeners(), len(open_descriptors())
    runs = [asyncio.ensure_future(provider.run(request(), RunResult(text="", stop_reason="end_turn"))) for _ in range(3)]
    for _ in range(600):
        if started.exists() and len(started.read_text().splitlines()) == 3:
            break
        await asyncio.sleep(0.05)
    assert len(started.read_text().splitlines()) == 3, "the three CLIs never started"
    assert len(loopback_listeners() - before) == 1  # three runs working, one socket
    for run in runs:
        run.cancel()
    assert all(isinstance(e, asyncio.CancelledError) for e in await asyncio.gather(*runs, return_exceptions=True))
    assert loopback_listeners() == before and list(run_folders_dir.iterdir()) == []
    assert await back_to(descriptors) <= descriptors  # the CLIs were stopped and their pipes closed, not left running


# ----- run folders an earlier process left behind -------------------------------------------------------------------


def left_behind(folder: Path, name: str, hours_old: float, *, file: bool = False) -> Path:
    path = folder / name
    if file:
        path.write_text("not a folder")
    else:
        path.mkdir()
        (path / "run-token").write_text("fake-old-token")
    then = time.time() - hours_old * 3600
    os.utime(path, (then, then))
    return path


def test_starting_up_removes_only_athenas_own_stale_run_folders(tmp_path, run_folders_dir):
    from athena.providers.cli import clear_stale_run_folders

    cfg = Config(organization_id="test", data_dir=str(tmp_path / "data"))
    stale = [left_behind(run_folders_dir, name, 48) for name in ("athena-claude-aaa", "athena-codex-bbb", "athena-cfg-ccc")]
    in_use = left_behind(run_folders_dir, "athena-cfg-now", 0.1)  # another process's run, still going
    someone_elses = left_behind(run_folders_dir, "pytest-of-sam", 48)
    other_athena_folder = left_behind(run_folders_dir, "athena-ai-test-ddd", 48)
    a_file = left_behind(run_folders_dir, "athena-cfg-file", 48, file=True)
    outside = left_behind(tmp_path, "kept-outside", 48)
    link = run_folders_dir / "athena-claude-link"
    link.symlink_to(outside, target_is_directory=True)
    os.utime(link, (time.time() - 48 * 3600,) * 2, follow_symlinks=False)
    nested = left_behind(someone_elses, "athena-claude-nested", 48)  # not directly in the temp directory

    assert clear_stale_run_folders(cfg) == 3
    assert not any(p.exists() for p in stale)
    for kept in (in_use, someone_elses, other_athena_folder, a_file, link, nested):
        assert kept.exists(), kept.name
    assert (outside / "run-token").exists()  # a link is never followed
    assert clear_stale_run_folders(cfg) == 0  # and running it again finds nothing to do


def test_a_run_folder_is_kept_for_twice_the_longest_run_an_admin_allows(tmp_path, run_folders_dir):
    from athena.config import ModelChoice
    from athena.providers.cli import clear_stale_run_folders

    cfg = Config(organization_id="test", data_dir=str(tmp_path / "data"),
                 models=[ModelChoice(id="slow", timeout_seconds=3 * 3600)])
    maybe_running = left_behind(run_folders_dir, "athena-claude-slow", 5)
    stale = left_behind(run_folders_dir, "athena-claude-old", 7)

    assert clear_stale_run_folders(cfg) == 1
    assert maybe_running.exists() and not stale.exists()


def test_stale_run_folders_are_cleared_off_the_main_thread_when_athena_starts(athena, run_folders_dir, monkeypatch):
    import threading

    from athena import cli

    stale = left_behind(run_folders_dir, "athena-cfg-old", 48)
    thread = cli._clear_stale_run_folders(athena)
    assert thread is not threading.main_thread() and thread.daemon
    thread.join(30)
    assert not stale.exists()

    started: list[Any] = []
    monkeypatch.setattr(cli, "_clear_stale_run_folders", started.append)
    monkeypatch.setattr(cli, "_athena", lambda args: athena)
    monkeypatch.setattr("uvicorn.Server.run", lambda self: None)
    monkeypatch.setattr("athena.restart.register_server", lambda server: None)
    monkeypatch.setattr("athena.acp.server.serve_stdio", lambda *a, **kw: asyncio.sleep(0))
    cli.cmd_serve(cli.argparse.Namespace(config=None, host=None, port=None, no_loop=True))
    cli.cmd_acp(cli.argparse.Namespace(config=None, proactive=False))
    assert started == [athena, athena]  # `athena serve` and `athena acp` both clear them on start


async def test_a_run_cancelled_while_its_cli_has_not_read_the_prompt_stops_the_cli(tmp_path, run_folders_dir):
    pid_file = tmp_path / "pid"
    provider, request = personal_provider(tmp_path, "claude", write_cli(tmp_path, "claude", NEVER_READS % str(pid_file)))
    run = asyncio.ensure_future(provider.run(request("x" * 2_000_000), RunResult(text="", stop_reason="end_turn")))
    for _ in range(600):  # its prompt is bigger than the pipe holds, so the run waits to hand it over
        if pid_file.exists() and pid_file.read_text():
            break
        await asyncio.sleep(0.05)
    pid = int(pid_file.read_text())
    run.cancel()
    await asyncio.gather(run, return_exceptions=True)
    with pytest.raises(ProcessLookupError):  # stopped and reaped, not left running in a folder that is gone
        os.kill(pid, 0)
    assert list(run_folders_dir.iterdir()) == []
