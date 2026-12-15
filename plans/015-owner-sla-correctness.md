# Plan 015: Owner SLA is safe to switch on: one owner per ticket, local hours, no apology after a reply

> **Executor instructions**: Read `plans/EXECUTOR.md` first. Follow this plan step by step and run each
> verification. If a STOP condition occurs, stop and report. When done, update this plan's row in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat e867427..HEAD -- src/athena/owner_sla.py src/athena/profile.py src/athena/accounts.py`

## Status

- **Priority**: P2 (must land before `features.owner_sla` is turned on in production)
- **Effort**: M
- **Risk**: LOW (the feature is off in production)
- **Depends on**: none
- **Category**: bug
- **Planned at**: commit `e867427`, 2026-11-20

## Why this matters

The owner-SLA feature (everyone on an inbox sees a "Waiting on us" queue; Athena nudges one person at a time with
Take it / I'm on it / Not me) is built and switched off. Four defects would hurt on the first day it is on:
two people can both "take" one ticket; a person who never set a time zone is treated as working 09:00–17:30 UTC,
which is mid-afternoon to midnight for this team in Dhaka; the late "sorry for the wait" message can go to a
customer right after a teammate replied; and "shadow mode" is not fully silent, because that late message is sent
to customers even while warnings are audit-only.

## Current state

```python
# src/athena/owner_sla.py:696-712  take()  (abridged): no check for an existing claim
with athena.db.session() as s:
    row = s.get(Case, case_id)
    row.assignee, row.last_activity_at = user_id, now()
athena.db.kv_set(CLAIM_NS, case_id, {"user": user_id, "wait": _wait(case), "how": "take"})
... then assigns in FreeScout when the person's FreeScout user is known

# owner_sla.py:723-729  claim()
athena.db.kv_set(CLAIM_NS, case_id, {"user": user_id, "wait": _wait(case), "how": "claim"})
```

`_wait(case)` identifies the current wait (it changes when the customer writes again), so a claim is per wait.

```python
# owner_sla.py:559-585  _deliver()  (abridged): read-modify-write of a person's outbox across an await
box = dict(athena.db.kv_get(OUT_NS, user_id) or {})
...
if ready:
    if live: await send_private(athena, user_id, text, rows)
    box["last"], box["sent"], queued = ..., int(box.get("sent") or 0) + 1, []
box["items"] = queued
athena.db.kv_set(OUT_NS, user_id, box)
```

`pass_on` (`owner_sla.py:757-759`, from the "Not me" button) calls `_deliver` while the tick may also be in it.

```python
# src/athena/profile.py:73-74
class Profile:
    timezone: str = "UTC"
    hours_enabled: bool = True          # default schedule Mon–Fri 09:00–17:30
# profile.py:208-211
def get_profile(db, user_id): ... return Profile.from_dict(u.profile if u else None)
```

The install's time zone is `config.timezone` (production: `Asia/Dhaka`); the Hello Athena team record already
defaults to it (`src/athena/team.py:284`). `on_shift(profile, at)` (`owner_sla.py:91-97`) uses the profile.

```python
# owner_sla.py:441-447  inside _plan_case, before the checks at :466-477 for "someone is drafting in the helpdesk"
# (helpdesk_draft_by) and "an Athena draft is pending"
if step >= 100 and channel(athena, case) == "ticket" and athena.config.policy.auto_acknowledge:
    if not _done(athena, case.id, wait, "ack"):
        _mark(athena, case.id, wait, "ack")
        plan.acks.append((case.id, "late", case.assignee))
    if step == OVERDUE and not _done(athena, case.id, wait, "still"):
        _mark(athena, case.id, wait, "still"); plan.acks.append((case.id, "still", case.assignee))
```

`ack` is not in `ANSWER_KINDS` (`src/athena/dispatch.py:31-33`), so the dispatcher's live "has a teammate already
answered in the helpdesk" check (`dispatch._already_answered`, `:268-290`) is skipped for these messages.
`policy.auto_acknowledge` defaults to true and `policy.sla_warnings_live` to false (`src/athena/config.py:92,121`);
with `owner_sla` on, intake no longer sends the immediate acknowledgment (`src/athena/events.py:200`) and this late
one replaces it.

Tests: `tests/test_owner_sla_r10.py` (fixtures and helpers to reuse).

## Scope

**In scope**: `src/athena/owner_sla.py`, `src/athena/profile.py`, `src/athena/accounts.py` (set the time zone when
an account is created), `tests/test_owner_sla_r10.py`, `tests/test_profile*.py`.

**Out of scope**: `src/athena/dispatch.py`, `src/athena/events.py`, `src/athena/team.py`, the chat app views, and
the other callers of `get_profile`.

## Steps

### Step 1: One owner per wait

In `take` and `claim`: read the current claim first. If another person holds a claim for the **same** `wait`,
do nothing and return a sentence that names them: `"{name} already took {ref} {minutes} min ago."` (look the name
up with `athena.identity.get`). The same person pressing again is a no-op with the same confirmation as before.
"Take it" over someone's weaker "I'm on it" claim is allowed only for the case's current assignee or a Lead/Admin.
Do the read and write without an `await` between them (both are synchronous kv calls), and move the FreeScout
assignment after the claim is won.

**Verify**: new tests `test_two_people_cannot_both_take_a_ticket`, `test_taking_twice_is_harmless`.

### Step 2: One writer per outbox

Add a module-level `asyncio.Lock` per user id (`_locks: dict[str, asyncio.Lock]`) and hold it around the
read-send-write section of `_deliver` for that user. `pass_on` must go through the same path.

**Verify**: new test `test_a_button_press_during_delivery_does_not_lose_the_count` (run `_deliver` and `pass_on`
concurrently with a `send_private` that awaits; the day's `sent` count ends at 2, not 1).

### Step 3: Hours are local by default

- `get_profile(db, user_id, *, default_timezone: str | None = None)`: when the stored profile has no `timezone`
  key, use `default_timezone or "UTC"`. `get_profile` has about 40 callers; change **only**
  `owner_sla._profile` (the path every shift decision goes through) to pass `athena.config.timezone`. The other
  callers keep today's behavior and are fixed for new accounts by the next bullet.
- When an account is created (`accounts.create`), store `{"timezone": <config time zone>}` in the new user's
  profile so the value is explicit from then on. Read how `accounts.py` gets at the config (it may need the time
  zone passed in at construction; follow the existing pattern for other config-derived defaults).

**Verify**: new tests `test_someone_who_never_set_a_time_zone_works_local_hours` (config `Asia/Dhaka`; at 10:00
Dhaka time they are on shift, at 20:00 they are not), `test_a_new_account_gets_the_installs_time_zone`.

### Step 4: The late acknowledgment respects what the team is doing

In `_plan_case`, do **not** move the acknowledgment block (the `step == OVERDUE` and `step == 100` branches below
it both `return`, so a moved block would never run). Instead compute, just above it,
`handled = bool((case.meta or {}).get("helpdesk_draft_by")) or pending is not None` and add `and not handled` to
the block's condition. Where the planned acks are sent (find `plan.acks` consumer with
`grep -n "\.acks" src/athena/owner_sla.py`), before creating each one ask the connector whether a teammate answered
since `waiting_since` (`conn.answered_since(thread_ref, since, own)`; see how `dispatch._already_answered` calls
it) and skip when the answer is yes **or the check fails** (for an apology, not sending is the safe side).

**Verify**: new tests `test_no_late_ack_while_a_teammate_is_drafting`, `test_no_late_ack_after_a_helpdesk_reply`,
`test_a_failed_helpdesk_check_means_no_ack`.

### Step 5: Shadow mode sends customers nothing

When `policy.sla_warnings_live` is false, do not send late or "still working" acknowledgments either: audit them
as `sla.would_ack` with the case id and kind. With `owner_sla` on and shadow mode on, intake's immediate
acknowledgment must behave as it did before the feature existed; check `events.py:200` for the condition and, if
it only looks at the feature flag, report it as a STOP (that file is out of scope) with the one-line change needed.

**Verify**: new test `test_shadow_mode_only_audits_acknowledgments`.

## Done criteria

- [ ] The nine named tests exist and pass; `tests/test_owner_sla_r10.py` passes
- [ ] Full console suite passes; ruff clean
- [ ] `plans/README.md` row updated (include the note for `events.py:200` if step 5 found it)

## STOP conditions

- `answered_since` is not available on the FreeScout connector class used in production (`type: freescout`).
- The claim namespace is also written from the chat app or another process.

## Deploy notes

Turn `features.owner_sla` on only after this plan and plan 019 are live, and keep `policy.sla_warnings_live`
false for the first week: read the `sla.would_warn` and `sla.would_ack` audit lines to see what people and
customers would have received.

## Maintenance notes

Auto-send's day boundary (`src/athena/autosend.py:328-331`) reads the same profile time zone and benefits from
step 3. Reviewers: confirm every acknowledgment path has the live helpdesk check.
