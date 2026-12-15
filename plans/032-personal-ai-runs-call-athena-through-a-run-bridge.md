# Plan 032: A person's own Claude Code or Codex calls Athena's tools through its run, so confirmations work and the helper holds no secrets

> **Executor instructions**: Read `plans/EXECUTOR.md` first. Follow the steps in order and run each step's
> verification before the next. This plan changes how every chat on a person's own AI reaches Athena's tools; run
> the whole console suite after each step. If a STOP condition occurs, stop and report. When done, update this
> plan's row in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat e867427..HEAD -- src/athena/providers/cli.py src/athena/mcp_server.py src/athena/brain.py src/athena/runtime.py src/athena/tools.py src/athena/ai_connections.py src/athena/cli.py tests/test_providers.py tests/test_mcp.py tests/test_personal_ai_r4.py tests/test_freescout_people_r5.py tests/test_draft_on_demand.py`

## Status

- **Priority**: P1 (plans 030 and 031 need it; it also closes a way to act as another person)
- **Effort**: M–L
- **Risk**: MEDIUM (every personal-AI chat goes through the new path; covered by the existing provider tests)
- **Depends on**: 016 (merge after it; this plan replaces the config file that 016 step 2 trims)
- **Category**: security, direction
- **Planned at**: commit `e867427`, 2026-11-24

## Why this matters

In the chat app every chat runs on the person's own Claude Code or Codex (`src/athena/ai_connections.py:67`,
`CHAT_ORIGINS = ("acp",)`). Those CLIs reach Athena's tools by starting a helper, `athena mcp-serve`, which today:

1. **Cannot ask the person to confirm anything.** `CliProvider.supports_permission = False`
   (`src/athena/providers/cli.py:58`), so `brain.py:158` drops the chat's `permission` callback, and the helper calls
   `athena.toolbox.call` without one (`src/athena/mcp_server.py:48`). Every tool with `confirm=True` is refused with
   `_no_card` (`src/athena/tools.py:107-112`, `:207-222`). Today that already means each person's
   `my_freescout_close_conversation` can never run in the chat app. Plans 030 (send a Crisp reply as you) and 031
   (post in Slack as you) would be refused the same way.
2. **Holds the configuration and acts as whoever its environment names.** `mcp_launch`
   (`providers/cli.py:77-105`) writes the config (after plan 016 `Config.for_mcp_serve`: still the connector secrets
   the chat's tools use and the database URL) to a file, a private `.env` beside it (`ATHENA_SECRET_KEY`,
   `FREESCOUT_MCP_*`, `N8N_*`), and passes `ATHENA_OPERATOR`; `mcp_server.context_from_env()` trusts it, and `serve()` builds that person's FreeScout tools
   from it (`mcp_server.py:54-60`). Anything that can start `athena mcp-serve` with another operator id gets their
   tools. Plan 016 trims the file and the environment, but a helper that needs the server key to decrypt a person's
   FreeScout sign-in (`freescout_people.identity_headers`) cannot work without it, and plans 030 and 031 add more
   such credentials.

The fix: the process that runs the chat (it already has the person, the tools, the secrets and the `permission`
callback) opens a **run bridge**, a loopback socket with a random token for this run only. The helper becomes a thin
proxy: it holds the bridge address and token, nothing else, and forwards `list_tools` and `call_tool`. Tool calls
then run in the parent with the chat's `permission` callback, so confirmation cards appear in the chat app.

## Current state

- `src/athena/providers/cli.py`:
  - `:58` `supports_permission = False` on `CliProvider` (Claude Code and Codex subclasses).
  - `:77-105` `mcp_launch(req, secrets_dir)` → `(sys.executable, ["-m", "athena", "mcp-serve"], env)` with
    `ATHENA_CONFIG` (a 0600 file in a private temp dir, plus a 0600 `.env` from `helper_env()`; plan 016), `ATHENA_ORIGIN`, `ATHENA_ACTOR`, `ATHENA_CASE_ID`,
    `ATHENA_INCIDENT_ID`, `ATHENA_RUN_ID`, `ATHENA_OPERATOR`, `ATHENA_PRODUCT_ID`.
  - Claude Code (`:224-241`): the MCP config is JSON on the command line (`--mcp-config`), so anything in `env` is
    visible in the process list. Codex (`:320-339`): `-c mcp_servers.athena.command/args/env=...`.
