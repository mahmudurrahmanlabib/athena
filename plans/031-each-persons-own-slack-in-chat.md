# Plan 031: Each person connects their own Slack; their chat can search, read and post as them

> **Executor instructions**: Read `plans/EXECUTOR.md` first. Follow the steps in order and run each step's
> verification before the next. Tests use a fake Slack only (`httpx.MockTransport`); never call `slack.com`. Posting
> as the person always waits for their own confirmation in the chat. If a STOP condition occurs, stop and report.
> When done, update this plan's row in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat e867427..HEAD -- src/athena/connectors/slack.py src/athena/agent_setup.py src/athena/person_tools.py src/athena/connector_forms.py src/athena/config.py src/athena/web/agent.py src/athena/web/app.py src/athena/web/templates/account_ai.html deploy/slack-app-manifest.yaml tests/test_slack.py docs/CONNECTORS.md`

## Status

- **Priority**: P2
- **Effort**: M–L
- **Risk**: MEDIUM (stores each person's Slack user token, which can read their private messages; encrypted, offered
  only to that person's own chat runs, posting confirmed each time)
- **Depends on**: 010 (Slack connector changes), 016, 023, 032 (tool calls from a person's own Claude Code or Codex
  run in Athena's process, with confirmation cards). Plan 030 was to create `src/athena/person_tools.py` in its
  Part B, which is blocked (correction 2026-11-24, see below): this plan creates it.
- **Category**: direction
- **Planned at**: commit `e867427`, 2026-11-24

## Why this matters

The owner asked (2026-11-24) for each person to have their own Slack connection in Athena. Today Slack is one team
bot (`src/athena/connectors/slack.py`): it posts approval cards and DMs, and a person is only *linked* by member id
so their clicks count (`src/athena/agent_setup.py:335-427`, `src/athena/web/agent.py:390-445`). Athena cannot search
a person's Slack, read a thread they are in, or post as them.

Research on 2026-11-24 (Slack's docs):

- A **user token** (`xoxp-`, OAuth v2 with `user_scope`) acts as the person: `chat.postMessage` with a user token
  "inherits the icon and username of the token owner".
- **Rate limits**: for commercially distributed apps outside the Slack Marketplace, `conversations.history` and
  `conversations.replies` dropped to 1 request per minute (2025). "Internal customer-built applications are not
  impacted." Athena's Slack app is created by each team from `deploy/slack-app-manifest.yaml` and installed only in
  that workspace, so it is internal and keeps the normal limits. **Never mark the app as distributed.**
- **Slack's official MCP server** (`https://mcp.slack.com/mcp`, generally available since February 2026) works for
  internal apps with per-user OAuth and has a "draft message" tool, but Slack's public Web API has no drafts method.
  This plan uses the Web API (testable with the existing fake, same client as the bot). In Athena, "draft" means:
  Athena writes the message in the chat, and the person's confirmation card is the send button.

Recorded as decision D7 in `plans/README.md`. Production on 2026-11-24 has **no Slack connector**; nothing changes
for anyone until an Admin installs the app.

## Current state

- `src/athena/connectors/slack.py`:
  - `:64-80` `_auth` (Bearer bot token), `call(method, **payload)` (POST JSON), `read(method, **params)` (GET),
    `_check(method, r)` (raises `RuntimeError(f"Slack {method}: {error}")` when `ok` is false).
  - `:27` `API = "https://slack.com/api"`; `_check` at `:77-83`.
- `src/athena/connector_forms.py:27-31` Slack form: `bot_token`, `signing_secret`, `channel`.
- `deploy/slack-app-manifest.yaml`: bot scopes only (`oauth_config.scopes.bot`), no `user` scopes, no
  `redirect_urls`; `org_deploy_enabled: false`.
- `src/athena/agent_setup.py`: `OperatorLink` (`:56-72`, `kind="slack"`, `external_id` = member id),
  `slack_bots(athena)` (`:335`), `find_slack_member` (`:346-372`).
- `src/athena/web/agent.py:394-427`: link and unlink (`accounts.update(p.id, by=p.id, slack_user_id=...)`, and
  `setup.save_link(..., kind="slack", ...)`); `_verify_member` (`:471-`) accepts a typed member id only when Slack says
  it has the account's email.
- `src/athena/freescout_people.py` is the pattern for a person's stored credential: `FreeScoutPerson` (`:75-90`;
  `secret` is `athena.secret_box.encrypt_json(...)`, never shown back), `status` `connected|problem`, `detail` in
  words, `chat_tools` / `_handler` / `_status_tool` (`:734-796`), web routes in `src/athena/web/freescout_people.py`
  (installed from `web/app.py:593-595` only when `athena.accounts` is set), the card `templates/_freescout_card.html`
  included by `templates/account_ai.html:34`.
- `src/athena/person_tools.py` does **not** exist on this base (correction 2026-11-24): plan 030 Part B, which was to
  create it, is blocked on its Step 0. This plan creates it as plan 030 describes it: `chat_tools(athena, operator,
  origin)` gathers every "as you" tool set (today `freescout_people.chat_tools`, exactly as `runtime.py` `ask` builds
  it, plus this plan's `slack_people`; each module gates its own origins) and `close_all(sessions)`. `runtime.py`
  `ask` calls it instead of `freescout_people.chat_tools`; FreeScout's behaviour and tests stay unchanged.
- `src/athena/db.py:401-412` `kv_get` / `kv_set`; `:414` `audit(...)`.
- Migrations: `src/athena/migrations/0901_freescout_people.py` is the pattern (import the model, `create_tables`).
  Plans 004, 012, 013 and 021 use `1201`–`1204`; this plan uses `1301`.
- Tests: `tests/test_slack.py` — `FakeSlack` (`:31-60`) and `build(tmp_path, script, **slack)` (`:62-`).

## Scope

**In scope**:
- new `src/athena/slack_people.py`, new `src/athena/migrations/1301_slack_people.py`
- new `src/athena/web/slack_people.py` and template `src/athena/web/templates/_slack_card.html`
- `src/athena/web/app.py` (install the new routes next to FreeScout's), `src/athena/web/templates/account_ai.html`
  (include the card), `src/athena/web/personal_ai.py` (the card's context, next to FreeScout's at `:122-123`),
  `src/athena/web/agent.py` (the unlink route also disconnects), `src/athena/web/connections.py` (`SLACK_MANIFEST`,
  the copy of the manifest shown in Settings; `tests/test_connections.py:316-320` requires both to list the same scopes)
- `src/athena/connectors/slack.py` (two helpers that call with a given token)
- new `src/athena/person_tools.py` (FreeScout's tools as `runtime.py` builds them today, plus `slack_people`) and
  `src/athena/runtime.py` (`ask` uses `person_tools.chat_tools`; correction 2026-11-24: plan 030 Part B is blocked)
- `src/athena/connector_forms.py` (Slack: `client_id`, `client_secret`), `src/athena/config.py` (`FEATURES`) and plan 023's `FEATURE_NEEDS` (one row)
- `deploy/slack-app-manifest.yaml` (user scopes, redirect URL)
- new `tests/test_slack_people.py`
- `docs/CONNECTORS.md`, `docs/FEATURES.md`

**Out of scope**: Slack's MCP server; editing or deleting messages; reactions, canvases, files, scheduling; reading
Slack in background work; changing the bot's own behavior or the existing link flow; the chat app (`webui/`).

## Steps

### Step 1 — manifest, form, flag

- `deploy/slack-app-manifest.yaml` **and** `SLACK_MANIFEST` in `src/athena/web/connections.py:202`: under
  `oauth_config`, **before** `scopes:`, add `redirect_urls:` with one item `https://athena.example.com/oauth/slack/callback`
  (in `SLACK_MANIFEST`, a format string the Settings page fills from `web.public_url`, the item is a `{callback}`
  placeholder filled with the public `/oauth/slack/callback`, as `{url}` is with the webhook; correction 2026-11-24)
  (it must come before `scopes:`: the test's regex reads list items from `scopes:` on and would otherwise read
  `https:` as a scope); then add `scopes.user`: `search:read`, `channels:history`, `groups:history`, `im:history`, `mpim:history`,
  `channels:read`, `groups:read`, `im:read`, `mpim:read`, `users:read`, `chat:write` — each with a short comment as the
  bot scopes have. Add to the header comment: copy Basic Information → Client ID and Client Secret into the
  connector; and "Keep this app internal to your workspace: a distributed app gets Slack's 1-per-minute history limit."
- `connector_forms.py` Slack: `FormField("client_id", "Client ID", "text", False, "For people to connect their own Slack.")`,
  `FormField("client_secret", "Client secret", "secret", False)`.
- Plan 023's `FEATURE_NEEDS`: add `"slack_people": ("connector:slack",)`.
- `config.py` `FEATURES`: `"slack_people": "Each person connects their own Slack: their chat can search, read and post as them (each post confirmed)"`.

**Verify**: `$PY -m pytest -q -p no:cacheprovider tests/test_slack.py` all pass.

### Step 2 — model and migration

`slack_people.py` model `SlackPerson`, table `slack_people`: `user_id` (PK, String(100)), `secret` (Text, secretbox
JSON `{"token": ...}`), `slack_user_id` (String(32)), `team_id` (String(32)), `team_name` (String(200)), `scopes`
(JSON list), `status` (`connected|problem`), `detail` (Text, words), `checked_at`, `created_at`, `updated_at`.
`migrations/1301_slack_people.py` exactly like `0901_freescout_people.py`.

**Verify**: `$PY -m pytest -q -p no:cacheprovider tests/test_slack.py` passes (every test starts Athena on a fresh
database, so the migration runs).

### Step 3 — connecting (OAuth v2, user token)

In `slack_people.py`:

- `available(athena) -> bool`: `features.slack_people` on, one Slack connector (`agent_setup.slack_bots`), with
  `client_id` and `client_secret` set, and `athena.accounts` set.
- `start(athena, principal) -> str` (the URL to send the browser to): refuse (ConnectError in words) when not
  available or the role is not in `ROLES = permissions.RolesWith("work_cases")`. Make a nonce
  (`secrets.token_urlsafe(24)`), `kv_set("slack_people", f"state:{nonce}", {"user": principal.id, "exp": <db.now() + 600 s, ISO>})`
  (`db.now()` is naive UTC, `src/athena/db.py:28`; compare the same way), return
  `https://slack.com/oauth/v2/authorize?client_id=..&user_scope=<Step 1 scopes, comma-joined>&redirect_uri=<public_url>/oauth/slack/callback&state=<nonce>`
  (URL-encoded; `athena.config.web.public_url`).
- `finish(athena, *, code, state) -> SlackPerson` (no session: Athena's session cookie is `samesite="strict"`,
  `web/auth.py:209`, so the browser does not send it on the redirect back from slack.com; the person is the one the
  state names):
  1. Consume the state atomically: `delete(KV).where(namespace, key)` in one session and require `rowcount == 1`
     (there is no `kv_delete`; a second use finds nothing). It must not be expired.
  2. POST `https://slack.com/api/oauth.v2.access` as a form (`client_id`, `client_secret`, `code`, `redirect_uri`),
     through the bot connector's HTTP client; `ok` false → ConnectError in words.
  3. Take `authed_user.id`, `authed_user.access_token`, `authed_user.scope`, `team.id`, `team.name`. Refuse when
     `authed_user.token_type` is not `"user"`, or `team.id` differs from the bot's workspace (`auth.test` with the
     bot token, `team_id`).
  4. **Bind the Slack account to the Athena account** (this is what stops someone sending a teammate a link that
     attaches the teammate's Slack to their own Athena account): when the person has a linked `slack_user_id`, it
     must equal `authed_user.id`; when they have none, the Slack profile email (`users.info` with the bot token,
     `users:read.email`) must equal their Athena account email, case-insensitive. Otherwise refuse with "You signed
     in to Slack as someone else…" and store nothing.
  5. When the person has no linked member id yet, link it: `accounts.update(p.id, by=p.id, slack_user_id=...)` and
     `agent_setup.save_link(..., kind="slack", verified_at=now())`, as `web/agent.py:411-415` does. OAuth proves it.
  6. Save the row (token encrypted), audit `slack_people.connected` (no token).
- `disconnect(athena, user_id, *, by)`: call `auth.revoke` with the user token (ignore its errors), delete the row,
  audit. Unlinking Slack on `/welcome/slack/unlink` also disconnects (call it from that route).
- `check(athena, user_id)`: `auth.test` with the user token; `invalid_auth`, `token_revoked`, `account_inactive` →
  `status="problem"` with a sentence; otherwise `connected`, `checked_at=now()`.

In `connectors/slack.py` add `call_with(token, method, **payload)` and `read_with(token, method, **params)`, the same
as `call` / `read` but with the given Bearer token, and `exchange_code(...)` for the form POST. Never log a token.

Web (`web/slack_people.py`, installed from `web/app.py` beside FreeScout's, only when `athena.accounts` is set):
`POST /account/slack/connect` (CSRF form, submitted with `target="_blank"` so Slack opens in a new top-level tab:
the card is shown framed inside the chat app and slack.com refuses to be framed) → 303 to the Slack URL;
`GET /oauth/slack/callback?code&state` (deliberately **not** under `/account`: `/account` is a console page the
chat-app front door redirects, `web/embed.py:26-28,121-126`; no sign-in needed, see `finish`; `error=access_denied`
→ "You cancelled. You can close this tab."; success → "Slack is connected. You can close this tab."); `POST /account/slack/test`; `POST /account/slack/disconnect`;
`GET /api/me/slack` (status words, never the token). All redirect to `/account/ai#slack` with `done` or `error`. The
card `_slack_card.html` follows `_freescout_card.html`: connected as `@name` in `<team>`, checked when, Test,
Disconnect; or a Connect button; or why it isn't available.

**Verify**: tests 1–4 in Step 6.

### Step 4 — chat tools

`slack_people.chat_tools(athena, operator, origin) -> tuple[list[Tool], None]`, shaped like
`freescout_people.chat_tools`, but **allow-listed by origin**: only `ai_connections.CHAT_ORIGINS` (the person's own
chat in the chat app). Team bots call `ask` with origins such as `slack` or `telegram` and post the answer in a
channel thread (`connectors/chat_bot.py:431-435`), where a DM read would leak. Nothing either for other roles, when
not `available`, or when the row's `slack_user_id` no longer equals the account's `slack_user_id` (an Admin
re-linked them: treat as `problem`, "Connect Slack again"); the status tool `my_slack` always; the rest only when the row is `connected`.

| Tool | Level | Kind | Slack method (user token) |
|---|---|---|---|
| `my_slack` | 0 | read | — status, team, how to connect (link `#/athena/settings?p=/account/ai`) |
| `my_slack_search` | 0 | search | `search.messages` (`query`, `count` ≤ 20, `sort=timestamp`); return channel name, user, time, text (first 1000 chars), permalink |
| `my_slack_read` | 0 | read | `conversations.replies` when `thread_ts` is given, else `conversations.history`; `channel`, `limit` ≤ 50 |
| `my_slack_channels` | 0 | read | `users.conversations` (`types=public_channel,private_channel,mpim,im`, `limit` 200, one page) |
| `my_slack_post` | 3 | edit | `chat.postMessage` (`channel`, `text` ≤ 4000, optional `thread_ts`); `confirm=True` always; `preview`: `Post in <channel> as you: "<first 300 chars>"`. The card appears in the chat app through plan 032's bridge. |

Messages from anyone but the person carry `untrusted: true`. Descriptions start with `[Slack, as you]`.
`source="slack:person"`. An auth error from Slack sets the row to `problem` and returns the sentence. Audit
`slack_people.post` with channel and `ts`, never the text. Then add `slack_people` to the tuple in
`person_tools.chat_tools`.

**Verify**: `$PY -m ruff check src tests` → `All checks passed!`

### Step 5 — what the person is told

The card and `my_slack` say plainly: "Athena reads your Slack only when you ask in your own chat, and only to answer
you. What it reads goes to the AI that answers you. It never posts without your confirmation." Show this on the card
before the Connect button.

### Step 6 — tests: `tests/test_slack_people.py`

Copy `test_slack.py`'s `FakeSlack` (it asserts the `xoxb-test` bearer and a JSON body at `tests/test_slack.py:24-26`;
the copy must accept form-encoded `oauth.v2.access` and user tokens) to answer `oauth.v2.access`, `auth.test` (bot and user tokens give
different `user_id`, same `team_id`), `auth.revoke`, `search.messages`, `conversations.history`,
`conversations.replies`, `users.conversations`, `users.info`, `chat.postMessage`, recording which token each call
used. Set up people and personal runs as `tests/test_freescout_people_r5.py:187-212` and `:384-390` do (fast hasher,
`ATHENA_SECRET_KEY`, the `_personal` and `run_env` monkeypatches, `script()`); a confirmation is a `permission`
callback returning `"allow"` or `"deny"`. Tests:

1. `test_connect_sends_the_person_to_slack_with_user_scopes_and_a_single_use_state`
2. `test_the_callback_refuses_another_persons_state_an_expired_state_and_a_reused_one`
3. `test_the_callback_refuses_another_workspace_a_different_linked_member_and_an_unlinked_person_whose_slack_email_differs`
4. `test_a_successful_callback_stores_the_token_encrypted_links_the_member_and_never_shows_it`
   (the raw token string appears in no response body and no audit row)
5. `test_background_team_bot_threads_viewers_and_unconnected_people_get_only_what_they_should`
6. `test_search_and_read_use_that_persons_token_never_the_bot_token_or_another_persons`
7. `test_post_waits_for_confirmation_and_posts_with_the_users_token`
8. `test_a_revoked_token_becomes_a_problem_in_words`
9. `test_disconnect_and_unlink_revoke_and_forget_the_token`
10. `test_a_personal_ai_run_gets_slack_tools_through_the_bridge` (open plan 032's bridge for an `acp` run and list its tools)

**Verify**: `$PY -m pytest -q -p no:cacheprovider tests/test_slack_people.py tests/test_slack.py tests/test_freescout_people_r5.py`
(`tests/test_crisp_people.py` comes with plan 030 and is not on this base; correction 2026-11-24)
all pass; then the full console suite: baseline plus the new tests.

### Step 7 — docs

`docs/CONNECTORS.md` (Slack section): the user scopes, Client ID and secret, the redirect URL, "keep the app
internal", what a person's chat can do, and that posts are confirmed. `docs/FEATURES.md`: `slack_people`.

## Done criteria

- [ ] `tests/test_slack_people.py` has the ten tests and they pass
- [ ] Full console suite: baseline plus the new tests, no new failures; `ruff` clean
- [ ] `src/athena/person_tools.py` imports `slack_people` and lists it in the module tuple of `chat_tools`
- [ ] `grep -rn "xoxp-" src/athena` → only in comments or docs strings, never a value
- [ ] `grep -n -A12 "^    user:" deploy/slack-app-manifest.yaml` lists the eleven user scopes; `tests/test_connections.py` passes

## STOP conditions

- Plan 032 is not merged: stop (plan 030 is not needed: this plan creates `person_tools.py`). Without 032, `my_slack_post` can never be confirmed in a personal chat,
  and the helper process would need the server key to decrypt user tokens.
- In the deployed layout the console is not same-site with the chat app (the card's CSRF form would then arrive
  without the session): stop and report.
- Slack's `oauth.v2.access` response shape in the existing code or fixtures contradicts `authed_user.access_token`:
  stop and report.
- A test can only pass by letting `my_slack_post` run without confirmation or by offering tools to background work.

## Deploy notes

1. An Admin creates the Slack app from the updated manifest (replace `athena.example.com` with `athena.flywp.dev`),
   installs it, and fills the Slack connector: bot token, signing secret, team channel, Client ID, Client secret.
2. Turn on `slack_people`. Each person: Your accounts → Connect Slack → Allow.
3. Restart Athena and check `/healthz`.

## Maintenance notes

- If the app is ever submitted to the Marketplace or distributed, check Slack's rate limits and MCP terms again.
- If native drafts become important, Slack's MCP server (`https://mcp.slack.com/mcp`) accepts the same internal app's
  user tokens through its own OAuth; it would be a second backend behind the same `my_slack_*` names.
- Shared chats (private-chats work) show tool results to the person a chat is shared with. A person sharing a chat
  that read their DMs shares that text; the share dialog may need a warning later.
