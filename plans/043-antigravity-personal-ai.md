# Plan 043: Antigravity as a person's own AI

> **Executor instructions**: Read `plans/EXECUTOR.md` first. The spec is GitHub issue #75, its "Proposed behaviour"
> and "Done when" lists. Its "Open questions" decide whether anything is built. Plan branches do not edit
> `plans/README.md` (see PROGRESS.md).

## Status

- **Result**: DONE. The gate passed on the second pass (see "Second update"), and the personal-only provider is built
  (see "Build"). The first pass stopped; its findings stay below for the record.
- **Priority**: P2 (part of the team uses Gemini; Claude Code and Codex already work)
- **Effort**: M (provider, sign-in, page, tests, docs).
- **Depends on**: personal AI (`ai_connections.py`, plans 016, 017, 032)
- **Category**: feature (provider)
- **Planned at**: commit `406cb09`, 2026-12-07

## Why this matters

People can connect their own Claude Code or Codex, and Athena runs their chats, drafts and (when allowed) background
work for their tickets on it. Part of the team uses Google Antigravity with Gemini models and wants the same. This is
the other direction from #64 (plan 041), where an Antigravity chat calls Athena.

## The open questions, answered first

Everything below was checked against `agy --help` and its subcommands' help (agy 1.5.25 on this machine) and Google's
public pages, read 2026-12-07. The Antigravity and Gemini config and tokens on this machine were not read or
changed, no sign-in was attempted, no turn was run, and the production server was not contacted.

### 1. Headless mode: mostly yes, with one gap

- **One turn, machine-readable.** `agy -p` ("Run a single prompt non-interactively and print the response") with
  `--output-format json` (one envelope: `conversation_id`, `status`, `response`, `error`, `num_turns`, `usage`) or
  `stream-json` (`init`, `step_update` with `tool_info`, `result`). `--input-format stream-json` reads the prompt from
  stdin. Errors go to stderr; a model or API error prints `AGY_ERROR` and exits non-zero.
  Source: [Headless mode](https://antigravity.google/docs/cli/headless/).
- **Model and effort per run.** `--model` (an unknown model fails with `ERROR`, no silent fallback) and
  `--effort low|medium|high|xhigh|max`. Source: `agy --help`.
- **Timeout.** `--print-timeout` (default `0s`, no limit). Source: `agy --help`, headless page.
- **Built-in tools off.** There is no switch that removes them. Instead there are deny rules for each kind:
  `command(*)`, `read_file(*)`, `write_file(*)`, `read_url(*)`, `execute_url(*)` (browser) and `download_url(*)`.
  "Deny > Ask > Allow" in every mode. In headless mode an action that needs approval is "soft-denied: the run continues,
  exits 0". Source: [Permissions](https://antigravity.google/docs/permissions/?tab=cli). So tools can be refused by
  policy, and a refused tool is visible as a `tool` step in `stream-json`. Athena's own check (refuse the run when a
  built-in tool appears, as `CodexProvider` does) would still be needed.
- **Exactly one MCP server, per run: not documented.** `agy mcp add` writes the person's saved MCP config. There is no
  documented per-run MCP flag. `--settings` takes "a JSON object of settings.json keys, inline or as a file path"
  for that session, but the docs don't say whether MCP servers are among those keys. The only per-run route documented
  is a separate home folder for each run. That is unverified without a live run.

### 2. Sign-in on a server: no isolated per-person sign-in for an Antigravity account

