# Plan 033: Concurrent runs share one run-bridge socket, and nothing a run opens outlives it

> **Executor instructions**: Read `plans/EXECUTOR.md` first. Follow the steps in order and run each step's
> verification before the next. If a STOP condition occurs, stop and report. Plan branches do not edit
> `plans/README.md` (see `plans/PROGRESS.md`, Setup); record the result in `plans/PROGRESS.md`.
>
> **Drift check (run first)**: `git diff --stat 03961d4..HEAD -- src/athena/run_bridge.py src/athena/providers/cli.py src/athena/cli.py src/athena/runtime.py docker-compose.yml tests/test_run_bridge.py`

## Status

- **Priority**: P0 (production outage, issue #50)
- **Effort**: S–M
- **Risk**: LOW–MEDIUM (every personal-AI run opens and closes the bridge; covered by the bridge and provider tests)
- **Depends on**: 032 (the run bridge)
- **Category**: reliability
- **Planned at**: commit `03961d4`, 2026-12-07

## Why this matters

After about 2.5 days the backend reached its open-files limit (1024): 979 descriptors were sockets listening on
loopback. Every route answered 502 through nginx, every run failed with `OSError: [Errno 24]`, about 24,000
`athena-claude-*` / `athena-cfg-*` directories were left in `/tmp`, and 16,272 `agent_failed` notices were queued in a
week, one per failed run. Listeners grew even when every run failed at model sign-in (`BrainUnavailable`).

## Cause (reproduced)

`RunBridge.open()` checked `if self._server is None:` and then awaited `asyncio.start_server(...)`. Runs that opened
in the same moment each passed the check, each started a listening socket, and each assignment overwrote the last.
`close()` closed only the socket it still held; the others listened until the process ended.

Reproduced before the fix on both asyncio and uvloop (the backend's loop): three runs opened together get three
ports, and two listeners are left after all three close, every round. The sign-in failure path leaks the same way,
because the bridge opens in `run_folders` before the CLI starts; the run's `finally` did close its token, but by then
the socket it would have closed was already overwritten. `tests/test_run_bridge_sockets.py` fails 13 of its 15 bridge
and provider tests against the old `run_bridge.py`.

## Current state

- `src/athena/run_bridge.py:60-78`: `open()` / `close()` as above; `close()` is sync and does not wait.
- `src/athena/providers/cli.py:85-95`: `run_folders` makes two temp directories, opens the bridge, closes it in `finally`.
- `src/athena/runtime.py` `_guarded_run`: one `agent_failed` notice per failed run once a key has failed 3 times
  (or at once, for keys with no case).
- `docker-compose.yml`: the `athena` service sets no `ulimits`; Docker's default `nofile` is 1024.

## Scope

**In scope**: `src/athena/run_bridge.py`, `src/athena/providers/cli.py`, `src/athena/cli.py` (start-up sweep),
`src/athena/runtime.py` (notice collapse), `docker-compose.yml`, `tests/test_run_bridge.py`,
new `tests/test_run_bridge_sockets.py`, `tests/test_loop_resilience.py`.

**Out of scope**: notifying Admins when the container health check fails (see "Left out").

## Steps

### Step 1 — one socket per loop, closed on every path

- `open()` takes an `asyncio.Lock` around "start listening if nothing is" and registering the run, with no await
  between the socket being kept and the token being registered. Starting to listen is `start_server(...,
  start_serving=False)` then `start_serving()`; a failure or cancellation in between closes that socket.
- `close()` is `async`: pops the run, cancels its waiting calls, aborts its helper's connections, and with no run left
  detaches the server, aborts every connection to it, closes it and waits (up to 5 s) for `wait_closed()`. Everything
  that frees a descriptor happens before the wait, so a cancelled close still frees them. A second close does nothing.
- `run_folders` awaits `close()`.
- `CliProvider.spawn()` stops the CLI on every way out: the prompt is handed over inside the `try` (a CLI that quit
  before reading it is not an error; its stderr says why), and `_stop()` kills the CLI if it still runs, cancels the
  readers and waits for both, so a cancelled or failed run leaves no process or pipe behind (found in review).

**Verify**: `pytest -q tests/test_run_bridge.py tests/test_run_bridge_sockets.py`. The new tests: 25 runs opened at
once share one listening socket, none after they close (asyncio and uvloop); runs opening while the last run closes;
an `open()` cancelled at every await point; a failed `start_server` and a failed `start_serving`; a run opening while the old socket still closes; a `close()` cancelled while it waits; a run's helper connection dropped at close; a
silent connection does not hold the socket; a soak of 480 overlapping runs keeps the descriptor count flat; personal
Claude Code and Codex runs that fail at sign-in, whose CLI cannot start, or that are cancelled mid-run (also before the CLI
read its prompt) leave no listener, no process and no temp directory.

### Step 2 — stale run folders are removed on start

`providers/cli.clear_stale_run_folders(config)` removes `athena-claude-*`, `athena-codex-*` and `athena-cfg-*`
directories directly in `tempfile.gettempdir()`, owned by this user, not symlinks, and older than
max(1 h, 2 × the longest configured run timeout) (other processes, such as each chat's `athena acp`, share the
directory and may have runs going). `athena serve` and `athena acp` run it on a daemon thread at start.

**Verify**: tests in `tests/test_run_bridge_sockets.py` (only Athena's own and only stale ones; links never followed;
both commands start it).

### Step 3 — `ulimits: nofile: 65536` on the `athena` service in `docker-compose.yml`

**Verify**: `docker compose config` shows it.

### Step 4 — one `agent_failed` notice per kind of error per hour

`Athena._notify_run_failed`: the first failure of an error type sends the notice; others within an hour are counted
in `kv("run_failed_notice", <error type>)` with the first five keys, and the next notice says "N more runs failed the
same way since HH:MM UTC (case:…, …)", with the date when it was another day.

**Verify**: `pytest -q tests/test_loop_resilience.py`.

## Done criteria

- [x] Many concurrent runs → exactly one listening socket; none after they close (asyncio and uvloop)
- [x] A failing run (sign-in, missing CLI, cancelled) leaves no socket and no temp directory
- [x] A soak of overlapping runs keeps the descriptor count flat
- [x] Stale run folders are removed on start
- [ ] A failing health check produces a notice: left out (below)
- [x] Full console suite; ruff clean

## Left out

**Notice when the backend's health check keeps failing.** The process that would send the notice is the one that
cannot answer: with no descriptors left it cannot open the database or reach Slack either. It needs a watcher outside
the backend (the chat app container, or a Docker/Uptime Kuma monitor on `/healthz`), which is more than a small
change on this branch. A cheap in-process early warning (a tick step that compares open descriptors to
`RLIMIT_NOFILE` and tells Admins at 80%) would have caught this leak days early; worth its own plan.

## Deploy notes

- `docker compose up -d athena` after the release picks up the new `ulimits` (a plain restart does not).
- The first start removes the old run folders in the background; expect one log line with the count.
- Check after a day: `ls /proc/1/fd | wc -l` inside the container stays flat while runs happen.
