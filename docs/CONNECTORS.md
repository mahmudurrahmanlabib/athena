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
| `github` | release polling, webhooks (`release`, `issues`, `pull_request` merges with "fixes #n") | issues | `token`, `repo`, `release_repos`, `webhook_secret`, `labels` |
| `monitoring` | webhook: Uptime Kuma, Alertmanager, generic JSON | — | `token` (Bearer) |
| `webwatch` | page fetch → normalized text → diff | — | `pages: [{url, label, region_regex, ignore_regex, min_changed_chars}]` |
| `feeds` | RSS/Atom (WordPress.org, Reddit search, GitHub Discussions, advisories) | — | `feeds: [{url, platform, kind, keywords, reply_connector}]` |
| `elevenlabs` | HMAC-verified post-call transcripts | — | `webhook_secret`, `tool_secret`, `reply_connector` |
| `chat_webhook` | — | Slack/Mattermost/Discord/Google Chat notices | `url`, `style` |
| `manual` | community-manager submissions | a "to post" queue for a human | `token` |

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

### FlyWP

[plugins/flywp](../plugins/flywp/README.md) ships an MCP server for the FlyWP API (standard-library Python, no install step). Run it once with `FLYWP_READ_ONLY=1` at level 1 for diagnostics, and again with an `allow` list at level 4 or 5 for changes. The plugin README has the full `mcp_servers` block.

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
