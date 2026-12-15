# Round 10 checks (WP0)

Done on 2026-11-18 from the docs and with read-only calls to the live FreeScout (support.wedevs.com) through Athena's own connector. Nothing was written to FreeScout or Crisp.

## 1. Can FreeScout's API create a draft as a given user?

**Yes, according to the API docs** (api-docs.freescout.net, "Create Thread"). The product owner chose to skip the live test.

- `POST /api/conversations/{id}/threads` accepts:
  - `state`: `draft` or `published` (the default)
  - `user`: the id of the agent adding the thread (required for `message` and `note`)
  - `imported: true`: no emails or notifications
- There is no endpoint to update or delete a thread. A draft Athena saves through the API can't be revised in place; a new revision has to be a new draft. Revising or discarding a draft needs freescout-mcp (`save_draft` with `thread_id`, `discard_draft`).
- **WP7 consequence:** save drafts with `state: draft` and `user: <owner's FreeScout id>`. Test it on a ticket the product owner names before turning `helpdesk_drafts` on.

## 2. Does Crisp give an operator their own API token?

**No.** Crisp's docs (docs.crisp.chat, REST API authentication) list two token types:

- **Website token:** "Only workspace owners can generate, regenerate, or revoke tokens." A non-owner operator can't get one.
- **Plugin token:** needs a separate Crisp Marketplace developer account and a production token request.
- The `user` tier "is not intended for public use".
- A message sent with a plugin or website token can carry `user: {nickname, avatar}`, so a reply can *show* a teammate's name. It isn't tied to their operator account.
- Operator replies arrive as `message:received` (`from: "operator"`, including `type: "note"`), and resolve/unresolve arrives as `session:set_state`.

**Decision (product owner, 2026-11-18): "We will revamp Crisp later."** Per-person Crisp keys and Crisp reply/status intake are out of this round. Only the Crisp link (WP2) stays.

## 3. Webhooks

- FreeScout's API docs list webhook events: `convo.created`, `convo.assigned`, `convo.status`, `convo.customer.reply.created`, `convo.agent.reply.created`, `convo.note.created`, `convo.moved`, `convo.deleted`, `customer.created`, `customer.updated`. Webhooks are created with `POST /api/webhooks` (`url`, `events`).
- On support.wedevs.com, `GET /api/webhooks` answers **405** (method not allowed), so the existing webhooks can't be listed from the API. Creating one would be a change in FreeScout and needs the product owner's go-ahead.
- **WP1 consequence:** Athena's `/webhooks/freescout` already accepts any of these events. Whatever the event, it reads the conversation with its threads and reports everything new. Polling stays the default, with a nightly catch-up check.
- To turn webhooks on later, register `https://athena.flywp.dev/webhooks/freescout` for `convo.customer.reply.created`, `convo.agent.reply.created`, `convo.status` and `convo.assigned` (with the connector's `webhook_secret` sent as `X-Athena-Secret`).

## 4. Baseline: last 30 days, every mailbox the API key sees

Computed from FreeScout's own data on 2026-11-18. It covers conversations created since 2026-10-19 with status active, pending or closed.

| Measure | Value |
|---|---|
| Conversations | 3,624 (22 mailboxes; biggest: 12 → 694, 7 → 526, 13 → 518, 15 → 390, 9 → 343, 11 → 331) |
| With at least one published agent reply | 708 |
| Without an agent reply | 2,916 (includes notifications, spam-like mail and conversations closed without a reply) |
| Median first response (answered ones) | **740 min (12.3 h)** |
| 90th percentile first response | 2,982 min (~50 h) |
| Answered within 30 min | **22.9 %** |
| Closed | 2,400 |
| Median time to close | **13.4 h** |
| FreeScout users | 75 |

**Replies per person (30 days):** Mahfuz I 349 · Anower H 344 · Mazharul I 183 · Sazzat H 152 · Jahidul H 104 · Mahmudur L 53 · Al-Ehsan P 11 · 7 others ≤ 3.

**Median first response by who answered first (min):** Mahfuz I 124 · Anower H 475 · Mahmudur L 843 · Jahidul H 1,009 · Sazzat H 1,010 · Mazharul I 1,281.

These are the numbers round 10's targets are measured against. Athena's own figures were wrong until WP1, because no team reply was ever recorded.

## 5. Link shapes

- **FreeScout:** `https://support.wedevs.com/conversation/{id}` is FreeScout's standard conversation page. It redirects to `/login` when not signed in, so a signed-in teammate lands on the ticket. The id is `thread_ref`. People see the conversation's `number`, which WP1 now stores as `cases.external_number`.
- **Crisp:** `https://app.crisp.chat/website/{website_id}/inbox/{session_id}/`. This isn't in Crisp's API docs; it is the address the Crisp app uses. `session_id` is `thread_ref` and `website_id` is the connector setting.
