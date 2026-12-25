# Accounts and sign-in

Athena has one account per person (PRD R15). An Admin creates each one; there is no sign-up page, magic link or SSO. People sign in with their email and a password, to Athena's console and to Agent WebUI.

Turn it on in athena.yaml:

```yaml
features:
  accounts: true
```

and set a server key in `.env` (`athena secret-key` prints one):

```
ATHENA_SECRET_KEY=...
```

The key encrypts secrets Athena stores in its database, such as two-factor seeds and, later, connector tokens. Keep a copy somewhere safe: without it they can't be read. Several keys separated by commas rotate it (the first encrypts, all decrypt). Without the variable, Athena creates `data/secret.key` and `athena doctor` warns, because that file sits next to the database.

## The first Admin

Reviewers already in athena.yaml are copied in at startup. They keep their id, level, chat ids and API token, so approvals, the audit log and the Agent WebUI dashboard bridge keep working. A reviewer at L5 becomes an Admin, L4 a Lead, and the rest Engineers (unless their `role` says otherwise). From then on the database is the source of truth: editing a reviewer in athena.yaml no longer changes their account.

A copied reviewer has no email or password yet. Create a real Admin from the server:

```
athena users add you@example.com --role admin --name "Your Name"
```

It prints a temporary password once. Sign in at `/login` with it and choose your own. Then add everyone else in **Settings → People → Invite people**.

## Inviting people and changing their access

**Settings → People** lists everyone who can sign in (filters: all, Admins, needs a password, disabled). Open someone to change their role, the projects and inboxes they work, their approval level on each project, and whether Athena may send their replies (each person then opts in for themselves; the project's allowance still caps it). Every change saves at once and is recorded in the audit log; the person's History fold shows it in words. Nothing is set once.

**Invite people** takes a pasted list of emails. Addresses outside the allowed domains, ones that already have an account and anything that isn't an email are skipped and say why. Pick each person's role, projects and inboxes, then **Create**. The next screen shows each temporary password once (never stored, never emailed), with its expiry. Copy the sign-in link and the password separately and send them in different messages; tick "I've shared it" as you go.

There is no self-service password reset anywhere: no reset link, no email. The sign-in page tells people to ask an Admin and lists them by name. An Admin makes a new temporary password from the person's page; it is shown once and signs them out everywhere.

## Roles

Four roles. Access is divided by product.

| Role | Approves | Sees and does |
| --- | --- | --- |
| Admin | up to L5 | all access: every product and inbox, People, Settings, connections, Health |
| Lead | up to L4 | all access too, but never overrides an Admin: can't change an Admin's role or account (disable, delete, reset password, turn off 2FA, sign out, edit) and can't make anyone an Admin. Leads manage Leads, Engineers and Viewers |
| Engineer | up to L3 | only the products (and inboxes) an Admin or Lead gave them, and those products' cases. Looks after those products: knowledge, goals, routines, watched pages, and the products' settings |
| Viewer | never | sees everything an Admin sees, People and Settings included, and changes nothing |

An account's own level can be lower than its role allows, never higher.

**Viewers change nothing.** Every write (POST, PUT, PATCH, DELETE on the console and `/api/`) is refused with 403 "Viewers can look but not change anything", except signing in and out, changing their own password, two-factor setup, chatting with Athena (where every tool that would change something is refused) and marking their own notifications seen.

### Roles & permissions (configurable)

What a Lead, an Engineer and a Viewer may do is set by an Admin in **Settings → Roles & permissions** (`/settings/roles`). The table above is the default; **Reset to defaults** goes back to it. One matrix: a row per permission, a column per role (Admin fixed), a switch per cell, and each role's approval cap (L0–L5). Leads and Viewers can look at it; only Admins change it.

| Permission | Lead | Engineer | Viewer | What it covers |
| --- | --- | --- | --- | --- |
| Sees every product | on | off | on | every product, inbox and case, and the Admin pages to read; off: only the products assigned to them |
| Works cases | on | on | off | triage, assign, notes, asking Athena to work a case, proposing knowledge |
| Approves customer replies | on | on | off | approving, editing, rejecting drafts and actions, up to the cap |
| Chats with tools that change things | on | on | off | chat tools and slash commands that change something |
| Adds and verifies knowledge | on | on | off | additions verified at once; verify, edit, place others' entries |
| Sets goals, routines and watched pages | on | on | off | goals, routines (including those that message customers without a person approving: the acknowledgment, the survey, and follow-ups when `policy.followups_require_approval` is off), tech watch, watched pages |
| Adds and edits products | on | on | off | products, their sources, settings and inboxes. Who works them needs Manages People. Turning the auto-send allowance down; only Admins and Leads turn it up |
| Manages People | on | off | off | invite, roles, products, levels, reset and disable (never an Admin, never above their own role) |
| Changes Settings and Configuration | on | off | off | Access, Configuration (never the athena.yaml reviewers), retention, Background, setup |
| Manages connections, services and Health | on | off | off | connections, the team's voice, n8n and monitoring, Health checks. The browser is the exception: only Admins change it or its sites; others with this switch can look and run its test |
| Changes anything at all | on | on | off | off: read-only, whatever else is on (own password, 2FA and chat still work) |
| Approval cap | L4 | L3 | L0 | people at a role's cap move with a raised cap; a lower level set for one person stays |

**Turn on `team_scope` before Engineers look after products.** The three Engineer defaults for knowledge, goals and products hold only with `features: {accounts: true, team_scope: true}`. Without `team_scope` nobody is limited to some products, so the three start off for Engineers, and the page says so. If an Admin turns one on there, every Engineer can use it on every product. A switch an Admin turned on or off away from its default stays that way when `team_scope` is turned off later, so check the Engineer column first; switches left at their default go back to off.

Guardrails no setting changes: Admins always have everything (L5); only Admins change permissions; only Admins change, disable, delete or reset an Admin or make someone an Admin, and nobody else changes someone above their own role or gives a role above their own; the athena.yaml reviewers stay Admin-only; only Admins and Leads lower the approval level of a destructive tool, or reduce how many people approve an L5 action, whoever holds `settings`; only Admins and Leads raise a product's auto-send allowance or lower one of its action levels; someone who sees only some products never takes an inbox that works for another product ([FEATURES.md](FEATURES.md), Per-product action levels, and [CONNECTORS.md](CONNECTORS.md), MCP servers); nobody approves above L5; there is always at least one enabled Admin.

Every check reads the configuration through `permissions.py` (`allows`, `cap`, `opens`), never a role name: the central write guard in `web/auth.py` (a read-only role's writes, and writes under each area's paths), scope (`access.py`), approval caps (`accounts.ROLE_MAX_LEVEL` is live), approvals (`policy.py`), chat tools and slash commands, the console pages and the chat app's tabs (`can` in `GET /api/auth/session`'s `user`, and `GET /api/me/permissions`). It's stored in the kv table (`permissions/roles`), cached and dropped on every save, so a change applies on the next request with no restart. Every save and reset is audited (`permissions.updated`, `permissions.reset`: who, and each switch or cap from → to) and listed on the page.

