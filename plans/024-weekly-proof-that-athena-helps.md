# Plan 024: A weekly message to the owner that shows whether Athena helps

> **Executor instructions**: Read `plans/EXECUTOR.md` first. Follow this plan step by step and run each
> verification. If a STOP condition occurs, stop and report. When done, update this plan's row in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat e867427..HEAD -- src/athena/reports.py src/athena/reply_stats.py src/athena/web/app.py`

## Status

- **Priority**: P3
- **Effort**: M
- **Risk**: LOW (read-only numbers and one weekly message)
- **Depends on**: 012 (private messages and the notice outbox), 017 and 018 (so there is something to count)
- **Category**: direction
- **Planned at**: commit `e867427`, 2026-11-20

## Why this matters

After a week on production nobody can say whether Athena is worth running: how many drafts it wrote, how many were
approved unchanged, whether replies with a draft were faster than replies without one. The company's baseline
before Athena is known (30 days in FreeScout: 3,624 conversations, median first response 12.3 hours, 22.9 % under
30 minutes, median close 13.4 hours) but exists only in a document. The product requirements name success
measures (time to first draft, share of grounded drafts) that no code computes. This plan adds an "adoption" block
to the metrics and a short weekly message to the owner.

## Current state

- `src/athena/reports.py:19-71` `metrics(athena, days=7, *, scope=None) -> dict` returns case counts and related
  totals for a period, scoped to what a person may see. It has no split by "had an Athena draft" and no adoption
  counts. It is served at `/api/metrics` (find the route with `grep -n '"/api/metrics"' src/athena/web/*.py`).
- `src/athena/reply_stats.py:44-76` `replies(athena, since, until=None, *, product_id=None, case_ids=None) -> list[Reply]`
  returns each first reply with who replied, when, how long the customer waited (`waited`, minutes), where
  (`via`: `"athena"` or `"helpdesk"`), and whether it was within target.
- Tables to count from: `drafts` (status `pending|approved|sent|rejected|superseded`, `created_by`, `created_at`,
  `case_id`, `confidence`, `evidence`), `draft_edits`, `approvals`, `outbound`, `knowledge` (per product, status),
  `product_sources`, `login_events`, `agent_runs` (`origin`, `model`, `started_at`; a person's own AI shows as
  `personal:<provider>`), `audit_events`.
- A draft's knowledge citations are in `draft.evidence` (read `tools.py` `draft_reply` for the exact shape).
- The baseline document: `docs/build/R10-CHECKS.md:37-53`.
- Private messages: `await owner_sla.send_private(athena, user_id, text, rows=None) -> bool`; team notices:
  `athena.dispatcher.notify_team(text, kind=...)` with `kind` from `NOTICE_KINDS` in `src/athena/dispatch.py`.
- Weekly jobs follow the pattern in `src/athena/learning.py:326-336`: a marker in kv holding the ISO week
  (`now().strftime("%G-W%V")`), checked each tick.
- Admin accounts: `athena.accounts.admins()`.

## Scope

**In scope**: `src/athena/adoption.py` (create), `src/athena/reports.py` (add the block to `metrics`),
`src/athena/config.py` (a `baseline` section and one flag in `FEATURES`: `weekly_digest`; when plan 023's
`FEATURE_NEEDS` table exists, add `"weekly_digest": ()` to it in the same commit), `src/athena/example_config.yaml`,
`src/athena/dispatch.py` (add `"weekly_digest"` to `NOTICE_KINDS` only), the feature's tick hook (one guarded step
in `src/athena/runtime.py`, added next to the other guarded steps), `tests/test_adoption.py` (create),
`docs/FEATURES.md` (one section).

**Out of scope**: dashboards or charts in either UI (the numbers are exposed; a view can follow), any change to how
replies or drafts are recorded.

## Steps

### Step 1: The numbers

`src/athena/adoption.py`:

```python
def adoption(athena: Athena, since: datetime, until: datetime | None = None, *, scope: Scope | None = None) -> dict[str, Any]:
    """Whether Athena is being used and whether it helps, for one period."""
```

Returns (all from one or two grouped queries each, scoped like `metrics`):

