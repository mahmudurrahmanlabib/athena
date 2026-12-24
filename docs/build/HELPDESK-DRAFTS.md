# Athena's drafts inside the FreeScout ticket (plan 025, design)

Written 2026-11-24 from FreeScout's API documentation and FreeScout's open source code. Nothing was called on a real
FreeScout. The prototype is behind `features.helpdesk_drafts`, which is **off** and is not turned on anywhere.

The idea: when Athena drafts a reply for a FreeScout ticket, the draft also waits in that ticket as a FreeScout draft
reply written as the ticket's owner. The owner edits and sends it where they already work. Athena learns it was sent
from the sync it already has. Athena keeps the ticket's state; FreeScout keeps its content.

**Sources.** In the answers, *(docs)* is FreeScout's API documentation, https://api-docs.freescout.net/ (section
"Threads → Create Thread"). *(source)* is FreeScout's own code on GitHub,
https://github.com/freescout-help-desk/freescout (branch `master`): `app/Http/Controllers/ConversationsController.php`,
`app/Thread.php` and `resources/views/conversations/partials/thread.blade.php`. **Unverified** marks what neither
source shows. The API & Webhooks module itself is a paid, closed module, so how it handles `state: draft` is only what
its documentation says. The FreeScout version on support.wedevs.com may differ from `master`.

## 1. The request that creates a draft

`POST /api/conversations/{conversationId}/threads` with the header `X-FreeScout-API-Key` *(docs)*. The fields:

| Field | What the docs say | What Athena sends |
|---|---|---|
| `type` | "Thread type: customer (customer reply), message (user reply), note (user note)." | `message` |
| `text` | "The message text." | the draft, line breaks as `<br>` (as `deliver` does) |
| `user` | "ID of the user who is adding the thread (required if thread 'type' is 'message' or 'note')." | the owner's FreeScout user id |
| `state` | "Thread state: draft, published (default)." | `draft` |
| `status` | "Conversation status: active, pending, closed." | **not sent**, so the ticket's status doesn't change |
| `imported` | "When imported is set to 'true', no outgoing emails or notifications will be generated." | not sent (see the live test) |

It answers `201 Created` with the new thread's id in the `Resource-ID` header ("Response will contain either `Location`
header or `Resource-ID` header") and no body *(docs)*. The prototype returns that id, or None if the header is missing.

There is **no endpoint to update or delete a thread** *(docs: the Threads section has only Create Thread)*. This was
already found in `docs/build/R10-CHECKS.md` §1.

