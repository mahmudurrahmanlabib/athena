# Plan 040: a second model checks a draft's claims before a reviewer sees it

> **Executor instructions**: Read `plans/EXECUTOR.md` first. The spec is GitHub issue #60 and its "Done when" list.
> Behind `features.draft_verification` (off). Plan branches do not edit `plans/README.md` (see PROGRESS.md).

## Status

- **Priority**: P2 (reviewers catch wrong claims today, but only if they look)
- **Effort**: M
- **Risk**: LOW (flag off by default; the check only adds to a draft, never holds one back, and stays out of the content hash)
- **Depends on**: 035 (the `{claim, source, link, checked}` evidence form and its views)
- **Category**: quality
- **Planned at**: commit `5d39911`, 2026-12-07

## Why this matters

One model investigates a ticket and writes the reply, so a claim it got wrong reaches the reviewer with nothing to
flag it. A reviewer in a hurry approves what reads well. A second model that only reads the reply and its evidence,
and lists what is and isn't backed up, points the reviewer at the sentences to check.

## What was built

Behind `features.draft_verification` (needs `team_ai`), in `src/athena/verification.py`:

- `Verifier` registers a `before_review` hook on the dispatcher. `Dispatcher.submit` runs it, for a draft that needs a
  person, before `notify_team`, the `on_review` hooks (auto-send) and the helpdesk draft. A failing hook is logged and
  never holds the draft back; the draft is re-read afterwards so the notice carries the result.
- Checked: customer answers (`ANSWER_KINDS`: reply, info_request, resolution, community_reply) without an action.
  That covers the brain's `draft_reply`/`draft_resolution` and an external agent's `submit_investigation`.
