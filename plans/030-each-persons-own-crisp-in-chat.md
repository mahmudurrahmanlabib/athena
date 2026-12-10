# Plan 030: Each person signs in to Crisp with their own account; Athena works their chats as them, and adds its own notes through Crisp's official MCP server

> **Executor instructions**: Read `plans/EXECUTOR.md` first. Follow the steps in order and run each step's
> verification before the next. Tests use fakes only; never call `api.crisp.chat`. A reply to a visitor is
> customer-facing: it is offered only behind its own flags and always waits for the person's own confirmation.
> If a STOP condition occurs, stop and report. When done, update this plan's row in `plans/README.md`.
>
> **Gate before any code (the owner, not the executor):** Step 0 must be recorded as passed in
> `plans/PROGRESS.md`. If it is not, mark this plan `BLOCKED: waiting for the Crisp sign-in check (Step 0)` and move on.
>
> **Drift check (run first)**: `git diff --stat e867427..HEAD -- src/athena/connectors/crisp.py src/athena/agent_setup.py src/athena/freescout_people.py src/athena/mcp_store.py src/athena/runtime.py src/athena/mcp_server.py src/athena/config.py src/athena/web/agent.py src/athena/web/personal_ai.py src/athena/web/app.py docker-compose.yml tests/test_crisp.py docs/CONNECTORS.md`

## Status

- **Priority**: P2
- **Effort**: L
- **Risk**: HIGH (relies on a Crisp sign-in route that Crisp does not document or support; holds each operator's
  Crisp session; can write to customer chats — all behind flags that start off)
- **Depends on**: 001 (Crisp webhook fails closed), 016, 023, 032 (a personal AI run's tool calls run in Athena's
  process, where confirmation cards work and secrets stay)
- **Category**: direction
- **Planned at**: commit `e867427`, 2026-11-24

## Why this matters

The owner asked (2026-11-24) for each person's own Crisp, like each person's own FreeScout
(`src/athena/freescout_people.py`): "we build one based on Crisp, where I can log in using my account and Athena can
respond on my behalf. We will use the official version as well; Athena will put in ticket notes using that."
(Decision D6 in `plans/README.md`.)

What Crisp offers (research 2026-11-24, sources in D6):

- **Official MCP server**: `https://api.crisp.chat/mcp/` (Streamable HTTP, 41 tools, including
  `send_conversation_message_note` and `send_conversation_message_text`). It authenticates with one **workspace
  token** (tier `website`, `Authorization: Bearer`), which only the workspace owner can create. Everything it writes is
  the workspace's, not a person's. → Athena's **own** notes (Part A).
- **A person's own Crisp session (tier `user`)**: `POST https://api.crisp.chat/v1/user/session/login` with `email`,
  `password` and, for accounts with two-factor sign-in, `token` (the 6-digit code). It answers `{"data":
  {"identifier", "key"}}`, used as Basic `identifier:key` with header `X-Crisp-Tier: user`. `HEAD /v1/user/session`
  says whether the session is still valid; `POST /v1/user/session/logout` ends it. Crisp's official client libraries
  removed this route in February 2019, and its reference says "user tiers are not intended for public use". It may
  change or stop without notice. The REST routes Athena needs (`GET /v1/website/{id}/conversations/{page}`, messages,
  `POST .../message` with `type` `text` or `note`) list the user tier as allowed. A message sent with a person's
  session should be theirs in Crisp (their operator id, their stats). Step 0 confirms this. → **Each person's
  own Crisp** (Part B).

Like freescout-mcp, Part B is a small MCP server, **crisp-mcp**, built in this repository and run beside Athena on
the compose network. It holds no one's credentials: each request carries the person's session in headers, sent by
Athena, which keeps it encrypted. Athena **never stores a Crisp password**. The person types it once to sign in, the
session is kept, and the password is dropped. When the session ends, the person signs in again.

