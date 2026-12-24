# Changelog

## Unreleased

### FreeScout: the ticket's status and tags after a reply (issue 178)

- **`status_after_reply`** on the `freescout` connector: `active` (the default, as before) or `pending`, for replies, follow-ups and resolutions. A question to the customer still leaves the ticket pending, an acknowledgment active.
- **Close on send.** `draft_reply` takes `close_ticket: true` when the connection has `allow_close_on_send: true` (off by default); the draft card says "Closes the ticket after sending", and the case closes on the next poll. Without the setting the draft says closing on send is off. Only a reply, follow-up or resolution can close the ticket. The draft records which FreeScout messages its writer was shown (`ticket_seen`), never filled in from what the case holds later: the case record a run Athena starts gives the model (the newest 30 messages; a customer message older than those means nothing read from it may close the ticket), and every `get_case` made in the same run or chat turn. `get_case` returns a `read_marker`, which agents, MCP callers (remote MCP, `athena mcp-serve`) and later chat turns pass to `draft_reply` or `draft_resolution`; Athena keeps what it showed for 7 days. A marker for another case, or an unknown, expired or malformed one, gives no record, and the tool says the ticket won't close. Only messages wholly inside a `get_case` answer (cut at 20,000 characters) count; when even the newest is cut there is no marker. A draft queued for approval before its tool runs keeps the record from when it was queued. Edits and ticking "close" keep the first revision's record; it isn't in the content hash. A draft with no record (written before this change, or by a scheduled or release follow-up, a knowledge-base answer or an investigation) never closes. Right before the send Athena reads the conversation: if it holds a customer message or a teammate's reply that isn't in that record (Athena's own replies and notes aside), if the draft has no record, if the conversation is gone or the read fails, or if closing was turned off since the approval, the reply goes out with the usual status and the ticket stays open, with `dispatch.close_skipped` and a timeline line saying why. No clock is compared. A customer message that arrives in the moment between that read and the posted reply is still closed over (docs/CONNECTORS.md says so).
- **Tags.** `draft_reply` takes `tags_add` and `tags_remove` when the connection has `allow_tags_on_send: true` (off by default; without it the draft says changing tags on send is off, and no tag endpoint is called): only tags FreeScout already has, further limited by `tag_prefixes`; anything else is refused with the closest existing names, a name with a comma is refused in words, and Athena never creates a tag. At most 10 tags a list, 100 characters a tag.
- **Every ticket change waits for a person, whatever the policy.** A draft that closes the ticket or adds or removes tags is never sent on the policy alone, even where the policy sends replies itself: it is held for a reviewer (`draft.held_for_person`, or `autosend.held`, reason `changes_ticket`, naming the change), and the send refuses it without a person's approval of that revision. Plain replies and the connection's `status_after_reply` are not held.
- **Tags come after the send.** The reply is posted and recorded exactly as before (one `dispatch.sent`, with the tags still due as `tags_pending`), then Athena merges the tags with the ticket's own in a second step of at most 30 seconds, with its own audit line (`dispatch.tags_set` or `dispatch.tags_failed`, both with the list read and the list written) and timeline line. A write that fails after it left (a timeout, a dropped connection, any 5xx) is checked by reading the tags again; when that fails too, or doesn't say, the record says the tags may not have changed. Only a tag list FreeScout gives is trusted, and only when every entry is a tag with a name: a conversation without one is asked about with `GET /api/tags?conversationId=`, and counts as untagged only when FreeScout counts 0 and lists no tag; otherwise the tags are left alone with "FreeScout didn't say which tags are on the ticket". A cancelled step is recorded, and the supervisor records one that never finished. A tag failure never fails, repeats or re-opens the send, and the tags are never retried. A tag someone adds in FreeScout between Athena's read and write is lost: FreeScout replaces the whole list.
- Reviewers change the close and the tags with the words, in the console and the chat app; that makes a new revision, and both are part of the content hash. Saving new words keeps the checked tags without asking FreeScout; new tags are refused while FreeScout's tag list can't be read.
- **Every approval shows it.** The ticket line is on the console and chat app drafts, the Slack, Mattermost, Telegram and Discord cards (above the reviewer note, so a long note never cuts it off; a card that can't show the whole line as it is, cut or masked (a tag that looks like an email address), offers no Approve and points to the console; a draft with only a note and no change keeps Approve), `/approvals`, the terminal's approve menu, Hello Athena's approval tasks, and MCP `my_queue` and `get_case` (`ticket`, `ticket_line`).
- **No close without a record.** `draft_reply` asked to close a ticket without a record of what its writer read (no `read_marker`, an unknown, expired, malformed or another case's one, or a `get_case` answer cut before its newest message) stores no close; the draft and the tool's answer say "Will not close the ticket:" and why. A reviewer can't tick "close" on such a draft either. `get_case` gives a `read_marker` only where the case's connection may close on send, and otherwise answers exactly as before and stores nothing; Athena keeps a case's newest 20 markers and a person's newest 200, and the supervisor clears ones older than 7 days.
- **Controls follow the settings.** The console and chat app drafts offer the "close" box only where closing is on and the draft has a record, and the tag boxes only where tags are on; a change already stored stays editable. With both settings off a draft card and `/api/approvals` are as before. A Hello Athena task for a draft that changes the ticket has no Approve. The read right before a close takes only this conversation with a list of its messages, within 10 seconds, never following a redirect. A stored change Athena can't read counts as none (`dispatch.ticket_unreadable`). Tag errors are redacted before they are cut, so a cut never leaves part of a secret.
- `dispatch.sent` records the status that was set (`ticket_status`, and `ticket_note` when a close didn't happen), and the case timeline says so when it differs from before.
- Settings → Connections → FreeScout has the four settings; `example_config.yaml` and docs/CONNECTORS.md ("The ticket after a reply") describe them.
- **The same over freescout-mcp.** A `freescout_mcp` connector with `send_replies` on (and the server's `send_reply` tool) takes the same four settings, with the same rules: a person approves every change; `send_reply` sets the status in the same call as the reply (`status_after_reply`, `pending` after a question; without the setting the status is left as it is); a close is skipped, with the same reasons, after a live `get_conversation` (up to 500 threads; more than that skips the close) finds a message the writer hadn't read; tags are checked with `list_tags` (the Tags module's own search: a fallback that sees one page, or no Tags module, leaves the tag change out with the reason) and set with `add_tag` / `remove_tag` after the send, which touch only the names given and never the assignee. A server without `list_tags`, `add_tag` or `remove_tag` keeps the close and leaves the tags out. A reply saved as a FreeScout draft (`send_replies` off, or no `send_reply` tool) changes nothing on the ticket: where another connection may change tickets the model's draft says so, where none may the fields aren't offered at all, and an approved change is recorded as skipped. An acknowledgment, the first reply in a person's name included, is sent without a status, so it leaves the status as it is (over the API module it is always `active`). A tag call that fails after it left, or whose answer Athena can't read (one without the `added` or `removed` list freescout-mcp always gives), is recorded as `unsure`.
- **Approved in Athena, not over MCP.** Remote MCP's `approve_draft` refuses a draft that closes the ticket or changes its tags (audited `refused: changes_ticket`) and answers with its link in the console; `my_queue` gives such a draft no `content_hash` and marks it `approve_in_athena` with its `console_url`. Someone outside the case's scope is told "draft not found" and the try is audited `approval.denied` (`out of scope`), as for any draft. `approve_draft`'s description says so only while some connection may change tickets; with every setting off the remote MCP's tool list is as before.
- **The tools are as before while nothing is allowed.** `close_ticket` and `read_marker` are offered only while some connection has `allow_close_on_send` on, `tags_add` and `tags_remove` only while some connection has `allow_tags_on_send` on; with both off everywhere (or no FreeScout connection), every tool's description and schema are as before, and a call passing one of these fields is refused as an unknown field.
- **A cut message isn't read.** A message longer than 6,000 characters is cut in the case record, so such a record gives no `read_marker` ("A message was too long to show whole, so this ticket can't be closed from here.") and a run started from it records nothing to close from. The same goes for a record with any customer message older than the newest 30 it shows, whatever came after it ("This ticket has customer messages older than the ones shown here, so it can't be closed from here. A person can close it in FreeScout."). Older notes, run logs, timeline lines and replies don't block.
- **A customer message outside FreeScout is checked too.** A survey rating or comment given on the survey page, a review opt-out, a verified voice caller's note, a call transcript or a voice callback request has no FreeScout thread (a call carries the voice system's own id, and an event posted without a message id Athena's own `evt_...` id; only a whole-number id that came in through the case's own connection counts as a FreeScout thread), so the draft keeps which of those its writer was shown whole (`ticket_seen_rows`). A `get_case` answer cut before one gives no `read_marker` ("This answer is too long to show every customer message whole, so this ticket can't be closed from here. A person can close it in FreeScout."), and one stored after the read or after the draft skips the close ("the customer sent something outside FreeScout (a rating, a review answer, a call or a caller's note) this reply's writer hadn't read"). Both connectors, every draft path; a draft saved before this change skips the close on any such message. A message stored under a connection's old name counts as outside FreeScout, so its thread is never among those read and the close is skipped. A survey answer or a review opt-out emailed in FreeScout is kept without its thread, as before, so Athena leaves that ticket for a person to close; the close is skipped as "the customer wrote after this reply's writer read the ticket", even when the writer was shown that answer. Only the draft's own case is checked. With closing off a draft stores no record of what it was read from (`ticket_seen` or `ticket_seen_rows`), and nothing is looked at.
- A chat on a model that runs outside Athena (through the run bridge) keeps which messages from outside FreeScout its `get_case` showed, so a draft from the same turn can close.
- **A lost reply is never taken for another one.** A send whose answer was lost (`helpdesk_send_guard`) is matched against the conversation only to a reply that wasn't there before the send and that Athena doesn't already hold on any case of the conversation, so a reply that never landed isn't recorded as sent, tagged or recorded as closing the ticket because an earlier one had the same words.
- **The read before a close is stricter, on both connectors.** It needs at least one thread, each with its id, from this very conversation, within 10 seconds (also over freescout-mcp), and it skips the close when the conversation was merged or deleted, or when a message the writer read is no longer in it, with or without `helpdesk_send_guard`. A read with no answer in time leaves freescout-mcp's session open, so other replies going out on it aren't cut off. When the read lost the session, the reply goes out on a fresh one; if that one can't be opened or has no `send_reply`, nothing is sent and the draft goes back for review, never recorded as "may have been sent". A session that can't open in time leaves no freescout-mcp process running.
- A send that can't be confirmed names the ticket change it carried, in the team's notice and in `dispatch.unknown` (`ticket_change`). Tag names and freescout-mcp's tag answers are redacted before they are cut, and the ticket line on chat cards is masked like the rest of the card. Mattermost checks the ticket line in the summary it shows.
- Settings → Connections → FreeScout → freescout-mcp has the four settings, with "Leave as is" for the status.
- On every connector's settings form, an on/off field now refuses a word that isn't on/off, true/false, yes/no or 1/0, instead of saving it as off.

### The first reply goes out at once, the next one waits for you

- **First reply** (`features: {first_reply: true}`, off by default): a new ticket or chat nobody owns goes to `first_reply.person`, and the customer hears back in their name. An answer that auto-send clears is the first reply; otherwise a short fixed text goes out and the answer waits for approval. `auto_send: {first_reply_only: true}` keeps every later message for a person.
- **Alerts on new messages** (`proactive: {new_message_alerts: true}`, off by default): notice kind `new_message` when a customer writes, comes back or replies again. `threads: false` on a chat connector posts each notice as its own message.
- **Crisp** shows the approver's operator name and photo, records replies teammates send in Crisp, and notices chats they resolve there.
- **Fixed:** the risk flags step no longer fails when the history mentions a case that was deleted.

### Athena can look at web pages (#49, phase 1)

- **A browser next to Athena.** The compose profile `browser` runs Chromium in its own container, set up and tested in Settings → Services → Browser. Off until `features: {browser_tools: true}`. Athena's own install needs no browser.
- **She reads on her own (L1):** `browser_navigate`, `browser_snapshot`, `browser_screenshot`, `browser_wait_for`, `browser_console`, `browser_network`, `browser_close`. **Clicking, typing and choosing wait for approval (L4)**, on the page the reviewer saw or not at all. The card's text can't be edited, because the change wouldn't reach the page.
- **Safe addresses only.** Only http and https; private addresses are refused unless `diagnostics_allow_private_targets` is on; an optional list of allowed sites, for the install and for each product. **Changed:** only Admins can turn `diagnostics_allow_private_targets` on in Settings; Leads could before. The same goes for `browser_tools`.
- **Screenshots stay with the case:** on the case page and the approval card, citable as evidence (`att_…`), only for people who may see the case, never sent to a customer. New table `attachments` (migration `1701_attachments`).
- Not yet: signing in to a site (phase 2).

### Discord: customers' questions become cases, answers go in their thread (#63)

- **A Discord bot connector** (`type: discord`, behind `features: {discord_bot: true}`, off by default) reads only the channels, forums and threads you choose. It asks for new messages and remembers where it got to, so a restart or an edited message never makes a second case. Bots, webhooks and your own team are skipped.
- **Approval cards** with Approve, Reject (with a reason) and Edit in console, in a team channel of their own. Clicks arrive on a connection the bot opens, so no public address is needed. Everyone's role, level and products apply as in the console.
- **Answers go once, in the conversation's own thread**, only after a person approved. There is no automatic acknowledgment. When Discord doesn't confirm a message, a person decides whether to send again.
- **People have a Discord user id** (migration `1302_discord_people`, `discord_user_id` in athena.yaml). Admins set anyone's; a Lead can't set an Admin's. Unmapped people are refused.
- **Settings → Connections → Discord** has the steps, the exact permissions, a channel picker and a test that says what to fix. Notice-only webhooks work as before.
- Text fields on the Connections pages no longer shrink to nothing on phones.

### Global search (#45)

- **One search box on every console page** (⌘K, Ctrl+K or `/`), and in the chat app's ⌘K palette: cases, drafts waiting for approval, knowledge, incidents and engineering issues, grouped, with the matching words highlighted and "Show more" per type. It replaces the top bar's Ask Athena box; asking Athena is its last option.
- **Only what you may open.** Your scope is applied before ranking, paging and snippets. Engineers don't find incidents or drafts without a case. See [Global search](docs/FEATURES.md#global-search).
- **Words stay private:** `POST /api/search`, never logged or audited. The chat app's own chat search now also asks with POST, and a failing embeddings endpoint no longer writes its error text (which can repeat the words) to the log.
- **New index** `search_docs` (migration 1601), filled by database triggers. The first start after the update builds it.
- **New pages:** `/incidents/{id}` and `/knowledge?entry=<id>`.

### Approval cards show confidence and evidence

- **Slack, Mattermost and Telegram cards** now show the draft's confidence and up to five evidence items, checked ones first, then how many more are in the console. Long evidence is cut so the card always arrives with its buttons.
- **Untrusted text:** every evidence field has contact details and keys hidden and markup escaped, can't mention anyone, and a link shows the site it opens. One helper, `src/athena/evidence.py`, does this for every card.
- **Both forms everywhere:** plain lines and `{claim, source, link, checked}` items are read the same way on the cards, in knowledge notes and when a case is resolved.
- **Telegram's Edit in console button** appears only when `web.public_url` is a public web address.

### Automatic acknowledgments are off by default (issue #51)

- **`policy.auto_acknowledge` now defaults to `false`.** A fresh install sends no customer anything a person hasn't read. **If you never set it and relied on the acknowledgment, add `auto_acknowledge: true` under `policy:`** (or tick *Acknowledge new cases* in setup). A value already in `athena.yaml`, or saved in the wizard or in Settings, is kept.
- **What else follows it:** with `owner_sla`, the late acknowledgment and the "still working on it" reply go out only with it on; the warnings to the team are unchanged. With `off_hours`, the acknowledgment at intake needs it; the checked holding reply has its own switch (`off_hours.holding_reply`) and is unchanged.

### FreeScout through freescout-mcp: every page is read (issue #52)

- A folder with more than 50 conversations no longer hides the rest: the poll follows the pages, up to `max_pages` per folder (default 10, at least 4), stops early at a page with nothing new, and goes on from where it stopped when it runs out of pages. The first poll after the upgrade opens every active conversation once.
- One conversation that can't be opened no longer fails the whole poll; it is tried again on the next one.

### FreeScout: work only some people's tickets (issue #57)

- **`assignees: [-1, 12]`** on a `freescout` or `freescout_mcp` connector (also on its page in Settings → Connections) brings in only conversations assigned to these FreeScout user ids, `-1` for unassigned. Without it nothing changes. A ticket that goes to someone else keeps its case, shows the new assignee and is then left alone until it returns.

### FreeScout through freescout-mcp: approved replies can be sent (issue #55)

- **`send_replies: true`** on a `freescout_mcp` connector (a switch in Settings → Connections, off by default) emails an approved reply with freescout-mcp's `send_reply` instead of saving a draft. The server must offer that tool: `FREESCOUT_REPLY_ENABLED=1`, and `FREESCOUT_REPLY_MAILBOXES` for the mailboxes it may reply in. Approvals are unchanged. Messages your levels already let out on their own (follow-ups without approval, holding replies) then reach the customer too; automatic acknowledgments only with `policy.auto_acknowledge: true`.
- **Never twice.** A send freescout-mcp can't confirm (`POSSIBLY SENT:`, a lost connection) ends as `unknown`, the team is told, and that draft is never sent again. A refused send goes back to review.
- **Athena's assessment as a note.** After a sent reply, its summary, confidence and evidence are added as an internal note. A failed note is audited and doesn't fail the reply.
- **`ticket_actions: true`** (off by default) lets Athena propose tags, active or pending, and closing. Each waits for a person's approval (L3).

### What a Lead may change, decided in one place

A Lead never gains an Admin's reach, and never makes a stored secret go to an address an Admin didn't save it at.

- **One rule for every way of saving** (`config_layer.py` `lead_refusal`): section, raw override, secret, reset, item, chat and Team AI are compared as a whole, before and after. The Configuration page's own copies are gone, and a refused raw save keeps what was typed.
- **Now an Admin's to change:** the web address, host and port, the chat app's address, CORS origins and trusted proxies; `features.accounts` and `features.team_scope`; reviewers, by any route; Jev's endpoint and key variable; the provider, endpoint, key and CLI path of every model choice, read as Athena resolves them; a new model choice, unless another choice already has its provider, endpoint, key and CLI path; `diagnostics_allow_private_targets`; the key kept for a model provider that isn't in use; the address of the team's freescout-mcp, where its token and people's own FreeScout sign-ins go (#173), and removing it where `FREESCOUT_MCP_URL` names another address.
- **A Lead's harmless changes go through again:** removing a model, connector or MCP server; saving Team AI on an install whose model came from the setup wizard (the wizard's model and key stay until an Admin saves); moving an item with a new key in the same save; repeating athena.yaml's own values. Secrets that only check what comes in (webhook secrets, Mattermost's command token) no longer hold a connector in place.
- **Who acts is checked when the change is written**, so someone made a Lead, switched off or deleted since a card or page was opened can't finish it as an Admin. That holds for Roles & permissions, sign-in rules, stored connectors, teams and a source's public repository too, and an account that is gone changes none of them. Any change is refused, form or JSON, when its sender was signed out or lost a role, permission or product while it was being sent.
- **Each secret has a variable of its own in `.env`**, its name ending in a hash; two items whose names read the same in capitals no longer share one. Every variable a value names is checked, not only the first.
- **`athena.override.yaml.trusted.json`** records which secret an Admin sends to which address, and which ones a Lead pasted (hashes, no secrets).
- A person's products form is saved whole or not at all.
- **Only Admins and Leads lower the approval level of a destructive tool.** An Engineer or a Viewer with the `settings` permission could take one from L5 to no approval. Now that is refused on Setup → Tools & MCP, in Configuration, from chat and for one product, also when a server's default, its address, `acp_client_mcp_level`, switching per-product levels off or the approval line in `policy` would do it, for every product or for one with a level of its own. A tool that is off keeps its level for this. Raising a level, turning a tool off and tools that aren't destructive stay as they were. The Tools page says so, and Roles & permissions lists it.
- **Only Admins and Leads reduce how many people approve an L5 action.** Someone else with `settings` can't lower or unset `policy.restricted_reviewers`, or turn the pager on, when fewer people would approve than before. Raising the number stays open to them.

**Upgrading:** nothing to do by hand for the settings. Secrets under the old `.env` names keep working and move to their new name when someone next replaces them. The old `trusted.json` isn't read; the next save writes a new one, and until then a Lead may be asked to paste a key again before moving a server. Back up and restore `athena.override.yaml` and its `trusted.json` together: `athena backup` copies both, and if you use the nightly script, install the new one over `/usr/local/sbin/athena-backup`.

### SLA v2: everyone sees the queue, Athena nudges one person at a time (round 10, WP3b)

Revises the owner-first warnings below (not released yet), with the product owner's decisions of 2026-11-19.

- **The clock is real time** from the customer's first unanswered message until anyone replies; shifts don't pause it, and "any update?" doesn't restart it. Athena's own acknowledgments in FreeScout no longer end the wait (`connectors/freescout.py` `holding_ids`).
- **Targets by severity:** urgent 30 min, high 1 h, normal 4 h, low 8 h (`policy.sla_<severity>_minutes`), and **8 h for tickets nobody has rated** (`policy.first_response_minutes`, now 480 by default). Live chats 5 min. A product's own targets still win. `cases.severity_set_by` (migration `1102_severity_rated`) records who rated a ticket: a person, the AI, a risk flag or the helpdesk.
- **Same level (D8):** everyone who works an inbox (the owner, the Leads, the Engineers assigned to it) sees the same **Waiting on us** queue: the Athena home, the bell, the case page, `GET /api/sla/queue`.
- **One person at a time:** 50% and 80% go to the owner, or to Athena's pick (on the inbox, on shift, fewest waiting) with **Take it** (assigns in Athena and in FreeScout, `FreeScout.assign`), **I'm on it** (a claim: nobody else is nudged) and **Not me** (the next pick, at once). Missed: the on-shift people on the inbox; overdue (12 h, or 1.5 × the target): everyone on it; both also in an hourly team digest.
- **Quiet when handled:** an Athena draft waiting turns the nudge into "Approve the draft"; someone drafting in FreeScout (`drafting_by` on the status event, never the text), a ticket waiting on the customer, or a person off shift gets no nudge.
- **No floods:** a backlog message per inbox (5+ past target, at most every 2 h) replaces per-ticket misses; one message per person per 30 min, 10 a day, the rest in their start-of-shift message ("8 waiting in your inboxes: 3 due within the hour…"). People choose on /account: My inboxes, Only my tickets, or Start of shift only.
- **Late acknowledgments (D11):** with `owner_sla` on, nothing is sent the moment a ticket arrives. When it reaches its target and nobody has replied, the acknowledgment goes **as the case owner** (their FreeScout user), and a short "still working on it" reply when overdue (`policy.still_working_template`). Both follow `policy.auto_acknowledge` ("Acknowledge late tickets"); neither counts as a first response. The reference in them is the FreeScout number the customer sees.
- Shadow mode applies the same limits, so `sla.would_warn` counts what people would really get.

### Owner-first SLA warnings, and who replied when (round 10)

- **`features: {owner_sla: true}`** replaces the one-time "SLA risk" team alert. The clock runs while the customer waits on the team (`cases.waiting_since`): any reply, in Athena or in FreeScout, stops it, and a new customer message starts it over.
- **The owner hears first.** At 50% and 80% of the target, privately: the bell (with the clock: "waiting 40 min of 1 h") and a direct message on Slack, Mattermost or Telegram if they said Hello Athena. One message per person per tick lists all their cases, each with its `#12345 ↗`. Their clock counts only their working hours.
- **The team hears once:** when the target is missed, or at the first warning when nobody owns the case. **The Leads hear** when the owner is off shift and the customer has waited 80% of the target in real time (Leads on shift only), and once when a customer case stays unowned for `policy.unassigned_minutes` (30).
- **Targets:** the product's SLA for the case's severity, else `policy.chat_response_minutes` (5) for live chats and `policy.first_response_minutes` for tickets.
- **Shadow first.** While `policy.sla_warnings_live` is off (the default), nothing is sent; each warning that would have gone out is in the audit log as `sla.would_warn`. Turn it on in Settings → Approvals when the count looks right. The product routine *SLA nudges* switches it off per product.
- **Who replied when** (`reply_stats.py`, from the audit log): replies per person, the median wait they answered, and the share inside the target. On the morning page ("You answered 14 in the last 24 h, median wait 22 min"), the overview's new **Who's on what** (customers waiting per owner, oldest first, nobody's on top; replies in 7 days), and `/api/metrics` (`replies_by_person`). FreeScout replies record `waited_min`, and so do Athena's own answers.

### Every case opens where it lives (round 10)

- **`#12345 ↗` instead of an Athena id.** A FreeScout case shows FreeScout's own number and opens the ticket in FreeScout (`<url>/conversation/<id>`); a Crisp case opens the chat in Crisp's inbox (`app.crisp.chat/website/<website>/inbox/<session>/`); Chatwoot opens its conversation. Athena's `case_…` id stays, smaller, beside it. New tab, `rel="noopener"`, and only real web addresses.
- **Where:** the console's inbox (beside each row, never inside it), case page, approvals and draft pages, morning page; the chat app's inbox rows, case page, approvals and draft cards (`CaseLink` in athena-kit.js); Slack and Mattermost case threads and approval cards (an *Open in FreeScout #12345* button on Slack); Telegram notices; Hello Athena tasks name the ticket number.
- **API:** `Connector.url_for(thread_ref)` and `link_label()`, `ConnectorSet.case_link(case)` → `{url, label, title}`; `link` and `number` on the case snapshot, inbox rows, morning items and bell items; `case_link` on drafts (`/api/approvals`, `Dispatcher.describe`); `link` and `number` on `case_brief` notices.
- Watched-page cases keep their product (they had none, so only people who see unassigned cases saw them). The morning page names FreeScout in "Finish setting up", and the guide lists the setup steps in the order the app shows them.

### Athena sees what the team does in FreeScout (round 10)

- **Replies made in FreeScout are recorded, without their text.** A teammate's reply comes in as `case.reply.sent`: who and when, nothing of what they wrote (Athena keeps state, FreeScout keeps the conversation). It sets the case's first response, ends the customer's wait, and puts the reply to the Athena person behind that FreeScout user (their own FreeScout connection, else their email; FreeScout's user list is read once a day for this). Notes, status lines and unsent drafts don't count.
- **Status and owner follow FreeScout.** `case.status.changed` reports the status, assignee, `#number` and since when the customer waits: closed there closes the case here (and sets aside Athena's pending drafts), pending there is *awaiting customer* here, active again reopens it, and FreeScout's assignee becomes the case's owner when Athena knows them. Polls now page through pending and closed conversations too, read only when Athena already has their case, so old history never comes in.
- **New case fields:** `waiting_since` (empty while nobody waits), `last_reply_by` (an account id, the teammate's FreeScout name, or `athena`) and `external_number` (FreeScout's #number). Migration 1101 starts open cases waiting since the customer's last message.
- **The customer is never answered twice.** A reply in FreeScout sets Athena's pending drafts for that message aside; right before sending, Athena checks its own record and FreeScout itself (one read) and refuses a draft a teammate already answered (`dispatch.skipped_already_answered`); auto-send holds it (`answered_in_helpdesk`).
- **`athena sync helpdesk [--open|--all] [--dry-run] [--limit N]`** records what Athena missed (team replies, status, owner, waiting time) for each case, reading FreeScout only; `--dry-run` says what would change and writes nothing. The same check runs once a day for up to 300 open cases; Health → Connectors shows its last result.
- The webhook reports every new thread of a conversation, not only the newest, whatever FreeScout event called it. Checks and the 30-day baseline: `docs/build/R10-CHECKS.md`.

### Console pages follow the chat app's theme; People and Settings tidied

- **Light and dark in the Athena tab.** Products, People, Settings, Goals, Watched pages and the Setup steps framed in the chat app now use its theme instead of always being dark, and switch at once when you change it (Settings · Appearance, or your device for System). Light, Paper and a light Custom theme are light; Dark, Graphite, Terminal and High contrast are dark. The frame's address carries `athena_theme=light|dark`, a cookie keeps it for the next pages, and the chat app posts `athena:theme` when it changes. The console has a complete light palette (the chat app's own values), outside the frame it stays dark, and the sign-in pages stay white.
- **People uses the whole width.** No more "Pick someone" panel: everyone is one list, a row per person (who, what they work, how their account is, and their role picker and Delete beside it, never over it). A person opens on a page of their own with a back link to People, in two columns on wide screens; their confirmations (role, delete, reset, …) open at the top of it. The addresses are unchanged.
- **A Settings home** (`/settings`, was a redirect to Health): every section in four groups (People and access, Products and routines, Connections and services, Running Athena) with a line each, Developer tools folded at the end. In the chat app there is no second Settings menu beside the page: each page has a back link instead, and page headers are sized like the chat app's. Sections register as before, now with `section=` and `desc=` (`add_settings_link(SettingsLink(..., section="people", desc="…"))`; without a section a link sits beside its neighbour by order; `add_settings_section` adds a group).

### ElevenLabs voices in the chat

- **Read aloud, voice mode and dictation use the team's ElevenLabs** instead of the browser's robotic voices and patchy recognition. An Admin sets it on Settings → Connections → Voice → *Voice for chat*: API key (encrypted; `ELEVENLABS_API_KEY` as the default), a voice from the account with its sample, the reading model (`eleven_flash_v2_5` by default, or `eleven_multilingual_v2`), speech-to-text (`scribe_v2` or `scribe_v3`), each person's daily allowance, and a Test that reads a sample and hears it back. This month's characters and minutes show beside it.
- **Athena keeps the key.** New API for signed-in people: `GET /api/voice/config`, `POST /api/voice/speak` (streams `audio/mpeg`; markdown and code taken out, 5,000 characters at most, long text read in pieces) and `POST /api/voice/transcribe` (a MediaRecorder recording → its words). A used-up allowance answers 429 in words. The chat app reaches them through its bridge, which now passes a reading's audio on as it arrives.
- **In the chat:** Read aloud plays the team's voice with pause and stop and highlights the sentence being read; the microphone records with a level meter ("Listening…", "Transcribing…") and works in Firefox too; voice mode records until you pause, transcribes, sends, reads the reply aloud and listens again. Settings › Voice shows the team's voice and what's left of today; picking one of the browser's voices still uses it. Without ElevenLabs set up, everything works as before with the browser's own voices.

### Each support agent connects their own FreeScout

- **The team's freescout-mcp** ([ma-04/freescout-mcp](https://github.com/ma-04/freescout-mcp), HTTP mode): its address and token on Settings → Connections → FreeScout → *People's own FreeScout access* (token encrypted; `FREESCOUT_MCP_URL` / `FREESCOUT_MCP_TOKEN` as defaults), with a Test (`/healthz` and an MCP `initialize`). docker-compose.yml has an optional `freescout-mcp` profile, built from GitHub at commit `36f6c17`, not published outside the compose network, replies off. Intake stays the Admin's API connector.
- **Your accounts** (`/account/ai`, was Connect your AI): a FreeScout card beside your AI. Your FreeScout email and password (recommended) or a browser cookie for SSO installs, encrypted, never shown back; Test and Disconnect. Also a first-day step (`/welcome/freescout`, after Crisp) and a row in the chat home's "Finish your setup".
- **Access checked against Athena.** Test signs in as you through freescout-mcp (`whoami`, `list_mailboxes`) and checks your account sees the mailboxes mapped to your projects: "Signed in as Sam Rivera · Support, Billing". People shows "✓ All their projects' mailboxes", "✗ No access to Billing (Dokan)" or "Not connected", with *Check again* for one person or everyone. Re-checked daily by the supervisor; losing access notifies the person and Admins.
- **Athena works FreeScout as you** in your chats: reads at L0, notes, tags and reply drafts at L2 (you send drafts from FreeScout), closing at L3 with a confirmation card. One session per run with your identity, closed after; background work never uses it, and nothing sends a customer reply.

### The redesign: onboarding for everyone, in the purple glass look

- **A new console look.** Dark purple glass, Apple-like type, the mini owl, checked brand tiles for every service, a left sidebar with a project switcher, and phone-width layouts.
- **Sign-in.** The owl art on the left, "Forgot your password?" asks an Admin by name (there is still no self-service reset), and first sign-in goes straight to choosing a password. Unused temporary passwords expire after 72 hours (Settings → Access).
- **Admin setup** is a six-step wizard: your account, Athena's brain, workspace and people, connections, tools and MCP (with "Athena in your Claude"), and the first product. `/setup/install` builds the install command.
- **Connections hub** (`/settings/connections`): Slack (pick an existing channel, a channel per project, counts only in shared channels), FreeScout (mailboxes → projects), GitHub, community feeds, voice, n8n, Uptime Kuma, page watch, Health.
- **Projects are products.** Add a product any time (`/projects/new`): logo, sources, learning with live progress, review and go live. Inboxes attached to a project tag their new cases.
- **People & access.** Invite many people at once; each temporary password is shown once, with the sign-in link and the password copied separately. Per person: projects, inboxes, approval level per project, and whether Athena may send their replies. Teams are a shortcut for assigning many people.
- **Support agent onboarding** (`/welcome`): Crisp inboxes and operator, your own Claude, working hours with weekends, Slack. Then **Your morning** (`/morning`): what needs you in order, what Athena already did, meetings, quests.
- **Your profile, calendar and knowledge.** Gravatar, a Gravatar link or an uploaded photo; every setting editable; Google Calendar (and TidyCal through it) for meeting reminders; knowledge you can write, upload or source, with versions and a lead's verification.
- **Routines, tech watch, goals and quests** per project, counted from records. Points only for outcomes, never for approving unedited drafts. Goals (`/goals`) and Watched pages (`/watched-pages`) are console pages that follow the project switcher; Routines and Tech watch live in Settings (`/settings/routines`, with each routine's last run). The setup wizard's look appears only inside the setup or hand-over flow (`?flow=setup`). Watched pages propose a project's pages for you to pick, and form errors show at the field.
- **On duty** (`/`) is the home for Admins and Leads; Support engineers land on their morning. The inbox moved to `/inbox`. **Data & retention** in Settings.
- **Auto-send** (`features: {auto_send: true}`, off by default): an Admin allows it per project and per person, each person opts in (off, routine replies only, or all), and a safe L3 reply goes out 60 seconds later under their name unless cancelled. L4+, refunds, security, flagged customers and anything Athena isn't sure of always wait for a person.
- **Chat app**: the same sign-in story, the agent's home with their projects and morning, the admin's home, setup by chat, and an Athena › Setup tab.

### One repository

- The chat app moved into this repository as `webui/` (Athena's copy of AgentWebUI, MIT), from the separate `athena-webui` repository. `deploy/agentwebui/` builds it from `webui/` by default (`AGENTWEBUI_SRC` still overrides), `docker compose build webui` works, `install.sh --build-webui` builds it, the GHCR image workflow no longer needs `ATHENA_WEBUI_TOKEN`, and CI runs its tests in a `webui` job. `webui/UPSTREAM.md` says how to take upstream changes.

### Phase 3 (accounts and access)

- **Managed inbound webhook endpoints** (`features: {inbound_webhooks: true}`; docs/CONNECTORS.md).
  - `POST /webhooks/in/<id>`: one URL and secret per sender, each bound to one inbox (a connector, optionally a product and team), so a case lands in that inbox's scope. `/api/webhook-endpoints` and Settings → Webhooks for people with the `connections` permission: create, update, disable, delete (by typing the name), rotate the secret (the old one gets 401 at once), a test delivery, and a delivery log without bodies or secrets. The secret is shown once. Migration `1303_inbound_webhooks`.
  - Two ways in: the secret in the URL (`?key=` or `?token=`, or a header) for senders that can't sign, such as Crisp's website hooks; or a signature (`crisp`, `chatwoot`, `github`, `hmac_sha256`) with the sender's own signing secret, pasted in and never shown again. Replay window, constant-time comparison, a body cap (413), a per-endpoint rate limit and a per-client failed-attempt throttle (429).
  - Payloads become cases through presets (`crisp`, `chatwoot`, `message`) or a JSON field mapping. The sender controls only content fields: the inbox, product, event type and case are fixed by the endpoint. An endpoint with no product takes the one its inbox is attached to, and one that disagrees with it is refused.
  - An endpoint never sends: no acknowledgment, and a custom endpoint's case has a namespaced `thread_ref` and no reply channel, so approving a reply is refused. The Crisp and Chatwoot presets keep the tool's conversation id. A retried event keeps its binding.
  - Secrets are encrypted, masked, redacted (including `?token=`/`?key=` in Athena's logs) and re-encrypted by `athena secret-key --rotate`. A case's title and customer are untrusted to the model, and the whole record is redacted. Audited as `inbound.*`.

- **Bring your own Claude** (PRD R17, `features: {remote_mcp: true}` with `accounts`; docs/BYO_CLAUDE.md).
  - A remote MCP server at `/mcp` (streamable HTTP), in `athena serve` or on its own with `athena mcp-serve --http`.
  - OAuth 2.1 against Athena accounts, using the MCP SDK's routes with an Athena provider: RFC 8414 and 9728 metadata, dynamic client registration (https, or http on loopback, redirect URIs only), authorization code with S256 PKCE, refresh-token rotation with reuse detection, and revocation.
  - Sign-in and consent happen on Athena's own pages, and nothing touches claude.ai credentials. Codes and tokens are stored as SHA-256 hashes and client secrets are encrypted (migration `0304_remote_mcp`). Tokens are bound to the `/mcp` resource.
  - Tools per person, filtered by role, scope and level: `my_queue`, `get_case`, `search_knowledge`, `search_cases`, `add_note`, `draft_issue`, `draft_reply`, `approve_draft` (through the dispatcher, `via="mcp"`), `my_goals`. They run through the toolbox gate as that person, and every call is audited (`mcp.tool`).
  - Your account → Connected apps lists connections and disconnects them.
- **Background work** (`features: {background_work: true}`). Settings → Background and `/api/background` pick what runs proactive work:
  - `default` (as before)
  - `supervisor_only`
  - `org_api_key`, with a monthly token or dollar budget, alerts at 80% and 100%, and optional `pause_when_over`
  - `local_model`
  - `wait_for_engineer`: cases wait as quests for the next engineer's Claude session (a new `work` quest kind)

- **Accounts and sign-in** (PRD R15, `features: {accounts: true}`; docs/ACCOUNTS.md). People sign in with an email and password an Admin set up; there is no sign-up.
  - `users`, `user_sessions` and `login_events` tables (migration `0301_accounts`). Passwords are argon2id; sessions are random tokens stored as SHA-256.
  - `POST /api/auth/login` (cookie: HttpOnly, SameSite=Strict, Secure over HTTPS; the token is also returned for a same-site proxy such as Agent WebUI), `GET /api/auth/session`, `POST /api/auth/logout`, `POST /api/auth/password`, `/api/auth/totp/*`.
  - Sign-in is limited per address and per account (8 wrong tries per 10 minutes by default), and every attempt is logged.
  - A temporary password must be changed before anything else. Admins reset passwords, which signs the person out everywhere.
  - Console: a sign-in page, Your account (password, optional 2FA), and Settings → Users, Access (allowed email domains, password rules, session length, sign-in limits) and Sign-ins. The same as JSON under `/api/users`, `/api/access`, `/api/auth/events`.
  - `athena.identity` reads the `users` table. Reviewers in athena.yaml are copied in once at startup and keep their id, level, chat ids and API token. Operators, Engineers and Viewers never approve; an L5 reviewer becomes an Admin.
  - `athena users add|list|reset-password|enable` and `athena secret-key`. `web.trusted_proxies` for the real client address behind Agent WebUI or nginx.
- **Per-product and per-team access** (PRD R18, `features: {team_scope: true}` with `accounts`; docs/ACCOUNTS.md).
  - `teams`, `team_users`, `team_products` and `product_levels` tables (migration `0302_access`), and Settings → Teams.
  - `athena.scope` is filled in: people see their teams' products; Engineers only their linked cases; Operators no cases; Viewers read-only.
  - Scope applies to the case, draft, metrics and knowledge queries, the console, the dispatcher (approve, reject, edit, and execute), and Athena's tools when a person drives them (web chat, ACP, and MCP through a CLI provider, which now gets `ATHENA_OPERATOR`). Out of scope reads as not found.
  - Per-product approval levels for a person or a team, capped by the role. `Policy.can_approve(..., product_id)`.
  - Personal connectors: `owner` and `shared_with_team` on a connector.
  - Teams API for Admins (`/api/teams`, `/api/users/{id}/teams`, `/api/product-levels`) and `/api/me/scope` for everyone.
- **Install and companion services** (Phase 3 brief section 4, PRD R1 and R4; docs/DEPLOYMENT.md).
  - `install.sh` for a fresh VPS: it checks Docker, writes `.env` with random secrets and a minimal `athena.yaml`, runs `docker compose up -d`, and creates the first Admin.
  - Compose profiles `core` (athena-webui signed in with Athena accounts), `postgres`, `https` (Caddy, automatic HTTPS), `n8n` and `uptime-kuma`. With no profile, Athena runs alone, as before.
  - amd64 and arm64 images built for GHCR on version tags (`.github/workflows/images.yml`).
  - Settings → Services (`features: {companion_services: true}`): n8n and Uptime Kuma are each off, bundled, or an existing instance, with secrets encrypted and masked (`/api/services`). Uptime Kuma monitors are proposed for a product's website, docs and app URLs, and created through an L2 action draft (`uptime_kuma_add_monitors`) once a person asks.
  - webwatch extended: per-page `every_minutes`, `css` regions (a small built-in selector engine), `render_js` through Playwright (`features: {webwatch_js: true}`), and Watched pages in the console and `/api/watched-pages` (`features: {watched_pages: true}`, migration `0305_watched_pages`). Pages added there go through the SSRF guard. Default watches come from a product's sources.
- **Connector secrets kept in Athena** (Phase 3 brief section 3, `features: {connector_store: true}`; docs/ACCOUNTS.md).
  - A `connectors` table (migration `0303_connectors`): settings in the clear, secrets encrypted with `ATHENA_SECRET_KEY`, plus `owner_user_id`, `shared_with_team_id` and `product_id`.
  - `/api/connectors` for Admins and Operators: list (athena.yaml connectors read-only), types, create, update (a masked secret sent back keeps the stored one), delete. Changes apply without a restart. Settings → Connectors lists them, masked.
  - Every connector secret Athena knows, from the database or athena.yaml, is replaced in tool output, model input and log lines (`redact.remember`, a log-record factory).
  - `athena secret-key --rotate` re-encrypts connector secrets and 2FA seeds under a new first key.
- **First-run setup, Test connection and the Health page** (PRD R1, `features: {setup_ui: true}` with `accounts`; docs/ACCOUNTS.md).
  - `/setup`: admin account (guarded by a one-time setup token from the log or `athena setup-token`) → model provider → organization and team name → people → first team channel → first customer channel → first product. The model and organization are kept in the database (the key encrypted) and only fill in what athena.yaml leaves out.
  - `Connector.test()`: a read-only check per type (connector_tests.py), at `POST /api/connectors/{name}/test`, with results kept for the Health page and secrets stripped from them.
  - Settings → Health and `GET /api/health/details`: doctor's checks, model and MCP access, each connector's last poll (now recorded by the loop) and last test, feature flags, and a webhook reachability check.

### Phase 2 (onboarding, knowledge, engineering)

- **Products and onboarding** (PRD R5, R6; `features: {product_onboarding: true}`; docs/PRODUCTS.md):
  - Product sources (`product_sources`): website, docs, changelog, status, pricing, internal KB, GitHub repo, marketplace, each with a trust level, a schedule, and its own page cap.
  - A crawler (`athena.crawl`): sitemap first, then same-site links; obeys robots.txt, Crawl-delay and meta robots; caps pages, bytes, and rate; checks every request and redirect with the diagnostics SSRF guard and never leaves the site. Pages become clean markdown and verified, product-scoped knowledge. A re-sync revises entries in place (same id) and marks missing pages gone (`source_pages`).
  - Internal knowledge from an MCP server's read tool, a GitHub docs folder, or an upload (markdown, text, PDF with the `pdf` extra). `knowledge.visibility`: internal entries are marked for the team, left out of anything read to customers (voice), and a draft that repeats one word for word is refused.
  - `athena product onboard <slug>` / `POST /api/products/{id}/onboard`: sync, extract FAQs, limits, and known issues as proposed knowledge, write a brief in which every line must cite a real entry (uncited lines are dropped), and propose settings (categories, SLAs, routing, watched pages, monitors, acknowledgment template). The proposal is an L4 action draft: a lead approves it through the Dispatcher, which applies it and has Athena announce she owns the product. An approved acknowledgment template is used for that product's cases.
  - Console: Products list and product pages (sources, sync, onboard, uploads, the brief, the proposal and its edits). Tool `get_product` (L0).
  - `Tool.approved_only`: tools never offered to a model, run only as approved actions.
  - Migration `0201_phase2_products`: the tables above, the product fields from MASTER_PLAN Wave 0 (description, signature, tone, categories, style_profile) plus brief, and `knowledge.product_id`, `visibility`, `derived_from`.
- **Keeping knowledge current** (PRD R7):
  - Sources re-sync on their schedule in the background.
  - When a page changes, the knowledge derived from it goes to `needs_review`. When a page vanishes, its own entry does too.
  - Each flagged entry gets a review task (`knowledge_reviews`) and a quest (`quest_log`) for the product lead, and the team gets a notice.
  - `web.changed` for a known page re-crawls it at once.
  - The Knowledge page lists the entries that need review. A reviewer's decision closes the task and the quest.
  - Migration `0202_phase2_reviews`.
- **Marketplace connector** (PRD R4; `type: marketplace`; `features: {marketplace: true}`; docs/CONNECTORS.md):
  - One adapter per site. AppSumo, ported from the n8n workflow, reads the listing's `__NEXT_DATA__`.
  - Questions become cases, customer replies join them, and the team's own replies are recorded without waking Athena.
  - Reviews become cases with their rating, flagged below five stars. Counts whose text isn't readable still open a case per rating.
  - The first poll is a baseline.
  - An unreadable listing raises a monitor alert, which opens an incident and recovers on its own.
  - Approved answers wait in the to-post queue (`post_queue`): a team card, the To post page, and Mark posted. Athena marks an answer posted on its own once the team's reply appears on the page.
  - `Connector.auto_acknowledge`: marketplace threads get no automatic acknowledgment.
  - Intake takes `severity` and `case_meta` from a connector.
  - Migration `0203_phase2_post_queue`.
- **GitHub issues on behalf of an engineer** (PRD R12; `features: {github_drafts: true}`; docs/CONNECTORS.md):
  - `draft_issue` writes a structured, scrubbed report with a duplicate search and suggested labels and assignee. Routing and the approval level come from the product.
  - The card offers File as me, File as Athena, Edit, and Link existing. Who files it is part of what's approved.
  - `draft_issue_comment` posts "+N customers affected" on an existing issue.
  - GitHub App installation-token auth.
  - Personal GitHub links, by token or device flow, stored encrypted (`github_links`, migration `0204`).
  - `redact_personal()` scrubs customer emails, phone numbers, IP addresses and names.
- **Docs drafts and release follow-ups** (PRD R13; docs/PRODUCTS.md):
  - Flag `docs_drafts`:
    - A daily docs-gap scan: 3 or more uncited cases on the same cause or category in 30 days, or a stale docs page. Each gap opens an internal case with a docs draft built in code.
    - `open_docs_pr` (L2) opens a draft PR on the product's docs repo. It never merges.
  - Flag `release_followups`:
    - Release notes are matched against linked issues (including PRs that fix them), open cases, and known issues.
    - Follow-up drafts are created only once a release is marked deployed.
    - Each release gets a readiness checklist (`releases`, `release_checklists`; migration `0205`). Open items go into the daily briefing and become quests.
    - A Releases page and API.
- **Learning from edits** (PRD R20; `features: {edit_learning: true}`; docs/PRODUCTS.md):
  - Reviewers' edits are captured when a draft is sent (`draft_edits`, migration `0206`), scrubbed of personal data, and tagged by heuristics: tone, factual, policy, length, structure, saved_reply.
  - Factual edits become proposed corrections.
  - Weekly style profiles per product, approved by a lead at L4, are injected into case work for that product.
  - Answers sent 3 or more times become proposed saved replies.
  - `/api/metrics` gains `drafts_accepted_unedited`, overall, per product, and per reviewer.
### Phase 4 (own the desk)

- **Tech and vulnerability watch** (PRD R14, behind `features.vuln_watch`). A product's stack is declared through `PUT /api/techwatch/products/{slug}` or read from its repos' manifests. Once a day Athena asks OSV and GitHub Security Advisories (plus NVD by CPE and RSS advisory feeds when configured) about it, and decides in code, from the affected version ranges, whether each advisory applies. Items that apply open an internal `vulnerability` case and send a `security` notice naming the product's security owner. Undecidable items open a case for review, and the rest are recorded with the reason. Upgrades resolve open items on the next run. A daily tech digest and a weekly product report are posted per product, and `/api/techwatch/products/{slug}/health` gives the product owner's view. New table `vuln_items` (migration `0404_tech_watch`).
- **Satisfaction, voice of the customer and review invites** (PRD R21), each behind its own flag:
  - `csat_survey`: a one-question survey after a verified resolution, once per case (L2). A bare rating in reply, or the button on the linked page, records the answer without reopening the case. Low scores open a recovery task for the product lead.
  - `voice_of_customer`: a weekly per-product report with top issues, feature requests by linked issue and customer count, risk phrases, and the satisfaction trend.
  - `review_prompts`: Trustpilot-compliant review invites for every eligible customer when a case closes, drafted at L3 for the engineer. They never depend on the rating, skip customers who opted out or were invited within the cooldown, and use linted templates.
  - New tables `csat_responses` and `review_invites` (migration `0405_feedback`), the intake hook `Intake.interceptors`, draft kinds `survey` and `review_invite`, public pages under `/feedback/`, and `/api/feedback/*`.
- **VIP and risk flags** (PRD R22, behind `features.risk_flags`). Rules raise flags from records: refund, churn, legal and public-escalation phrases, long waits for a real answer, repeated reopens, low satisfaction, and VIP lists. The model raises anger and CRM value through the `flag_case` tool, with evidence. A new flag can raise severity (never lower it) and goes to the product lead, or on-call outside hours, with a next step, and Athena drafts a reply for approval. Flags never change what a customer is sent. Badges show on the case page and in the case record. New table `case_flags` (migration `0406_case_flags`), the `risk_flag` notice kind, and `/api/flags/*`.
- **Routine work at set levels** (PRD R10):
  - `n8n_tools`: n8n webhook workflows registered through `/api/n8n-tools` become `n8n_<name>` tools behind the usual gate. At L3+ a call becomes an action draft. Workflows that change customer data are L4 at least, carry an idempotency key per approval, and keep their secrets in environment variables.
  - `product_levels`: a lead overrides a tool's or draft kind's level per product (`/api/levels/products/{slug}`). Actions that need a person by default always do, and L4/L5 can only be raised. The tool gate (`Toolbox.call`) and `Dispatcher.create_draft` use the case's product.
  - New tables `n8n_tools` and `product_action_levels` (migration `0402_routine_work`).
- **Hybrid knowledge search** (behind `features.hybrid_search`, PostgreSQL with pgvector). Knowledge entries are embedded through any OpenAI-compatible endpoint (`embeddings:`) and re-embedded when they change. The `search_knowledge` tool merges PostgreSQL full-text and vector rankings by reciprocal-rank fusion, and vector hits pass the same tenancy filters as full-text ones. SQLite keeps full-text only. Migration `0409_knowledge_embeddings` adds `knowledge.embedding` where pgvector is installed, and the compose `db` service now uses `pgvector/pgvector:pg16`.

### Phase 1 (team chat)

- **Wave 0 contracts.** Shared interfaces so later phases can be built in parallel, with no change in behaviour (docs/ARCHITECTURE.md, "Contracts for later phases"):
  - `athena.identity`: a `Principal` per person and an `IdentityProvider`. Today it reads the reviewers in athena.yaml. The dispatcher, the tool gate and Telegram ask it instead of `config.reviewer()`. Reviewers gain optional `email`, `role`, `slack_user_id` and `mattermost_user_id`.
  - `athena.scope`: `scope_for(principal)`, which allows everything for now. The case API calls it.
  - A `products` table seeded from `products:`, and `cases.product_id`, set by intake and `update_case` when the product name matches.
  - `notify_team(..., case=, kind=)` and `Connector.notify(..., case=, kind=)`. Older connectors keep working. Supervisor and runtime notices name their case and kind, and the `notify_team` tool takes an optional `case_id`.
  - `features:` flags in athena.yaml, all off by default, with `config.feature("name")`. `athena doctor` lists them.
  - Numbered migrations in `src/athena/migrations/`, recorded in `schema_migrations`. `0101_team_chat` adds `team_members` and `quest_log` for Phase 1. The `agent_runs.model` column moved into `0001`.
- **Slack bot** (`type: slack`, behind `features.slack_bot`). The team's own Slack app, from `deploy/slack-app-manifest.yaml`:
  - A thread per case for every notice, draft and alert about it.
  - Approval cards whose buttons go through the dispatcher.
  - Reject with a reason.
  - @Athena and DMs, answered with the thread and case as context.
  - `/athena inbox | approvals | case | briefing`.
  - Identity by Slack user id or email.
  - Shared chat-bot behaviour lives in `connectors/chat_bot.py`, ready for Mattermost.
  - Plumbing: `Athena.ask(case_id=)`, `WebhookReply` for webhooks that answer with their own body, and `ConnectorContext.runtime`.
- **Routing** (behind `features.chat_routing`). `routes:` on `slack`, `telegram` and `chat_webhook` send a product (matched through the products table), severity, case kind or notice kind to its own channel, chat or webhook. The first match wins. A Slack case whose route changes gets a thread in the new channel.
- **Crisp history and catch-up** (behind `features.crisp_history`):
  - `<name>_get_conversation` (L0) returns recent messages and private notes.
  - `<name>_add_note` (L1) adds a private note.
  - A catch-up poll every 5 minutes ingests visitor messages the webhook missed. It is deduplicated against the webhook by `session:fingerprint`.
  - Delivery now fails when Crisp answers `error: true`.
- **"Hello Athena"** (behind `features.hello_athena`). Opt-in DMs on the Slack bot:
  - **Setup** links the person to a reviewer by chat id, email, or a one-time invite code (`athena team invite`). It records their hours, briefing time and notification level in `team_members`.
  - **The shift:** a start-of-shift briefing with yesterday's numbers and today's quests (points in `quest_log`, with Open, Approve, Snooze and Done), rate-limited nudges, and an end-of-shift handoff note in the DM and the team channel. All of it is computed in code and only sent within the person's hours.
  - **DM commands:** `pause`, `quiet`, `resume`, `stop`, `settings`, `help`.
  - New `team:` settings and an `athena team list` command.
- **Mattermost bot** (`type: mattermost`, behind `features.mattermost_bot`). It does what the Slack bot does: case threads (`root_id`), approval cards (interactive actions checked against `action_token`), reject dialogs, @Athena and DMs over the WebSocket API, `/athena` (checked against the command token), routes and "Hello Athena". Only the transport differs (`connectors/mattermost.py`). `websockets` is now a declared dependency.
- **weDevs pilot config.** `deploy/wedevs.example.yaml` sets up:
  - the Slack bot in `#wedevs-nightowl`, Telegram group alerts, FreeScout through freescout-mcp (with the API connector as the alternative), Crisp with history, and the Klasio product plus placeholders
  - reviewers with Slack ids, the Asia/Dhaka time zone, and every Phase 1 flag on except Mattermost
  - humans approving every customer-facing message, including acks

  It holds no secrets (`${VAR}` only, enforced by a test). `deploy/wedevs.md` is the setup guide, including how the existing n8n workflow posts AppSumo questions to `/api/events` (`source: appsumo`), so approved answers wait in a "to post" queue.
