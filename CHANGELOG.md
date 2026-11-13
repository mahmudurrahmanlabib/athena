# Changelog

## Unreleased

### Phase 3 (accounts and access)

- **Accounts and sign-in** (PRD R15, `features: {accounts: true}`; docs/ACCOUNTS.md). People sign in with an email and password an Admin set up; there is no sign-up.
  - `users`, `user_sessions` and `login_events` tables (migration `0301_accounts`). Passwords are argon2id; sessions are random tokens stored as SHA-256.
  - `POST /api/auth/login` (cookie: HttpOnly, SameSite=Strict, Secure over HTTPS; the token is also returned for a same-site proxy such as Agent WebUI), `GET /api/auth/session`, `POST /api/auth/logout`, `POST /api/auth/password`, `/api/auth/totp/*`.
  - Sign-in is limited per address and per account (8 wrong tries per 10 minutes by default), and every attempt is logged.
  - A temporary password must be changed before anything else. Admins reset passwords, which signs the person out everywhere.
  - Console: a sign-in page, Your account (password, optional 2FA), and Settings → Users, Access (allowed email domains, password rules, session length, sign-in limits) and Sign-ins. The same as JSON under `/api/users`, `/api/access`, `/api/auth/events`.
  - `athena.identity` reads the `users` table. Reviewers in athena.yaml are copied in once at startup and keep their id, level, chat ids and API token. Operators, Engineers and Viewers never approve; an L5 reviewer becomes an Admin.
  - `athena users add|list|reset-password|enable` and `athena secret-key`. `web.trusted_proxies` for the real client address behind Agent WebUI or nginx.

### Phase 1 (team chat)

- **Wave 0 contracts.** Shared interfaces so later phases can be built in parallel, with no change in behaviour (docs/ARCHITECTURE.md, "Contracts for later phases"):
  - `athena.identity`: a `Principal` per person and an `IdentityProvider`. Today it reads the reviewers in athena.yaml. The dispatcher, the tool gate and Telegram ask it instead of `config.reviewer()`. Reviewers gain optional `email`, `role`, `slack_user_id` and `mattermost_user_id`.
  - `athena.scope`: `scope_for(principal)`, which allows everything for now. The case API calls it.
  - A `products` table seeded from `products:`, and `cases.product_id`, set by intake and `update_case` when the product name matches.
  - `notify_team(..., case=, kind=)` and `Connector.notify(..., case=, kind=)`. Older connectors keep working. Supervisor and runtime notices name their case and kind, and the `notify_team` tool takes an optional `case_id`.
  - `features:` flags in athena.yaml, all off by default, with `config.feature("name")`. `athena doctor` lists them.
  - Numbered migrations in `src/athena/migrations/`, recorded in `schema_migrations`. `0101_team_chat` adds `team_members` and `quest_log` for Phase 1. The `agent_runs.model` column moved into `0001`.
