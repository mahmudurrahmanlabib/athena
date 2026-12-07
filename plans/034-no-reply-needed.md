# Plan 034: "No reply needed": Athena proposes closing spam and other messages that need no answer, and a person approves

> **Executor instructions**: Read `plans/EXECUTOR.md` first. Follow the steps in order and run each step's
> verification before the next. This plan adds a way to close a customer's conversation, so run the whole console
> suite after steps 2 and 4. If a STOP condition occurs, stop and report. When done, update this plan's row in
> `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat 03961d4..HEAD -- src/athena/tools.py src/athena/dispatch.py src/athena/events.py src/athena/owner_sla.py src/athena/config.py src/athena/connectors/freescout.py src/athena/connectors/crisp.py src/athena/automation/levels.py src/athena/feedback/service.py src/athena/overview.py src/athena/web/views_api.py src/athena/web/templates/_draft.html`
>
> **Production runs this branch plus unpushed commits** in `dispatch.py`, `events.py`, `commands.py`, `companions.py`,
> `connectors/chat_bot.py`, `connectors/feeds.py`, `connectors/slack.py` and `web/connections.py`. Changes in those
> files must be a line or two each, so the merge is trivial. This plan touches `dispatch.py` (one condition) and
> `events.py` (one tuple entry) and none of the others.

## Status

- **Priority**: P1 (GitHub issue #56: today spam can only get a customer reply or sit open)
- **Effort**: M
- **Risk**: MEDIUM (it closes conversations in the helpdesk; a person approves every one, and the flag is off)
- **Depends on**: nothing on this branch. Issues #51 (`auto_acknowledge` off by default) and #55 (tag, status and close
  tools on `freescout_mcp`) are open and not on this branch; this plan needs neither.
- **Category**: direction, safety
- **Planned at**: commit `03961d4` (`origin/r11/integration`), 2026-12-07

## Why this matters

A share of what reaches a support inbox needs no answer: spam, marketing mail, bounces, auto-replies, a customer
saying "thanks, bye". Athena has no way to say so. Every outcome a run can end with is either a customer message
(`draft_reply`, `draft_resolution`), a resolution that needs verification evidence and schedules two follow-ups to the
sender (`resolve_case`), or leaving the case open, where the SLA clock nudges people about it and, with
`policy.auto_acknowledge` on, the late acknowledgment is sent to the spammer. People close these by hand in the
helpdesk today.

The fix is a fourth outcome: Athena proposes "no reply needed" with a category and a reason, a person approves or
rejects it on the same approval surfaces as a reply, and approval closes the conversation in the helpdesk and the case
in Athena. Nothing is sent to the customer at any point, and nothing is closed until a person has said yes.

## Current state

Checked against `03961d4`; every claim in issue #56 holds.

- **No "no reply" outcome.** `src/athena/tools.py:639-710` lists every built-in tool. `update_case` says "you cannot
  close cases" (`tools.py:672`, statuses limited to `CASE_STATUSES`, `tools.py:36`). `resolve_case` (`tools.py:544-547`,
  L2) calls `Supervisor.resolve`, which refuses without evidence and schedules `followup_1` and `followup_2` for a
  customer case (`src/athena/supervisor.py:61-87`). The triage hat (`src/athena/skills/hat-01-triage.md`) has no rule
  for noise.
- **Acknowledgments.** `policy.auto_acknowledge` defaults to `True` (`src/athena/config.py:92`). Without `owner_sla` a
  new case is acknowledged at intake, before the model has seen it (`src/athena/events.py:304`). With `owner_sla` the
  late acknowledgment goes when the ticket reaches its target, unless a teammate is writing in the helpdesk or a draft
  of a kind in `CUSTOMER_FACING_KINDS` is pending (`src/athena/owner_sla.py:385-388`, `:448-455`).