- `src/athena/brain.py:158`: `permission=permission if provider.supports_permission else None`.
- `src/athena/mcp_server.py`: `context_from_env()` (`:20-30`), `build_server(athena, extra)` (`:32-51`),
  `serve(athena)` (`:54-68`, builds Athena from `ATHENA_CONFIG`, adds the person's FreeScout tools).
- `src/athena/tools.py:72-73` `Toolbox.call(name, tool_input, ctx, *, permission=None, extra=None)`;
  `:67-70` `definitions(extra)`.
- `src/athena/acp/server.py:345-350`: the chat app's `ask(...)` passes a `permission` callback that shows the card.
- `src/athena/runtime.py:731-767`: `Athena.ask` builds the person's extra tools and passes them as `extra_tools`
  (plan 030 moves this into `person_tools.chat_tools`).
- Tests: `tests/test_providers.py` (the fake CLI binaries in `tests/fixtures/fake_cli.py`, `test_mcp_serve_exposes_gated_tools`,
  and plan 016's tests at the end), `tests/test_personal_ai_r4.py` and `tests/test_draft_on_demand.py` (the fake
  personal CLI, `tests/fixtures/fake_personal_cli.py`), `tests/test_freescout_people_r5.py:198-222` (how a personal
  run is scripted with monkeypatches). `tests/test_mcp.py` covers Athena's MCP client (`McpHub`), not the helper;
  `tests/test_cli.py` covers the command line, not the fake CLIs.
- `src/athena/cli.py` `cmd_mcp_serve`: the `mcp-serve` entry.

## Scope

**In scope**: new `src/athena/run_bridge.py`; `src/athena/providers/cli.py`; `src/athena/mcp_server.py`;
`src/athena/cli.py` (`cmd_mcp_serve` picks the bridged helper); `src/athena/brain.py` (only if `RunRequest` must
carry `permission` and `extra_tools` to the provider; it already does); new `tests/test_run_bridge.py`; the existing
tests above (and `tests/test_models.py`, whose model menu reports `approvals_in_chat`) where they assert the old
environment or that CLI providers show no cards.

**Out of scope**: the remote MCP endpoint (`remote_mcp.py`, people's own claude.ai connector); `athena mcp-serve`
started by hand without a bridge (keep it working exactly as today); the chat app (`webui/`); the tools themselves.

## Steps

### Step 1 — `src/athena/run_bridge.py`

```python
class RunBridge:
    """One per process. A loopback TCP server (asyncio.start_server on 127.0.0.1, port 0) started on first use.
    Each open run gets a token (secrets.token_urlsafe(32)) mapped to its ToolContext, extra tools and permission
    callback. Protocol: one JSON object per line, at most 1 MiB.
      {"token", "op": "list"}                        -> {"tools": athena.toolbox.definitions(extra)}
      {"token", "op": "call", "name", "arguments"}   -> {"content", "is_error"}
      unknown or closed token                         -> {"error": "unknown run"} and the connection closes"""
    async def open(self, athena, ctx, extra, permission) -> tuple[str, int, str]: ...  # host, port, token
    def close(self, token: str) -> None: ...
```

`call` runs `athena.toolbox.call(name, arguments, ctx_copy, permission=permission, extra=extra)` with a fresh copy
of the run's `ToolContext` per call (as `mcp_server.call_tool` does today). The operator, origin, case and product
come only from the registered run, never from the request. Never log arguments or results.

**Verify**: `tests/test_run_bridge.py`: list and call with the right token; a wrong token and a closed run are
refused; two runs' tokens never see each other's extra tools; a `confirm=True` tool calls the registered
`permission` and runs only on `"allow"`.

### Step 2 — the helper becomes a proxy

In `mcp_server.py` add `serve_bridged()`: when `ATHENA_BRIDGE` (`host:port`) and `ATHENA_RUN_TOKEN_FILE` are set,
read the token from the file, then serve MCP over stdio with `list_tools` / `call_tool` forwarded to the bridge
(one TCP connection, line JSON). It must not import the config, open the database or build `Athena`. `serve()`
keeps its current behavior when `ATHENA_BRIDGE` is absent. The CLI entry for `mcp-serve` picks between them.

**Verify**: a test starts a bridge in-process, runs `serve_bridged`'s forwarding functions against it, and checks
list and call results; `tests/test_mcp.py` still passes.

### Step 3 — personal runs use the bridge

In `CliProvider`:
- `run` opens the bridge before starting the CLI: `athena_bridge.open(athena, req.ctx, req.extra_tools,
  req.permission)` (find how the provider reaches the Athena instance; if it cannot, pass what is needed through
  `RunRequest`) and closes it in `finally`.
- `mcp_launch` writes the token to `secrets_dir / "run-token"` (0600, `os.open(..., O_CREAT | O_EXCL | O_WRONLY,
  0o600)`) and returns env `{"ATHENA_BRIDGE": "127.0.0.1:<port>", "ATHENA_RUN_TOKEN_FILE": <path>}` only. No
  `ATHENA_CONFIG`, no `ATHENA_OPERATOR`, no other `ATHENA_*` context.
- `supports_permission = True`.
- Tool timeouts, so a person has time to press Allow: Codex `-c mcp_servers.athena.tool_timeout_sec=900`; Claude
  Code: `MCP_TOOL_TIMEOUT=900000` in the CLI's environment.
- Codex also gets `-c mcp_servers.athena.required=true` (plan 016's finding in `docs/build/CODEX-SANDBOX.md`:
  without it Codex 0.163 may start its first turn before the helper is ready, with no Athena tools).

`runtime.py`'s per-run extra tools (FreeScout today, `person_tools` after plan 030) now reach the CLI through the
bridge; `mcp_server.serve()` no longer builds them for bridged runs.

**Verify**: `$PY -m pytest -q -p no:cacheprovider tests/test_providers.py tests/test_personal_ai_r4.py tests/test_draft_on_demand.py tests/test_freescout_people_r5.py`
all pass, after updating assertions that checked the old environment (keep each test's intent). Add
`test_a_personal_run_gives_the_helper_only_the_bridge_and_a_token_file` and
`test_close_conversation_in_a_personal_chat_now_shows_the_card` (the FreeScout L3 tool reaches `permission`).

### Step 4 — plan 016's leftovers

Plan 016 added `Config.for_mcp_serve` and a private `.env` (`helper_env()`: `ATHENA_SECRET_KEY`, `FREESCOUT_MCP_*`,
`N8N_*`), both written by `mcp_launch`: remove both writes (the helper no longer reads a config or a key). Keep 016's
environment allowlist (`ai_connections.AGENT_ENV_KEEP`, used by `clean_env` / `apply_env`) unchanged: it lists the
*server's* variables a person's CLI keeps, so the new variables do not belong in it. `ATHENA_BRIDGE` and
`ATHENA_RUN_TOKEN_FILE` reach the helper through the MCP server's own `env` setting (Claude Code's `--mcp-config`,
Codex's `-c mcp_servers.athena.env`), and the provider sets `MCP_TOOL_TIMEOUT` itself in Claude Code's environment.
Keep 016's other protections (Codex commands and `view_image` off, the short CLI environment). Do not remove 016's
tests; adjust them to assert that no config file and no `.env` is written at all.

**Verify**: the full console suite: baseline plus new tests; `ruff` clean.

## Done criteria

- [ ] `tests/test_run_bridge.py` passes; the two new provider tests pass
- [ ] `grep -n "ATHENA_CONFIG\|ATHENA_OPERATOR" src/athena/providers/cli.py` → no match
- [ ] `grep -n "supports_permission = False" src/athena/providers/cli.py` → no match
- [ ] Full console suite: baseline plus new tests; chat app suite unchanged

## STOP conditions

- The installed Claude Code or Codex cannot take a longer MCP tool timeout (check `claude --help` / Codex's config
  docs in the installed package): stop and report; confirmations would time out.
- A personal run's provider cannot reach the parent's Athena instance or `permission` without changing more than
  `RunRequest`: stop and report the smallest change you would make.
- Any existing test can only pass by giving the helper the config file back.

## Deploy notes

After deploy: one Claude Code chat and one Codex chat in the chat app, each asking to close a test FreeScout
conversation: the Allow card must appear, and Deny must leave the conversation open. Restart Athena and check
`/healthz`.

## Maintenance notes

- The bridge is the only way a personal run reaches Athena. New per-person tools go in the parent's `extra_tools`;
  nothing should be added back to the helper.
- The token is a capability for one run as one person; it lives only in a 0600 file and in memory, and dies with the run.
