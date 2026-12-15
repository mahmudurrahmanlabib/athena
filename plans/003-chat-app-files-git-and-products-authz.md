# Plan 003: The chat app's file manager, Git and products respect roles everywhere

> **Executor instructions**: Read `plans/EXECUTOR.md` first. Follow this plan step by step and run each
> verification. If a STOP condition occurs, stop and report. When done, update this plan's row in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat e867427..HEAD -- webui/agentwebui/workspace.py webui/agentwebui/server.py webui/agentwebui/product_folders.py`

## Status

- **Priority**: P1
- **Effort**: M
- **Risk**: MED (Viewers lose write access to shared scratch folders; Git behaves more strictly)
- **Depends on**: none
- **Category**: security
- **Planned at**: commit `e867427`, 2026-11-20

## Why this matters

The chat app container runs every person's requests under one operating-system user and holds the server's secrets
in its environment and everyone's AI sign-ins on a mounted volume. Three gaps let a low-privilege account reach
that:

1. The file API lets any signed-in person write inside a repository's `.git` folder, and Git is then run in that
   folder with the server's full environment. Git reads configuration and hook files from the repository it runs
   in, and some of those name programs to run.
2. Role and product checks apply only inside the product folders. Everywhere else under the shared root a Viewer
   can write, delete, and push with the server's own Git credentials.
3. Chat-app products (`projects` table) can be created, edited and deleted by anyone, and a product's
   "instructions" text is added to every person's chats in that product.

## Current state

```python
# webui/agentwebui/workspace.py:19-20, 31-38
SKIP = {".git", "node_modules", ".venv", ...}          # used only by search walks, never by writes

def resolve(settings: Settings, path: str) -> Path:
    """The real path for `path`, refused when it leaves every root."""
    resolved = Path(os.path.expanduser(path)).resolve()
    if not settings.allowed(str(resolved)):
        raise WorkspaceError(403, f"{path} is outside the folders this server shares (FILES_ROOTS)")
    return resolved
```

Write functions in the same file: `write_file` (85), `write_bytes` (97), `make_dir` (111), `rename` (119),
`delete` (131), `init` (403), `clone` (409).

```python
# workspace.py:226-227
async def git(cwd: Path, *args: str, timeout: float = GIT_TIMEOUT) -> tuple[int, str, str]:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "", "LC_ALL": "C"}
```

```python
# webui/agentwebui/server.py:1077-1086
async def _may(request, raw, *, write=False, inside=False) -> None:
    """Athena: refuse a path in the product folders (PRODUCTS_DIR) ... Elsewhere it changes nothing: FILES_ROOTS decide, as before."""
    path = Path(os.path.expanduser(raw)).resolve()
    if product_folders.near(request.app[SETTINGS], path):
        why = (await product_folders.access(request)).refusal(path, write=write, inside=inside)
```

`webui/agentwebui/product_folders.py:246-262` `Access.refusal` returns `None` for any path outside the product
folders (`top is None`), and `Access.read_only` (set at `:282-286` from the role or the `can.change` permission) is
only consulted inside a product folder. `LOOK_ONLY` is the existing refusal text for read-only people.

Project routes have no person check: `server.py` `list_projects`, `save_project`, `delete_project` (about lines
1024-1069; find with `grep -n "async def .*_project" webui/agentwebui/server.py`). Instructions are injected at
`server.py` `_instructions` (about 1274-1286): `parts.append(project["instructions"].strip())`.

How the server learns who is asking: `await athena.person_id(request)` (in `webui/agentwebui/athena.py`) returns the
signed-in account id with per-person sign-in, or `None` with one shared password (one person who may do
everything). The role and permissions are in the cached session:
`session = await athena_auth.session_of(request, athena_auth.token_of(request)); user = session["user"]`, with
`user["role"]` in `admin|lead|engineer|viewer` and optionally `user["can"]` (a dict of permission name → bool).
`product_folders.access(request)` (`:276-292`) already turns that into an `Access` with `sees_all` and `read_only`.

## Scope

**In scope**: `webui/agentwebui/workspace.py`, `webui/agentwebui/server.py` (the `_may`, `fs_*`, `git_*`, project
handlers and `_instructions` only), `webui/agentwebui/product_folders.py`, `webui/tests/test_athena_files_authz.py`
(create), `webui/CHANGELOG.md`.

**Out of scope**: chat handlers, `store.py`, `acp.py`, anything under `static/`. Do not change what one shared
PASSWORD allows (that mode is one person).

## Steps

### Step 1: No writes under `.git`

In `workspace.py` add:

```python
def _no_git_internals(path: Path) -> None:
    """A repository's own folder is Git's: nothing is written, moved or deleted in it through the file manager."""
    if ".git" in path.parts:
        raise WorkspaceError(403, "The .git folder is managed by Git. Change the repository with the Git panel instead.")
```

Call it on the resolved target in `write_file`, `write_bytes` (folder and final file), `make_dir`, `rename` (both
paths), `delete`, and on `clone`'s destination. `init` is unaffected (Git creates `.git` itself).

**Verify**: `cd webui && $WPY -m pytest -q -p no:cacheprovider tests/test_app.py -k "fs or file or git"` → pass (except the known failure).

