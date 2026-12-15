# Plan 016: A person's own Codex or Claude run cannot read the server's secrets

> **Executor instructions**: Read `plans/EXECUTOR.md` first. This plan starts with an investigation; write its
> result into the file named in step 1 before changing code. If a STOP condition occurs, stop and report. When
> done, update this plan's row in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat e867427..HEAD -- src/athena/providers/cli.py src/athena/mcp_server.py src/athena/ai_connections.py`

## Status

- **Priority**: P1
- **Effort**: M
- **Risk**: MED (changes how the command-line AIs are started; a wrong flag breaks every personal chat)
- **Depends on**: none
- **Category**: security
- **Planned at**: commit `e867427`, 2026-11-20

## Why this matters

Each person chats with Athena through their own Claude Code or Codex, started by the server as a subprocess under
the server's single operating-system user. For each run Athena writes its **entire interpolated configuration**
(connector tokens, reviewer tokens, the database path) to a temporary file so the helper process
`athena mcp-serve` can read it. Claude Code is started with its built-in tools turned off. Codex is started with a
read-only sandbox, which by design still lets the model run shell commands that **read** files, and the only thing
telling it not to is a sentence in the prompt. A person (or text injected through a ticket) could have Codex read
that temporary configuration file, other people's sign-in folders, or the database. This plan removes the secrets
from the helper's configuration and stops Codex from running commands at all.

## Current state

```python
# src/athena/providers/cli.py:56-64  mcp_launch()
cfg_path = secrets_dir / "athena-config.json"
cfg_path.write_text(self.config.model_copy(update={"database_url": self.config.db_url}).model_dump_json())
os.chmod(cfg_path, 0o600)
env = {"ATHENA_CONFIG": str(cfg_path), "ATHENA_ORIGIN": req.ctx.origin, "ATHENA_ACTOR": f"athena ({self.name})"}
... ATHENA_CASE_ID, ATHENA_INCIDENT_ID, ATHENA_RUN_ID, ATHENA_OPERATOR, ATHENA_PRODUCT_ID ...
return sys.executable, ["-m", "athena", "mcp-serve"], env
```

```python
# cli.py:276-296  the Codex invocation
argv = [self.executable() or self.binary, "exec", "--json", "--skip-git-repo-check", "--ephemeral", "--ignore-user-config",
        "--sandbox", "read-only", "-C", str(work), "-o", str(last),
        "-c", 'approval_policy="never"',
        "-c", 'shell_environment_policy.inherit="none"',
        "-c", f"mcp_servers.{MCP_SERVER_NAME}.command=...", ... ".args=...", ... ".env=...",
        "-c", f'mcp_servers.{MCP_SERVER_NAME}.default_tools_approval_mode="approve"']
prompt = (... "Use only the `athena` MCP tools to act. Do not run shell commands.\n\n" + self.prompt(req))
```

- `cli.py:202-204`: Claude Code is started with `--tools ""` and a strict MCP config (its built-in tools are off).
- `cli.py:321-322`: the event handler already expects Codex shell-command events.
- `src/athena/ai_connections.py:181-203`: each person's sign-in lives in a private folder
  (`<data dir>/ai/<person>/<provider>`, mode 700) owned by the same operating-system user as everyone else's;
  `clean_env` / `apply_env` build the run's environment.
- `src/athena/mcp_server.py:56-64`: `athena mcp-serve` builds a full `Athena` from `ATHENA_CONFIG` and serves its
  tools; every tool call re-checks the person's scope and level through `Toolbox.call`.
- Production versions: `codex-cli 0.163.0`, Claude Code `2.1.322`, inside a Docker container with no extra
  security options. Whether Codex's Linux sandbox is active inside that container is **unknown**.
- Tests: `tests/test_providers.py::test_cli_provider_uses_athena_tools_over_mcp[...]` and
  `::test_mcp_serve_exposes_gated_tools` run fake CLIs and are the pattern.

## Scope

