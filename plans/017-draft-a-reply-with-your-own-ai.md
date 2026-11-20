# Plan 017: "Draft a reply" on a case works with the clicking person's own AI

> **Executor instructions**: Read `plans/EXECUTOR.md` first. Follow this plan step by step and run each
> verification. If a STOP condition occurs, stop and report. When done, update this plan's row in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat e867427..HEAD -- src/athena/runtime.py src/athena/web/app.py webui/agentwebui/static/js/athena-records.js`
> This plan is written against commit `e867427` and expects plan 005 to have changed `runtime.py` since. Compare
> the excerpts below with the live code and adapt line numbers; stop only if the functions named no longer exist.

## Status

- **Priority**: P1 (the single change that makes Athena produce its first draft on the live install)
- **Effort**: M
- **Risk**: MED (runs on a person's own subscription; must stay person-started)
- **Depends on**: 005 (requeue and start caps in `runtime.py`), 006 (search returns the product's knowledge)
- **Category**: direction
- **Planned at**: commit `e867427`, 2026-11-20
- **Owner decision**: confirmed 2026-11-20 (person-started drafts run on the person's own plan)

## Why this matters

On the live install the team's AI is off (the owner banned OpenRouter and no other team model is configured), so
the background loop cannot draft, and after a week the drafts table is empty: nobody has ever seen Athena write a
reply. Three people have connected their own Claude Code or Codex, and it already works in chat. But the one
button on a case that should produce a draft ("Work this case") only knows the team's AI and answers "no model
access". This plan makes that button run the case **as the person who clicked it, on their own AI**, the same way
their chats already run. This plan is the person-started half. Drafting without a click, on the ticket owner's own AI, is plan 026 and
builds on the method added here.

## Current state

```python
# src/athena/runtime.py:361-374 (abridged)
def queue_case(self, case_id: str) -> tuple[bool, str | None]:
    """An operator asked Athena to work a case now. Returns (started, why not)."""
    ... case.needs_attention = True  # if it can't start now, the next tick picks it up
    if not self.brain.available:
        return False, f"no model access ({self.brain.provider.unavailable_reason}); flagged for a human and the next run"
    if f"case:{case_id}" in self._tasks: ...
    ... self._spawn(f"case:{case_id}", self.work_case(case_id))
```

```python
# runtime.py:402-436 work_case(case_id, *, listener=None): claims the case, builds the task text from
# case_snapshot(...), then:
result = await self._guarded_run(f"case:{case_id}", task, ToolContext(origin="proactive", case_id=case_id), listener=listener, case_id=case_id)

# runtime.py:458-461 _guarded_run
result = await self.brain.run(task, ctx=ctx, listener=listener, model_id=self._proactive_model())
```

How a person's own AI is run for chat today (`runtime.py:502-509`):

```python
ctx = ToolContext(origin=origin, actor=f"athena ({origin})", operator=operator, case_id=case_id, product_id=product_id)
model_id, run_env = ai_connections.for_chat(self, operator, model_id, origin=origin)
...
return await self.brain.run(prompt, ctx=ctx, ..., model_id=model_id, run_env=run_env)
```

`src/athena/brain.py:142-147` refuses a personal model when `run_env` is None ("a person's own AI runs only that
person's chats"), which is the guarantee that background work cannot use it. Keep that guarantee.

`src/athena/ai_connections.py`: `preferred(athena, user_id) -> "claude-code" | "codex" | None` (`:307-315`),
`model_id_for(provider)` (`:138`), `run_env(athena, user_id, provider)` (`:385`), `PersonalAIError` with a friendly
message, `run_failed(...)`, `label_for(provider)`.

Routes:

```python
# src/athena/web/app.py:254-262
@app.post("/api/cases/{case_id}/work", status_code=202)
async def api_work_case(case_id: str, r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
    acting(r, "work_cases"); visible_case(r, case_id)
    queued, reason = athena.queue_case(case_id)
    ...
    athena.db.audit(org, r.id, "case.work_requested", case_id=case_id, via="api", queued=queued)
    return {"queued": queued, "reason": reason}
# app.py:600-609  POST /ui/cases/{case_id}/work only sets needs_attention and redirects
```

Chat app (`webui/agentwebui/static/js/athena-records.js:196-223`): the case page's `workIt` posts to
`cases/<id>/work` through the bridge (already allowed: `webui/agentwebui/athena.py` `ALLOWED["POST"]` contains
`cases/{id}/work`) and shows "Queued. Athena is working this case now." or "Not queued right now … the next cycle
picks it up." The button label is "Work this case". The console template `src/athena/web/templates/case.html:6`
has the button "Ask Athena to look again".

Documentation that states the current boundary: `docs/BYO_CLAUDE.md:21` "Your plan runs only your own chats.
Background work never uses it".

## Scope

**In scope**: `src/athena/runtime.py` (`queue_case`, `work_case`, `_guarded_run` and one new method),
`src/athena/web/app.py` (the two work routes), `webui/agentwebui/static/js/athena-records.js` (the case page's
action and notice), `src/athena/web/templates/case.html` (button label), `docs/BYO_CLAUDE.md`, `docs/PROVIDERS.md`
(one paragraph each), `tests/test_draft_on_demand.py` (create), `webui/tests/test_athena.py` (one case).

**Merge note**: merge after plan 013 (it edits `poll_connectors` and `tick` in `runtime.py`; you edit
`queue_case`, `work_case`, `_guarded_run`). Plan 010 edits `case.html:35`; you edit line 6.

**Out of scope**: `src/athena/brain.py`, `src/athena/background.py`, `src/athena/ai_connections.py`,
`src/athena/providers/`. Do not change the background loop here: plan 026 does that, with a per-person switch and cap.

## Steps

### Step 1: `draft_for(case_id, person)`

Add to `Athena`:

```python
async def draft_for(self, case_id: str, person: str, *, listener: Listener | None = None) -> RunResult | None:
    """Someone pressed "Draft a reply": work this case now, as them. On the team's AI when there is one, else on
    their own Claude Code or Codex. Person-started, never from the background loop."""
```

Behavior:

1. Choose the model: when `self.brain.provider_for(self._proactive_model()).available`, use the team model
   (`model_id=self._proactive_model()`, `run_env=None`). Otherwise `provider = ai_connections.preferred(self, person)`;
   when None raise `ai_connections.PersonalAIError("Connect your own Claude Code or Codex in Connect your AI, then
   press Draft a reply again.")`; else `model_id = ai_connections.model_id_for(provider)` and
   `run_env = ai_connections.run_env(self, person, provider)`.
2. Build the same task text `work_case` builds (extract the task-building part of `work_case` into
   `_case_task(case_id, reason)` and use it from both), with this assignment line for a person-started run:
   "<name> asked for a draft reply on this case. Search the product's knowledge, then write one customer-facing
   draft with `draft_reply`, citing the knowledge entries you used. If the knowledge has no answer, write an
   `info_request` draft that asks the customer for what is missing, and say in your summary that no knowledge
   matched. Do not send anything."
3. Run with `ToolContext(origin="draft", actor=f"athena (for {person})", operator=person, case_id=case_id,
   product_id=<the case's product>)`. No change to `tools.py` is needed: an origin that is in neither
   `UNSCOPED_ORIGINS` nor (after plan 010) `OPERATOR_ORIGINS` already gets the scope of `ctx.operator`
   (`src/athena/tools.py:225-230`). Confirm with the scope test below.
4. Record the result like `work_case` does (internal note with the model's summary). Do **not** clear
   `needs_attention` unless a draft was created.
5. One run per case at a time (`self._tasks` key `case:<id>`), and respect `_within_budget`.
6. On `PersonalAIError` or `BrainUnavailable` from the run: use `ai_connections.run_failed(...)` the way
   `runtime.py:510-516` does for chat, so the person gets one friendly line.

Extend `_guarded_run` with optional `model_id` and `run_env` parameters (default: today's behavior) rather than
duplicating it.

**Verify**: new tests in `tests/test_draft_on_demand.py`:
`test_with_no_team_ai_the_draft_runs_on_the_persons_own` (a fake personal provider; pattern:
`tests/test_personal_ai_r4.py`), `test_without_any_ai_the_person_is_told_how_to_connect`,
`test_the_draft_run_sees_only_the_persons_products`, `test_the_background_loop_still_cannot_use_a_personal_model`
(call `work_case` with no team model → no personal run happens).

### Step 2: The routes start it and say what happened

- `POST /api/cases/{case_id}/work`: after the permission and visibility checks, start
  `athena.draft_for(case_id, r.id)` as a task through `_spawn` (so the request returns at once) and answer
  `{"queued": true, "with": "<Team AI | Your Claude Code | Your Codex>"}`; when no AI is available answer
  `{"queued": false, "reason": "<the friendly line>", "connect": "/account/ai"}` with status 200. Keep the audit
  line and add `with=`.
- `POST /ui/cases/{case_id}/work` (console form): do the same instead of only setting `needs_attention`, and
  redirect back with a flash query the template already supports (read how other `/ui/...` routes report errors).

**Verify**: new tests `test_the_work_route_says_which_ai_it_used`, `test_a_viewer_cannot_start_a_draft`.

### Step 3: The button says what it does

`athena-records.js`: rename the button to "Draft a reply"; while busy "Drafting…"; on `queued` show
"Drafting on <with>. The draft appears below and in Approvals in a minute or two." and refresh the case's drafts
every 5 seconds for up to 3 minutes (reuse the page's existing loader; stop when a new pending draft appears); on
`queued: false` show the reason and, when `connect` is present, a button "Connect your AI" that opens
`pageHref('/account/ai')` (import from `./athena-embed.js` as other files do). Remove the sentence "the next cycle
picks it up". In `case.html:6` rename the button to "Draft a reply".

**Verify**: `node --check webui/agentwebui/static/js/athena-records.js`; add one bridge test in
`webui/tests/test_athena.py` that `POST /api/athena/cases/c1/work` is forwarded with the person's session.

### Step 4: Say it in the docs

`docs/BYO_CLAUDE.md:21`: change "Your plan runs only your own chats" to "Your plan runs only what you start
yourself: your chats, and a draft when you press Draft a reply on a case. Background work never uses it."
`docs/PROVIDERS.md` (about line 52) says the same thing in other words: make it say the same. Keep every other
statement about background work.

## Done criteria

- [ ] `tests/test_draft_on_demand.py` has the six named tests and they pass
- [ ] `tests/test_support_loop_e2e.py` (plan 009) and `tests/test_loop_resilience.py` (plan 005) still pass
- [ ] `grep -n "a person's own AI runs only that person's chats" src/athena/brain.py` still matches (guarantee kept)
- [ ] Full console and chat app suites pass (known failure aside); ruff clean
- [ ] `plans/README.md` row updated

## STOP conditions

- Running a personal model needs a change inside `brain.py` or `providers/` beyond passing `run_env`.
- The only way to make the draft run is to let `_dispatch_work` or `work_case` pick a personal model.

## Deploy notes

After deploy, the person with a connected AI opens any case in the chat app, presses **Draft a reply**, and within
two minutes a draft waits in Approvals. That is the first end-to-end proof on production. Products need knowledge
first (plan 018) or the draft will be an information request.

## Maintenance notes

Plan 026 calls `draft_for(..., background=True)` from the loop for tickets the person owns; keep the method's
signature easy to extend. Reviewers: in this plan's diff, nothing in `tick` or `_dispatch_work` should call
`draft_for` yet.
