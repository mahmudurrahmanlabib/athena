# Changelog

## Unreleased

### Phase 3 (accounts and access)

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
