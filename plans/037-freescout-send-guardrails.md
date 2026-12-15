# Plan 037: send guardrails for the FreeScout API connector

> **Executor instructions**: Read `plans/EXECUTOR.md` first. The spec is GitHub issue #65 and its "Done when" list.
> New checks that change what customers receive are behind `features.helpdesk_send_guard` (off). Plan branches do not
> edit `plans/README.md` (see PROGRESS.md).

## Status

- **Priority**: P1 (the API key can post as anyone in any mailbox)
- **Effort**: M
- **Risk**: MED (changes the send path; every new check refuses rather than sends)
- **Depends on**: 013 (outbound statuses), 025 (`save_draft`)
- **Category**: safety
- **Planned at**: commit `03961d4`, 2026-12-07

## Why this matters

The FreeScout API connector (`type: freescout`) posts with one API key that can write to every mailbox, as any user.
Before this plan it posted the draft text as raw HTML, to whatever conversation the case pointed at, without looking
at the conversation's state, and a lost answer (a timeout after FreeScout took the reply) could lead to the same reply
twice.

## What was built

Settings on the connector (no flag; unset means unchanged):

- `send_mailboxes`: the mailbox ids replies may go to. Checked against the conversation read live before posting, so a
  conversation moved out of the list after intake is refused too. `save_draft` refuses the same conversations.
- `sending: off`: no reply is posted; intake, sync and helpdesk drafts keep working.
- `unmapped_sender`: `fallback` (default) or `refuse`, used with the flag (below).
- `allow_http` (an Admin's: athena.yaml, or the API for an Admin; `connector_store.FORBIDDEN_FROM_API`): `http://`
  addresses are refused without it.

Behind `features.helpdesk_send_guard`:

- Live state check before posting: gone (404/410), a FreeScout draft, deleted, spam, closed, or in a mailbox this
  connection does not bring in. Each refusal names its reason.
- Lost answers: a timeout, read/write error or 5xx after the post re-reads the conversation. If the reply is there it
  is `sent` (no second post); otherwise the outbound is `unknown`, the draft `failed`, the team gets a
  `delivery_unknown` notice, and nothing retries it.
- Duplicate check on any re-send: when a reply on this case ended `failed` or `unknown` earlier, the connector looks
  for a published reply with the same words since then (2 minutes' clock skew) and refuses instead of posting. This
  covers re-sending the same revision and approving a new draft with the same words, with or without a teammate's
  reply in between.
- Sender: the reply goes out as the approver's FreeScout user when Athena knows it (`helpdesk.freescout_user_id`) and
  that user can open the mailbox (their own FreeScout connection's mailboxes, else `GET /api/mailboxes?userId=`).
  Otherwise `unmapped_sender` decides. The `dispatch.sent` audit names `sent_as` (and `sender_note` on a fallback).

Always on:

- Draft text is HTML-escaped (`<br>` for line breaks) in `deliver` and `save_draft`.
- `http://` refused unless `allow_http`; redirects are not followed on posts.
- `freescout_get_conversation` output is marked untrusted (top level and per customer thread), with script and style
  content removed.

A refusal is not a failure: `dispatch.py` sets the outbound `refused`, puts the draft back to `pending`, withdraws this
revision's approvals (so it can be approved again), adds an internal note on the case and audits `dispatch.refused`.
A refused re-send keeps the earlier `failed`/`unknown` status so later sends still run the duplicate check.

## Files

`connectors/base.py` (`SendRefused`, `DeliveryUnknown`), `connectors/freescout.py`, `dispatch.py`, `config.py`
(flag + needs), `connector_forms.py`, `web/connections.py`, `web/templates/connections_freescout.html`,
`docs/CONNECTORS.md`, `db.py` (status comment only), `tests/test_freescout_send_guard.py`, `tests/test_readiness.py`.

## Done criteria (issue #65)

All nine bullets are covered by `tests/test_freescout_send_guard.py`; see PROGRESS.md for the run.

## Decisions and differences from the issue

- `unmapped_sender` defaults to `fallback`, so turning the flag on does not stop replies from people without a mapped
  FreeScout user.
- `save_draft` checks `send_mailboxes` only; the flag's state checks and `sending: off` do not apply to helpdesk drafts
  (a draft is not a send).
- A duplicate found on re-send is refused (back to review with the reason), not marked `sent`.
- With `sending: off`, policy acknowledgments are refused too and wait as pending drafts.
- An unconfirmed send leaves the draft `failed` and the outbound `unknown` (the supervisor already turns stale
  `sending` rows into `unknown`).
- `freescout_mcp` is unchanged.

## Deploy notes

Set `send_mailboxes` before anything else; turn `helpdesk_send_guard` on after mapping people to FreeScout users.
