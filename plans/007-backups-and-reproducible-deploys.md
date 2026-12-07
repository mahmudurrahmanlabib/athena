# Plan 007: Nightly backups that restore, and a deploy that names its commit

> **Executor instructions**: Read `plans/EXECUTOR.md` first. Follow this plan step by step and run each
> verification. If a STOP condition occurs, stop and report. When done, update this plan's row in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat e867427..HEAD -- src/athena/cli.py docs/DEPLOYMENT.md deploy/`

## Status

- **Priority**: P1
- **Effort**: S–M
- **Risk**: LOW (additive; reads the live database, never writes it)
- **Depends on**: none
- **Category**: dx (operations)
- **Planned at**: commit `e867427`, 2026-11-20

## Why this matters

Production keeps every case, account, audit record and encrypted secret in one SQLite file on a Docker volume.
The only backups are the ones made by hand at each deploy; nothing runs on a schedule and no restore has been
written down or tried. Production is also deployed by copying a tarball of a local branch, and the 122 commits it
runs have never been pushed to the remote or run in CI. One bad migration, a lost disk or a lost laptop loses data
or source. This plan adds a backup command, a nightly timer, a tested restore, and a deploy script that records
exactly what was shipped.

## Current state

- `docs/DEPLOYMENT.md:163-166` is all the backup guidance:
  "Back up the database (the `athena-data` volume or your Postgres), `athena.yaml`, and the console's
  `athena.override.yaml` with its `.env`. Everything else can be rebuilt."
- There is no backup code in `src/athena`. The chat app has one to copy
  (`webui/agentwebui/__main__.py:42-55`):

```python
def backup(settings, target: str) -> int:
    source = settings.data_dir / "chats.db"
    ...
    path = Path(target or settings.data_dir / "backups" / f"chats-{time.strftime('%Y%m%d-%H%M%S')}.db")
    store = Store(source)
    try: store.backup(path)          # sqlite3 Connection.backup: consistent while the server runs
    finally: store.close()
```

- CLI commands are registered in `src/athena/cli.py` `main()` with `sub.add_parser(...)` and a `cmd_<name>(args)`
  function each (for example `cmd_sync_helpdesk` at line 290, parser at 507-514); `_athena(args)` (line 45) builds
  the runtime from the config path.
- The database URL is `config.db_url`; on production it is `sqlite:////data/athena.db` inside the `athena`
  container (volume `athena_athena-data`), and the chat app's is `/data/chats.db` inside `agentwebui`.