- The checker is `verification.model` (an id from `models:`, default the main model), run with no tools and one turn
  through `make_provider`. Claude Code and Codex are refused (they always bring Athena's tools), as "not verified".
  The Anthropic and OpenAI-compatible providers now leave out the `tools` key when a run has none.
- The prompt puts the reply, subject, numbered evidence (both forms), the writer's note and the customer's last five
  messages inside a tag named with a random word, as untrusted data. Inputs are bounded.
- The answer must be exactly `{"claims": [{claim, status, evidence, note}]}` (a ```json fence is allowed). Any other
  shape, key, status or evidence type means "not verified" (`malformed`). A claim marked supported that names no
  evidence item in range counts as unsupported. Claims are clipped to 300 characters, notes to 300; 20 are kept, the
  counts cover all.
- `asyncio.wait_for` with `verification.timeout_seconds` (default 60). Timeout, error, a non-`end_turn` stop, an
  unavailable model or cancellation store `status: not_verified` with a reason.
- Stored in `Draft.meta["verification"]` with the revision it is for, merged so other keys (`send_refused`,
  `investigation`, `helpdesk_draft`) stay. A revision with a stored or running check is never checked again.
- Any unsupported claim caps a pending draft's confidence at `verification.confidence_ceiling` (default 0.5), records
  `capped_from`, and adds a warning. Never rejected.
- Each check is an `AgentRun` (origin `verify`, model, tokens, stop reason, error) and is audited as
  `draft.verified` or `draft.not_verified`. The adoption numbers leave verify runs out.
- A person's edit (`Dispatcher.edit`) does not copy the old result: the new revision is marked
  `not_verified` / `edited` when the old one had been checked.

Shown on: the console card (`_draft.html`, `verification_view` filter), `/api/approvals` (`verification`, and the warning
in `warnings`), the chat app (`ClaimCheck` in `athena-kit.js`), the notice dict (`Dispatcher.describe`), and one line
on Slack/Mattermost (`chat_bot.card_text`, escaped and `private()`) and Telegram cards (`verification.card_line`).

Config: `verification: {model, timeout_seconds, confidence_ceiling}`; an unknown `model` id fails config validation.

## Files

`verification.py` (new), `config.py` (flag, needs, `VerificationConfig`, validation), `dispatch.py` (`before_review`,
`describe`, `edit`), `runtime.py`, `providers/anthropic.py`, `providers/openai_compat.py`, `adoption.py`, `web/app.py`,
`web/views_api.py`, `web/templates/_draft.html`, `connectors/chat_bot.py`, `connectors/telegram.py`,
`webui/agentwebui/static/js/athena-kit.js`, `docs/FEATURES.md`, `docs/PROVIDERS.md`, `tests/test_draft_verification.py`, `tests/test_readiness.py` (the new flag waits for the team's AI).

## Done criteria (issue #60)

All covered by `tests/test_draft_verification.py`, one group per bullet:

1. Summary on the draft and shown to the reviewer: `test_a_checked_reply_carries_a_summary_that_reaches_the_reviewer`,
   `test_the_console_card_and_the_chat_app_show_the_claims`, `test_a_chat_card_has_one_line_about_the_check`.
2. No evidence → unsupported, confidence capped: `test_a_claim_with_no_evidence_is_unsupported_and_caps_confidence`,
   `test_a_claim_marked_supported_without_an_evidence_number_counts_as_unsupported`,
   `test_the_ceiling_is_a_setting_and_a_lower_confidence_is_left_alone`, `test_all_supported_leaves_confidence_alone`,
   `test_the_check_keeps_other_meta_the_content_hash_and_approve_then_send`.
3. Error or timeout → delivered, "not verified": `test_a_checker_that_hangs_times_out_and_the_draft_still_reaches_reviewers`
   (a client that never answers, 0.05 s timeout), `test_a_checker_error_leaves_the_draft_not_verified`,
   `test_an_answer_that_isnt_exactly_the_asked_for_json_is_not_verified` (7 cases),
   `test_a_checker_that_tries_to_call_a_tool_is_not_verified`.
4. Model selectable: `test_the_checker_runs_on_the_model_named_in_config`, `test_unset_the_checker_uses_the_main_model`,
   `test_a_checker_model_that_isnt_one_of_the_models_fails_config`, `test_a_checker_on_a_model_that_brings_tools_is_refused`.
5. Flag off → no extra calls: `test_with_the_flag_off_nothing_is_checked_and_no_model_is_asked`,
   `test_only_customer_replies_are_checked`.
6. AgentRun recorded: `test_each_check_is_recorded_as_an_agent_run`,
   `test_the_brains_own_draft_is_checked_on_the_way_to_reviewers`, `test_a_check_is_left_out_of_the_adoption_run_counts`.

Also: once per revision, a new revision checked again, an edit marked not verified, a stale check not shown, the
untrusted material inside the data tag, escaping on the console card, and the bounds.

## Decisions and differences from the issue

- A person's edit is not re-checked; it is shown as "not verified (edited)". `Dispatcher.edit` is synchronous and an
  edit is the reviewer's own words; re-checking would add a model call and a wait to every save.
- Only drafts that go to a person are checked. A draft policy sends without one has no reviewer to read the result.
- Acknowledgments, surveys and follow-ups are templates and are not checked; "no reply needed" proposals send nothing.
- The checker must be an API provider. Claude Code and Codex always attach Athena's tools, which the issue rules out.
- The confidence cap applies only while the draft is pending; confidence is not in the content hash, so approvals bound
  to a revision and hash stay valid.
- Evidence surfaces: the console, `/api/approvals` and the chat app already render both forms (plan 035). The Slack,
  Mattermost and Telegram cards and `get_case` show no evidence at all, so they needed no change there; they get the
  one-line claim check only.
- Verify runs are left out of the adoption run counts (they would count every reply twice, and a timed-out check
  as failed AI work). `/api/usage` and the reports still include them.

## Deploy notes

Add a cheaper model under `models:` and set `verification.model` to it before turning the flag on; otherwise every
customer reply costs a second call on the main model. Each check adds up to `timeout_seconds` before reviewers are
notified of a draft.
