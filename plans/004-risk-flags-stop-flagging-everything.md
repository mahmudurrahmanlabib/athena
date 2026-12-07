# Plan 004: Risk flags mark the few tickets at risk, not every ticket

> **Executor instructions**: Read `plans/EXECUTOR.md` first. Follow this plan step by step and run each
> verification. If a STOP condition occurs, stop and report. When done, update this plan's row in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat e867427..HEAD -- src/athena/riskflags.py src/athena/signals.py`

## Status

- **Priority**: P1
- **Effort**: S
- **Risk**: LOW (fewer flags and fewer notices)
- **Depends on**: none
- **Category**: bug
- **Planned at**: commit `e867427`, 2026-11-20

## Why this matters

On production, 309 of 328 cases carry a risk flag and 274 of those are the same one: "The customer has waited 8h
for our reply". The rule only counts a reply as an answer when Athena itself sent it, so every ticket the team
answered in FreeScout is flagged anyway. Each flag sends a team notice, marks the case for the AI again, and changes
the case's "last activity" time, which re-triggers other alerts. A flag on everything is a flag on nothing. After
this plan the long-wait rule follows the real waiting clock and clears itself.

## Current state

```python
# src/athena/riskflags.py:232-253  (abridged)
async def _long_waits(self, at: datetime) -> int:
    """Customers waiting longer than long_wait_hours for a real answer. The automatic acknowledgment isn't one."""
    cutoff = at - timedelta(hours=self.config.risk_flags.long_wait_hours)
    with self.db.session() as s:
        candidates = list(s.scalars(select(Case).where(
            Case.org_id == self.org_id, Case.kind == "customer", Case.status.in_(OPEN_STATUSES),
            Case.last_inbound_at.is_not(None), Case.last_inbound_at <= cutoff)))
        flagged = set(s.scalars(select(CaseFlag.case_id).where(CaseFlag.type == "at_risk")))
        answered = set(s.scalars(select(Draft.case_id).join(Outbound, ...).where(..., Outbound.status == "sent", ...)))
    waiting = [c for c in candidates if c.id not in answered]
    for c in waiting:
        if c.id in flagged: continue
        hours = (at - c.last_inbound_at).total_seconds() / 3600
        _, created = await self.raise_flag(c.id, "at_risk", reason=f"The customer has waited {hours:.0f}h for our reply.", ...)
```

Facts the fix relies on:

- `cases.waiting_since` (added by migration `1101_helpdesk_state`) is when the customer started waiting on the
  team. A reply made anywhere clears it: `src/athena/events.py:376-380` sets `case.waiting_since = None` when a team
  reply recorded from the helpdesk answers the wait. `cases.last_reply_by` says who replied.
- `OPEN_STATUSES` (`src/athena/events.py:52`) includes `awaiting_customer`, where the customer is not waiting on us.
- Routing a new flag (`riskflags.py:168-185`) does `case.needs_attention, case.last_activity_at = True, now()` and
  sends `notify_team(text, case=case_id, kind="risk_flag")` for every flag, including rule flags.
- Flags only clear by hand: `clear(flag_id, actor=, note=)` at `riskflags.py:113-122` sets `cleared_at`, `cleared_by`.
- `flagged` above includes cleared flags, so a case flagged once is never flagged again by this rule.
- Phrase rules (`src/athena/signals.py`) include very broad patterns that match ordinary text and email
  signatures, for example `r"\bswitch(?:ing|ed)? (?:over )?to\b"` (churn) and `r"\btwitter\b"`, `r"\bg2\b"`
  (public). Production has 21 such "switching away or taking it public" flags.
- `tests/test_riskflags.py` is the existing test file and pattern.

## Scope

**In scope**: `src/athena/riskflags.py`, `src/athena/signals.py`, `tests/test_riskflags.py`,
`src/athena/migrations/1203_clear_stale_wait_flags.py` (create).

**Out of scope**: `src/athena/events.py`, `src/athena/owner_sla.py`, `src/athena/dispatch.py`, the flags API and UI.

## Steps

### Step 1: The long-wait rule follows `waiting_since`

Rewrite the candidate query: open customer cases with `Case.waiting_since.is_not(None)`,
`Case.waiting_since <= cutoff`, and `Case.status != "awaiting_customer"`. Remove the `answered` query (the waiting
clock already accounts for replies from anywhere). Use `waiting_since` for the hours in the reason and evidence
text. Treat a case as already flagged only when it has an **uncleared** `at_risk` flag whose `source == "rule"` and
whose reason starts with "The customer has waited" (add `CaseFlag.cleared_at.is_(None)` and the reason filter).