- Production layout (from the operator's notes): `/opt/athena/app` holds the code plus the server-only files
  `.env`, `agentwebui.env`, `athena.yaml`, `DEPLOYED_REV`; `/opt/athena/backups` (mode 700) holds manual backups;
  the stack is started with `cd /opt/athena/app && sudo docker compose up -d --build`; compose files are named by
  `COMPOSE_FILE` in `.env`. A deploy today is: `git archive` → copy → extract into a fresh folder → copy the four
  server-only files → build → swap folders → `up -d` → check `/healthz`.
- `deploy/` contains `athena.service`, `Caddyfile`, `agentwebui/` (compose, Dockerfile, nginx.conf), examples.

## Scope

**In scope**: `src/athena/cli.py` (new `backup` command), `src/athena/backup.py` (create),
`deploy/backup/athena-backup.sh`, `deploy/backup/athena-backup.service`, `deploy/backup/athena-backup.timer`
(create), `deploy/release.sh` (create), `docs/DEPLOYMENT.md`, `tests/test_backup.py` (create).

**Out of scope**: running anything on the production server, pushing branches, changing the compose files or
`.github/workflows/` (plan 008).

## Steps

### Step 1: `athena backup`

Create `src/athena/backup.py`:

```python
def backup_sqlite(source: Path, target: Path) -> Path:
    """A consistent copy of a SQLite database, safe while Athena runs (SQLite's online backup)."""
def verify(path: Path) -> None:
    """Raise if the copy isn't a healthy database: `PRAGMA integrity_check` must answer 'ok' and `cases` must be readable."""
def prune(folder: Path, pattern: str, keep: int) -> list[Path]:
    """Delete all but the newest `keep` files matching `pattern`; return what was deleted."""
```

Add `cmd_backup` to `cli.py`: `athena backup [--out DIR] [--keep N] [--verify]`. Default `--out` is
`<folder of athena.yaml>/backups`, default `--keep 14`. It refuses a non-SQLite database with a one-line message
pointing to `pg_dump`. File name: `athena-<UTC YYYYMMDDTHHMMSSZ>.db`, mode `0600`. It also copies the override YAML
next to it (`athena.override-<stamp>.yaml`) when one exists: `config.override_path` is a **property**
(`src/athena/config.py:341-343`) holding the file's path or None. It
prints the path. It must not copy or print `.env` (secrets); the docs tell the operator to back that up separately.

**Verify**: `$PY -m pytest -q -p no:cacheprovider tests/test_backup.py` with tests:
`test_backup_is_a_healthy_copy_while_athena_writes`, `test_verify_refuses_a_truncated_file`,
`test_prune_keeps_the_newest`, `test_postgres_is_pointed_to_pg_dump`.

### Step 2: The nightly job

Create `deploy/backup/athena-backup.sh` (POSIX sh, `set -eu`): runs
`docker compose exec -T athena athena backup --out /data/backups --keep 14 --verify` and
`docker compose exec -T agentwebui python -m agentwebui backup` from `/opt/athena/app`, then copies both newest
files out of the volumes into `${ATHENA_BACKUP_DIR:-/opt/athena/backups}` with mode 600, prunes that folder to 30
files per kind, and, when `ATHENA_BACKUP_REMOTE` is set, runs `rclone copy` of the folder to it. It exits non-zero
on any failure and prints one summary line. Check how the chat app's CLI names its backup command first
(`sed -n 1,40p webui/agentwebui/__main__.py`).

Create the systemd unit and timer (`OnCalendar=*-*-* 20:30:00 UTC`, `Persistent=true`), modeled on
`deploy/athena.service` for style.

**Verify**: `sh -n deploy/backup/athena-backup.sh` → no output; `systemd-analyze verify` is not available on macOS,
so check the unit files by reading them against `deploy/athena.service`.

### Step 3: A release script that records what it shipped

Create `deploy/release.sh <ssh-target> <git-ref>` that performs the documented deploy exactly (see "Current
state"), with these properties: refuses a dirty work tree; resolves the ref to a full SHA; runs the backup script
on the server first; builds before swapping; keeps the previous folder as `app.prev-<short sha>` and tags the
previous images `:pre-<short sha>`; writes `DEPLOYED_REV` as `<ref> @ <UTC time> (<full sha>)`; waits for
`/healthz` to answer 200 and prints the rollback commands if it does not. The script must never print the contents
of `.env`, `agentwebui.env` or `athena.yaml`. Add `--dry-run` that prints each remote command instead of running it.

**Verify**: commit your work first (the script refuses a dirty work tree, in dry-run mode too), then
`sh -n deploy/release.sh`; `deploy/release.sh --dry-run example.invalid HEAD` prints the steps and exits 0.

### Step 4: Document backup, restore and release

Rewrite the "Backups" section of `docs/DEPLOYMENT.md`: what is backed up and where, how to install the timer
(three commands), how to restore (stop the stack, copy the file over `athena.db`, remove `-wal`/`-shm`, start,
check `/healthz`, run `athena doctor`), the restore drill ("once a quarter, restore last night's file on your
laptop with `ATHENA_DATABASE_URL=sqlite:///./restore.db athena doctor`"), and that `.env` (which holds
`ATHENA_SECRET_KEY`, without which stored secrets cannot be read) must be kept in a password manager. Add a
"Releases" section describing `deploy/release.sh` and that production should run a commit that exists on the remote.

**Verify**: `grep -c "restore" docs/DEPLOYMENT.md` ≥ 3.

## Done criteria

- [ ] `athena backup --help` works: `PYTHONPATH=src $PY -m athena backup --help` exits 0 (without `PYTHONPATH=src`
      the shared venv imports another worktree's code)
- [ ] `tests/test_backup.py` has the four tests and passes; full console suite passes; ruff clean
- [ ] `deploy/backup/` has the script, unit and timer; `deploy/release.sh` exists and passes `sh -n`
- [ ] `plans/README.md` row updated

## STOP conditions

- The chat app has no CLI entry for its backup (then call `Store.backup` through `python -c`, and say so).

## Deploy notes (operator, after merge)

1. Push the integration branch to the remote so production runs a commit that exists somewhere else.
2. On the server: copy `deploy/backup/*` into place, `systemctl enable --now athena-backup.timer`, run the script
   once by hand, and confirm two new files in `/opt/athena/backups`.
3. Set `ATHENA_BACKUP_REMOTE` to off-server storage. Until then a lost disk still loses everything.

## Maintenance notes

When the database moves to Postgres, replace step 1's body with `pg_dump`; the timer and docs stay. Reviewers:
check the scripts quote every variable and never echo secrets.
