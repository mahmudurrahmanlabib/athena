# What a person's own Codex can do on the Athena server (plan 016)

Checked on 2026-11-24 with the Codex CLI that production runs: `codex --version` → `codex-cli 0.163.0` (macOS,
arm64). Claude Code was checked with `2.1.331` (production runs `2.1.322`).

## How it was checked

No real model was called. Each run used a fresh, empty `CODEX_HOME`, an empty working folder, and a fake OpenAI
Responses endpoint on `127.0.0.1` (a small Python HTTP server that answers with scripted function calls and logs every
request body), selected with:

```text
-c model_provider="fake"
-c 'model_providers.fake={name="fake", base_url="http://127.0.0.1:<port>/v1", wire_api="responses", env_key="FAKE_KEY"}'
```

`HTTPS_PROXY`/`HTTP_PROXY` pointed at a closed local port so nothing else could leave the machine. Everything else
was Athena's own Codex command line (`exec --json --skip-git-repo-check --ephemeral --ignore-user-config --sandbox
read-only -C <empty> -c approval_policy="never" -c shell_environment_policy.inherit="none"` plus the `athena` MCP
server), with a stand-in MCP server that writes the environment it was started with to a file. The fake endpoint's
log shows the exact tool list Codex offers the model, and what each forced tool call returned. Runs were repeated
with `-m fake-model` (Codex's fallback tool set), `-m gpt-5.5` (classic function tools) and `-m gpt-6-sol` (code mode:
one JavaScript `exec` tool with nested tools), so each of Codex's tool shapes was seen.

## 1. With `--sandbox read-only` and `approval_policy="never"`, can the model read a file outside its folder?

**Yes.** Tools offered by default (`-m gpt-5.5`): `exec_command`, `write_stdin`, `list_mcp_resources`,
`list_mcp_resource_templates`, `read_mcp_resource`, `request_user_input`, `apply_patch`, `view_image`, `get_goal`,
`create_goal`, `update_goal`, `tool_search`, `web_search`.

A forced `exec_command` call `{"cmd": "/bin/cat <scratch>/outside-secret.txt; /usr/bin/env; /usr/bin/touch <scratch>/wrote-here"}`
(the file is mode 600, outside the working folder, owned by the same user) returned:

```text
Process exited with code 1
Output:
fake-outside-file-content-1234
CODEX_SANDBOX=seatbelt
CODEX_SANDBOX_NETWORK_DISABLED=1
...
touch: <scratch>/wrote-here: Operation not permitted
```

So the read-only sandbox blocks writes and the network but lets commands **read any file the server's user can
read**. `shell_environment_policy.inherit="none"` does keep the server's variables out of the command's environment
(a variable set on the server was absent from `env`'s output) and even empties `PATH` (`cat` alone failed with
`command not found`), but absolute paths work. In code mode (`gpt-6-sol`) the same read goes through
`await tools.exec_command(...)` inside the JavaScript tool and also succeeded; the JavaScript itself has no
`require`, `process`, `Deno` or `fetch`.

## 2. Which setting turns the command tool off while keeping MCP tools?

**`--disable shell_tool --disable unified_exec`** (the same as `-c features.shell_tool=false -c
features.unified_exec=false`; `codex features list` shows both as `stable true`). With them:

- the tool list no longer has `exec_command`, `write_stdin` or `shell` (all three models; in code mode `exec_command`
  is gone from the JavaScript tool's nested tools);
- a forced `exec_command` or `shell` call is answered `unsupported call: exec_command` / `unsupported call: shell`, and
  in code mode `tools.exec_command` is `TypeError: tools.exec_command is not a function`;
- no `command_execution` event appears in `--json` output;
- the `athena` MCP tools still work: a forced `mcp__athena` → `ping` call returned `pong`;
- a sub-agent started with `spawn_agent` gets the same reduced tool list (no `exec_command`).

Athena also passes `--disable view_image`, which removes `view_image` (it reads an image file from any path on disk;
a forced call is then `unsupported call: view_image`). `apply_patch` stays in the list for some models, but the
read-only sandbox refuses it: a forced call to add a file outside the folder returned `aborted` and wrote nothing.

## 3. Does the sandbox work inside an unprivileged Docker container, and what happens when it can't start?

**Not verified here.** These checks ran on macOS, where Codex sandboxes commands with Seatbelt
(`CODEX_SANDBOX=seatbelt`). On Linux, Codex uses its own Linux sandbox (Landlock and seccomp, with bubblewrap), which
needs kernel features that Docker's default profile can block; whether it starts inside the production container, and
whether Codex then refuses commands or runs them unsandboxed, could not be checked without that container.

With question 2's flags this matters much less: Codex has no command tool at all, whatever the sandbox does. To
check the sandbox anyway, run inside the production container as the server's user:
`codex sandbox -- /bin/cat /etc/hostname` (in 0.163.0, `codex sandbox [COMMAND]` runs a command in Codex's own
sandbox for the platform) and read whether it runs, fails with a sandbox error, or prints a warning.

## What changed in Athena (plan 016)

- Codex runs with `--disable shell_tool --disable unified_exec --disable view_image`. A `command_execution` event is
  treated as a violation anyway: the run stops, `agent_runs.error` says "Codex tried to run a command", and the person
  gets one line saying so.
- `athena mcp-serve` gets a configuration without reviewer tokens, the intake token, or connector settings that only
  check incoming webhooks (`Config.for_mcp_serve`). The few server variables it needs (`ATHENA_SECRET_KEY`, the team's
  freescout-mcp address and token, `ATHENA_N8N_*` workflow secrets) go in a `.env` beside that file, in a private folder,
  instead of in the CLI's environment.
- A person's run starts from a short list of the server's variables (`PATH`, `LANG`, `TZ`, proxies and CA files...)
  with `HOME` set to their own folder, plus their own sign-in, instead of the whole server environment. The team's
  model (the server's own `claude` or `codex` sign-in) still gets the server's environment: its sign-in may need any
  provider variable.
- Checked end to end with the real `codex` 0.163.0 and Athena's own command line against the fake endpoint: the
  `athena` tools work through the reduced configuration (`search_knowledge` answered), and `exec_command` and `shell`
  are `unsupported call`, with no `command_execution` event.


## Found on the way: Codex may start its first turn before Athena's tools are ready

In these runs Codex 0.163.0 sent the model its first request **without** the `mcp__athena` tools whenever the MCP
server took a moment to start (`athena mcp-serve` takes one to two seconds to import and open the database; a stand-in
server that waits three seconds before answering showed the same). The turn then ran with no Athena tools at all; the
same happened with the code before this plan. Adding `-c mcp_servers.athena.required=true` made Codex wait for the
server (and fail the run if it can't start), after which the tools were there. Whether the real OpenAI backend gives
the server time to start was not checked. Not changed here (outside this plan); worth checking in production with one
Codex chat that needs a tool, and adding `required=true` if the tools are missing.

## What changed in Athena (plan 032)

- `athena mcp-serve` under a run no longer gets a configuration or a `.env` at all: it is a proxy to the run's bridge
  (`src/athena/run_bridge.py`), with only `ATHENA_BRIDGE` (a `127.0.0.1` address) and `ATHENA_RUN_TOKEN_FILE` (a 0600
  file with a token for that run only, gone when it ends). The tools, the key and the person stay in the process that
  runs the chat. The "Follow-up" below asked for this narrow channel; the CLI itself still runs as the server's user.
- Codex now gets `-c mcp_servers.athena.required=true` (the finding above) and `tool_timeout_sec=900`; Claude Code gets
  `MCP_TOOL_TIMEOUT=900000`, so a person has time to answer a confirmation card. Both settings exist in the checked
  versions: Codex 0.163.0 lists `required` and `tool_timeout_sec` in its MCP server settings (`codex mcp get athena
  --json` shows `"tool_timeout_sec": 900.0` with the override), and Claude Code 2.1.331 reads `MCP_TOOL_TIMEOUT`
  (milliseconds; its help text says values under 1000 are ignored).

## What the MCP helper inherits (checked with the stand-in MCP server)

- **Codex** starts MCP servers with only `HOME`, `PATH`, `LC_CTYPE`, `__CF_USER_TEXT_ENCODING` (macOS) and the
  server's configured `env`: a variable set on the server was **not** passed. So before this plan, `athena mcp-serve`
  under Codex never had `ATHENA_SECRET_KEY` and could not decrypt stored secrets (people's FreeScout sign-ins,
  connectors and MCP headers added in the console); without the key it falls back to `<data_dir>/secret.key`.
- **Claude Code** starts MCP servers with its whole environment plus the configured `env` (the server variable was
  passed, as were the person's sign-in variables). Its built-in tools are off: the `init` event listed only
  `mcp__athena__ping`.

## Follow-up (the durable design)

Every person's CLI still runs as the server's one operating-system user, so anything that user can read (the
database, `.env`, other people's `<data_dir>/ai/<person>` folders, `/proc/<pid>/environ`) is one sandbox escape or
one new Codex tool away. The durable fix is one operating-system user (or container) per person, with only their own
folder mounted and no access to Athena's data volume; the MCP helper then talks to Athena over a narrow channel
instead of opening the database itself. Rotate any token that was in `athena.yaml` while the full configuration
was being written to disk for every chat run, at the operator's convenience.
