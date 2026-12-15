# Plan 039: a technical level per customer, and replies written to match

> **Executor instructions**: Read `plans/EXECUTOR.md` first. The spec is GitHub issue #61 and its "Done when" list.
> Everything new is behind `features.customer_technical_level` (off). Plan branches do not edit `plans/README.md`
> (see PROGRESS.md).

## Status

- **Priority**: P2 (reply quality)
- **Effort**: S
- **Risk**: LOW (off by default; only a person changes the level; nothing is sent differently without a person's approval)
- **Depends on**: 023 (`FEATURE_NEEDS`)
- **Category**: reply quality
- **Planned at**: commit `5d39911`, 2026-12-07

## Why this matters

Some customers are developers, others are site owners who need plain steps. Athena wrote one register for everyone;
the customer-care hat only said "adjust your tone to the customer's history". The team wants a level a person sets,
which shapes wording, steps and jargon.

## What was built

Behind `features.customer_technical_level` (no needs; no migration: `customer.meta` holds it):

- `customer.meta["technical_level"]`: `beginner`, `intermediate` or `expert`. Set or cleared by a person on the case
  page (under the customer) or through `POST /api/customers/{id}/technical-level` (`{level}`, `null` clears).
  `GET` returns the level and any pending suggestion.
- Who: `work_cases` (Admin, Lead, Engineer by default) for a customer with a case in the person's scope, the same rule
  as marking a customer VIP. A Viewer reads it but cannot set, clear, confirm or dismiss (the console's read-only guard
  refuses first; the route checks `work_cases` too).
- The model's tool `suggest_technical_level` (L1, `case_id`, `level` enum, `reason`) writes only
  `customer.meta["technical_level_suggestion"]` (level, reason cut to one line of 200 characters, case, who, when).
  A person confirms (`POST .../confirm`, with the level they saw; 409 if it changed) or dismisses (`POST .../dismiss`).
  Setting the level by hand settles a waiting suggestion.
- `case_snapshot` shows `customer.meta.technical_level` only while the flag is on and only when it is one of the three
  values; the suggestion is never in the snapshot, so the model's own free text does not come back to it.
- `skills/customer-technical-level.md` (one rule per level, plus "not set") is appended to the customer-care hat in
  `brain.load_system_prompt` while the flag is on. The file does not match `hat-*.md`, so with the flag off the prompt
  is byte for byte what it was.
- Audits: `customer.technical_level_set`, `_cleared`, `_suggested`, `_confirmed`, `_dismissed`.

## Files

`technical_level.py` (new), `web/technical_level.py` (new), `web/app.py` (install + case page context),
`web/templates/case.html`, `tools.py` (snapshot + tool list), `brain.py`, `skills/customer-technical-level.md` (new),
`config.py` (flag + needs), `docs/FEATURES.md`, `tests/test_customer_technical_level.py` (new),
`tests/test_privilege_boundaries.py`.

## Done criteria (issue #61)

1. A person can set and clear the level: `test_a_person_sets_and_clears_the_level_through_the_api`,
   `test_a_person_sets_and_clears_the_level_on_the_case_page`.
2. Snapshot and skill: `test_the_case_snapshot_shows_the_confirmed_level`,
   `test_the_customer_care_hat_has_a_rule_for_each_level`.
3. A suggestion waits for a person: `test_a_suggestion_is_not_applied_until_a_person_confirms_it`,
   `test_a_dismissed_suggestion_changes_nothing`, `test_the_model_cannot_set_the_level_itself`.
4. Flag off: `test_off_without_its_flag`.
- Viewer boundary: `tests/test_privilege_boundaries.py::test_a_viewer_cannot_set_clear_confirm_or_dismiss_a_technical_level`.

## Decisions and differences from the issue

- Endpoints are `/api/customers/{id}/technical-level` (new prefix) rather than under `/api/flags`, because the VIP
  router is gated by `risk_flags` and this feature must work without it.
- The case page form posts to `/ui/cases/{case_id}/technical-level` (the customer comes from the case), like the SLA
  buttons.
- The rules live in their own skill file appended to the customer-care hat, so "flag off: skill text unchanged" holds
  exactly. The hat's existing tone line is left as it is.
- A saved level stays in `customer.meta` when the flag is turned off; it is only hidden from the snapshot.
- The tool and the prompt are built at start, so turning the flag on or off takes a restart (as `set_feature` says).

## Deploy notes

None. Turn on with `features: {customer_technical_level: true}` and restart.
