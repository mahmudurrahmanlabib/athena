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

Reviewers already in athena.yaml are copied in at startup. They keep their id, level, chat ids and API token, so approvals, the audit log and the Agent WebUI dashboard bridge keep working. A reviewer at L5 becomes an Admin, L4 a Lead, and the rest Support engineers. From then on the database is the source of truth: editing a reviewer in athena.yaml no longer changes their account.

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

| Role | Approves | Notes |
| --- | --- | --- |
| Admin | up to L5 | Settings → People and Access, everything else |
| Operator | never | the install, connectors, Health, backups |
| Lead | up to L4 | |
| Support engineer | up to L3 | |
| Engineer | never | |
| Viewer | never | read-only |

An account's own level can be lower than its role allows, never higher.

## Teams and per-product access

With `features: {accounts: true, team_scope: true}`, **access is per person** (PRD R18). Projects are products.

- An Admin gives each person projects in **Settings → People**, and may narrow them to some inboxes of those projects (none picked means every inbox). **Teams** (Settings → Teams) are a shortcut for giving many people the same projects; a person works the union of their own and their teams' projects.
- People see the cases, customers, knowledge, metrics and approvals of their projects. Admins see everything.
- Without `team_scope` these assignments are still recorded (and used for project switchers and people's mornings), but everyone sees every project's cases.
- Cases with no product yet are visible to every Lead, Support engineer and Viewer, so someone triages them. To keep them for Admins only, turn off `unassigned_cases_visible` in Settings → Access.
- **Engineers** see only the cases assigned to them or whose engineering issue they own (their account id or GitHub login). **Operators** see no cases. **Viewers** see their teams' work but can't change it.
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

Every other `/api/*` route accepts the session cookie, a Bearer session token, or HTTP Basic with a copied reviewer's id and yaml token. A cookie-signed request from another site is refused.

## From the shell

```
athena users list
athena users add sam@example.com --role support_engineer
athena users reset-password sam@example.com
athena users enable sam
```

## Connector secrets kept in Athena

With `features: {connector_store: true}` (and `accounts`), Admins and Operators can add connectors through `/api/connectors` instead of athena.yaml. The setup wizard and **Test connection** build on this.

- **What counts as a secret:** tokens, passwords, keys, webhook secrets, and an MCP server's `env` and `headers`. They are encrypted with `ATHENA_SECRET_KEY` and stored apart from the other settings.
- **Never shown in full:** the API and Settings → Connectors show `••••last4`. To keep a secret when you update a connector, send that masked value back, or leave the key out. `remove` drops a setting.
- **Read-only yaml connectors:** connectors from athena.yaml are listed as managed in athena.yaml and can't be changed through the API. A connector added here can't take one of their names.
- **No restart needed:** changes apply at once in `athena serve`. Other processes such as `athena acp` pick them up when they restart.
- **Redacted everywhere:** Athena replaces every connector secret it knows (from here or from athena.yaml) in tool output, model input and log lines.
- **Rotating the key:** put a new key first in `ATHENA_SECRET_KEY` and keep the old one after a comma, then run `athena secret-key --rotate`. Once it reports success, drop the old key.

## First-run setup, Test connection and Health

With `features: {accounts: true, setup_ui: true}` (and `connector_store` for adding channels from the UI):

- **The setup wizard** starts at `/setup` (a welcome page) and has six steps, each its own page: your account (`/setup/account`: the first Admin, two-factor sign-in, allowed email domains) → Connect AI (`/setup/brain`: which personal AI people may connect, the team's AI or supervisor only, a test call, and the background mode when `background_work` is on) → workspace and people (`/setup/workspace`: organization, sign-off, time zone, whether L2 work and acknowledgments run by policy, invites, and a nudge to add a second Admin) → connections (`/setup/connections`) → tools and MCP (`/setup/tools`, and `/setup/tools/claude` for bringing your own Claude) → first product (`/setup/product`). Every step after the first can be skipped and revisited, and the console shows Admins a banner until all of them are done or skipped. `GET /api/setup` lists the six steps with their state. `/setup/install` explains the three ways to run Athena, with the commands for the choices you make.
- **The first Admin.** Until an Admin who can sign in exists, `/setup` asks for a one-time setup token. Athena prints the link with the token in its log at startup, and `athena setup-token` prints a fresh one. The token works once.
- **What athena.yaml sets stays there.** The wizard's model, organization, time zone and approval steps only fill in what athena.yaml leaves out. The model's API key is encrypted with the server key, and both apply right away and again at every start.
- **Test connection.** Every connector can run one cheap, read-only call that proves its settings work (`POST /api/connectors/{name}/test`). Telegram checks the bot and its team chats, Slack and Mattermost the bot and channel, FreeScout and Chatwoot the key and mailboxes or inboxes, Crisp the website, GitHub that the token can open issues, email IMAP and SMTP sign-in, and feeds and watched pages that they answer. Inbound-only webhooks say where to point the sender. Incoming chat webhooks can only be checked by posting, so that needs `{"send": true}`.
- **The Health page** (Settings → Health, `GET /api/health/details`, for Admins and Operators) shows `athena doctor`'s checks, model access, every connector's last poll and last test, MCP servers, feature flags, and whether `public_url` reaches Athena from outside.

