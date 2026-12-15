# Plan 025 (design and prototype): Athena's drafts appear inside the FreeScout ticket

> **Executor instructions**: Read `plans/EXECUTOR.md` first. This is a design-and-prototype plan: its product is a
> written design, a prototype behind a flag that is off, and a list of answered questions. Do not turn the flag on
> anywhere. If a STOP condition occurs, stop and report. When done, update this plan's row in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat e867427..HEAD -- src/athena/connectors/freescout.py src/athena/dispatch.py docs/build/R10-CHECKS.md`

## Status

- **Priority**: P3
- **Effort**: M (design + prototype); the full build is a later plan
- **Risk**: MED (writes into the team's helpdesk; FreeScout's API cannot edit or delete a thread)
- **Depends on**: 017, 018 (drafts must exist and be grounded first)
- **Category**: direction
- **Planned at**: commit `e867427`, 2026-11-20

## Why this matters

The owner decided the team works in FreeScout and Athena should not become a second helpdesk: Athena keeps a
ticket's state, FreeScout keeps its content. Today a reviewer must open Athena to see and approve a draft. If the
draft were waiting in the FreeScout ticket itself, as a FreeScout draft reply owned by the ticket's assignee, the
reviewer would edit and send it where they already work, and Athena would notice the published reply through the
sync it already has. This was planned as "WP7" of round 10 and not built.

## Current state

- The plan of record, `docs/build/R10-CHECKS.md:9-14`: create the thread with `state: draft` and
  `user: <owner's FreeScout user id>`, behind a flag `helpdesk_drafts`; FreeScout's API cannot update or delete a
  thread; a live test was called for and the owner chose to skip it and trust the API documentation.
- `src/athena/config.py:152-183`: there is no `helpdesk_drafts` flag in `FEATURES`.
- `src/athena/connectors/freescout.py:511-522` `deliver(...)` posts a **published** reply only. `:524-531`
  `assign(thread_ref, fs_user)` exists. `:108` already recognises FreeScout drafts when reading a conversation
  (the field used for "someone is drafting": `drafting_by` / `helpdesk_draft_by`).
- The other connector type, `freescout_mcp` (`freescout.py:685-689`), can save a draft but only after approval in
  Athena.
- A person's own FreeScout tools already save drafts at level 2: `src/athena/freescout_people.py:23,721`
  (`save_draft`), which is the precedent for "a draft in the helpdesk is not a send".
- When a teammate publishes a reply in FreeScout, Athena records it and sets pending Athena drafts on that case
  aside (`src/athena/events.py:376-384`; changelog line "publishing in FreeScout sets Athena's pending drafts
  aside").
- Mapping an Athena person to their FreeScout user: `helpdesk.freescout_user_id(athena.db, connector_name, user_id)`
  (`src/athena/helpdesk.py`).
- The owner's rule: Athena never deletes or changes anything in FreeScout beyond what is explicitly allowed;
  allowed writes so far are sending approved replies and assigning on "Take it".

## Scope

**In scope**: `docs/build/HELPDESK-DRAFTS.md` (create: the design), `src/athena/connectors/freescout.py` (one new
method `save_draft`, unused unless the flag is on), `src/athena/config.py` (the flag, off; when plan 023's `FEATURE_NEEDS` table exists, add
`"helpdesk_drafts": ("connector:freescout",)` in the same commit), a prototype call site
in `src/athena/dispatch.py` `create_draft` guarded by the flag, `src/athena/events.py` (`_on_team_reply`, lines
376-384: one line that records `helpdesk_outcome`), `tests/test_helpdesk_drafts.py` (create; against
the fake FreeScout in the tests).

**Out of scope**: turning the flag on; any call to the real FreeScout; removing Athena's own approval flow.

## Steps

### Step 1: Answer the open questions in writing

In `docs/build/HELPDESK-DRAFTS.md`, answer each with evidence (FreeScout API documentation quotes with their
address, or the fake's behavior where the docs are silent, clearly marked as unverified):

1. The exact request to create a draft thread on a conversation (endpoint, fields `type`, `state`, `user`, `text`,
   `status`) and what it returns.
2. Who can see a draft thread created through the API, and does it block or overwrite a draft the agent already
   has open in the FreeScout editor?
3. Since a thread cannot be updated or deleted: what happens to the first draft when Athena revises its draft
   (customer wrote again, knowledge changed)? Options to compare: never push a second one; push a new one with a
   first line "Replaces the earlier draft"; push only when the first was discarded (is "discarded" visible through
   the API?).
4. How does Athena learn the draft was used: the published reply event (already ingested) versus the draft being
   discarded. Can Athena tell "sent as written" from "sent after edits" **without storing the reply text**
   (compare in memory at ingest time and store only a similarity number)?
5. Which approval level is this? Argue from the existing precedent (a person's `save_draft` is level 2) and the
   rule "a human approves anything customer-facing": the human approval becomes pressing Send in FreeScout.
6. Failure modes: FreeScout unreachable, the assignee has no FreeScout user mapped, the conversation is closed,
   two Athena drafts race.

End the document with a recommended design in at most 15 lines, the list of what must be verified on a real
FreeScout before the flag is turned on (a five-minute test on one internal test conversation), and the owner
decisions needed.

### Step 2: The prototype

- `FreeScout.save_draft(self, thread_ref: str, body: str, *, user: int | None) -> str | None`: creates the draft
  thread per step 1's answer, returns the new thread id or None.
- Flag `helpdesk_drafts` in `FEATURES` (off), described as "Athena's customer-facing drafts are also saved as a
  draft reply in the helpdesk ticket (FreeScout), for the ticket's owner".
- In `dispatch.create_draft`: when the flag is on, the draft is customer-facing, the case came from a `freescout`
  connector, the case has an owner whose FreeScout user is known, and no helpdesk draft was pushed for this case's
  current wait: call `save_draft`, store `meta["helpdesk_draft"] = {"thread": id, "at": iso}` and audit
  `draft.saved_in_helpdesk`. Failures are audited (`draft.helpdesk_save_failed`) and never block the Athena draft.
- When the team's published reply is ingested, mark the Athena draft `superseded` as today and record
  `meta["helpdesk_outcome"] = "sent"`.

**Verify**: `tests/test_helpdesk_drafts.py`: `test_flag_off_changes_nothing`,
`test_a_draft_is_saved_for_the_owner_in_freescout_once_per_wait`,
`test_no_owner_or_no_mapping_means_no_helpdesk_draft`, `test_a_failed_save_does_not_block_the_athena_draft`,
`test_a_published_reply_closes_the_loop`.

## Done criteria

- [ ] `docs/build/HELPDESK-DRAFTS.md` answers the six questions, marks unverified answers, and ends with the
      recommendation, the live-test checklist and the owner decisions
- [ ] The five tests pass with the flag on in the test and the default suite unchanged with it off
- [ ] `grep -n "helpdesk_drafts" src/athena/example_config.yaml deploy/` → not enabled anywhere
- [ ] Full console suite passes; ruff clean; `plans/README.md` row updated

## STOP conditions

- FreeScout's documentation shows the API cannot create a draft thread at all (then the design document's
  recommendation is "not feasible through the API; alternatives: a private note containing the draft, or the
  freescout-mcp route" and no prototype is written).
- The only way to know a draft was used is to store the team's reply text.

## Deploy notes

None: the flag stays off. Turning it on is an owner decision after the five-minute live test described in the
design document.

## Maintenance notes

If this ships, plan 024's weekly message should count "drafts used in FreeScout", and Athena's own Approvals view
should say "also waiting in FreeScout" on such drafts so nobody approves the same reply in both places.