- **Drafts and approval.** `Dispatcher.create_draft` (`src/athena/dispatch.py:99-146`), `submit` (`:148-165`: a level
  the policy doesn't hold for a person is executed at once as actor `policy`), `approve` (`:272-311`), `reject`
  (`:325-344`: sets `needs_attention`, adds an internal note with the reviewer's reason, audits `draft.rejected`),
  `execute` (`:387-470`: `kind == "action"` runs `action_executor`, anything else is delivered through the case's
  connector). `Toolbox.execute_approved` (`tools.py:136-153`) runs the tool named in `draft.action` and then sets
  `needs_attention` on the case. A tool with `approved_only=True` is never offered to a model (`tooling.py:38-39`,
  used by `learning.py:355` and `onboarding.py:495`).
- **What sets a pending draft aside.** A new customer message (`events.py:291-297`), a teammate's reply in the
  helpdesk (`events.py:512-517`) and a close in the helpdesk (`events.py:546-549`) supersede pending drafts whose kind
  is in `CUSTOMER_FACING_KINDS` (`events.py:65`). Action drafts are not in it.
- **Levels.** `automation/levels.py:27-31` `DRAFT_DEFAULTS`; `floor()` (`:47-53`) keeps a draft kind that needs a
  person by default at or above `policy.human_approval_from`, whatever a product's override says.
- **Connectors.** `FreeScout` (`type: freescout`, `connectors/freescout.py`) can `deliver`, `assign` (`:525-532`,
  `PUT /api/conversations/{id}` with `byUser` and `assignTo`), `save_draft`; it cannot change a status. `Crisp`
  (`connectors/crisp.py:48-82`, `CrispRest`) can list, read and send; it cannot resolve. `FreeScoutMcp` has no close
  either (issue #55).
- **Helpdesk as the record.** A `case.status.changed` event with closed or spam closes the case
  (`events.py:526-549`, `helpdesk.status_after`); a later customer message reopens a closed case.
- **Review invites.** With `review_prompts` on, every closed customer case gets a review-invite draft
  (`feedback/service.py:161-200`), whatever closed it.
- **The APIs** (read 2026-12-07). FreeScout API & Webhooks module: `PUT /api/conversations/{id}`, body
  `{"byUser": <user id>, "status": "active|pending|closed|spam"}`, `byUser` required when the status changes, answers
  204. Crisp REST v1: `PATCH /v1/website/{website_id}/conversation/{session_id}/state`, body
  `{"state": "pending|unresolved|resolved"}`, open to the plugin tier with the scope `website:conversation:states`.
- **No intake signal for bounces or auto-replies.** No connector passes mail headers on (`grep -ri "auto-submitted"
  src/athena` finds nothing), so there is nothing deterministic to close on yet.

## Scope

**In scope**

- Flag `no_reply_needed`, off by default (`FEATURES`, `FEATURE_NEEDS`).
- `src/athena/no_reply.py` (new): the `propose_no_reply` tool the model can call, the `close_without_reply` tool that
  only runs once a person has approved, the card's words.
- A draft kind `no_reply`: created at L3 or the first level above it that the install's policy holds for a person,
  never executed without a person's recorded approval.
- `close_conversation` on the `freescout` (API) and `crisp` connectors.
- The approval surfaces say what it is: the console card, the JSON views the chat app renders, Overview.
- Tests for both connectors, approve, reject, set aside by a new message, flag off.
- `docs/FEATURES.md`, `docs/CONNECTORS.md`.

**Out of scope** (listed in the report as left out)

- Closing without approval on deterministic intake signals (the issue's optional opt-in). There is no such signal at
  intake today (see Current state); no setting is added, so nothing closes without approval.
- `freescout_mcp` (issue #55 adds its status tools): on that connector approval closes the case in Athena only and
  the note says so.
- FreeScout's `spam` status, tags, blocking or banning senders.
- Changing the default of `policy.auto_acknowledge` (issue #51).
- New wording in the chat bots' and Slack's card headline (`connectors/chat_bot.py`, `connectors/slack.py` are
  production-diverged): they show the kind as `no_reply` and the card's own text.
- The triage hat: its text is sent whatever the flags say, so the rule lives in the tool's description, which the model
  only sees when the flag is on.

## Design decisions

1. **Its own draft kind, not a generic `action`.** `kind="no_reply"` with
   `action={"tool": "close_without_reply", "input": {case_id, category, reason}}`. One entry in
   `events.CUSTOMER_FACING_KINDS` then gives all of: a new customer message sets the proposal aside, a teammate's reply
   sets it aside, a close in the helpdesk sets it aside, and `owner_sla` treats the ticket as handled (no late
   acknowledgment while it waits, nudges go to people who may approve it). One condition in `Dispatcher.execute` routes
   it to the action executor instead of a connector's `deliver`, so there is no code path that could send its text.
2. **A person always decides.** The proposal is created at the lowest level from L3 up that
   `policy.needs_human` holds; if the policy holds none, the tool refuses. `levels.floor` keeps a product from lowering
   it. `close_without_reply` itself checks for a recorded approval of that draft revision by a person and refuses
   without one, so `submit`'s automatic path (actor `policy`) can never close anything.
3. **Approval checks the conversation again.** `close_without_reply` refuses when the customer wrote, or anyone
   replied, after the proposal was made (the poll may be a minute behind). The helpdesk is closed first; if that
   fails the case stays open and the team is told (the dispatcher's usual `delivery_failed` notice).
4. **Rejecting means "write a reply".** `Dispatcher.reject` already wakes the case with the reviewer's reason.
   `propose_no_reply` refuses to propose again until the customer writes again.
5. **Closed, not resolved.** Status `closed`, no `learning_pending`, pending jobs cancelled, pending reply drafts set
   aside, `case.meta["no_reply"]` records category, reason, who approved and where it was closed. Review invites skip
   such a case.
6. **Categories**: `spam`, `marketing`, `bounce`, `auto_reply`, `customer_ended` (the issue's list).

## Steps

### Step 1 — the flag and the kind

- `src/athena/config.py`: `"no_reply_needed"` in `FEATURES` and `FEATURE_NEEDS` (`()`).
- `src/athena/automation/levels.py`: `"no_reply": Level.CUSTOMER` in `DRAFT_DEFAULTS`.
- `src/athena/events.py`: `"no_reply"` in `CUSTOMER_FACING_KINDS`, with a comment saying why a kind that sends nothing
  is in it.
- `src/athena/dispatch.py`: in `execute`, `kind in ("action", "no_reply")` runs the action executor.

**Verify**: `pytest -q tests/test_dispatch.py tests/test_helpdesk_truth_r10.py tests/test_owner_sla_r10.py` pass
unchanged.

### Step 2 — `src/athena/no_reply.py` and the tools

- `tools(athena)` returns `[]` with the flag off, else:
  - `propose_no_reply` (`Level.DIAGNOSE`, like `draft_reply`): input `case_id`, `category` (enum), `reason`. Refuses
    for a case that is not a customer case, is resolved or closed, has no customer message, or whose last proposal a
    person rejected since the customer last wrote. Creates and submits the `no_reply` draft; the body is the card
    (category, reason, what Approve and Reject do). Not the customer's message: the card body also goes to team chat
    channels, which carry no customer details (`Dispatcher.case_brief`); the card links to the case. Audits
    `no_reply.proposed`.
  - `close_without_reply` (`Level.CUSTOMER`, `approved_only=True`): the checks of decisions 2 and 3, then the
    connector's `close_conversation` when it has one, then the local close of decision 5. Audits
    `case.closed_without_reply`.
- `src/athena/tools.py`: `_builtin_tools` adds `no_reply.tools(athena)`; `execute_approved` no longer flags a case
  the approved action just closed (a closed case has nothing left to work).

**Verify**: new tests in `tests/test_no_reply_needed.py` for proposing, approving on the fake channel, rejecting,
the flag off; whole console suite.

### Step 3 — the helpdesks

- `connectors/freescout.py`: `FreeScout.close_conversation(thread_ref, *, by=None)`: `PUT /api/conversations/{id}`
  with `{"byUser": …, "status": "closed"}`, as the approver's FreeScout user when Athena knows it
  (`helpdesk.freescout_user_id`), else the connector's `user_id`.
- `connectors/crisp.py`: `CrispRest.resolve(session_id)` (`PATCH …/state`, `{"state": "resolved"}`) and
  `Crisp.close_conversation`.

**Verify**: tests with `FakeFreeScout` (extended in the new test file to accept the `PUT`) and a fake Crisp: one
`PUT`/`PATCH`, no `POST` of a thread or message, the case closed; a failing helpdesk leaves the case open.

### Step 4 — what people see, and what follows a close

- `src/athena/overview.py`: `KIND_WORDS["no_reply"]`; the draft's title is "No reply needed: <category>".
- `src/athena/web/views_api.py`: the same title in `draft_json`; `NOUNS`; `case.closed_without_reply` in the recent
  activity words.
- `src/athena/web/templates/_draft.html`: for a `no_reply` draft the label is "No reply needed", the text is shown,
  not edited, the button reads "Approve r1 and close without a reply", the reject box says Athena will draft a reply.
- `src/athena/morning.py`, `src/athena/goals.py`: the kind's words.
- `src/athena/feedback/service.py`: a case closed without a reply is skipped for review invites
  (`reason="closed without a reply"`).
- Docs.

**Verify**: tests for the card (console HTML and `/api/…` JSON), the SLA acknowledgment held while a proposal waits,
no review invite; whole console suite; `ruff check src tests webui`.

## Done criteria

- [x] Flag off: `propose_no_reply` and `close_without_reply` are not registered; the suite passes unchanged
- [x] Flag on: a spam case gets one pending `no_reply` draft showing the category and the reason; no job is scheduled
      and no late acknowledgment goes while it waits
- [x] Approving closes the conversation in FreeScout (API) or Crisp and the case in Athena; no thread or message is
      posted; `case.closed_without_reply` is audited
- [x] Rejecting leaves the case open and flagged, and Athena cannot propose again until the customer writes
- [x] A new customer message, a teammate's reply or a helpdesk close sets a waiting proposal aside
- [x] A policy that lets L3 run on its own still leaves the proposal waiting for a person
- [x] Approval reads FreeScout or Crisp live first; a customer message or teammate reply the poll hasn't brought in
      yet, or a failed read, leaves everything open and flagged (review finding)
- [x] A proposal can't be edited (`Dispatcher.edit` refuses kind `no_reply`; approving sends nothing, so edited text
      would be lost) (review finding)
- [x] `pytest -q -n auto` and `ruff check src tests webui` clean

## STOP conditions

- Making the card or the close work needs more than a line or two in a production-diverged file.
- Any existing test can only pass by lowering an approval level or by letting a `no_reply` draft run as `policy`.
- The FreeScout or Crisp route differs from what Current state records.

## Deploy notes

- Off until `features: {no_reply_needed: true}` in `athena.yaml`, then restart.
- Crisp: the plugin token needs the scope `website:conversation:states`; without it approval fails with Crisp's
  error and the case stays open. If the Crisp site asks visitors to rate a resolved chat, a resolved spam chat gets
  that prompt from Crisp (Athena sends nothing).
- FreeScout: closing is done as the approver's FreeScout user when Athena knows it, else as the connector's
  `user_id`; FreeScout sends the customer nothing on a status change.
- Without `owner_sla`, a new case is still acknowledged at intake when `policy.auto_acknowledge` is on, before Athena
  can judge it. Set `policy.auto_acknowledge: false` (issue #51) so spam gets no acknowledgment.
- First check after turning it on: one real spam ticket, read the card, approve, confirm the FreeScout conversation
  is closed with no new thread, and that the case shows "Closed without a reply".

## Maintenance notes

- `close_without_reply` must stay `approved_only` and must keep its own check for a person's approval; it is the last
  line if a policy or a product level is ever set so that L3 runs on its own.
- A connector gains the helpdesk close by adding `async def close_conversation(thread_ref, *, by=None)`; nothing
  else changes. `freescout_mcp` gets it with issue #55.
- A deterministic "close without approval" (bounces, `Auto-Submitted`) needs a connector to pass those headers on
  first, and its own setting, default off; it must never use the model's category.
