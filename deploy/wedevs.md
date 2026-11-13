# weDevs pilot

weDevs is Athena's first deployment (PRD "First deployment"). Everything here is configuration of the general product, in [`wedevs.example.yaml`](wedevs.example.yaml).

| Area | Setup |
|---|---|
| Hosting | Docker on the FlyWP server, UI at https://athena.flywp.dev ([deploy/agentwebui](agentwebui/)) |
| Automation | The existing n8n at support-automation.flywp.dev, connected through `POST /api/events` |
| Team chat | The weDevs Slack app "Athena" (owl logo), piloted in `#wedevs-nightowl`, plus the Telegram group for alerts |
| Customer channels | FreeScout through freescout-mcp, and Crisp |
| Products | Klasio first (including its AppSumo listing). FlyWP, Dokan, WP User Frontend and WP ERP are placeholders until they're onboarded |
| Autonomy | Read and draft freely. Humans approve every customer-facing message, including acknowledgments |

**Gate:** two weeks in `#wedevs-nightowl` with 0 unapproved sends and at least 60% of drafts approved without edits.

## Steps

1. Copy `deploy/wedevs.example.yaml` to `athena.yaml` on the server.
2. Create the Slack app from [`slack-app-manifest.yaml`](slack-app-manifest.yaml), with `athena.flywp.dev` as the host, and invite it to `#wedevs-nightowl`.
3. Fill `.env` with the variables below. No value belongs in `athena.yaml`.
4. Run `docker compose up -d`, then `athena doctor` in the container. It should list `slack`, `telegram`, `helpdesk`, `crisp`, `appsumo` and `monitoring`, and the features that are on.
5. Each engineer DMs the bot **Hello Athena**. Anyone whose Slack id or email isn't in `athena.yaml` gets a code from `athena team invite <reviewer>`.

### `.env`

| Variable | What |
|---|---|
| `OPENROUTER_API_KEY` | the model (or switch `model.provider`) |
| `ATHENA_LEAD_TOKEN`, `ATHENA_ENGINEER1_TOKEN`, `ATHENA_ENGINEER2_TOKEN` | console and API passwords per reviewer |
| `WEDEVS_LEAD_SLACK_ID`, `WEDEVS_ENGINEER1_SLACK_ID`, … | Slack member ids (Profile → ⋯ → Copy member ID) |
| `WEDEVS_LEAD_EMAIL`, … | used to match people when no Slack id is set |
| `WEDEVS_LEAD_TELEGRAM_ID` | approves from Telegram buttons |
| `SLACK_BOT_TOKEN`, `SLACK_SIGNING_SECRET` | the Slack app |
| `TELEGRAM_BOT_TOKEN`, `WEDEVS_TELEGRAM_GROUP_ID` | the alert group |
| `FREESCOUT_MCP_URL`, `FREESCOUT_MCP_TOKEN`, `FREESCOUT_COOKIE` | freescout-mcp (or `FREESCOUT_URL` and `FREESCOUT_API_KEY` for the API connector) |
| `CRISP_WEBSITE_ID`, `CRISP_IDENTIFIER`, `CRISP_KEY`, `CRISP_WEBHOOK_SECRET` | Crisp |
| `ATHENA_INTAKE_TOKEN` | n8n's bearer token for `/api/events` |
| `ATHENA_MONITORING_TOKEN` | Uptime Kuma |

## AppSumo, through n8n

Until the native marketplace connector ships in Phase 2, the existing n8n workflow, which polls Klasio's AppSumo listing every 15 minutes, also posts each new question or review to Athena. Add an **HTTP Request** node after the one that finds new items:

- **Method** POST, **URL** `https://athena.flywp.dev/api/events`
- **Header** `Authorization: Bearer {{ $env.ATHENA_INTAKE_TOKEN }}` (an n8n credential, not a literal)
- **Body** (JSON):

```json
{
  "event_type": "case.message.received",
  "source": "appsumo",
  "idempotency_key": "question:{{ $json.id }}",
  "payload": {
    "thread_ref": "{{ $json.id }}",
    "subject": "AppSumo: {{ $json.title }}",
    "body": "{{ $json.body }}",
    "product": "klasio",
    "reply_to": "{{ $json.url }}",
    "customer": {"name": "{{ $json.author }}", "external_id": "appsumo:{{ $json.author_id }}"}
  }
}
```

- **`source: appsumo`** is the `manual` connector of that name. Approved answers go to its "to post" queue, because AppSumo has no reply API, and a person posts them on the listing.
- **`thread_ref`** is the question (or review) id, so follow-ups on the same question join its case.
- **`idempotency_key`** makes a re-run of the workflow harmless. Use `review:{{ $json.id }}` for reviews.
- **`product: klasio`** links the case to the Klasio product record, so routes and quests know where it belongs.

The workflow can keep posting to Slack and Telegram as it does today. Once Athena's threads are trusted, turn those posts off to avoid duplicates.
