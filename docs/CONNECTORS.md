# Connectors

Every connector implements a small contract (`src/athena/connectors/base.py`):

| Method | Purpose |
|---|---|
| `poll()` | pull new items → `InboundEvent`s (capability `intake`) |
| `handle_webhook(body, headers)` | verify and parse pushes at `POST /webhooks/<name>` (capability `webhook`) |
| `deliver(delivery)` | send an *approved* draft (capability `deliver`) |
| `notify(text, draft=)` | alert the team; may carry approve/reject buttons (capability `notify`) |
| `tools()` | extra tools Athena can call, each with an autonomy level |

The intake dedupes every event by `source + idempotency_key`, so redelivered webhooks and overlapping polls are harmless.

**A webhook without a secret is closed.** `POST /webhooks/<name>` is reachable from the internet, so every connector with
a webhook checks the caller against its secret (`webhook_secret`; `token` for `monitoring` and `manual`) and answers 401
when the connection has none set, as it does for a missing or wrong signature. Health warns about each such connection
("no webhook secret, so its webhook is closed"). Polling doesn't need the secret: FreeScout and Crisp keep bringing
messages in by poll without it. The FreeScout webhook takes only the conversation id from the post and reads the
conversation from FreeScout itself, and Crisp's webhook, like Chatwoot's, refuses requests more than 5 minutes old.

Admins and Operators set connectors up in the console at **Settings → Connections** (`/settings/connections`, with
`features: {connector_store: true}`): one page per kind, a form that saves with secrets encrypted, Test connection, and
the webhook URLs under "For developers". Connectors in athena.yaml show there read-only. `/settings/connectors` keeps the
raw list.

## Built-in

| type | In | Out | Settings |
|---|---|---|---|
| `freescout` | poll + webhook (API & Webhooks module) | thread replies | `url`, `api_key`, `user_id`, `mailbox_id`, `webhook_secret` (header `X-Athena-Secret`), `mailbox_products` (`{mailbox id: product}`), `adds_signature` (default `true`: FreeScout signs every reply, so drafts end with the closing line and no name; see [PRODUCTS.md](PRODUCTS.md)), `send_mailboxes`, `sending`, `unmapped_sender`, `allow_http` (see "Sending through FreeScout"), `assignees` (see "Only some people's tickets") |
| `freescout_mcp` | poll via [freescout-mcp](https://github.com/ma-04/freescout-mcp) | reply drafts, or thread replies with `send_replies` | `command`/`args`/`env` or `url`/`headers`, `mailbox_id`, `folders`, `max_pages`, `send_replies`, `ticket_actions` (both off by default; see "FreeScout without the API module"), `assignees` (see "Only some people's tickets"), `adds_signature` (default `true`, as above) |

Each person's own FreeScout (through one shared freescout-mcp) is separate from these: see "Each person's own FreeScout" below.

**What Athena keeps from FreeScout (round 10).** Customer messages come in as before. The team's replies come in as `case.reply.sent` with who and when but never the text, and the conversation's status, assignee, `#number` and waiting time as `case.status.changed`. A poll after the first one pages through active, pending and closed conversations (`status=active,pending,closed`) but reads a non-active one only when Athena already has its case. The webhook accepts any FreeScout event (`convo.customer.reply.created`, `convo.agent.reply.created`, `convo.status`, `convo.assigned`, ...): it reads the conversation and reports everything new. Before sending a reply, Athena reads the conversation once more and doesn't send if a teammate already answered. `athena sync helpdesk` (and a daily pass over open cases) records anything a poll missed.

**Internal notes and HTML entities (issue #87).** FreeScout's internal notes come in as `case.note.added` and are kept on the case as `internal` messages with their text, the FreeScout user's name as author and FreeScout's own time, so they sit in order with the customer's messages. A ticket filed from the FlyWP dashboard starts with such a note from the integration user (Topic, Team, Plan, Site, Technical Experience), and the model and reviewers now see which site it is about. A note is untrusted data in the case record (`untrusted: true`, like a customer message), never the customer speaking and never the team's reply: it doesn't open, reopen or wake a case and doesn't change `waiting_since`. A note or a teammate's reply waits for its case: while a conversation has no case and no customer message to open one, the poll holds them back and doesn't move its mark past them; when the customer's message failed and waits for a retry, they wait too. One that still finds no case leaves no record behind, so a later poll or sync can bring it in. Notes are matched by their FreeScout thread id, so a poll, the webhook and a sync record each once, and a sync skips the ones already on the case before intake sees them. Case pages mark them "from FreeScout". A poll brings in notes newer than the last thread it saw; cases from before this change get their older notes from `athena sync helpdesk` or the daily pass. Customer and note bodies are converted to text (scripts and styles dropped, a line per `<br>`, paragraph, `<div>`, list item, table row or heading) with HTML entities decoded once (`I&#039;m` becomes `I'm`). The team's replies are still kept without their text. The `freescout_mcp` connector doesn't bring notes in yet.

**Tickets that were open before their mailbox was brought in (issue #180).** With `features: {helpdesk_open_tickets: true}`, Athena lists the active and pending tickets of each mailbox the connection brings in (`bring_in`, or the mailboxes mapped to a product) and opens a case for each one it has none for, the way a poll would. Closed tickets are never asked for, and a ticket that already has a case is not read again, so a second run creates nothing. It runs once as soon as a mailbox is brought in, then inside the daily pass under the same cap (300 reads a day, 100 of them kept for these tickets) and the same pacing; whatever the cap leaves out comes in on the next pass. Nothing goes to the customer for a ticket brought in this way: no acknowledgment, no late or "still working on it" reply, no holding reply, no auto-send for that wait. Where the team spoke last, the case waits on the customer (`awaiting_customer`), off the queue, with no draft and no team notice. Only a ticket where the customer spoke last waits on the team. A ticket with no customer message (the team wrote first and nobody answered) is skipped. Each case is audited as `case.brought_in`. It needs the FreeScout API connector: a [freescout-mcp](#freescout-without-the-api-module) connection can't list a mailbox's open tickets, so the bring-in reads nothing from it and changes nothing there, and the Health page ("Open tickets · <connection>: Not brought in"), the FreeScout settings page and `athena sync helpdesk --missing` say so.

`athena sync helpdesk --missing [--mailbox N] [--dry-run] [--limit N]` does the same on demand, flag or not; `--missing` goes without `--all` and `--no-close-limit`. `--dry-run` writes nothing and prints the ticket numbers it would bring in. A ticket brought in this way with the flag off counts as brought in afterwards too: the mark on its case is enough. (`--open`, as before, means open cases only.)

The other way, with the same flag: the daily pass (and `athena sync helpdesk`) closes an open case, with an internal note that says why, when its ticket was closed or marked as spam in FreeScout, was deleted (FreeScout answers "not found", or the ticket's state is `deleted`), or now sits in a mailbox the connection doesn't bring in. Each is audited as `case.closed_from_helpdesk`. A read that fails any other way (a timeout, a server error, a sign-in problem) is counted as an error and closes nothing. Without the flag, a ticket FreeScout no longer has is only counted, as before. The `freescout_mcp` connector does neither.

Closes are careful, because a wrong close is costly and quiet:

- A ticket is deleted only when FreeScout itself says so: a 404 or 410 with its JSON body, or the ticket's state is `deleted` (in FreeScout's trash). An HTML error page (a proxy or the web server), an empty or odd answer, or a 429 is an error, never a close.
- "Not found" closes nothing in a pass where no other conversation read fine: a FreeScout answering "not found" to everything is not the one Athena knows. And it closes only when FreeScout says it on two passes at least 20 hours apart. The first time is kept and audited once (`helpdesk.ticket_not_found`); a read that finds the ticket in between forgets it. So a case whose ticket was deleted for good closes on the second daily pass; one whose ticket sits in the trash closes on the first.
- Before the first close for a deleted, moved or merged ticket in a pass, Athena checks that FreeScout lists at least one mailbox it brings in. If it doesn't, those closes wait. A "not found" closes its case only while the case's own mailbox is on that list; one whose mailbox isn't there waits too (`helpdesk.closes_held`, once per mailbox in a pass).
- Those closes stop at 10 a pass, and at a quarter of the cases checked plus 2, counted from the first case (a pass over 5 cases closes at most 2 this way). Both count each FreeScout connection on its own. The rest wait for the next pass, with one `helpdesk.closes_held` audit line and a warning in the log. For a real mass delete run `athena sync helpdesk` a few times, or once with `--no-close-limit`, which lifts these two caps but not the two rules above. Closes for tickets closed or marked as spam in FreeScout are never held. A case whose close waits is left as it is until a later pass: it isn't closed another way, and nothing from a mailbox its ticket moved to is recorded on it.
- "Moved" means the ticket left a mailbox brought in for one that isn't, since Athena last saw it. Unticking a mailbox in `bring_in` closes nothing: its cases stay open and close when their tickets close in FreeScout. A move between two mailboxes brought in is followed, not closed.
- A ticket merged into another one closes its case, and is never brought in. FreeScout moves a merged ticket to its trash, so its case closes as "deleted"; it says "merged" only when the API shows a merge field (`mergedIntoId`, `merged_into` or `mergedInto`) or the state `merged`.
- A case closed by the check as deleted, moved or merged reopens when its ticket is open again in a mailbox brought in (restored from the trash, moved back). It is the same case, with an internal note and `case.reopened_from_helpdesk`; nothing goes to the customer, and the wait counts as brought in. Such a ticket is never left to the poll, even when FreeScout changed it after the point the poll got to: the poll never undoes that close.
- No review invitation goes out for a case closed because its ticket was deleted, moved, merged or marked as spam.

The bring-in reads gently: a pause after every read (failed ones too) and between mailboxes, no more listing once the cap is used, a 429 with a `Retry-After` of 30 seconds or less waited out once, asking again for that request only (one page of the listing, not the whole listing), and a longer one ending the pass, also when it answers the mailbox list the check reads before a close. After that the pass asks FreeScout nothing more (not even that mailbox list) and counts one error; the case the 429 came on, and any "not found" not yet decided, keep their place and are read first next time. When FreeScout slowed the daily check this way, the day's bring-in doesn't start: it is tried again 10 minutes later, for every connection in one pass (a mailbox's first bring-in waits too), and the Health page's "Daily helpdesk check" line says "FreeScout asked Athena to slow down: open tickets are brought in later" until then. A 429 inside the bring-in itself (the daily one, the one tried again, or a mailbox's first) puts it off the same way, and the pass tried again runs before any mailbox's first bring-in. The listing asks for published tickets only (`state=published`) and drops any row in another state, any merged ticket (never read) and a ticket listed twice because it moved up a page while the listing paged. An active ticket the poll is about to reach is left to it, and the poll takes it in as an ordinary new ticket (or as the customer writing again, on an old one): FreeScout changed it (created or updated) after the point the mailbox's poll got to (the mailbox's own cursor; the one kept for all mailboxes, from when FreeScout listed none, counts only for a mailbox with no cursor of its own), by FreeScout's own times, within the last hour, while a poll is coming (the last one worked less than an hour ago, and polls run at least every 30 minutes). Everything else is brought in: pending tickets, which the poll never reads; tickets before that point, such as those a mailbox's first poll left (it takes the newest 30 active ones); tickets with no time to read; and every ticket while the poll is off, failing or slower than that. A ticket read and not brought in (no customer message, no longer open, merged, or moved to a mailbox not brought in since it was listed) is remembered with FreeScout's `updatedAt` and read again only when that changes, so tickets like that can't use up every pass's cap (one its read found assigned to someone the connection leaves out is read again also when the listing names another owner: FreeScout may give no `updatedAt`, or the new owner in the same second; with no `updatedAt` it is read on every pass); a ticket whose read failed, or that was listed as open but whose read says "not found", waits 20 hours, then 40, and so on up to a week. Tickets that leave their mailbox's listing are forgotten, and no more than 5,000 are remembered. When a ticket's first message doesn't land, intake retries it as always, and a later pass finishes the case with the team's replies and the status; if that pass's read fails, the case keeps its mark and is finished on a later one. A half-built case that a person closed or resolved meanwhile is left as it is: the pass doesn't take its later messages in (a message would reopen it), forgets it and audits `case.bring_in_dropped`. A customer message the bring-in had read in (intake's retry of one, or the pass that finishes a case) is not the customer writing again: on any case the message is kept and nothing else changes (the status, a waiting draft, scheduled follow-ups, the wait), audited `case.message_kept`. "Read in" goes by the message's FreeScout id: the mark keeps the highest one the bring-in read and the ids of those with no time, and FreeScout numbers messages in the order they are written. Only a mark from before that falls back to FreeScout's times. Any other message, and any message a poll or the webhook brings in (even in the same second as the newest one read in, or dated earlier by a FreeScout clock running behind), reopens a closed case and puts a case waiting on the customer back with the team, as always. A case that intake's retry makes keeps the wait from before the bring-in, also when its message has no time or FreeScout's clock runs ahead; so does the pass that finishes it, while the customer hasn't written since. The pass that finishes a case leaves its brought-in mark as the first pass made it.

Only one bring-in runs at a time, across the server and the command line: `--missing` says so and stops while the server's pass is running. The lease is taken and renewed with a conditional write, so two processes starting at the same moment can't both hold it. The one running renews its lease after each read and stops if another process took it over, without writing over what the new holder remembers; a lease nobody renewed for 15 minutes (its process died) is taken over. A daily bring-in that finds another one running records `busy` in the day's summary on the Health page, is audited (`helpdesk.bring_in_busy`), doesn't count as done, and tries again 10 minutes later. A pass whose lease was taken over while it listed a mailbox stops there and writes nothing over the new holder's (no remembered tickets, no counts).

A case brought in, or reopened, waits since the customer's first message after the team's last reply, as a poll reads it; only when that message has no time does it use the ticket's own. Later checks and polls keep that wait while the message still has no time, and FreeScout's "pending" doesn't move such a case off the queue. A customer message hidden in FreeScout doesn't count as the customer waiting, and later reads of a case brought in don't take it in either. Tickets brought in don't ring the bell as new cases, don't count in the median to first response or in the reports' new cases and time to resolution, and their old messages raise no risk flags (no VIP flag either). "Old" is decided by the message's FreeScout id first (no later than the newest one the bring-in read, or one it read with no time), by FreeScout's own times only when the id can't tell, and never by when Athena brought the ticket in, so a new message still raises its refund, legal or VIP flag when the two clocks differ. While the customer still waits from before the bring-in and hasn't written since, the team gets no message for each ticket: no first-response alert, stall alert, owner nudge, SLA digest line, long-wait risk flag or place in the risk flags' "N tickets waited" notice, and a customer reply (a reply, a question for the customer or a resolution) that Athena drafts on its own (the background loop, or a background draft on its owner's AI) gets no approval card in any team channel (Slack, Mattermost, Telegram, Discord), no "Hello Athena" DM card, and no off-hours shift-start message or card either. Which run wrote a draft is read from that run's own context, so a model run through the command line, whose tool calls share one socket with other runs, is told apart from a person's run correctly. Any other draft a background run writes (an engineering escalation, an action waiting for approval) gets its card as always. Each card held back is audited once (`draft.notice_held`). Those drafts wait for approval like any other, on the Approvals page, the case page and through MCP (`my_queue`, `get_case`, `check_approvals`), and one team notice a day counts the tickets they are on: "N brought-in tickets have drafts waiting for approval", with a link to the Approvals page showing every draft (`/approvals?all=1`; without it the page shows the oldest 50 and says how many more wait). A draft a person edits keeps its ticket in the count. It goes once no new one has been held for 10 minutes (or an hour after the first), at most once a day, and only when some still wait. "A day" is the team's day in the configured `timezone` (UTC when it isn't set). On a long first run the notice counts only the drafts written so far; drafts held after it are counted in the next day's notice. A draft someone asks for on such a ticket gets its card as usual. The cases are on the queue, flagged, for whoever takes them, and nothing about what reaches the customer changes: no late reply for that wait either. Once the customer writes again, or once the team has answered, the case alerts the team like any other (`helpdesk.brought_in_quiet`). "Writes again" means a customer message the bring-in never read in (by its FreeScout id, as above), whichever route stores it (a poll, a webhook, or the pass that finishes a case); FreeScout's times are compared with FreeScout's, so it holds when FreeScout's clock runs ahead of Athena's: alerts, nudges and cards come back, and a case the team answered can stall. A wait that starts after the bring-in is an ordinary one. Such a ticket is no quest in a person's morning briefing (no "approve" quest for its held draft, no "first response is due") and gets no "SLA risk" direct message; the briefing says "N brought-in tickets have drafts waiting for approval" instead, counting the drafts that person may approve.

While the customer still waits from before the bring-in and hasn't written since, also: the stall check doesn't flag the case again (it was flagged once, at the bring-in); `auto_assign` neither gives it to anyone nor suggests anyone; the console's quests have no first-response quest for it and no approval quest for its held draft, and such tickets don't use up the list before a new one is reached; a background run that resolves it sends no satisfaction survey and schedules no follow-up (`resolved_unseen` in the mark; a person who resolves it gets both as usual). The day's notice of held drafts leaves out a ticket whose customer wrote again before it went: its draft got a card of its own. A half-built case the bring-in left to an owner the connection's `assignees` leaves out stays as quiet while it is off the queue (`held_for_owner` in the mark): its cleared wait doesn't read as the team having answered, so no alert, nudge or quest comes for someone else's ticket. Once the ticket is back with someone on the list, the case is finished and follows the rules above. A half-built case keeps the wait from before the bring-in through later checks and polls also when FreeScout's clock runs ahead of Athena's. A case held for its owner takes no wait from later checks or polls at all, also when FreeScout's clock runs ahead, so nothing comes due on it, while its ticket stays with someone left out. While it is held, FreeScout's "pending" doesn't send it to awaiting the customer either, whether its message has a time or not (a poll that reads it with another owner left out keeps an untimed wait as the ordinary reads do): it is the same wait from before, only cleared for now. Once any check or poll reads the ticket with someone the connection works, the hold ends there (for a case resolved or closed in Athena, only once its ticket opens again and reopens it): the case gets back the wait from before the bring-in (never later than the bring-in, whatever FreeScout's clock says) and is on the queue again. That holds also when there is nothing left for the bring-in to finish (the ticket was closed and reopened in between) and when `helpdesk_open_tickets` has been turned off, so a held case is never stuck. When a person approves an answer that is sent (not one auto-send cleared), or a teammate replies in FreeScout after the bring-in, `resolved_unseen` is cleared (a reply whose time can't be read doesn't count: it would be dated now): a later resolve sends the survey and schedules the follow-ups as usual. The console's quests look at the oldest 50 pending drafts, as before the bring-in; a held draft is no quest and doesn't count in those 50.