- **Personal accounts (Free, Pro, Ultra).** Running `agy` without a saved session offers "Google OAuth" or "Use a
  Google Cloud project". Over SSH the CLI prints a URL; the person opens it in their own browser and pastes back "a
  unique alphanumeric authorization code". There is no device-code flow and no `login` subcommand (`agy login --help`
  prints the top-level help). Source: [Authenticate](https://antigravity.google/docs/install/?tab=cli).
- **Where the sign-in lives.** In the OS keyring (Apple Keychain, Linux Secret Service over D-Bus, Windows Credential
  Manager), not in a file. On a headless Linux server the keyring must be running and unlocked ("If the background
  daemon is locked or headless, the CLI can't read credentials"; `export $(dbus-launch)`). Sources:
  [Authenticate](https://antigravity.google/docs/install/?tab=cli),
  [Troubleshooting](https://antigravity.google/docs/cli/troubleshooting/).
- **Per-person folder.** Google documents no variable like `CODEX_HOME` or `CLAUDE_CONFIG_DIR` that moves the sign-in.
  The environment variable names in the `agy` binary include none that names a credential folder. Keeping each
  person apart would mean one D-Bus session and one keyring daemon per person on the server, with Athena storing and
  restoring the keyring entry between runs. That is undocumented, fragile, and is exactly the token handling the terms
  forbid (below).
- **What does isolate cleanly: an API key or ADC.** With `"modelProvider": "gemini"` in
  `~/.gemini/antigravity-cli/settings.json` and `GEMINI_API_KEY` in the environment, the CLI sends requests "directly
  to the Gemini API" and keeps no stored session. `AGY_ADC_AUTH=true` uses Google Cloud Application Default
  Credentials. Both come from the environment, so each run can get its own. But then the person's Antigravity
  subscription is not used at all: it is a Gemini API key, billed per token.
- **Gemini CLI as a stand-in: no.** "Gemini CLI was replaced by Antigravity CLI on June 18th, 2026" for unpaid-tier
  and Google One users, and it "has not been optimized for Gemini 4 Neon". Source:
  [Gemini CLI terms and privacy](https://geminicli.com/docs/resources/tos-privacy/). Not installed on this machine.

### 3. Terms: running an unmodified `agy` headless is allowed; Athena holding the person's Google sign-in is not

From the [Google Antigravity Additional Terms](https://antigravity.google/terms) (no date on the page), section 6:

- Forbidden: "(a) using entitlements or credentials (such as OAuth tokens) ... directly within third-party software,
  tools, or services outside the official Antigravity runtime"; "(b) modifying or bypassing the Antigravity runtime ...
  repurposing the Antigravity harness to act as a raw model proxy for an external agent loop or inference backend";
  "(c) sharing, pooling, or reselling individual entitlements across multiple users".
- Permitted: "running the unmodified Antigravity harness through its supported interfaces", "calling it as a tool or
  subagent from another harness, using the Antigravity CLI in headless mode", and "wrapping it with a third-party user
  interface (e.g., via agent client protocol)".
- Section 4: the person is "solely responsible" for an agent's actions and for "exercising judgment and supervision
  when and if an AI Agent is used in production environments".
- Work accounts follow "the terms of use accepted or signed by your administrator".

What this means for #75:

- Athena calling `agy -p` as a subagent, with `agy` running its own loop and calling Athena's tools over MCP, fits the
  permitted wording. It is not a "raw model proxy": Athena doesn't drive the model turn by turn.
- The terms say nothing directly about a shared server running one person's subscription for them, unattended, on
  that person's tickets. That is **unclear**.
- Because the sign-in lives in a keyring, Athena would have to keep each person's OAuth token and hand it to the CLI
  on a shared server. That **plausibly** falls under 6(a), "credentials (such as OAuth tokens)" in third-party
  software. A shared server that several people's runs pass through is also close to 6(c). Enforcement is "suspension
  of your Antigravity access".
- The Gemini CLI page says the same for that CLI: "Directly accessing the services powering Gemini CLI" with
  "third-party software, tools, or services" "is a violation", for example "using OpenClaw with Gemini CLI OAuth".
- A Gemini API key falls under the Gemini API Terms (paid or unpaid), not under these, and is meant to be used from
  software.

## Gate

**Not passed.** (1) is workable apart from the per-run MCP config, which is unverified. (2) fails: an Antigravity
account sign-in cannot be kept in a per-person folder, only in the OS keyring. (3) plausibly forbids Athena storing and
using that sign-in. Per the brief, nothing was built.

## Options

| Option | What a person gets | Isolation | Terms | Work |
|---|---|---|---|---|
| A. Team Gemini key on the existing `openai` provider | Gemini models for everyone, as a `models.choices` entry (`provider: openai`, `base_url: https://generativelanguage.googleapis.com/v1beta/openai/`, `api_key_env: GEMINI_API_KEY`, `name: gemini-4-neon`) | n/a: one team key | Gemini API Terms | none (config only) |
| B. A person's own Gemini API key on the `openai` provider | Their chats (and background work, when allowed) on their own key, through Athena's own tool loop | key per person, encrypted, in `ai_connections.secret` | Gemini API Terms | S: a third `PERSONAL` entry whose run is an `OpenAIProvider` with the person's key; effort sent for this endpoint |
| C. A person's own Gemini API key through `agy -p` | Antigravity's agent loop and models, as in the issue, but billed to the API key, not their subscription | `GEMINI_API_KEY` and a per-run home folder for settings and MCP config | Gemini API Terms; `agy` itself is run unmodified, headless | M: new `AntigravityProvider` in `cli.py`; needs one live check of per-run settings and MCP first |
| D. A person's Antigravity subscription through `agy` (the issue as written) | what the issue asks | per-person keyring on the server, undocumented | plausibly forbidden, section 6(a) and (c) | not recommended |

Notes:

- A works today. `docs/PROVIDERS.md` notes `reasoning_effort` is "not sent" at endpoints other than api.openai.com.
  Gemini's compatible endpoint accepts it (`minimal`, `low`, `medium`, `high`, `xhigh` on Gemini 4 Neon and Hydrogen;
  [Gemini OpenAI compatibility](https://aistudio.google.com/docs/openai)). Sending it there is a small change that #74
  (model and effort selection) can own.
- B and C both bill a Gemini API key, not the Antigravity plan. C adds Antigravity's loop, `AGY_ERROR` handling and a
  second policy layer (deny rules) without giving the person anything A or B doesn't. It also depends on undocumented
  `--settings` behaviour.
- D becomes possible only if Google documents a file-based or relocatable credential store for `agy` and says a
  server may run a person's subscription on their behalf. Revisit then.

## Recommendation

1. Now: **A**. Add a Gemini choice to `models.choices` with a team key, so people who prefer Gemini can pick it in the
   chat app. Config only, no code. Let #74 send `reasoning_effort` to the Gemini endpoint.
2. If people want their own billing: **B**, as a follow-up issue. It reuses the personal-AI page, `run_env` rules,
   `background_ok` and the daily cap. The stored secret is a Gemini API key the person creates in AI Studio, not a
   Google sign-in.
3. Do not build **D**. Do not build **C** unless the team specifically wants Antigravity's own agent loop; if so, run
   one live check first: `agy -p --settings <file>` with an `mcpServers` entry and deny rules, under an empty `HOME`,
   with an API key.

## Update: the subscription is a must (owner, 2026-12-07)

The owner ruled that people must use their own Antigravity subscription through the official CLI, and that handing
work over like a subagent task is acceptable. Options A to C don't meet that. D can't run on Athena's server. So the
work moves to where the person is signed in.

**How T3 Code does it.** This was checked read-only, from the strings in the installed T3 Code (Nightly) bundle.
T3 Code has an `antigravity` provider. It starts the official `agy` over the Agent Client Protocol (registry id
`antigravity-acp`; it checks the server version `agy_acp_server_*` and supports `>=1.5.1 <2`). That happens on the
person's own computer. Its sign-in methods are `oauth-personal` ("Google account", the default), `oauth-business`,
`gemini-api-key` and `agent-platform`. The sign-in stays in the person's keyring, and T3 Code never reads it. That
matches what section 6 permits: "running the unmodified Antigravity harness through its supported interfaces",
"calling it as a tool or subagent from another harness, using the Antigravity CLI in headless mode", "wrapping it
with a third-party user interface (e.g., via agent client protocol)".

**The shape now in issue #75:**

- A small runner runs on the person's computer (`athena runner`). It is signed in to Athena with the same OAuth as
  `/mcp`, so it acts only as that person, and it connects out to Athena.
- The runner takes tasks and runs each one with the official `agy` under the person's own Google sign-in:
  - `agy -p` or `agy acp`
  - `stream-json` output, plus `--model`, `--effort` and `--print-timeout`
  - an empty work folder
  - only Athena's `/mcp` attached
  - deny rules for every built-in tool kind
  - the run is refused if a built-in tool appears
- Athena stores no Google credential. Disconnect revokes the runner's grant.
- Background work follows the existing rules (`background_ok`, daily cap, own tickets) and runs only while the runner
  is online. Otherwise the task expires.

**Does calling the official CLI cause a problem?** Not when the unmodified `agy` runs on the person's own machine,
signed in by them, for their own work. That is the permitted use above. The problems would come from:

1. copying or storing their Google token anywhere else, Athena's server included (6(a));
2. one person's entitlement doing work for others, for example a shared runner (6(c));
3. driving `agy` turn by turn as a bare model endpoint (6(b)); `agy` runs its own loop with Athena's tools, so this
   design doesn't do that.

Also left to the person and the Admin:

- Section 4 makes the person responsible for the agent's actions. Athena's approval gate still holds every
  customer-facing step.
- Sections 3 and 5 (see plan 041): Google records interactions and reviewers may see them. Whether ticket text may
  go there is the Admin's call.
- Business accounts follow their administrator's terms.

**Left open for the build** (in the issue): `--settings` with an MCP entry versus a temporary home folder versus
`agy acp`, checked once on a signed-in machine; and an always-on machine of the person's own for background work.

## Second update: personal only, run on Athena's server (owner, 2026-12-07)

The owner ruled:

- Antigravity is personal only, available only to the people who use it.
- Runs happen on Athena's server, because automated runs need it there.
- Sign-in may happen on the person's computer.
- T3 Code's Antigravity code is the reference.

The first-pass finding "the sign-in can only live in the OS keyring" was wrong for agy 1.5. T3 Code's source
(pingdotgg/t3code, `apps/server/src/provider/antigravityAuthSupport.ts`, `AntigravityDriver.ts`,
`acp/AntigravityAcpSupport.ts`, `docs/user/providers-antigravity.md`) shows how one sign-in per account works:

- **Environment**: `GEMINI_HOME=<profile>`, `AGY_ACP_FORCE_FILE_STORAGE=1` and, for a Google account,
  `SSH_CONNECTION`. Without that, "the 1.5 CLI ... keeps Google sign-ins in one OS keyring entry for every profile, unless
  it believes it runs over SSH". The sign-in is then the file `<GEMINI_HOME>/antigravity-acp/acp_token.json`.
- **Sign-in**: `agy acp --login` "prints a Google link and reads the code the Antigravity page shows". The browser part
  happens on the person's own computer.
- **Runs**: `agy acp` in the `default` session mode, where every action asks first. The client answers each
  `session/request_permission` and allows only its own MCP server's tools, and only when the call names that server.
- **MCP servers**: they come from `<GEMINI_HOME>/config/mcp_config.json`. agy loads them after the session starts, so
  T3 waits up to 5 s for `antigravity-acp/mcp/<server>/` before the first prompt.
- **Environment cleanup**: it strips `GEMINI_API_KEY`, `GOOGLE_*` credentials, `GEMINI_HOME` and `BROWSER` from the
  inherited environment and sets `AGY_CLI_DISABLE_AUTO_UPDATE=true`.

So the gate's three conditions now hold:

1. **Headless.** One ACP turn per run. Tools are denied per request by Athena, which is stronger than deny rules.
   Only Athena's MCP server is attached, through the person's `mcp_config.json`. Model and effort are set with
   session options.
2. **Sign-in.** It sits in a per-person folder like `CODEX_HOME`, and the flow is a link and a pasted code, like
   Codex's device sign-in.
3. **Terms.** Not forbidden. The official, unmodified agy is "called as a tool or subagent from another harness" over
   ACP (expressly permitted). The token is used only by agy, never read by Athena (6(a)), and one person's
   entitlement serves only that person (6(c)). Background use on a subscription is not addressed; it stays the
   Admin's decision, as for Claude and ChatGPT plans (PROVIDERS.md "Terms").

Issue #75 was rewritten to this design; its "Proposed behaviour" and "Done when" lists are the spec. Build outline:

- `src/athena/providers/antigravity.py`: a small ACP client over stdio (JSON-RPC: `initialize`, `session/new`,
  `session/set_*` for model and effort, `session/prompt`, `session/update` events to the listener,
  `session/request_permission` answered allow only for `athena` tools, otherwise deny plus a refused run), plus a
  timeout and cleanup.
- `ai_connections.py`, additively:
  - `PERSONAL` gains `antigravity`;
  - `run_env` gains its clean environment;
  - `connect_antigravity_start` / `_code` / `_cancel` for `agy acp --login`;
  - the test is `initialize` plus `session/new`;
  - disconnect removes the folder;
  - the Admin allow-list defaults to off for it.
- `config.py`: no team `antigravity` provider. Only `personal:antigravity` as a model id.
- Web: a third card in `_ai_cards.html`, routes in `web/personal_ai.py`, and the chat app's model list shows it
  only when the person connected it.
- Tests use a fake `agy` script that speaks ACP: the login link and code, an allowed `athena` tool, a denied shell
  request, a turn and the timeout.
- Docs: `docs/PROVIDERS.md`, `docs/FEATURES.md`.

Still open (in the issue): confirm the file sign-in and its refresh on Linux once with a test account; and one run per
person at a time versus a per-run `GEMINI_HOME` for concurrent chat and background runs.

## Build

What was built, against issue #75's "Done when":

- **Provider** (`src/athena/providers/antigravity.py`, `AntigravityProvider`): one `agy acp` process per run, one
  session in `default` mode (a session in another mode is set back, and one that can't be is refused with
  `WRONG_MODE` and a warning in the log), one prompt turn, an empty `athena-agy-*` work folder, the run's time limit and the
  person's cancel. The person's `config/mcp_config.json` lists only Athena's MCP server during the run and is
  emptied afterwards; `hooks.json` is deleted. `antigravity-cli/settings.json` is rewritten before every run with
  agy's own rules as a second lock: deny `command(*)`, `unsandboxed(*)`, `read_file(*)`, `write_file(*)`,
  `read_url(*)`, `execute_url(*)`, `download_url(*)`; ask `mcp(athena/*)`; allow nothing; `toolPermission:
  request-review`; `agentMode: ""`. `session/request_permission` is allowed, with `allow_once` only, for Athena's own
  tools (`Run mcp_athena_<tool>` with no `CommandLine`, or `MCP Tool <tool>` naming server `athena`); anything else,
  or no once-only option, is rejected and the run stops with one line (`COMMAND_REFUSED`), as Codex does. Any
  `tool_call` that isn't Athena's and isn't kind `think` also stops the run, asked or not (agy reads and writes its
  working folder without asking); the refused title is logged. No thinking level is passed: a personal provider is
  built from the team's model settings (`Brain._personal`), so the team's `model.effort` would leak in (a general
  effort setting is issue #74). It refuses any run that
  is not a person's own (`personal` and `req.env` required). Stale `athena-agy-*` folders are cleared on start.
- **Sign-in** (`ai_connections.py`): `start_google_login` runs `agy acp --login` in the person's GEMINI_HOME
  (`<data_dir>/ai/<user>/antigravity`, mode 700) and shows only a link that is Google's `/o/oauth2/auth` or
  `/o/oauth2/v2/auth` with Antigravity's
  callback; `finish_google_login` passes the pasted code (or the callback address with the same `state`) to agy once,
  and keeps nothing. Signed in means `acp_token.json` was written at or after the sign-in started (whatever agy's exit
  code; whichever comes first of that file and agy ending; an older file doesn't count); `cancel_google_login`, `google_login_status`. `run_env` sets `GEMINI_HOME`,
  `AGY_ACP_FORCE_FILE_STORAGE=1`, `SSH_CONNECTION`, `AGY_CLI_DISABLE_AUTO_UPDATE=true`, and the server's Google
  keys are scrubbed. Off by default (`OFF_BY_DEFAULT`); an Admin turns it on with the other personal AI. Test is one
  tiny turn with no tools; Disconnect removes the folder. Chats, Draft a reply and background drafts use the same
  `background_ok`, daily cap and pause as Claude Code and Codex.
- **Claim checker** (issue #74, after #77): with `verification.checker: owner_ai`, `Verifier.owner()` builds an
  `AntigravityProvider` with `checker` and `effort` set when the owner's preferred AI is Antigravity. Its turn uses
  `folders()` (no bridge), leaves `mcp_config.json` empty, writes rules that also deny `mcp(*)`, refuses every
  permission request and stops at any tool call but kind `think`, with `CheckerUsedTool` (reason `tool`). The model is
  the person's `check_model` and the thinking level `provider.effort`, through `Session.choose` (an effort agy
  doesn't offer is skipped, a model it doesn't offer fails the check). The lock, clean environment and
  `CHECK_RUNS_NS` limit apply as for a run. `CLI_PROVIDERS` names it; the team checker keeps `TEAM_CLI_PROVIDERS`
  (Claude Code and Codex), so `verification.model` can't. #74 gave no per-person model for ordinary runs, only for
  checks, so ordinary Antigravity runs still use agy's own model.
- **One run per person at a time**: an `fcntl` lock file in the person's folder, across processes (`athena serve`
  and each `athena acp`), because agy reads that one folder's `mcp_config.json`.
- **Page and API**: a third card on Connect your AI (Sign in with Google, the code field, Cancel), routes
  `/account/ai/antigravity/{login,code,cancel}` and `/api/me/ai/antigravity/{login,code,cancel}`; Setup's Connect AI
  step lists it as "Each person's own"; the chat app's model menu groups it as "Google account".
- **Tests**: `tests/test_antigravity.py` (34) with a fake ACP-speaking `agy` (`tests/fixtures/fake_agy.py`).
- **Docs**: `docs/PROVIDERS.md` (Antigravity section, API, troubleshooting), `docs/FEATURES.md` (one row).

Still open, needs a real Google test account (not done here: this machine is read-only for Antigravity):

- That `agy` 1.5 on Linux keeps and refreshes the sign-in in `acp_token.json` with these variables.
- The exact titles and kinds agy gives Athena's tool calls and its own tools. The rule is strict (anything not
  clearly Athena's is refused), so a mismatch shows as a refused run, never as an allowed command.
- The option values agy offers for model and thinking level on each plan.
- That agy reads its permission rules from `$GEMINI_HOME/antigravity-cli/settings.json` (the docs name
  `~/.gemini/antigravity-cli/settings.json`), that `agy acp` applies them (it may read only
  `antigravity-acp/settings.json`), and that `mcp(athena/*)` matches Athena's server as agy names it.
- That agy offers `allow_once` for MCP tool calls, and that its harmless bookkeeping calls are kind `think` (T3 Code's
  source lists no other bookkeeping titles, so none are allowed by title).
- That `agy acp --login` prints the `/o/oauth2/auth` or `/o/oauth2/v2/auth` link, and when it writes
  `acp_token.json`.
- That sessions report `modes` with a `default` mode and accept `session/set_mode`.
- That a real claim check comes back as the bare claims JSON in agent message chunks, and that agy reports its
  thinking as kind `think` tool calls (any other kind stops the check as "tried to use a tool").

## Files

- New: `src/athena/providers/antigravity.py`, `tests/test_antigravity.py`, `tests/fixtures/fake_agy.py`.
- Changed: `src/athena/ai_connections.py`, `src/athena/providers/__init__.py`, `src/athena/providers/cli.py`,
  `src/athena/web/personal_ai.py`, `src/athena/web/templates/_ai_cards.html`, `src/athena/web/setup_routes.py`,
  `src/athena/acp/server.py`, `webui/agentwebui/static/js/athena-pick.js`, `docs/PROVIDERS.md`, `docs/FEATURES.md`,
  this file, `plans/PROGRESS.md`.
- No migration, no feature flag: Antigravity is off until an Admin allows it in "Which AI people may connect
  themselves", the existing switch for personal AI.

## Deploy notes

Install `agy` on the server (or point `ATHENA_ANTIGRAVITY_CLI` at it) before an Admin turns Antigravity on. Nothing
changes until then.
