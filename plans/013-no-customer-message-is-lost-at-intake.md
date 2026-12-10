# Plan 013: No customer message is lost at intake

> **Executor instructions**: Read `plans/EXECUTOR.md` first. Follow this plan step by step and run each
> verification. If a STOP condition occurs, stop and report. When done, update this plan's row in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat e867427..HEAD -- src/athena/events.py src/athena/db.py src/athena/runtime.py src/athena/web/app.py`

## Status

- **Priority**: P1
- **Effort**: M
- **Risk**: MED (touches the intake path every ticket goes through)
- **Depends on**: 005 (both touch `src/athena/runtime.py`; this plan only changes `poll_connectors` and adds one guarded tick step)
- **Category**: bug
- **Planned at**: commit `e867427`, 2026-11-20

## Why this matters

Intake records an event as "seen" before it handles it, and connectors advance their read cursors before the
events are processed. If handling fails once, for any reason (a locked database, a malformed payload, a bug),
every retry is treated as a duplicate and skipped, and the cursor has already moved on. That customer message is
gone for good and nothing says so. One failure also aborts the rest of the batch and the rest of the tick. After
this plan, an event is only "done" when its handler finished; unfinished events are retried and, after a few
attempts, shown to a person. The same change stops an incoming message from silently changing where a case's
replies are sent.

## Current state

```python
# src/athena/events.py:76-108 (abridged)
async def ingest(self, ev: InboundEvent) -> IngestResult:
    try:
        with self.db.session() as s:
            s.add(Event(id=ev.event_id, event_type=ev.event_type, ..., idempotency_key=f"{ev.source}:{ev.idempotency_key}", payload=ev.payload))
    except IntegrityError:
        return IngestResult(event_id=ev.event_id, deduped=True)       # committed above, before any handling
    claimed = None
    for intercept in self.interceptors:
        if (claimed := await intercept(ev)) is not None: break
    handler = {"case.message.received": self._on_message, ...}.get(ev.event_type, self._on_generic)
    result = claimed if claimed is not None else await handler(ev)
    if result.case_id:
        with self.db.session() as s:
            row = s.get(Event, ev.event_id) ...                        # stores the case id on the event
```

```python
# src/athena/db.py:110-120  the Event model: id, event_type (indexed), org_id, source, idempotency_key (unique),
# correlation_id, case_id, payload, created_at.   No "processed" state.
```

```python
# src/athena/runtime.py:247-262  poll_connectors (abridged)
events = await conn.poll()          # the connector saved its cursors inside poll()
...
for ev in events:
    result = await self.ingest(ev)  # no try: one failure aborts the batch and the tick
```

`src/athena/web/app.py:200`: the webhook route does `results = [await athena.ingest(ev) for ev in ...]` with the
same property.

```python
# events.py:160-170  an inbound message on an existing case
if case.status in ("resolved", "closed"): ... reopened = True
elif case.status == "awaiting_customer": case.status = "investigating"
if p.get("reply_to"):
    case.meta = {**(case.meta or {}), "destination": p["reply_to"]}     # the next reply goes here
```

`src/athena/dispatch.py:113-115` uses `meta.destination` as the recipient of the next reply. The email connector
sets `reply_to` from the From header and finds the thread from References/In-Reply-To
(`src/athena/connectors/email.py:40-46`); neither is checked against the case's customer.

`InboundEvent` (in `events.py`) can be rebuilt from an `Event` row: its fields are `event_id`, `event_type`,
`source`, `idempotency_key`, `organization_id`, `correlation_id`, `case_id`, `payload`.

## Scope

**In scope**: `src/athena/events.py`, `src/athena/db.py` (`Event` model: two columns),
`src/athena/migrations/1201_event_processing.py` (create), `src/athena/runtime.py` (`poll_connectors` and one new
guarded tick step only), `src/athena/web/app.py` (the webhook route's loop only), `src/athena/health.py` (one
check), `tests/test_intake_retry.py` (create).

**Merge note**: merge after plan 012 (it adds a guarded tick step and Health rows first) and before plan 017
(which edits other functions of `runtime.py`).

**Out of scope**: connectors' `poll()` and cursor code (the retry makes their ordering safe), `dispatch.py`,
`helpdesk_sync.py`.

## Steps

### Step 1: Events know whether they were handled

