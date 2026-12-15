# Plan 042: the claim check on a CLI agent or a person's own AI, with its own model and effort

> **Executor instructions**: Read `plans/EXECUTOR.md` first. The spec is GitHub issue #74 and its "Done when" list.
> Behind `features.draft_verification` (off), as plan 040. Plan branches do not edit `plans/README.md` (see PROGRESS.md).

## Status

- **Priority**: P2 (the check exists; this lets teams without an API model use it, and keeps it off the writer)
- **Effort**: M
- **Risk**: LOW-MEDIUM (flag off by default; with the new settings unset nothing changes. A CLI checker is a new way to
  run a CLI, with no tools; a person's AI is used only under its existing background rules)
- **Depends on**: 040 (draft verification), 026 (background drafts on the owner's own AI)
- **Category**: quality
- **Planned at**: commit `6764987`, 2026-12-07

## Why this matters

Production has no API model: its team AI is a CLI, and people bring their own Claude Code or Codex. Plan 040's
checker refused both, so the check could not run there. And a check by the model that wrote the draft is the model
agreeing with itself; the reviewer should at least know.

## Answers to the issue's open questions

1. **Which flags turn every tool and MCP server off, and set effort?** Checked against the installed CLIs' `--help`
   (Claude Code 2.1.337, codex-cli 0.166.0) and `codex features list`. Context7 was out of quota, so the vendors'
   web docs were not read; no flag was guessed.
   - `claude -p`: `--tools ""` (built-in tools off), `--strict-mcp-config` with no `--mcp-config` (no MCP server at
     all), `--setting-sources local` (no user or project settings or hooks), `--permission-mode dontAsk`,
     `--no-session-persistence`; effort with `--effort <low|medium|high|xhigh|max>`. There is no `--max-turns` flag.
   - `codex exec`: `--ignore-user-config` and no `-c mcp_servers.*` (no MCP server), `--sandbox read-only`,
     `--ephemeral`, the command tools off as before (`--disable shell_tool`, `unified_exec`, `view_image`), and the other
     tools that `codex features list` shows on by default off as well (`--disable apps`, `plugins`, `multi_agent`,
     `image_generation`, `browser_use`, `computer_use`). Web search is off unless `--search` is passed. Effort with
     `-c model_reasoning_effort="<level>"`.
   - Athena does not rely on flags alone: the first tool call it sees ends the run (`CheckerUsedTool`): a `tool_use`
     block from Claude Code, or any Codex item that is not `agent_message`, `reasoning` or `error`.
2. **Should a check on a person's own AI share the background drafts' daily cap?** It shares the limit, not the count.
   Checks are counted in their own counter (`background_checks`) against the same `background_daily_cap`, so checks
   never use up the drafts they check, and a person still sets one number. The account page shows both counts.

## What was built

- `providers/cli.py`: a `checker` mode on `CliProvider` (with `effort`). A checker run opens no run bridge and no MCP
  helper (`folders()`), passes the flags above, and raises `CheckerUsedTool` at the first tool call. Codex's prompt
  drops the "use only the athena MCP tools" line for it. Writers never set `checker` or `effort`, so their command
  lines are unchanged.
- `config.py` `VerificationConfig`: `checker` (`model` | `owner_ai`, default `model`), `effort` (unset),
  `not_the_writer` (false).
- `verification.py`:
  - `team()`: an API model as before, or the team's Claude Code or Codex when `verification.model` names it. The
    main model on a CLI is still refused when `verification.model` is unset, as on 6764987. `verification.effort` goes
    on an API model's copy (`effort`) or the CLI's command line.
  - `owner()`: the case owner (`Athena._owner_for`: assignee, else whoever took it on, else the suggested owner; only
    someone who works cases), their background block (`background_block(counter=CHECK_RUNS_NS)`: no AI, switched off,
    paused, over the limit), their preferred AI and `run_env` (their sign-in only). Their `check_model` and
    `check_effort` (effort falls back to `verification.effort`). The check is counted when it starts. Its `RunRequest`
    carries their env, and `CliProvider.own_run` still refuses a personal run without one.
  - `choose()`: the owner's AI; when it can't be used, the team checker if `verification.model` is set (recorded as
    `fallback`), else "not verified" with the reason. With `not_the_writer`, a checker whose key equals the writer's
    `AgentRun.model` (the case's last non-verify run before the draft) is refused the same way.
  - New reasons in words: `tool`, `same_model`, `no_owner`, `owner_has_no_ai`, `owner_switched_off`, `owner_paused`,
    `over_cap`, `owner_ai_unusable`.
  - Recorded: `AgentRun.model` is `provider · model[ · effort X]` for the team, `personal:<ai> · <model> · effort X ·
    for <user id>` for a person (so it stays out of the team budget), and `tool_calls` is the real count. The draft's
    `meta.verification` gains `agent`, `agent_model`, `effort`, `account`, `account_name`, `same_as_writer`, `fallback`
    when any of the new settings is in use; the audit gains `account`/`fallback`/`same_as_writer`. Never a token.
- Cards: the console card shows "Codex · gpt-5.5 · effort high · Sam Rivera's account", a "Same model" note and the
  fallback reason; the chat app's claim check shows the same; Slack/Mattermost/Telegram lines say when the writer
  checked itself.
- `profile.py`: `check_model` (a model name, never starting with a dash) and `check_effort` (one of the levels or
  empty). Account page (`/account/ai`, section "Claim checks on your AI", shown while the flag is on) and
  `POST /account/ai/check`, `POST /api/me/ai/check {model, effort}`, for the signed-in person only.
- Settings → Configuration: a "Claim check" section (`config_help.py`), with "A team model" / "Each owner's own AI".

## Files

`providers/cli.py`, `verification.py`, `config.py`, `config_help.py`, `config_layer.py` (named choices),
`ai_connections.py` (`CHECK_RUNS_NS`, `counter=`), `profile.py`, `web/personal_ai.py`, `web/templates/_ai_cards.html`,
`web/templates/_draft.html`, `webui/agentwebui/static/js/athena-kit.js`, `docs/FEATURES.md`, `docs/PROVIDERS.md`,
`tests/test_claim_check_cli.py` (new), `tests/fixtures/fake_checker_cli.py` (new), `tests/test_draft_verification.py`.

## Done criteria (issue #74)

All in `tests/test_claim_check_cli.py`, with fake `claude` and `codex` scripts:

1. Team Claude Code or Codex checks, no tool calls, no Athena tools:
   `test_the_teams_claude_code_checks_a_draft_with_no_tools_and_no_athena_mcp_server`,
   `test_the_teams_codex_checks_a_draft_with_no_tools_and_no_athena_mcp_server`.
2. Each owner's own AI, their sign-in, their cap, never another person's account:
   `test_a_check_runs_on_the_owners_codex_with_their_sign_in_and_never_another_persons`,
   `test_a_case_nobody_owns_is_never_checked_on_a_persons_ai`, `test_an_owner_with_no_ai_connected_gets_not_verified_in_words`,
   `test_the_daily_cap_stops_checks_on_the_owners_ai`.
3. Paused, switched off or over the cap → team checker or "not verified", never their account:
   `test_a_paused_switched_off_or_capped_owner_gets_not_verified_without_a_team_checker` (3 cases),
   `test_a_paused_or_capped_owner_gets_the_team_checker_when_one_is_set` (2 cases).
4. Model and effort on the command line: the two team tests, the owner test (the person's own), and
   `test_a_cli_checker_with_no_effort_set_passes_none`.
5. A tool call ends the check as "not verified": `test_a_tool_call_by_a_cli_checker_ends_the_check_as_not_verified`
   (Claude Code and Codex).
6. Writer and checker: `test_the_card_says_when_the_checker_is_the_model_that_wrote_the_draft`,
   `test_not_the_writer_refuses_a_check_by_the_model_that_wrote_the_draft`,
   `test_not_the_writer_sends_the_owners_own_writer_to_the_team_checker`.
7. Flag off and settings unset: `test_with_the_flag_off_no_cli_or_persons_ai_is_asked`,
   `test_the_main_model_on_a_cli_never_checks_unless_it_is_chosen`, `test_new_settings_unset_store_what_a_check_stored_before`.
8. A person's settings: `test_a_person_sets_their_own_check_model_and_effort_only`.

## Decisions and differences from the issue

- A CLI checker is used only when `verification.model` names it. With the setting unset and the main model on a CLI,
  the draft stays "not verified (unavailable)" as on 6764987, so turning on an existing flag never starts CLI runs.
  Plan 040's `test_a_checker_on_a_model_that_brings_tools_is_refused` became
  `test_a_main_model_that_brings_tools_is_never_the_checker_unless_chosen`.
- "The team checker if one is set" means `verification.model` is set. In `owner_ai` mode with it unset, the main
  model never stands in: the draft is "not verified" with the owner's reason.
- The checker/writer comparison uses `AgentRun.model` (the writer's run on the case before the draft). A writer on a
  person's own AI records `personal:<ai>`, so the owner's AI counts as the same model only when they chose no
  `check_model`. Different models on one CLI are not the same model.
- Same-writer notes and the "who checked" fields are stored only when one of the new settings is in use (`checker:
  owner_ai`, `effort`, `not_the_writer`, or a CLI checker), so a check on an API model with the settings unset stores
  exactly what it did before. The new account fields appear only while the flag is on.
- A failed sign-in during a check does not pause the person's background drafts; it is "not verified (the check
  failed)". Pausing stays with the draft runs, which say why on the person's card.
- A Codex item type Athena doesn't know (for example a plan update) ends the check. That is on purpose: the checker
  must answer, not act.
- Gemini's `reasoning_effort` was left out: Athena sends `reasoning_effort` on its OpenAI-compatible provider only to
  api.openai.com, and widening that would change the writer's requests with the flag off.
- `FEATURE_NEEDS["draft_verification"]` still says `team_ai` (display only, readiness.py); with `owner_ai` the check
  can run without one. Left as it is to keep the readiness page's meaning; worth a look when production turns it on.

## Deploy notes

Production: set `verification.model` to a team CLI model id, or `verification.checker: owner_ai` (people need Claude
Code or Codex connected and their switch on). Each check on a person's AI uses their plan and counts against their
daily limit. Turn `draft_verification` on only after that.
