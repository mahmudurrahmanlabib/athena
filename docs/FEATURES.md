# Features

Everything Athena does today (v0.1). Items marked *planned* are tracked in [ROADMAP.md](ROADMAP.md).

- [One agent, ten hats](#one-agent-ten-hats)
- [Proactive operation](#proactive-operation)
- [Case lifecycle](#case-lifecycle)
- [Incidents and monitoring](#incidents-and-monitoring)
- [Approvals and delivery](#approvals-and-delivery)
- [Knowledge and memory](#knowledge-and-memory)
- [Engineering coordination](#engineering-coordination)
- [Community and web intelligence](#community-and-web-intelligence)
- [Voice support](#voice-support)
- [Agent tools](#agent-tools)
- [Ways to work with Athena](#ways-to-work-with-athena)
- [Connectors](#connectors)
- [Model providers](#model-providers)
- [Security and safety](#security-and-safety)
- [Reporting and metrics](#reporting-and-metrics)
- [Deployment and operations](#deployment-and-operations)
- [Not included yet](#not-included-yet)

## One agent, ten hats

Athena is a single agent that plays every support role. It puts on whichever role a task needs. All roles share one case record, one memory, and one set of guardrails. The roles are defined in `src/athena/skills/`.

| Hat | What Athena does wearing it |
|---|---|
| Triage | Identifies product, category, and affected resource. Sets severity by impact (sev1–sev4) and checks for related incidents and duplicate cases. Flags security concerns, lists missing information, and records the result on the case. |
| Technical investigation | Works from evidence: errors, timestamps, diagnostics, releases. Writes hypotheses with the check that settles each one, labels findings *Confirmed* or *Suspected*, and gathers reproduction steps for defects. |
| Customer care | Drafts replies, information requests, progress updates, and resolutions in plain language with numbered steps. Matches the customer's channel and urgency. Never invents ETAs or commitments. |
| Infrastructure monitoring | Confirms alerts from outside, scopes the blast radius, keeps one incident per root cause, and writes incident summaries. Verifies recovery before resolving. Proposes remediation without assuming it happened. |
| Developer liaison | Searches for duplicate issues, files structured escalations, and tracks state from open through merged, released, and deployed to verified. Chases overdue updates. |
| Knowledge management | Cites knowledge it relies on, flags outdated entries, and proposes new procedures and known issues after verified resolutions. |
| Community intelligence | Classifies forum, Reddit, WordPress.org, and Facebook items. Replies only when useful, drafts public replies for moderator approval, and escalates real defects. |
| Web change intelligence | Classifies page changes (cosmetic, docs correction, breaking change, pricing, security advisory, status) and routes the ones that matter. |
| Voice support | Summarizes call transcripts, continues the case, and makes sure promises made on the call (callbacks, updates) happen. |
| Meetings and coordination | Prepares briefings, turns meeting notes into case notes and reminders, and surfaces what needs the team today. |

## Proactive operation

- **Always-on loop.** `athena serve` polls connectors, runs the supervisor, and works whatever needs attention every `proactive.interval_seconds` (default 60 s).
- **Attention queue.** New messages, rejected drafts, engineering updates, stalled cases, and closed cases awaiting a learning pass are all flagged. Athena works them in severity order, up to `max_concurrent_runs` at once.
- **Incident investigation.** New and recovering incidents are investigated automatically. Turn this off with `investigate_incidents: false`.
- **Deterministic supervisor.** Follow-ups, Ready-to-close marks, first-response SLA alerts, stalled-case alerts, overdue engineering nudges, and stuck-delivery checks run as plain code, with no model involved.
- **Supervisor-only mode.** Without model access, Athena keeps tracking cases, running follow-ups and SLAs, collecting approvals, and paging humans about cases that need attention.
- **Daily briefing.** At `daily_briefing_hour` local time, Athena posts new and resolved counts, pending approvals, follow-ups due, open incidents, urgent cases, overdue engineering updates, and agent errors.
- **Cost guards.** Each case is capped at 6 runs per hour. After 3 consecutive failures, the case is handed to a human. `max_turns` caps every run.
- **Operator note.** Every proactive run ends with a short internal note on the case: what was done, what is waiting on a human, and what comes next.

## Case lifecycle

- **One event contract.** Every source is normalized to an `InboundEvent` with a type, source, idempotency key, correlation id, and payload.
- **Deduplication.** Redelivered webhooks and overlapping polls are ignored, keyed by `source + idempotency_key`.
- **Threading.** Replies join their existing case by channel thread. Customers are matched by email or per-channel id.
- **Automatic acknowledgment.** Off by default. With `policy.auto_acknowledge: true`, new tickets get a templated acknowledgment (L2) with their case reference, sent without a person reading it. It was on by default before issue #51: an install that relied on that must now set it. A value already in `athena.yaml`, or saved in the setup wizard or in Settings, is kept.
- **Continuous conversation.** When a customer replies, follow-ups that haven't been sent are cancelled and pending drafts are superseded, so nobody approves a reply written before the customer's latest message.
- **Reopening.** A message on a resolved or recently closed case (within `reopen_window_days`) reopens it. An older closed case gets a new, linked case.
- **Statuses.** new → triaged → investigating → awaiting_customer / escalated → resolved → closed.
- **Resolution needs evidence.** A case can't be resolved without verification evidence such as a health check, backup run, deployed fix, or customer confirmation.
- **Two follow-ups.** Follow-ups go out at 24 h and 72 h after resolution, through approval by default. They are skipped if the case was reopened. No follow-up is drafted for a case closed as needing no reply (until the customer writes again), a case marked spam, marketing, bounce or auto-reply, a case whose mail looks automated (`Auto-Submitted`, `Precedence: bulk/list/junk`, `List-Unsubscribe`, `List-Id` or `X-Autoreply`/`X-Autorespond` headers other than "no", or a `noreply@`/`no-reply@` sender), or a case the team never replied on (a teammate's reply in the helpdesk or an answer Athena sent; an acknowledgment doesn't count); each skip is audited as `followup.skipped` with the reason. A person writing from the customer's own address after an autoreply makes it a normal case again.
- **Ready to close, then a person closes.** AI only marks a ticket; a person closes it (`closing.py`). 48 h
  (`policy.mark_ready_after_followup_hours`) after the second follow-up with no reply, the case is marked **Ready to
  close** and the team gets a notice; in Slack and Mattermost it has a **Close** button. A person closes it there, with
  Close on the case page (`POST /api/cases/{id}/close`), or in the helpdesk. Closing from Athena also closes the
  FreeScout conversation, as that person, and Athena then does one last pass to capture reusable knowledge. A new
  message from the customer clears the mark. A spam or no-reply proposal shows as a mark on the case while a person
  decides. No code path closes a customer's case without a person: `close()` refuses machine actors, and a database
  guard refuses a status change to closed made any other way.

## Incidents and monitoring

- **Correlation.** Alert messages are normalized: hosts, URLs, ids, and numbers are stripped. Alerts with the same signature within `incident_correlation_minutes` join one incident. Twenty sites failing after one deploy make one incident with 20 resources.
- **Resource tracking.** Each affected resource has its own down/up state. When all of them recover, the incident moves to *recovering*, not *resolved*, until Athena verifies it.
- **Sources.** Uptime Kuma, Prometheus Alertmanager (severity is mapped), and any JSON webhook.
- **External diagnostics.** HTTP checks follow up to 5 redirects and report status, server header, latency, and a body excerpt. DNS resolution. TLS checks report issuer, SANs, expiry, and days left. All of them are read-only and refuse private or loopback targets.
- **Linking.** Customer cases can be linked to incidents. Incident summaries record impact, start time, suspected cause, actions taken, and the next check.

## Approvals and delivery

| Level | Examples | Default policy |
|---|---|---|
| L0 | read cases, search knowledge, list incidents | automatic |
| L1 | diagnostics, internal notes, drafting | automatic |
| L2 | templated acknowledgments, engineering tickets, team notices | automatic by policy |
| L3 | individual customer and community replies | one reviewer |
| L4 | restarts and production config changes (connector or MCP tools) | reviewer cleared for L4 |
| L5 | deletion, credential rotation, destructive restores | With `features.pager`, Athena calls a person, who approves; without it, two different reviewers. Never the author. `policy.restricted_reviewers` overrides. Only Admins and Leads reduce the number |

- **Enforced in code.** Levels are checked when a tool is called and again at delivery. No prompt can bypass them.
- **Drafts with revisions.** Each draft carries a revision number, a content hash, a summary for the reviewer, evidence, and confidence. The console, Slack, Mattermost and Telegram cards all show the confidence and the evidence. Editing creates a new revision.
- **Approval binds to the exact bytes.** An approval names the revision and content hash. Stale or changed drafts can't be approved, and approvals expire after `approval_ttl_hours`.
- **Reviewers.** Each reviewer has a `max_level`. A reviewer can approve each draft only once.
- **Rejection sends work back.** The reviewer's note is added to the case and Athena reworks the draft on the next cycle. See [A reviewer's reject is an instruction](#a-reviewers-reject-is-an-instruction).
- **Gated actions.** When Athena calls an L3+ tool in proactive mode, the call becomes an *action draft*. It runs only after approval.
- **Idempotent delivery.** Each draft revision is delivered once. Retries and double clicks return the existing send. A failed delivery can be retried while its approval is still valid.
- **Ambiguous sends.** A send that never confirmed is marked *unknown* and escalated to a human, never resent automatically.
- **Closed cases.** Customer messages are refused on closed cases.
- **Approval surfaces.** The web console, the JSON API, the browser chat (approval cards), Telegram buttons, the terminal UI, and ACP clients (`/approve`, or permission prompts). All of them go through the same checks.

### Approval cards in chat

Behind `features: {card_actions: true}` (`src/athena/cards.py`, `src/athena/card_actions.py`), off by default. Approval cards keep up with their drafts, and a reply to a customer gets more buttons than Approve and Reject.

**A card keeps up with its draft.** When the draft is approved, rejected, edited, replaced, sent or withdrawn anywhere, its cards lose their buttons and one line says what happened, such as "Approved by Lena in the console (r2): sent". A draft edited in the console gets a new card. Athena follows a card for 7 days.

**What a card can also say:**

- What the customer was already told since they last wrote, and when.
- When the draft sends itself, who stopped that, or why auto-send held it.
- What the draft was reworked from, with the reviewer's note.
- In Slack, when the reply is too long for the card, the button says how much it approves: "Approve all 3,200 characters".

**What the buttons do.** They are on the Slack card of a reply, question, resolution or follow-up on a customer's ticket, below L5. Other cards keep the buttons they had.

| Action | What happens |
|---|---|
| **Approve** | As before: this exact revision is approved and sent. |
| **Redraft** | A form asks what should change. The draft is rejected with that note and a new one is started at once. |
| **Edit** | A form with the whole text, up to 3,000 characters. **Just save** makes a new revision, which still waits. **Save and send** also approves it as you. |
| **Skip** | You handle this ticket yourself. Its waiting drafts are dismissed, and Athena leaves it alone until the team has replied, for 7 days at most. **Draft it after all** on the closed card ends that. |
| **Investigate** | The draft is kept while Athena digs deeper. She tells the team what she checked, what she found and what is still unsure. Then a new draft gets its card, or the old card comes back. |
| **Stop** | Only while the reply is scheduled to send itself: it no longer does, and waits for a person. |
| **Quick rewrite** | One call to the AI rewrites the draft: **Shorter**, **Simpler words**, **Ask for details first** or **Closing reply**. The new revision has its own card. At most 10 an hour on one ticket. |
| **More: Snooze** | **1 hour**, **3 hours** or **Tomorrow 11:00** (your own time zone). The draft stays, and its card comes back then if it still waits. A new customer message ends the snooze. |
| **More: No reply needed** | **Close: spam**, **merged or duplicate** or **nothing to answer**: the card asks first, then the ticket is closed in the helpdesk and in Athena, and nothing is sent. **Leave open, no reply**: the drafts are dismissed and Athena leaves the ticket alone until the customer writes again. |
| **More: Assign to** | You, or someone on the ticket's inbox: they own it and the draft waits for them. **Someone else in FreeScout**: a FreeScout user Athena doesn't know gets the ticket, its drafts are dismissed, and Athena leaves it to them, for 7 days at most. |
| **More: Teach a rule** | See [Rules the team teaches](#rules-the-team-teaches). |

A proposal to close without a reply has a row of its own: **Close, no reply**, **Write a reply instead**, **Closing reply** and **Skip**.

- **Who may press.** Someone Athena knows, who could approve that draft: a reviewer, with the ticket in their products and the level within their own. Redraft, Investigate, the rewrites, closing, Leave open, Assign and Draft it after all also need the permission to work cases. Anyone else changes nothing, only they are told, and the try is in the audit log. Pressing twice does the work once.
- **What never happens.** No reply goes out from these buttons without a person: only Approve and Save and send do that. A reworked or rewritten draft never sends itself. Athena never closes a ticket by herself. Snooze, Assign, Investigate and Quick rewrite also cancel a planned automatic send, and so does opening Redraft or Edit, even if you then send nothing in.
- **On a ticket that is skipped, snoozed, left open or given away**, Athena starts no draft by herself, sends no first reply and lets no draft send itself. **Draft a reply** in the console still works.
- **Telegram** has Approve, Redraft (three of the quick rewrites by the same name, "Simpler", and a note), Skip, Stop, Investigate, Snooze, Leave open and Close. Edit and Assign stay in Slack and the console, and rules are taught in Slack only. See [Telegram](CONNECTORS.md#telegram).
- **Mattermost and Discord** cards keep their buttons. They close with their draft and show the extra lines.

### A reviewer's reject is an instruction

No flag (`src/athena/rework.py`). When a reviewer rejects a reply, or a proposal to close without one, the next run on that ticket starts from it.

- **What the run is given:** who rejected which draft, their note, the draft's text, and whether the customer has written since. With a note, it does what the note says and keeps what was right. Without one, it looks for what was wrong, and says what it needs if it can't tell.
- **When the instruction is dropped:** once a new draft was written from it, after 7 days, or when the ticket moved on (the customer was answered, a new wait began, or the case was resolved or closed). A customer who writes again while still waiting doesn't end it.
- **The new draft waits for a person.** It never sends itself. Neither does any other draft on that ticket until the customer writes again.
- **A waiting draft isn't written again** while nothing has changed on the ticket. When the customer writes while a draft is being written, that draft is set aside and the ticket is read again.
- **When no new draft follows,** the team gets one notice with what the run said.

### Rules the team teaches

Behind `features: {card_actions: true}` (`src/athena/rules.py`). Say something once instead of on every card: **More**, then **Teach a rule** on a Slack card.

- **How replies are written:** a rule in your own words, up to 600 characters, such as "Never promise a date for a fix." Every draft on the product is given it, and so are the quick rewrites and the questions at night. A run gets the newest rules, 20 at most. A rule never lets anything go out without approval.
- **Leave tickets like this alone:** Athena writes no draft and sends nothing by herself on tickets that match. The form offers what the ticket itself has: who owns it in the helpdesk (when Athena doesn't know them), the sender's address, the sender's mail domain (not one that anyone can have, such as gmail.com), or words in the subject (at least 4 characters). It is a plain comparison, and no AI decides. Saving also dismisses the waiting drafts of that ticket and says how many open tickets match now. Alerts still come.
- **Who may:** an Admin, or a Lead who manages the product. Only an Admin can make a rule for every product. There can be 50 active rules for a product, and 50 for every product.
- **Where they are:** the **Rules** section of the product's page lists each one, who added it and how often a leave-alone rule applied. Switch it off or delete it there.

**The helpdesk's owner** (`policy: {respect_helpdesk_owner: true}`, off by default, no flag needed): when FreeScout says a ticket belongs to someone Athena doesn't know, she writes no draft and sends no first reply on it. When the ticket goes to such a person, the drafts that wait are withdrawn. When it is handed back and the customer still waits, Athena takes it up again. A teammate whose email FreeScout doesn't give, and who hasn't connected their own FreeScout, can't be told from a stranger: Athena then changes nothing on the ticket. A ticket that already belonged to such a person when you turn this on is left alone too, but drafts that already wait on it stay.

### Auto-send

Behind `features: {auto_send: true}` (and accounts). A person can let Athena send their customer replies without a click (`src/athena/autosend.py` lists every rule).

- **Who allows it.** The project sets the most it allows (`settings.auto_send`: off, routine or all), only Admins and Leads turn that up, an Admin can withhold it from a person, and the person opts in for themselves. The lesser applies, for the case's assignee.
- **What qualifies.** Only an L3 reply, question or follow-up that Athena wrote, that the person could approve themselves. Never L4+, resolutions or community posts. A model's reply also needs the claim check (`features: {draft_verification: true}`) to have checked that exact revision and found no unsupported claim; with no check, or a failed one, it waits for a person. Only the supervisor's own follow-up templates skip that. It must not touch a flagged case or customer, a VIP, a security matter, a customer asking for a refund, cancellation or legal action, or internal knowledge, and must not mention a refund, credit or discount or promise a date. *Routine* also needs every cited knowledge entry verified and public, no uncited evidence, and at most 1,200 characters. Each person has a daily cap (default 50).
- **How it goes.** It is scheduled 60 seconds out and can be cancelled until then (`GET /api/me/auto-sends`, `POST /api/me/auto-sends/{draft_id}/cancel`). The supervisor then checks everything again and approves that exact revision *as the person* through the normal approval (via `auto_send`), so policy, scope, the audit log and idempotent delivery apply. Anything that changed or no longer qualifies waits for a person as usual. A flag still never changes what's sent: it only keeps a reply from going out on its own.

### The first reply

Behind `features: {first_reply: true}` (`src/athena/first_reply.py`). A new ticket or chat of `first_reply.products` that nobody owns goes to `first_reply.person`, and the customer gets a first reply in their name:

- **An easy question** is answered: a draft auto-send clears goes out as the first reply. With `auto_send: {first_reply_only: true}`, every later message waits for approval, whatever it says.
- **Anything else** gets a short fixed text (`ticket_text`, `chat_text`) after `ticket_wait_minutes` (10) or `chat_wait_minutes` (2), or as soon as the draft turns out to need a person. The customer's wait goes on, and the real answer waits for approval.
- **Limits.** It needs the person's own auto-send to be on, stops while auto-send is paused, and leaves alone other people's tickets, automated senders, public threads, conversations a teammate answered, and cases from before it was turned on.
- **Not sent** to a ticket marked spam or no reply needed (or proposed as such), or where the connection only saves drafts. The wait and `max_age_hours` count from when the customer started waiting, not from when Athena first saw the ticket. When a first reply is refused, the team is told once, so its owner can answer.
- **In Crisp** a reply shows the first name and photo of the operator the approver confirmed as theirs.

### At night

Two flags, both off by default. It is night for a product when nobody who covers it is on shift, and at least one of them has saved their working hours (Your profile → Working hours). Who covers a product is the list in `off_hours.cover` for its slug, else the people assigned to it and its lead, else everyone who works cases. [Alone mode](#alone-mode) can stay off.

**What the customer gets** (`features: {night_reply: true}`, `src/athena/night.py`): the first of these that fits, for the tickets [the first reply](#the-first-reply) covers.

1. An answer that auto-send clears, as in the day.
2. Two to four questions for what the team needs to start, in the name of `first_reply.person`. The ticket is then "Waiting on customer" until they write again. Nobody chases a customer who doesn't answer.
3. The usual short fixed text.

A message that is clearly spam, or clearly needs no answer (a thank-you), gets no first reply, as long as a security or data risk is ruled out. That holds by day too while the flag is on.

**Expect questions, not answers,** on most nights until the product has verified knowledge: without it, auto-send has little it may clear.

**Before the questions go out:**

- Jev looks at the message once (`first_look.py`). It must be clear that more is needed, and an outage, a payment problem, a security or data risk, and a refund, cancellation or legal matter must each be clearly ruled out.
- The customer's own words are read too, as auto-send does: a word for a security matter, a refund, a cancellation or legal action is enough for the fixed text, whatever Jev says.
- The product allows auto-send, and it isn't paused. Nothing on the ticket is flagged, no person rejected a draft since the customer last wrote, and no other answer or person's draft waits.
- Code checks the text: its length, 1 to 5 questions, no link or address, no time, no money, no promise, no security matter, no password, key, code or card number, nothing from internal knowledge.
- Jev checks that it asks for something specific, fits the message, and doesn't guess a cause or a fix, promise, give a time, ask for a secret, or ask for what the customer already gave.
- It gets two tries. Then the ticket is looked at again, because the customer or a teammate may have written meanwhile. If anything is unclear, the fixed text goes instead.

**What wakes someone** (`features: {urgent_wake: true}`, `src/athena/urgent.py`): a customer who is waiting and wrote in the last hour that their site is down, payments fail, there is a security problem or data is at risk, or whose message Jev finds just as urgent. Without an answer from Jev, only a few plain phrases count, such as "our site is down".

- The [pager](CONNECTORS.md#pager) reaches the first person on the ladder. After `pager.repeat_minutes` without an answer it goes to the next, through the ladder `pager.rounds` times, and then the whole team is told. **I've got it** stops it.
- One wait of a customer pages once. If the page can't start, the team gets a notice instead.
- With `first_reply.products` set, only those products page.

**In the morning,** with `night_reply` on, the daily briefing has a line such as "Overnight: 3 asked for details, 1 answered automatically, 2 got the short first reply, 2 held for you." It counts the last 24 hours. "Held" are tickets where the questions didn't go out.

| Flag | What it needs |
|---|---|
| `night_reply` | `features.first_reply`, `features.auto_send` and `features.jev` with its key; `first_reply.person` and `first_reply.products`; that person's own auto-send on; auto-send allowed on the product; saved working hours |
| `urgent_wake` | `features.pager`, a ladder (`pager.ladder`, or one under `pager.products`), and saved working hours. `features.jev` is optional and catches more |

### No reply needed

Behind `features: {no_reply_needed: true}` (`src/athena/no_reply.py`, plan 034). Some messages need no answer: spam, marketing, bounces, automatic replies, a customer who said "thanks, all sorted". Athena can propose closing such a conversation without a reply instead of drafting one.

- **What people see.** A card titled "No reply needed: <category>" with Athena's reason, on the same approval surfaces as a reply. The button reads "Approve and close without a reply"; there is no text to edit, because nothing is sent.
- **Approve.** The conversation is closed in the helpdesk (FreeScout: status closed, as the approver's FreeScout user when Athena knows it; Crisp: resolved) and the case is closed in Athena. The customer is sent nothing, follow-ups and reminders are cancelled, and no review invite goes out. Audited as `case.closed_without_reply`. A helpdesk Athena can't close (`freescout_mcp`, the fake desk) is closed in Athena only, and the case note says to close it there too.
- **Reject.** The case stays open and comes back to Athena with the reviewer's reason. Athena can't propose closing it again until the customer writes again.
- **Always a person.** The proposal is created at L3, or the first level above it the policy holds for a person; a product's levels can't lower it. The close itself refuses to run without a person's recorded approval. A new customer message, a teammate's reply or a close in the helpdesk sets a waiting proposal aside. On approval Athena checks again, in its own record and live in FreeScout or Crisp (the poll can be minutes behind), that nobody wrote since; if someone did, or the helpdesk can't be read, nothing is closed and the case is flagged. A proposal can't be edited, only approved or rejected.
- **Before turning it on.** Leave `policy.auto_acknowledge` off, its default (or use `owner_sla`), or a new ticket is acknowledged at intake before Athena can judge it. Crisp's token needs the scope `website:conversation:states`.

### Draft verification

Behind `features: {draft_verification: true}` (`src/athena/verification.py`, plan 040). One model investigates and writes a reply, so a wrong claim could reach the reviewer unchallenged. With the flag on, a second model reads each new customer reply (reply, question, resolution, community post) before reviewers are told about it. It lists every factual claim and says whether the draft's own evidence supports it.

- **What people see.** Each approval card (console, chat app, Slack, Mattermost, Telegram) shows how many claims are supported, unsupported and unverifiable, and quotes the unsupported ones. The console and chat app list every claim with the evidence numbers it rests on.
- **Unsupported claims.** A claim with no evidence, or one marked supported without naming an evidence item, counts as unsupported. The draft's confidence is capped at `verification.confidence_ceiling` (default 0.5) and the card warns the reviewer. The draft is never rejected or held back.
- **Not verified.** A failure, a timeout (`verification.timeout_seconds`, default 60) or an answer that isn't exactly the JSON asked for leaves the draft marked "Not verified", with the reason. It still goes to reviewers at once.
- **Once per revision.** A new revision from Athena is checked again. A person's edit is shown as "not verified (edited)"; it is not sent to the model.
- **Safe by design.** The checker has no tools. The draft, its evidence and the customer's messages are passed as marked data, and its claims are bounded (20 kept, 300 characters each) and escaped on every card. The check isn't part of the content hash, so approving and sending work as before.
- **Which model.** `verification.model` names one of the `models:` ids (default: the main model, when it is an API model). It may be the team's Claude Code or Codex (plan 042): the check then runs with no tools at all (no Athena MCP server, built-in tools off), and a check that calls a tool anyway ends as "not verified". `verification.effort` sets how hard it thinks. Each check is an agent run with origin `verify`, so its model and tokens show in `/api/usage`; the adoption numbers leave it out.
- **Each owner's own AI.** With `verification.checker: owner_ai`, each draft is checked on the own Claude Code, Codex or Antigravity of the person who owns the case, with their sign-in only, only while their "Draft my waiting tickets on my AI" switch is on, and counted against their daily limit (checks are counted apart from background drafts). Each person picks the model and effort for their checks on their account page. When their AI can't be used (not connected, switched off, paused, over the limit, no owner), the team checker runs if `verification.model` is set, else the draft is "not verified" with the reason.
- **Who checked.** The card says which agent, model, effort and whose account ran the check, and says so when the checker is the model that wrote the draft. `verification.not_the_writer: true` refuses that: the draft is "not verified" instead (or, for an owner's AI, the team checker runs).
- **Not checked.** Acknowledgments, surveys and follow-ups (templates), "no reply needed" proposals, internal notes, and drafts that policy sends without a person.

```yaml
features: {draft_verification: true}
verification:
  model: haiku             # an id from models:; unset = the main model
  timeout_seconds: 60
  confidence_ceiling: 0.5
  # checker: owner_ai      # each case owner's own Claude Code, Codex or Antigravity; `model` is then the fallback
  # effort: medium         # low | medium | high | xhigh | max; unset = the model's own
  # not_the_writer: true   # never let the model that wrote a draft check it
```

### Investigating before a draft, and reading the product's code

A draft run (one someone asks for, or a background draft on an owner's own AI) is told to investigate before it writes
(issue #59, plan 044). Its task names the read-only tools it has beyond the case and the knowledge: each connected MCP
server or connector with a tool at L0 or L1 that is offered to drafts, and the product's code when that is on. It is
told to use the ones that bear on the ticket to check the facts its reply depends on, and to give the results as
evidence. Before, it was told only to search the knowledge and draft, and it did just that.

When a Claude Code run starts, the server log says how many tools reached the model, how many are Athena's and how
many come from MCP servers (`claude-code run (draft, case …): N tools offered, …`). If a server's tools are never used,
that line says whether they arrived at all.

Behind `features: {code_search: true}` (`src/athena/code_tools.py`), Athena can also read the source of a product from
a local checkout on the Athena server. Two tools, both L0 and read-only: `code_search` (plain text or a regular
expression, optionally in one folder or for one file pattern) and `read_file` (numbered lines, a range at a time).

- **Only athena.yaml names checkouts.** `code` can't be set from the console or the override file, so nobody signed in
  can point Athena at another folder. Restart Athena after changing it or turning the flag on.
- **Only inside the checkout.** Every path is resolved, links too. An absolute path, `..` or a link that leads out is
  refused. Hidden files and folders (`.git`, `.env`) are never read.
- **Never secrets or vendored code.** `code.deny` (default: `.env*`, `*.env`, `*.pem`, `*.key`, `*.p12`, `*.pfx`,
  keystores, certificates, SSH keys, `.npmrc`, `.pypirc`, `.netrc`, `.htpasswd`, `auth.json`, any name with
  `secret` or `credential` in it, Terraform state and variables, PuTTY keys, VPN profiles, database files,
  `node_modules`, `vendor`). A search's own file pattern can't reach a denied file. A checkout's own `deny` adds to
  it; its `allow`, when set, is the only thing it may read, and a search may still go into a folder an `allow`
  pattern reaches into (`src` for `src/*.php`). The default also hides code files such as `SecretManager.php`; set
  `code.deny` yourself to change that.
- **Within limits.** Files over `code.max_file_bytes` and binary files are left out. A search stops at
  `code.max_matches` matches or `code.timeout_seconds`; a read shows at most `code.max_read_lines` lines; either stops
  at `code.max_output_chars`. Results are redacted like every tool result.
- **Within scope.** A person's run reads only the checkouts of products their scope allows. Athena's own background work
  reads them all. A run about a case reads only that case's product: naming another product is refused, and a case
  whose product has no checkout has no code to read. Other runs read the product they name, else their chat's, else
  every checkout they may.
- **A person checks the reply.** Once a run has read code for a case, auto-send never sends that case's draft on its
  own (reason `read_code`): code is internal, and a person reads what the reply says first.
- **ripgrep when it's there.** `code_search` uses `rg` when the server has it (it also skips what `.gitignore`
  ignores). Without it, a plain Python search with the same rules looks for plain text only: a regular expression
  is refused, so one can't tie the server up.

```yaml
features: {code_search: true}
code:
  checkouts:
    - product: FlyWP                 # a product's name, slug or id
      path: /srv/checkouts/flywp     # absolute; keep it up to date yourself (git pull)
    - product: Klasio
      path: /srv/checkouts/klasio-api
      name: api                      # shown in results; default: the folder's name
      allow: ["app/", "config/*.php"]
      deny: ["tests/fixtures"]
  # max_file_bytes: 262144
  # max_read_lines: 400
  # max_matches: 50
  # max_output_chars: 12000
  # timeout_seconds: 15
```

### Checking waiting approvals again

A draft is written at one moment; days later its ticket may be answered, closed or gone (`src/athena/recheck.py`, issue #81). On the Approvals page, **Check again** works on one draft, the ticked drafts, or everything the filter shows. It reads where each case stands now (Athena's record, and the FreeScout conversation when the connector can read it) and withdraws the drafts that no longer apply, with the reason. The rest are kept and show when they were last checked.

- **Withdrawn when:** the case is closed (a review invite is kept); the case is resolved and the draft is not a follow-up, resolution, survey or review invite; the customer wrote or a teammate replied after the draft; the conversation is gone, merged or spam in the helpdesk, or closed there; on a resolved case, a follow-up has waited longer than `recheck.followup_max_age_hours` (48), reason "follow-up window passed" (`followup_window_passed`; Check and redraft starts nothing for it). On a case the customer reopened, the customer's newer message comes first, so the old follow-up can be redrafted. An action draft is also withdrawn after a newer message, a newer draft or a status change. Internal notes don't count. Internal drafts (an engineering issue, a notice) are never withdrawn by a check.
- **Kept when unsure.** A helpdesk read that fails or times out (`recheck.live_read_timeout_seconds`), or a draft with no case, is kept and counted in the result.
- **Check and redraft** also asks for a fresh draft on each case that lost its draft and still waits on the team, through the same path as "Draft a reply": one run per case, the hourly per-case cap, and the team limits `recheck.redrafts_per_hour` and `recheck.redrafts_per_day`. The result says how many cases got no new draft and why.
- **Dismiss** sets aside a selection, or the whole filter, with one reason. Dismissing a whole filter says how many first, and nothing happens when the list changed since. Like Reject it needs a reviewer with the case in view; unlike Reject it doesn't flag the case for Athena to rethink.
- **Nothing is lost.** A withdrawn or dismissed draft keeps its text, is never sent, and shows on its case with who or what withdrew it, when and why. Each one is audited (`draft.withdrawn`, `draft.dismissed`). Nothing here sends, approves, runs an action or changes a case's status.
- **Your own agent** can run "check only" through the `check_approvals` tool on Athena's MCP server, as you and within what you can see (with the flag on).

Behind `features: {recheck_approvals: true}`, Athena also does it on its own: resolving or closing a case withdraws its drafts that no longer apply; an action draft older than `recheck.action_max_age_hours` is refused on approval and stays waiting; an approved draft that can't go out because its case closed is withdrawn; and with `recheck.scheduled: true`, "check only" runs on its own over drafts waiting longer than `recheck.scheduled_after_hours`. With the flag off, nothing is withdrawn unless someone asks.

```yaml
features: {recheck_approvals: true}
recheck:
  action_max_age_hours: 24
  followup_max_age_hours: 48  # Check again withdraws a follow-up waiting longer
  scheduled: false          # true: check only, on its own
  scheduled_after_hours: 24
  scheduled_every_minutes: 60
  scheduled_batch: 50
  live_read_timeout_seconds: 10
  redrafts_per_hour: 20
  redrafts_per_day: 100
```

## Alone mode

Behind `features: {off_hours: true}` (`src/athena/coverage.py`, issue #98). Nobody is on shift for about 96 of the
168 hours in a week. In those hours Athena is alone, and the action level decides what she does (the `off_hours:`
block): L0 to L2 run on their own (`auto_upto_level`), L3 and L4 stall, with one holding reply per case, and wait in a
queue for the next person on shift (`stall_levels`, `holding_reply`, `one_holding_per_case`), and L5 calls a person
now (`page_level`, with the pager's `page_l5: alone`). `coverage.py` knows when Athena is
alone, `queue.py` keeps what waits, and `offhours.py`, `holding.py` and `callback.py` act on it.

- **Per product.** Athena is alone for a product while nobody who covers it is inside their working hours. Who covers
  it: the people in `off_hours.cover` for its slug when set; else the people assigned to it (directly or by a team) and
  its named lead; else everyone who works cases. Work with no product counts everyone who works cases.
- **From each person's own hours** (Your profile → Working hours), on their own wall clock and time zone, so a 09:00
  start in Dhaka and one in Berlin are both 09:00 local, across daylight saving, overnight ranges included. A day off,
  a holiday or leave is a day left out of those hours: there is no separate leave calendar yet. Someone with working
  hours turned off never counts as on shift; disabled accounts cover nothing.
- **Where it shows:** a line per product on the overview and in `GET /api/overview` (`coverage`, each with a `label`
  such as "Alone for FlyWP since 18:00 — next shift 09:00 (Imon)"), an amber pill in the console header while a product
  you see is alone, and `/status` (in Slack, `/athena status`). Times are in your own time zone.
- **`coverage.changed`.** Each tick, when a product goes alone or covered, one `coverage.changed` entry is written to
  the audit log (product, alone, was_alone, since, next_shift_at, next_person, on_shift) and handed to the listeners on
  `athena.alone.on_change` (the shift-start cards use it). The first look at a product only records where it stands.
- **The queue for the next shift** (`queued_actions`, `src/athena/queue.py`): what Athena held while alone, one open
  row per case and kind, each with its level, draft or tool call, priority and reason. People see it highest level
  first (L5, L4, L3), then by priority, then oldest; each row goes pending → shown → done or withdrawn.
- **L0 to L2 run on their own** (#104). The acknowledgment goes at intake even with the SLA clock on (it still needs
  `policy.auto_acknowledge`). An engineering issue, L3 while someone is on shift, is filed at L2: contact details and
  keys are taken out first, and a problem already filed for the same product is linked instead of filed again. A level
  a lead set for the product wins, and no customer message in the model's words is ever lowered. Each automatic step
  is in the audit log as `athena:auto`.
- **One holding reply** (#102). When an L3 or L4 step stalls, the customer gets one short reply in the product's voice.
  The writer has no tools. Code and Jev check that it promises nothing, gives no time, claims no fix and asks for
  nothing. A failed check gets one rewrite; a second failure, or Jev being unavailable, sends the fixed L2
  acknowledgment instead (not twice). Unchecked text is never sent. The customer still counts as waiting. A
  channel that only saves drafts (FreeScout through `freescout_mcp` without `send_replies`) gets none: it would not
  reach the customer.
- **Shift start** (#103). When someone comes on shift, each waiting case is one card: what the customer wrote, the
  holding reply they got and a Close button, then every waiting draft with its Approve and Reject (an n8n workflow says
  what it runs: "Run refund"). L5 first, then L4, then L3 by waiting
  time, at most 10 per product and tick. The morning page and the daily briefing count what ran, was held and waits.
- **The callback** (#106). A held or queued customer writes again, on any channel, and Jev says what the message is.
  *Chasing*: the queued draft stays, moves up, and no second holding reply goes out. *New information*, or no clear
  answer: the old draft is withdrawn and the case is worked again. *Risk* (security, data, legal): a person is paged
  now, or the team is told when the pager is off.
- **Off** (the default, or `off_hours.enabled: false`): every product counts as covered, nothing changes, and the
  pager's `page_l5: alone` pages nobody.

## Knowledge and memory

- **Statuses.** `verified` entries are authoritative. `proposed` entries come from Athena and wait for review. `rejected` and `deprecated` are kept for history.
- **Provenance.** Each entry has a source, product, version, kind (doc, procedure, known issue, resolution, release, policy), linked cases, author, and timestamps.
- **One knowledge base per product.** Every entry belongs to exactly one product (`knowledge.product_id`). Adding knowledge takes the product from the case, chat or source, else the one picked in the UI, and is refused without one. On a case or in a chat about a product, Athena searches that product's entries only; otherwise the products the person may see. Older entries with no product show only to Admins, under Knowledge → Unassigned, where they pick a product for each (`POST /api/knowledge/{id}/product`); nothing else shows or searches them.
- **Scoping.** Within a product, entries are for everyone, or scoped to one customer and returned only for that customer's cases.
- **Search.** SQLite FTS5 full-text search with stemming and BM25 ranking. PostgreSQL falls back to keyword search; *planned:* pgvector hybrid retrieval.
- **Citations.** Search results carry entry ids, and Athena cites the ones it uses.
- **Ingestion.** `athena kb add <files or folders> --product <slug> --version --kind` imports markdown as verified knowledge of that product (`--product` is required). Release notes are stored automatically under the product they ship.
- **Review and editing.** The console's Knowledge page (`/knowledge`) is not chat-based: write an entry, upload files, or add a source (website or docs, a GitHub folder, an MCP read tool), each with a trust label (Official or Internal). What someone with *Adds and verifies knowledge* adds is verified at once (Engineers on their own products); what others add waits as a proposal. Every edit keeps the entry's id and its earlier text (`knowledge_versions`), so citations keep working; a change to verified knowledge by someone who only proposes waits for review while the current text stays live. The page warns when a draft waiting for approval cites an internal entry, and flags text that reads like instructions to an AI.
- **Case memory.** Past resolutions (root cause and fix) are searchable with `search_cases`.
- **Learning from edits** (flag `edit_learning`). Reviewers' edits are kept and tagged. They feed proposed corrections, saved replies, and a weekly style profile per product that a lead approves. `/api/metrics` reports how many drafts went out unedited, per product and per reviewer. See [PRODUCTS.md](PRODUCTS.md).
- **Learning from sent answers** (flags `knowledge_candidates` and `knowledge_answers`). Sent answers, factual corrections, community answers and tickets solved with evidence are proposed as knowledge; once a person verifies one, it is adapted for the next customer who asks the same, instead of a full run, and still waits for approval. See [PRODUCTS.md](PRODUCTS.md#knowledge-learned-from-support-work).
- **Docs gaps and releases** (flags `docs_drafts` and `release_followups`). Recurring problems with no docs open a gap with a draft, and `open_docs_pr` opens draft PRs only. Releases are matched to the cases and known issues they fix. Follow-ups wait until a release is deployed, and each release has a readiness checklist. See [PRODUCTS.md](PRODUCTS.md).
- **Products and onboarding** (flag `product_onboarding`). Athena crawls each product's sources and imports its internal KB. The crawler is `src/athena/crawl.py`: sitemap first, then same-site links, robots.txt obeyed, private addresses refused, and a page cap per source (`page_cap` in the source's settings; by default 100 pages for a website, 300 for docs, 20 for a changelog, 3 for pricing and 1 for a status page, at most 2,000). Internal entries are never quoted to customers. She then writes a brief where every line is cited and proposes settings, which a lead approves. See [PRODUCTS.md](PRODUCTS.md).

## Engineering coordination

- **Structured escalation.** `escalate_to_engineering` drafts a GitHub issue (a person approves it at L3 before it is filed, and only into the connector's or a product's repo) with impact, environment, reproduction, expected vs. actual, sanitized evidence, and linked cases.
- **Duplicate search first.** Athena uses the GitHub tools to search issues, read issues with comments, and list releases with notes.
- **State tracking.** open → fix_proposed → merged → released → deployed → verified, with owner and next-update deadline. Merged is never treated as fixed for the customer.
- **Automatic updates.** Merged PRs that say "fixes #n" and issue close/reopen events update linked cases and wake Athena.
- **Overdue nudges.** The supervisor flags issues past their update deadline and pings the team every 24 h.
- **Release intake.** New releases on watched repos become knowledge entries plus a release case for impact analysis. Existing releases are skipped on the first poll.

## Community and web intelligence

- **Feeds.** RSS and Atom feeds: WordPress.org support forums, Reddit searches, GitHub Discussions, vendor advisories. Keyword filters are optional, and the first poll only learns what already exists.
- **Manual intake.** For sources with no permitted API, such as Facebook Groups, community managers submit posts and Athena never scrapes. Approved replies go to a "to post" queue for a person to publish.
- **Page watching.** Docs, changelogs, pricing, status pages, and advisories. Athena normalizes text, uses an optional region and ignore regex, applies a minimum change size, and reports unified diffs.
- **Selective replies.** Each item is classified. Public replies carry no private data and always need moderator approval. Items that need nothing are resolved with a reason.

## Tech and vulnerability watch

Behind `features: {vuln_watch: true}`. Configured per product through `PUT /api/techwatch/products/{slug}`.

- **Know the stack.** A lead declares packages (ecosystem, name, version or constraint, optional CPE), or Athena reads them from the product's repos through the GitHub connector: `package.json` and `package-lock.json`, `composer.json` and `composer.lock`, `requirements*.txt`, `pyproject.toml` (PEP 621 and Poetry), `go.mod`, and a WordPress plugin's main-file header (the plugin, plus the minimum WordPress and PHP versions it supports). Lockfiles pin direct dependencies to the installed version. Without one, the watch checks the lowest version the constraint allows.
- **Daily sources.** OSV and GitHub Security Advisories by default, NVD by CPE when `nvd` is in `techwatch.sources`, and any RSS/Atom advisory feeds in `techwatch.feeds`. The same vulnerability from two sources is one item, keyed by its CVE, else its GHSA id.
- **Decided in code.** Package identity plus the affected version range (OSV events, GitHub range expressions, NVD CPE bounds) decide whether an advisory applies. The model never makes that call. Withdrawn advisories never apply.
- **Act.** An advisory that applies opens an internal `vulnerability` case at the advisory's severity (critical → sev1 … low → sev4), with the advisory text marked untrusted, the in-code decision, the customers who wrote about the product recently, and next steps. The team hears a `security` notice naming the product's security owner. Items code can't decide (no version, a free-text feed entry) open a sev4 case for review. Items that don't apply are recorded with the reason.
- **Follow-through.** Each run re-checks open items against the current stack from the stored ranges, so an upgrade or a removed package resolves the item and wakes its case.
- **Daily tech digest** per product (`tech_digest` notice, and `GET /api/techwatch/products/{slug}/digest`): what affects us, what needs a look, what was checked and didn't apply, what no longer applies, and release or page changes seen for the product. Quiet days aren't posted.
- **Product health** (`GET /api/techwatch/products/{slug}/health`): open incidents touching the product's cases, sev1–sev2 cases, first-response SLA hit rate, open vulnerabilities by severity, and the backlog by status. A weekly product report (`product_report` notice) goes out on `techwatch.weekly_report_weekday`.

## Customer satisfaction, voice of the customer and reviews

Three flags, switched on separately. Per-product switches live in the product's settings: `feedback: {csat, reviews, invite_url, lead}`.

- **Satisfaction survey** (`csat_survey`). It goes out `feedback.csat.delay_hours` after a *verified* resolution (the case carries verification evidence), once per case, on the case's own channel, as an L2 template that needs no reviewer. The customer answers with a bare number in reply ("4", "2/5 - slow"), which is recorded without reopening the case, or through the 1–5 links. The links open a page, and the rating is recorded only when the customer presses a button, so mail scanners that open every link can't answer for them. Replies that only start with a number ("2 more problems…") go through as normal messages.
- **Recovery for low scores.** `feedback.csat.low_score` (default 2) or lower marks the case for recovery. It names the product lead, wakes the case so Athena drafts a response for approval, and sends a `csat_low` notice.
- **Voice of the customer** (`voice_of_customer`). A weekly report per product, posted on `feedback.voc.weekday` (`voc` notice) and at `GET /api/feedback/products/{slug}/voc`. It covers:
  - top issues by triage category, with case and customer counts
  - feature requests grouped by the engineering issue they're linked to, with the number of customers asking
  - refund, cancellation, churn, legal and public-escalation phrases in what customers wrote (`signals.py`)
  - the satisfaction trend over four weeks
- **Review invites** (`review_prompts`) follow [Trustpilot's guidelines for businesses](https://ca.corporate.trustpilot.com/legal/for-businesses/guidelines-for-businesses):
  - **Who:** every customer whose case closes is considered once. The eligibility check takes no rating, sentiment or flag, by design.
  - **Skipped:** customers who opted out, customers invited within `cooldown_days` (default 180), products with invites off, and cases with no review link or no channel. Each skip is recorded with its reason. With no review link anywhere (`feedback.reviews.invite_url` or a product's `invite_url`), invites aren't considered at all and nothing is recorded; Settings shows the flag as waiting for one.
  - **Approval:** the invite is drafted at L3 for the engineer who handled the case, and goes out only when approved (`review_prompt` notice with the draft).
  - **Template lint:** templates are checked at config load and again after rendering. Asking for a positive or 5-star review, inviting only happy customers, or offering any incentive fails the check, and every template must carry `{invite_url}` and `{opt_out_url}`.
  - **Opting out:** the customer replies "stop" or uses the opt-out page.
- **API.** `GET /api/feedback/csat` (sent, answered, average, distribution, low scores) and `GET /api/feedback/review-invites`. The public pages live under `/feedback/`, so a reverse proxy in front of Athena must route that path to it (see `deploy/agentwebui/nginx.conf`).

## VIP and risk flags

Behind `features: {risk_flags: true}`. Flags are internal badges (VIP, At risk, Refund, Angry, Legal) on a case and its customer, each with a reason and the evidence that triggered it.

- **Raised from records**, every tick:
  - refund, cancellation and chargeback phrases → Refund
  - "switching to", "going elsewhere", or taking it public (Trustpilot, Twitter, Reddit, G2…) → At risk
  - lawyers, legal action, court → Legal
  - a customer waiting `risk_flags.long_wait_hours` (8) for a real answer (the automatic acknowledgment doesn't count) → At risk
  - a case reopened `reopen_threshold` (2) times → At risk
  - a satisfaction score at or below `feedback.csat.low_score` → At risk
  - a customer on `vip_emails` or `vip_domains`, or marked VIP by a person → VIP
- **Raised by the model** with the `flag_case` tool (L1, quoted evidence required): anger and frustration, and value it learned from billing or CRM through an n8n tool or MCP server.
- **Severity.** A new flag can raise the case's severity (`raise_severity`, default Legal and VIP → sev2), never lower it.
- **Routing.** A new flag goes to the product's lead, or to the on-call person outside hours, as a `risk_flag` notice with a next step for that kind of flag. On an open case Athena then drafts a reply for them to approve. The same flag isn't announced twice; new evidence is added to it.
- **Never changes what's sent.** No automatic message, draft or approval level depends on a flag. Refunds still run only through an approved L4 action.
- **Where they show:**
  - badges on the console's case page
  - `flags` in the case record (the API, and what the model sees)
  - `GET /api/flags`, `POST /api/flags/cases/{id}` (a person flags), `POST /api/flags/{id}/clear`
  - `GET /api/flags/customers/{id}` (the customer's badges) and `POST /api/flags/customers/{id}/vip`

## Customer technical level

Behind `features: {customer_technical_level: true}` (`src/athena/technical_level.py`, plan 039). Some customers are developers, others are site owners who need plain steps. A person records each customer's level and Athena writes replies to match.

- **Levels.** `beginner` (plain words, numbered click-by-click steps, no code), `intermediate` (exact settings and menus, a term explained once) and `expert` (settings, paths, commands, code and the root cause, no hand-holding). Not set: written as for an intermediate reader. The rules are part of the customer-care hat while the flag is on.
- **Who sets it.** Anyone who works cases (Admins, Leads and Engineers by default; never a Viewer), for a customer with a case they may see. On the case page, under the customer, pick a level and Save; "Not set" clears it.
- **What the model sees.** `customer.meta.technical_level` in the case record, only one of the three values.
- **The model only suggests.** `suggest_technical_level` (L1) records a suggestion with a one-line reason (at most 200 characters, treated as untrusted). It changes nothing until a person presses Confirm on the case page; Dismiss drops it. Setting the level by hand settles a waiting suggestion. The model never sees the suggestion, and no other tool writes the level.
- **From a helpdesk form (issue #87).** A FreeScout note with a `Technical Experience: <answer>` line (a FlyWP dashboard ticket; a product names its own field with `technical_level_label` in its settings) keeps the answer on the case as `case.meta.stated_technical_level`: `{answer, level, untrusted: true}`, the answer redacted and marked as the customer's words, which the model sees. The first note's answer stands; a later one doesn't replace it. While the flag is on, an answer that names a level ("I am not technical" is beginner, "developer" is expert, "somewhat technical" is intermediate; a negated answer such as "not an expert" never reads as expert) becomes a suggestion for a person to confirm, by the connector, never a level set on the customer's behalf. Nothing is suggested when a person set a level already or a suggestion waits.
- **Audited** as `customer.technical_level_set`, `_cleared`, `_suggested`, `_confirmed` and `_dismissed`.
- **API.** `GET /api/customers/{id}/technical-level` (the level and any suggestion), `POST /api/customers/{id}/technical-level` with `{level}` (`null` clears), `POST .../confirm` with `{level}` (the level the person saw; refused with 409 if it changed) and `POST .../dismiss`. All answer 404 while the flag is off.
- **Off.** No tool, no case-page section, no snapshot field (a saved level stays in the database but is not shown), and the customer-care hat reads as before. Changing the flag takes a restart, like other flags.

## Routine work at set levels

- **n8n workflows as tools** (`features: {n8n_tools: true}`). A lead registers a webhook workflow (`POST /api/n8n-tools`) and Athena exposes it as `n8n_<name>`. Each workflow has:
  - a name
  - a description for the model
  - an input schema (unknown fields are always refused)
  - the URL
  - a level
  - optionally a product it's limited to
  - optionally a header name plus the *name* of the environment variable holding its value (secrets never go in the database)

  Calls go through the same gate as every tool. At L3+ the call becomes an action draft, and the workflow runs only after a reviewer cleared for that level approves the exact input. Workflows marked `changes_customer_data` (refunds, licences) are L4 at least. An approved run carries `X-Athena-Idempotency-Key: <draft>:r<revision>`, so the workflow can dedupe, and the dispatcher never runs an approval twice. Responses are redacted before the model reads them.
- **Per-product action levels** (`features: {product_levels: true}`). A lead raises or lowers the level of any tool (`add_note`, `escalate_to_engineering`, an MCP or n8n tool) or draft kind (`draft:reply`, `draft:ack`, …) for one product (`PUT /api/levels/products/{slug}`). An Engineer can only raise one, on their products. Floors are enforced in code:
  - Anything that needs a person by default (L3+, such as individual customer messages) always does.
  - L4 and L5 actions can only be raised.
  - Only Admins and Leads lower a destructive tool's level, or reset one that was raised.
  - Routine internal work below the approval line can move freely.

  The gate uses the case's product, both for tool calls and for new drafts. `GET /api/levels/products/{slug}` shows each action's default, floor, override and effective level.

## Hybrid knowledge search

Behind `features: {hybrid_search: true}`, on PostgreSQL with pgvector (the compose file's `db` service uses `pgvector/pgvector:pg16`).

- **Embeddings.** Each verified or proposed knowledge entry is embedded through any OpenAI-compatible `POST /embeddings` endpoint (`embeddings:` in athena.yaml: OpenAI by default, or Ollama, vLLM, LiteLLM, Voyage) and stored in `knowledge.embedding`. Entries are re-embedded when they change or the model changes, a few batches per proactive tick.
- **Search.** The model's `search_knowledge` tool ranks entries by PostgreSQL full-text search and by cosine similarity, then merges the two lists with reciprocal-rank fusion (k = 60). Each hit says whether it matched by text, meaning, or both.
- **The same filters.** Vector hits go through exactly the filters full-text hits do: organization, status, product, and never another customer's entries.
- **Fallbacks.** If the embeddings endpoint fails, search answers from full text. SQLite installs, and PostgreSQL without pgvector, keep full-text search only. The console's knowledge search and the voice tools stay full-text.

## Voice support

- **Post-call webhook.** ElevenLabs transcripts are HMAC-verified with a timestamp tolerance. Each one lands in the caller's case or a new one. No automatic acknowledgment is sent after a call.
- **Mid-call tools.** `find_customer_case`, `get_case_status`, `search_product_knowledge`, `create_support_case`, `append_case_note`, `get_known_incidents`, `request_callback`, and `request_human_transfer`. Answers are short and speakable.
- **Caller verification.** A case lookup requires the caller's email to match the case.
- **Handoff.** Callback and human-transfer requests create or update the case and alert the team.
- **Replies.** Follow-up replies go through a configured channel such as email.

## Agent tools

Built-in tools available to the model, with their autonomy level:

| Level | Tools |
|---|---|
| L0 | `list_cases`, `get_case`, `search_cases`, `search_knowledge`, `list_incidents`, `get_incident`, `list_pending_drafts` |
| L1 | `run_diagnostic`, `update_case`, `add_note`, `draft_reply`, `draft_resolution`, `propose_knowledge`, `link_dev_issue`, `update_incident`, `schedule_reminder` |
| L2 | `resolve_case`, `escalate_to_engineering`, `notify_team` |

Connectors add their own tools: FreeScout conversation reader, GitHub issue search and reader, and release lister. Every tool on a configured MCP server becomes an Athena tool at that server's level, with an optional allowlist. A server's `origins` says which runs are offered its tools (docs/CONNECTORS.md). Tool inputs are validated against their schemas, tool output is redacted and truncated, and every tool failure is returned to the model rather than crashing the run.

## Global search

One box finds cases, drafts waiting for approval, knowledge, incidents and engineering issues. It is in the top bar of
every console page (⌘K, Ctrl+K or `/`); with the chat app in front, it is the chat app's ⌘K palette, also from inside a
console page shown there. The arrow keys move, Enter opens, Esc closes.

- **What it looks in.** Cases: subject, summary, customer name and email, case id, ticket number, internal notes (the
  first 6,000 characters), root cause and fix. Drafts: subject, destination, text and id. Knowledge: verified, proposed
  and waiting for review, also by its id. Incidents: title and affected resources. Engineering issues: title and address.
  The customer's own messages aren't searched.
- **How it matches.** Every word must be there, in any order, as the start of a word: `ref pri` finds "Refund for Priya".
  Case and accents don't matter on SQLite; on PostgreSQL accents do. When few knowledge entries have every word, up to
  three *close matches* follow, from the knowledge search (by meaning too with `hybrid_search` on).
- **Only what you may open.** Results are narrowed to your scope before they are ranked, cut or paged. There are no
  totals, only "Show more". Without `team_scope`, everyone signed in searches everything, as on the pages.

| Role (with `team_scope`) | Finds |
|---|---|
| Admin, Lead, Viewer | Everything, as on the pages: they see all products |
| Engineer | Cases of their products, teams and inboxes, with their drafts and issues; cases without a product when *unassigned cases visible* is on; their products' knowledge. Not incidents, drafts without a case, other people's personal inboxes, or knowledge about a customer whose cases they can't open |

- **Private.** The words travel in the request's body (`POST /api/search`) and are neither logged nor audited. Secrets are
  redacted before matching, so a search can't confirm a guessed password.
- **Fast.** The database keeps its own index (`search_docs`: FTS5 on SQLite, GIN on PostgreSQL), filled by triggers.

## Ways to work with Athena

**Web console** (`athena serve`, HTTP Basic auth per reviewer)

- *Inbox:* 7-day stats, open incidents, and cases. A dot marks cases Athena will work next.
- *Case page:* summary, root cause, drafts with edit/approve/reject, engineering issues, full conversation, activity log, and "Ask Athena to look again".
- *Approvals:* every pending draft with its confidence, reviewer summary, text and evidence (the first five, then the rest folded).
- *Knowledge:* search, plus verify or reject proposals.
- *Chat:* talk to Athena in the browser at `/chat` (see below).
- Light and dark themes. Works on phones.

**Browser chat, Agent WebUI compatible** (`athena serve`; see [WEBUI.md](WEBUI.md))

- Serves the contract that Pydantic AI's `Agent.to_web()` exposes and Agent WebUI wraps: `GET /api/configure`, `GET /api/health`, and `POST /api/chat` (also `/api/chats/messages`) streaming the Vercel AI SDK UI message protocol. Any `useChat` front end works too.
- `/chat` opens Pydantic AI's chat UI against Athena, signed in as the reviewer.
- Text, reasoning, and tool calls stream live. An L3+ tool call becomes an Approve/Deny card. Approving resumes the same run, and denying means the tool never runs. Approvals are recorded under the signed-in reviewer.
- Each conversation stays server-side, so tool calls and thinking carry over between turns. A conversation started elsewhere comes along as context.
- Slash commands work in the chat, acting as the signed-in reviewer.
- `POST /api/ag-ui` speaks AG-UI for CopilotKit and other AG-UI clients. There, L3+ tools queue as drafts.
- `web.cors_origins` lets a UI on another origin call it with credentials.

**JSON API**

- `GET /api/cases`, `GET /api/cases/{id}`
- `GET /api/drafts`, `POST /api/drafts/{id}/approve | reject | edit`
- `GET /api/metrics`, `POST /api/knowledge`
- `POST /api/events` (any automation, e.g. n8n), `POST /webhooks/{connector}`
- `POST /webhooks/in/{endpoint}` and `/api/webhook-endpoints` (`features: {inbound_webhooks: true}`): managed per-inbox webhook endpoints with their own secrets (or the sender's own signing secret), presets (Crisp, Chatwoot, generic) and JSON field mapping, managed in Settings → Webhooks; they create cases and never send ([CONNECTORS.md](CONNECTORS.md#managed-inbound-webhook-endpoints))
- `POST /api/chat`, `POST /api/ag-ui`, `GET /api/configure`, `GET /api/health` (browser chat)
- `POST /voice/tools/{tool}`, `GET /healthz`
- OpenAPI docs at `/api/docs`

**ACP** (`athena acp`): run Athena inside Zed, JetBrains, or any Agent Client Protocol client.

- Text, tool calls, and reasoning stream into the editor as they happen.
- Slash commands: `/inbox`, `/approvals`, `/approve`, `/reject`, `/case`, `/work`, `/tick`, `/briefing`. Approvals never go through the model.
- L3+ tool calls appear as permission prompts.
- MCP servers your editor attaches become session tools.
- Cancelling a turn is safe, and the conversation continues across prompts.
- `--proactive` also runs the full loop.

**MCP server** (`athena mcp-serve`): Athena's tools for Claude Desktop, Claude Code, Codex, or Cursor, behind the same gate.

**Remote MCP** (`features: {remote_mcp: true}`): `<public_url>/mcp` with OAuth against Athena accounts, so each person uses Athena as themselves from their own claude.ai, Claude Desktop, Claude Code, Codex, Cursor or Google Antigravity. Your account → Connected apps lists and disconnects them. See [BYO_CLAUDE.md](BYO_CLAUDE.md) and [BYO_ANTIGRAVITY.md](BYO_ANTIGRAVITY.md).

**CLI**

| Command | What it does |
|---|---|
| *(none)* | the terminal UI, in the style of Claude Code: conversation, slash commands, approvals; piped input gets a one-shot answer |
| `init` | set up `~/.athena` (`ATHENA_HOME`): `athena.yaml`, a `.env` of fresh tokens, the database |
| `serve` | proactive loop + webhooks + console (`--no-loop` for HTTP only) |
| `acp` | Agent Client Protocol on stdio |
| `mcp-serve` | Athena's tools as an MCP server |
| `tick` | run one proactive cycle |
| `ask` | talk to Athena from the terminal, with tool calls shown |
| `kb add` | import markdown as verified knowledge |
| `team invite <reviewer>` / `team list` | "Hello Athena": a one-time code that links someone's chat account to a reviewer; who has opted in |
| `doctor` | check config, model access, CLI sign-in, reviewers, connectors, MCP servers |
| `demo` | seed a sample ticket, correlated alerts, and a knowledge entry |

**Terminal UI** (`athena` with no command)

- Works the way Claude Code does. The conversation scrolls in the terminal's own history. Underneath sit the input between two rules, a status line (model, cases needing attention, drafts waiting), and a spinner while Athena works.
- Answers render as Markdown. Tool calls show as `⏺ name(args)` with a one-line `⎿ result`, and thinking shows dimmed.
- Typing `/` opens a command menu with descriptions. `/approve`, `/reject`, `/case`, and `/work` then suggest draft and case ids from the desk.
- L3+ tool calls open a permission box in place: `1. Yes` / `2. No`, arrows and Enter, or Esc to decline.
- Esc interrupts a reply; press it twice to force a stop. Messages typed while Athena works are queued and sent in order.
- History persists, with ghost-text suggestions (→ to accept). `\⏎`, `⌥⏎`, or Ctrl-J add a new line. Ctrl-C clears the line, and pressing it twice exits. Ctrl-D exits.
- `/status` shows model, config, database, operator, connectors, and tools.
- Service warnings print into the transcript instead of tearing through the input area.
- `ATHENA_TUI=plain` (or `TERM=dumb`) keeps the line-by-line session. Piped input always gets a one-shot answer.

At a terminal, `init` and `serve` open with a banner: Athena's picture and name. kitty, Ghostty, iTerm2, WezTerm, and Warp show the image itself; other terminals show it in braille. Set `ATHENA_BANNER=off` to hide it, `text` or `image` to force a form, and `NO_COLOR` to drop the colours. It never prints when output goes to a log.

**Telegram:** team alerts, approval requests with ✅/✖️ buttons (identity is checked server-side), and optional customer chat. With `features.card_actions`, replies get [more buttons](#approval-cards-in-chat).

**"Hello Athena"** (behind `features.hello_athena`, on the Slack and Mattermost bots): opt-in DMs with each teammate.
- **Setup.** Someone DMs the bot "Hello Athena".
  - Athena links them to a reviewer by Slack id or email. If neither matches, an admin runs `athena team invite <reviewer>` and gives them a one-time code.
  - They set time zone, working days, hours and briefing time (buttons and a form, or typed `set ...`), then a notification level: everything, important only, or briefing only. Then they confirm.
  - With accounts on, the hours come from their profile (Your account → Working hours, the first-day step, or `set_my_hours` in a chat): any days of the week, each with one to three time ranges (a split shift; an end before the start runs past midnight) and where they work that day, plus an "Enable working hours" switch. Briefings, nudges and the handoff note follow every day's ranges; with hours off, Athena keeps no shift for them. Hours typed in the DM take over until the profile is saved again.
- **Start of shift.** A briefing with yesterday's numbers (quests done, points, drafts approved, cases resolved, streak) and today's quests, each worth points, with **Open**, **Approve**, **Snooze** and **Done**. Quests come from the records:
  - drafts they may approve
  - their cases near the first-response SLA
  - follow-ups due today
  - proposed knowledge to verify

  A quest only counts as done when the record shows the work is done.
- **During the shift.** Nudges for new approvals and SLA risk, at most `team.nudges_per_hour` an hour.
- **End of shift.** A handoff note in the DM and the team channel: waiting on customers, SLA at risk, approvals pending, and promised updates due.
- **Never outside their hours,** on days off, while paused, or before they opt in. In the DM: `pause` (or `pause 2h`), `quiet`, `resume`, `stop`, `settings`, `help`.
- Points and streaks are kept in `quest_log`.

**Slack bot** (`type: slack`, behind `features.slack_bot`; see [CONNECTORS.md](CONNECTORS.md#slack-bot)): the team's own Slack app.
- A thread per case for every notice, draft and alert about it.
- Approval cards with Approve, Reject (with a reason) and Edit in console. They go through the same dispatcher checks as the console.
- @Athena and DMs are answered with the thread and its case as context. L3+ tool calls become drafts.
- `/athena inbox | approvals | case <id> | briefing | status`. With alone mode on, `status` says for each product you work who is on shift or since when Athena is alone, and how many actions wait in its queue, by level.
- Chat users map to reviewers by Slack user id or email.
- **Intent first** (flag `slack_intent`, needs `jev`). Jev reads each DM and @mention before any AI run. "Show me the inbox" runs `/athena inbox` as that person, "thanks!" gets a short reply, and only questions go on. "Approve it" approves nothing: Athena shows the case's card again, and the click on it is checked for the person, their level, the revision and the text, as always. When Jev isn't sure or can't be reached, the message is answered as a question.
- **Knowledge first** (flag `slack_knowledge_first`). When a verified entry answers the question, that entry is the answer, named as verified knowledge with its id, and no AI runs. Only entries of products the asker may see (in a case's thread, that case's product), and never an entry that belongs to one customer. The same matching as [customers' answers](PRODUCTS.md#knowledge-learned-from-support-work).
- **Teach Athena** (flag `slack_teach`). A button under an AI answer proposes the question and answer as internal knowledge, scrubbed of contact details. Anyone who works cases may press it; nothing uses the entry until someone verifies it on the Knowledge page. The button works for 30 days.
- **Rejects and edits teach too.** A reason typed in the Reject window, and an edit in the console, become eval cases (flag `eval_cases`).
- **Cost per person** (flag `slack_ask_budget`, needs `model_ledger`). Beside `ask_limit_per_hour`, a person's asks stop for the day (UTC) once they have cost `ask_cost_per_day_usd` (default 2.00). An ask that starts under the limit finishes. Models with no known price, such as the Claude Code and Codex plans, count as nothing, so only the hourly limit bounds those.

**Each person's own Slack** (behind `features.slack_people`, with the Slack bot's Client ID and secret; see [CONNECTORS.md](CONNECTORS.md#each-persons-own-slack-featuresslack_people)): a person connects their Slack account on Your accounts, and their own chat in the chat app searches, reads and posts in Slack as them. Every post waits for their confirmation on a card; team bot threads and background work never get these tools.

**Mattermost bot** (`type: mattermost`, behind `features.mattermost_bot`; see [CONNECTORS.md](CONNECTORS.md#mattermost-bot)): the same, on a Mattermost bot account.

**Discord bot** (`type: discord`, behind `features.discord_bot`; see [CONNECTORS.md](CONNECTORS.md#discord-bot)): customers' questions in the channels you choose become cases, your team approves on cards with buttons, and the approved answer goes in a thread on the question. Athena never answers there by itself.

## Connectors

| Connector | In | Out | Tools |
|---|---|---|---|
| FreeScout | polling + webhooks | thread replies | read conversation |
| FreeScout via freescout-mcp | polling | reply drafts for an agent to send, or thread replies with `send_replies` | read conversation; with `ticket_actions`: tag, status, close (L3) |
| Crisp | webhooks (signed), plus a catch-up poll (`crisp_history`) | operator chat messages | read conversation, add private note (`crisp_history`) |
| Chatwoot | webhooks (signed) | agent messages on any Chatwoot channel | read conversation |
| Email | IMAP | SMTP, threaded | |
| Telegram | approval buttons, optional customer chat | team alerts, chat replies | |
| Slack bot (`slack_bot`) | approval buttons, @Athena, DMs, `/athena` (signed) | case threads, approval cards, answers | |
| Mattermost bot (`mattermost_bot`) | WebSocket mentions and DMs, buttons, dialogs, `/athena` (tokens) | case threads, approval cards, answers | |
| Discord bot (`discord_bot`) | polling of chosen channels, forums and threads; approval buttons | replies in threads, approval cards, notices | |
| GitHub | releases, issue and PR webhooks (signed) | issues | search issues, read issue, list releases |
| Monitoring | Uptime Kuma, Alertmanager, JSON (token) | | |
| Web watch | page diffs | | |
| Feeds | RSS/Atom | | |
| ElevenLabs | post-call transcripts (HMAC) | | mid-call tools via `/voice/tools` |
| Chat webhook | | Slack, Mattermost, Discord, Google Chat notices | |
| Manual intake | community-manager submissions | "to post" queue | |
| MCP servers | | | any tool, at a configured level |

A new connector is a small Python class: `poll`, `handle_webhook`, `deliver`, `notify`, `tools`. Connector cursors persist in the database. See [CONNECTORS.md](CONNECTORS.md).

## Model providers

| Provider | Runs on |
|---|---|
| `anthropic` (default) | Claude API, `claude-opus-5-5`: adaptive thinking, effort control, prompt caching, refusal fallback |
| `openrouter` | any OpenRouter model with tool calling |
| `openai` | OpenAI or any compatible endpoint, including fully local models through Ollama, vLLM, or LM Studio |
| `claude-code` | your Claude Pro/Max plan, through the signed-in Claude Code CLI with its built-in tools disabled |
| `codex` | your ChatGPT plan, through the signed-in Codex CLI in a read-only sandbox |
| Antigravity | a person's own Google account, through Google's `agy` CLI with only Athena's tools allowed; each person's own AI only, off until an Admin turns it on |

Approvals and the autonomy gate behave the same on every provider. Every run is recorded with token counts. See [PROVIDERS.md](PROVIDERS.md).

## Security and safety

- **Autonomy levels in code.** They are checked at tool call and again at delivery. Restricted (L5) actions page a person, who approves them (with the pager; two reviewers without it).
- **Prompt-injection defenses.** Customer, community, and transcript content is labelled untrusted in the model's context. Athena is instructed to treat it as data and to flag manipulation attempts.
- **Redaction.** Before the model sees tool output, Athena strips private keys, API tokens (Anthropic, Stripe, GitHub, Slack, AWS), JWTs, `password=`-style pairs, WordPress salts, and Luhn-valid card numbers.
- **Tenant isolation.** Knowledge is scoped per organization and per customer, and Athena never uses one customer's data in another's case.
- **Verified inbound.** GitHub and Crisp signatures, ElevenLabs HMAC with replay window, bearer tokens for monitoring, intake, and voice tools, and a FreeScout shared secret.
- **Console protection.** Per-reviewer credentials, CSRF tokens on every form, and constant-time comparisons.
- **SSRF guard.** Diagnostics refuse private, loopback, link-local, and reserved addresses, and every redirect hop is checked.
- **Secrets.** Secrets come from the environment through `${VAR}` interpolation. CLI providers get a private copy of the config, and no secrets appear on command lines.
- **Full audit trail.** Every case event, draft, approval, rejection, permission decision, delivery, and knowledge status change is recorded with actor and channel.
- **Disclosure.** The voice agent is required to identify itself as AI.

See [SECURITY.md](SECURITY.md).

## Reporting and metrics

`/api/metrics` (default window 7 days) and the inbox report:

- new customer cases, resolved cases, and open cases by status;
- pending approvals and follow-ups due in the next 24 h;
- median minutes to first response and median hours to resolution;
- open incidents and overdue engineering updates;
- reopened cases still open;
- agent runs, agent errors, and input/output tokens.

All of these are computed from operational records, never estimated by the model. Every agent run is stored in `agent_runs` with origin, stop reason, tool calls, tokens, and any error.

With `features: {observability: true}`, `GET /metrics` serves Prometheus (behind its own token), `/api/metrics` gains an
`observability` block (cases by level and route, Jev, model cost, reviewers' decisions, quality scores per draft, pages,
the queue), and four alerts go to the product's alert channel. See [DEPLOYMENT.md](DEPLOYMENT.md#monitoring).

### Is Athena helping? (adoption and the weekly digest)

For people who see every product or change Settings, `/api/metrics` also has an `adoption` block for the same window
(`adoption.py`), within their product scope. Everything is counted from what Athena already stores; a number with
nothing behind it is `null` ("no data yet"), not 0.

- `tickets_in`: new customer cases.
- `products`: how many, how many have at least one verified knowledge entry, and the names of up to five with none
  (busiest first).
- `drafts`: customer drafts Athena wrote, and what became of each: approved as written, approved after an edit,
  rejected, still pending, `ignored` (nobody opened, edited or decided on it for 48 hours), `replaced` (a newer draft,
  or a teammate answered in the helpdesk first), and the share that cite at least one knowledge entry.
- `replies`: the first reply on each case, split by whether one of Athena's drafts existed before it: how many, the
  median wait in minutes, and the share within the first-reply target.
- `people` (counts only, never names): signed in, pressed "Draft a reply", approved at least one draft, have their own
  AI connected.
- `ai`: runs, background and person-started, runs on someone's own AI, and failures.
- `baseline`: the team's numbers from before Athena, when set (below).

**The baseline** is configuration, not code. Copy the numbers from your helpdesk's reports (for the pilot install,
`docs/build/R10-CHECKS.md`, section 4):

```yaml
baseline:
  first_response_median_minutes: 740
  under_30_min_share: 0.229
  close_median_minutes: 804
  measured: "FreeScout, 30 days to 2026-11-18"
```

**The weekly digest** (`features: {weekly_digest: true}`): once per ISO week, on the first check after Monday 09:00 in
`timezone`, each Admin gets last week's numbers (Monday to Monday) in their own DM with Athena. When no Admin can be
reached that way (nobody said Hello Athena), it goes once to the team channel instead, with counts only. The week is
marked before sending, so a failure never sends it twice; the team channel's outbox retries a refused notice. A line
with no numbers behind it is left out:

```
Athena, week of 2026-11-16
Tickets in: 412. First reply, median: 48 min with a draft, 6 h 10 min without (before Athena: 12 h 20 min).
Drafts: 96 written, 51 approved as written, 22 edited, 9 never looked at.
Grounded in your docs: 71% of drafts. Products with no knowledge: Dokan, WP ERP.
People: 6 signed in, 5 used Draft a reply, 4 approved.
Needs you: Teach Athena 2 of 13 products (start with Dokan).
```

The last line is the Admin's first unfinished item on the home page's "Make Athena better" checklist. On a new install
the message says "No data yet" instead of the number lines.

## Deployment and operations

- **Runs anywhere.** One Python process on a VPS, a home server, or a laptop. It idles under 150 MB of RAM.
- **Databases.** SQLite (WAL) by default, PostgreSQL optional.
- **Packaging.** A Docker image with a health check, Docker Compose with an optional Postgres profile, a systemd unit with sandboxing, and a CI workflow running lint and tests on Python 3.11–3.13.
- **One config file.** Everything lives in `athena.yaml`, with an annotated example (`athena init`). Secrets stay in `.env`.
- **What each flag waits for.** Every flag says what it needs on this install (`FEATURE_NEEDS` in `src/athena/config.py`, worded by `src/athena/readiness.py`): a Crisp or Slack connection, the team's AI, knowledge, a first approved reply, a case resolved with evidence, a review link. Settings → Configuration → Features groups the flags into *Working*, *On, waiting for something* (with what for) and *Off*, and the Health page lists the waiting ones. Nothing here is a failure. The feedback, docs gap and learning routines skip their run until what they need is there (checked every five minutes).
- **Operational commands.** `athena doctor` for setup checks, `athena demo` to try it, `GET /healthz` for monitoring.
- **Tests.** 123 tests covering intake, approvals, delivery, the supervisor, the agent loop, ACP, the browser chat (Vercel AI SDK and AG-UI), the terminal UI, webhooks, voice, MCP, knowledge, redaction, and every model provider. No network or API key is needed.

## Not included yet

- **Meetings:** live meeting attendance and transcript connectors. Calendars are read-only and limited: Your account → Calendar reads a private iCal address (Google Calendar's secret address, and TidyCal bookings through it) for single events in the next 7 days, reminds people by DM before each meeting and holds nudges during meetings. Repeating and all-day events aren't read yet.
- **Trackers and deploys:** Linear and Jira connectors, and deploy-event ingestion to distinguish *released* from *deployed* automatically.
- **Facebook Pages:** direct publishing through the Graph API. Use an MCP server or a custom connector in the meantime.
- **Teams and evaluation:** per-team queues and assignment rules, RBAC by team, and an agent evaluation suite.

Production-changing actions are never automatic. They exist only as L4/L5 tools that you add, and they always wait for approval.
