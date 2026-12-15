# Plan 023: Athena shows only what can work on this install, and says what each thing is waiting for

> **Executor instructions**: Read `plans/EXECUTOR.md` first. Follow this plan step by step and run each
> verification. If a STOP condition occurs, stop and report. When done, update this plan's row in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat e867427..HEAD -- src/athena/config.py src/athena/health.py src/athena/agent_setup.py src/athena/riskflags.py src/athena/techwatch src/athena/feedback/service.py docs/FEATURES.md docs/PRD.md deploy/wedevs.example.yaml`

## Status

- **Priority**: P3
- **Effort**: M
- **Risk**: LOW
- **Depends on**: 004 (both touch `src/athena/riskflags.py`), 012 (private notices use its outbox indirectly)
- **Category**: direction
- **Planned at**: commit `e867427`, 2026-11-20

## Why this matters

The owner said the system felt overwhelming. Sixteen feature flags are on in production, and about half cannot do
anything there: they need the team's AI (off), knowledge (none), sent drafts (none) or a connector that is not
configured. Their pages and menu entries are still shown, empty. Some notices meant for one Lead are posted to the
whole team channel because of five stale TODO notes, and two documentation files tell operators things that are
no longer true (one recommends the provider the owner banned). This plan gives each feature a list of what it
needs, hides or labels what is not ready, sends Lead-only notices privately, and corrects the docs.

## Current state

```python
# src/athena/config.py:150-183
# Features still being rolled out. Each is off until `features: {name: true}` in athena.yaml.
FEATURES: dict[str, str] = {
    "slack_bot": "Slack bot connector (type: slack): ...",
    "crisp_history": "Crisp conversation-history and private-note tools, and the catch-up poll",
    "docs_drafts": "Docs gap detection (internal cases with a docs draft) and the open_docs_pr tool (draft PRs only)",
    "edit_learning": "Learning from reviewers' edits: ...",
    "csat_survey": "One-question satisfaction survey after a verified resolution, ...",
    "voice_of_customer": "Weekly voice-of-the-customer report per product",
    "review_prompts": "Review (Trustpilot) invite drafts for every eligible customer when a case closes",
    "auto_send": "...",
    ...
}
# config.py:377   def feature(self, name) -> bool: True when on; raises for a name that is not in FEATURES
```

What each needs, from reading the code:

| Feature | Needs | Where it shows |
|---|---|---|
| `voice_of_customer` | cases with a triage category (set by the AI): `src/athena/feedback/voc.py:39` | weekly report |
| `csat_survey` | a verified resolution with evidence: `src/athena/feedback/service.py:79` | survey sends |
| `review_prompts` | `feedback.reviews.invite_url` (empty by default, `config.py:224`); production skipped 76 invites for this reason | invite drafts |
| `docs_drafts` | category or root cause on cases (`src/athena/docsgap.py:83-86`), and knowledge | internal cases |
| `edit_learning` | sent drafts that were edited | style profiles |
| `auto_send` | drafts, product and person opt-in | auto-sends |
| `crisp_history` | a Crisp connector | tools |
| `slack_bot`, `mattermost_bot` | a connector of that type | bots |
| `n8n_tools` | at least one n8n tool row | tools |
| `hybrid_search` | knowledge | search |

- `src/athena/health.py:52-55` only warns about unknown feature names and gated connectors.
- `src/athena/agent_setup.py:40-42`: each person's first-day steps start with Crisp
  (`STEPS = ("crisp", "claude", "hours", "slack")`, `WITH_FREESCOUT = ("crisp", "freescout", "claude", "hours", "slack")`)
  although Crisp is deferred and no Crisp connector exists on the install.
- Five TODO notes say a notice should go privately to the Lead "once Hello Athena DMs exist":
  `src/athena/riskflags.py:184`, `src/athena/techwatch/reports.py:123`, `src/athena/techwatch/runner.py:332`,
  `src/athena/feedback/service.py:145,196`. That private path now exists:
  `await owner_sla.send_private(athena, user_id, text, rows=None) -> bool` (`src/athena/owner_sla.py:612`), and
  `ownership.owner_now(athena, product_id) -> (person | None, on_call: bool)` (`src/athena/ownership.py:48-53`).
- Docs: `docs/FEATURES.md:409` and `docs/PRD.md:97` say there is no crawler (`src/athena/crawl.py` exists);
  `deploy/wedevs.example.yaml:14-15` configures OpenRouter, which the owner has ruled out.
- The console's feature list page: find it with `grep -rn "FEATURES" src/athena/web/*.py`.

## Scope