Unverified: that the API module creates no email or notification for a `state: draft` thread. The docs imply it (a
draft isn't sent) but don't say it. This is the first thing the live test checks.

## 2. Who sees the draft, and does it collide with a draft someone has open?

- **Everyone who can see the conversation sees it** *(source)*. The conversation page loads every thread with no filter
  on its author (`$threads = $conversation->threads()->orderBy('created_at', 'desc')->get();`). A draft thread shows
  as the author's name with `[Draft]` and **Edit** and **Discard** buttons, with no check on who is looking.
- **Anyone who can see the conversation can edit or discard it** *(source)*. Saving someone else's draft records
  `edited_by_user_id` and keeps its author. Discarding a thread draft checks only that the person can view the
  conversation.
- **It doesn't overwrite anything** *(source)*. The editor saves into an existing draft only when it is given that
  draft's `thread_id`. A draft created through the API is a separate thread. If the owner already had their own draft
  open, the ticket now shows two drafts: theirs and Athena's. Nothing is lost, but it can confuse.
- Unverified: whether FreeScout's "Drafts" folder and the "someone is replying" indicator count a draft created
  through the API.

## 3. Athena revises its draft: what happens to the first one?

FreeScout can't change or delete the first draft (§1), so every option leaves it in the ticket.

| Option | For | Against |
|---|---|---|
| A. Never push a second draft while the customer is still waiting (**the prototype**) | One Athena draft per ticket per wait. Nobody can send a stale one by mistake, because there isn't a second | The FreeScout draft can be older than the latest revision in Athena |
| B. Push a new one whose first line says "Replaces the earlier draft" | The newest is in FreeScout | Two or more drafts pile up in the ticket. The customer gets that line if someone forgets to remove it. Sending the old one by mistake is easy |
| C. Push again only when the first was discarded | Never two Athena drafts at once | Needs a read of the conversation before each push |

**"Discarded" is visible through the API** *(source)*: Discard deletes the thread row (`$thread->deleteThread()`), so
the stored thread id is missing from the conversation's threads on the next read. "Sent" is visible too: sending a
draft publishes **the same thread** (`$thread = Thread::find($request->thread_id)` … `$thread->state =
Thread::STATE_PUBLISHED`), so the id stays.

Recommendation: A now, and C in the full build. The customer's next message starts a new wait, and that wait gets a new
draft.

## 4. How does Athena learn the draft was used?

- **Sent** (the owner pressed Send, with or without edits). This is the published reply event Athena already ingests
  (`case.reply.sent`, without text). Its `external_message_id` is the draft's own thread id (§3), so Athena can tell
  "sent from Athena's draft" from "another reply" by matching the stored id. The prototype records
  `meta["helpdesk_outcome"] = "sent"` on the Athena draft it sets aside, as for any reply made in FreeScout. The
  id match is for the full build.
- **Discarded**: the thread id is gone from the conversation (§3). This needs one read during the sync the poll
  already does. Not in the prototype.
- **Sent as written vs. sent after edits, without storing the reply's text: yes.** When the poll reads the
  conversation it has the published thread's body in memory (the same read `rest_turns` uses). The connector can
  compare it right there with the Athena draft's body, which Athena already keeps because it is Athena's own text
  (`difflib.SequenceMatcher(...).ratio()` on the plain text). It puts only the number (for example `similarity: 0.97`)
  in the event and then drops the text. The team's reply text is never stored, so the STOP condition doesn't apply. Not
  in the prototype.

## 5. Which approval level is this?

- **Saving the draft in the ticket is L2** (`Level.TEMPLATED`: internal work visible to the team). Precedent: a
  person's own FreeScout tool `save_draft` is offered at L2 (`freescout_people.py` `SERVER_TOOLS` and its tool list:
  "a draft only: they send it from FreeScout themselves"). The customer sees nothing and nothing is emailed (to be
  confirmed by the live test).
- **The customer-facing approval becomes pressing Send in FreeScout.** A human, the ticket's owner, reads the reply
  and sends it. This meets "a human approves anything customer-facing". The Athena draft keeps its L3 level and its
  approval in Athena.
- What changes: a send from FreeScout skips Athena's checks at send time. Those are scope, the "already answered"
  check (`Dispatcher._already_answered`), the auto-send guards and the audit of who approved. The audit trail shows
  `draft.saved_in_helpdesk`, then `case.replied_in_helpdesk` with who sent it, but no Athena approval. The owner
  decides whether this counts (see "Owner decisions").

## 6. Failure modes

