# Athena build brief: Phase 3 (One install, accounts, access, bring-your-own Claude)

Source of truth: `docs/PRD.md`. Covers PRD **R1, R4 (services), R15, R17, R18**, plus the Decisions table:
- one organization per install
- internal accounts only, no sign-up
- roles Admin, Operator, Lead, Support engineer, Engineer, Viewer
- don't rebuild the console
- extend `webwatch` rather than bundling changedetection.io

Touches **both repos**: `athena` (accounts, access, API) and `athena-webui` (log in against Athena instead of the shared `PASSWORD`).

## 1. Accounts and sign-in (R15)

Users live in Athena's database, replacing `reviewers` from `athena.yaml` as the runtime source. Keep reading `athena.yaml` reviewers at startup as a one-time seed and migration, so existing installs keep working.

- `users` table:
  - `id`, `email` (unique, lowercase), `name`, `role`
  - `password_hash` (argon2id)
  - `must_change_password`, `max_level`
  - `slack_user_id`, `mattermost_user_id`, `telegram_id`, `github_login`
  - `disabled`, `created_by`, timestamps
- No sign-up endpoint exists. An Admin creates users with a temporary password (Settings → Users), which sets `must_change_password=true`.
- Login (`POST /api/auth/login`):
  - email and password, constant-time compare
  - rate limit: 8 tries per IP per 10 minutes, as AgentWebUI does today
  - session cookie: HttpOnly, SameSite=Strict, Secure over HTTPS
  - session expiry is configurable
  - CSRF on forms (the console already does this)
- First login with `must_change_password` forces the change-password screen before anything else.
- Admin "reset password" sets a new temporary password and forces a change again.
- Settings → Access:
  - **allowed email domains**: creating a user outside them is refused
  - password rules
  - session length
  - optional TOTP 2FA
- Login audit log (success and failure, IP, user agent).
- `Dispatcher` and `Policy` read reviewers from `users`: `can_approve` uses `user.max_level` and role. Update every place that calls `config.reviewer(...)` (dispatch, web, Telegram, Slack, Mattermost, commands).
- **athena-webui:** add an "Athena" auth mode. The page posts the login to Athena's `/api/auth/login` (same-site proxy or a shared session secret), and the shared `PASSWORD` flow stays as a fallback for plain AgentWebUI use. Add a link to the console and a "Change password" item.

## 2. Roles and per-product and per-team access (R18)

- Tables: `teams`, `team_users`, `team_products`. A user's scope is the union of their teams' products. Admins see everything.
- Enforce scope **in queries**:
  - cases, customers, knowledge (plus the existing per-customer scope), metrics, drafts and approvals
  - chat commands
  - MCP tools
  - the API

  Add a `scope(user)` helper and use it in `list_cases`, `get_case`, `search_*`, `/api/*`, the console views and the chat-bot handlers. An out-of-scope id returns "not found".
- Per-product level overrides: `product_levels(product, user_or_team, max_level)`.
- **Personal connections:** connectors gain an `owner_user_id` and `shared_with_team_id`. A personal connector's cases are visible only to its owner (plus admins) unless shared.
- Roles matrix as in the PRD R15 table, including **Operator**: installs, connectors, the Health page and backups, and no access to cases by default.

## 3. Setup from the UI (R1)

- Connector configs live in a `connectors` table. Secrets are encrypted with a server key (`ATHENA_SECRET_KEY`, Fernet or libsodium), never returned in full, and redacted from logs. YAML-defined connectors still load and show as "managed in athena.yaml" (read-only in the UI).
- **First-run wizard** in the console. Steps: admin account, then model provider, then organization and team name, then users, then first team channel, then first customer channel, then first product (which links to Phase 2 onboarding).
- **Test connection** per connector: a `test()` method on the base class, implemented for each connector.
- **Health page:** `athena doctor` results, last poll per source, webhook reachability, model access, MCP servers.

## 4. Packaging and companion services (R1, R4)

- `docker-compose.yml` profiles:
  - `core`: athena + athena-webui + Postgres (keep SQLite as an option)
  - `n8n`
  - `uptime-kuma`

  Each has a "connect existing" alternative in the wizard (URL plus key).
- **Change detection:** extend `webwatch` rather than bundle a third-party tool. Add:
  - per-page schedule
  - CSS or regex region selection
  - a JS-rendered fetch option (Playwright, behind a flag)
  - notification to `web.changed`
  - a small "Watched pages" UI

  Default watches per product come from Phase 2 sources.
- Uptime Kuma: on product onboarding, propose monitors for the website, docs and app URLs, and create them through the Kuma API when connected and approved (L2).
- Images for amd64 and arm64, with one `install.sh` for a fresh VPS (Docker check, `.env` generation, `docker compose up`).

## 5. Bring your own Claude: remote MCP (R17)

- `athena mcp-serve --http`: streamable HTTP MCP endpoint at `/mcp`, with **OAuth 2.1 against Athena's own users** (authorization code + PKCE, dynamic client registration), so claude.ai, Claude Desktop and Claude Code can add it as a custom connector.
- Tools are filtered by the authenticated user's role, scope and level:
  - `my_queue`, `get_case`, `search_knowledge`, `search_cases`
  - `draft_reply`, `draft_issue`, `add_note`
  - `approve_draft`, only up to their level and through the dispatcher with `via="mcp"`
  - `my_goals`
- Every call is audited with the user id.
- **Compliance guard:** Athena never asks for, stores or proxies claude.ai credentials. Document the setup steps for engineers in `docs/BYO_CLAUDE.md`.
- **Background work setting** (organization level):
  - `supervisor_only`
  - `org_api_key` (with a monthly budget alert)
  - `local_model`
  - `wait_for_engineer` (queue proactive work as quests instead of running the model)

## Tests

- Login and lockout, forced password change, admin reset, domain restriction.
- A non-admin can't create users.
- Scope enforcement on every list and get path (parametrized test across endpoints and tools).
- A personal connector is private until shared.
- Secrets are encrypted at rest and redacted in API output.
- The wizard happy path.
- The MCP OAuth flow and tool filtering per role.
- Approve via MCP is refused above the user's level.
- Migration from `athena.yaml` reviewers.