Production on 2026-11-24 has no Crisp connector; nothing changes for anyone until an Admin sets this up.

## Step 0 — the owner checks the sign-in by hand (no code; before the executor starts)

On a machine of their own, the owner runs with their own account (never paste the output anywhere, it contains a
session key):

```bash
curl -s -X POST https://api.crisp.chat/v1/user/session/login -H 'Content-Type: application/json' \
  -d '{"email":"<you>","password":"<yours>"}'            # add ,"token":"123456" if you use two-factor sign-in
# expect {"error":false,...,"data":{"identifier":"…","key":"…"}}
curl -s -o /dev/null -w '%{http_code}\n' -I -u '<identifier>:<key>' -H 'X-Crisp-Tier: user' https://api.crisp.chat/v1/user/session
# expect 200
curl -s -u '<identifier>:<key>' -H 'X-Crisp-Tier: user' -H 'Content-Type: application/json' \
  -X POST https://api.crisp.chat/v1/website/<website_id>/conversation/<a test session_id>/message \
  -d '{"type":"note","from":"operator","origin":"chat","content":"Athena sign-in test"}'
# then in Crisp: the note shows as the owner (name, avatar), not as a plugin
curl -s -u '<identifier>:<key>' -H 'X-Crisp-Tier: user' -X POST https://api.crisp.chat/v1/user/session/logout
```

Record in `plans/PROGRESS.md`: the error `reason` texts seen, if any (wrong password, two-factor needed), whether the
note showed as the owner, and the date. Recommended as well: ask Crisp support whether this use of the user tier is
allowed for the team's own accounts. **If the note does not show as the owner, or login is refused, Part B is
blocked; Part A still proceeds.**

## Current state

- `src/athena/connectors/crisp.py`: `CrispRest` (`:48-84`, REST with the connector's token: `_data`,
  `unread_conversations`, `messages`, `send(session_id, content, *, note=False)`, `operators()`), `headers`
  (`:108-110`, Basic `identifier:key`, `X-Crisp-Tier` from setting `tier`, default `plugin`), `deliver` (`:158-160`,
  ignores `d.meta`), team tools `<name>_get_conversation` (L0) / `<name>_add_note` (L1) with `features.crisp_history`
  (`:162-`).
- `src/athena/agent_setup.py`: `OperatorLink` (`:57-`), `crisp_inboxes(athena, principal)` (`:202-229`),
  `find_crisp_operator` (`:232-`). `/welcome/crisp` (`web/agent.py:245-`) records which inboxes are yours and
  which operator you are, by an email or id you type. **Gap:** nothing checks the operator is the person's own.
  Part B replaces the typed claim with a sign-in.
- `src/athena/freescout_people.py` is the whole pattern to copy for Part B:
  - the model `FreeScoutPerson` (`:76-`, secret encrypted with `athena.secret_box.encrypt_json`)
  - the team server: kv `freescout_people/server` and the env vars `FREESCOUT_MCP_URL` / `FREESCOUT_MCP_TOKEN` (`:119-172`)
  - `identity_headers` (`:261-277`), `_HttpConnection` (`:279-303`), `PersonSession` (`:305-349`), `explain`
    (`:351-`), `connect` / `disconnect` / `check` (`:389-`)
  - `daily` and `tick` (`:615-653`), `notifications` (`:655-`)
  - `TOOLS` / `AUDIT` / `chat_tools` / `_handler` / `_status_tool` (`:720-`)
  - routes in `src/athena/web/freescout_people.py`, the card `templates/_freescout_card.html`, and the
    first-day step `/welcome/freescout`
  - tests in `tests/test_freescout_people_r5.py` (fake server `FakeFreeScoutMcp` `:46-186`; personal-run setup
    `:188-250`, `:395-400`)
- `docker-compose.yml:118-140`: the `freescout-mcp` service (profile, `expose` only, read-only, `cap_drop: [ALL]`,
  `MCP_TOKEN`). The crisp-mcp service copies it.