**Old role names** (before round 8) still load: in athena.yaml, the CLI and the API, `support_engineer` means Engineer and `operator` means Viewer. Migration 1003 converted existing accounts: Support engineers became Engineers (keeping their products, inboxes and levels), Engineers stayed Engineers (now working the products they are given, up to L3), Operators became Viewers.

## Teams and per-product access

With `features: {accounts: true, team_scope: true}`, **access is per person** (PRD R18). Projects are products.

- An Admin or Lead gives each Engineer products in **Settings → People**, and may narrow them to some inboxes of those products (none picked means every inbox). **Teams** (Settings → Teams) are a shortcut for giving many people the same products; an Engineer works the union of their own and their teams' products.
- Engineers see the cases, customers, knowledge, metrics and approvals of their products. Admins, Leads and Viewers see everything.
- **Engineers look after their own products** (`knowledge`, `goals` and `products`, on by default). What they change stays on the products they work:
  - An inbox can join their product only if no product uses it yet, or it is already on a product they work. Someone narrowed to some inboxes can move only those. An inbox they can't take shows as unavailable, with the reason and without the other product's name. A refused form saves nothing.
  - A product they add is theirs to work. It can't copy a product they don't see, take an inbox another product uses, or borrow the name another product's mailboxes go by.
  - Knowledge and watched pages need one of their products. What counts for every product (pages without a product, the watch mode, the tech watch hour) and MCP server sources stay with people who see every product. A repository only another product uses can't be added as a source or to the tech watch. One no product uses yet waits in Knowledge → Sources until someone who sees every product approves it.
  - New tickets from an inbox they add follow the product's auto-send setting. An inbox that also serves another product stays where it is: they can't take it off, because they couldn't add it back.
