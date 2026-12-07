# Connectors

Every connector implements a small contract (`src/athena/connectors/base.py`):

| Method | Purpose |
|---|---|
| `poll()` | pull new items → `InboundEvent`s (capability `intake`) |
| `handle_webhook(body, headers)` | verify and parse pushes at `POST /webhooks/<name>` (capability `webhook`) |
| `deliver(delivery)` | send an *approved* draft (capability `deliver`) |
| `notify(text, draft=)` | alert the team; may carry approve/reject buttons (capability `notify`) |
| `tools()` | extra tools Athena can call, each with an autonomy level |

The intake dedupes every event by `source + idempotency_key`, so redelivered webhooks and overlapping polls are harmless.

## Built-in

| type | In | Out | Settings |
|---|---|---|---|
| `freescout` | poll + webhook (API & Webhooks module) | thread replies | `url`, `api_key`, `user_id`, `mailbox_id`, `webhook_secret` (header `X-Athena-Secret`) |
| `freescout_mcp` | poll via [freescout-mcp](https://github.com/ma-04/freescout-mcp) | reply drafts | `command`/`args`/`env` or `url`/`headers`, `mailbox_id`, `folders` |
| `crisp` | webhook `message:send`, plus a catch-up poll with `crisp_history` | operator messages | `website_id`, `identifier`, `key`, `webhook_secret`, `poll_seconds` (300), `catchup_hours` (24) |
| `chatwoot` | webhook `message_created` (signed) | agent messages on the conversation's channel | `url`, `account_id`, `api_token`, `webhook_secret`, `inbox_ids` |
| `email` | IMAP UNSEEN | SMTP, threaded via `In-Reply-To` | `imap_host`, `smtp_host`, `username`, `password`, `from_address` |
| `telegram` | callback buttons (approvals), optional customer chat | team alerts, chat replies | `bot_token`, `team_chat_ids`, `customer_intake` |
| `mattermost` | WebSocket (mentions, DMs), buttons and dialogs, `/athena` (tokens) | case threads, approval cards, answers | `url`, `bot_token`, `channel`, `alert_channel`, `action_token`, `command_token`; needs `features: {mattermost_bot: true}` |
| `slack` | Events API, buttons, `/athena` (signed) | case threads, approval cards, answers | `bot_token`, `signing_secret`, `channel`, `alert_channel`, `ask_limit_per_hour`; needs `features: {slack_bot: true}` |
| `github` | release polling, webhooks (`release`, `issues`, `pull_request` merges with "fixes #n") | issues, issue comments | `token` or `app_id` + `installation_id` + `private_key`, `repo`, `release_repos`, `webhook_secret`, `labels`, `oauth_client_id` |
| `monitoring` | webhook: Uptime Kuma, Alertmanager, generic JSON | — | `token` (Bearer) |
| `webwatch` | page fetch → normalized text → diff | — | `pages: [{url, label, region_regex, ignore_regex, min_changed_chars}]` |
| `feeds` | RSS/Atom (WordPress.org, Reddit search, GitHub Discussions, advisories) | — | `feeds: [{url, platform, kind, keywords, reply_connector}]` |
| `elevenlabs` | HMAC-verified post-call transcripts | — | `webhook_secret`, `tool_secret`, `reply_connector` |
| `chat_webhook` | — | Slack/Mattermost/Discord/Google Chat notices | `url`, `style` |
| `manual` | community-manager submissions | a "to post" queue for a human | `token` |
| `marketplace` | listing pages (AppSumo): questions, replies, reviews | the "to post" queue, plus a team card | `listings: [{site, url, product, pages, reviews}]`, `poll_seconds` (900), `delay_seconds` (2), `user_agent` |

### GitHub issues filed by a person

With `features: {github_drafts: true}`, Athena drafts engineering issues and a person files them (PRD R12).

- **`draft_issue`** (L1, only drafts) writes a structured report with these sections:
  - impact
  - affected versions
  - the number of linked customer cases
  - environment
  - steps to reproduce
  - expected vs actual
  - logs
  - possible duplicates (found by a search)
  - links to the support cases

  It also suggests labels and an assignee. Secrets and customer details (names, emails, phone numbers, IP addresses) are scrubbed before anything reaches the tracker.
- **The repo** is the product's `github_repo` source, else the connector's `repo`.
- **Approval** needs the product's `issue_level` (in its settings; default 3). Set it to 2 to file automatically.
- **The card offers four choices:**
  - **File as me** files it under the reviewer's linked GitHub account.
  - **File as Athena** uses the GitHub App or the connector's token.
  - **Edit** saves a new revision.
  - **Link existing** attaches the case to an issue that's already there, and drafts a "+N customers affected" comment on it.

  Who files it is part of the draft, so the approval covers that choice. Choosing **File as me** without a linked account files it as Athena, and the team is told why.
- **`draft_issue_comment`** (L1, then approval) posts "+N customers affected" with the case links on an existing issue.
- **Linking your account** happens at `/github`, or through `GET`/`POST`/`DELETE /api/me/github`. Either paste a fine-grained token (Issues: read and write), or use **Sign in with GitHub**, the device flow, which needs `oauth_client_id`. Athena checks the token with GitHub and stores it encrypted with the server key (`ATHENA_SECRET_KEY`, through Phase 3's `athena.secretbox`).
- **GitHub App auth.** Set `app_id`, `installation_id` and `private_key` instead of `token`. Athena signs a short-lived JWT and caches the installation token.

### Marketplaces (AppSumo)

`type: marketplace` (feature `marketplace`) watches marketplace listings, with one adapter per site. AppSumo is the first. AppSumo has no partner API for questions and answers, so the adapter reads the `__NEXT_DATA__` JSON on the listing's public questions and reviews pages. robots.txt allows those pages, and it identifies itself as `Athena-Support`.

```yaml
features: {marketplace: true}
connectors:
  - type: marketplace
    name: appsumo
    listings:
      - {site: appsumo, url: "https://appsumo.com/products/klasio/", product: Klasio, pages: 2}
    poll_seconds: 900
```

- **Questions** become customer cases, threaded by question. A **customer's reply** joins its question's case.
- **Your team's replies** (AppSumo "partner" answers) are added to the case as outbound messages. They don't wake Athena.
- **Reviews** become cases with their rating. Reviews under five stars are flagged: 1–2 stars are sev2, 3–4 stars sev3.
- **Review counts without readable text.** If the page shows more reviews at some rating than it lets Athena read, a case still opens for that rating, linking to the reviews page.
- **The first poll is a baseline.** Nothing already on the page becomes a case.
- **No automatic acknowledgment.** A public thread gets a real answer.
- **Unreadable pages fail loudly.** If a listing can't be read (the layout changed, or the site answered 403, 429 or 5xx), the connector raises a `monitor.alert`, which opens an incident and tells the team. When the listing reads again, the incident moves to recovering.

AppSumo has no reply API, so approved answers go to the **to-post queue**. The team gets a card with the exact text and the link to post it on. The console's **To post** page (`GET /api/to-post`) lists what's waiting. Click **Mark posted** (`POST /api/to-post/{id}/posted`) after pasting it. Athena also marks it posted on its own once your team's reply shows up on the page.

#### Switching off the n8n workflow

Until this connector shipped, the n8n workflow "Klasio AppSumo - Q&A alerts (Slack + Telegram)" polled the same pages every 15 minutes. Run them side by side for a day, then switch n8n off:

1. Turn the connector on (above) and run `athena tick` once. The first poll only records a baseline.
2. Compare a day of alerts: every question and customer reply should appear both in n8n's Slack and Telegram alerts and as an Athena case.
3. In n8n, open the workflow and toggle it **inactive**, or unpublish it. Keep it rather than deleting it, so you can switch back.
4. If anything still posts AppSumo items to `POST /api/events` with `source: appsumo`, remove that too, or it will duplicate cases.

### FreeScout without the API module

`freescout_mcp` reaches FreeScout through [freescout-mcp](https://github.com/ma-04/freescout-mcp), which works the inbox as a support agent, using a browser session cookie or that agent's username and password. Use it when the agent's account can't use the API & Webhooks module. See `example_config.yaml` for both the stdio and the HTTP setup.

- **Intake** polls `list_conversations` for each folder in `folders` (default `unassigned`, `mine`, `assigned`) and opens only the active conversations whose thread count changed since the last poll. Each one opened is a page load on FreeScout, so keep `poll_seconds` at 120 or more on busy inboxes. There is no webhook.
- **Delivery** never reaches the customer directly. freescout-mcp has no send tool, so every approved reply, follow-up, and auto-acknowledgment is saved with `save_draft`, and that agent sends it from FreeScout. Athena counts a reply as sent once the draft is saved. Set `policy.auto_acknowledge: false` if ack drafts are noise.
- **Tools** match the `freescout` connector: `<name>_get_conversation`. To give Athena freescout-mcp's other tools (search, notes, tags, close), also list the server under `mcp_servers` with a level per tool group.

### Crisp

In Crisp, create a plugin token (**Marketplace → Plugins → your plugin → Tokens**) for `identifier` and `key`. Then add a web hook for `message:send` pointing at `https://athena.example.com/webhooks/<name>`, and put its secret in `webhook_secret`.

- **Intake** takes visitors' text messages. Operator replies, notes and files are ignored.
- **Delivery** posts an operator message to the conversation.

With `features: {crisp_history: true}`:

- **Catch-up.** Every `poll_seconds` (default 300), Athena lists the conversations with visitor messages no operator has read. It ingests any visitor message from the last `catchup_hours` (default 24) that the webhook missed. The webhook and the poll use the same key, `<session>:<fingerprint>`, so a message is never taken twice.
- **Tools:**
  - `<name>_get_conversation` (L0): a conversation's recent messages, including private notes. Visitor messages are marked untrusted.
  - `<name>_add_note` (L1): a private note only operators see.

Athena reaches Crisp through its REST API (`CrispRest` in `connectors/crisp.py`). To use an MCP server instead, replace that class with one offering the same three calls: unread conversations, messages, and send.

### Chatwoot

In Chatwoot, go to **Settings → Integrations → Webhooks** and add `https://athena.example.com/webhooks/<name>` with the **Message created** event. Copy the webhook's secret into `webhook_secret`. Athena checks `X-Chatwoot-Signature` and refuses requests more than 5 minutes old. Chatwoot versions that don't sign webhooks need `webhook_secret` left empty, and the endpoint is then unauthenticated.

- **Intake** takes incoming customer messages only. Agent replies, private notes, and Athena's own messages are ignored. Set `inbox_ids` to limit it to some inboxes.
- **Delivery** posts an outgoing message to the conversation, so Chatwoot sends it on the conversation's own channel (web widget, email, WhatsApp, and so on). It is posted as the owner of `api_token`. Use an agent bot's token to have replies show as the bot.
- **Tools:** `<name>_get_conversation` reads the conversation's recent messages, including private notes.

### Slack bot

The team's own Slack app, under the team's chosen name and avatar. It needs `features: {slack_bot: true}`. The `chat_webhook` connector stays available as simple mode: one-way notices through an incoming webhook.

**Setup**

1. At [api.slack.com/apps](https://api.slack.com/apps), choose **Create New App → From an app manifest** and paste [`deploy/slack-app-manifest.yaml`](../deploy/slack-app-manifest.yaml). Replace `athena.example.com` with your Athena's public host.
2. Install it to the workspace. Put the **Bot User OAuth Token** (`xoxb-…`) in `SLACK_BOT_TOKEN` and **Basic Information → Signing Secret** in `SLACK_SIGNING_SECRET`.
3. Invite the bot to the team channel (`/invite @Athena`) and set `channel` to that channel's id (or `#name`). Set `alert_channel` to send notices that aren't about a case somewhere else.
4. Map reviewers to Slack users with `slack_user_id: U012AB3CD` in athena.yaml, or with `email`, which is matched against the Slack profile. The id is safer. Unmapped people can ask Athena questions but can't approve or use `/athena`.
5. Check it with `athena doctor`.

The connector's name is the URL path: a connector named `slack` listens at `/webhooks/slack`.

**What it does**

- **A thread per case.** The first notice about a case posts a parent message (case id, severity, product, title, console link) in the channel. Approval requests, SLA and stall alerts, delivery failures and Athena's own notes for that case then go in its thread. The thread is stored in `case.meta["slack"]`.
- **Approval cards** show the headline, case, reviewer note and the draft (truncated), with **Approve**, **Reject** and **Edit in console**.
  - A button is only a request. The dispatcher checks the reviewer, their level, the revision and the content hash, as it does for the console.
  - **Reject** asks for a reason, and Athena reworks the draft from it.
  - After a decision, the card shows who decided and what happened. Errors such as a stale revision, a level that's too low, or a second click come back as a message only the clicker sees.
  - Clicks from unmapped people are refused and audited (`approval.unmapped_user`).
- **@Athena and DMs.** Athena answers in the thread, with the thread's earlier messages as context. In a case thread it works on that case. There are no permission prompts in chat: an L3+ tool call becomes a draft that waits for approval. Each person may ask `ask_limit_per_hour` times an hour (default 20).
- **`/athena inbox | approvals | case <id> | briefing | help`** answers only the person who asked, acting as their mapped reviewer. Approving is done with the buttons.
- **"Hello Athena" DMs** (with `features.hello_athena`). Opt-in shift briefings with quests, nudges and handoff notes. See [FEATURES.md](FEATURES.md#ways-to-work-with-athena). Proactive DMs only go to people who said "Hello Athena", and only during their hours.
- **Privacy.** Channel posts hide emails, phone numbers, keys and card numbers, and the console shows the full draft. Customer text is escaped, so it can't mention `@channel` or inject links.
- **Security.** Every request must carry a valid `X-Slack-Signature`, and requests more than 5 minutes old are refused. Slack's retries are ignored because the first delivery was answered at once, and repeated events are dropped. Slow work runs in the background, because Slack gives up after 3 seconds.

### Mattermost bot

The same as the Slack bot (threads, approval cards, @Athena and DMs, `/athena`, "Hello Athena"), on a Mattermost bot account. It needs `features: {mattermost_bot: true}`. The `chat_webhook` connector stays available as simple mode.

**Setup**

1. Enable bot accounts (**System Console → Integrations → Bot Accounts**). Create a bot called `athena` with the owl as its picture, and copy its access token into `MATTERMOST_BOT_TOKEN`. Add the bot to your team and to the support channel.
2. Allow Athena's host as an integration target: **System Console → Developer → Allowed Untrusted Internal Connections**, if Athena is on a private network.
3. Create a slash command (**Integrations → Slash Commands**):
   - trigger `athena`, method POST
   - request URL `https://athena.example.com/webhooks/<name>`
   - copy its token into `MATTERMOST_COMMAND_TOKEN`
4. Set `action_token` to a long random secret (`openssl rand -hex 24`). Athena puts it in every button and dialog it sends and refuses any call that doesn't return it.
5. Set `channel` to the support channel's **id** (Channel → View Info), and `url` to your Mattermost address. Buttons call back to `web.public_url`, so Mattermost must be able to reach it.
6. Map reviewers with `mattermost_user_id` (or `email`, if Mattermost shows the bot email addresses).

**How it differs from Slack**

- Mentions and DMs arrive over the WebSocket API, which also covers DMs, where outgoing webhooks don't fire. It reconnects with backoff. Set `websocket: false` to turn it off, for example on a second Athena that only posts.
- Buttons are interactive message actions, and the console link is in the card text, because Mattermost buttons can't open links.
- Customer text can't `@mention` anyone or inject Markdown links.

### Routing team notices

With `features: {chat_routing: true}`, the `slack`, `mattermost`, `telegram` and `chat_webhook` connectors take `routes:`, which send a product, severity, case kind or notice kind to its own place:

```yaml
  - type: slack
    name: slack
    channel: "#support"                       # the default
    routes:
      - {product: klasio, channel: "#klasio-support"}
      - {severity: [sev1, sev2], channel: "#support-urgent"}
      - {kind: community, channel: "#community"}
      - {notice: briefing, channel: "#support-leads"}
  - type: telegram
    team_chat_ids: [-1001]
    routes: [{severity: sev1, chat_id: -1002}]
  - type: chat_webhook
    url: ${SLACK_WEBHOOK_URL}
    routes: [{product: dokan, url: "${DOKAN_WEBHOOK_URL}"}]
```

- **Conditions:**
  - `product` matches the case's product record (the products table, filled from `products:`) or its product name.
  - `severity` matches `sev1`–`sev4`.
  - `kind` is the case kind: `customer`, `community`, `web_change`, `release` or `internal`.
  - `notice` is the notice kind (`dispatch.NOTICE_KINDS`, such as `approval`, `sla_risk` or `briefing`).
  - A value can be a list.
- **Matching.** Every condition in a route must match, and the first route that matches wins. A notice that matches no route goes to the connector's default: `channel` (or `alert_channel` for notices without a case), all of `team_chat_ids`, or `url`.
- **Targets.** Each route names its target with the connector's own setting: `channel`, `chat_id` or `url`. A route without one, without a condition, or with an unknown key stops Athena at start.
- **Moving threads.** A case keeps its Slack thread while its route stays the same. If the route changes, for example when triage sets the product, the next notice opens a thread in the new channel.

### Uptime Kuma

Add a **Webhook** notification. Set the URL to `https://athena.example.com/webhooks/monitoring`, the body to "Preset – application/json", and add the header `Authorization: Bearer <token>`.

### Alertmanager

```yaml
receivers:
  - name: athena
    webhook_configs:
      - url: https://athena.example.com/webhooks/monitoring
        http_config: { authorization: { credentials: <token> } }
```

### ElevenLabs

- **Post-call webhook:** `https://athena.example.com/webhooks/voice`, with the HMAC secret set to `webhook_secret`.
- **Server tools:** point each tool at `https://athena.example.com/voice/tools/<tool>` with the header `x-athena-voice-secret`. Available tools:
  - `find_customer_case`
  - `get_case_status`
  - `search_product_knowledge`
  - `create_support_case`
  - `append_case_note`
  - `get_known_incidents`
  - `request_callback`
  - `request_human_transfer`
- Case lookups require the caller's email to match the case.
- The agent's first message must disclose that it is an AI assistant.

### Facebook

Meta discontinued the Groups API in April 2024. Athena never scrapes. Community managers submit group posts to the `manual` connector:

```bash
curl -X POST https://athena.example.com/webhooks/community-intake \
  -H "Authorization: Bearer $ATHENA_INTAKE_TOKEN" -H 'content-type: application/json' \
  -d '{"platform":"facebook-group","author":"…","title":"…","body":"…","url":"…"}'
```

Approved replies go to a "to post" queue for a person to publish. For Facebook *Pages*, use an MCP server or a custom connector built on the Graph API.

## Managed inbound webhook endpoints

Behind `features: {inbound_webhooks: true}`. Any tool that can send an HTTP request can open cases in one inbox, without a code change. Each endpoint has its own URL and revocable secret and is bound to **one inbox**: a connector instance, optionally narrowed to a product (and so a team). What it receives becomes a customer message on that connector, so the case lands in the same scope as that inbox's other cases. A case made by an endpoint bound to Klasio is invisible to someone whose teams don't include Klasio, and a case from a personal inbox is visible only to its owner and their team. The existing `POST /webhooks/<connector>` routes are unchanged.

An endpoint creates cases and messages and nothing else. It never sends: not a reply, and not the templated acknowledgment that other intake paths send, because the sender chooses the conversation. Replies stay behind approval as usual. Inbound text is marked untrusted to the model and its secrets are redacted.

**Create one** (Admins and Operators; Settings → Webhooks lists them, and the API does the rest):

```
POST /api/webhook-endpoints
{"name": "klasio-chat", "connector": "crisp", "preset": "crisp", "product_id": "prd_klasio"}
→ {"id": "whe_…", "url": "https://athena.example.com/webhooks/in/whe_…", "secret": "whk_…", "signature": "crisp", …}
```

The secret is returned **once**, here and from `POST /api/webhook-endpoints/{id}/rotate-secret`. Afterwards it is masked (`••••ab12`), stored encrypted with `ATHENA_SECRET_KEY` (and re-encrypted by `athena secret-key --rotate`), and replaced in logs, tool output and model input.

| API | |
|---|---|
| `GET /api/webhook-endpoints`, `GET /{id}` | list and read (secret masked) |
| `PATCH /{id}` | change settings; `{"enabled": false}` switches it off at once. The secret changes only by rotating |
| `POST /{id}/rotate-secret` | a new secret; the old one gets 401 immediately |
| `DELETE /{id}` | remove it and its delivery log |
| `POST /{id}/test`, `POST /preview` | **test delivery**: `{"payload": {...}}` shows the event it would become and any mapping errors, and creates nothing |
| `GET /{id}/deliveries` | the last 100 authenticated deliveries: status, outcome, whether it was a duplicate, case. Never a body or a secret |

An endpoint on someone else's personal inbox is "not found" to everyone else, and a `team_id` (with `features.team_scope`) shares the endpoint with that team only.

**Authenticate** with one of:

- the secret: `Authorization: Bearer <secret>`, `X-Athena-Secret: <secret>`, or `?token=<secret>` (for senders that can't set headers, though URLs end up in proxy logs), or
- a signature, when the sender signs requests (`signature` on the endpoint). The HMAC-SHA256 key is the same secret. Schemes: `crisp` (`X-Crisp-Signature` over `[timestamp;body]`), `chatwoot` (`X-Chatwoot-Signature` over `timestamp.body`), `github` (`X-Hub-Signature-256` over the body), and `hmac_sha256` (`X-Athena-Signature` over `X-Athena-Timestamp.body`, or over the body alone with `tolerance_seconds: 0`). A signed endpoint refuses the bare secret. A plain-secret endpoint checks the secret before reading the body, and a signed one needs its signature header first.

Secrets are compared in constant time. Signed timestamps more than `tolerance_seconds` (default 300) from now are refused as replays, so a captured request can't be sent again later. Rotating or disabling applies on the next request.

| Status | Meaning |
|---|---|
| 200 | accepted, `duplicates: 1` for a redelivery, or `ignored` (an event the endpoint understood and chose not to turn into a case) |
| 400 | the body isn't JSON |
| 401 | bad or missing secret or signature, or a stale timestamp |
| 404 | unknown or disabled endpoint |
| 413 | body over `max_body_bytes` (default 256 KiB, at most 1 MiB), whether declared or streamed |
| 422 | the payload doesn't fit the mapping or preset (the message names the field that found nothing) |
| 429 | over `rate_limit_per_minute` (default 60) for the endpoint, or too many failed attempts from one client address (`Retry-After` is set) |

**Joining a conversation.** A delivery with a `thread_ref` joins the open case with that ref in the same inbox **and the same product** (an endpoint with no product joins only cases with no product), so two endpoints can never reach each other's product-bound cases. Endpoints on the same inbox and product share that scope, so give each sender its own `thread_ref` namespace, or its own inbox.

**Dedupe.** A delivery's key is the sender's own id (the mapped `idempotency_key`) or, without one, a hash of the body, namespaced by endpoint, so redelivering the same payload creates no second case or message. A key over 200 characters is hashed, not cut. A Crisp or Chatwoot payload with no message id falls back to the body hash. The `crisp` and `chatwoot` presets use the connector's own key, so a message the native webhook or the catch-up poll already took isn't taken again. That key is shared by every preset endpoint on the inbox, so use one `crisp` endpoint per Crisp inbox.

**Readings of the payload.**

- Presets: `crisp` (a visitor's `message:send`, read by the Crisp connector's own parser; other events, operator messages and another website's payloads are ignored or refused), `chatwoot` (a customer's `message_created`) and `message` (the common chat shapes: `text`, `conversation_id`, `user.email`, and so on, tried in order). `crisp` and `chatwoot` need a connector of that type.
- Field mapping, for anything else:

```json
{"body": "message.text", "thread_ref": ["conversation.id", "ticket_id"], "subject": "title",
 "customer": {"name": "user.name", "email": "user.email", "external_id": "user.id"},
 "idempotency_key": "message.id", "event_type": "kind", "accept_events": ["message.created"]}
```

Paths are dotted names with `[n]` indexes (`data.items[0].id`). A list is tried in order. Nothing is evaluated: no wildcards, filters or expressions. `body` is required. `thread_ref` joins a conversation (without one every delivery opens a case). `accept_events` filters on the sender's own event name. Fields not listed are never read: the payload can't choose the inbox, product, case, event type or approval level. Values are length-limited, `customer.email` must look like an address, and a `thread_ref` is limited to letters, digits and `_ . : @ + = -` because connectors put it in an API path (and they quote it there too).

### Walkthrough: Crisp

1. Have a `crisp` connector running (see [Crisp](#crisp)). In Settings → Connectors it is the inbox the endpoint will feed.
2. Create the endpoint: `POST /api/webhook-endpoints` with `{"name": "support-chat", "connector": "<crisp connector name>", "preset": "crisp"}`, adding `"product_id"` to pin its cases to a product. Keep the returned `url` and `secret`.
3. In Crisp (**Marketplace → Plugins → your plugin → Web hooks**), add a web hook for `message:send` at the `url` and paste the `secret` as the web hook's signing secret. Crisp signs each request, and Athena checks the signature and its timestamp.
4. Check it with `POST /api/webhook-endpoints/<id>/test` and a sample `message:send` payload, then send a message from the chat widget. The case appears in that inbox's scope, and `GET /api/webhook-endpoints/<id>/deliveries` shows `accepted`.
5. To retire it, `PATCH` `{"enabled": false}` or rotate the secret. Crisp's next call gets 404 or 401.

## MCP servers

```yaml
mcp_servers:
  - name: hosting
    command: npx
    args: ["-y", "@acme/hosting-mcp"]
    env: { HOSTING_API_TOKEN: "${HOSTING_API_TOKEN}" }
    level: 1                       # read-only diagnostics run freely
    allow: [site_status, php_error_log, backup_history]
  - name: hosting-actions
    url: https://mcp.acme.internal/actions
    headers: { Authorization: "Bearer ${HOSTING_MCP_TOKEN}" }
    level: 4                       # every call becomes an approval request
```

Tools appear to Athena as `mcp__<server>__<tool>`. Use the `level` field to say what a server's tools are allowed to do. Split read-only and mutating tools into two entries with different levels.

## Writing a connector

```python
from athena.connectors.base import Connector, Delivery, register
from athena.events import InboundEvent

@register
class Zendesk(Connector):
    type = "zendesk"
    capabilities = frozenset({"intake", "deliver"})

    async def poll(self) -> list[InboundEvent]:
        ...  # use self.http, self.cursor()/self.save_cursor() for incremental sync

    async def deliver(self, d: Delivery) -> str:
        ...  # post d.body to ticket d.thread_ref; return the provider's message id
```

Import the module in `connectors/__init__.py` (or anywhere before `Athena(...)` is constructed), then add `- type: zendesk` to `athena.yaml`.
