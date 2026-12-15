# Plan 002: A Lead can no longer make Athena run a program or send out a server secret

> **Executor instructions**: Read `plans/EXECUTOR.md` first. Follow this plan step by step and run each
> verification. If a STOP condition occurs, stop and report. When done, update this plan's row in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat e867427..HEAD -- src/athena/web/config_page.py src/athena/config_layer.py src/athena/connector_store.py src/athena/web/connectors_api.py src/athena/automation/n8n.py src/athena/web/products.py`

## Status

- **Priority**: P1
- **Effort**: M
- **Risk**: LOW (Admins who added command-based servers from the console keep that; Leads lose it)
- **Depends on**: none
- **Category**: security
- **Planned at**: commit `e867427`, 2026-11-20

## Why this matters

The product's rule is "a Lead never overrides an Admin". Three routes break it. Through them a Lead (who holds the
`settings` and `connections` permissions by default) can make the Athena process start any program, or make it send
any environment variable, including the key that decrypts every stored secret, to an address the Lead chooses. A
fourth route lets a custom role change who works a product without the People guards. This plan closes all four.

## Current state

**A. Settings → Configuration accepts items that start programs.**
`src/athena/web/config_page.py:397-419` (`POST /settings/config/item`) and `:436-450` (`/settings/config/raw`) are
guarded by `auth.require_admin`, which lets in everyone whose role opens the page (Leads included). The only extra
guard is for `reviewers`:

```python
# config_page.py:144-148
def reviewers_guard(p: Principal, *paths: str | None) -> None:
    """... a Lead, who never overrides an Admin, doesn't change them (round 8). Everything else here is open to Leads."""
    if p.role != "admin" and any(str(x).split(".")[0].split("[")[0].strip() == "reviewers" for x in paths if x):
        raise HTTPException(403, "Only Admins change Reviewers: they are accounts, Admins’ among them")
```

`mcp_servers` items carry `command`, `args`, `env` (`src/athena/config.py:289-295`, `McpServerConfig`), and every
configured server is started at `src/athena/runtime.py:208`. `model.cli_path` (`config.py:42,66`) names a binary to
run. `config_layer.py:793` `add_item(top, item, by=)`, `:782` `save_raw(text, by=)`, `:654` `set_values(...)`.
The code's own rule, in `src/athena/mcp_store.py:3-5`, is that servers that run a command "stay in athena.yaml".

**B. The connectors JSON API passes any setting through.**
`src/athena/web/connectors_api.py:80-109` passes `payload["settings"]` to `store.create` / `store.update`.
`src/athena/connector_store.py:108-130` refuses only reserved keys:

```python
RESERVED = frozenset({"type", "name", "enabled", "owner", "shared_with_team", "product"})
```

The `freescout_mcp` connector builds a server config from its settings and starts it
(`src/athena/connectors/freescout.py:26,557-566`):

```python
_MCP_KEYS = ("command", "args", "env", "url", "headers")
self.server = McpServerConfig(name=self.name, **{k: self.settings[k] for k in _MCP_KEYS if k in self.settings})
```

The console form for this connector only offers a URL and a bearer token (`src/athena/web/connections.py:716-728`).

**C. An n8n workflow tool can name any environment variable.**
`src/athena/automation/n8n.py:34` `_ENV = re.compile(r"^[A-Z][A-Z0-9_]{1,99}$")`; `:175-179` reads
`os.environ.get(row.secret_env)` into a request header sent to the tool's stored URL. Tools are created at
`src/athena/web/companions.py:172-198` and `src/athena/web/automation_api.py:24-54` (the `connections` permission).
The creation audit (`n8n.py:87-89`) records the URL's host but not `secret_env`.

**D. Product members bypass the People guards.**
`src/athena/web/products.py:268-277` `assign_members` calls the module-level
`access_mod.set_user_projects(athena.db, ...)`, which skips `Access._may` and `_within_reach`
(`src/athena/access.py:153-157,213-227`). The route (`products.py:1039-1050`) needs only the `products` permission.

## Scope

**In scope**: the six files in the drift check, `src/athena/web/automation_api.py`, `src/athena/web/companions.py`
(validation call sites only), and new tests `tests/test_privilege_boundaries.py`.

Also in scope: `src/athena/web/connections.py`, only its two calls to `store.create` / `store.update` (lines 423
and 425), to pass the new `admin` flag.

**Out of scope**: `src/athena/runtime.py`, `src/athena/config.py` models, the forms in `src/athena/web/connections.py`,
`src/athena/web/setup_routes.py` (Leads adding URL-only MCP servers there is by design: it cannot start a program).

## Steps

### Step 1: Configuration refuses program-starting settings from non-Admins

In `config_page.py`, add next to `reviewers_guard`:

