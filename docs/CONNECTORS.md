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
| `crisp` | webhook `message:send` | operator messages | `website_id`, `identifier`, `key`, `webhook_secret` |
| `chatwoot` | webhook `message_created` (signed) | agent messages on the conversation's channel | `url`, `account_id`, `api_token`, `webhook_secret`, `inbox_ids` |
| `email` | IMAP UNSEEN | SMTP, threaded via `In-Reply-To` | `imap_host`, `smtp_host`, `username`, `password`, `from_address` |
| `telegram` | callback buttons (approvals), optional customer chat | team alerts, chat replies | `bot_token`, `team_chat_ids`, `customer_intake` |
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

### Chatwoot

In Chatwoot, go to **Settings → Integrations → Webhooks** and add `https://athena.example.com/webhooks/<name>` with the **Message created** event. Copy the webhook's secret into `webhook_secret`. Athena checks `X-Chatwoot-Signature` and refuses requests more than 5 minutes old. Chatwoot versions that don't sign webhooks need `webhook_secret` left empty, and the endpoint is then unauthenticated.

- **Intake** takes incoming customer messages only. Agent replies, private notes, and Athena's own messages are ignored. Set `inbox_ids` to limit it to some inboxes.
- **Delivery** posts an outgoing message to the conversation, so Chatwoot sends it on the conversation's own channel (web widget, email, WhatsApp, and so on). It is posted as the owner of `api_token`. Use an agent bot's token to have replies show as the bot.
- **Tools:** `<name>_get_conversation` reads the conversation's recent messages, including private notes.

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
