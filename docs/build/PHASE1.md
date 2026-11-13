# Athena build brief: Phase 1 (Team chat)

Source of truth: `docs/PRD.md` (exported from the Athena PRD, rev 59). This brief turns the **Phase 1** row of the roadmap into buildable work for `mahmudurrahmanlabib/athena`. Phases 2–4 come later as separate briefs.

Phase 1 gate (from the PRD): **weDevs pilot in #wedevs-nightowl for 2 weeks with 0 unapproved sends and ≥ 60% of drafts approved without edits.**

## Ground rules (from the PRD and the existing code)

- Every new surface goes through the existing gate: `Policy`, `Dispatcher.approve/reject/execute`, `Dispatcher._verify_authorization`. Chat buttons are only a surface; never bypass the dispatcher.
- Customer and chat text is untrusted data. An @Athena request can't raise its own level.
- Deterministic things (briefings, quest lists, handoff counts) are computed from the database in code, not by the model (see `reports.py`, `commands.py`).
- Follow the existing connector contract (`connectors/base.py`: `poll`, `handle_webhook`, `deliver`, `notify`, `tools`, `cursor/save_cursor`) and register in `connectors/__init__.py`.
- Every feature ships with offline pytest coverage using fakes (no network, no API key), in the style of `tests/`. `ruff check src tests` stays clean.
- Update `docs/CONNECTORS.md`, `docs/FEATURES.md`, `example_config.yaml`, `.env.example`, `CHANGELOG`-style notes as you go.

## Work items

### 1. Slack bot connector, `type: slack` (PRD R2)

Model it on `connectors/telegram.py` (notify + approve) and `connectors/chatwoot.py` (signed webhook).

- Settings: `bot_token`, `signing_secret`, `channel` (default team channel), `alert_channel` (optional), `routes` (optional map: product / severity / case kind → channel).
- Webhook `POST /webhooks/<name>` handles three Slack payload types:
  - Events API (`url_verification`, `app_mention`, `message.im`)
  - Interactivity (`block_actions`, `view_submission`)
  - Slash command `/athena`
  - Verify `X-Slack-Signature` / `X-Slack-Request-Timestamp` (v0 HMAC-SHA256, 5-minute tolerance). Ignore retries via `X-Slack-Retry-Num` and the bot's own messages. Respond within 3 s; do the slow work in a background task.
- **Case threads.** The first notice for a case posts a parent message in the routed channel. Store `{channel, ts}` in `case.meta["slack"]` and post every later notice, draft and SLA alert for that case in the thread. Notices without a case go to `alert_channel` or `channel`.
- **Approvals.** For a draft: show the headline, case title, reviewer note, the draft body (truncated) and buttons **Approve**, **Reject**, **Edit in console** (link to `console_url`). Button value = `draft_id:revision`.
  - Approve calls `dispatcher.approve(..., via="slack")`.
  - Reject opens a modal for the reason, then `dispatcher.reject(note=..., via="slack")`.
  - After a decision, update the message to show who decided and the result. Errors go back as an ephemeral message.
- **Identity.** Add `slack_user_id: str | None` to `Reviewer` (config.py). Map clicks by that id, falling back to a `users.info` email match against a new optional `Reviewer.email`. Unmapped users get "not mapped to a reviewer" and the attempt is audited.
- **@Athena and DMs.** Run `athena.ask()`, or the equivalent used by the CLI and ACP, with the Slack thread as history. Inside a case thread, pass the case as context. Reply in the thread. Same autonomy gate; L3+ tool calls become drafts.
- **Slash command** `/athena inbox|approvals|case <id>|briefing|help`: reuse `commands.py` logic with the Slack user's mapped reviewer, not the `acp: true` operator.
- Ship `deploy/slack-app-manifest.yaml` (bot scopes: `chat:write`, `app_mentions:read`, `im:history`, `im:write`, `channels:history`, `users:read`, `users:read.email`, `commands`; event and interactivity URLs pointing at `https://<host>/webhooks/slack`). Document setup in `docs/CONNECTORS.md`.
- The existing `chat_webhook` connector stays as "simple mode".

### 2. Mattermost bot connector, `type: mattermost` (PRD R2)

Same behaviour as Slack, using a Mattermost bot account:
- REST API v4 for posts and threads (`root_id`)
- an outgoing webhook or WebSocket for mentions and DMs
- a slash command
- interactive message actions with an integration URL at `/webhooks/<name>`, verified with a shared token

Add `Reviewer.mattermost_user_id`. Factor the shared logic (threads, approval cards, identity, chat→ask) into a small `connectors/chat_bot.py` base so Slack and Mattermost differ only in transport.