- `src/athena/mcp_store.py`: MCP servers added in Setup → Tools & MCP (`/setup/tools`, `features.setup_ui`; remote
  only; header values encrypted; allowlist and a level per tool). `suggested_level(tool, default)` (`:52-`) gives
  destructive tools L5, read-only at most L1.
- Per-person tools reach a run through `freescout_people.chat_tools` in `runtime.py:759-774` (`ask`); plan 032 makes
  them reach a person's own Claude Code or Codex through its bridge.

## Scope

**In scope**:
- Part A: `src/athena/mcp_store.py` (one guard), `docs/CONNECTORS.md`
- Part B:
  - new `services/crisp-mcp/` (the server, its `Dockerfile`, its tests), a `crisp-mcp` service in
    `docker-compose.yml`
  - new `src/athena/crisp_people.py` and `src/athena/migrations/1302_crisp_people.py`
  - new `src/athena/person_tools.py`; `src/athena/runtime.py` (use `person_tools`)
  - new `src/athena/web/crisp_people.py` and `templates/_crisp_card.html`; `web/app.py` (install);
    `templates/account_ai.html` (include the card); `web/personal_ai.py` (card context)
  - `src/athena/web/agent.py` (`/welcome/crisp` signs in instead of typing an operator)
  - `src/athena/connectors/crisp.py` (`deliver` as the case owner)
  - `src/athena/config.py` (`FEATURES`) and plan 023's `FEATURE_NEEDS`
  - new `tests/test_crisp_people.py`; `tests/test_crisp.py` (delivery as the owner)
  - `docs/CONNECTORS.md`, `docs/FEATURES.md`, `docs/DEPLOYMENT.md`

**Out of scope**: resolving, assigning or deleting Crisp conversations; Crisp reply/status intake for the SLA
(still deferred); storing any password; the chat app (`webui/`); FreeScout tools.

## Steps

### Part A — Athena's own notes through Crisp's official MCP server

**A1.** No new connector: an Admin adds the server in Setup → Tools & MCP (`url https://api.crisp.chat/mcp/`,
header `Authorization: Bearer <the workspace token>`), lists its tools and allows only the read tools and
`send_conversation_message_note` (Deploy notes). Add a guard in `mcp_store.py` so a mistake there cannot let Athena
message a visitor unreviewed. When a server's URL host is `api.crisp.chat`, any tool whose name starts with
`send_conversation_message` and is not `send_conversation_message_note`, and any tool whose name contains `delete`,
`remove`, `block` or `ban`, gets level **at least 3** (customer-facing: needs approval). Apply the guard in
`suggested_level` and wherever a saved per-tool level is read back, so an Admin cannot lower it below 3. A tool with no
level of its own runs at the server's `level` (`connectors/mcp.py` `as_tools`: `cfg.levels.get(name, cfg.level)`), so
the guard writes the raised level for each such tool it knows (the allowlist), and raises the server's `level` to 3 when
every tool is allowed (`allow` unset). Stored servers reach the running toolbox only through `McpStore.configs()`
(`setup.py` `_apply_mcp`), so the read-back guard goes there; servers in athena.yaml are the operator's and are not
changed. Name the constant `CRISP_OFFICIAL_HOST`.

**A2.** Test (`tests/test_crisp_people.py::test_crisps_official_server_cannot_message_a_visitor_without_approval`):
with fake tool objects named `send_conversation_message_text` and `send_conversation_message_note` on a server whose
URL is `https://api.crisp.chat/mcp/`, the first gets ≥ 3 even when an Admin saves 1, and the note keeps the level the
Admin chose.

**Verify**: `$PY -m pytest -q -p no:cacheprovider tests/test_crisp_people.py -k official` passes.

### Part B — each person's own Crisp