**In scope**: `src/athena/providers/cli.py`, `src/athena/mcp_server.py`, `src/athena/config.py` (one helper that
produces the reduced configuration), `src/athena/ai_connections.py` (`clean_env` and `apply_env` only, lines 190-203), `docs/build/CODEX-SANDBOX.md` (create: the investigation's result),
`tests/test_providers.py`.

**Out of scope**: the sign-in flows in `src/athena/ai_connections.py`, the chat app, running each CLI under a separate
operating-system user or container (recorded as the follow-up).

## Steps

### Step 1: Find out what Codex can do here (no code changes)

Using the installed Codex (`codex --version`; if it is not installed locally, read its documentation with
`codex exec --help` output pasted by the operator, or its published docs, and say which you used), answer in
`docs/build/CODEX-SANDBOX.md`, each with the exact evidence (command output or documentation quote):

1. In `--sandbox read-only` with `approval_policy="never"`, can the model run a shell command that reads a file
   outside the working folder?
2. Which configuration key or flag turns the shell/command tool off entirely while keeping MCP tools? (Candidates
   to check in the version's docs: a `tools`/`features` setting, `--disable` flags, a sandbox mode with no
   command execution.)
3. Does the sandbox work inside an unprivileged Docker container, and what happens when it cannot start: does
   Codex refuse to run commands (safe) or run them unsandboxed?

If no way exists to turn commands off (question 2), that is a STOP condition for step 3 only; steps 2 and 4 still
apply.

### Step 2: The helper gets a configuration with no secrets it does not need

Add `Config.for_mcp_serve(self) -> dict` in `config.py`: the configuration as JSON-ready data with the database
URL made absolute and with these removed or blanked: every reviewer's `token`, `web` secrets, model provider API
keys (`mcp-serve` never calls a model), and any connector setting whose name matches the secret pattern in
`src/athena/connector_store.py:31` (`_SECRET_KEY`) **unless** that connector provides tools the chat needs. Read
`mcp_server.py` and `Athena.__init__` to list what `mcp-serve` really needs to start; keep only that. Use it in
`mcp_launch` instead of `model_dump_json()`. Write the file with `os.open(..., O_WRONLY | O_CREAT | O_EXCL, 0o600)`
so it is never briefly readable with default permissions, and delete it as soon as the subprocess has started and
read it if `mcp-serve` reads it only once at startup (check; otherwise keep the existing cleanup).

**Verify**: new test `test_the_helper_config_carries_no_reviewer_tokens_or_model_keys` (build a config with fake
secrets, call `mcp_launch`, read the file, assert none of the fake values appear); existing provider tests pass.

### Step 3: Codex cannot run commands

Apply the answer from step 1 question 2 in the Codex `argv`. Remove the "Do not run shell commands" sentence only
if the tool is truly off; otherwise keep it. In the event handler (`cli.py:321-322`), treat any shell-command
event as a violation: stop the run, record `agent_runs.error = "codex tried to run a command"`, and return a
one-line message to the person.

**Verify**: new test with the fake Codex emitting a command event → the run stops with that error and no tool
result is recorded.

### Step 4: The run's environment carries nothing extra

In the function that builds the subprocess environment (`cli.py` + `ai_connections.clean_env`), start from an
allowlist (`PATH`, `HOME` set to the person's private folder, `LANG`, the provider's own sign-in variables, and
the `ATHENA_*` variables from `mcp_launch`) instead of copying the server's environment. Assert in a test that
`ATHENA_SECRET_KEY`, connector tokens and other people's variables are absent for both providers.

**Verify**: new test `test_a_personal_run_does_not_inherit_the_servers_environment`.

## Done criteria

- [ ] `docs/build/CODEX-SANDBOX.md` answers the three questions with evidence
- [ ] The three or four new tests pass; `tests/test_providers.py` passes; full console suite passes; ruff clean
- [ ] `grep -n "model_dump_json()" src/athena/providers/cli.py` → no match in `mcp_launch`
- [ ] `plans/README.md` row updated

## STOP conditions

- Step 1 shows commands cannot be turned off for this Codex version: do steps 2 and 4, leave step 3 undone, mark
  the plan `BLOCKED: Codex cannot disable commands; recommend disabling Codex in Settings until isolated` and
  report. Do not ship a prompt-only restriction as if it were a fix.
- `mcp-serve` needs a secret you were about to remove for a tool the chat really uses.

## Deploy notes

Until step 3 is confirmed on the production image, an Admin can turn Codex off for everyone in
Settings → Background ("which personal AIs are allowed": `ai_connections.set_allowed`). After deploy, have one
person send one Codex chat message and one Claude chat message to confirm both still work.

## Maintenance notes

The durable design is one operating-system user (or container) per person with only their own folder mounted.
Record that as the follow-up in the investigation file. Any tokens that existed while the full configuration was
being written to disk should be rotated at the operator's convenience.