Migration `1201_event_processing`: `add_column(engine, "events", "processed_at", "TIMESTAMP")`,
`add_column(engine, "events", "attempts", "INTEGER DEFAULT 0")`, `add_column(engine, "events", "last_error", "VARCHAR(500)")`,
then one UPDATE setting `processed_at = created_at` for every existing row (they were handled, or lost long ago),
and an index on `processed_at`. Add the three columns to the `Event` model.

**Verify**: `$PY -m pytest -q -p no:cacheprovider tests/test_contracts.py tests/test_upgrade_from_release.py` → pass
(the second only if plan 009 has landed).

### Step 2: `ingest` marks an event done only after its handler finished

Split `ingest` into two parts:

- `ingest(ev)`: insert the `Event` row as today (dedupe on the unique key). If the insert hits `IntegrityError`,
  load the existing row: when its `processed_at` is set, return `deduped=True` as today; when it is **not** set,
  the earlier attempt never finished: fall through and handle it now (do not treat it as a duplicate).
- `_handle(ev)`: interceptors and handler as today. On success set `processed_at = now()` and the case id. On any
  exception: `attempts += 1`, `last_error = f"{type(e).__name__}: {e}"[:500]`, leave `processed_at` NULL, log one
  `log.exception`, and return `IngestResult(event_id=ev.event_id, failed=True)` (add the boolean field with a
  default of False) instead of raising.

Handlers must be safe to run twice on the same event. Check `_on_message`: it already skips a message whose
`external_message_id` is recorded (`events.py:364-365` shows the pattern for team replies); make sure the customer
message path has the same check before adding a `Message`, and that reopening or status changes are idempotent.

**Verify**: new tests `test_a_failed_event_is_not_a_duplicate_next_time`,
`test_handling_the_same_event_twice_adds_one_message`.

### Step 3: Retry what did not finish

Add `async def retry_unprocessed(self, limit: int = 50) -> list[tuple[InboundEvent, IngestResult]]` to the same
class: events with `processed_at IS NULL`, `attempts < 5`, created more than 60 seconds ago, oldest first; rebuild
the `InboundEvent` from the row and call `_handle`. The runtime wraps intake with two follow-up hooks
(`src/athena/runtime.py:237-242`: a re-crawl after `web.changed`, release handling after `release.published`):
move them into `Athena._after_ingest(event, result)`, call it from `Athena.ingest`, and add
`Athena.retry_unprocessed()` that calls `self.intake.retry_unprocessed()` and then `_after_ingest` for each
result that succeeded. In `runtime.tick`, add one guarded step right after polling:
`stats["retried"] = await self.retry_unprocessed()`. In `poll_connectors` and the webhook route,
nothing else changes: `ingest` no longer raises, so one bad event cannot abort a batch.

After 5 attempts: set `needs_attention` on nothing (there may be no case); instead write an audit event
`intake.gave_up` with the event id and source, and add a Health check: `Check("bad", "intake", "N incoming event(s)
could not be processed; open Settings → Health for details")` listing source and `last_error` for up to 5.

**Verify**: new tests `test_a_transient_failure_is_retried_and_lands`, `test_after_five_attempts_health_reports_it`,
`test_one_bad_event_does_not_stop_the_batch`.

### Step 4: An incoming message cannot silently change where replies go

In `_on_message`, for an **existing** case: only overwrite `meta.destination` when `p["reply_to"]` equals the
case's customer email (case-insensitive) or the case has no destination yet. Otherwise keep the old destination,
store `meta.destination_requested = p["reply_to"]`, add an internal `Message` ("The customer wrote from a different
address: <address>. Replies still go to <old>. Change it on the case if this is really them."), and set
`needs_attention`. Do not cancel follow-ups or supersede pending drafts in that case.

**Verify**: new test `test_a_reply_from_another_address_does_not_redirect_the_case`.

## Done criteria

- [ ] `tests/test_intake_retry.py` has the six named tests and they pass
- [ ] `tests/test_support_loop_e2e.py` (plan 009) passes if present; full console suite passes; ruff clean
- [ ] `plans/README.md` row updated

## STOP conditions

- A handler has a side effect that cannot be made idempotent (for example it sends a notice): move that side
  effect after `processed_at` is set, or stop and report which handler.
- The unique key on `events.idempotency_key` is not what dedupes today (then the design above does not apply).

## Deploy notes

Migration `1201` marks all existing events as processed, so nothing old is replayed. After deploy, Health gains
an "intake" line; it should be green.

## Maintenance notes

New event types must have idempotent handlers. If intake volume grows, the retry query needs the
`processed_at` index this migration adds. Reviewers: read `_on_message` end to end for anything that would repeat
on a second run.
