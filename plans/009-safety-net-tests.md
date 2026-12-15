# Plan 009: Tests that prove the whole support loop and a real upgrade

> **Executor instructions**: Read `plans/EXECUTOR.md` first. Follow this plan step by step and run each
> verification. If a STOP condition occurs, stop and report. When done, update this plan's row in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat e867427..HEAD -- tests/conftest.py tests/test_brain.py tests/test_approvals_e2e_r9.py tests/test_contracts.py`

## Status

- **Priority**: P1 (a safety net for every other plan)
- **Effort**: M
- **Risk**: LOW (tests only)
- **Depends on**: none
- **Category**: tests
- **Planned at**: commit `e867427`, 2026-11-20

## Why this matters

Athena exists to do one thing: a ticket comes in, the AI drafts a grounded reply, a person approves it, and it is
sent exactly once. Each piece is tested alone, but no test runs the chain end to end, so a change can break the
product while every test stays green. Production upgrades also rewrite data in place (role renames, the waiting
clock), and no test runs the migrations against a database shaped like a real earlier release. This plan adds both
before the other plans change the loop.

## Current state

- `tests/test_brain.py:12-28` goes ingest → `athena.work_case` → draft, and stops:

```python
async def test_proactive_run_drafts_but_never_sends(athena, channel):
    case_id = (await athena.ingest(message_event())).case_id
    athena.brain.provider._client = FakeClient([
        response(tool_block("search_knowledge", {"query": "site down"}, "t1")),
        response(tool_block("draft_reply", {"case_id": case_id, "body": "...", "kind": "info_request", "confidence": 0.6}, "t2")),
        response(text_block("Asked the customer for the exact error; draft waiting for approval.")),
    ])
    result = await athena.work_case(case_id)
    ...
    assert [d.kind for d in channel.sent] == ["ack"]
```

- `tests/test_approvals_e2e_r9.py:43-60` creates a draft directly (`athena.dispatcher.create_draft(...)`), then
  approves over HTTP as several signed-in people and checks FreeScout got the reply once. Its helpers (`world`,
  `signed_in`, `posted_replies`, the `fake` FreeScout fixture) are the pattern for HTTP approval.
- `tests/test_contracts.py:215-230` "older database" only drops two things from a freshly created schema.
- Helpers in `tests/conftest.py`: `FakeChannel` (records `sent`), `FakeClient` (scripted model), `message_event()`,
  `response()`, `text_block()`, `tool_block()`, fixtures `athena` and `channel`. There is **no** shared `client`
  fixture: test files build their own (`tests/test_accounts.py:43`), and the fast password hasher is also set per
  file (`tests/test_accounts.py:25`, `tests/test_access.py:21`).
- Migrations with data rewrites: `src/athena/migrations/1003_four_roles.py` (role renames),
  `1002_*` (knowledge per product), `1101_helpdesk_state.py` (`waiting_since` backfill from `last_inbound_at`),
  `1102_severity_rated.py`.
- Knowledge is added with `athena.knowledge.add(title, body, kind=..., product_id=..., status="verified", ...)`
  (see `src/athena/sources.py:232-234` for a call).

## Scope

**In scope**: `tests/test_support_loop_e2e.py`, `tests/test_upgrade_from_release.py`,
`tests/fixtures/athena-v0.2.sql` (create), `tests/conftest.py` (new helpers only, no change to existing ones).

**Out of scope**: all of `src/`. If a test reveals a bug, do not fix it: mark the test `xfail(strict=True)` with the
reason and report it.

## Steps

### Step 1: The whole loop, once

Create `tests/test_support_loop_e2e.py` with one main test,
`test_a_ticket_is_drafted_from_knowledge_approved_and_sent_once`:

1. Add one verified knowledge entry for the case's product.
2. Ingest a customer message (`message_event(...)`); assert a case exists with status `new`.
3. Script `FakeClient`: `search_knowledge` → `draft_reply` (kind `reply`, citing the entry) → final text. Run
   `athena.work_case(case_id)`.
