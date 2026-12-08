# Plan 044: background drafts investigate, read-only code tools, MCP servers by run

> **Executor instructions**: Read `plans/EXECUTOR.md` first. The spec is GitHub issue #59. Plan branches do not edit
> `plans/README.md` (see PROGRESS.md).

## Status

- **Result**: DONE (branch `feature/59-background-investigation-tools`, from `r11/integration` at `f38e009`).
- **Priority**: P1 (background drafts on owners' own AI made about two tool calls and never used connected tools)
- **Effort**: M
- **Depends on**: personal AI (plans 016, 017, 032), the run bridge (issue 50), MCP servers in the console
- **Category**: feature (tools) and fix (draft prompt)

## Part 0: why background drafts didn't investigate

Checked before anything was built:

- **The tools were offered.** MCP servers' tools are registered in the one toolbox (`McpHub` → `Toolbox.register`).
  A run on an owner's Claude Code gets Athena's tools through `athena mcp-serve` and the run bridge, whose `list`
  answered with every tool. L1 tools run without a card, and Engineers have `chat_tools` by default, so nothing was
  refused either.
- **The task told the run not to bother.** `Athena.draft_for` gave a fixed recipe: search the knowledge, then
  `draft_reply` (or `info_request`). It never said to investigate or which tools there were, and runs did exactly
  what it said: about two tool calls each.
- **Not checked without a real run:** whether Claude Code keeps every bridged name (`mcp__athena__` + up to 64
  characters, so up to 77), and whether it defers MCP tools behind tool search while built-in tools are off. The
  `system/init` event is now logged (count of tools offered, Athena's, from MCP servers, the athena server's status),
  so one production run answers both.

## Build

1. **The draft task** (`runtime.draft_steps`): investigate first; the read-only tools the run has beyond the case and
   the knowledge, by source (each MCP server or connector with an L0-L1 tool offered to the run, and the product's
   code); use the ones that bear on the ticket to check facts; then one `draft_reply` with the results as evidence, or
   an `info_request` that says what was checked. Used by a draft someone asks for and by background drafts.
2. **MCP servers by run** (`McpServerConfig.origins`, `Tool.origins`): `proactive`, `draft`, `web`, `acp`, `cli`,
   `mcp`, `voice`; `chat` = web + acp + cli. `Toolbox.definitions(extra, origin)` leaves out a tool the run isn't
   offered, and `Toolbox.call` refuses it as unknown. `execute_approved` is unchanged: an approved action still runs.
   Every caller passes its run's origin (run bridge, mcp-serve, both API providers). Console-added servers get an
   "Offered to" fieldset on their Edit form (`mcp_store.set_tools(origins=)`, audited).
3. **Code tools** behind `features.code_search` (`code_tools.py`): `code_search` and `read_file`, L0, source `code`.
   - Checkouts only from `code.checkouts` in athena.yaml. `code` is `YAML_ONLY`: `merge_config` ignores it in the
     override, `ConfigLayer.write` refuses it, the settings page doesn't list it.
   - Paths: no NUL, no absolute or drive paths, no `..`; the asked path and the resolved path are both checked against
     deny/allow, and the resolved path must be inside the resolved root. Hidden parts are never read.
   - `code.deny` defaults cover env files, keys, certificates, SSH keys, package-manager credentials, database files,
     `node_modules` and `vendor`; a checkout's `deny` adds, its `allow` narrows.
   - Limits: file size, binary sniff, lines per read, matches, output characters, search time.
   - Scope: `tool_scope` (a person's run sees their products' checkouts; Athena's own work sees all). Default product:
     the case's (when in scope), else the chat's, else all visible.
   - `rg` when present (`--no-config --no-follow --null`, deny globs, minimal env, killed at the deadline), every hit
     re-checked with the same rules; else `os.walk(followlinks=False)` with the same rules.
   - Results go through `Toolbox.run`, so redaction applies.
4. **Logging** (`ClaudeCodeProvider.note_init`): one info line per Claude Code run start.

## Not done, on purpose

- No console editing of checkouts, and no git pull: the operator keeps the folders current.
- The code tools are registered at start: a restart is needed after turning the flag on or changing `code`.
- `rg` also skips what `.gitignore` ignores; the Python fallback doesn't. Both skip hidden files.
- Redaction may blank lines such as `token = ...` in code. That is the same redaction every tool result gets.
- Codex and Antigravity runs don't log their tool list: their start events don't carry one.

## Tests

`tests/test_code_tools.py` (35): the flag off, L0 only, search with and without `rg`, denied files absent from search,
numbered reads, redaction, refused paths (secrets, vendored, absolute, `..`, drive), links out (file and folder) and in,
allow lists, size and binary limits, caps, bad searches, a case's product, scope for an Engineer, missing checkouts,
YAML-only, the `chat` alias, a chat-only server hidden from background work, the draft task naming tools, a background
draft on an owner's own AI that is told to investigate and searches code, the console's "Offered to", the init log.
