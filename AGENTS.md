# Start here

You are working on Athena, a self-hosted AI support agent. [README.md](README.md) says what it does;
[docs/](docs/) has the details. The chat app in `webui/` has its own rules in [webui/AGENTS.md](webui/AGENTS.md):
read them before changing anything there.

## What Athena is

Two Python packages live in one repository:

| Path | What it is | Stack |
|---|---|---|
| `src/athena/` | The agent, its console and JSON API | Python 3.11+, FastAPI, SQLAlchemy 2, SQLite (WAL) or PostgreSQL, Jinja templates in `src/athena/web/templates/` |
| `webui/agentwebui/` | The chat app people use every day ("the chat app") | Python aiohttp server; front end is plain ES modules with Preact + htm in `webui/agentwebui/static/js/`, **no build step, no npm** |

Flow: connectors (`src/athena/connectors/`) turn helpdesk tickets into cases (`events.py`), a 60-second loop
(`runtime.py` `tick`) runs the deterministic supervisor and per-tick steps, the model (`brain.py`, `providers/`) works
cases with tools (`tools.py`), people approve drafts, `dispatch.py` sends.

## Commands

```bash
pip install -e ".[dev]" ruff               # Athena, its test tools and the linter
pytest -q -n auto                          # the console suite, in parallel; SQLite, no network or API key
ruff check src tests webui                 # line length 140; must say "All checks passed!"
cd webui && pip install -e ".[dev]" && pytest -q -n auto   # the chat app's own suite
node --check webui/agentwebui/static/js/<file>.js          # JS syntax, no build step
```

- One test file: `pytest -q tests/test_accounts.py`. Plain `pytest -q` runs serially.
- Each test starts from a copy of one migrated database (`tests/conftest.py`); `ATHENA_TEST_TEMPLATE_DB=0` turns
  that off and builds every database from scratch.
- Athena's own command line from a checkout: `python -m athena ...` (with `PYTHONPATH=src` if your venv's editable
  install points at another checkout).
- `requirements.lock` and `webui/requirements.lock` pin every dependency with hashes; CI and the Docker images
  install from them. When you raise a dependency, change its floor in `pyproject.toml` and regenerate the lockfile
  in the same commit, with the command at the top of the lockfile (`pip install uv` first).

## Conventions to match

- **Line length 140**, type hints everywhere, `from __future__ import annotations` at the top of modules.
- **Comments say why, in plain sentences.** Docstrings are short and written for an operator, not a programmer.
  Match the tone of the file you are in.
- **Markers and small state** go in the key-value table: `athena.db.kv_get(namespace, key, default)` /
  `athena.db.kv_set(namespace, key, value)`.
- **Every decision is audited**: `athena.db.audit(org_id, actor, "noun.verb", case_id, **detail)`.
- **Roles**: Admin, Lead, Engineer, Viewer. Route guards are in `src/athena/web/auth.py` (`require`,
  `require_admin`, `require_manager`); per-permission checks use `permissions.allows(principal, "<permission>")`;
  product scope uses `scope_for(principal)` from `src/athena/scope.py`. A Lead must never gain an Admin's or the
  operator's reach.
- **Customer-facing behavior stays behind human approval.** Never lower an approval level to make a test pass.
- **Tests**: console tests use the `athena` and `channel` fixtures in `tests/conftest.py` (`FakeClient` is the fake
  model, `FakeChannel` the fake customer channel). Each test file builds its own `TestClient` and sets the fast
  password hasher (see `tests/test_accounts.py`). Chat app tests use `settings_for` / `client_for` from
  `webui/tests/conftest.py`. Name tests as sentences: `test_a_lead_cannot_add_a_command_server`.
- **User-facing words**: say "product" (not "project"), "chat app", "the team's AI", "your own AI". Short, plain
  sentences.

### Adding a migration

Database changes are migrations. Add `src/athena/migrations/NNNN_<name>.py` with an `upgrade(engine)` function that
uses the helpers `add_column`, `create_index`, `create_tables` from `src/athena/migrations/__init__.py`; model it on
`src/athena/migrations/1101_helpdesk_state.py`. Take the next free number in your series (the module docstring says
how numbers are grouped). A migration must be safe to run twice: `athena serve` and `athena acp` can start against
one database at the same moment. Also add the column to the SQLAlchemy model in `src/athena/db.py` (or the matching
`db_*.py`). `Database.create_all()` runs pending migrations on every start.

### Adding a feature flag

New behavior that changes what customers or the team receive goes behind a flag or a setting. Add the flag's name
and a one-line description to `FEATURES` in `src/athena/config.py`, check it with `config.feature("name")` (an
unknown name raises, so a typo fails loudly), and turn it on in a test with `features={"name": True}` in
`make_config`. Flags are off until `features: {name: true}` in `athena.yaml`.

## How production is deployed

Production is one company's install: FreeScout helpdesk, several products and people, per-person sign-in
(`AUTH_MODE=athena`). [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) covers the Docker install, compose profiles, backups
and releases. A release goes out with `deploy/release.sh <ssh-target> <git-ref>`, which backs up, builds, swaps,
records `DEPLOYED_REV` and checks `/healthz`; `--dry-run` prints the steps. Only the operator deploys: never deploy,
push or open a pull request unless you are asked to.

## Never commit

- `.env`, `agentwebui.env`, `athena.yaml` or `athena.override.yaml` (they hold the install's secrets and settings)
- `data/` or any `*.db` file (people's cases and sign-ins)
- a secret of any kind: API keys, tokens, passwords. Tests use obviously fake values.