**B1. The server `services/crisp-mcp/`** (Python 3.11, the `mcp` package Athena already uses, Streamable HTTP, the
same shape as freescout-mcp):
- Environment: `MCP_TOKEN` (≥ 32 characters, else refuse to start), `MCP_HOST`, `MCP_PORT` (8788),
  `CRISP_WEBSITES` (comma-separated website ids this team may use; every tool refuses any other), and
  `CRISP_REPLY_ENABLED` (unset: no tool that messages a visitor exists).
- Every request needs `Authorization: Bearer <MCP_TOKEN>`. A person's session arrives in `X-Crisp-Identifier` and
  `X-Crisp-Key`. Never log headers, bodies or message content.
- Tools:
  - `session_login(email, password, token?)` → `{identifier, key, operator}`. It calls Crisp's login, then finds
    the operator in the first allowed website's `GET /v1/website/{id}/operators/list` by the same email, and
    returns `{user_id, email, name, avatar}`. Nothing is kept. Crisp's refusals become plain words: wrong
    email or password, two-factor code needed, too many attempts.
  - `session_check()` → `{valid}` from `HEAD /v1/user/session`.
  - `session_logout()`.
  - `list_conversations(website_id, page=1, assigned_to?, unresolved=true, query?)` → at most 20 rows (session id,
    visitor nickname and email, state, last update, unread count, last message ≤ 300 characters).
  - `get_messages(website_id, session_id, limit=30)` → messages with `from`, `type`, time, body ≤ 3000 characters,
    and `untrusted: true` on visitor messages.
  - `send_note(website_id, session_id, content, mentions?)`.
  - `send_text(website_id, session_id, content)`, registered only when `CRISP_REPLY_ENABLED=1`.
- Session ids must match `^session_[A-Za-z0-9_-]{1,80}$`; website ids must be in `CRISP_WEBSITES`.
- `services/crisp-mcp/tests/` with a fake Crisp (`httpx.MockTransport`) covering each tool, the token check, the
  website allowlist and that `send_text` is absent without the switch.
- `Dockerfile` (python:3.11-slim, non-root) and a `crisp-mcp` service in `docker-compose.yml` copied from
  `freescout-mcp` (profile `crisp-mcp`, `expose: ["8788"]`, read-only, `cap_drop: [ALL]`, `CRISP_MCP_TOKEN` from
  `.env`, `CRISP_REPLY_ENABLED` commented out with the same warning as `FREESCOUT_REPLY_ENABLED`).

**Verify**: `cd services/crisp-mcp && $PY -m pytest -q -p no:cacheprovider tests` all pass.

**B2. Athena's side, `src/athena/crisp_people.py`** (copy `freescout_people.py`'s structure and words):
- Model `CrispPerson`, table `crisp_people` (migration `1302_crisp_people.py`, like `0901_freescout_people.py`).
  Columns:
  - `user_id` (primary key)
  - `secret`: secretbox JSON `{"identifier", "key"}`, never a password
  - `operator`: JSON with `user_id`, `email`, `name`, `avatar`
  - `websites`: JSON list
  - `status`: `connected` or `problem`
  - `detail`, `lost_at`, `checked_at`, `created_at`, `updated_at`
- The team server: kv `crisp_people/server` or `CRISP_MCP_URL` / `CRISP_MCP_TOKEN`, with Save, Test and Remove on
  Settings → Connections → Crisp. This is the same as FreeScout's, so reuse its words and checks.
- `connect(athena, principal, *, email, password, token="")`:
  1. Require a role in `ROLES = permissions.RolesWith("work_cases")`.
  2. Call `session_login`.
  3. Require the operator's email to equal the person's Athena account email, case-insensitive (`Principal.email`,
     `identity.py:74`). Otherwise call `session_logout` and refuse: "That Crisp account isn't yours in Athena…".
  4. Encrypt and save `{identifier, key}`. Save `operator_links` rows for each of their Crisp inboxes, with
     `verified_at` set, so `crisp_inboxes` and routing keep working.
  5. Audit `crisp_people.connected`. The password exists only in this function's locals.
