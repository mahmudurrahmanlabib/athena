# Plan 035: An outside agent finds a case by its helpdesk ticket and hands over its investigation as a draft for approval

> **Executor instructions**: Read `plans/EXECUTOR.md` first. Follow the steps in order and run each step's
> verification before the next. This plan adds two tools to the remote MCP server and changes how every surface
> shows a draft's evidence; run the whole console suite after the last step. If a STOP condition occurs, stop and
> report. When done, add this plan's row to `plans/PROGRESS.md`.
>
> **Drift check (run first)**: `git diff --stat 03961d4..HEAD -- src/athena/remote_mcp.py src/athena/tools.py src/athena/dispatch.py src/athena/config.py src/athena/web/views_api.py src/athena/web/templates/_draft.html webui/agentwebui/static/js/athena-kit.js tests/test_remote_mcp.py`

## Status

- **Issue**: #58 (context only: #55, #56, both still open)
- **Priority**: P1 (the support team's triage skills hand their result to Athena through it)
- **Effort**: M
- **Risk**: MEDIUM (a new way to put a customer-facing draft in front of a reviewer; no new way to send one)
- **Depends on**: `remote_mcp` (and so `accounts`)
- **Category**: direction, security
- **Planned at**: commit `03961d4` (`r11/integration`), 2026-12-07

## Why this matters

The support team's Claude Code triage skills investigate a ticket in depth (knowledge base, past tickets, GitHub,
Slack, product code, the admin panel) and write a checked draft with an internal assessment. They should hand that
result to Athena, so the support person reviews and approves in one place and Athena sends. Two things stop that
today: an agent that starts from a FreeScout ticket number, a conversation id or a Crisp session id cannot look the
case up, and the assessment it can attach to a draft is one paragraph and a list of plain strings.

## Current state (each claim in the issue, checked on `03961d4`)

- `src/athena/remote_mcp.py:267-294`: the tools are `my_queue`, `get_case`, `search_knowledge`, `search_cases`,
  `my_goals` (everyone), `add_note`, `draft_issue` (not read-only people) and `draft_reply`, `approve_draft`
  (reviewers). **True.** The endpoint exists only with `remote_mcp` and `accounts` on (`web/app.py:167`).
- `remote_mcp.py:339-362` `my_queue`: the caller's open cases that are theirs, waiting for a person or flagged, at
  most 50, with no ticket number. **True.**
- `get_case` takes an Athena `case_id` (`tools.py:433`); `search_cases` reads resolved and closed cases only
  (`tools.py:436-446`). **True.** Nothing looks a case up by `Case.thread_ref` or `Case.external_number`.
- `draft_reply` (`tools.py:515-529`, schema `:671-676`): evidence is declared as a list of strings. **True, with
  one detail the issue missed**: `_validate` (`tools.py:178-198`) only checks that it is a list, so other items are
  stored as they come and every surface then prints them with `str()`.
- `/api/events` (`web/app.py:208-211`) creates cases and messages, never drafts. **True.**
- `add_note` writes an internal `Message` only (`tools.py:501-506`). **True.**
- No "no reply needed" outcome anywhere (`grep -rn no_reply src/athena` is empty). **True**; #56 is not built.
- The gate a remote `draft_reply` already passes, which this plan reuses unchanged: `Toolbox.call`
  (`tools.py:72-123`) checks the case against the caller's scope, refuses read-only people and roles that do not work
  cases (`_chat_refusal`), applies the product's level for the tool, and `draft_reply` then creates an L3 draft with
  `meta.requested_by` and submits it to reviewers. Auto-send holds every draft a person wrote or asked for
  (`autosend.py:246-250`).
- Where a draft's evidence is shown or read: the console card `web/templates/_draft.html:11` (Approvals and the case
  page), the chat app's `Sources` in `webui/agentwebui/static/js/athena-kit.js:303-325` fed by
  `web/views_api.py` `draft_json` (`:344`) or, on the case page, by `Dispatcher.describe` (`dispatch.py:515-529`);
  and as text in `views_api.py:293,337`, `autosend.py:200,326`, `docsgap.py:63`. Chat connectors do not show evidence.

## Scope

**In scope**: new `src/athena/investigations.py`; `src/athena/remote_mcp.py`; `src/athena/web/remote_mcp.py` (the
consent page lists the person's tools); `src/athena/config.py` (flag); `src/athena/tools.py` (`draft_reply` carries
the hand-over's details into the draft: two lines); `src/athena/dispatch.py` (`describe` and `_headline` say it came
from an outside agent: two small edits); `src/athena/web/views_api.py`, `src/athena/autosend.py`,
`src/athena/docsgap.py` (evidence as text); `src/athena/web/templates/_draft.html`;
`webui/agentwebui/static/js/athena-kit.js`; new `tests/test_external_investigation.py`; `docs/` where the remote MCP
tools are listed; this plan and `plans/PROGRESS.md`.

