# Plan 021: The chat app opens in two round trips instead of six

> **Executor instructions**: Read `plans/EXECUTOR.md` and `webui/AGENTS.md` first. Follow this plan step by step and
> run each verification. If a STOP condition occurs, stop and report. When done, update this plan's row in
> `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat e867427..HEAD -- webui/agentwebui/server.py webui/agentwebui/store.py webui/agentwebui/static/js/main.js webui/agentwebui/static/js/actions.js webui/agentwebui/static/js/athena-home.js webui/agentwebui/static/js/athena-today.js`

## Status

- **Priority**: P2
- **Effort**: M
- **Risk**: LOW–MED (boot order and sign-in states)
- **Depends on**: 003, 014 (both change `webui/agentwebui/server.py` and `main.js` first)
- **Category**: perf
- **Planned at**: commit `e867427`, 2026-11-20

## Why this matters

The team is in Bangladesh and the server is far away behind Cloudflare: each request takes about one second, while
the server answers in 2–60 ms (measured on a copy of the live database: the dashboard queries take 8–60 ms). So
speed here is about **how many requests** a screen needs, not how fast each is. Opening the chat app waits for five
or six requests one after another before the home screen is usable; the most expensive Athena endpoint is fetched
two or three times; the list of chats is re-downloaded in full every 15 seconds; every deploy makes every browser
download every file again; and the sign-in picture is 1.2 MB.

## Current state

```js
// webui/agentwebui/static/js/main.js:148-171  boot()   (abridged): each await is a round trip
const session = await api('/api/session');
...
const config = await loadConfig();                        // GET /api/config
await Promise.all([loadChats(), loadProjects()]);         // GET /api/chats, /api/projects
if (config.athena?.enabled) loadAthena().catch(() => {}); // more requests, not awaited
...
await onRoute();                                          // may GET /api/chats/<id>
```

- `athena-home.js:26` fetches `me/projects`, `me/profile`, `me/ai`, then (`:35`) `me/morning`;
  `athena-today.js:125,129` fetches `me/morning` and `me/ai` again.
- `main.js:138`: `setInterval(() => { if (signedIn && !document.hidden) loadChats(); }, 15000)`.
- `actions.js:26-36` `loadChats()` replaces `store.chats` with the full list; no request sequencing, no
  conditional request.
- `server.py` `list_chats` → `_live(app, chat, person)` runs `app[STORE].shares(chat["id"])` once per owned chat.
- `store.py` `messages(chat_id)`: for each message in the thread it scans all messages for siblings
  (`[m["id"] for m in everything if m["parent"] == message["parent"] and m["role"] == message["role"]]`), and
  `add_message` calls `messages()` again to find the parent.

```python
# server.py:176-184  _assets_version(): hashes each static file's path, size and mtime
digest.update(f"{path.relative_to(STATIC)}:{stat.st_size}:{stat.st_mtime_ns}\n".encode())
```

A deploy extracts a fresh tarball, so every mtime changes and every "immutable" asset URL changes with it.
`server.py` `index()` already rewrites `index.html` (title, asset paths, `modulepreload` links for every module).

- `webui/agentwebui/static/brand/athena-splash.webp` is 1,230,790 bytes, lossless, 1024×1536 black-and-white line
  art; an identical copy is at `src/athena/web/static/athena-splash.webp`. The owner's standing instruction: the
  picture is shown whole and unchanged (no crop, tint, mask or restyle). Re-encoding at the same pixels is allowed;
  changing how it looks is not.
- nginx in front already compresses responses (`deploy/agentwebui/nginx.conf:87-89`).
- The console database has no index on `audit_events(action, created_at)`; the query plan for the reply-stats
  query is a full scan. At today's size it costs milliseconds; it grows with the audit log, which is never pruned.

## Scope

**In scope**: `webui/agentwebui/server.py` (`index`, `_assets_version`, `list_chats`, `_live`, one new
`/api/bootstrap` route), `webui/agentwebui/store.py` (`messages`, `add_message`, one batched shares query),
`webui/agentwebui/static/js/main.js`, `actions.js`, `lib.js` (the `api()` helper at line 11, for the conditional
request), `athena-home.js`, `athena-today.js`, the two splash files,
`src/athena/migrations/1202_hot_indexes.py` (create), chat app tests.

**Out of scope**: the Athena JSON endpoints' internals (they are fast enough today), any build step or bundler,
`vendor/`.

## Steps

### Step 1: One request for what boot needs