- `products`: total, with at least one verified knowledge entry, with none (names of up to five, busiest first);
- `drafts`: created, approved unchanged, approved after an edit, rejected, still pending, ignored (pending more
  than 48 hours), and the share that cite at least one knowledge entry;
- `replies`: count and median wait (minutes) for first replies **on cases where an Athena draft existed before
  the reply** versus cases without one, computed from `reply_stats.replies` joined to drafts by case and time;
  and the share within target for each;
- `people`: signed in during the period, pressed "Draft a reply" (audit action `case.work_requested`), approved
  at least one draft, have their own AI connected (count only: no names in team-wide output);
- `ai`: background runs and person-started runs (from `agent_runs.origin` / `model`), and failures;
- `baseline`: the configured before-Athena numbers, when set.

Use medians computed in Python over the period's rows (hundreds, not millions). Return `None` for a number that
has no data instead of 0, so the message can say "no data yet".

**Verify**: `tests/test_adoption.py` with a seeded week: 10 cases, 6 with drafts (3 approved unchanged, 1 edited,
1 rejected, 1 pending), replies with known waits → exact expected numbers; an empty install → every block is
present and says no data.

### Step 2: The baseline is configuration

Add to config: `baseline: {first_response_median_minutes: float | None, under_30_min_share: float | None,
close_median_minutes: float | None, measured: str | None}`, all optional, documented in
`src/athena/example_config.yaml`. Do not hard-code the company's numbers in code; `docs/FEATURES.md` shows how to
set them (the operator copies them from `docs/build/R10-CHECKS.md`).

### Step 3: Expose it

Add `"adoption": adoption(...)` to `metrics(...)`'s result for people who hold the `settings` or `see_all`
permission (check how `metrics` is guarded at its route and keep product scope).

**Verify**: route test: an Admin sees the block; an Engineer does not see team-wide people counts.

### Step 4: The weekly message

Behind `features.weekly_digest`: once per ISO week, on the first tick after Monday 09:00 in `config.timezone`,
compose a message of at most eight short lines and send it privately to each Admin (`send_private`); when none can
be reached privately, post it once to the team channel with `kind="weekly_digest"`. Template (omit a line whose
numbers are all "no data"):

```
Athena, week of <date>
Tickets in: <n>. First reply, median: <x> with a draft, <y> without (before Athena: <baseline>).
Drafts: <created> written, <unchanged> approved as written, <edited> edited, <ignored> never looked at.
Grounded in your docs: <share> of drafts. Products with no knowledge: <names>.
People: <signed in> signed in, <drafting> used Draft a reply, <approving> approved.
Needs you: <the top unfinished checklist item's label>.
```

The last line comes from `overview.checklist(...)` for that Admin (first item with `done` false). Mark the week in
kv before sending so a failure does not repeat it within the week; the notice outbox (plan 012) handles delivery
retries.

**Verify**: tests `test_the_digest_is_sent_once_a_week_to_admins`, `test_the_digest_says_no_data_yet_on_a_new_install`,
`test_the_digest_is_off_without_the_flag`.

## Done criteria

- [ ] `tests/test_adoption.py` passes with exact-number assertions; full console suite passes; ruff clean
- [ ] `/api/metrics` includes `adoption` for Admins
- [ ] `docs/FEATURES.md` documents the flag, the baseline settings and an example message
- [ ] `plans/README.md` row updated

## STOP conditions

- "Had an Athena draft before the reply" cannot be decided from stored data without keeping reply text (then
  report the with/without split as unavailable and ship the rest; Athena does not store the team's reply text by
  the owner's decision).
- `send_private` cannot reach anyone on an install with no chat bot (production has none linked today): the team
  channel fallback is then the only path; confirm it works with the Telegram connector.

## Deploy notes

Set the `baseline` block on production from the documented numbers and turn `features.weekly_digest` on. The
first message is only useful after plans 017 and 018 have been live for a week.

## Maintenance notes

When FreeScout draft threads exist (plan 025), add "drafts used in FreeScout" to the drafts block. Keep people
counts as counts in anything sent to a shared channel.
