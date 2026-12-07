# Plan 020: Auto-send is safe to switch on

> **Executor instructions**: Read `plans/EXECUTOR.md` first. Follow this plan step by step and run each
> verification. If a STOP condition occurs, stop and report. When done, update this plan's row in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat e867427..HEAD -- src/athena/autosend.py src/athena/dispatch.py src/athena/db_autosend.py src/athena/config.py`

## Status

- **Priority**: P2 (auto-send is off in production; this must land before anyone turns it on)
- **Effort**: M
- **Risk**: LOW
- **Depends on**: 010 (who asked for a draft), 012 (both touch `dispatch.py`; different functions)
- **Category**: bug
- **Planned at**: commit `e867427`, 2026-11-20

## Why this matters

Auto-send lets Athena send a routine reply as the ticket's owner after a 60-second cancel window, when the product
and the person allow it. It has good guards (level, scope, risk flags, wording checks, a per-person daily cap, a
pinned revision). Four gaps remain: a draft someone asked Athena to write from a chat counts as "Athena wrote it"
and can go out under the owner's name; the draft's own confidence is never read; there is no limit across the
whole team and no single off switch at run time; and the last-moment check "did a teammate already answer in the
helpdesk?" lets the send go ahead when that check itself fails.

## Current state

```python
# src/athena/autosend.py:226-233  evaluate()   (abridged)
policy = Policy(config)
if not policy.can_approve(person, draft.required_level, case.product_id) or not scope_for(person).allows_case(case):
    return held("may_not_approve")
if identity.get(draft.created_by) is not None:
    return held("written_by_person", f"Written by {draft.created_by}.")
```

Drafts made from any chat are created by `athena (<origin>)` (see `ToolContext.actor` in
`src/athena/runtime.py:502` and the `draft_reply` tool in `src/athena/tools.py`, about line 496), so
`identity.get(created_by)` is None and they pass this check.

```python
# autosend.py:257-261: the only cap
cap = int(profile.daily_send_cap or 0)
used = _used_today(s, person.id, profile, at, reserved)
if used >= cap: return held("cap", f"{used} of {cap} today.")
```

`evaluate()` (`autosend.py:193-264`) never reads `draft.confidence`. `held(reason, detail)` returns a `Verdict`
that is audited and shown.

```python
# src/athena/dispatch.py:283-289  _already_answered()
try:
    return await check(thread_ref, created, own)
except Exception:  # noqa: BLE001 - the helpdesk didn't answer; the send goes ahead as it always did
    log.warning("could not check %s for a newer reply before sending draft %s", ...)
    return None
```

`execute(draft_id, *, actor="athena")` (`dispatch.py:292`) calls it for every send. Auto-send does not call
`execute` itself: it calls the same approval a click makes (`src/athena/autosend.py:455`),
`await self.dispatcher.approve(draft.id, row.user_id, revision=..., content_hash=..., via=VIA, note=...)`, and
`approve` (`dispatch.py:206-240`) then calls `await self.execute(draft_id, actor=approver)`.

Settings: there is **no** auto-send section in `src/athena/config.py` today (only the `auto_send` feature flag at
`:182`; the per-person cap is `profile.daily_send_cap`). This plan adds one. Tests: `ls tests | grep -i autosend`.

## Scope

**In scope**: `src/athena/autosend.py`, `src/athena/dispatch.py` (`_already_answered`, and one new keyword passed
through `approve` and `execute`), `src/athena/tools.py` (`draft_reply` records who asked; one line),
`src/athena/config.py` (a new `AutoSendConfig` model and an `auto_send: AutoSendConfig` field on `Config`, modeled
on `RiskFlagsConfig` at `:252-261`), `src/athena/example_config.yaml`, the auto-send tests.

**Out of scope**: the auto-send UI, `src/athena/web/autosend_api.py`, person and product opt-in logic.

## Steps

### Step 1: A draft someone asked for is held for a person

In the `draft_reply` tool: when `ctx.operator` is set, or the origin is not `"proactive"`, store
`meta["requested_by"] = ctx.operator or ctx.origin` on the draft. In `evaluate()`: when `draft.meta` has
`requested_by`, return `held("requested_in_chat", f"Asked for by {requested_by}.")`. Only drafts from background
work (origin `proactive`, no operator) are candidates.

**Verify**: new tests `test_a_draft_asked_for_in_chat_is_never_auto_sent`,
`test_a_background_draft_is_still_a_candidate`.

### Step 2: Confidence counts

Create `AutoSendConfig` with `min_confidence: float = 0.8` and read it as `config.auto_send.min_confidence`. In `evaluate()`: when `draft.confidence` is None or below
it, `held("low_confidence", f"{draft.confidence or 0:.0%} is under {min:.0%}.")`.

**Verify**: new test `test_a_low_confidence_draft_is_held`.

### Step 3: A team-wide cap and an off switch

Add `team_daily_cap: int = 100` to `AutoSendConfig`; count today's auto-sends for the organization the same way
`_used_today` counts one person's and hold with `held("team_cap", ...)`. Add a run-time switch read on every
evaluation: `kv_get("auto_send", "paused")`; when truthy, `held("paused", "An Admin paused auto-send.")`. Expose
`pause(athena, by)` / `resume(athena, by)` functions in `autosend.py` that set the marker and audit
`auto_send.paused` / `auto_send.resumed` (a later change can call them from the UI or the CLI; add neither here).

**Verify**: new tests `test_the_team_cap_holds_the_rest_of_the_day`, `test_pause_holds_everything_until_resume`.

### Step 4: An unanswered safety check means "hold" for auto-sends

Give `approve` and `execute` a keyword `strict_helpdesk_check: bool = False`; `approve` passes it to `execute`,
which passes it to `_already_answered`: when the live check raises and `strict` is true, raise
`DispatchError("couldn't confirm nobody answered in the helpdesk; left for a person")`. Because `approve` marks
the draft approved before it calls `execute`, run the strict check at the **start** of `approve` when the keyword
is set, before any status change, so the draft stays pending. Auto-send calls
`self.dispatcher.approve(..., strict_helpdesk_check=True)` (`autosend.py:455`); a person's approval keeps today's
behavior.

**Verify**: new tests `test_an_auto_send_waits_when_the_helpdesk_check_fails`,
`test_a_persons_approval_still_sends_when_the_check_fails`.

## Done criteria

- [ ] The seven named tests pass; existing auto-send tests pass; full console suite passes; ruff clean
- [ ] `src/athena/example_config.yaml` documents `min_confidence` and `team_daily_cap`
- [ ] `plans/README.md` row updated

## STOP conditions

- Background drafts do not carry `origin == "proactive"` in their context (then find what distinguishes them and
  use that; do not weaken step 1).
- `Draft` has no `confidence` column (it is set by `draft_reply`; check the model).

## Deploy notes

Auto-send stays off (`features.auto_send: false`). Before turning it on for one product: have a week of drafts
approved unchanged on that product, and keep `team_daily_cap` low at first.

## Maintenance notes

`held` reasons are shown to people and counted in reports; when adding one, add it to the place that lists them
(`grep -n "may_not_approve" -r src/athena`). Reviewers: confirm no code path approves an auto-send
without the strict flag.