- `disconnect`: `session_logout` (ignore errors), delete the row, audit.
- `check`: `session_check`; invalid → `problem` with a sentence, `lost_at`.
- Daily re-check and notifications exactly like FreeScout's (`daily`, `tick`, `notifications`), wired where
  FreeScout's are (`runtime.py:348`, `notifications.py:346`).
- Chat tools via `PersonSession`-like sessions to crisp-mcp with the person's headers. Offer them only:
  - for origins in `ai_connections.CHAT_ORIGINS`: the person's own chat, never team bot threads
    (`connectors/chat_bot.py:431-435`) or background work
  - to people in `ROLES`
  - when `features.crisp_people` is on
  - always the status tool `my_crisp`; the rest only when connected.

  Each tool takes `inbox` (a Crisp connector name the person has in `crisp_inboxes`; its `website_id` is what is
  sent) and refuses any other inbox:

  | Tool | Level | confirm | crisp-mcp tool |
  |---|---|---|---|
  | `my_crisp` | 0 | no | — (status, inboxes, how to connect) |
  | `my_crisp_list_conversations` | 0 | no | `list_conversations` (`mine_only` default true → `assigned_to` = their operator id) |
  | `my_crisp_get_conversation` | 0 | no | `get_messages` |
  | `my_crisp_add_note` | 2 | **yes** | `send_note` |
  | `my_crisp_save_draft` | 2 | **yes** | `send_note`, content `"Draft reply (not sent):\n\n" + body` |
  | `my_crisp_send_reply` | 3 | **yes** | `send_text`, only with `features.crisp_people_send` |

  - Notes are confirmed as well: they are visible to every operator of the website, and visitor text in the same
    run is untrusted.
  - Each `preview` names the inbox, the session and the first 300 characters, and checks the person's level for
    that inbox's product: `scope_for(p).level_for(product)` (`scope.py:124`) must be ≥ 3 for a send.
  - Descriptions start with `[Crisp, as you]`; `source="crisp:person"`.
  - Audit `crisp_people.note`, `crisp_people.draft` and `crisp_people.reply`, with the inbox and session but never
    the text.
- `src/athena/person_tools.py`: `chat_tools(athena, operator, origin)` gathers `freescout_people` and `crisp_people`
  (plan 031 adds Slack); `close_all(sessions)`. `runtime.py:759-774` uses it.

**B3. Approved replies as the case owner.** In `connectors/crisp.py` `deliver`: when `features.crisp_people_send`
is on, `d.meta.get("act_as")` names a person, and that person is `connected` with the case's website, send through
crisp-mcp `send_text` with their session, so the reply is theirs. Otherwise send exactly as today. The connector
reaches Athena through `self.runtime` (`connectors/base.py:56`). Never fall back to signing with a borrowed name.

**B4. Signing in, for the person.** The card on Your accounts and on `/welcome/crisp` has fields Crisp email,
password and an optional two-factor code. The text says: "Athena keeps the session Crisp gives you, never your
password. Your replies and notes from Athena are yours in Crisp. Athena never sends anything to a visitor without your
click." `/welcome/crisp` keeps its inbox ticks; the typed "which operator are you" fields go away (the sign-in
answers it). Routes as FreeScout's: `POST /account/crisp`, `/account/crisp/test`, `/account/crisp/disconnect`,
`GET /api/me/crisp`.

**B5. Tests, `tests/test_crisp_people.py`** (fake crisp-mcp copied from `FakeFreeScoutMcp`; personal runs scripted
as in `test_freescout_people_r5.py:187-212`; a confirmation is a `permission` callback returning `"allow"` or
`"deny"`):
1. `test_connect_keeps_the_session_never_the_password` (the password string is in no row, response or audit)
2. `test_a_crisp_account_with_another_email_is_refused_and_logged_out`
3. `test_viewers_background_and_team_bot_threads_get_no_crisp_tools`
4. `test_tools_refuse_an_inbox_that_is_not_theirs_and_a_bad_session_id` (use `access.set_user_inboxes`,
   `access.py:312`)
