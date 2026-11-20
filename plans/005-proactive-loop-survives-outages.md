# Plan 005: The proactive loop survives a model outage and a failing step

> **Executor instructions**: Read `plans/EXECUTOR.md` first. Follow this plan step by step and run each
> verification. If a STOP condition occurs, stop and report. When done, update this plan's row in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat e867427..HEAD -- src/athena/runtime.py src/athena/providers/base.py src/athena/providers/openai_compat.py src/athena/learning.py src/athena/mcp_server.py src/athena/acp/server.py`

## Status

- **Priority**: P1
- **Effort**: M
- **Risk**: MED (touches the main loop; behavior changes are all in failure paths)
- **Depends on**: none
- **Category**: bug
- **Planned at**: commit `e867427`, 2026-11-20

## Why this matters

On production the team's AI has been unreachable since 2026-11-17 and nobody was told in a way they noticed. Five
defects in the loop made that worse, and one will bite the moment a model is switched back on:

1. A case whose run fails because the model is unavailable is taken off the queue and not put back.
2. While the model is down, one "offline" notice is sent per case, again after every activity on it.
3. The first nine steps of each tick have no error guard: one failing step silently stops all AI work.
4. "Unavailable" never expires: only a restart clears it.
5. When the model returns, every queued case starts at once (225 are queued today), oldest first, including cases
   the team already answered.
6. Every `athena acp` and `athena mcp-serve` helper process also starts the connectors' long-lived listeners.

## Current state

```python
# src/athena/runtime.py:330-346
async def _dispatch_work(self) -> int:
    cases, incidents = self.attention_queue()
    if self.background is not None and await self.background.hold(cases):
        return 0
    if not self.brain.provider_for(self._proactive_model()).available:
        for c in cases:
            if self.db.kv_get("degraded_alert", c.id) != c.last_activity_at.isoformat():
                self.db.kv_set("degraded_alert", c.id, c.last_activity_at.isoformat())
                await self.dispatcher.notify_team(f"[Athena offline: no model access] {c.id} \"{c.title}\" needs a human.", case=c, kind="agent_offline")
        return 0
    started = 0
    for inc in incidents if self.config.proactive.investigate_incidents else []:
        started += self._spawn(f"incident:{inc.id}", self.work_incident(inc.id))
    for c in cases:
        started += self._spawn(f"case:{c.id}", self.work_case(c.id))
    return started
```

```python
# runtime.py:352-359  attention_queue: every case with needs_attention, sorted by severity then oldest last_inbound_at
# runtime.py:402-407  work_case: `case.needs_attention = False  # claim it; new activity will raise the flag again`
# runtime.py:458-480  _guarded_run:
    except BrainUnavailable as e:
        await self.dispatcher.notify_team(f"Athena can't reach its model ({e}); {key} needs a human.", case=case_id, kind="agent_offline")
    except Exception as e:
        failures = int(self.db.kv_get("run_failures", key, 0)) + 1
        ...
        if failures < MAX_CONSECUTIVE_FAILURES and case_id:
            ... c.needs_attention = True  # retry next tick