**Verify**: `$PY -m pytest -q -p no:cacheprovider tests/test_riskflags.py` → existing tests pass or are updated to
set `waiting_since` (never by restoring the old query).

### Step 2: Long-wait flags clear themselves

At the start of `_long_waits`, clear every uncleared rule-made long-wait flag whose case now has
`waiting_since IS NULL`, is `awaiting_customer`, or is not open: set `cleared_at = now()`, `cleared_by = "riskflags"`,
and audit `flag.cleared` with `note="the customer is no longer waiting"`. Do this in one session, without a notice.

**Verify**: new test `test_a_long_wait_flag_clears_when_someone_replies_in_the_helpdesk` passes.

### Step 3: Rule flags stop restarting the clock and stop sending one notice each

In the routing block (`riskflags.py:168-185`): for a flag with `source == "rule"` and type `at_risk` made by the
long-wait rule, do **not** set `case.last_activity_at`, and do **not** call `notify_team` per flag. Instead return
the count from `_long_waits` and, in `tick`, send **one** notice per tick when at least one was raised:
`f"{n} ticket(s) have waited more than {hours:.0f}h for a reply."` with `kind="risk_flag"` and no case. Phrase, VIP,
legal and refund flags keep their per-flag notice (they are rare and specific).

**Verify**: new test `test_many_long_waits_send_one_notice` (10 waiting cases → exactly one `notify_team` call).

### Step 4: Tighten the two noisiest phrase rules

In `signals.py`:
- churn: replace `r"\bswitch(?:ing|ed)? (?:over )?to\b"` with a pattern that needs a leaving context, e.g.
  `r"\b(?:i(?:'m| am| will|'ll)?|we(?:'re| are| will|'ll)?) (?:thinking of |considering |going to )?switch(?:ing)? (?:over )?to (?:a |an )?(?:different|another|competitor|other)\b"`;
- public: require intent for site names, e.g. `r"\b(?:post|share|write|leave|review)\b[^.\n]{0,40}\b(?:twitter|x\.com|reddit|g2|capterra|product ?hunt|trustpilot)\b"`
  and drop the bare `\btwitter\b`, `\bg2\b`, `\breddit\b`, `\bcapterra\b`, `\bproduct ?hunt\b` entries. Keep
  `\btrustpilot\b` only inside the intent pattern.

Add table-driven tests: sentences that must flag ("I'm switching to another plugin", "I will post this on
Twitter") and sentences that must not ("I switched to the Pro plan", "Follow us on Twitter | G2 leader 2026",
"switch to the staging site").

**Verify**: `$PY -m pytest -q -p no:cacheprovider tests/test_riskflags.py` → all pass (put the phrase table in this file).

### Step 5: Clear the existing noise once

Create migration `src/athena/migrations/1203_clear_stale_wait_flags.py` (pattern: `1101_helpdesk_state.py`): one
UPDATE that sets `cleared_at = CURRENT_TIMESTAMP, cleared_by = 'migration:1203'` on `case_flags` rows where
`type = 'at_risk' AND source = 'rule' AND cleared_at IS NULL AND reason LIKE 'The customer has waited%'`. The rule
re-raises the ones that are still true on the next tick. Safe to run twice.

**Verify**: `$PY -m pytest -q -p no:cacheprovider tests -k "migrat or contract"` → all pass.

## Done criteria

- [ ] Full console suite passes; ruff clean
- [ ] `tests/test_riskflags.py` has the three new behaviors (follows waiting clock, self-clears, one notice) and the phrase table
- [ ] `grep -n "Outbound" src/athena/riskflags.py` shows no use inside `_long_waits`
- [ ] `plans/README.md` row updated

## STOP conditions

- `cases.waiting_since` is not maintained the way described (check `events.py:376-380` and the customer-message
  path that sets it) — the rule would then under-flag.
- The flags UI or API depends on `last_activity_at` being bumped by a flag.

## Deploy notes

After deploy, expect the number of active flags to drop from about 300 to the tickets genuinely waiting over 8 h.
Run `athena sync helpdesk --open` once first (reads FreeScout only) so `waiting_since` is exact.

## Maintenance notes

`risk_flags.long_wait_hours` (default 8) and the owner-SLA targets (`policy.sla_*_minutes`) now describe the same
clock from two angles; if owner SLA goes live for everyone, consider retiring this rule. Reviewers: check that a
cleared flag can be raised again when the customer writes back and waits again.