5. `test_reads_use_that_persons_session_never_anothers`
6. `test_notes_and_drafts_wait_for_confirmation_and_deny_sends_nothing`
7. `test_send_reply_needs_the_flag_the_product_level_and_confirmation`
8. `test_an_ended_session_becomes_a_problem_and_the_person_and_admins_are_told`
9. `test_approved_reply_goes_out_as_the_owner_only_with_the_flag` (in `tests/test_crisp.py`, plus: without the flag
   the body is exactly today's)
10. `test_crisps_official_server_cannot_message_a_visitor_without_approval` (A2)

**Verify**: `$PY -m pytest -q -p no:cacheprovider tests/test_crisp_people.py tests/test_crisp.py tests/test_freescout_people_r5.py`
all pass; then the full console suite: baseline plus the new tests; `ruff` clean.

**B6. Docs.**
- `docs/CONNECTORS.md`: both parts. Say plainly that the per-person sign-in uses a Crisp route Crisp does not support,
  what happens if it stops (the cards show a problem; Athena's own notes through the official server keep working),
  and that no password is kept.
- `docs/DEPLOYMENT.md`: the crisp-mcp service.
- `docs/FEATURES.md`: `crisp_people` and `crisp_people_send`.

## Done criteria

- [ ] Step 0 recorded as passed in `plans/PROGRESS.md` (else this plan is BLOCKED; Part A may still be done alone)
- [ ] crisp-mcp's own tests pass; `tests/test_crisp_people.py` (10) and the `test_crisp.py` additions pass
- [ ] Full console suite: baseline plus new tests; `ruff` clean
- [ ] `grep -rn "password" src/athena/crisp_people.py` shows it only as a function parameter and in words, never in a
  stored field
- [ ] `send_text` is absent from crisp-mcp without `CRISP_REPLY_ENABLED`, and `my_crisp_send_reply` is absent without
  `features.crisp_people_send` (tests)

## STOP conditions

- Step 0 not recorded as passed: do Part A only, mark Part B blocked.
- Plan 032 not merged: stop (confirmations would never show in a personal chat, and the helper would need the key).
- A test can only pass by running a write without confirmation, by offering tools outside `CHAT_ORIGINS`, or by
  storing a password.

## Deploy notes

1. Part A: the Crisp workspace owner creates a website token (Crisp → Settings → Workspace Settings → Advanced
   configuration). An Admin adds `https://api.crisp.chat/mcp/` in Setup → Tools & MCP with that token, allows the
   read tools and `send_conversation_message_note` only, and adds the Crisp connector for intake (`tier: website`,
   webhook secret required by plan 001).
2. Part B: set `CRISP_MCP_TOKEN` (`openssl rand -hex 32`) and `CRISP_WEBSITES` in `.env`, start
   `docker compose --profile crisp-mcp up -d crisp-mcp`, save `http://crisp-mcp:8788/mcp` and the token in Settings →
   Connections → Crisp, Test. Turn on `crisp_people`. Each person signs in on Your accounts.
3. Leave `CRISP_REPLY_ENABLED` and `crisp_people_send` off until a few people have used notes and drafts for a week.
4. Restart Athena and check `/healthz`.

## Maintenance notes

- The user-tier route is unsupported. If Crisp changes it, only `services/crisp-mcp/` changes. If Crisp ever offers
  per-operator OAuth, replace `session_login` with it and keep the tool names.
- Sessions may be invalidated when someone signs in too often ("we may invalidate your older tokens"). Athena signs in
  once per person and re-checks daily; never sign in automatically again.
- Replies sent through Athena are not yet read back into the SLA clock (Crisp intake is deferred).
