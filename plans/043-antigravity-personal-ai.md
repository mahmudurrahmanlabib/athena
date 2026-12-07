# Plan 043: Antigravity as a person's own AI

> **Executor instructions**: Read `plans/EXECUTOR.md` first. The spec is GitHub issue #75, its "Proposed behaviour"
> and "Done when" lists. Its "Open questions" decide whether anything is built. Plan branches do not edit
> `plans/README.md` (see PROGRESS.md).

## Status

- **Result**: STOPPED AT THE GATE. Nothing built; this plan records the findings, the options and a recommendation.
- **Priority**: P2 (part of the team uses Gemini; Claude Code and Codex already work)
- **Effort**: none spent on code. Option B below is S; option C is M.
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

## Files

`plans/043-antigravity-personal-ai.md` (this file), `plans/PROGRESS.md` (one row). No code, docs or tests changed.

## Deploy notes

None. For option A: set `GEMINI_API_KEY` in `.env` and add the choice in `athena.yaml`.