```python
RUNS_PROGRAMS = ("mcp_servers", "model.cli_path")  # settings that name a program Athena starts

def programs_guard(p: Principal, wanted: dict[str, Any] | None, before: dict[str, Any]) -> None:
    """Only an Admin adds or changes something that starts a program (an MCP server's command, the CLI's path)."""
```

It must raise `HTTPException(403, "Only Admins add or change what Athena runs (MCP server commands, the CLI path)")`
when `p.role != "admin"` and either `mcp_servers` differs between `wanted` and `before` in any item's `command`,
`args` or `env`, or `model.cli_path` differs. Call it from: `item` (when `top == "mcp_servers"` and the YAML has
`command`/`args`/`env`), `save_raw` (compare parsed YAML with `layer.read_override()`), and the single-value save
route that calls `layer.set_values` (find it with `grep -n "set_values" src/athena/web/config_page.py`) for the
path `model.cli_path`. A Lead may still add an `mcp_servers` item that has only `url`/`headers`.

**Verify**: `$PY -m pytest -q -p no:cacheprovider tests/test_config_r2.py tests/test_roles_r8.py` → all pass.

### Step 2: Connectors store allows only known settings per type

In `connector_store.py` add `FORBIDDEN_FROM_API: dict[str, frozenset[str]] = {"freescout_mcp": frozenset({"command", "args", "env"})}`
and an `admin: bool = False` keyword on `create` and `update`. When a forbidden key is present in `settings` and
`admin` is false, raise `AccountError("only an Admin sets a connector's command, args or env")`. In
`connectors_api.py`, pass `admin=(p.role == "admin")` in both routes. Check `web/connections.py` for other callers
of `store.create/update` and pass the same flag from the signed-in person.

**Verify**: `$PY -m pytest -q -p no:cacheprovider tests/test_connector_store.py tests/test_freescout_mcp.py` → all pass.

### Step 3: n8n tools only read `N8N_`-prefixed variables

In `n8n.py`, change `_ENV` to `re.compile(r"^N8N_[A-Z0-9_]{1,95}$")` and the error text to
"secret_env: the NAME of an environment variable that starts with N8N_ (e.g. N8N_REFUND_TOKEN), never the secret".
In the run path (`:175-179`), refuse (raise `RuntimeError`) a stored `secret_env` that does not match, so tools
created earlier cannot read other variables. Add `secret_env=row.secret_env` to the creation audit detail.

**Verify**: `$PY -m pytest -q -p no:cacheprovider tests -k "n8n or automation"` → all pass (update tests that use
non-prefixed names).

### Step 4: Product members go through the People guards

In `products.py` `assign_members`, use the `Access` instance (`athena.access.set_user_projects(...)`; read
`access.py:213-227` for its signature and the acting-person argument) when `athena.access` is not None, and require
`permissions.allows(r, "people")` for the members part of the form: without it, leave members unchanged and show
the page's existing error style with "Only people who manage People change who works a product".

**Verify**: `$PY -m pytest -q -p no:cacheprovider tests -k "products or people or access"` → all pass.

### Step 5: Tests

Create `tests/test_privilege_boundaries.py` (pattern: `tests/test_roles_r8.py` for signing in as a Lead and an
Admin):

- `test_a_lead_cannot_add_a_command_mcp_server` (item route and raw route → 403; an Admin → saved)
- `test_a_lead_can_still_add_a_url_only_mcp_server`
- `test_a_lead_cannot_change_the_cli_path`
- `test_the_api_refuses_a_command_on_freescout_mcp_from_a_lead` (POST and PATCH → 422; no connector row created)
- `test_an_n8n_tool_reads_only_n8n_prefixed_variables` (create → refused; a pre-existing row with another name → run refused)
- `test_product_members_need_the_people_permission` (custom role with `products` but not `people`)

**Verify**: `$PY -m pytest -q -p no:cacheprovider tests/test_privilege_boundaries.py` → 6+ pass.

## Done criteria

- [ ] Full console suite passes; ruff clean
- [ ] The six new tests exist and pass
- [ ] `grep -n "Everything else here is open to Leads" src/athena/web/config_page.py` → no match (docstring updated)
- [ ] `plans/README.md` row updated

## STOP conditions

- `require_admin` turns out to refuse Leads on these routes already (then steps 1–2 are only tests; report it).
- Refusing the settings needs a change to `runtime.py` or `config.py` models.
- Production relies on an existing n8n tool with a non-`N8N_` variable (check with the operator: the production
  `n8n_tools` table was empty on 2026-11-20).

## Maintenance notes

Any new setting that names a binary, script or path to execute must be added to `RUNS_PROGRAMS`; any new connector
type that can start a process must be added to `FORBIDDEN_FROM_API`. Reviewers: confirm the 403/422 paths write no
partial state (override file, connector row).