**Out of scope** (left for later, see "Left out"): the "no reply needed" proposal (#56 is not built), a matching
HTTP endpoint, writing the assessment back into the helpdesk (#55), applying suggested tags or actions.

## Design

- **Flag**: `external_investigation`, off by default, needs `feature:remote_mcp`. With it off the remote MCP offers
  exactly today's tools.
- **Who**: reviewers only (the same test as `draft_reply`: the role holds "Approves customer replies"), so never a
  Viewer. Every call runs as the token's owner: their scope (`scope_for`), their role's permissions, their level.
- **`find_case`**: by `ticket_number` (`Case.external_number`), `conversation_id` or `session_id` (`Case.thread_ref`),
  optionally narrowed to one `connector` (its name or type). Any status, open ones first, at most 5. A case outside
  the caller's scope reads as "no case", in the same words as a ticket Athena never saw, and is audited
  (`refused: scope`).
- **`submit_investigation`**: the case (by `case_id`, or by the same ticket fields), `summary`, `body`, and
  optionally `subject`, `kind` (`reply` | `info_request`), `evidence` (strings, or `{claim, source, link, checked}`),
  `confidence` (0–1), `unconfirmed`, `suggested_tags`, `suggested_actions`. It runs `draft_reply` through
  `Toolbox.call` as the person, so the gate is the same code as any remote draft; the hand-over's details travel in
  `ToolContext.extra` and land in `Draft.meta["investigation"]`
  (`{id, source: "external_agent", submitted_by, client_id, client, at, unconfirmed, suggested_tags,
  suggested_actions}`). `Draft.created_by` is the person, so `draft.created` and `investigation.submitted` in the
  audit log carry their id.
- **Nothing an agent sends is acted on.** Tags and actions are suggestions shown to the reviewer; nothing applies
  them. A `link` is kept only when it is an http(s) address. Every text is cut to a fixed length and shown escaped.
- **One tightening** (not in the issue): `approve_draft` over the remote MCP refuses a draft that carries
  `meta.investigation`. The agent that wrote it holds the same token, so without this it could approve its own
  hand-over and no person would have read it. Approving in the console, the chat app or a team channel is unchanged.
- **Evidence**: `Draft.evidence` holds strings and `{claim, source, link, checked}` items. `investigations.py` has the
  one reader (`evidence_text`, `evidence_view`) every surface uses.

## Steps

### Step 1: flag and `investigations.py`

Add `external_investigation` to `FEATURES` and `FEATURE_NEEDS` (`("feature:remote_mcp",)`). New module with
`clean_evidence`, `evidence_text`, `evidence_view`, `find`, `submit`, the two input schemas and descriptions.

**Verify**: `tests/test_external_investigation.py` unit tests for evidence (strings kept, items normalised, a
`javascript:` link dropped, long text cut).

### Step 2: the two tools on the remote MCP

`remote_mcp.py`: `INVESTIGATION_TOOLS`, `tools_for(p, athena)` adds them for reviewers when the flag is on,
`tool_schema`, `call_tool` (audits `mcp.tool` with `refused` when a call is refused), `approve_draft` refuses a
hand-over, `my_queue` marks one. `tools.py` `draft_reply`: `meta` gains `ctx.extra["investigation"]`.

**Verify**: tests named in "Done criteria" pass; `tests/test_remote_mcp.py` passes unchanged (flag off).

### Step 3: every surface shows both kinds of evidence and marks the hand-over

`_draft.html`, `views_api.draft_json`, `Dispatcher.describe` / `_headline`, `athena-kit.js` (`Sources`, `DraftCard`),
and the three places that read evidence as text.

**Verify**: a test renders `/approvals` and `/api/approvals` for a hand-over and for an old string-only draft;
`node --check webui/agentwebui/static/js/athena-kit.js`.

### Step 4: docs, progress, full suites

**Verify**: `pytest -q -n auto` (baseline plus the new tests), `ruff check src tests webui`, the chat app suite.

## Done criteria

- [x] With the flag off: the remote MCP lists today's nine tools and refuses the two new ones
- [x] `test_an_agent_finds_a_case_by_its_freescout_ticket_number` (also by conversation id and Crisp session id)
- [x] `test_a_case_outside_the_callers_scope_is_not_found_and_the_refusal_is_audited`
- [x] `test_a_viewer_is_refused_and_the_refusal_is_audited`
- [x] `test_a_submission_appears_as_a_pending_draft_with_its_assessment` (console card and `/api/approvals`)
- [x] `test_a_submission_for_an_unknown_ticket_gives_a_clear_error`
- [x] `test_a_submission_is_never_sent_before_a_person_approves` and `..._follows_the_same_gate_as_any_draft`
- [x] `test_the_agent_cannot_approve_its_own_submission_over_mcp`
- [x] Full console suite: baseline plus new tests; `ruff` clean; chat app suite unchanged

## STOP conditions

- A test can only pass by lowering a draft's level or by skipping `Toolbox.call`.
- Showing the hand-over needs more than a few lines in `dispatch.py` (production carries unpushed changes there).

## Left out

- **"No reply needed" proposal** (issue: "flows into the outcome from #56"): #56 is not built, so there is no outcome
  to flow into and no connector can close a ticket yet (#55). `submit_investigation` always carries a draft.
- **A matching HTTP endpoint**: outside agents connect through the remote MCP; the logic is in `investigations.py`,
  so an endpoint is a thin route when one is needed.
- **Writing the assessment into the helpdesk as a note** (#55), and **applying** suggested tags or actions.
- `draft_reply`'s own schema still says evidence is strings, so Athena's own model keeps writing strings.

## Deploy notes

Off until `features: {external_investigation: true}` in `athena.yaml` (with `accounts` and `remote_mcp`). After
turning it on, each person reconnects nothing: their Claude lists the two new tools on its next `tools/list`.
One check by hand: from a connected Claude Code, `find_case` a test FreeScout ticket by its number, submit an
investigation, see it under Approvals marked "External agent", and approve it there.

## Maintenance notes

- `investigations.evidence_view` is the only place that knows the two shapes of an evidence item; a new surface
  calls it instead of `str()`.
- A draft with `meta.investigation` keeps it through edits (`Dispatcher.edit` copies `meta`), so an edited hand-over
  is still marked and still cannot be approved over the remote MCP.
