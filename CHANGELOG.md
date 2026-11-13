# Changelog

## Unreleased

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