```

```python
# runtime.py:265-276  tick: unguarded steps
stats = {"ingested": await self.poll_connectors(force=force_poll)}
stats.update(await self.supervisor.tick())
if self.config.feature("hello_athena"): stats["team"] = await self.team.tick()
stats["source_syncs"] = self.upkeep.tick()
stats["docs_gaps"] = len(self.docs_gaps.tick())
stats["release_quests"] = self.releases.tick()
stats["learning"] = await self.learning.tick()
stats["learn_requested"] = self.chatsetup.tick()
await self._maybe_daily_briefing()
# every later step is wrapped:  try: ... except Exception: log.exception("techwatch failed")
```

- `runtime.py:226-229` `run_forever` only logs "tick failed"; `note_tick(self, stats)` at the end of `tick` is what
  the console's "On duty" line reads.
- `src/athena/providers/base.py:106-107`: `def mark_unavailable(self, reason): self._unavailable = reason` — no time, no expiry.
- `src/athena/providers/openai_compat.py:150-158`: 401 and 403 call `mark_unavailable`; 402 (out of credits) falls
  through to a per-case `ProviderError`, which burns three runs per case.
- `runtime.py:199-209` `start()` calls `self.connectors.start()` and `self.mcp.start(...)`. It is also called by
  `src/athena/mcp_server.py:62` and `src/athena/acp/server.py:449`, so helper processes start listeners too.
- `src/athena/learning.py:331-333`: the daily `saved_reply_scan()` runs synchronously inside the tick (pairwise
  text comparison over up to 500 drafts).
- `cases.waiting_since` is non-null only while the customer is waiting on the team.
- Tests for the loop live in `tests/test_brain.py`, `tests/test_background.py` and `tests/test_providers.py`. `FakeClient` in `tests/conftest.py` is the fake model.

## Scope

**In scope**: the six files in the drift check, `src/athena/config.py` (two new `proactive` settings),
`src/athena/example_config.yaml` (comments for those two settings), `tests/test_loop_resilience.py` (create).

**Out of scope**: `src/athena/dispatch.py`, `src/athena/notifications.py`, `src/athena/health.py` (plan 012 shows
the marker this plan writes), `src/athena/events.py`, `src/athena/background.py`.

## Steps

### Step 1: A run that cannot reach the model puts its case back

In `_guarded_run`'s `BrainUnavailable` branch: set `needs_attention = True` again on the case (or incident), do not
count a failure, and do not send a per-case notice (step 2 replaces it). In `work_case` and `work_incident`, check
`self.brain.provider_for(self._proactive_model()).available` before the claim; when unavailable, return `None`
without touching `needs_attention`. Catch `asyncio.CancelledError` around the run, restore `needs_attention`, and
re-raise, so a restart does not drop in-flight cases.

**Verify**: new test `test_a_case_is_requeued_when_the_model_is_unavailable` passes.

### Step 2: One "the AI is down" marker instead of a notice per case

Add to `Athena`: `def brain_down(self, reason: str | None, *, waiting: int = 0) -> None` that writes
`kv("health", "brain_down") = {"since": <iso, kept from the first call>, "reason": reason[:300], "waiting": <n>}` when
`reason` is given and deletes the marker (set to `None`) when `reason is None`. In `_dispatch_work`, replace the
per-case loop with: `self.brain_down(provider.unavailable_reason, waiting=len(cases))`, and send **one** team notice
per UTC day while down (`kv("degraded_alert", "day")`):
`"Athena's AI is unreachable ({reason}). {n} ticket(s) are waiting for it. Fix it in Settings → Health."` with
`kind="agent_offline"`. When available again, call `self.brain_down(None)`.

**Verify**: new test `test_one_notice_a_day_while_the_model_is_down` (50 queued cases, 3 ticks → 1 notify call; the
marker exists; after the provider recovers the marker is gone).

### Step 3: Guard the early tick steps and record what failed

Wrap each of the nine unguarded steps exactly like the later ones (`try: ... except Exception: log.exception("<step> failed")`),
and record failures: `self.db.kv_set("health", "tick_errors", {step: {"at": iso, "error": "<Type>: <text>"[:300]}})`
merged with the previous value; clear a step's entry when it succeeds. `poll_connectors` and `supervisor.tick`
must still contribute their stats when they succeed.

**Verify**: new test `test_a_failing_step_does_not_stop_the_tick` (monkeypatch `athena.upkeep.tick` to raise;
assert `_dispatch_work` still ran and `kv("health","tick_errors")` names `source_syncs`).

### Step 4: "Unavailable" expires, and out-of-credits is an outage

- `providers/base.py`: store `self._unavailable_at = time.monotonic()` in `mark_unavailable`; in the `available`
  property / `check()`, when marked and more than 300 seconds old, clear the mark so the next run tries again
  (a real failure marks it again). Keep `unavailable_reason` returning the reason until then.
- `providers/openai_compat.py`: treat **402** like 401 (call `mark_unavailable(f"{self.name} is out of credits (402)")`
  and raise `BrainUnavailable`). Treat **403** as a per-request `ProviderError` unless the body mentions the key
  (`"key"` or `"auth"` in the lowercased text), so one refused request does not take the team's AI down.

**Verify**: new tests `test_unavailable_expires_after_five_minutes` (monkeypatch `time.monotonic`),
`test_out_of_credits_marks_the_provider_down`; existing `tests/test_providers.py` passes.

### Step 5: No stampede when the model returns

Add to `ProactiveConfig` in `config.py`: `max_starts_per_tick: int = 5` and `max_starts_per_hour: int = 60`, with
comments. In `_dispatch_work`:

- skip customer cases with `waiting_since is None` unless `meta.learning_pending` (nobody is waiting: nothing to
  draft). Clear their `needs_attention` so they leave the queue;
- order what remains by severity, then **newest** `waiting_since` first;
- start at most `max_starts_per_tick` per tick and `max_starts_per_hour` per rolling hour (count in
  `kv("proactive", "starts")` as a list of ISO timestamps trimmed to the last hour).

**Verify**: new test `test_a_backlog_is_worked_gradually_newest_first` (40 waiting cases, 10 answered ones → first
tick starts 5, none of the answered ones, newest first).

### Step 6: Helper processes do not start listeners

Add a keyword to `Athena.start(self, *, listen: bool = True)`. When `listen` is false: skip
`self.connectors.start()` (connectors whose `start()` opens a long-lived connection or listener), still register
connector tools, still start configured MCP servers. Call `athena.start(listen=False)` in `mcp_server.py:62` and in
`acp/server.py:449` when `proactive` is false. Read `ConnectorSet.start` and the connectors' `start` methods first;
if a connector's tools need a connection, open it lazily on first tool call.

**Verify**: new test `test_mcp_serve_does_not_start_connector_listeners` (a fake connector that records `start()`).

### Step 7: The daily saved-reply scan leaves the loop free

In `learning.py` `tick`, run `self.saved_reply_scan()` with `await asyncio.to_thread(...)`. Confirm the scan opens
its own database sessions (it does not reuse a session object across threads).

**Verify**: `$PY -m pytest -q -p no:cacheprovider tests -k learning` → all pass.

## Done criteria

- [ ] `tests/test_loop_resilience.py` contains the seven named tests and they pass
- [ ] Full console suite passes; ruff clean
- [ ] `grep -n "Athena offline: no model access" src/athena/runtime.py` → no match
- [ ] `src/athena/example_config.yaml` documents the two new `proactive` settings
- [ ] `tests/test_support_loop_e2e.py` (plan 009) passes if it is on your branch
- [ ] `plans/README.md` row updated

## STOP conditions

- `background.hold()` already implements a start cap that conflicts with step 5 (read `src/athena/background.py:122-135`).
- A connector's tools cannot work without `connectors.start()` and cannot be opened lazily.
- The excerpts above do not match the code.

## Deploy notes

Before any team model is configured on production, this plan must be live: otherwise 225 queued cases start at
once. After deploy, Health should show the "brain down" marker until a model is set.

## Maintenance notes

Plan 012 reads `kv("health", "brain_down")` and `kv("health", "tick_errors")` to show them to Admins. Plan 017
(draft on demand) changes `work_case` and `_guarded_run` again: it must keep the requeue behavior from step 1.
