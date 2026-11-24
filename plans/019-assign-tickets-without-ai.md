# Plan 019: New tickets get an owner without any AI

> **Executor instructions**: Read `plans/EXECUTOR.md` first. Follow this plan step by step and run each
> verification. If a STOP condition occurs, stop and report. When done, update this plan's row in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat e867427..HEAD -- src/athena/owner_sla.py src/athena/ownership.py src/athena/supervisor.py src/athena/config.py`
> Plan 015 changes `owner_sla.py` before this plan: adapt line numbers; stop only if `pick`, `people`,
> `workers_for` or `take` no longer exist.

## Status

- **Priority**: P2
- **Effort**: M
- **Risk**: MED (assigning in FreeScout changes who gets FreeScout's own notifications; starts in suggest-only mode)
- **Depends on**: 015
- **Category**: direction
- **Planned at**: commit `e867427`, 2026-11-20

## Why this matters

On the live install 256 of 328 cases have no owner. Engineers' "today" page lists only cases assigned to them, so
it is empty; Leads see every unassigned case past half its target, so theirs is a flood. The product promises
assignment (PRD requirement R8) and nothing does it. The logic to choose a person already exists for SLA nudges:
people on the ticket's inbox, on shift, with the fewest waiting tickets. This plan uses it to give each waiting,
unassigned ticket an owner, first as a suggestion and then, per product, for real.

## Current state

- An assignee is only set from FreeScout's own assignment (`src/athena/events.py:433`) or by the "Take it" button
  (`src/athena/owner_sla.py` `take`, about line 696).

```python
# src/athena/owner_sla.py:351-359
def pick(everyone: list[Person], case: Case, at: datetime, load: dict[str, int], exclude: set[str], last_nudged: dict[str, str]) -> Person | None:
    """One person to ask: on this ticket's inbox, wants inbox messages, on shift, not excluded; the fewest waiting
    tickets they own or took on first, then the one asked longest ago."""
    found = [p for p in workers_for(case, everyone) if p.pref == "inbox" and p.id not in exclude and on_shift(p.profile, at)]
    return min(found, key=lambda p: (load.get(p.id, 0), last_nudged.get(p.id, ""), p.id)) if found else None
```

- `people(athena, profiles)` (`owner_sla.py:236-248`) returns every account that may work cases, each with its
  scope and profile; it returns `[]` unless accounts and per-team access are on (both are, in production).
  `workers_for(case, everyone)` (`:252-254`) filters to people on the ticket's inbox. `on_shift(profile, at)`
  (`:91-97`) reads the person's working hours.
- `take()` also assigns in FreeScout when the person's FreeScout user is known:
  `fs_user = freescout_user_id(athena.db, conn.name, user_id)`; `await assign(case.thread_ref, fs_user)`.
- `src/athena/ownership.py:39-45` is a stub:

```python
def in_working_hours(athena: Athena, principal: Principal | None) -> bool:
    """... TODO(phase1): use their hours ... Until those exist everyone counts as on shift ..."""
    return principal is not None
```

- `src/athena/supervisor.py:91-102` `tick()` runs the deterministic routines each minute; per-product switches come
  from `routines.all_switched_off(self.db)` (see `_stalled_cases`, `:190-206`, for the pattern
  `if "stalled" in off.get(c.product_id or "", ())`).
- `cases.waiting_since` is set while the customer waits on the team; `cases.assignee` is the owner's account id.
- `src/athena/morning.py:254-262`: engineers see `Case.assignee == principal.id`; leads also see unassigned cases.
- Product settings live in `product.settings` (a dict); routines are listed in `src/athena/routines.py`.

## Scope

**In scope**: `src/athena/assign.py` (create), `src/athena/runtime.py` (one guarded call in `tick`; corrected from `supervisor.py`),
`src/athena/ownership.py` (`in_working_hours`), `src/athena/routines.py` (register the routine),
`src/athena/config.py` (one `policy` setting), `src/athena/web/app.py` or `src/athena/web/views_api.py` (expose
`suggested_owner` on the case JSON the chat app already reads, and one new route `POST /api/cases/{id}/assign`),
`src/athena/morning.py` (one line in the candidate query), `webui/agentwebui/athena.py` (one entry in
`ALLOWED["POST"]`), `webui/agentwebui/static/js/athena-records.js` (show the suggestion with an **Assign** button),
`src/athena/example_config.yaml` (the two new settings), `tests/test_assign.py` (create).

**Merge note**: plan 020 (same wave) also adds settings to `src/athena/config.py`, in a different class.

**Out of scope**: `src/athena/events.py`, the FreeScout connector, nudging and SLA text in `owner_sla.py` (import
its helpers; do not change them).

## Steps

### Step 1: Working hours are real

`ownership.in_working_hours(athena, principal)`: return False for None; otherwise load the person's profile
(`profile.get_profile(athena.db, principal.id, default_timezone=athena.config.timezone)` after plan 015; before it,
without the keyword) and return `owner_sla.on_shift(profile, now())`. People with `hours_enabled` false count as
never on shift (that is what the profile's own comment says). Remove the TODO.

**Verify**: new tests `test_the_lead_is_not_on_shift_at_night`, `test_owner_now_falls_back_to_on_call_after_hours`.

### Step 2: The routine

Create `src/athena/assign.py`:

```python
MODES = ("off", "suggest", "assign")

async def tick(athena: Athena, at: datetime | None = None) -> dict[str, int] | None:
    """Give waiting tickets nobody owns an owner: on the ticket's inbox, on shift, fewest waiting. Per product:
    off, suggest (shown on the case, nobody is assigned) or assign (also assigned in the helpdesk)."""
```

- Mode per product: `product.settings.get("auto_assign")`, default from a new `policy.auto_assign: Literal["off", "suggest", "assign"] = "suggest"`.
  A product whose routine `auto_assign` is switched off on the Routines page is `off`.
- Candidates: open customer cases with `assignee IS NULL`, `waiting_since IS NOT NULL`, status not
  `awaiting_customer`; oldest `waiting_since` first; at most 50 per tick.
- For each: `person = owner_sla.pick(everyone, case, at, load, exclude=set(), last_nudged={})` where `load` counts
  each person's open assigned waiting cases and is incremented as this tick assigns; skip people already holding
  `policy.auto_assign_max_open` (new setting, default 15) waiting tickets. Nobody on shift → leave it; it is tried
  again next tick.
- `suggest`: `kv_set("suggested_owner", case.id, {"user": person.id, "wait": <same wait id owner_sla uses>, "at": iso})`.
  No assignee change, no notice.
- `assign`: call the same code path as "Take it" for that person (`await owner_sla.take(athena, case.id, person.id)`),
  then audit `case.auto_assigned` with `to=`, `inbox=`, `load=`. If `take` raises, audit `case.auto_assign_failed`
  and continue.
- Return `{"suggested": n, "assigned": m}` or None when every product is `off`.

Call it from `runtime.tick` (before `owner_sla.tick`), guarded with try/except like the other optional steps there.
(Correction: the plan first said `supervisor.tick`, but the `Supervisor` holds only the database, config and
dispatcher, not the `Athena` that `people()`, `take()` and the connectors need.)

**Verify**: new tests `test_a_waiting_ticket_is_suggested_to_the_least_loaded_person_on_shift`,
`test_nobody_on_shift_means_no_suggestion`, `test_assign_mode_assigns_in_athena_and_the_helpdesk` (fake FreeScout
from `tests/test_owner_sla_r10.py`), `test_the_cap_spreads_a_backlog`, `test_a_product_switched_off_is_left_alone`,
`test_an_answered_ticket_is_not_assigned`.

### Step 3: People see and accept the suggestion

- Case JSON: add `suggested_owner: {"id", "name"} | null` (from the kv marker, only while its `wait` matches the
  case's current wait and the case is still unassigned).
- `athena-records.js` case page: when present and the case has no owner, show "Suggested owner: <name>" with an
  **Assign** button for people who may work the case (posts to the existing take endpoint for that person if the
  viewer is that person; for a Lead assigning someone else, add `POST cases/{id}/assign {user}` guarded by the
  `people` or `work_cases` permission and product scope, and add it to the bridge allowlist in
  `webui/agentwebui/athena.py` `ALLOWED["POST"]`).
- The engineer's "today" list should include cases suggested to them: in `morning.py`'s candidate query add the
  ids suggested to `principal.id` (this one line is in scope).

**Verify**: new tests `test_the_case_shows_its_suggested_owner`, `test_a_lead_assigns_the_suggested_owner`,
`test_an_engineer_on_another_product_cannot_assign`; `node --check` on the JS file.

## Done criteria

- [ ] `tests/test_assign.py` has the named tests and they pass; `tests/test_owner_sla_r10.py` passes
- [ ] Full console and chat app suites pass (known failure aside); ruff clean
- [ ] `grep -n "TODO(phase1)" src/athena/ownership.py` → no match
- [ ] `plans/README.md` row updated

## STOP conditions

- `owner_sla.people()` returns nobody in the test setup the way production is configured (accounts + team scope
  on): fix the test setup, not `people()`.
- `take()` cannot be called for a person other than the signed-in one without changing its permission checks.

## Deploy notes

Ships in `suggest` mode: nobody's FreeScout changes. After a few days of sensible suggestions, set a busy
product to `assign` in its settings. People must have working hours set (or they are never picked): check
Athena → People first.

## Maintenance notes

When owner SLA goes live, its nudges and this routine pick from the same pool; keep one `pick`. An on-call
rotation (`ownership.on_call` still returns the product lead) is the natural next step.