Add `GET /api/bootstrap` returning `{"session": ..., "config": ..., "chats": [...], "projects": [...]}` built from
the same functions the four routes use (refactor those handlers to share helper functions; do not call handlers
from handlers). Signed out or password change pending: return only `session`. In `boot()`, call it once and feed
the store; keep the four routes for later refreshes. Do not inline data into `index.html` (it is cached and must
stay free of personal data).

**Verify**: new test `test_bootstrap_matches_the_four_routes` (signed out, signed in, per-person mode: a person's
bootstrap contains only their chats); count requests in a boot with a tiny test that mocks `api` is not possible
without a browser, so assert in a server test that `bootstrap` returns everything `boot()` reads.

### Step 2: Athena's home asks once

In `athena-home.js` / `athena-today.js`: fetch `me/projects`, `me/profile`, `me/ai` and `me/morning` in one
`Promise.all`, store the results (`store.set({ athenaMorning, athenaAi, ... })`), and have the sections read them
from the store instead of fetching again. A product switch refetches only `me/morning?project=`.

**Verify**: `node --check` on both files; grep shows a single call site per endpoint:
`grep -c "me/morning" webui/agentwebui/static/js/*.js` drops to the loader plus the product-switch refetch.

### Step 3: The chat list poll is nearly free when nothing changed

- Server: `list_chats` computes an `ETag` from (person, number of chats, max `updated_at`, the set of running and
  waiting chat ids, max share change) and answers `304` to a matching `If-None-Match`.
- Shares: one query for all of a person's chats (`SELECT chat_id, person FROM chat_shares WHERE chat_id IN (...)`)
  instead of one per chat; add `Store.shares_for(chat_ids) -> dict[str, list[str]]`.
- Client: `api()` passes through `If-None-Match` for this call and treats 304 as "no change"; add a sequence
  counter so a slow older response cannot overwrite a newer one.

**Verify**: new tests `test_the_chat_list_answers_304_until_something_changes` (rename, new message, share, a
reply starting → new ETag), `test_shares_are_read_in_one_query` (count statements with `set_trace_callback`).

### Step 4: Long chats stay fast

`Store.messages`: build `siblings` with one pass (`dict[(parent, role)] -> [ids]`). `add_message`: get the parent
from `chats.leaf` (fall back to the last message id) instead of calling `messages()`.

**Verify**: existing message, edit, retry and version tests pass; new test with 2,000 messages completes
`messages()` in under 100 ms.

### Step 5: Assets keep their address across deploys

`_assets_version`: hash each file's **contents** (path + SHA-256 of bytes), not its size and mtime. Compute once at
startup (it already is).

**Verify**: new test `test_the_asset_version_ignores_file_times` (touch a file → same version; change a byte →
new version).

### Step 6: A smaller sign-in picture that looks the same

Re-encode both copies of `athena-splash.webp` at the same pixel size as near-lossless WebP
(`cwebp -near_lossless 60 -q 90` or `cwebp -lossless -z 9` after quantizing is **not** allowed if it changes
colors visibly). Compare before and after with an image diff (`compare -metric PSNR` from ImageMagick, or Pillow):
PSNR must be at least 45 dB. Target under 300 KB. If `cwebp` and Pillow are both unavailable, skip this step and
say so; do not hand-edit the image.

**Verify**: `ls -l` shows both files under 300 KB and identical to each other (`cmp`); the PSNR number is in your
report.

### Step 7: Indexes for the tables that only grow

Migration `1202_hot_indexes` (console): `create_index(engine, "ix_audit_events_action_at", "audit_events", "org_id", "action", "created_at")`,
`ix_cases_created_at` on `cases(created_at)`, `ix_messages_created_at` on `messages(created_at)`.

**Verify**: `$PY -m pytest -q -p no:cacheprovider tests/test_contracts.py` → pass.

## Done criteria

- [ ] `boot()` makes one API request before the home screen renders (bootstrap), verified by reading the function
- [ ] The five new tests pass; chat app suite passes (known failure aside); console suite passes; ruff clean
- [ ] `plans/README.md` row updated with the splash size and PSNR (or "skipped: no encoder")

## STOP conditions

- The bootstrap response would have to include another person's data in any mode.
- A sign-in state (must change password, session expired mid-boot) cannot be expressed through bootstrap: keep
  `/api/session` as the first call for that state only.
- The picture cannot reach 45 dB PSNR under 300 KB: keep the best result above 45 dB and report its size.

## Deploy notes

The first load after this deploy still downloads everything once (the address scheme changed); later deploys
only re-download files that changed.

## Maintenance notes

The next step, if more is needed, is loading the Athena, Files and Settings screens on demand (`import()` on route
change) instead of preloading all 42 modules. Server-side query work is not worth doing until cases reach the tens
of thousands; measure again then.