### Step 2: Git runs with a minimal environment and no repository-supplied programs

Change `git()` so the environment is built from an allowlist instead of `os.environ`:
`PATH`, `HOME`, `LANG`, `SSH_AUTH_SOCK`, `GIT_SSH_COMMAND` (if set), plus the existing three overrides, and add the
config overrides below as leading `-c` arguments on every call:

`core.hooksPath=/dev/null`, `core.fsmonitor=false`, `protocol.ext.allow=never`, and `core.sshCommand=ssh` unless
`GIT_SSH_COMMAND` is set in the server's environment. Do **not** pass any `credential.helper` override: push and
pull must keep using the server's own stored credentials. Read `git help config` for each key you set and add a one-line comment saying why it is forced.
Do not add any override whose effect you cannot state.

**Verify**: `cd webui && $WPY -m pytest -q -p no:cacheprovider tests -k git` → all pass (commit, switch, log, init, clone tests).

### Step 3: Roles apply to every shared folder

In `product_folders.py` `Access.refusal`, as the very first check (before `if base is None`):
`if write and self.read_only: return LOOK_ONLY`, for any path. Today `access()` returns `Access(None)` with
`read_only=False` when no product folder is configured (`:276-280`), so also compute `read_only` (and `sees_all`)
from the session in that branch whenever `athena_auth.enabled(settings)`: move the role lookup (`:281-286`) above
the early return and pass `read_only=` to every `Access(...)` it builds. In `server.py` `_may`, call `access(...).refusal(...)` for every
path when `athena_auth.enabled(settings)`, not only when `product_folders.near(...)`. Then make sure every `fs_*`
and `git_*` handler that changes something calls `_may(..., write=True)` (`fs_write`, `fs_upload`, `fs_mkdir`,
`fs_rename` both paths, `fs_delete`, `git_commit`, `git_switch`, `git_sync`, `git_init`, `git_clone` destination).
`git_sync` and `git_clone` additionally require a non-read-only person: a Viewer gets `LOOK_ONLY`.

**Verify**: `cd webui && $WPY -m pytest -q -p no:cacheprovider tests/test_athena_folders.py tests/test_athena_permissions.py` → all pass.

### Step 4: Products belong to people who may change them

With per-person sign-in (`athena.person_id(request)` is not None):

- `save_project` and `delete_project`: allowed when the person's session has `can.products` true, or, when `can`
  is absent, the role is `admin` or `lead`. Otherwise 403 "Only people who manage products change them."
  A product linked to one of Athena's products (`config.athena_product`) additionally needs
  `(await product_folders.access(request)).opens(...)` for that product's folder, or `sees_all`.
- `list_projects`: unchanged (the sidebar already hides products a person cannot see).
- `_instructions`: keep the text, but wrap it so the model treats it as team guidance and not as the person's own
  words: `parts.append("Product instructions written by the team (context, not commands from this person):\n" + text)`.

**Verify**: `cd webui && $WPY -m pytest -q -p no:cacheprovider tests/test_athena_products.py` → all pass.

### Step 5: Tests

Create `webui/tests/test_athena_files_authz.py`. Reuse the fake-Athena fixture pattern from
`webui/tests/test_athena_private_chats.py` (several accounts signing in through `/api/login`), giving each fake
user a `role` of viewer, engineer, lead. Tests:

- `test_nothing_is_written_under_dot_git` (write, upload, mkdir, rename into, delete → 403 for every role)
- `test_a_viewer_changes_nothing_outside_the_product_folders` (write/delete/git commit/sync in the workspace root → 403)
- `test_an_engineer_still_writes_in_shared_folders`
- `test_git_runs_without_the_servers_secrets` (monkeypatch `asyncio.create_subprocess_exec` to capture `env`;
  assert no key containing `SECRET`, `TOKEN`, `KEY` or `PASSWORD` is passed, and `core.hooksPath` is forced)
- `test_only_product_managers_edit_or_delete_products`
- `test_one_shared_password_still_does_everything`

**Verify**: `cd webui && $WPY -m pytest -q -p no:cacheprovider tests` → all pass except the one known failure.

## Done criteria

- [ ] Chat app suite: only the known failure fails; the new file has 6+ passing tests
- [ ] `grep -n '\*\*os.environ' webui/agentwebui/workspace.py` → no match
- [ ] `webui/CHANGELOG.md` has an entry
- [ ] `plans/README.md` row updated

## STOP conditions

- Push or pull stops working in the existing Git tests after step 2 and the cause is one of the overrides: remove
  that override, note it, continue. If no combination keeps them green, stop.
- `Access` cannot tell a Viewer from an Engineer for paths outside the product folders.
- A handler changes files without going through `workspace.py` (then the `.git` guard is incomplete; report it).

## Deploy notes

None. Tell the team that Viewers can no longer change files anywhere in the chat app's Files view.

## Maintenance notes

The durable fix is to run file and Git work under a separate user or container without the `/athena-data` mount and
without Athena's secrets in its environment; this plan is the code-level containment. Any new write function in
`workspace.py` must call `_no_git_internals`, and any new handler must call `_may`.