Such a ticket also changes nothing in FreeScout: with `helpdesk_drafts` on, its draft isn't saved in the ticket. And it is nowhere overdue, late, at risk, urgent or "needs attention". It shows with its real wait and no target: "Waiting 10 h" in the inbox list, and in "Waiting on us" (`owner_sla`) with "brought in already waiting", last in the list and not counted as past or due soon; the case page shows no target passed. It still counts on Health as waiting, and in the day's notice and the briefing's line. It isn't on Home or the bell as anyone's overdue reply, and its draft on Home shows no first-response clock; the daily briefing's "Urgent" and "Needs attention" lines, the hand-off's "SLA at risk", Health's late reply clocks, the product owner's urgent cases and MCP `my_queue`'s "needs attention" leave it out, and an engineering issue on it isn't overdue for an update (no notice, not in the reports' or the overview's count, and no "Update overdue" on the case page). Its `needs_attention` stays set, so the background loop still works it, but nothing that shows a person what needs attention counts it (`helpdesk.wants_attention`): the console's `/inbox` page (no attention dot), the chat app's inbox and attention count (`/api/inbox`, `/api/inbox/stats`, `/api/me/now`, the case list's `needs_attention`), `/inbox` in chat, the terminal's greeting, the TUI's status and the `list_cases` tool's filter and field (it reads on until it has found enough, so quiet tickets can't crowd out one that needs attention; with nothing brought in it asks the database as before). No risk flag goes up on it from a rule or from the model's `flag_case`: no flag notice, no return to attention and no severity change; the hold is audited (`flag.held`) and the model is told to say what it saw in its draft's note for the reviewer. When a flag of that kind is already up (a person's), the model's evidence is added to it instead, still with no notice, no severity change and no return to attention. The rules that look at the same history every round, reopens and low satisfaction scores, skip such a ticket as the long-wait rule does, so they write nothing for it round after round. A person can still flag it by hand, and marking its customer VIP by hand is a person's act too: it flags their quiet tickets and the team hears of it, as for any case. Once it wakes, flags work as for any case. Its severity, whoever set it, shows to a person as a plain rating ("Sev 1") in a muted tone, never "Urgent" or the bad tone: on the inbox list and page, "Waiting on us", the console's case page and the chat app's case and case list (`helpdesk.plain_severity`; the API's `severity_plain`). A ticket nobody has rated keeps reading "Unrated" (or its default's "Normal"), never a rating it wasn't given. The stored severity doesn't change, the model, the tools and integrations read it as usual, and it reads as usual once the ticket wakes. An off-hours draft queued for it, whose card is held, raises no "queued action has waited past target" alert, and doesn't count in the rows that alert reads. "Not me" passes it to the next person with its real wait and no target. The product owner's report, the overview, Home's "N cases taken in", the chat app's "New today" tiles and the inbox's "New tickets" don't count it as a new case, and the goal measures (first response, SLA rate, resolution time) and the inbox's median time to resolution leave brought-in tickets out, as the reports do (the inbox still counts it among those resolved).

With `first_reply` on, a ticket brought in is never given to `first_reply.person` or greeted (audited `first_reply.brought_in`), also once its customer writes again: it was open in the helpdesk before Athena saw it, so it stays a person's and keeps its owner. With `proactive.new_message_alerts` on, no message the bring-in reads sends a "new message" alert, however recently it was stored; the customer's first message after the bring-in alerts once as "Customer replied", whichever reads it first: the poll, or the pass that finishes a half-built case.

The day's summary on the Health page keeps the check's errors (`sync_errors`) and the bring-in's (`bring_in_errors`) apart, with their total in `errors`.

With the flag on, the daily check keeps when it last read each open case and reads the ones it read longest ago first (never-read cases first, most active first among them). Without the flag it reads the most active cases, as before, so past 200 open cases the least active were never checked.

How long a first run takes, at the caps as written (300 reads a day; the daily check reads up to 200 open cases and leaves the bring-in the rest, at least 100): the first bring-in reads up to 300 tickets. Once those cases are open, each daily pass brings in 100 more. An inbox with 500 open tickets is all in after the first run and two daily passes; with 800, five. A ticket that can't be brought in uses one read once, then waits until it changes. With more than one FreeScout connection the cap is shared, not per connection: the daily check reads the first connection's cases first, and the bring-in lists the first connection's mailboxes first, so a large first connection can use the day's reads before a later one is reached; the later one gets its turn as the first one's backlog shrinks. Run `athena sync helpdesk --missing` (its own cap is none unless `--limit` is given) to take them all in at once.

The Health page shows, per mailbox brought in, how many tickets were open at the last pass and how many of them have a case ("Open tickets · Klasio desk"). The pass stores those counts; the page itself never asks FreeScout. Tickets assigned to people the connection's `assignees` leaves out aren't "without a case": the row says "N more assigned to people this connection leaves out", counting also a ticket whose read found it theirs though its listing didn't say so. With the flag off, the rows aren't shown.
| `crisp` | webhook `message:send`, plus a catch-up poll with `crisp_history` | operator messages | `website_id`, `identifier`, `key`, `webhook_secret`, `poll_seconds` (300), `catchup_hours` (24) |
| `chatwoot` | webhook `message_created` (signed) | agent messages on the conversation's channel | `url`, `account_id`, `api_token`, `webhook_secret`, `inbox_ids` |
| `email` | IMAP UNSEEN | SMTP, threaded via `In-Reply-To` | `imap_host`, `smtp_host`, `username`, `password`, `from_address` |
| `telegram` | callback buttons (approvals), optional customer chat | team alerts, chat replies | `bot_token`, `team_chat_ids`, `customer_intake` |
| `mattermost` | WebSocket (mentions, DMs), buttons and dialogs, `/athena` (tokens) | case threads, approval cards, answers | `url`, `bot_token`, `channel`, `alert_channel`, `action_token`, `command_token`; needs `features: {mattermost_bot: true}` |
| `slack` | Events API, buttons, `/athena` (signed) | case threads, approval cards, answers | `bot_token`, `signing_secret`, `channel`, `alert_channel`, `ask_limit_per_hour`, `ask_cost_per_day_usd`, `shared_counts`; needs `features: {slack_bot: true}` |
| `discord` | asks for new messages in the chosen channels, forums and threads; buttons over the bot's own connection | replies in a thread, approval cards, notices | `bot_token`, `channels: [{id, name, product}]`, `channel`, `alert_channel`, `poll_seconds` (30); needs `features: {discord_bot: true}` (see [Discord bot](#discord-bot)) |
| `github` | release polling, webhooks (`release`, `issues`, `pull_request` merges with "fixes #n") | issues, issue comments | `token` or `app_id` + `installation_id` + `private_key`, `repo`, `release_repos`, `webhook_secret`, `labels`, `oauth_client_id` |
| `monitoring` | webhook: Uptime Kuma, Alertmanager, generic JSON | — | `token` (Bearer) |
| `webwatch` | page fetch → normalized text → diff | — | `pages: [{url, label, region_regex, ignore_regex, min_changed_chars}]` |
| `feeds` | RSS/Atom (WordPress.org, Reddit search, GitHub Discussions, advisories) | — | `feeds: [{url, platform, kind, keywords, reply_connector, enabled}]` (`enabled: false` pauses one) |
| `elevenlabs` | HMAC-verified post-call transcripts | — | `webhook_secret`, `tool_secret`, `reply_connector`, `caller_check`, `tools_off` (the chat's voice is set apart: see [Voice for chat](#voice-for-chat-read-aloud-voice-mode-dictation)) |
| `chat_webhook` | — | Slack/Mattermost/Discord/Google Chat notices | `url`, `style` |
| `manual` | community-manager submissions | a "to post" queue for a human | `token` |
| `marketplace` | listing pages (AppSumo): questions, replies, reviews | the "to post" queue, plus a team card | `listings: [{site, url, product, pages, reviews}]`, `poll_seconds` (900), `delay_seconds` (2), `user_agent` |

### GitHub issues filed by a person

With `features: {github_drafts: true}`, Athena drafts engineering issues and a person files them (PRD R12).

- **`draft_issue`** (L1, only drafts) writes a structured report with these sections:
  - impact
  - affected versions
  - the number of linked customer cases
  - environment
  - steps to reproduce
  - expected vs actual
  - logs
  - possible duplicates (found by a search)
  - links to the support cases

  It also suggests labels and an assignee. Secrets and customer details (names, emails, phone numbers, IP addresses) are scrubbed before anything reaches the tracker.
- **The repo** is the product's `github_repo` source, else the connector's `repo`.
- **Approval** needs the product's `issue_level` (in its settings; default 3). Set it to 2 to file automatically.
- **The card offers four choices:**
  - **File as me** files it under the reviewer's linked GitHub account.
  - **File as Athena** uses the GitHub App or the connector's token.
  - **Edit** saves a new revision.
  - **Link existing** attaches the case to an issue that's already there, and drafts a "+N customers affected" comment on it.

  Who files it is part of the draft, so the approval covers that choice. Choosing **File as me** without a linked account files it as Athena, and the team is told why.
- **`draft_issue_comment`** (L1, then approval) posts "+N customers affected" with the case links on an existing issue.
- **Linking your account** happens at `/github`, or through `GET`/`POST`/`DELETE /api/me/github`. Either paste a fine-grained token (Issues: read and write), or use **Sign in with GitHub**, the device flow, which needs `oauth_client_id`. Athena checks the token with GitHub and stores it encrypted with the server key (`ATHENA_SECRET_KEY`, through Phase 3's `athena.secretbox`).
- **GitHub App auth.** Set `app_id`, `installation_id` and `private_key` instead of `token`. Athena signs a short-lived JWT and caches the installation token.

### Marketplaces (AppSumo)

`type: marketplace` (feature `marketplace`) watches marketplace listings, with one adapter per site. AppSumo is the first. AppSumo has no partner API for questions and answers, so the adapter reads the `__NEXT_DATA__` JSON on the listing's public questions and reviews pages. robots.txt allows those pages, and it identifies itself as `Athena-Support`.

```yaml
features: {marketplace: true}
connectors:
  - type: marketplace
    name: appsumo
    listings:
      - {site: appsumo, url: "https://appsumo.com/products/klasio/", product: Klasio, pages: 2}
    poll_seconds: 900
```

- **Questions** become customer cases, threaded by question. A **customer's reply** joins its question's case.
- **Your team's replies** (AppSumo "partner" answers) are added to the case as outbound messages. They don't wake Athena.
- **Reviews** become cases with their rating. Reviews under five stars are flagged: 1–2 stars are sev2, 3–4 stars sev3.
- **Review counts without readable text.** If the page shows more reviews at some rating than it lets Athena read, a case still opens for that rating, linking to the reviews page.
- **The first poll is a baseline.** Nothing already on the page becomes a case.
- **No automatic acknowledgment.** A public thread gets a real answer.
- **Unreadable pages fail loudly.** If a listing can't be read (the layout changed, or the site answered 403, 429 or 5xx), the connector raises a `monitor.alert`, which opens an incident and tells the team. When the listing reads again, the incident moves to recovering.

AppSumo has no reply API, so approved answers go to the **to-post queue**. The team gets a card with the exact text and the link to post it on. The console's **To post** page (`GET /api/to-post`) lists what's waiting. Click **Mark posted** (`POST /api/to-post/{id}/posted`) after pasting it. Athena also marks it posted on its own once your team's reply shows up on the page.

#### Switching off the n8n workflow

Until this connector shipped, the n8n workflow "Klasio AppSumo - Q&A alerts (Slack + Telegram)" polled the same pages every 15 minutes. Run them side by side for a day, then switch n8n off:

1. Turn the connector on (above) and run `athena tick` once. The first poll only records a baseline.
2. Compare a day of alerts: every question and customer reply should appear both in n8n's Slack and Telegram alerts and as an Athena case.
3. In n8n, open the workflow and toggle it **inactive**, or unpublish it. Keep it rather than deleting it, so you can switch back.
4. If anything still posts AppSumo items to `POST /api/events` with `source: appsumo`, remove that too, or it will duplicate cases.

### Only some people's tickets

`assignees: [-1, 12]` on a `freescout` or `freescout_mcp` connector brings in only the conversations assigned to these
FreeScout user ids, with `-1` for the unassigned ones. A user's id is the number at the end of their profile's address in
FreeScout. Without the setting, or with an empty list, everyone's conversations come in, as before.

- A conversation assigned to someone else makes no case.
- When a ticket Athena already works goes to someone outside the list, its case stays, gets the new assignee, and its new
  messages are no longer read by the poll or the webhook. `athena sync` and the daily pass still update it.
- When it returns to someone on the list, what was written meanwhile comes in.
- After the list is changed, open conversations of the people added come in too.
- The bring-in of tickets open from before (`helpdesk_open_tickets`) follows the same list: a ticket assigned to someone
  else costs it no read and none of its cap. If a ticket goes to someone left out while its case is still being built,
  nothing more is taken in and the case comes off the queue (no draft), audited `case.bring_in_dropped` once per owner;
  it is finished once the ticket is back with someone on the list. That holds when the customer wrote after the
  bring-in too, and for a case intake's retry of its first message makes only after the drop: it is made off the queue.
- `freescout_mcp` finds the ids with `list_assignees`, read once an hour. Two people with the same name, and the
  `mine` folder (which shows no owner), cost one page load per changed conversation. So does everyone else's conversation
  when someone on your list is missing from `list_assignees` (it leaves out Admins, for one). `folders` must
  include the folders these tickets are in: `unassigned` for `-1`, `assigned` for other people, `mine` for the agent
  freescout-mcp is signed in as.

### Sending through FreeScout

The API key can post as any user in any mailbox, so the `freescout` connector has its own guardrails. A refused
reply is not a failure: nothing is posted, the draft waits for review again (its approvals for that revision are
withdrawn), the reason is written on the case and audited as `dispatch.refused`.

- `send_mailboxes: [15]`: replies (and helpdesk drafts) go only to conversations in these mailboxes, read live from
  FreeScout right before posting, so a conversation moved to another mailbox is refused too. Empty or unset: any
  mailbox. Independent of `bring_in`: a mailbox can be brought in and still not be sendable.
- `sending: off`: nothing is posted; intake, assignment and helpdesk drafts carry on.
- `allow_http: true`: accept an `http://` address (refused otherwise, since the API key travels on every request). Only an Admin sets it.
  Redirects are never followed.
- Every reply's text is HTML-escaped before line breaks become `<br>`, so markup in a draft arrives as text.
  `<name>_get_conversation` marks its output untrusted and drops scripts and styles.

With `features: {helpdesk_send_guard: true}`:

- The conversation is read right before posting, and nothing is posted when it is gone, a draft, deleted, spam,
  closed, or in a mailbox the connection doesn't bring in. The refusal says which.
- A send whose answer is lost (timeout, connection reset, 5xx) is checked against the conversation: a reply with the
  same words written since the send started means `sent`; otherwise the Outbound is `unknown`, the team gets a
  `delivery_unknown` notice, and Athena doesn't retry. Any later send on that case first looks for the same words
  in a reply since the first attempt and refuses when it finds them.
- A reply goes out as the approver's FreeScout user when Athena knows it (their own FreeScout connection, or the
  same email) and that user can open the mailbox (`GET /api/mailboxes?userId=`). Otherwise `unmapped_sender`
  decides: `fallback` (default) sends as `user_id`, `refuse` sends nothing. `dispatch.sent` records `sent_as`.

### FreeScout without the API module

`freescout_mcp` reaches FreeScout through [freescout-mcp](https://github.com/ma-04/freescout-mcp), which works the inbox as a support agent, using a browser session cookie or that agent's username and password. Use it when the agent's account can't use the API & Webhooks module. See `example_config.yaml` for both the stdio and the HTTP setup.

- **Intake** polls `list_conversations` for each folder in `folders` (default `unassigned`, `mine`, `assigned`) and opens only the active conversations whose thread count changed, or that moved to another folder, since the last poll. Each one opened is a page load on FreeScout, so keep `poll_seconds` at 120 or more on busy inboxes. There is no webhook.
- **Long folders.** freescout-mcp lists 50 conversations per page, the newest first. A poll reads on until a page has nothing new, and at most `max_pages` pages per folder (default `10`, at least `4`). When it stops there it logs a warning, and the next poll reads what is new at the top and goes on from that page, so a long folder is read over several polls. Once an hour every page is read, which finds an old conversation that was moved into the folder.
- **Open tickets from before (issue #180).** `helpdesk_open_tickets` doesn't bring them in through freescout-mcp: it has no listing of a mailbox's open tickets. The Health page, the settings page and `athena sync helpdesk --missing` say so. Its own first poll takes in every active conversation in its folders, up to `max_pages` pages each, as ordinary new tickets (with the alerts and cards any new ticket gets), and the daily helpdesk check closes no case for a ticket deleted, merged or moved there. The bring-in keeps its own records per connection, so the two never take a ticket in twice or share marks; only a second connection to the same FreeScout would, as it does for any ticket.
- **Delivery, by default:** an approved reply is saved with `save_draft`, and that agent sends it from FreeScout. Athena counts a reply as sent once the draft is saved.
- **Delivery with `send_replies: true`:** an approved reply is emailed to the customer with freescout-mcp's `send_reply`. See "Sending through freescout-mcp" below.
- **Tools** match the `freescout` connector: `<name>_get_conversation`. With `ticket_actions: true` Athena can also propose `<name>_add_tag`, `<name>_set_status` (active or pending) and `<name>_close_conversation`. Each is L3: it waits as an action draft until a person approves it. `set_status` needs a freescout-mcp newer than the commit in `docker-compose.yml`; a tool the server doesn't have says so. To give Athena freescout-mcp's other tools (search, notes), also list the server under `mcp_servers` with a level per tool group.

#### Sending through freescout-mcp

Two switches must both be on, one on each side. Settings → Connections → FreeScout and *Test connection* say which mode is active.

1. On freescout-mcp: `FREESCOUT_REPLY_ENABLED=1`, which is what makes it offer `send_reply`. Set
   `FREESCOUT_REPLY_MAILBOXES=15,18` as well, so it can only reply in those mailboxes; empty means every mailbox the
   agent sees. Restart it afterwards. If people connect their own FreeScout through the same server, run a second one
   for this connector: Athena never offers them `send_reply`, but the shared server shouldn't have it.
2. On the connector: `send_replies: true`. If the server doesn't offer `send_reply`, replies are saved as drafts, as before.

What then holds:

- **Approvals don't change.** Replies wait for a person exactly as before. What your levels already let Athena send on
  its own (`auto_allowed_up_to`: the follow-ups with `followups_require_approval: false`, the off-hours holding reply)
  now reaches the customer instead of becoming a draft, so check those settings first. Automatic acknowledgments are
  only sent with `policy.auto_acknowledge: true`, except the fixed text `off_hours` sends when no holding reply passes
  its check: that follows `off_hours.holding_reply`, as on every connector.
- **A newer answer wins.** The conversation is read right before sending. If a teammate has answered, nothing is sent. If
  FreeScout can't be read, nothing is sent either, and the draft waits for review again.
- **A refusal is not a failure.** When freescout-mcp says it didn't send (signed out, mailbox not allowed, the same text
  as the last reply), the draft goes back to review with the reason on the case.
- **A send that can't be confirmed is never repeated.** On `POSSIBLY SENT:`, a lost connection or no answer within two
  minutes, the Outbound becomes `unknown` and the team gets a `delivery_unknown` notice. Athena refuses to send that draft
  again, and until a later message on the case is confirmed it sends nothing there without a person's approval; auto-send doesn't count as one. Look in
  FreeScout: if the reply isn't there, answer from FreeScout or have Athena write a new draft.
- **The assessment goes along.** After a sent reply, Athena adds an internal note with its summary, confidence and
  evidence. If that fails, it is audited (`helpdesk.note_failed`) and the reply still counts as sent.
- An `info_request` sets the conversation to pending. Other replies leave its status as it is.

### Each person's own FreeScout (people's FreeScout access)

The `freescout` connector above is the team's intake: the Admin's API key, mailboxes → projects (`mailbox_products`),
approved replies. On top of it, each support agent, Lead and Admin can connect **their own** FreeScout account
(`freescout_people.py`), through one shared [freescout-mcp](https://github.com/ma-04/freescout-mcp) in HTTP mode.

- **Team side, once.** Settings → Connections → FreeScout → *People's own FreeScout access*: the freescout-mcp address
  (its `/mcp` endpoint) and its `MCP_TOKEN`, encrypted with the server key (kv `freescout_people`/`server`). Without them
  Athena reads `FREESCOUT_MCP_URL` and `FREESCOUT_MCP_TOKEN` from its environment. Only an Admin sets or changes the
  address, or removes it where `FREESCOUT_MCP_URL` names another one; a Lead may save a new token for the same address. *Test* is `GET /healthz`, then an MCP
  `initialize` with the token and nobody's FreeScout sign-in (freescout-mcp answers "Missing FreeScout identity" once
  the token is right). docker-compose.yml's `freescout-mcp` profile runs it next to Athena (docs/DEPLOYMENT.md).
- **Each person.** Your accounts (`/account/ai`, beside Connect your AI) and the first-day step `/welcome/freescout`
  (after Crisp, shown once the team's server is set). Either their FreeScout email and password (recommended:
  freescout-mcp signs in again by itself when FreeScout's session ends) or a browser cookie for single sign-on installs
  (log in with *Remember me*, then copy `laravel_session` or `*_session` and `remember_web_…` as `name=value; …`).
  Kept encrypted in `freescout_people` (migration 0901), never shown back. Test and Disconnect on the card.
- **Checking access.** A check opens one MCP session with the person's identity headers (`X-FreeScout-User` +
  `X-FreeScout-Password`, or `X-FreeScout-Cookie`, plus the bearer token) and calls `whoami` and
  `list_mailboxes` (`include_folders: false`). Athena keeps their FreeScout user (id, name, role) and mailboxes with
  `checked_at`, and compares: every mailbox mapped to a project they're on (Admins: every project) must be in their
  list. Their card says "Signed in as Sam Rivera · Support, Billing"; People says "✓ All their projects' mailboxes",
  "✗ No access to Billing (Dokan)" or "Not connected", and an Admin can *Check again* for one person or everyone
  (`POST /settings/freescout-access/check[/{user_id}]`, `GET /api/users/{id}/freescout`). The supervisor tick checks
  everyone once a day in the background (one session per person, two seconds apart; reads only). When a check finds
  someone lost access they had, or their sign-in stopped working, the bell tells them and every Admin until a check
  finds it back.
- **Chat, as the person.** When someone chats with Athena (the chat app, a team-chat DM, their own Claude Code or Codex
  through its run bridge), their run gets `my_freescout` plus the tools in the table below, which go through
  freescout-mcp with **their** identity, so they see only what their FreeScout account sees. One MCP session per run,
  opened on first use and closed when the run ends. Writes are audited (`freescout_people.note`, `.tag`, `.draft`,
  `.close`); reads are not. Without a connection only `my_freescout` is offered, and it says where to connect.
- **Never.** Background work (the proactive loop, intake, approved actions, voice) never gets a person's FreeScout.
  Athena never offers freescout-mcp's tools that email someone or delete something: `send_reply`,
  `forward_conversation`, `create_conversation`, `remove_tag`, `remove_note`, `discard_draft`. Keep
  `FREESCOUT_REPLY_ENABLED` and `FREESCOUT_FORWARD_ALLOW` unset on freescout-mcp as well. Customer replies are still
  approved in Athena and delivered by the API connector.

| Tool (`my_freescout_…`) | What it does, as the person | Level |
| --- | --- | --- |
| `get_conversation`, `search_conversations` | read one conversation; search by text, mailbox, status, dates, customer, assignee, state, type, attachments, subject, body, tag, followed, number or id | L0 |
| `list_conversations` | one folder of a mailbox (unassigned, mine, starred, assigned, closed, drafts, spam, deleted), 50 a page | L0 |
| `customer_history`, `get_customer` | a customer's profile and recent conversations | L0 |
| `waiting_conversations` | active conversations waiting on the team's reply, longest wait first | L0 |
| `list_saved_replies`, `list_tags`, `list_assignees` | a mailbox's saved replies; the tags in use; the users the `assigned` filter takes | L0 |
| `ticket_volume` | conversations created per day, week or month, optionally by status, assignee or mailbox | L0 |
| `list_report_users`, `productivity_report`, `satisfaction_report`, `agent_stats`, `conversations_report`, `time_tracking_report` | FreeScout's Reports module: who can be reported on, and each report for a date range | L0 |
| `add_note`, `add_tag`, `save_draft` | an internal note; add tags (never removes one); a reply draft they send from FreeScout | L2 |
| `close_conversation` | close it (status only; nothing is emailed): an approval card in the chat, refused where there are no cards | L3 |

The report tools need FreeScout's paid Reports module and a FreeScout account allowed to open it (`list_report_users`
says so when either is missing). `SERVER_TOOLS` in `freescout_people.py` classifies every tool freescout-mcp has at the commit docker-compose.yml
builds (offered, internal or never), and a test checks that list against what Athena offers; when the pinned commit
changes, classify the new tools there.

| Endpoint | Who | What |
| --- | --- | --- |
| `GET /api/me/freescout` | the person | state in words, FreeScout user, mailboxes, access; never the sign-in |
| `POST /api/me/freescout` `{method, email, password}` or `{cookie}` | Admin, Lead, Support engineer | connect and check |
| `POST /api/me/freescout/test`, `/disconnect` | the person | check again; forget it |
| `POST /settings/connections/freescout/people[/test, /remove]` | Admins, Operators | the team's freescout-mcp |

### Crisp

In Crisp, create a plugin token (**Marketplace → Plugins → your plugin → Tokens**) for `identifier` and `key`. Then add a web hook for `message:send` pointing at `https://athena.example.com/webhooks/<name>`, and put its secret in `webhook_secret`.

- **Intake** takes visitors' text messages. Operator replies, notes and files are ignored.
- **Delivery** posts an operator message to the conversation.
- **Closing without a reply** (`features.no_reply_needed`, after a person approves): marks the conversation resolved and sends nothing. The token needs the scope `website:conversation:states`.

With `features: {crisp_history: true}`:

- **Catch-up.** Every `poll_seconds` (default 300), Athena lists the conversations with visitor messages no operator has read. It ingests any visitor message from the last `catchup_hours` (default 24) that the webhook missed. The webhook and the poll use the same key, `<session>:<fingerprint>`, so a message is never taken twice.
- **Following the chat.** The same poll reads the chats that changed: a teammate's reply in Crisp is recorded (who and
  when, never the text) and ends the customer's wait, a chat resolved there closes here, and a chat somebody opened but
  never answered is still taken. Open cases from before are read a few per poll until all are caught up.
- **Tools:**
  - `<name>_get_conversation` (L0): a conversation's recent messages, including private notes. Visitor messages are marked untrusted.
  - `<name>_add_note` (L1): a private note only operators see.

**Hugo first** (`hugo: escalations_only` on the connector, off by default; or `{"crisp": {"hugo": "escalations_only"}}`
in the product's settings when the connector names its `product`). Crisp's AI agent Hugo answers first, and Athena
doesn't race it for the same chat:

- A chat Hugo is handling is skipped: no case, no draft. The connector's `hugo:skipped` cursor counts them.
- A chat becomes a case, once, when it is escalated:
  - Crisp routes it to a human operator. Add the `session:set_routing` web hook; the token needs `website:conversation:routing`.
  - A person writes in it. Add the `message:received` web hook.
  - A person asks Athena to take it, with the `<name>_take_from_hugo` tool (L1).
  The poll (`crisp_history`) skips Hugo's chats the same way.
- Hugo's side of the chat is kept on the case (`case.meta.hugo`): the handoff note, what Hugo said, and the last 20 messages. The drafter sees it through `get_case` and doesn't repeat what Hugo already said or asked.
- Hugo is any operator message Crisp marks `automated`, or one from an operator id in `hugo_user_ids`. Set `hugo_user_ids` to the operator id Hugo writes as in your workspace, so a chat routed to Hugo itself doesn't count as escalated.

Athena reaches Crisp through its REST API (`CrispRest` in `connectors/crisp.py`). To use an MCP server instead, replace that class with one offering the same calls: unread and recent conversations, one conversation, messages, and send.

**Athena's own notes through Crisp's official MCP server.** Crisp runs an MCP server at `https://api.crisp.chat/mcp/`. It signs in with one workspace token, which only the workspace owner can create (**Crisp → Settings → Workspace Settings → Advanced configuration**). Everything it writes is the workspace's, not a person's. To let Athena read conversations and add its own private notes with it:

1. With `setup_ui` on, an Admin adds it under **Setup → Tools & MCP**: URL `https://api.crisp.chat/mcp/`, Authorization `Bearer <the workspace token>` (stored encrypted).
2. On the tool review, allow the read tools and `send_conversation_message_note` only. Leave the other `send_conversation_message_*` tools and anything that deletes, removes, blocks or bans unticked.

A mistake on that page can't let Athena message a visitor unreviewed. On a server whose host is `api.crisp.chat`, every `send_conversation_message_*` tool except the note, and every tool whose name contains `delete`, `remove`, `block` or `ban`, runs at L3 or above (a person approves it), whatever level is picked. When every tool is allowed, the server's own level is at least L3 too. The note keeps the level the Admin chose. This guard covers servers added in the console. A server listed in athena.yaml runs at the levels written there, so set those the same way.

### Chatwoot

In Chatwoot, go to **Settings → Integrations → Webhooks** and add `https://athena.example.com/webhooks/<name>` with the **Message created** event. Copy the webhook's secret into `webhook_secret`. Athena checks `X-Chatwoot-Signature` and refuses requests more than 5 minutes old. Without `webhook_secret` the webhook answers 401, so Chatwoot versions that don't sign webhooks can't send to it.

- **Intake** takes incoming customer messages only. Agent replies, private notes, and Athena's own messages are ignored. Set `inbox_ids` to limit it to some inboxes.
- **Delivery** posts an outgoing message to the conversation, so Chatwoot sends it on the conversation's own channel (web widget, email, WhatsApp, and so on). It is posted as the owner of `api_token`. Use an agent bot's token to have replies show as the bot.
- **Tools:** `<name>_get_conversation` reads the conversation's recent messages, including private notes.

### Slack bot

The team's own Slack app, under the team's chosen name and avatar. It needs `features: {slack_bot: true}`. The `chat_webhook` connector stays available as simple mode: one-way notices through an incoming webhook.

**Setup**

1. At [api.slack.com/apps](https://api.slack.com/apps), choose **Create New App → From an app manifest** and paste [`deploy/slack-app-manifest.yaml`](../deploy/slack-app-manifest.yaml). Replace `athena.example.com` with your Athena's public host.
2. Install it to the workspace. Put the **Bot User OAuth Token** (`xoxb-…`) in `SLACK_BOT_TOKEN` and **Basic Information → Signing Secret** in `SLACK_SIGNING_SECRET`.
3. Invite the bot to the team channel (`/invite @Athena`) and set `channel` to that channel's id (or `#name`). Set `alert_channel` to send notices that aren't about a case somewhere else.
4. Map reviewers to Slack users with `slack_user_id: U012AB3CD` in athena.yaml, or with `email`, which is matched against the Slack profile. The id is safer. Unmapped people can ask Athena questions but can't approve or use `/athena`.
5. Check it with `athena doctor`.

The connector's name is the URL path: a connector named `slack` listens at `/webhooks/slack`.

**What it does**

- **A thread per case.** The first notice about a case posts a parent message (case id, severity, product, title, console link) in the channel. Approval requests, SLA and stall alerts, delivery failures and Athena's own notes for that case then go in its thread. The thread is stored in `case.meta["slack"]`.
- **Approval cards** show the headline, case, confidence, reviewer note, the draft (truncated) and its evidence, with **Approve**, **Reject** and **Edit in console**.
  - **Confidence** is the writer's own estimate; the card says so when the claim check lowered it.
  - **Evidence** lists up to five items, checked ones first, then "and N more in the console". Email addresses, phone numbers and keys are hidden, mentions can't ping anyone, and a link always shows the site it opens. Mattermost and Telegram cards show the same. Telegram's **Edit in console** button needs a public `web.public_url`.
  - A button is only a request. The dispatcher checks the reviewer, their level, the revision and the content hash, as it does for the console.
  - **Reject** asks for a reason, and Athena reworks the draft from it.
  - After a decision, the card shows who decided and what happened. Errors such as a stale revision, a level that's too low, or a second click come back as a message only the clicker sees.
  - Clicks from unmapped people are refused and audited (`approval.unmapped_user`).
- **@Athena and DMs.** Athena answers in the thread, with the thread's earlier messages as context. In a case thread it works on that case. There are no permission prompts in chat: an L3+ tool call becomes a draft that waits for approval. Each person may ask `ask_limit_per_hour` times an hour (default 20) and, with `features: {slack_ask_budget: true}`, spend `ask_cost_per_day_usd` a day (default 2.00). Intent, knowledge first and Teach Athena are described in [FEATURES.md](FEATURES.md#ways-to-work-with-athena).
- **`/athena inbox | approvals | case <id> | briefing | status | help`** answers only the person who asked, acting as their mapped reviewer. Approving is done with the buttons.
- **"Hello Athena" DMs** (with `features.hello_athena`). Opt-in shift briefings with quests, nudges and handoff notes. See [FEATURES.md](FEATURES.md#ways-to-work-with-athena). Proactive DMs only go to people who said "Hello Athena", and only during their hours.
- **Privacy.** Channel posts hide emails, phone numbers, keys and card numbers, and the console shows the full draft. Customer text is escaped, so it can't mention `@channel` or inject links.
- **Project channels.** A product's `settings.slack_channel` (a channel id or `#name`) takes that project's case threads and approval cards to its own channel. A matching `routes:` entry still wins.
- **Shared channels get counts.** With `shared_counts: true`, a case notice that would land in the shared team channel (its project has no channel and no route matched) says only what is waiting and for which project, with a console link: no title, no customer text, no approval card. Approve those in the console or in the project's channel.
- **Security.** Every request must carry a valid `X-Slack-Signature`, and requests more than 5 minutes old are refused. Slack's retries are ignored because the first delivery was answered at once, and repeated events are dropped. Slow work runs in the background, because Slack gives up after 3 seconds.

#### Each person's own Slack (`features.slack_people`)

Each person can connect their own Slack account to the team's Slack app. Their own chat in the chat app can then search
their Slack, read the channels, threads and DMs they are in, and post as them. Nothing changes for anyone until an Admin
sets it up and the flag is on.

- **Setup.** Create (or update) the app from the newest [`deploy/slack-app-manifest.yaml`](../deploy/slack-app-manifest.yaml):
  it asks for the user scopes `search:read`, `channels:history`, `groups:history`, `im:history`, `mpim:history`,
  `channels:read`, `groups:read`, `im:read`, `mpim:read`, `users:read` and `chat:write`, and sets the redirect URL
  `https://<your Athena>/oauth/slack/callback` (Settings → Connections → Slack shows the manifest with your address
  filled in). Copy **Basic Information → Client ID** and **Client Secret** into the Slack connection, then turn on
  `features: {slack_people: true}`.
- **Keep the app internal to your workspace.** Never distribute it or submit it to the Slack Marketplace: Slack limits
  a distributed app's `conversations.history` and `conversations.replies` to one request a minute.
- **Connecting.** Your accounts → Your Slack → **Connect Slack** opens Slack in a new tab; the person clicks **Allow**.
  Athena keeps the user token (`xoxp-…`) encrypted with the server key and never shows it. The Slack account must be
  theirs: the member already linked to their Athena account, or, with none yet, a member of the same workspace whose
  Slack email is their Athena email (then it is linked too). Otherwise Athena keeps nothing and revokes the token.
  **Test** asks Slack who they are; **Disconnect** (and unlinking Slack on the first-day step, or deleting the account)
  revokes the token at Slack and deletes it.
- **What their chat can do.** Only in the person's own chat in the chat app, never in a team bot's thread or in
  background work: `my_slack` (status), `my_slack_search`, `my_slack_read` and `my_slack_channels` (L0), and
  `my_slack_post` (L3). **Every post waits for the person's own confirmation on a card**, including when their own
  Claude Code or Codex runs the chat (the run bridge). Messages written by anyone else are marked untrusted. Audit
  events: `slack_people.connected`, `.checked`, `.post` (channel and time stamp, never the text), `.disconnected`.
- **What the person is told.** "Athena reads your Slack only when you ask in your own chat, and only to answer you.
  What it reads goes to the AI that answers you. It never posts without your confirmation."
- A token Slack no longer accepts (revoked, or the account deactivated) shows as a problem on the card, and the chat
  offers only `my_slack` until they connect again.

### Mattermost bot

The same as the Slack bot (threads, approval cards, @Athena and DMs, `/athena`, "Hello Athena"), on a Mattermost bot account. It needs `features: {mattermost_bot: true}`. The `chat_webhook` connector stays available as simple mode.

**Setup**

1. Enable bot accounts (**System Console → Integrations → Bot Accounts**). Create a bot called `athena` with the owl as its picture, and copy its access token into `MATTERMOST_BOT_TOKEN`. Add the bot to your team and to the support channel.
2. Allow Athena's host as an integration target: **System Console → Developer → Allowed Untrusted Internal Connections**, if Athena is on a private network.
3. Create a slash command (**Integrations → Slash Commands**):
   - trigger `athena`, method POST
   - request URL `https://athena.example.com/webhooks/<name>`
   - copy its token into `MATTERMOST_COMMAND_TOKEN`
4. Set `action_token` to a long random secret (`openssl rand -hex 24`). Athena puts it in every button and dialog it sends and refuses any call that doesn't return it.
5. Set `channel` to the support channel's **id** (Channel → View Info), and `url` to your Mattermost address. Buttons call back to `web.public_url`, so Mattermost must be able to reach it.
6. Map reviewers with `mattermost_user_id` (or `email`, if Mattermost shows the bot email addresses).

**How it differs from Slack**

- Mentions and DMs arrive over the WebSocket API, which also covers DMs, where outgoing webhooks don't fire. It reconnects with backoff. Set `websocket: false` to turn it off, for example on a second Athena that only posts.
- Buttons are interactive message actions, and the console link is in the card text, because Mattermost buttons can't open links.
- Customer text can't `@mention` anyone or inject Markdown links.

### Discord bot

Customers' questions in the Discord channels you choose become cases, your team approves on cards with buttons, and the
approved answer goes in a thread on the customer's message. It needs `features: {discord_bot: true}`. An incoming
webhook (`type: chat_webhook`, `style: discord`) stays available for one-way notices.

**Setup** (Settings → Connections → Discord walks through it)

1. In the [Discord developer portal](https://discord.com/developers/applications), choose **New Application**. Under
   **Bot**, turn on **Message Content Intent** and save, then press **Reset Token** and paste the token in Athena. The
   Presence and Server Members intents stay off.
2. Press **Add it to your server**. You need Manage Server there. The link asks for exactly these permissions:

   | Permission | Why |
   |---|---|
   | View Channels | see the channels you choose |
   | Read Message History | read the questions |
   | Send Messages | post cards in the team channel |
   | Embed Links | show the draft on a card |
   | Create Public Threads | open the thread an answer goes in (not needed in a forum or a thread) |
   | Send Messages in Threads | write the answer there |

   For a private channel, also add the bot's role to that channel.
3. Tick the channels and forums Athena reads, with a product each. A single thread is added by its link.
4. Choose the team channel for approval cards and alerts. Cards show what customers wrote, so use a private channel only
   your team reads. Athena refuses to post them in a channel it reads, or one with a thread it reads. Leave it empty to approve in the console or
   another chat.
5. Say who is who: each person's Discord user id (User Settings → Advanced → Developer Mode, then right-click the person
   → **Copy User ID**), on the same page, on People, or as `discord_user_id` in athena.yaml. Discord doesn't give bots
   an email address, so nobody is matched by email.
6. **Test** checks the token, the intent and the permissions in every channel, and says what to change.

```yaml
features: {discord_bot: true}
connectors:
  - type: discord
    name: discord-bot
    settings:
      bot_token: ${DISCORD_BOT_TOKEN}
      channel: "112233445566778899"            # the team channel; keep ids in quotes
      channels:
        - {id: "223344556677889900", name: "#help", product: klasio}
```

**What it reads**

- Athena asks Discord for new messages every `poll_seconds`, and saves where it got to. Nothing is missed or read twice
  across a restart, and an edited message is never a second case. Changes to a message Athena has read are not picked up.
- A channel is read from the moment it is chosen. Older messages are left alone.
- **One conversation** is a thread, a forum post, or a message in a channel with what its author adds in the next ten
  minutes and every Discord reply to those. Someone who replies in another person's conversation and then asks their own
  question gets a case of their own.
- Messages from bots (Athena too), webhooks and people mapped to an Athena account are skipped. Attachments are named in
  the case, not downloaded.
- Private threads are read only when you add one by its link and invite the bot to it.
- When Discord says to slow down (429), Athena waits as long as it asks.

**What it sends**

- **Nothing without a person's approval**, not even an acknowledgment. The answer goes once, in the thread on the
  customer's message or in the thread or forum post they wrote in. A long answer takes up to five messages.
- When Discord doesn't confirm a message, the draft waits for a person instead of being sent again. A person's retry
  first looks for the message in the thread.
- **Approval cards** have **Approve**, **Reject** (asks for a reason) and **Edit in console**. A button is only a
  request: the person's role, level, products, the revision and the exact text are checked as in the console. An unmapped
  person is refused, audited (`approval.unmapped_user`) and privately shown their own id to send to an Admin.
- Messages ping nobody, and customers' text on cards can't mention, hide a link or change the layout.

**How it connects.** Messages are read over Discord's web API. Clicks arrive on a connection the bot opens itself, which
receives no messages. So Athena needs no public address, and there is no Discord public key to set up. Run one Athena
per bot.

**Not there yet:** questions to @Athena, DMs, slash commands, "Hello Athena", a team channel per product
(use `routes:`), and recording answers your team writes in Discord by hand.

### Routing team notices

With `features: {chat_routing: true}`, the `slack`, `mattermost`, `discord`, `telegram` and `chat_webhook` connectors take `routes:`, which send a product, severity, case kind or notice kind to its own place:

```yaml
  - type: slack
    name: slack
    channel: "#support"                       # the default
    routes:
      - {product: klasio, channel: "#klasio-support"}
      - {severity: [sev1, sev2], channel: "#support-urgent"}
      - {kind: community, channel: "#community"}
      - {notice: briefing, channel: "#support-leads"}
  - type: telegram
    team_chat_ids: [-1001]
    routes: [{severity: sev1, chat_id: -1002}]
  - type: chat_webhook
    url: ${SLACK_WEBHOOK_URL}
    routes: [{product: dokan, url: "${DOKAN_WEBHOOK_URL}"}]
```

- **Conditions:**
  - `product` matches the case's product record (the products table, filled from `products:`) or its product name.
  - `severity` matches `sev1`–`sev4`.
  - `kind` is the case kind: `customer`, `community`, `web_change`, `release` or `internal`.
  - `notice` is the notice kind (`dispatch.NOTICE_KINDS`, such as `approval`, `sla_risk` or `briefing`).
  - A value can be a list.
- **Matching.** Every condition in a route must match, and the first route that matches wins. A notice that matches no route goes to the connector's default: `channel` (or `alert_channel` for notices without a case), all of `team_chat_ids`, or `url`.
- **Targets.** Each route names its target with the connector's own setting: `channel`, `chat_id` or `url`. A route without one, without a condition, or with an unknown key stops Athena at start.
- **Moving threads.** A case keeps its Slack thread while its route stays the same. If the route changes, for example when triage sets the product, the next notice opens a thread in the new channel.

### Uptime Kuma

Add a **Webhook** notification. Set the URL to `https://athena.example.com/webhooks/monitoring`, the body to "Preset – application/json", and add the header `Authorization: Bearer <token>`.

### Alertmanager

```yaml
receivers:
  - name: athena
    webhook_configs:
      - url: https://athena.example.com/webhooks/monitoring
        http_config: { authorization: { credentials: <token> } }
```

### ElevenLabs

- **Post-call webhook:** `https://athena.example.com/webhooks/voice`, with the HMAC secret set to `webhook_secret`.
- **Server tools:** point each tool at `https://athena.example.com/voice/tools/<tool>` with the header `x-athena-voice-secret`. Available tools:
  - `find_customer_case`
  - `get_case_status`
  - `search_product_knowledge`
  - `create_support_case`
  - `append_case_note`
  - `get_known_incidents`
  - `request_callback`
  - `request_human_transfer`
- Case lookups require the caller's email to match the case. An email address isn't a secret, so `caller_check: status_only` (the default, also for a connection that doesn't set it) speaks only the case's status; `caller_check: email` also reads out the title, summary and last update. Under `status_only`, a note, callback or transfer request on a named case is stored as a team note marked "not verified": the AI reads it as untrusted and doesn't answer it as the customer. Under `email`, it joins the case as the customer's message.
- `tools_off: [get_known_incidents, …]` stops offering those tools: a call to one answers 404.
- The agent's first message must disclose that it is an AI assistant.

#### Voice for chat (read aloud, voice mode, dictation)

The chat app reads replies aloud and hears dictation with the team's ElevenLabs account instead of the browser's own
voices. An Admin sets it on **Settings → Connections → Voice → Voice for chat**:

| Field | What to enter |
| --- | --- |
| API key | An ElevenLabs API key (ElevenLabs → Developers → API keys). If you limit the key's permissions, leave text to speech, speech to text and reading voices on (reading the user lets the Test show the plan's characters). Kept encrypted with the server key and never shown again. Without one saved, `ELEVENLABS_API_KEY` from the environment is used. |
| Voice | One of the account's voices (`GET /v2/voices`), with ElevenLabs' sample to play. A new key starts on the first ready-made voice. |
| Reading model | `eleven_flash_v2_5` (default: fastest, half the price per character) or `eleven_multilingual_v2` (most natural). |
| Speech-to-text | `scribe_v2` (default) or `scribe_v3`. ElevenLabs' current docs no longer list `scribe_v1`. |
| Read aloud a day / Dictation a day | Each person's allowance: characters read (default 20,000) and minutes dictated (default 15). When it's used, the chat says so and uses the browser's voice and recognition until midnight UTC. |
| Read replies aloud with this voice / Listen with ElevenLabs | Turn either half off. |

**Test** lists the voices, reads the plan, reads "Hello from Athena." with the chosen voice and model, and transcribes
that sample back (a few characters and a second of speech-to-text). The card beside the form shows this month's
characters read aloud, minutes dictated and how many people used it.

How it works: the browser never sees the key. The chat app calls Athena through its bridge (`/api/athena/voice/*`), and
Athena calls ElevenLabs with `xi-api-key`:

- `GET /api/voice/config` → `{speak, dictate, voice, model, today: {chars, chars_cap, seconds, seconds_cap}}`
- `POST /api/voice/speak` `{text}` → `audio/mpeg`, streamed as it arrives from `POST /v1/text-to-speech/{voice_id}/stream`
  (`output_format=mp3_44100_64`). Markdown and code are taken out first, at most 5,000 characters are read per
  request, and longer text goes to ElevenLabs in pieces of about 1,500 characters split between sentences (each with
  the previous piece as `previous_text`). The chat app itself sends a reply a few sentences at a time, so the voice
  starts quickly and the sentence being read is highlighted.
- `POST /api/voice/transcribe` `{audio (base64), mime, seconds, language}` (or multipart with `file`) → `{text, language,
  seconds}`, from `POST /v1/speech-to-text` (multipart: `model_id`, `file`, `language_code` from the person's language).
  Recordings come from the browser's MediaRecorder (webm or ogg with Opus, mp4 on Safari), up to 2 minutes and 10 MB.

Every signed-in person may use it; 409 means it isn't set up, 429 that their day's allowance is used, 502/503 that
ElevenLabs refused or is busy (in words). Audio isn't stored by Athena or the chat app. Settings changes are audited
(`chat_voice.settings`, `chat_voice.test`, `chat_voice.key_forgotten`), never with the key.

### Facebook

Meta discontinued the Groups API in April 2024. Athena never scrapes. Community managers submit group posts to the `manual` connector:

```bash
curl -X POST https://athena.example.com/webhooks/community-intake \
  -H "Authorization: Bearer $ATHENA_INTAKE_TOKEN" -H 'content-type: application/json' \
  -d '{"platform":"facebook-group","author":"…","title":"…","body":"…","url":"…"}'
```

Approved replies go to a "to post" queue for a person to publish. For Facebook *Pages*, use an MCP server or a custom connector built on the Graph API.

## Pager

L5 means **Athena calls** (`features: {pager: true}`, `src/athena/connectors/pager.py`). A page reaches one person at a
time, up the product's ladder (on-call, backup, lead), until someone acknowledges:

- **Slack or Mattermost:** an urgent DM with an **I've got it** button to the person (Slack by their `slack_user_id`;
  Mattermost through their "Hello Athena" DM), and on the first page `@channel` in the product's alert channel.
- **Phone:** `pager.phone: twilio` places a call that reads the page out; pressing any key acknowledges it (the call's
  acknowledgment URL carries a token only that call had). `pager.phone: elevenlabs` calls through an ElevenLabs agent
  (`elevenlabs_agent_id`, `elevenlabs_phone_number_id`); acknowledge it in chat or the console.
- **PagerDuty** (optional): one Events v2 incident per page (`dedup_key athena-<page>`), acknowledged with the page.

Nobody acknowledges within `repeat_minutes`: the next person is paged, through the ladder `rounds` times; then the
whole team gets a `page` notice. Every page and acknowledgment is in the audit log (`page.started`, `page.sent`,
`page.acked`, `page.exhausted`) and on the case as a note. Acknowledge from the button, the phone, or
`POST /api/pages/{id}/ack`.

Pages start three ways: the `page_person(case_id, reason)` tool (for a risk of data loss, exposed credentials or a
security problem), code that needs a person urgently, and every L5 action that starts waiting for approval
(`page_l5: alone` while nobody is on shift, `always`, or `never`). The paged person approves the L5 action; it never
runs without them (`policy.restricted_reviewers`: unset, 1 with the pager on and 2 without it; set 2 to keep a second
reviewer with the pager). Only Admins and Leads may reduce how many people approve an L5 action. So someone else with the
`settings` permission turns the pager on only where the number stays the same, for example with `restricted_reviewers: 2`.

```yaml
features: {pager: true}
pager:
  repeat_minutes: 10
  rounds: 2
  page_l5: alone                       # alone | always | never
  ladder: [oncall-id, backup-id, lead-id]
  products:
    flywp: {ladder: [flywp-oncall, flywp-lead], alert_channel: "#flywp-alerts"}
  phone: twilio                         # none | twilio | elevenlabs
  phones: {oncall-id: "${PHONE_ONCALL}"}
  twilio_account_sid: ${TWILIO_ACCOUNT_SID}
  twilio_auth_token: ${TWILIO_AUTH_TOKEN}
  twilio_from: ${TWILIO_FROM}
  pagerduty_routing_key: ${PAGERDUTY_ROUTING_KEY}
```

## n8n workflows per product (L4 actions)

Connectors bring work in; MCP servers and n8n act. With `features: {n8n_tools: true}`, a webhook workflow is an Athena
tool, `n8n_<name>`. A lead can add one in the console (`POST /api/n8n-tools`, docs/FEATURES.md), or the operator
declares it per product in athena.yaml:

```yaml
automation:
  n8n:
    workflows:
      - name: refund                 # the tool becomes n8n_refund_<product slug>
        product: Klasio
        url: https://n8n.example.com/webhook/athena/klasio/refund
        description: Refund the customer's last Klasio payment through its billing.
        input_schema: {type: object, properties: {order_id: {type: string}, reason: {type: string}}, required: [order_id]}
        auth_header: X-N8N-Token
        secret_env: ATHENA_N8N_REFUND_TOKEN   # the env var's NAME; it must start with ATHENA_N8N_
      # - {name: licence_reset, product: Klasio, ...}
      # - {name: plan_change, product: FlyWP, ...}
```

- **Level:** each one is L4 by default (`changes_customer_data: true`). A call never runs by itself. It becomes an
  action draft with the exact input, and it runs only when a person cleared for L4 approves. While nobody is on shift
  (alone mode, #98), the action waits in that queue for the next shift, whose first card for the case has its Approve button.
- **Product:** a workflow runs only on its product's cases.
- **Runs once:** the call carries `X-Athena-Idempotency-Key: <draft>:r<revision>`, and a second execute of the same
  approval is refused. Pass the key on to the billing system so a retry can't refund twice.
- **Result:** the call body includes `callback_url`. The workflow POSTs its result there as JSON, and Athena notes it on
  the case (an internal message from `n8n`) and in the audit (`n8n_tool.result`). Each call's URL carries its own token
  and answers once.
- **Example:** [`deploy/n8n/refund.json`](../deploy/n8n/refund.json) is a refund workflow to import into n8n. It
  refuses calls without an approval key, refunds through the product's billing with the same key, answers Athena, and
  posts the result back.

The declared workflows are saved at start. A change in athena.yaml updates the tool, and an unchanged one writes nothing.

## Managed inbound webhook endpoints

Behind `features: {inbound_webhooks: true}`. Any tool that can send an HTTP request can open cases in one inbox, without a code change. Each endpoint has its own URL and revocable secret and is bound to **one inbox**: a connector instance, optionally narrowed to a product (and so a team). What it receives becomes a customer message on that connector, so the case lands in the same scope as that inbox's other cases. A case made by an endpoint bound to Klasio is invisible to someone whose teams don't include Klasio, and a case from a personal inbox is visible only to its owner and their team. The existing `POST /webhooks/<connector>` routes are unchanged.

**The product.** An endpoint's cases take the endpoint's own product. With none, they take the product the inbox is attached to (Settings → Connectors), as every other case of that inbox does. An endpoint whose product is not the inbox's attached one is refused when it is made, and a delivery that finds the two disagree (the inbox was attached later) is a 422 `binding_conflict` that creates nothing: change one of them.

**An endpoint never sends.** It creates cases and messages and nothing else. Athena sends no acknowledgment for its cases, with or without the SLA clock, because the sender chose the conversation. Replies stay behind approval as usual:

- A **custom endpoint** (a field mapping, or the `message` preset) has no reply channel. Its sender names the conversation, so a case's `thread_ref` is namespaced (`in:<endpoint id>:<ref>`): it can never equal or join a real helpdesk or chat conversation, and nothing is ever looked up, closed, assigned or delivered with it. Such a case says "this case came from a webhook and has no reply channel", and approving a customer reply on it is refused before anything is sent. A person answers in the inbox's own tool.
- The **`crisp` and `chatwoot` presets** keep the tool's own conversation id, because the case is that conversation and replies go to it, behind approval.

Inbound text is marked untrusted to the model: the case title and the customer's name, address and messages, on every path that gives a case to a model (the team's AI, a check of a draft, a person's own AI, a remote MCP client). The whole record is redacted of secrets first.

**Create one** (people with the `connections` permission: Admins and Leads, and Engineers once an Admin grants it; Settings → Webhooks, or the API):

```
POST /api/webhook-endpoints
{"name": "klasio-chat", "connector": "crisp", "preset": "crisp", "product_id": "prd_klasio"}
→ {"id": "whe_…", "url": "https://athena.example.com/webhooks/in/whe_…", "secret": "whk_…", "signature": "none", …}
```

The secret is returned **once**, here and from `POST /api/webhook-endpoints/{id}/rotate-secret`, and the Settings page shows it once too (as the full URL to give the sender). Afterwards it is masked (`••••ab12`), stored encrypted with `ATHENA_SECRET_KEY` (and re-encrypted by `athena secret-key --rotate`), and replaced in logs, tool output and model input. Deleting an endpoint asks for its name.

| API | |
|---|---|
| `GET /api/webhook-endpoints`, `GET /{id}` | list and read (secret masked) |
| `PATCH /{id}` | change settings; `{"enabled": false}` switches it off at once. The secret changes only by rotating |
| `POST /{id}/rotate-secret` | a new secret; the old one gets 401 immediately. For a sender that signs, pass the new `signing_secret` |
| `DELETE /{id}` | remove it and its delivery log |
| `POST /{id}/test`, `POST /preview` | **test delivery**: `{"payload": {...}}` shows the event it would become and any mapping errors, and creates nothing |
| `GET /{id}/deliveries` | the last 100 deliveries: status, outcome, whether it was a duplicate, case. Never a body or a secret |

An endpoint on someone else's personal inbox is "not found" to everyone else, and a `team_id` (with `features.team_scope`) shares the endpoint with that team only.

**Two ways to authenticate**, by who makes the secret:

1. **The secret in the URL (the default, `signature: "none"`).** Athena makes the secret (`whk_…`). The sender posts to `<url>?key=<secret>` (or `?token=<secret>`), or sends it as `Authorization: Bearer <secret>` or `X-Athena-Secret: <secret>`. Use this for any sender that can't sign, such as Crisp's website hooks and Chatwoot before 4.13. The URL is then a credential: keep it out of chats and screenshots.
2. **A signature with the sender's own secret (`signature: "crisp" | "chatwoot" | "github" | "hmac_sha256"`).** Some senders make a secret themselves and sign every request with it (HMAC-SHA256). Athena cannot choose it, so paste it in as `signing_secret` when creating the endpoint, and again when you rotate. It is never shown or returned afterwards. It must be 16 to 256 characters, and a secret you pasted has no `whk_` prefix. Schemes: `crisp` (`X-Crisp-Signature` over `[timestamp;body]`, with `X-Crisp-Request-Timestamp`), `chatwoot` (`X-Chatwoot-Signature: sha256=…` over `timestamp.body`, with `X-Chatwoot-Timestamp`), `github` (`X-Hub-Signature-256` over the body), `hmac_sha256` (`X-Athena-Signature` over `X-Athena-Timestamp.body`, or over the body alone with `tolerance_seconds: 0`). A signed endpoint refuses the bare secret.

What protects a pasted signing secret: it is encrypted at rest with `ATHENA_SECRET_KEY`, left out of every API answer, delivery log and audit entry, and replaced in logs and model input (each worker learns it from the database when it first uses it and at startup, so it holds with several workers). A signature is stateless: any worker can check it with the stored secret, and a captured request can't be sent again later because its timestamp is refused after `tolerance_seconds` (default 300) and its message id is already recorded. A secret that can't be decrypted (the install's key changed) is a 401 in the delivery log, never a 500: rotate it.

A plain-secret endpoint checks the secret before reading the body, and a signed one needs its signature header first. Secrets are compared in constant time. Rotating or disabling applies on the next request.

| Status | Meaning |
|---|---|
| 200 | accepted, `duplicates: 1` for a redelivery, or `ignored` (an event the endpoint understood and chose not to turn into a case) |
| 400 | the body isn't JSON |
| 401 | bad or missing secret or signature, a stale timestamp, or a secret that can't be read |
| 404 | unknown or disabled endpoint |
| 413 | body over `max_body_bytes` (default 256 KiB, at most 1 MiB), whether declared or streamed |
| 422 | the payload doesn't fit the mapping or preset (the message names the field that found nothing), or `binding_conflict` |
| 429 | over `rate_limit_per_minute` (default 60) for the endpoint, or too many failed attempts from one client address (`Retry-After` is set) |

**Limits with several workers or a proxy.** The rate limit and the failed-attempt throttle are counted in each worker process, so with N workers the real ceiling is up to N times the setting. The throttle is checked before the secret is, per client address: behind a reverse proxy that is not in `web.trusted_proxies`, every sender shares the proxy's address, so one sender's wrong secrets can lock out the rest. Set `web.trusted_proxies` to your proxy.

**Joining a conversation.** A delivery with a `thread_ref` joins the open case with that ref in the same inbox **and the same product** (an endpoint with no product joins only cases with no product), so two endpoints can never reach each other's product-bound cases. A custom endpoint's refs are also namespaced by endpoint (above), so two custom endpoints never share a case, and neither reaches a real conversation.

**Dedupe.** A delivery's key is the sender's own id (the mapped `idempotency_key`) or, without one, a hash of the body, namespaced by endpoint, so redelivering the same payload creates no second case or message. A key over 200 characters is hashed, not cut. A Crisp or Chatwoot payload with no message id falls back to the body hash. The `crisp` and `chatwoot` presets use the connector's own key, so a message the native webhook or the catch-up poll already took isn't taken again. That key is shared by every preset endpoint on the inbox, so use one `crisp` endpoint per Crisp inbox. An event that fails part way is retried by intake with its endpoint, product and scope intact.

**Readings of the payload.**

- Presets: `crisp` (a visitor's `message:send`, read by the Crisp connector's own parser; other events, operator messages and another website's payloads are ignored or refused), `chatwoot` (a customer's `message_created`) and `message` (the common chat shapes: `text`, `conversation_id`, `user.email`, and so on, tried in order). `crisp` and `chatwoot` need a connector of that type.
- Field mapping, for anything else:

```json
{"body": "message.text", "thread_ref": ["conversation.id", "ticket_id"], "subject": "title",
 "customer": {"name": "user.name", "email": "user.email", "external_id": "user.id"},
 "idempotency_key": "message.id", "event_type": "kind", "accept_events": ["message.created"]}
```

Paths are dotted names with `[n]` indexes (`data.items[0].id`). A list is tried in order. Nothing is evaluated: no wildcards, filters or expressions. `body` is required. `thread_ref` joins a conversation (without one every delivery opens a case). `accept_events` filters on the sender's own event name. Fields not listed are never read: the payload can't choose the inbox, product, case, event type or approval level. Values are length-limited, `customer.email` must look like an address, and a `thread_ref` is limited to letters, digits and `_ . : @ + = -` because connectors put it in an API path (and they quote it there too).

### Walkthrough: Crisp

Have a `crisp` connector running (see [Crisp](#crisp)): it is the inbox the endpoint feeds. Crisp has two kinds of web hook, and they authenticate differently.

**A. A website web hook (the default: no signature, the secret in the URL).**

1. In Athena, **Settings → Webhooks → New webhook**: a name (for example `klasio-chat`), Inbox = your Crisp connector, "Reads the payload as" = crisp preset, "How the sender proves itself" = the secret in the URL, and a Product if its cases belong to one. Create it.
2. Copy the URL Athena shows once. It ends in `?key=<secret>`. It cannot be shown again.
3. In Crisp, open the website's settings, then **Advanced configuration → Web Hooks → Add a Web Hook**. Give it a name, paste Athena's URL (with `?key=…`) as the endpoint URL, choose the `message:send` event, and press **Add Hook Target**.
4. In Athena, use **Test delivery** on the endpoint with a sample `message:send` payload to see the case it would make. Then send a message from the chat widget: the case appears in that inbox's scope, and Recent deliveries shows `accepted`.

**B. A plugin web hook (signed with the secret Crisp issued).** Plugin hooks are signed, and the secret is Crisp's, not Athena's.

1. In Crisp, open the Marketplace, then your plugin, then **Settings → Events → Create Web Hook**. Set the URL to the endpoint's plain URL (no `?key=`) and the event to `message:send`. Copy the signing secret Crisp shows.
2. In Athena, create the endpoint as above, but choose "signed requests: crisp" and paste Crisp's secret into "Signing secret". Athena shows only the URL, with no secret to copy.
3. Athena checks `X-Crisp-Signature` and `X-Crisp-Request-Timestamp` on every request and refuses any older than 5 minutes. If Crisp ever gives you a new secret, use **Rotate** and paste it again.

Either way the endpoint keeps Crisp's own conversation id, so replies to that case still go to Crisp, behind approval. To retire it, switch the endpoint off, rotate it, or delete it: Crisp's next call gets 404 or 401.

### Walkthrough: Chatwoot

1. In Athena, create an endpoint with Inbox = your Chatwoot connector and "Reads the payload as" = chatwoot preset.
2. In Chatwoot, **Settings → Integrations → Webhooks → Add new webhook**: set the URL and tick **Message created**.
3. **Chatwoot 4.13 or later signs webhooks**, with a secret Chatwoot makes and shows on the webhook: choose "signed requests: chatwoot" in Athena, leave the URL plain and paste that secret as the signing secret. Athena checks `X-Chatwoot-Signature` (`sha256=` over `timestamp.body`) and `X-Chatwoot-Timestamp`.
4. **Older Chatwoot sends no signature.** Keep the default (the secret in the URL) and paste the URL Athena showed once, ending in `?key=<secret>`.

## Browser

Athena can open a web page in a real browser: to see the error a customer sees, check that a fix is live, or show a
colleague what a page looks like. It is off until an Admin turns on `features: {browser_tools: true}` and sets it up in
Settings → Services → Browser. Installing it: [DEPLOYMENT.md](DEPLOYMENT.md#the-browser-the-browser-profile).

| Tool | Level | What it does |
|---|---|---|
| `browser_navigate` | L1 | opens an address |
| `browser_snapshot` | L1 | reads the page: its text, and its buttons, links and fields |
| `browser_screenshot` | L1 | keeps a picture with the case |
| `browser_wait_for` | L1 | waits until a text shows or is gone, or for up to 10 seconds |
| `browser_console` | L1 | the page's own messages and errors |
| `browser_network` | L1 | the requests the page made, without cookies and sign-in headers |
| `browser_close` | L1 | closes the page |
| `browser_click`, `browser_type`, `browser_select` | L4 | click, type or choose, **after a person approves** |

**What she may open.** Only `http` and `https`, and never an address inside your network unless
`diagnostics_allow_private_targets` is on. An Admin can list the allowed sites (`example.com`, `*.example.com`), and a
shorter list for one product: a case of that product needs a site to be on both. When a run touches cases of two products,
a site must be on both products' lists. The lists also cover what a page loads,
so add the sites its styles, scripts and pictures come from, or the page may look broken.

**Approving a click.** The card shows a picture of the page, the element in the page's own words and where it leads. The
page stays open for up to 30 minutes and the approval works on that page only. If it changed, closed or timed out, nothing
is clicked and Athena has to ask again. The card's text can't be edited: approve it, or reject it and say what to do instead.

**Screenshots** appear on the case page under *Screenshots* and open at full size. Athena can cite one as evidence
(`att_…`) in `draft_resolution` and `resolve_case`. Only people who may see the case can open it. It is never sent to a
customer or a tracker, and the AI doesn't get the picture unless an Admin chooses "The team's AI sees them too" (Claude
through the API only). They are deleted with the case's other data by your retention settings.

**Limits.** Each run has its own empty browser, closed when the run ends. At most 4 are open at once, 3 of them waiting
for an approval; one page may load 25 MB. She can't sign in to a site, and she refuses to type a secret she knows. Each
click or text is its own approval, on a page as it was then, so a form with several steps isn't practical yet.

## MCP servers

```yaml
mcp_servers:
  - name: hosting
    command: npx
    args: ["-y", "@acme/hosting-mcp"]
    env: { HOSTING_API_TOKEN: "${HOSTING_API_TOKEN}" }
    level: 1                       # read-only diagnostics run freely
    allow: [site_status, php_error_log, backup_history]
  - name: hosting-actions
    url: https://mcp.acme.internal/actions
    headers: { Authorization: "Bearer ${HOSTING_MCP_TOKEN}" }
    level: 4                       # every call becomes an approval request
```

Tools appear to Athena as `mcp__<server>__<tool>`. Use the `level` field to say what a server's tools are allowed to do. Split read-only and mutating tools into two entries with different levels.

`levels: {tool_name: n}` sets one tool's level over the server's `level`. With `setup_ui` on, Admins can also add a remote server (a URL) in the console under Setup → Tools & MCP: Athena lists its tools first, each starting at a level from its own hints (read-only L1, destructive L5), and nothing is added until the Admin has chosen. Those servers live in the database with their headers encrypted by the server key. A server that runs as a command stays in athena.yaml; the page writes the lines to paste.

**Tools** on a connected server opens its tool list. There an Admin can set many tools at once (by name, `list_*`, or all
of them) and change the server's default level. **Preview** shows how many tools change and which ones would need fewer
people to approve; nothing is saved until **Save tools**. Levels set by hand are kept unless the Admin ticks the box to
change them too. A new default level still follows each tool's hints: destructive tools stay at L5 and read-only ones at
L1 or lower.

Only Admins and Leads lower the approval level of a destructive tool (`tool_levels.py`). An Engineer or a Viewer who was given the `settings` permission can raise it or turn the tool off, and changes tools that aren't destructive as before. This holds on the Tools & MCP page, in Settings → Configuration and in chat, and covers whatever would lower one: its own level, the server's default, the server's address, `acp_client_mcp_level`, and the approval line in `policy`, which also holds up a product's own lower level. A tool is destructive when its server's hints say so. While Athena isn't connected to a server it can't tell, so each of its tools counts. `athena.yaml` and the command line are the operator's and aren't limited.

`origins` limits which runs are offered a server's tools. Leave it out and every run gets them. The values are
`proactive` (Athena's own background work), `draft` (a draft someone asked for, or a background draft on an owner's own
AI), `web` (the chat app), `acp` (an editor), `cli` (the terminal), `slack` and `mattermost` (a chat with Athena's
bot there), `mcp` (an MCP client connected to Athena) and `voice`. `chat` stands for `web`, `acp`, `cli`, `slack` and
`mattermost` together. A run that isn't offered a server never sees its tools in
its tool list, and a call to one is refused as an unknown tool. An action someone already approved still runs.

```yaml
mcp_servers:
  - name: crm
    url: https://mcp.acme.internal/crm
    level: 1
    origins: [chat, draft]       # people's chats and drafts; never Athena's own background work
```

For a server added in the console, **Offered to** on its Edit form sets the same thing. Every box ticked means every run.

## Writing a connector

```python
from athena.connectors.base import Connector, Delivery, register
from athena.events import InboundEvent

@register
class Zendesk(Connector):
    type = "zendesk"
    capabilities = frozenset({"intake", "deliver"})

    async def poll(self) -> list[InboundEvent]:
        ...  # use self.http, self.cursor()/self.save_cursor() for incremental sync

    async def deliver(self, d: Delivery) -> str:
        ...  # post d.body to ticket d.thread_ref; return the provider's message id
```

Import the module in `connectors/__init__.py` (or anywhere before `Athena(...)` is constructed), then add `- type: zendesk` to `athena.yaml`.
