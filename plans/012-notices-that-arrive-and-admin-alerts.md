# Plan 012: Team notices are retried and never lost, and Admins see when something is down

> **Executor instructions**: Read `plans/EXECUTOR.md` first. Follow this plan step by step and run each
> verification. If a STOP condition occurs, stop and report. When done, update this plan's row in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat e867427..HEAD -- src/athena/dispatch.py src/athena/notifications.py src/athena/health.py src/athena/health_report.py src/athena/connectors/telegram.py`

## Status

- **Priority**: P1
- **Effort**: M
- **Risk**: MED (changes when notices are delivered)
- **Depends on**: 005 (reads the markers it writes: `kv("health","brain_down")`, `kv("health","tick_errors")`)
- **Category**: bug
- **Planned at**: commit `e867427`, 2026-11-20

## Why this matters

Production's only team channel (Telegram) has been failing for days: about 120 errors every 24 hours, each one a
notice that was logged and thrown away, because the caller had already recorded it as sent. There is no retry, no
second channel, and nothing on any screen says "your notices are not arriving" or "the AI is down". The Health
page even reads "Alerts go to: telegramweb · Even when the model is down". After this plan a failing channel backs
off, undelivered notices wait in an outbox and show in the console, and Admins get a bell item for a dead channel,
a dead model, or a failing loop step.

## Current state

```python
# src/athena/dispatch.py:454-469
async def notify_team(self, text, *, draft=None, case=None, kind=None) -> None:
    """Every notify connector hears it. ..."""
    ...
    for conn in self.connectors.with_capability("notify"):
        accepts = _notify_params(conn)
        try:
            await conn.notify(text, draft=draft, **{k: v for k, v in extra.items() if k in accepts and v is not None})
        except Exception:
            log.exception("notify via %s failed", conn.name)
```

Callers mark a notice as sent **before** calling it, for example `supervisor._once("stall_alert", ...)`
(`src/athena/supervisor.py:167-171,183,202`).

```python
# src/athena/connectors/telegram.py:64-67: the first chat that fails stops the rest
for chat in [int(picked)] if picked else self.team_chats:
    await self._call("sendMessage", chat_id=chat, text=text[:4000], reply_markup=markup, ...)

# telegram.py:70-89 poll(): the offset is saved only after every update is handled
for u in updates:
    offset = max(offset, u["update_id"] + 1)
    if "callback_query" in u:
        await self._on_decision(u["callback_query"])      # runs approve + delivery inline
...
self.save_cursor("offset", offset)

# telegram.py:97-109 _on_decision(): catches DispatchError/ValueError only; the final
await self._call("answerCallbackQuery", ...)               # can raise and abort the whole poll, every poll
```

```python
# src/athena/notifications.py:113-118: the bell's sources
for source in (_approvals, _new_cases, _assigned, _incidents, _auto_sends, _failed_sends, _knowledge, _passwords, _freescout, _roles):
    items += source(athena, principal, at)[:PER_KIND]
```

Each source is `def _name(athena, principal, at) -> list[dict]`; read `_failed_sends` (`:286-289`) for the item
shape (the body field is `detail`, see `:66-68`) and `_passwords` (`:318-321`) for how a source limits itself to
people holding a permission.

`src/athena/health.py:20-24` defines `Check(level, area, text)` (`level`: `ok | warn | bad`) and `collect()` builds the rows; `src/athena/health_report.py:103-105`
writes the "Alerts go to: ..." line. Plan 005 writes `kv("health","brain_down") = {"since","reason","waiting"}` and
`kv("health","tick_errors") = {step: {"at","error"}}`.

## Scope

**In scope**: the five files in the drift check, `src/athena/db_notices.py` + `src/athena/migrations/1204_notice_outbox.py`
(create), `src/athena/runtime.py` (one new guarded tick step that drains the outbox; add it next to the other
guarded steps and nowhere else), `tests/test_notices.py` and `tests/test_telegram.py` (create).

**Merge note**: plan 013 (same wave) also adds one check to `src/athena/health.py` and one guarded step to
`runtime.tick`. Merge this plan first; 013 then adds its lines next to yours.

**Out of scope**: `src/athena/owner_sla.py` (its private messages have their own outbox),
`src/athena/connectors/chat_bot.py`, `slack.py`, `mattermost.py`, callers of `notify_team`.

## Steps

### Step 1: An outbox table

Migration `1204_notice_outbox` and model `Notice` in `db_notices.py` (pattern: `src/athena/db_feedback.py` +
`migrations/1101_helpdesk_state.py` using `create_tables`): `id`, `org_id`, `connector`, `kind`, `text`,
`payload` (JSON: draft and case brief), `status` (`pending|sent|failed|dropped`), `attempts`, `last_error`,
`next_try_at`, `created_at`, `sent_at`. Index on `(status, next_try_at)`.

