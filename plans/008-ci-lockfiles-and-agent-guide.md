# Plan 008: CI runs on every branch, builds are repeatable, and agents have a guide

> **Executor instructions**: Read `plans/EXECUTOR.md` first. Follow this plan step by step and run each
> verification. If a STOP condition occurs, stop and report. When done, update this plan's row in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat e867427..HEAD -- .github/workflows pyproject.toml webui/pyproject.toml Dockerfile deploy/agentwebui/Dockerfile webui/Dockerfile`

## Status

- **Priority**: P2
- **Effort**: M
- **Risk**: LOW
- **Depends on**: none
- **Category**: dx
- **Planned at**: commit `e867427`, 2026-11-20

## Why this matters

CI runs only on `main` and on pull requests, so the branches production actually runs have never been tested by
it. Every dependency is a `>=` floor with no lockfile, so two builds of the same commit can install different
library versions. The full console suite takes five minutes because 1,173 tests each build a fresh database
(about 0.25 s of setup each; no single test dominates). There is no guide at the repository root for coding
agents. After this plan: every push is tested, builds are pinned, the suite runs in parallel, and `AGENTS.md`
explains the repository.

## Current state

```yaml
# .github/workflows/ci.yml:3-6
on:
  push:
    branches: [main]
  pull_request:
# job "test": matrix python 3.11/3.12/3.13; steps: pip install -e ".[dev]" ruff ; ruff check src tests ; pytest -q
# job "webui": matrix 3.11/3.13; working-directory webui; pip install -e ".[dev]" ; pytest -q   (no ruff)
```

- Actions in `ci.yml` are pinned by commit SHA with a version comment; `.github/workflows/images.yml` uses tags
  (`actions/checkout@v4`, `docker/setup-qemu-action@v3`, ...) and builds images only for `v*` tags.
- `pyproject.toml:11-27`: all dependencies are `>=`; dev extras are `pytest>=8.0`, `pytest-asyncio>=0.24`.
  `webui/pyproject.toml`: `aiohttp>=3.9,<4`. No lock or constraints file exists.
- `Dockerfile:1` and `deploy/agentwebui/Dockerfile` start `FROM python:3.12-slim`. `webui/Dockerfile:8-10`
  installs Node by piping a remote installer into a shell and installs npm CLIs without versions;
  `deploy/agentwebui/Dockerfile` (the one production uses) pins the CLI versions.
- `tests/conftest.py:97-99`: the `athena` fixture builds `Athena(make_config(tmp_path), client=FakeClient([]))` per
  test, which runs `create_all()` and all migrations on a new file.
- `ruff check src tests` passes today; `webui/` is not linted. `README.md:254` says "123 tests".
- `webui/AGENTS.md` exists (chat app rules); there is no root `AGENTS.md` or `CLAUDE.md`.
- `plans/EXECUTOR.md` describes the repository's layout and conventions; reuse its content for `AGENTS.md`.

## Scope

**In scope**: `.github/workflows/ci.yml`, `.github/workflows/images.yml`, `pyproject.toml` (dev extras and ruff
config only), `webui/pyproject.toml` (dev extras only), `requirements.lock`, `webui/requirements.lock` (create),
`Dockerfile`, `deploy/agentwebui/Dockerfile`, `webui/Dockerfile`, `AGENTS.md` (create), `README.md` (the test-count
line), `tests/conftest.py` (template database only), and `webui/agentwebui/*.py` + `webui/tests/*.py` for
mechanical lint fixes only (step 3).

**Merge note**: plans 003 and 009 run in the same wave and touch `webui/agentwebui/*.py` and `tests/conftest.py`.
Do step 3's lint fixes as the **last** commit on your branch, after 003 has merged into `r11/integration`
(merge `r11/integration` into your branch first), and add only new helpers to `tests/conftest.py`.

**Out of scope**: application code; raising or lowering any runtime dependency version; `docker-compose.yml`.

## Steps

### Step 1: CI on every push

`ci.yml`: change the trigger to `push:` on all branches (`branches: ["**"]`) and keep `pull_request`. Add
`cache: pip` to both `setup-python` steps. Add Python 3.12 to the `webui` matrix (the image runs 3.12).

**Verify**: `$PY -c "import yaml; yaml.safe_load(open('.github/workflows/ci.yml'))"` → no error.

### Step 2: Parallel tests from a template database