4. Assert exactly one pending draft, with the knowledge entry among its citations/evidence, and nothing delivered
   yet except the automatic acknowledgment (if the default config sends one).
5. Approve it over HTTP with a signed-in `TestClient` built the way `test_approvals_e2e_r9.py` does (`signed_in`)
   (`POST /api/drafts/{id}/approve` with `{"revision": 1}`).
6. Assert `channel.sent` gained exactly one `reply` with the draft's body; approve again → the response is an
   error or the existing delivery, and `channel.sent` is unchanged.
7. Assert the audit trail contains, in order, `case.created`, a draft-created action, an approval action and a
   sent action (read the action names from the audit table after running once; do not invent them).
8. Ingest the customer's follow-up; assert the case reopens or stays open and `needs_attention` is true.

Add two short variants: `test_an_edit_makes_a_new_revision_and_the_old_approval_does_not_apply`, and
`test_a_draft_is_not_sent_when_the_team_already_answered_in_the_helpdesk` (use the FreeScout fake from
`test_approvals_e2e_r9.py`; record a team reply after the draft is created; approve → not sent, draft superseded).

**Verify**: `$PY -m pytest -q -p no:cacheprovider tests/test_support_loop_e2e.py` → 3 passed.

### Step 2: An upgrade from a real earlier schema

1. Produce the fixture: check out commit `2dd5681` (the last commit on the remote's `main`; the repository has no
   tags, and the deploy notes call this state "v0.2")
   into a temporary worktree (`git worktree add /tmp/athena-v02 2dd5681`), and with its code create a database,
   seed it through that version's own API (two reviewers/users with the roles that version had, one product, three
   cases in different statuses with inbound and outbound messages, one knowledge entry, one pending draft), then
   dump it: `sqlite3 old.db .dump > tests/fixtures/athena-v0.2.sql`. Remove the temporary worktree. The dump must
   contain no real names, emails or tokens: use `example.com` addresses.
2. Create `tests/test_upgrade_from_release.py`: load the dump into a temp file with `sqlite3`, open it with the
   current `Database(url).create_all()`, then assert:
   - every migration is recorded and running `create_all()` a second time changes nothing;
   - row counts for cases, messages, users, knowledge are unchanged;
   - each user's role is one of `admin|lead|engineer|viewer` and matches the mapping in `1003_four_roles.py`;
   - an open case whose last message is from the customer has `waiting_since` set; a closed one does not;
   - the knowledge entry has a product (migration `1002`), and search returns it;
   - `Athena(make_config(...), db=Database(url))` starts and `athena.attention_queue()` runs.

**Verify**: `$PY -m pytest -q -p no:cacheprovider tests/test_upgrade_from_release.py` → all pass.

### Step 3: Keep them fast

Both files together must run in under 15 seconds. Use the fast password hasher the other tests use (copy the
few lines from `tests/test_accounts.py:25`) and avoid sleeping.

**Verify**: `$PY -m pytest -q -p no:cacheprovider tests/test_support_loop_e2e.py tests/test_upgrade_from_release.py --durations=5` → total < 15 s.

## Done criteria

- [ ] Both new test files exist and pass; nothing under `src/` changed (`git diff --stat r11/integration -- src` is empty)
- [ ] `tests/fixtures/athena-v0.2.sql` is under 200 KB and contains no address outside `example.com`
      (`grep -Eo "[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+" tests/fixtures/athena-v0.2.sql | grep -v "example.com"` → nothing)
- [ ] Full console suite passes; ruff clean
- [ ] `plans/README.md` row updated

## STOP conditions

- The v0.2 code cannot create and seed a database in this environment (missing dependency versions): fall back to
  building the fixture by rolling a current schema back by hand for migrations ≥ 1002, and say so.
- A step in the end-to-end test fails because of a real defect: mark `xfail(strict=True)` with one line, report it,
  continue with the remaining assertions in a second test.

## Maintenance notes

Every plan that changes `runtime.py`, `dispatch.py`, `events.py` or adds a migration must keep these two files
green; plans 005, 013 and 017 name them in their done criteria. When a new release is deployed, add a second
fixture from it rather than replacing this one.