**Verify**: `$PY -m pytest -q -p no:cacheprovider tests/test_contracts.py` → pass.

### Step 2: `notify_team` records, tries once, and never loses

For each notify connector: insert a `Notice` row (`pending`), try `conn.notify(...)` at once; on success mark
`sent`; on failure set `attempts += 1`, `last_error = f"{type(e).__name__}: {e}"[:300]`,
`next_try_at = now + min(2**attempts, 60) minutes`, and log **one warning line without a traceback**
(`log.warning("notify via %s failed (%d): %s", ...)`). Keep per-connector state in kv
`("notify_health", conn.name) = {"failing_since", "failures", "last_error", "last_ok"}`: set `failing_since` on the
first failure, clear it on a success. While a connector has failed 5 times in a row, new notices for it are queued
without an immediate attempt (the circuit is open) until `next_try_at`.

Add `async def drain_notices(self, limit: int = 20) -> int` on the dispatcher: sends due `pending` rows oldest
first; drops (`dropped`) rows older than 24 hours whose `kind` is not an approval request, because a day-old
"stalled" notice is noise; approval notices are kept for 72 hours. Call it from one new guarded step in
`runtime.tick` (`stats["notices"] = await self.dispatcher.drain_notices()`).

**Verify**: new tests `test_a_failed_notice_is_kept_and_sent_later`, `test_a_dead_channel_backs_off`,
`test_old_notices_are_dropped_not_flooded` (fake channel that fails N times; monkeypatch `now`).

### Step 3: Telegram: one bad chat or one stale button does not stall everything

- `notify`: try every chat; collect failures; raise once at the end only if **all** chats failed (so the outbox
  retries), and include the failing chat ids in the error text.
- `poll`: save the offset after each update (`self.save_cursor("offset", offset)` inside the loop, before handling
  it), and wrap `_on_decision` so an exception is logged and the loop continues.
- `_on_decision`: answer the callback first with a short "Working on it…" (wrapped in try/except), then run the
  approval, then edit or send the result message; never let `answerCallbackQuery` raise out of the method.
- `notify` also hides customer details the way Slack and Mattermost notices do: pass the case title, reviewer
  note and draft body through `private()` from `src/athena/connectors/chat_bot.py:55-57` (it removes emails, phone
  numbers and similar personal data) before building the text (`telegram.py:48-56`).

**Verify**: there is no Telegram test file yet: create `tests/test_telegram.py` (fake the Bot API by
monkeypatching the connector's `_call`) with `test_one_bad_chat_does_not_block_the_others`,
`test_a_stale_button_does_not_stall_polling`, `test_telegram_notices_hide_customer_emails_and_phones`.

### Step 4: Admins see what is down

Add one bell source `_system` in `notifications.py`, only for people for whom
`permissions.allows(principal, "connections")` or role `admin`: an item for each of

- a notify connector failing for more than 10 minutes: "Team notices aren't arriving on <name>" with the last
  error and the number waiting, `href="/settings/health"`;
- `kv("health","brain_down")` present for more than 10 minutes: "Athena's AI has been unreachable since <time>" and
  the number of tickets waiting;
- any entry in `kv("health","tick_errors")` newer than 10 minutes: "A background step is failing: <step>".

Items are unread until the condition clears. In `health.py` `collect()` add matching `Check("bad", ...)` rows, and
in `health_report.py` make the "Alerts go to" line say "not arriving since <time>" when the connector is failing.
If every notify connector is failing, and a second kind exists (for example an email connector with `notify`),
nothing else is needed; if none exists, the bell item is the fallback.

**Verify**: new tests `test_admins_get_a_bell_item_when_the_channel_is_dead`,
`test_engineers_do_not_see_system_items`, `test_health_says_notices_are_not_arriving`.

## Done criteria

- [ ] `tests/test_notices.py` and `tests/test_telegram.py` have the nine named tests between them and they pass
- [ ] `grep -n 'log.exception("notify via' src/athena/dispatch.py` → no match
- [ ] Full console suite passes; `tests/test_support_loop_e2e.py` passes if present; ruff clean
- [ ] `plans/README.md` row updated

## STOP conditions

- A connector's `notify` must be called synchronously with the approval it carries for buttons to work, and the
  outbox breaks that (then keep the immediate attempt and only add the retry; say so).
- Plan 005's markers are not in the code you branched from (check `grep -n "brain_down" src/athena/runtime.py`).

## Deploy notes

The Telegram team chat id on production is wrong (it needs its leading minus sign). After this deploys, the bell
shows that to Admins; fix the id in Settings → Connections and the queued approval notices will be delivered,
while day-old alerts are dropped rather than flooding the chat. Rotate the bot token (it appeared in old logs).

## Maintenance notes

`owner_sla.py` has a separate per-person outbox (`OUT_NS`); if both grow, merge them onto the `Notice` table.
Reviewers: check that a notice is never sent twice after a timeout (the row must be marked before the retry).
