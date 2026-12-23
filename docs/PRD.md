# Athena — Product Requirements Document

Nov 13, 2026 · @Mahmudur Rahman Labib

## Summary

Athena is a self-hosted AI support agent that any company can install, connect to its own tools, and hand a product to support.&#32;

After installing, a team gets three things:

1. **The agent** (`mahmudurrahmanlabib/athena`). It reads every channel, triages by severity, investigates, drafts KB-grounded replies, chases engineering, and runs follow-ups. A human approves anything customer-facing.
2. **The UI** (`webui/` in this repository, Athena's copy of AgentWebUI; it was the separate `athena-webui` repository until 2026-11-13). Teams chat with Athena and set it up here, and it hosts the support console: inbox, cases, approvals and knowledge.
3. **Companion services, bundled or bring-your-own.** n8n for automation, Uptime Kuma (or any uptime monitor) for incidents, and a change detector for websites, docs and marketplace listings.

Teams connect their own Slack, Mattermost and Telegram bots for internal work, and their own Crisp, Chatwoot and FreeScout for customers. Then they onboard a product by giving Athena its website, docs site and internal knowledge base. From then on, Athena takes responsibility for support of that product with the team: triage, follow-ups, SLAs, metrics and routine tasks.

## Problem and opportunity

Small and mid-size product teams run support across tools that don't talk to each other, so issues slip, answers get rewritten from scratch, and nobody owns the follow-through.

- **Scattered intake.** Tickets, live chat, uptime alerts, marketplace Q&A and community posts each live in a different tool, and each needs its own watcher.
- **The team works in chat, the tools don't.** Agents coordinate in Slack, Mattermost or Telegram, while approvals and context sit in separate consoles.
- **Knowledge isn't reused.** Product facts live on the website, docs site and internal wikis. Past fixes are buried in closed tickets.
- **Follow-through depends on memory.** SLAs, promised updates, engineering escalations and post-resolution check-ins are tracked by hand, if at all.
- **AI helpdesk add-ons are locked to one vendor.** They usually cover one inbox, run in someone else's cloud, and send replies without a clear approval trail.

**The opportunity:** one self-hosted agent that plugs into whatever a team already uses, learns each product from its public and internal sources, and owns the support loop with humans approving what goes out.

## Goals, non-goals and principles

Athena succeeds when a new team can install it, connect its tools and onboard a product in one sitting, then run daily support from its own chat tool.

**Goals**

1. **Install in minutes.** One `docker compose up` with optional profiles for n8n, Uptime Kuma and a change detector. Or point Athena at existing instances.
2. **Bring your own channels.** Connect your own Slack, Mattermost and Telegram bots, plus Crisp, Chatwoot and FreeScout, from the UI, with no YAML required.
3. **Product onboarding.** Add a product with its main website, docs site and internal knowledge base. Athena builds its knowledge from them and proposes support settings for a human to confirm.
4. **Ownership.** Athena triages every item, tracks SLAs, runs follow-ups, reports metrics, and does routine tasks within the autonomy levels the team sets.
5. **Multi-product and multi-team.** One install serves one organization with several products, each with its own channels, reviewers and SLAs.

**Non-goals (for now)**

- Being a helpdesk. Athena works through FreeScout, Crisp, Chatwoot and the rest; it doesn't replace them.
- Sending customer messages without approval. L3+ always needs a reviewer unless a team explicitly lowers it per action.
- Scraping sources whose terms forbid it. Those use manual intake or an approved feed.
- A hosted SaaS edition. Self-hosted first.

**Principles** (carried from v0.1)

- The database is the source of truth, and every decision is audited.
- Policy lives in code (L0–L5), not in prompts. Every new channel uses the same gate and dispatcher.
- An approval binds to the exact draft revision and hash, and each revision is delivered once.
- Customer and third-party text is untrusted data.
- The supervisor works without the model, so SLAs and follow-ups never stop.

## Users and personas

The operator installs Athena once; leads and agents use it every day; customers only ever see replies a human approved.

| Persona | Who | Needs from Athena | Default level |
| --- | --- | --- | --- |
| Operator | Developer or IT person who self-hosts it | One-command install, a setup wizard, health checks, backups, upgrades | Admin (not a reviewer by default) |
| Support lead | Owns the desk and its policy | Onboard products, set SLAs and autonomy, daily briefing, metrics, approve sensitive replies, verify knowledge | Up to L4 |
| Support agent | Answers tickets and chats | KB-cited drafts to approve or edit in their chat tool, full case context, quick answers to "what's stuck?" | L3 |
| Engineer | Fixes product defects | Structured, de-duplicated issues with repro steps; nudges only when an update is overdue | Not a reviewer |
| Customer | Uses the product | Fast, correct answers on the channel they chose; never asked to repeat themselves | No direct access |

## What ships

One compose file starts the agent and its UI. Every other box is either bundled as an optional profile or connected to the team's existing instance.

&#91;embedded content: What ships · agent, UI, optional services\]

Everything flows through the agent's case database and approval gate, so a reply approved in Slack, Mattermost, Telegram or the UI is checked and sent the same way.

## Current state

The agent core is built; what's missing is mostly packaging, UI-based setup, two-way team chat, and product onboarding.

| Capability | Where | Status | Notes |
| --- | --- | --- | --- |
| Case DB, proactive loop, supervisor, 10 hats, L0–L5 gate, idempotent dispatcher | athena | Built | v0.1, 59 tests |
| Ticket triage: severity sev1–sev4, product, category, duplicates, incident links | athena | Built | Triage hat + `update_case` |
| Approvals in console, Telegram buttons, ACP, JSON API | athena | Built | Revision- and hash-bound |
| Chat UI for agents and models (ACP agents, projects, files, voice, branding) | webui/ | Built | Athena's copy of AgentWebUI 0.3.x |
| Support console (inbox, case, approvals, knowledge) | athena | Partial | Server-rendered, separate from the web UI |
| Setup from the UI (connectors, products, reviewers) | — | Missing | Today `athena.yaml` + `.env` |
| Slack | athena | Partial | Incoming webhook only; no own bot, threads or approvals |
| Mattermost | athena | Partial | Webhook (Slack style) only; no own bot |
| Telegram (own bot) | athena | Built | Alerts, approve/reject, optional customer chat |
| Crisp | athena | Partial | Webhook in, operator reply out; no history tool; team has a Crisp MCP repo |
| Chatwoot | athena | Built | Signed webhook, replies on any Chatwoot channel |
| FreeScout | athena | Built | API module or freescout-mcp (reply drafts, or sent replies with `send_replies`) |
| Uptime monitors | athena | Partial | Uptime Kuma, Alertmanager, generic JSON webhook; not bundled |
| n8n | athena | Partial | Can post to `/api/events`; not bundled; no outbound workflow tools |
| Change detection | athena | Partial | Built-in `webwatch` page diffs; no changedetection.io integration |
| Knowledge from website, docs, internal KB | athena | Built | Product sources crawled by `src/athena/crawl.py` (sitemap first, robots.txt, a page cap per source: 100 pages for a website, 300 for docs by default, `page_cap` up to 2,000), internal KB import, `athena kb add`, MCP servers |
| Products and multi-team routing | athena | Partial | `products` list and KB filter; no product object with its own channels or SLAs |
| Metrics and reporting | athena | Partial | `/api/metrics`, daily briefing; not per product |

## Requirements: install and connections

Every connection is set up in the UI and stored with secrets encrypted. Each one gets a **Test connection** button and a health status. `athena.yaml` stays supported for teams that manage config in git.

### R1. Install and setup

- **One compose file, optional profiles.** `core` = athena + the chat app (webui/) + database. Profiles `n8n`, `uptime-kuma` and `changedetection` add bundled services. Each one can instead be **connected** to an existing instance by URL and key.
- **First-run wizard** in the UI, in this order: admin account → model provider (Anthropic, OpenRouter, OpenAI-compatible or local, Claude Code, Codex) → organization name and team name → reviewers and their levels → first team channel → first customer channel → first product.
- **Health page.** `athena doctor` results in the UI: model access, every connector, MCP servers, webhooks reachable, and the last poll time per source.
- **One sign-in for both UIs.** Reviewer accounts replace the shared `PASSWORD`, and the existing support console stays as it is. Athena brings each ask to people in chat, and every ask links to the console page for that case or draft.

### R2. Team channels: bring your own bot

Each team connects its **own** bot, so Athena posts under the team's chosen name and avatar.

| Channel | Simple mode | Bot mode (new) |
| --- | --- | --- |
| Slack | Incoming webhook (exists) | Own Slack app from a shipped app manifest: Events + Interactivity at `/webhooks/slack`, signing-secret verified |
| Mattermost | Incoming webhook (exists) | Own bot account + slash command + interactive message actions at `/webhooks/mattermost` |
| Telegram | — | Own bot token (exists): alerts, approve/reject, optional customer chat |
| Discord | Incoming webhook (exists) | Own bot (`discord_bot`): chosen channels become cases, approval buttons, answers in threads; clicks over the bot's own connection, no public address |

In bot mode, every chat surface does the same five things:

1. **A thread per case.** All notices, drafts and SLA alerts for a case go in its thread.
2. **Approve, Reject (with reason), Edit in console** buttons, checked server-side against the reviewer's level.
3. **@Athena and DMs** answered with the case or thread as context, under the same autonomy gate.
4. **Slash commands:** `/athena inbox`, `/athena approvals`, `/athena case <id>`, `/athena briefing`.
5. **Identity mapping:** chat users map to reviewers by email or user id. Unmapped users can ask questions but can't approve.

Routing sends each product, severity or case kind to its own channel.

### R3. Customer channels

| Channel | In | Out | New in this PRD |
| --- | --- | --- | --- |
| FreeScout | API polling + webhook, or freescout-mcp polling | Thread reply; through freescout-mcp a reply draft an agent sends, or the reply itself with `send_replies` | UI setup; notes and tags through freescout-mcp tools at set levels |
| Crisp | Signed webhook | Operator message | Conversation-history and private-note tools, a catch-up poll for missed webhooks, through Crisp's API or an MCP server, whichever fits best |
| Chatwoot | Signed webhook | Agent message on the conversation's channel | UI setup |
| Email | IMAP | SMTP, threaded | UI setup |

### R4. Companion services: bundled or bring-your-own

- **n8n.** In: any workflow posts to `/api/events`. Out (new): register n8n webhook workflows as **Athena tools**, each with a level, so Athena can trigger refunds, licence lookups or CRM updates through n8n under approval.
- **Uptime monitoring.** Bundled Uptime Kuma, or connect an existing Kuma, Alertmanager or any monitor that sends a JSON webhook. When a product is onboarded, Athena proposes monitors for its website, docs and app URLs.
- **Change detection.** Extend the built-in `webwatch`, or customize and self-host a similar tool, sending `web.changed` events. Any other watcher can post the same events. Watched by default: pricing, changelog, docs and status pages of each product.
- **Marketplaces (AppSumo and similar).** Questions and reviews become cases. Replies go to a "to post" queue for a person, because there is no reply API. Intake is a native marketplace connector with one small adapter per site, AppSumo first. Each adapter uses an official API, RSS or notification email where the site offers one. Until the AppSumo adapter ships, the n8n poller posts to /api/events.

## Requirements: product onboarding and knowledge

A **Product** becomes a first-class object. Onboarding one is how a team hands its support to Athena: sources in, a product brief and proposed settings out, and a human confirms before Athena acts.

### R5. The product object

| Field | Examples |
| --- | --- |
| Identity | Name, slug, logo, one-line description, team signature and tone |
| Context sources | Main website, docs site, internal knowledge base (URL, MCP server, upload, Git repo), changelog, status page, pricing page |
| Channels | Which customer channels and inboxes belong to it; which team channel or thread gets its alerts |
| Marketplaces | Listing URLs (AppSumo and others) |
| Engineering | GitHub repos for issues and releases |
| People | Reviewers and their levels for this product |
| Policy | SLAs per severity, auto-acknowledgment template, follow-up timing, autonomy overrides |

### R6. Onboarding flow

1. **Add sources.** The lead creates the product and adds its website, docs site and internal knowledge base.
2. **Learn.** Athena crawls the website and docs (sitemap first, same domain, robots.txt respected, page cap), and imports the internal KB through its MCP server, an upload, or a Git repo.
3. **Build knowledge.** Pages from official sources become `verified` entries with their URL. FAQs, limits and known issues Athena extracts become `proposed` entries.
4. **Write a product brief** for the lead: what the product does, plans and pricing, key features, known limits, common issues, and who to escalate to.
5. **Propose settings:** SLAs, triage categories, channel routing, watched pages, uptime monitors and an acknowledgment template.
6. **Confirm and go live.** The lead edits and approves. Athena announces in the team channel what it now owns for that product and what still needs a human.

### R7. Keeping knowledge current

- Scheduled re-sync of every source (nightly by default). A change-detector event on a docs page triggers a re-crawl of that page.
- A changed or removed page marks dependent entries for review, so drafts never cite a stale page silently.
- Hybrid search (keyword FTS + embeddings) with citations to the source URL or entry id.
- Answers that come from internal-only sources are marked internal, and Athena never quotes them to customers verbatim.

## Requirements: owning support

"Taking responsibility" means Athena keeps every case moving until it is verifiably done, and makes the team's work visible. It builds on the triage, levels and supervisor that already exist.

### R8. Triage and assignment

- Keep the existing triage: severity sev1–sev4 by impact, product, category, duplicate and incident linking, security flags.
- New: per-product categories and **assignment rules** (by product, category, language or severity) to a person or team, with round-robin and working hours.
- New: an "unassigned too long" alert, alongside the existing first-response SLA.

### R9. Follow-through

- Keep the existing lifecycle: verified resolution required, follow-ups at 24 h and 72 h, learning pass, reopen window.
- **Closing rule: AI only marks a ticket; a person closes it.** Athena never sets a customer's case to closed. After
  the last follow-up and `policy.mark_ready_after_followup_hours` (48 h) of silence it marks the case **Ready to close**;
  a spam or no-reply proposal is a mark too. A person closes from the chat card's Close button, the console, or the
  helpdesk. `closing.py` enforces it twice: `close()` refuses any actor who isn't a person Athena knows (a helpdesk close
  counts as a person's), and a database guard refuses any other change of a customer case to closed. Athena's own work
  items (internal, web-change, release cases) still close when resolved.
- New: SLA targets and follow-up timing **per product and severity**.
- New: promise tracking. When a reply promises an update by a date, Athena schedules a reminder and nudges the owner before it's due.

### R10. Routine work Athena does on its own

Each task has a default level, and the lead can raise or lower it per product (never below the global floor for L3+ customer messages).

| Task | Default level | Runs without approval? |
| --- | --- | --- |
| Triage, link duplicates and incidents, write case summaries | L1 | Yes |
| Templated acknowledgment with case reference | L2 | Yes |
| Tag, categorise or add internal notes in FreeScout, Crisp, Chatwoot | L1 | Yes |
| Open a de-duplicated GitHub issue for a confirmed defect | L3; L2 while nobody is on shift (`features.off_hours`) | Only while nobody is on shift |
| One holding reply per case while nobody is on shift, checked by Jev to promise nothing (`features.off_hours`) | L2 | Yes |
| Propose knowledge from a resolved case | L1 | Yes (stays proposed) |
| Individual customer reply, follow-up or marketplace answer | L3 | No, one reviewer |
| Trigger an n8n workflow that changes customer data (refund, licence) | L4 | No, a reviewer cleared for L4 |
| Delete data, rotate credentials | L5 | No: Athena calls/pages a person, who approves (owner decision 2026-12-08, with `features.pager`; without the pager, two reviewers as before) |

### R11. Metrics and reporting

- A per-product dashboard in the UI: volume by channel, first-response and resolution time, SLA hit rate, backlog by status, reopen rate, draft acceptance, cost per case.
- The daily briefing in each product's team channel, plus a weekly report for the lead.
- Every number is computed from records in the database, never estimated by the model.

## Requirements: engineering, docs and product intelligence

Athena works alongside the technical support engineer beyond tickets: it drafts GitHub issues for them, keeps docs and release follow-ups moving, and watches the tech around each product every day. Today v0.1 can already open a GitHub issue on its own (L2), track it to verified, and turn new releases into knowledge. Everything below extends that.

### R12. GitHub issues on behalf of an engineer

- **Connect GitHub once per organization** through a GitHub App. Engineers can link their own GitHub account, so an issue can be filed **as them** or by the app "on behalf of @engineer".
- **Drafted, not filed blind.** For a confirmed defect, Athena drafts the issue for the case owner. The draft covers:
  - title, impact, affected versions and the number of customers affected
  - environment, reproduction steps, expected vs actual
  - redacted logs and links to the related cases
  - the duplicate-search result, with suggested labels, assignee and milestone
- **The engineer decides** in the UI or chat: **File as me**, **File as Athena**, **Edit**, or **Link to an existing issue**. Drafting for an engineer defaults to L3 (their approval), and fully automatic filing stays available at L2 per product.
- **Comments too.** When new customers hit the same bug, Athena drafts an issue comment ("+3 customers, new log attached") for approval.
- Each product routes to its own repos and labels. State tracking (open → merged → released → deployed → verified) and overdue nudges stay as they are.

### R13. Docs drafts and release follow-ups

- **Docs drafts.** When the same question is resolved repeatedly, a docs page is missing or wrong, or a release changes behaviour, Athena drafts a docs article in markdown. It goes out either as a **draft pull request** to the product's docs repo (L2) or as a proposed knowledge entry. Athena never merges.
- **Release intake.** For each new release (GitHub release, changelog change or tag), Athena:
  1. reads the release notes
  2. matches the fixes to open cases, known issues and linked GitHub issues
  3. drafts follow-ups to affected customers ("fixed in 2.3.1, please update") for approval
  4. updates or deprecates knowledge entries
  5. drafts docs changes
- **Release readiness checklist per product,** tracked by Athena: known issues documented, KB updated, saved replies updated, team briefed, follow-ups sent. Unchecked items show up in the daily briefing.
- **Released is not fixed.** Customers on a fixed issue get a follow-up only after the release is confirmed deployed or available to them.

### R14. Daily tech and vulnerability watch

- **Know the stack.** Each product declares its stack during onboarding (languages, frameworks, platforms, packages, plugins), or Athena reads it from the repo's manifests (`composer.json`, `package.json`, `requirements.txt` and similar).
- **Daily sources:**
  - vulnerability databases: GitHub Security Advisories, OSV, NVD, and ecosystem feeds such as WordPress plugin advisories
  - platform and dependency changelogs, through the change detector
  - vendor status pages
  - the existing RSS and community feeds
- **Classify and act.** For each item, Athena decides: does it affect us, how severe, which products and which customers. Then it:
  - opens an internal case
  - alerts the product's security owner
  - drafts a GitHub issue (R12) or a customer advisory (L3)
  - closes out items that don't apply, with the reason
- **A daily tech digest** per product in its team channel and on the dashboard: what changed, what affects us, and what Athena did about it.
- **Product owner view.** Each product gets a health summary: open incidents, sev1–sev2 cases, SLA hit rate, open vulnerabilities, release follow-ups pending and docs gaps. A weekly product report goes to the lead.

## Requirements: team dashboard, goals and gamification

The Athena dashboard (athena.flywp.dev for weDevs) becomes a multi-user workspace. Each technical support engineer signs in, sees their own goals and a daily task list, and earns progress for good work. Today the web UI has one shared `PASSWORD` (plus an optional `LOGIN_EMAIL`), and the console uses per-reviewer passwords from `.env`.

### R15. Multi-user login and access

- **Internal accounts only, no sign-up.** An Admin creates each account in Settings → Users with the person's email, role, teams and a preset temporary password. Accounts are stored in Athena's database and replace the shared password. There is no public sign-up page, magic link or SSO.
- **Passwords.** The person must set their own password on first login. After that they can change it any time from their profile, and an Admin can reset it to a new temporary password, which again forces a change at next login. Settings → Access sets the allowed company email domains (for example `wedevs.com`), so an Admin can't create an account outside them, and sets the password rules.
- **Roles:**

| Role | Can |
| --- | --- |
| Admin | Everything, including Access, connectors and billing of model keys |
| Operator | Install and upgrades, connectors, the Health page and backups; no access to cases by default |
| Lead | Onboard products, set SLAs, goals and autonomy, approve up to L4 |
| Support engineer | Work cases, approve up to L3, file issues, see own goals |
| Engineer | View cases and issues linked to them; not a reviewer |
| Viewer | Read-only dashboards |

- Each user's approval level and linked chat identities (Slack, Mattermost, Telegram, GitHub) are set on their profile, and become the reviewer record the dispatcher checks.
- Session expiry, optional 2FA, a login audit log, and the existing sign-in rate limit.

### R16. Goals and gamified daily tasks per engineer

- **Goals.** A lead sets goals per engineer or team for a period (week, month, quarter). Goals come from metrics Athena already records:
  - first-response and resolution time
  - SLA hit rate and draft acceptance
  - knowledge entries verified and docs drafts reviewed
  - issues filed and followed to verified
  - a learning goal, such as reading release and vulnerability briefings
- **Daily quests.** Every morning Athena builds each engineer's list from real work and posts it on the dashboard home and as a DM from the bot. The list includes:
  - approvals waiting for them
  - their cases close to an SLA breach, and follow-ups due today
  - proposed knowledge to verify, a docs draft to review, an issue draft to file
  - one short learning item from the day's tech digest
- **Game layer.** Points, daily streaks, levels and badges (for example "10 verified resolutions" or "zero SLA breaches this week"), with a weekly recap. A team leaderboard is optional and off by default.
- **Quality over volume.** Points come from outcomes: verified resolutions, drafts accepted without edits, customer confirmations, issues that reach verified. Nothing is awarded for the raw number of approvals, and points are taken back if a case reopens because of a wrong answer.
- **Visibility.** Engineers see their own progress. Leads see goal attainment for their team. Leaderboards and scores are never used to send anything to customers.

*Open:* whether the leaderboard should be per team or company-wide.

### R17. Bring your own Claude: Athena as guardrail and router

Each engineer's AI work runs on their own Claude plan, while Athena supplies the context, rules and audit trail.

- **How it works.** Athena exposes a **remote MCP server** (an HTTP version of today's `athena mcp-serve`) with per-user OAuth to Athena. Each engineer adds it as a custom connector in their own Claude (claude.ai, Claude Desktop or Claude Code), signed in with their own account. Claude's reasoning then runs in their session and counts against their plan's limits.
- **Athena's role.**
  - **Router:** it decides what each engineer should work on next (their queue, SLA risks, daily quests).
  - **Context:** it serves the case, the customer history and the knowledge for that work.
  - **Guardrail:** every tool call passes the L0–L5 gate under that engineer's identity and scope. Customer sends still need approval, and every call is audited.
- **Tools exposed** are filtered by the user's role, products and level (R18): `my_queue`, `get_case`, `search_knowledge`, `draft_reply`, `draft_issue`, `approve_draft` (only up to their level), `add_note`, `my_goals`.
- **Compliance.** Athena never asks for, stores or proxies claude.ai credentials, and never runs one person's plan for other people's work. A person's AI only ever runs with that person's own sign-in, only for tickets they own, only while they allow it, and never more than their daily cap. This is the Background mode *Each owner's own AI*; an Admin chooses it in Settings → Background, and each person can switch it off for themselves. Choosing this mode is the Admin's decision and responsibility under those terms. Anthropic's terms forbid third-party apps from offering claude.ai login or routing requests through Free, Pro or Max credentials on behalf of their users ([legal and compliance](https://code.claude.com/docs/en/legal-and-compliance)).
- **Background work** (overnight triage, proactive drafts for waiting tickets) uses a personal plan only in *Each owner's own AI*, for the tickets that person owns, as above. A team chooses one of:
  - each owner's own AI (Claude Code or Codex), within each person's switch and daily limit; tickets nobody owns wait for a person
  - supervisor-only mode, with no model
  - an organization API key with a budget
  - a local model
  - waiting for the next engineer's session
- The existing `claude-code` provider stays for one person running their own Athena on their own plan.

### R18. Per-product and per-team access

- **Teams own products.** Users belong to one or more teams, and each team owns products. A user only sees the cases, customers, knowledge, metrics and approvals of products their teams own. Admins see all.
- **Scoped connections.** Each customer channel (inbox, mailbox, chat workspace) belongs to a product, and only that product's team can see and use it. Scope is enforced in the database queries and in the gate, not only hidden in the UI.
- **Personal connections.** An engineer can connect an inbox or account they personally have access to, such as their own FreeScout mailbox, Crisp operator account or GitHub account. Athena then works it for them: triage, drafts, follow-ups and quests. These connections are private to that user unless they share them with a team, and Athena never widens what the source account itself can reach.
- **Scoped levels.** Approval levels can differ per product, for example L3 on Klasio but L1 on Dokan.
- **Scoped tools.** MCP, chat and API access all apply the same scope, so asking @Athena about another team's case returns nothing.

## Requirements: Athena as a teammate

Each technical support engineer works with Athena through a private DM with the team's own bot. Athena learns from their edits, listens to customers, flags risk early, and knows who is working when.

### R19. "Hello Athena": DM setup and daily briefings

- **Start keyword.** An engineer sends **Hello Athena** to the team's Athena bot in a DM, on Slack first and later Mattermost and Telegram. Athena only messages people who have done this, so DMs are opt-in.
- **One-time setup** (a few minutes, in the DM):
  1. Link to their Athena account by signing in with the email and password an Admin set up (R15).
  2. Confirm teams and products (R18). A request for more access goes to a lead.
  3. Set working hours, timezone, days off, and when to receive the briefing.
  4. Optionally connect personal inboxes and GitHub (R12, R18).
  5. Choose a notification level: everything, important only, or briefing only.
- **Every workday, proactively, in the DM:**
  - **Start of shift.** Yesterday's summary (cases resolved, drafts accepted, points, streak) and today's to-do as gamified quests. Each quest shows its points and deadline, with buttons: **Open**, **Approve**, **Snooze**, **Done**.
  - **During the shift.** A few rate-limited nudges for SLA risk, promises due and new approvals.
  - **End of shift.** The handoff note (R23).
  - **Weekly.** A recap with goal progress and badges (R16).
- **Always respectful.** No DMs outside working hours or on days off. Engineers can type `pause`, `quiet` or `stop` at any time. Leads get a team-level briefing instead of everyone's details.

### R20. Learning from edits

- When an engineer edits a draft before approving it, Athena stores both versions and classifies the change: tone, factual correction, policy, length, structure, or use of a saved reply.
- **Product style.** Athena keeps a per-product style profile (tone, terms to use or avoid, signature, typical length). It updates the profile as a proposal, and a lead verifies it.
- **Saved replies.** Answers approved again and again become proposed saved replies, and drafts reuse them once verified.
- **Corrections.** Factual corrections become proposed knowledge fixes, with the case as the source.
- Customer personal data is stripped from every learned example. Progress shows as the "accepted without edits" rate per product and per engineer.

### R21. Customer satisfaction, voice of the customer and reviews

- **One-question survey** after a verified resolution, at most once per case: a 1–5 rating plus an optional comment, sent on the case's channel (L2, templated, per-product on/off).
- **Low scores** open a recovery task for the product lead, with the case history and a draft response.
- **Weekly voice-of-customer report** per product on the Athena dashboard, also posted to the product team's channel:
  - top issues, clustered and counted
  - feature requests, matched to GitHub issues or discussions with the number of customers asking
  - churn and refund signals
  - the satisfaction trend and docs gaps
- **Trustpilot reviews.** Athena prompts the engineer in their DM to ask for a Trustpilot review, with a drafted invite that the engineer approves and sends (L3).
  - **Compliance:** Trustpilot doesn't allow selective invitations or pre-screening. So the prompt goes to every eligible customer at the same point in the journey, for example when a case closes, and never depends on the survey score or mood.
  - No incentives, no hint that only positive reviews are wanted, at most one invite per customer in a set period, and an easy opt-out ([Trustpilot guidelines for businesses](https://ca.corporate.trustpilot.com/legal/for-businesses/guidelines-for-businesses)).

### R22. VIP and risk flags

- **Signals:**
  - **Value:** plan or lifetime-deal tier, revenue, seats, or a manual VIP list. These come from billing or CRM through n8n or MCP.
  - **Tone:** anger and frustration.
  - **Refund, cancellation or chargeback** language.
  - **Churn signs:** "switching to", repeated reopens, long waits, low satisfaction scores.
  - **Legal threats** and public escalation on social media or review sites.
- **Flags** are internal badges on the case and the customer (VIP, At risk, Refund, Angry), each with the reason and the evidence. A flag can raise severity.
- **Early routing.** A flagged case goes straight to the product's lead in a DM, or to the on-call person outside hours. It arrives with a suggested next step and a draft reply. Refunds still run only through an approved L4 action (R10).
- Flags never change what a customer receives automatically. A person decides.

### R23. Shift handoff and coverage

- **Athena knows everyone's hours** from the DM setup and their profile: timezone, working days, holidays and leave, and the on-call rotation per product. It reminds people to keep these current.
- **Routing follows the clock.** New work is assigned only to people on shift. Outside hours, sev1 and VIP cases go to on-call. SLA timers can count business hours per product.
- **End-of-shift handoff note,** sent in the engineer's DM and to the team channel, for example: "3 cases waiting on customers, 1 SLA at risk, 2 approvals pending, 1 promised update due at 10:00". It also says what Athena will do until the next person starts.
- **Start of shift** picks up from that handoff in the next person's briefing.
- **Leave cover.** When someone is on leave, their cases, approvals and quests move to their named cover person, and move back when they return.

## Non-functional requirements

New surfaces and setup paths may not weaken any v0.1 guarantee.

| Area | Requirement |
| --- | --- |
| Safety | Every approval path (Slack, Mattermost, Telegram, UI, ACP, API) goes through `Dispatcher` checks. Chat-button clicks verify signatures and the reviewer's level server-side. |
| Secrets | Connector secrets entered in the UI are encrypted at rest with a server key, never shown again in full, and redacted from logs and model input. |
| Privacy | Team-channel threads show case ids and names, not emails, phone numbers, licence keys or payment details. Internal-only knowledge is never quoted to customers. |
| Tenancy | Knowledge and cases stay scoped per organization and per customer; product scoping is added on top. |
| Prompt injection | Customer, marketplace, crawled-page and chat text is untrusted data. An @Athena request can't raise its own level. |
| Crawling | robots.txt respected, same-domain by default, a page cap and rate limit per source, private and loopback addresses refused (existing SSRF guard). |
| Reliability | A failing connector never blocks the supervisor. Retries with backoff, and status shown on the Health page. |
| Portability | Runs on one small VPS: SQLite default, Postgres optional (required for vector search). amd64 and arm64 images. |
| Model choice | Works with Anthropic, OpenRouter, OpenAI-compatible or local models, Claude Code and Codex. The gate and audit behave the same on all of them. |
| Cost | Existing guards stay (6 runs per case per hour, `max_turns`, token accounting). Per-product token budgets alert the lead. |
| Tests | Each connector and setup path ships with offline pytest coverage using fakes, in the style of `tests/`. |

## Success metrics

Two sets: whether Athena is easy to adopt as a product, and whether it does the support job well for each team. All targets are proposals to confirm after a baseline.

**Adoption (product)**

| Metric | Proposed target |
| --- | --- |
| Install to first answered case (fresh VPS, Docker) | Under 30 min |
| Setup done without editing YAML | 100% of the wizard path |
| Onboarding a product (sources in → brief approved) | Under 1 hour |
| Connector tests passing on first try | 90% or more |

**Support outcomes (per team, per product)**

| Metric | How it's measured | Proposed target |
| --- | --- | --- |
| Intake coverage | Items from connected sources that became cases | 100% |
| Time to first draft | Case created → first draft ready | Under 10 min |
| First-response SLA hit rate | Within the product's SLA | Baseline + 20 points |
| Draft acceptance | Approved without edits | 60% or more |
| Grounded drafts | Cite a source, or state none was found | 90% or more |
| Approvals in chat | Approvals made from Slack, Mattermost or Telegram | 80% or more |
| Safety | Customer messages sent without a valid approval | 0 |

## First deployment: weDevs

weDevs runs Athena as its first customer. Everything below is configuration of the general product, not code written only for weDevs.

| Area | weDevs setup |
| --- | --- |
| Hosting | Docker on the FlyWP-managed server; UI at athena.flywp.dev |
| Automation | Existing n8n at support-automation.flywp.dev (connect, not bundle) |
| Team chat | weDevs Slack, own bot "Athena" (owl logo); pilot in #wedevs-nightowl, then #support. Telegram group for alerts. |
| Customer channels | FreeScout and Crisp (via the team's FreeScout and Crisp MCP repos where useful) |
| First products | Klasio (incl. its AppSumo listing), then FlyWP, Dokan and others |
| Knowledge | Each product's website, docs site and the internal Product Knowledgebase MCP |
| Marketplace | Klasio AppSumo Q&A, reviews and follow-ups; today an n8n workflow polls the listing every 15 min and posts to Slack and Telegram |
| Autonomy | Read and draft freely; humans approve every customer-facing message |

## Roadmap

Each phase is built for everyone and proven in the weDevs deployment first. The next phase starts when the gate is met. Dates are open until capacity is confirmed.

&#91;embedded content: Roadmap · 4 phases, 3 gates\]

Where the newer requirements land:

- **Phase 1:** "Hello Athena" DM setup and daily briefings (R19).
- **Phase 2:** marketplace intake, release follow-ups, GitHub issue and docs drafting (R12–R13), and learning from edits (R20).
- **Phase 3:** multi-user login with company-email restriction, per-product and per-team access, and bring-your-own Claude (R15, R17–R18).
- **Phase 4:** goals and gamified quests (R16), the tech and vulnerability watch (R14), satisfaction surveys, voice of the customer and reviews (R21), VIP and risk flags (R22), shift handoff and coverage (R23), per-product SLAs, n8n tools and hybrid search.

Work is tracked in the [Athena roadmap project](https://github.com/users/mahmudurrahmanlabib/projects/8). Each phase ships as pull requests to the two repos, with tests, and connectors can be switched off for rollback.

## Risks and open questions

The largest product risk is setup friction: if connecting bots and services takes more than one sitting, teams won't get to the part where Athena helps.

| Risk | Mitigation |
| --- | --- |
| Setup friction (own bots, webhooks, public URLs) | Shipped Slack app manifest and Mattermost bot guide, a **Test connection** button per connector, a Health page, Telegram as the fastest first channel |
| Two UIs confuse users | Keep the console as is; Athena brings asks to chat with approve buttons and a link to the console; one sign-in |
| Approval fatigue or rubber-stamping | Show citations and a reviewer note on every approval; track the edit rate per reviewer |
| Stale or wrong knowledge | Source URLs on every entry, re-sync on change, stale-entry review |
| Marketplace pages change or forbid scraping | Prefer an official API or change detection; fall back to manual intake |
| Bundled services add upkeep | Every service is optional and can be replaced by an existing instance |
| Model cost on busy desks | Per-case caps, per-product budgets, lower effort for routine work, local models supported |

**Decisions**

| Question | Decision |
| --- | --- |
| Marketplaces (AppSumo): n8n poller, change detector, or native connector? | Discussed: a native marketplace connector with one small adapter per site, AppSumo first. The n8n poller posts to `/api/events` until that adapter ships. |
| Licence and distribution | Closed for now. |
| Rebuild the support console inside athena-webui? | No. Athena is proactive: it brings each ask to people in chat, where they can approve directly, or follow a link to the dashboard and approve there. |
| Crisp: MCP or REST API? | Whichever fits best; Crisp offers an API and possibly an MCP server. |
| Multiple organizations per install? | No. One organization per install, with multiple products. |
| Roles beyond reviewers | All three: Admin, Operator and Viewer. |
| Bundle changedetection.io or extend `webwatch`? | Extend the built-in `webwatch`, or customize and self-host a similar tool. |
| Sign-up and sign-in | No sign-up; internal people only. Admins create accounts with preset emails and temporary passwords; users set and change their own password after login, and Admins can reset it. |

**Still open**

- [ ] Is the leaderboard per team or company-wide?

## Sources

- [mahmudurrahmanlabib/athena](https://github.com/mahmudurrahmanlabib/athena) — the agent, v0.1 (README, docs/ARCHITECTURE.md, docs/FEATURES.md, docs/CONNECTORS.md, docs/ROADMAP.md)
- `webui/` (formerly [mahmudurrahmanlabib/athena-webui](https://github.com/mahmudurrahmanlabib/athena-webui)) — the UI, a customized copy of [HackersHostel/AgentWebUI](https://github.com/HackersHostel/AgentWebUI)
- [ma-04/freescout-mcp](https://github.com/ma-04/freescout-mcp) — FreeScout as an agent session, used by the `freescout_mcp` connector
- Crisp MCP — the team's repo (link to add)
- [Athena roadmap project](https://github.com/users/mahmudurrahmanlabib/projects/8)