- An inbox with no product keeps its earlier cases where they are when it joins one. New cases go to that product's people.
- Without `team_scope` these assignments are still recorded (and used for project switchers and people's mornings), but everyone sees every project's cases, and whoever holds `products`, `goals` or `knowledge` changes every product.
- Cases with no product yet are visible to Engineers too, so someone triages them. To keep them from Engineers, turn off `unassigned_cases_visible` in Settings → Access.
- **Scope is enforced in the queries and in the gate**, not only hidden in the UI:
  - the JSON API and the console
  - the dispatcher: approve, reject and edit, and again when a send executes
  - Athena's tools when a person drives them: web chat, ACP, and MCP through a CLI provider
- Another team's case or draft reads as "not found". If someone loses access after approving a draft, their approval no longer counts.
- **Per-project levels:** on one project a person or a team can approve up to a different level, for example L3 on Klasio but L1 on Dokan. A person's own level beats their team's, and no level goes above the role's cap. Set them on the person's page in People or on the team's page.
- **Personal connectors:** give a connector an `owner` (an account id) and its cases are visible only to that person and Admins. Add `shared_with_team` (a team slug or id) to share them with a team:

  ```yaml
  connectors:
    - type: freescout
      name: sam-inbox
      owner: sam
      shared_with_team: dokan-crew   # optional
  ```

- `GET /api/me/scope` shows what the signed-in person can see and approve. Admins manage teams through `/api/teams`, `/api/users/{id}/teams` and `/api/product-levels`.
- Without `team_scope`, everyone who can sign in sees everything, as before.

## Passwords and sessions

- A new account, or one an Admin reset, has a temporary password. Until the person chooses their own, the only things they can do are change it and sign out. Unused, it stops working after 72 hours (`temp_password_hours` in Settings → Access); People shows each one's age, and the Admin makes a new one.
- Changing a password signs out the person's other sessions. An Admin reset or disabling an account signs out all of them.
- Accounts are disabled, never deleted, so the audit trail keeps their name. A disabled account can't sign in, use its yaml token, or approve, and its earlier approvals no longer count for a send that hasn't happened yet.
- **Settings → Access**: the allowed email domains (an Admin can't create an account outside them), password rules, session length (shortening it also ends long-running sessions), and the sign-in limit.
- Sign-in is limited per address and per account: 8 wrong tries per 10 minutes by default. A wrong email and a wrong password get the same answer and take the same time.
- **Two-factor sign-in** is optional per person (Your account → Two-factor sign-in) with any authenticator app. A code can't be used twice. An Admin can turn it off for someone who lost their phone.
- **Settings → Sign-ins** is the login audit log: every attempt, its result, address and browser.

## Behind a proxy

Sign-in limits and the login log use the client's address. When Agent WebUI or nginx sits in front of Athena, list it so Athena believes its `X-Forwarded-For`:

```yaml
web:
  public_url: https://athena.example.com   # https here also marks the session cookie Secure
  trusted_proxies: [172.16.0.0/12]          # the Docker network Agent WebUI reaches Athena on
```

## API

| | |
| --- | --- |
| `POST /api/auth/login` | `{email, password, otp?}`. Sets the `athena_session` cookie and returns `token` for a same-site proxy to send as `Authorization: Bearer`. `401` with `code`: `bad_credentials`, `otp_required`, `bad_otp`; `429` `rate_limited`. |
| `GET /api/auth/session` | who is signed in, and `must_change_password` |
| `POST /api/auth/password` | `{current_password, new_password}` |
| `POST /api/auth/logout` | |
| `POST /api/auth/totp/setup`, `enable` `{code}`, `disable` `{password}` | two-factor sign-in |
| `GET/POST /api/users`, `GET/PATCH /api/users/{id}` | Admins. Creating returns `temporary_password` once. |
| `POST /api/users/{id}/reset-password`, `/reset-2fa` | Admins |
| `GET /api/users/{id}/access` | Admins: projects (own and through teams), inboxes, per-project levels, auto-send permission |
| `POST /api/users/{id}/projects` | Admins: `{product_ids: [...]}` replaces the projects given to them directly |
| `POST /api/users/{id}/inboxes` | Admins: `{connectors: [...]}`, connector names; `[]` means every inbox of their projects |
| `PUT /api/users/{id}/auto-send-permission` | Admins: `{permitted: true\|false}` |
| `GET/PUT /api/access` | Admins: Settings → Access |
| `GET /api/auth/events` | Admins: the login audit log |
| `GET /api/permissions` | the permission list, each role's switches and cap, the effective permissions, the defaults and the guardrails (whoever opens the Admin pages) |
| `PUT /api/permissions` | Admins only: `{lead\|engineer\|viewer: {perms: {key: true\|false}, cap: 0-5}}`, only what's given changes |
| `POST /api/permissions/reset` | Admins only: back to the defaults |
| `GET /api/me/permissions` | what the signed-in person may do: `{role, can: {key: bool, cap}}` (also `user.can` in `/api/auth/session`) |

Every other `/api/*` route accepts the session cookie, a Bearer session token, or HTTP Basic with a copied reviewer's id and yaml token. A cookie-signed request from another site is refused.

## From the shell

```
athena users list
athena users add sam@example.com --role engineer
athena users reset-password sam@example.com
athena users enable sam
```

## Connector secrets kept in Athena

With `features: {connector_store: true}` (and `accounts`), Admins and Leads can add connectors through `/api/connectors` instead of athena.yaml. The setup wizard and **Test connection** build on this.

- **What counts as a secret:** tokens, passwords, keys, webhook secrets, and an MCP server's `env` and `headers`. They are encrypted with `ATHENA_SECRET_KEY` and stored apart from the other settings.
- **Never shown in full:** the API and Settings → Connectors show `••••last4`. To keep a secret when you update a connector, send that masked value back, or leave the key out. `remove` drops a setting.
- **Read-only yaml connectors:** connectors from athena.yaml are listed as managed in athena.yaml and can't be changed through the API. A connector added here can't take one of their names.
- **No restart needed:** changes apply at once in `athena serve`. Other processes such as `athena acp` pick them up when they restart.
- **Redacted everywhere:** Athena replaces every connector secret it knows (from here or from athena.yaml) in tool output, model input and log lines.
- **Rotating the key:** put a new key first in `ATHENA_SECRET_KEY` and keep the old one after a comma, then run `athena secret-key --rotate`. Once it reports success, drop the old key.

## First-run setup, Test connection and Health

With `features: {accounts: true, setup_ui: true}` (and `connector_store` for adding channels from the UI):

- **The setup wizard** starts at `/setup` (a welcome page) and has five steps, each its own page: your account (`/setup/account`: the first Admin, two-factor sign-in, allowed email domains) → workspace and people (`/setup/workspace`: organization, sign-off, time zone, whether L2 work and acknowledgments run by policy, invites, and a nudge to add a second Admin) → connections (`/setup/connections`) → tools and MCP (`/setup/tools`, and `/setup/tools/claude` for bringing your own Claude) → first product (`/setup/product`). Every step after the first can be skipped and revisited, and the console shows Admins a banner until all of them are done or skipped. `GET /api/setup` lists the five steps with their state. `/setup/install` explains the three ways to run Athena, with the commands for the choices you make.
- **The first Admin.** Until an Admin who can sign in exists, `/setup` asks for a one-time setup token. Athena prints the link with the token in its log at startup, and `athena setup-token` prints a fresh one. The token works once.
- **What athena.yaml sets stays there.** The wizard's model, organization, time zone and approval steps only fill in what athena.yaml leaves out. The model's API key is encrypted with the server key, and both apply right away and again at every start.
- **Test connection.** Every connector can run one cheap, read-only call that proves its settings work (`POST /api/connectors/{name}/test`). Telegram checks the bot and its team chats, Slack and Mattermost the bot and channel, Discord the bot, its intent and its permissions in every channel, FreeScout and Chatwoot the key and mailboxes or inboxes, Crisp the website, GitHub that the token can open issues, email IMAP and SMTP sign-in, and feeds and watched pages that they answer. Inbound-only webhooks say where to point the sender. Incoming chat webhooks can only be checked by posting, so that needs `{"send": true}`.
- **The Health page** (Settings → Health, `GET /api/health/details`, for Admins and Leads; Viewers see it) shows `athena doctor`'s checks, model access, every connector's last poll and last test, MCP servers, feature flags, and whether `public_url` reaches Athena from outside.