- Add `pytest-xdist>=3.6` to the dev extras in both `pyproject.toml` files.
- In `tests/conftest.py`, add a session-scoped fixture that builds one migrated SQLite file
  (`Database(url).create_all()`) in a session temp folder, and make `make_config` / the `athena` fixture start each
  test by copying that file to the test's `tmp_path` when the test uses the default config. Tests that build their
  own `Athena(...)` or `Database(...)` keep working unchanged. Guard with an env switch
  `ATHENA_TEST_TEMPLATE_DB=0` to turn the copy off.
- CI: `pytest -q -n auto`.

**Verify**: `$PY -m pip install pytest-xdist` is **not** allowed in the shared venv; instead create a throwaway venv
(`python3.11 -m venv /tmp/athena-008 && /tmp/athena-008/bin/pip install -e ".[dev]"`) and run
`/tmp/athena-008/bin/python -m pytest -q -p no:cacheprovider -n auto tests` → `1173 passed, 1 skipped` (or your
branch's count) in under 2 minutes. Run it three times; any test that fails only under `-n auto` is
order-dependent: fix the test's isolation, do not mark it serial without a comment saying why.

### Step 3: Lint the chat app too

Add `webui` to ruff: in `ci.yml` run `ruff check src tests webui`. Fix what it reports in `webui/` mechanically
(imports, unused names). If there are more than 60 findings of a rule, add that rule to a `per-file-ignores` entry
for `webui/**` in `pyproject.toml` with a comment, and fix the rest.

**Verify**: `$PY -m ruff check src tests webui` → `All checks passed!`; chat app tests still pass.

### Step 4: Lockfiles and pinned images

- Generate `requirements.lock` and `webui/requirements.lock` with `pip-compile` or `uv pip compile` (in the
  throwaway venv) from each `pyproject.toml` including the extras the Dockerfiles install, with hashes.
- Dockerfiles: install with `pip install --require-hashes -r requirements.lock` then `pip install --no-deps .`.
  Pin each `FROM` by digest with the tag in a comment (`python:3.12-slim@sha256:...`); get the digest with
  `docker buildx imagetools inspect python:3.12-slim` if Docker is available, otherwise leave a
  `# TODO(operator): pin digest` comment on that line and say so in your report.
- `webui/Dockerfile`: replace the piped installer with the same pinned approach `deploy/agentwebui/Dockerfile`
  uses, and give the npm CLIs the versions pinned there (`deploy/agentwebui/Dockerfile:20-21` pins claude-code and
  codex; for the two `@agentclientprotocol/*-acp` packages, pin the current version from `npm view <pkg> version`
  and say which you chose).
- `images.yml`: pin its actions by SHA the way `ci.yml` does (same SHAs where the action is the same).
- CI: install with the lockfile (`pip install -r requirements.lock && pip install --no-deps -e ".[dev]"`), and add
  a weekly scheduled job that only runs `pip install -e ".[dev]"` unpinned + tests, to notice upstream breakage.

**Verify**: `/tmp/athena-008/bin/pip install --dry-run --require-hashes -r requirements.lock` exits 0.

### Step 5: `AGENTS.md`

Create a root `AGENTS.md` (under 120 lines) from `plans/EXECUTOR.md`'s sections "What Athena is", "Commands"
(without the machine-specific venv paths: use `pip install -e ".[dev]" ruff` and `pytest -q -n auto`),
"Conventions to match", plus: how to add a migration, how to add a feature flag, how production is deployed
(`deploy/release.sh`, see `docs/DEPLOYMENT.md`), and "never commit `.env`, `data/` or a secret". Link to
`webui/AGENTS.md` for chat app rules. Fix `README.md`'s test count to say "about 1,400 tests across both packages".

**Verify**: `wc -l AGENTS.md` ≤ 120; every command in it runs.

## Done criteria

- [ ] `ci.yml` triggers on all branches, uses the lockfile, runs `-n auto` and lints `webui`
- [ ] Both lockfiles exist with hashes; Dockerfiles install from them
- [ ] Full console suite passes serially (`$PY -m pytest -q -p no:cacheprovider tests`) and in parallel in the throwaway venv
- [ ] `AGENTS.md` exists; `README.md` no longer says "123 tests"
- [ ] `plans/README.md` row updated

## STOP conditions

- The template-database fixture changes any test's outcome (not just its speed).
- A hashed lockfile cannot be produced for a dependency (platform-specific wheels): produce an unhashed pinned
  file instead and report it.

## Deploy notes

The operator must push the branch for CI to run at all. The first run may be red on Python 3.13 or Linux for
reasons a Mac never showed; those failures are findings, not regressions.

## Maintenance notes

Dependabot (`.github/dependabot.yml` exists) should be pointed at the lockfiles. When a dependency is raised, both
the `pyproject.toml` floor and the lockfile change in the same commit.