**In scope**: `src/athena/config.py` (a `FEATURE_NEEDS` table and a `readiness` function, or a new
`src/athena/readiness.py`), `src/athena/health.py`, the console page that lists features (and its template),
`src/athena/agent_setup.py`, the five TODO sites, `src/athena/docsgap.py`, `src/athena/learning.py`,
`src/athena/feedback/voc.py` and `src/athena/feedback/service.py` (an early return in each one's tick or `enabled`
only), `docs/FEATURES.md`, `docs/PRD.md`, `deploy/wedevs.example.yaml`, `tests/test_agent_onboarding.py`,
`tests/test_readiness.py` (create).

**Out of scope**: removing flags or their checks; the chat app's navigation (it reads what Athena reports: expose
readiness on the endpoint the chat app's Athena tab already reads for its menu only if that endpoint exists and
the change is one field).

## Steps

### Step 1: Say what each feature needs

Add `FEATURE_NEEDS: dict[str, tuple[str, ...]]` next to `FEATURES`, using the vocabulary
`"team_ai"`, `"knowledge"`, `"sent_drafts"`, `"connector:<type>"`, `"setting:<dotted.path>"`, `"n8n_tool"`; fill it
from the table above (verify each row against the cited code first; correct the table where the code disagrees).
Add `readiness(athena) -> dict[str, dict]`: for every feature that is on, `{"ready": bool, "waiting_for": [plain
words]}`. Plain words: "the team's AI", "knowledge for at least one product", "a first approved reply",
"a Crisp connection", "a review link (feedback.reviews.invite_url)", "an n8n workflow tool".

**Verify**: `tests/test_readiness.py`: an install with every flag on and nothing configured reports each feature's
missing needs; adding the need flips it to ready (one test per kind of need).

### Step 2: Show it

- Health (`health.collect`): one informational row per on-but-not-ready feature: "<feature> is on but waiting for
  <words>". Never a failure.
- The features page: group into "Working", "On, waiting for something" (with the words) and "Off".
- Per-tick routines of a not-ready feature should not run: where a feature's `tick` is called in
  `runtime.tick` this file is out of scope; instead, inside each feature's own `tick`/`enabled` property
  (`feedback`, `docs_gaps`, `learning`, `voc`), return early when `readiness` says not ready, and cache readiness
  for 5 minutes (`kv` or an in-memory timestamp) so it is not recomputed every tick.

**Verify**: new tests `test_health_lists_features_that_are_waiting`,
`test_review_invites_are_not_attempted_without_a_link` (no `review_invite.skipped` audit rows are written).

### Step 3: First-day steps match the install

`agent_setup.py`: build the step list from what exists: include `"crisp"` only when a Crisp connector is
configured, `"slack"` only when a Slack or Mattermost bot is, `"freescout"` as today. The order the owner decided
is FreeScout → Crisp → AI (Claude or Codex) → hours.

**Verify**: existing tests (`tests/test_agent_onboarding.py`) updated for the new order; new test
`test_no_crisp_step_without_a_crisp_connection`.

### Step 4: Lead-only notices go to the Lead

At each of the five TODO sites: find the person with `ownership.owner_now(athena, product_id)`; when there is one
and `await owner_sla.send_private(athena, person.id, text)` returns True, do not post to the team channel;
otherwise fall back to today's `notify_team`. Remove the TODO lines.

**Verify**: new tests (one per site is not needed: two are enough) `test_a_risk_flag_notice_goes_to_the_lead_privately`,
`test_without_a_reachable_lead_the_team_channel_is_used`.

### Step 5: Correct the docs

`docs/FEATURES.md:409` and `docs/PRD.md:97`: the crawler exists (name the file and the page caps).
`deploy/wedevs.example.yaml`: replace the OpenRouter model block with the supervisor-only setting and a comment
that each person connects their own AI and an optional team model can be an Anthropic API key.

**Verify**: `grep -rn "openrouter" deploy/wedevs.example.yaml` → no match.

## Done criteria

- [ ] `tests/test_readiness.py` and the named tests pass; full console suite passes; ruff clean
- [ ] `grep -rn "once Hello Athena DMs exist" src/athena` → no match
- [ ] `plans/README.md` row updated

## STOP conditions

- A feature's real requirement cannot be decided from code (list it as "unknown" in your report; do not guess).
- Returning early from a feature's tick changes behavior for an install where it works today (the existing tests
  for that feature must stay green without edits).

## Deploy notes

After deploy, Settings → Features on production should show a short "Working" list and a longer "waiting for"
list. Consider turning off the flags that will not be used soon (Crisp history, Slack, Mattermost) so the list is
shorter still.

## Maintenance notes

Every new feature flag gets a `FEATURE_NEEDS` entry in the same commit; a test asserts the two tables have the
same keys.