### 3. "Hello Athena": DM setup and daily briefings, Phase 1 slice (PRD R19, R23 hours only)

Phase 1 has no multi-user accounts yet (that's R15, Phase 3), so link people to **reviewers from `athena.yaml`**.

- New table `team_members`: `reviewer_id`, `surface` (slack|mattermost|telegram), `chat_user_id`, `dm_channel`, `timezone`, `work_days`, `work_start`, `work_end`, `briefing_time`, `notify_level` (all|important|briefing), `paused_until`, `opted_in_at`. Migrate with the existing `create_all` pattern.
- A DM matching `hello athena` (case-insensitive) starts a short, deterministic setup:
  1. Map the person to a reviewer, by email or an admin-given code. If there's no match, tell them to ask an admin.
  2. Collect timezone and working hours with buttons and a modal, then the briefing time and notify level.
  3. Confirm. Only opted-in people ever receive DMs.
- Commands in the DM: `pause`, `quiet`, `resume`, `stop`, `settings`, `help`.
- Scheduler (in the proactive loop, dedupe with `kv` like `Supervisor._once`) sends three kinds of DM:
  - **Start-of-shift briefing:** yesterday's counts for this person, plus today's **quests** built in code:
    - drafts waiting for their approval (within their `max_level`)
    - their cases near the SLA, and follow-ups due today
    - proposed knowledge to verify
    - each quest has points (a static table for now; R16 tunes it later) and buttons **Open / Approve / Snooze / Done**
  - **During shift:** rate-limited nudges, at most N per hour, for SLA risk and new approvals.
  - **End-of-shift handoff note:** waiting-on-customer count, SLA at risk, approvals pending, promised updates due. Posted to the DM and the team channel.
- No DM outside the person's hours or while paused. Store points and streaks in a simple `quest_log` table so Phase 4 can build on it.

### 4. Crisp: history, notes and catch-up (PRD R3)

In `connectors/crisp.py`:
- Tool `<name>_get_conversation` (L0): recent messages and notes for a session, via the Crisp REST API (`GET /website/{id}/conversation/{session}/messages`).
- Tool `<name>_add_note` (L1): private note (`type: note`).
- `poll()` catch-up every `poll_seconds` (default 300): list conversations with unread visitor messages and ingest any message not already seen. Dedupe on the same `session:fingerprint` key the webhook uses, so the two never double-ingest.
- Add `intake` and `tools` to its capabilities. Use the REST API (the PRD decision is "whichever fits best"); keep it swappable for an MCP server.

### 5. Product → channel routing (PRD R2 "Routing", minimal)

- Optional `routes:` on chat connectors, for example `[{product: klasio, channel: C123}, {severity: sev1, channel: C456}]`. First match wins, otherwise the default channel.
- `Dispatcher.notify_team` gains an optional `case` argument so connectors can route and thread. Keep it backwards compatible for existing connectors.

### 6. weDevs pilot config (PRD "First deployment")

- `deploy/wedevs.example.yaml`:
  - Slack bot (pilot channel `#wedevs-nightowl`)
  - Telegram group alerts
  - FreeScout (API or freescout-mcp, whichever production uses)
  - Crisp
  - product `klasio` plus the others as placeholders
  - reviewers with `slack_user_id`
  - Asia/Dhaka timezone
  - no secrets, `${VAR}` only
- AppSumo for Klasio: document how the existing n8n workflow posts to `POST /api/events` (`case.message.received`, `source: appsumo`, `thread_ref` = question id) until the native marketplace connector ships in Phase 2.

## Out of scope for Phase 1

Multi-user accounts and the company-email restriction (R15), bring-your-own-Claude remote MCP (R17), per-product access (R18), product onboarding and crawling (R5–R7), GitHub issue drafting for engineers (R12), docs and releases (R13), tech and vulnerability watch (R14), full goals and gamification (R16), learning from edits (R20), CSAT and voice of the customer (R21), VIP flags (R22), full coverage and leave (R23 beyond hours and handoff).

## Definition of done

- `pytest` green, with new tests for:
  - Slack signature verification and replay rejection
  - an approval click going through the dispatcher (approve, stale revision, unmapped user, double click)
  - case threading
  - the "hello athena" setup flow
  - briefing quiet hours
  - Crisp catch-up dedupe against the webhook
  - Mattermost parity
- `ruff check src tests` clean; `athena doctor` reports the new connectors.
- Docs updated: `CONNECTORS.md`, `FEATURES.md`, example config, `.env.example`, and the Slack app manifest.
- One PR per work item (or a stacked series), each with a short description and a test plan.
