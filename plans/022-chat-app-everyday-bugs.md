# Plan 022: Six everyday chat app bugs

> **Executor instructions**: Read `plans/EXECUTOR.md` and `webui/AGENTS.md` first. Each step is independent: finish
> and verify one before the next, and commit per step. If a STOP condition occurs, stop and report. When done,
> update this plan's row in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat e867427..HEAD -- webui/agentwebui/static/js/sidebar.js webui/agentwebui/static/js/actions.js webui/agentwebui/static/js/states.js webui/agentwebui/static/css/app.css webui/agentwebui/server.py webui/agentwebui/acp.py src/athena/acp/server.py`

## Status

- **Priority**: P3
- **Effort**: M (six S-sized steps)
- **Risk**: LOW
- **Depends on**: 010 (`src/athena/acp/server.py`), 014 and 021 (`main.js`, `actions.js`, `server.py`)
- **Category**: bug
- **Planned at**: commit `e867427`, 2026-11-20

## Why this matters

These are the small things people hit daily: a rename box that erases what you typed, the next person on a shared
computer seeing the last person's unsent draft, file actions that cannot be reached on a phone, a chat that hangs
forever on an unanswered approval card, and helper processes that grow until restarted.

## Steps

### Step 1: The sidebar rename box keeps what you type

`webui/agentwebui/static/js/sidebar.js:161`: the inline rename input is `value=${chat.title}`; the sidebar
re-renders whenever the whole `live` map changes (every animation frame while any reply streams, `sidebar.js:18`)
and on the 15-second chat list poll, and each re-render resets the box to the old title. Fix: keep the text in
local state initialised once when renaming starts (`const [draft, setDraft] = useState(chat.title)`; `value=${draft}`
with `onInput`), and make the sidebar subscribe only to what it shows: `running` and `waiting` per chat id, not the
whole `live` map (derive a small object in the selector and compare it shallowly; read `useStore` in `lib.js` for
how selectors are compared).

**Verify**: `node --check`; by reading: no path writes `chat.title` into the input while `renaming` is true.

### Step 2: Signing out clears the previous person

`sidebar.js:213-216` and `states.js:232-235` only do `store.set({ signedIn: false, ... })`. Left behind: the
composer draft (`draftText`), the open chat, `live`, the people directory cache (`athena-share.js` `asked`),
Athena's cached data (`athenaMe`, `athenaMorning`, ...), and running reply streams. Fix: add `resetSession()` in
`actions.js` that aborts running streams (add an `AbortController` to the fetch in `readEvents`/`follow`; read
`actions.js:184-229`), resets the store to its initial values except appearance preferences (export the initial
state object from `lib.js` and reuse it), and clears module caches (`loadPeople` gets a `forget()` export). Call it
from both sign-out handlers and when the session's user id changes in `boot()`. Per-browser "default
instructions" (`prefs.js:120-122`) must be keyed by user id when a user id exists.

**Verify**: `node --check` on each changed file; a small `node --test` case for the store reset if `lib.js` can be
imported in Node (it may need `globalThis.localStorage` stubbed: stub it in the test).

### Step 3: Row actions are reachable on touch screens

`webui/agentwebui/static/css/app.css:28-29`: `.row-more` has `opacity: 0` unless the row is hovered, focused or its
menu is open, and there is no rule for devices without hover. Files rows and product rows have no other way to
reach rename, delete, download or "New chat here" on a phone. Fix: add
`@media (hover: none) { .row-more { opacity: 1; } }` and make its hit area at least 40×40 CSS pixels at phone
width using the sizes already used near `app.css:501+`.

**Verify**: by reading the CSS; if a headless browser is available, a 390-pixel-wide screenshot of the Files view
shows the buttons.

### Step 4: Asking for an agent's options does not leak sessions

`webui/agentwebui/server.py` `agent_options` (about lines 456-480) calls `process.open(...)` with no session id on
every uncached request (`?refresh=1` skips the cache), and neither side ever closes those sessions
(`webui/agentwebui/acp.py:340-372` keeps every session in a map; Athena's ACP server keeps `self.sessions` forever,
`src/athena/acp/server.py:98,222`). Fix: keep one "options" session per (agent, person key) in the chat app and
reuse it; allow at most one refresh per person per 10 seconds (answer the cached value otherwise). In Athena's ACP
server, drop a session that has had no prompt for 30 minutes and no history (an LRU with a cap of 200 sessions is
enough), closing any MCP connections opened for it.

**Verify**: new chat app test `test_asking_for_options_twice_opens_one_session` (count `session/new` calls on the
fake agent); new console test `test_idle_empty_sessions_are_dropped`.

### Step 5: An unanswered approval card can be cancelled

`src/athena/acp/server.py:115-124` `request()` awaits the client's answer forever; `_permission` (`:380-396`)
checks `session.cancel` only before sending the card, so a chat whose card is never answered stays "busy" and
every later message gets "a prompt is already running in this session". Fix: in `_permission`, wait for whichever
comes first: the client's answer, `session.cancel` being set, or a 10-minute timeout (the card's own text already
says "Not allowed after 10 min without an answer"); on cancel or timeout return `"cancelled"` / `"expired"` and
make sure `session.busy` is cleared in the prompt handler's `finally`.

**Verify**: new console tests `test_cancel_ends_a_waiting_approval`, `test_an_unanswered_approval_expires`
(monkeypatch the timeout to 0.05 s).

### Step 6: A late poll cannot undo a rename or pin

`actions.js:26-36` `loadChats()` replaces the list with whatever response arrives last. If plan 021 has landed, it
added a sequence counter: confirm that `updateChat` (rename, pin, archive, move) bumps the same counter so an
in-flight poll started before the change is discarded. If plan 021 has not landed, add the counter here.

**Verify**: by reading `loadChats` and `updateChat`; `node --check`.

## Scope

**In scope**: the files named in each step, `webui/agentwebui/static/js/lib.js`, `prefs.js`, `athena-share.js`
(the `forget` export), `main.js` (one call to `resetSession()` in `boot()` when the signed-in person changed),
matching tests.

**Out of scope**: Markdown rendering (plan 014), how boot loads data and how polling is scheduled (plan 021: build
on what it left), chat privacy rules.

## Done criteria

- [ ] Each step's verification holds; new tests pass
- [ ] Chat app suite passes (known failure aside); console suite passes; ruff clean; `node --check` clean on every changed JS file
- [ ] `plans/README.md` row updated

## STOP conditions

- `useStore` cannot select a derived object without re-rendering every frame (then keep the subscription and fix
  only the input's local state; report it).
- Aborting a reply stream on sign-out also stops the reply on the server (it must not: replies continue server-side
  by design; only the browser's reading stops).

## Maintenance notes

Steps 4 and 5 are the server-side ones; the rest are browser-only. Reviewers: try rename-while-streaming and
sign-out-sign-in-as-someone-else by hand; both are quick to check and easy to regress.