| Failure | What the prototype does |
|---|---|
| FreeScout unreachable or erroring | Audits `draft.helpdesk_save_failed` (the error, never the text) and lets go of its claim on this wait. The draft carries on in Athena. The next draft for the same wait tries again. No retry loop |
| The ticket has no owner | Nothing is pushed and nothing is audited (the normal case for an unassigned ticket) |
| The owner has no FreeScout user mapped (`helpdesk.freescout_user_id`: their own FreeScout connection, else the same email in FreeScout's user list) | Nothing is pushed. Audits `draft.helpdesk_save_skipped` so an Admin can see whom to connect |
| The conversation is closed | Nothing is pushed: a closed case in Athena is closed in FreeScout (round 10). Unverified: whether FreeScout would reopen a closed conversation for a draft created through the API |
| Two Athena drafts race | The wait is claimed in `case.meta["helpdesk_draft"]` before the call, so in one process only one is pushed. Two processes (`athena serve` and `athena acp`) could both read before either writes. The full build should claim with a unique row (for example a key-value insert that fails on a duplicate) |
| The draft goes out on its own (auto-send scheduled it) | Not pushed: a reply Athena is about to send must not also wait in the ticket |
| The reply repeats a list from an internal note (`meta.internal_list`, flag `internal_quote_lists`) | Not pushed: sent from FreeScout, it would skip the "Repeats a list from an internal note" line a reviewer sees in Athena. Audits `draft.helpdesk_save_skipped` (reason `internal_list`) once per draft. A later plain draft for the same wait is pushed as usual |

Found while designing, and needed before the flag goes on:

- **The SLA would hold off.** `rest_turns` and `drafting()` treat a draft by any user except Athena's own as "someone is
  drafting". Athena's draft is written as the owner, so `drafting_by` becomes the owner's name and `owner_sla` stops
  nudging, even the "Approve the draft" nudge. The full build must ignore Athena's own helpdesk drafts there. It can do
  this the way `holding_ids` ignores Athena's acknowledgments: by the stored thread id.
- **Two answers.** If someone approves the draft in Athena, Athena sends it. The FreeScout draft stays and can't be
  deleted, so the owner could send it again later. This is the main risk (see "Owner decisions").

## Recommended design

1. Flag `helpdesk_drafts`, FreeScout API connector only (`connector:freescout`).
2. A reply-type draft (reply, info request, resolution) that goes to reviewers and isn't scheduled for auto-send is
   saved in its ticket with `state: draft` and `user: <owner's FreeScout id>`, with no `status`. This is L2.
3. Once per customer wait: no second draft while the customer still waits, unless the first was discarded (option C).
4. Athena's Approvals view shows "waiting in FreeScout" on such drafts. Approving there is replaced by "Open in
   FreeScout", so there is one place to send.
5. The poll matches the published thread id to the stored one and records `sent`, with a similarity number computed in
   memory, never the text. A missing thread id records `discarded`.
6. `drafting()` ignores Athena's own helpdesk drafts, so SLA nudges keep working.
7. The claim per wait is a unique row, so two processes can't both push.
8. Failures are audited and never block the Athena draft. The weekly digest (plan 024) counts drafts used in FreeScout.

## Live test before the flag goes on (five minutes, one internal test conversation)

On a conversation whose "customer" is a team mailbox, owned by a teammate with a known FreeScout user:

1. Create the draft with the request in §1. Expect `201` with `Resource-ID`, and **no email at the customer
   address**. If an email arrives, stop: the flag stays off. (Retest with `imported: true` only if the owner agrees.)
2. Open the conversation as the owner: the draft shows as theirs with `[Draft]`, Edit and Discard. The conversation's
   status hasn't changed.
3. Open it as another agent: note whether they see it too (§2 says they will).
4. Press Send as the owner: the customer address gets the reply once. `GET /api/conversations/{id}?embed=threads`
   shows the **same thread id**, now `state: published`, created by the owner.
5. Create a second draft and press Discard: its thread id is gone from the same read.
6. Note whether "Drafts" counts and the "is replying" indicator show the draft created through the API.

## Owner decisions needed

1. Does pressing Send in FreeScout count as the human approval of a reply Athena drafted, without an approval in
   Athena?
2. Once a draft also waits in FreeScout, should approving it in Athena be replaced by "Open in FreeScout"? The other
   choice is to let both stay and accept that a stale FreeScout draft can be sent after Athena sent the reply.
3. Writing a draft into a teammate's ticket as them is a new write in FreeScout. It goes beyond the replies and
   assignments allowed so far. Is it allowed?
4. Should Athena ever remove a draft it put there? Its own draft, through freescout-mcp's `discard_draft`, which is a
   deletion and today classed "never". Or should it always leave that to people?
5. Which ticket to use for the live test, and who runs it.
