# Plan 026: Background drafting runs on each ticket owner's own AI

> **Executor instructions**: Read `plans/EXECUTOR.md` first. Follow this plan step by step and run each
> verification. If a STOP condition occurs, stop and report. When done, update this plan's row in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat e867427..HEAD -- src/athena/background.py src/athena/runtime.py src/athena/brain.py src/athena/providers/cli.py src/athena/ai_connections.py src/athena/profile.py`
> Plans 005, 017 and 019 change these files before this plan. Compare the excerpts with the live code and adapt;
> stop only if `draft_for`, `_guarded_run(model_id=, run_env=)` (plan 017) or `assign.py` (plan 019) are missing.

## Status

- **Priority**: P1
- **Effort**: M
- **Risk**: MED (uses people's own subscriptions without a click; guarded by a per-person switch and cap)
- **Depends on**: 005 (start caps, requeue), 017 (running a case on a person's AI), 019 (every ticket has an owner or a suggested one)
- **Category**: direction
- **Planned at**: commit `e867427`, 2026-11-20

## Why this matters

The owner decided on 2026-11-20: **all drafting is done on personal plans.** There is no team AI and there will
not be one. Plan 017 makes a draft appear when someone presses a button; this plan makes drafts appear without a
click: when a ticket is waiting, Athena drafts the reply on the AI of the person who owns that ticket, so the
draft is ready when they open it. Until now the code and the docs promised the opposite ("background work never
uses a personal plan"). That promise is replaced, on purpose, by a narrower one that stays enforced in code:
**a person's AI only ever runs with that person's own sign-in, only for tickets they own, only while they allow
it, and never more than their daily cap.**

## Current state

```python
# src/athena/background.py:27-34   the background modes
Mode = Literal["default", "supervisor_only", "org_api_key", "local_model", "wait_for_engineer"]
MODES: dict[str, str] = { "default": "The configured model runs proactive work (as before)", ... }
# background.py:37-47   MODE_CHOICES: (id, label, sentence) as people see them on Settings → Background
# background.py:123-135 hold(cases): a reason means "don't run the model this tick"
#   supervisor_only -> "supervisor_only"; wait_for_engineer -> self._wait(cases); org_api_key -> budget check
```

```python
# src/athena/brain.py:144-148 (Brain.run)
"""`run_env` is a person's own sign-in (ai_connections.run_env) for a run on their own AI. Without it a
personal model refuses to run, so background work (which never passes one) can't use anyone's plan."""
own = personal_ai.is_personal(model_id)
if own and run_env is None:
    raise BrainUnavailable("a person's own AI runs only that person's chats")

# src/athena/providers/cli.py:114-117
def own_run(self, req: RunRequest) -> None:
    """A person's own AI runs only with that person's sign-in (never the server's, never for background work)."""
    if self.personal and req.env is None:
        raise BrainUnavailable("a person's own AI runs only that person's chats")
```

Both checks are mechanical: a personal model needs that person's `run_env`. They stay. What changes is who may
ask for a `run_env`.

- `src/athena/ai_connections.py`: `preferred(athena, user_id)` → `"claude-code" | "codex" | None` (`:320-327`);
  `model_id_for(provider)` (`:138`); `run_env(athena, user_id, provider)` (`:398-429`) builds the environment from
  the person's stored sign-in and raises `PersonalAIError` with a friendly line when it cannot (not connected,
  token unreadable, signed out, turned off by an Admin); `note_problem(athena, user_id, provider, words)` (`:441`)
  records a problem shown on the person's "Connect your AI" page; the module docstring (`:1-5`) says "background
  work never uses it".
- After plan 017: `Athena.draft_for(case_id, person)` runs one case as a person, and `_guarded_run` accepts
  `model_id` and `run_env`. After plan 005: `_dispatch_work` skips cases nobody is waiting on, starts at most
  `proactive.max_starts_per_tick` per tick and `max_starts_per_hour` per hour, and a `BrainUnavailable` puts the
  case back in the queue. After plan 019: an unowned waiting ticket has `kv("suggested_owner", case.id)` =
  `{"user", "wait", "at"}` (suggest mode; read it with `assign.suggested_owner(athena, case)`, which drops a stale
  one) or an assignee (assign mode).
- `src/athena/profile.py`: a person's settings (`Profile` dataclass, `:70-98`; `daily_send_cap: int = 50` at `:87`
  is the pattern for a per-person cap; `update_profile` validates fields at `:219-241` and `_clean` per key at `:568`).
- Person-facing pages: `src/athena/web/personal_ai.py` and `src/athena/web/templates/_ai_cards.html`
  ("Connect your AI"); Admin page: Settings → Background (`src/athena/web/background.py`).
- Runs are recorded in `agent_runs` with `origin` and `model` (`personal:claude-code` / `personal:codex`).
- Documents that state the old promise: `docs/BYO_CLAUDE.md:20,29` ("Athena never runs one person's plan for
  other people's work, and background work never uses a personal plan"), `docs/PROVIDERS.md:52-54`,
  `docs/PRD.md:313-318`. Each also has a "Terms" paragraph saying the providers' terms govern using a personal
  subscription in a tool like this; that paragraph stays.

## Scope

**In scope**: `src/athena/background.py`, `src/athena/runtime.py` (`_dispatch_work` and one new method),
`src/athena/brain.py` and `src/athena/providers/cli.py` (the two messages and docstrings only),
`src/athena/ai_connections.py` (docstring and one helper), `src/athena/profile.py` (two fields),
`src/athena/web/personal_ai.py` + `templates/_ai_cards.html` (a switch and a usage line),
`src/athena/web/background.py` and its template (the new choice), `src/athena/tools.py` (one condition, step 5),
`docs/BYO_CLAUDE.md`, `docs/PROVIDERS.md`, `docs/PRD.md`, `tests/test_owner_ai_background.py` (create).

**Out of scope**: sign-in flows, the chat app, `src/athena/autosend.py`, anything that would let a run use a
person's AI **without** that person's `run_env` or for a ticket that is not theirs.

## Steps

### Step 1: A fifth background mode

In `background.py` add mode `"owner_ai"`: `MODES["owner_ai"] = "Each ticket is drafted on its owner's own AI
(Claude Code or Codex); tickets whose owner has none wait for a person"`, and a `MODE_CHOICES` entry
`("owner_ai", "Each owner's own AI", "A waiting ticket is drafted on the AI of the person who owns it, within
their daily limit. Nobody's plan is used for someone else's tickets.")`, listed first. `hold()` returns None for
it (the loop runs; step 2 decides per case). `model_id()` is unchanged.

**Verify**: new test `test_owner_ai_is_a_mode_an_admin_can_choose`; existing `tests/test_background.py` passes.

### Step 2: The loop asks "whose ticket is this?"

In `runtime._dispatch_work`, when `self.background.settings().mode == "owner_ai"` (replacing the "is the team
model available" check for this mode only):

```python
def _owner_for(self, case: Case) -> str | None:
    """Whose AI drafts this ticket: its assignee; else the person Athena suggested for it (assign.py); else nobody."""
```

For each queued case (already filtered and capped by plan 005's rules): `person = self._owner_for(case)`; skip
(leave queued, no notice) when there is no person or `not ai_connections.background_ok(self, person)` (step 3);
otherwise start `self.draft_for(case.id, person, background=True)` through `_spawn`. Extend `draft_for` (plan 017)
with `background: bool = False`: when true, the run is on the person's own AI (never the team's), the context keeps
origin `"draft"` and `operator=person` (so the person's scope holds) and carries `extra={"background": True}` (so
tools know nobody asked for it). *(Corrected: origin `"proactive"` is in `tools.UNSCOPED_ORIGINS`, so `tool_scope`
would give the run every product whatever the operator, and the person's own AI would read cases outside their
scope.)* the assignment line reads "This ticket is waiting and
<name> owns it. Write the draft they would send: …", and a `PersonalAIError` is handled by step 4 instead of being
shown to anyone as a chat line. At most **one** background run per person at a time (track in `self._tasks` with a
second key `person:<id>`), so a backlog cannot burn through one person's plan in a minute.

Write `kv("background", "waiting_on")` = `{"no_owner": n, "owner_has_no_ai": {person: n}, "owner_switched_off": {...},
"over_cap": {...}}` each tick, for Health and the weekly message.

**Verify**: new tests `test_a_waiting_ticket_is_drafted_on_its_owners_ai`,
`test_a_ticket_with_no_owner_waits`, `test_a_suggested_owner_counts_as_the_owner`,
`test_one_background_run_per_person_at_a_time`, `test_other_modes_behave_as_before`.

### Step 3: Each person's switch and cap

`profile.py`: add `background_ai: bool = True` ("Athena may draft my waiting tickets on my AI") and
`background_daily_cap: int = 30` (runs per local day, 0–200), validated like `daily_send_cap`. The default is on:
that is the owner's decision; each person can turn it off for themselves.

`ai_connections.background_ok(athena, user_id) -> bool`: the person has a usable connection (`preferred(...)` is
not None), `background_ai` is true, and today's background runs for them (a per-day counter in
`kv("background_runs", f"{user_id}:{local date}")`; `agent_runs` can't tell these runs apart, their origin is `draft`) are below their cap. Update the module docstring to the new
promise (quote it from "Why this matters").

On "Connect your AI" (`_ai_cards.html` + `personal_ai.py`): a switch "Draft my waiting tickets on my AI", the cap
field, and one line "Today: N background drafts on your <Claude Code | Codex> (limit M)". Saving goes through
`update_profile` for the signed-in person only.

**Verify**: new tests `test_switching_it_off_stops_background_runs_for_that_person`,
`test_the_daily_cap_is_respected`, `test_a_person_changes_only_their_own_switch`.

### Step 4: A broken sign-in pauses that person, quietly

When a background run raises `PersonalAIError` (expired token, signed out) or `BrainUnavailable` for a person:
call `ai_connections.note_problem(...)` with the friendly text, set `kv("background_paused", person)` =
`{"since": iso, "why": text}`, put the case back in the queue (plan 005's behavior), and tell **that person** once
per day ("Athena couldn't use your <AI> for your waiting tickets: <why>. Reconnect it in Connect your AI.") with
`owner_sla.send_private`, falling back to their bell. *(The bell is derived from records
(`notifications.py`), with no way to push an item: a small source there shows the paused marker; outside this list,
its own commit.)* `background_ok` returns False while paused; a successful
test or reconnect on the "Connect your AI" page clears the marker (hook where `ai.connected` / `ai.tested` is
audited in `ai_connections.py`). No team-channel notice, and the case's failure counter is not touched.

**Verify**: new tests `test_an_expired_sign_in_pauses_only_that_person`, `test_reconnecting_resumes`.

### Step 5: Keep "who asked" honest for auto-send

Plan 020 marks a draft `requested_by` when a person asked for it. A background draft is not asked for by anyone,
even though its context names the owner: in the `draft_reply` tool, do not set `requested_by` when
`ctx.extra.get("background")` (the existing condition, `ctx.operator or ctx.origin != "proactive"`, stays for every
other run). *(Corrected: plan 020 landed; with step 2's origin `draft` the old wording would mark every background
draft as requested.)*

**Verify**: new test `test_a_background_draft_is_not_marked_as_requested`.

### Step 6: Say the new promise everywhere the old one was

- `brain.py` and `providers/cli.py`: the refusal text becomes "a person's own AI runs only with that person's own
  sign-in"; docstrings say who may pass one: their chats, a draft they start, and, in `owner_ai` mode, background
  drafts for tickets they own while their switch is on.
- `docs/BYO_CLAUDE.md` (the sentence at line 20 and the "Compliance" paragraph at line 29), `docs/PROVIDERS.md:52-54`,
  `docs/PRD.md:313-318`: replace "background work never uses a personal plan" with the new promise, add "This is the
  Background mode *Each owner's own AI*; an Admin chooses it in Settings → Background, and each person can switch
  it off for themselves", and keep the existing "Terms" paragraphs word for word, adding one sentence: "Choosing
  this mode is the Admin's decision and responsibility under those terms."

Also outside the list, found on the base: `tests/test_personal_ai_r4.py:267,270` match the old refusal text (update the
match, keep the test); the same promise is stated in `brain.py`'s class docstring, `acp/server.py:232` (the chat
model menu's description), `web/templates/setup_claude.html:70`, `web/templates/people_person.html:336`,
`web/templates/settings_background.html:9`, and `webui/agentwebui/static/guide/overview.md:78` (the chat app: out of
scope, report it). Settings → Background shows a mode's line only through `web/static/config.css`'s per-mode
selectors, so the new mode needs its row there too.

**Verify**: `grep -rn "never uses a personal" docs src/athena` → no match;
`grep -n "Terms" docs/BYO_CLAUDE.md docs/PROVIDERS.md` still matches.

## Done criteria

- [ ] `tests/test_owner_ai_background.py` has the twelve tests named in the steps, plus the two below, and they pass
- [ ] A test proves the mechanical guarantee: a personal model with `run_env=None` still refuses
      (`test_a_personal_model_never_runs_without_its_persons_sign_in`), and a run for person A's ticket is never
      started with person B's `run_env` (`test_nobodys_plan_runs_someone_elses_ticket`)
- [ ] `tests/test_draft_on_demand.py`, `tests/test_loop_resilience.py`, `tests/test_support_loop_e2e.py` pass
- [ ] Full console suite passes; ruff clean; `plans/README.md` row updated

## STOP conditions

- Starting a background run needs a person's sign-in to be read anywhere except `ai_connections.run_env`.
- The only way to draft an unowned ticket is to pick an arbitrary person's AI (it must wait instead).
- `draft_for` from plan 017 cannot be reused without duplicating `_guarded_run`.

## Deploy notes

1. Tell the team first: from this deploy, Athena drafts each person's waiting tickets on their own Claude or Codex,
   up to 30 a day, and each of them can switch it off or change the limit on **Connect your AI**.
2. Then set Settings → Background to **Each owner's own AI**.
3. Tickets need owners for this to do anything: plan 019 must be suggesting or assigning, and people need working
   hours and a connected AI (3 of 7 had one on 2026-11-20). Health's "waiting on" numbers show what is blocking.

## Maintenance notes

The per-person cap protects subscription limits; watch `agent_runs` for `personal:%` failures that look like rate
limits and lower the default if they appear. If a team AI is ever added, the other modes still work unchanged.
Reviewers: read every call to `run_env` and confirm the `user_id` passed is the ticket's owner or the person
making the request, never anyone else.
