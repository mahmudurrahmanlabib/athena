# weDevs pilot

weDevs is Athena's first deployment (PRD "First deployment"). Everything here is configuration of the general product, in [`wedevs.example.yaml`](wedevs.example.yaml).

| Area | Setup |
|---|---|
| Hosting | Docker on the FlyWP server, UI at https://athena.flywp.dev ([deploy/agentwebui](agentwebui/)) |
| Automation | The existing n8n at support-automation.flywp.dev, connected through `POST /api/events` |
| Team chat | The weDevs Slack app "Athena" (owl logo), piloted in `#wedevs-nightowl`, plus the Telegram group for alerts |
| Customer channels | FreeScout through freescout-mcp, and Crisp |
| Products | The three SaaS products: FlyWP, FlyCommerce and Klasio (including Klasio's AppSumo listing). See [Products](#products) |
| Autonomy | Read and draft freely. Humans approve every customer-facing message, including acknowledgments |

**Gate:** two weeks in `#wedevs-nightowl` with 0 unapproved sends and at least 60% of drafts approved without edits.

## Steps

1. Copy `deploy/wedevs.example.yaml` to `athena.yaml` on the server.
2. Create the Slack app from [`slack-app-manifest.yaml`](slack-app-manifest.yaml), with `athena.flywp.dev` as the host, and invite it to `#wedevs-nightowl`.
3. Fill `.env` with the variables below. No value belongs in `athena.yaml`.
4. Run `docker compose up -d`, then `athena doctor` in the container. It should list `slack`, `telegram`, `helpdesk`, `crisp`, `appsumo`, `appsumo-listing` and `monitoring`, and the features that are on.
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
| `FLYWP_SUPPORT_CHANNEL`, `FLYCOMMERCE_SUPPORT_CHANNEL`, `KLASIO_SUPPORT_CHANNEL`, `WEDEVS_URGENT_CHANNEL` | each product's Slack channel, and sev1's (all default to `#wedevs-nightowl`) |
| `FLYWP_ALERT_CHANNEL`, `FLYCOMMERCE_ALERT_CHANNEL`, `KLASIO_ALERT_CHANNEL` | where a page's `@channel` goes, per product (once the pager is on) |
| `PAGERDUTY_ROUTING_KEY`, `TWILIO_*`, `PHONE_*` | the pager's backends (optional; see `docs/CONNECTORS.md#pager`) |
| `CRISP_HUGO_OPERATOR_ID` | the operator id Hugo writes as in Crisp (Hugo first) |

## Products

FlyWP, FlyCommerce and Klasio. What `athena.yaml` holds per product: its Slack channel (`routes`), its alert channel
and on-call ladder (`pager.products`, once #99 is deployed), Hugo mode on Crisp (#111), and Klasio's AppSumo listing.
The rest lives in the database and is set up once per product on the server:

1. **Inboxes.** In **Settings → Projects**, attach each FreeScout mailbox and the Crisp inbox to its product, so new
   cases are tagged with it (and routed to its channel).
2. **Knowledge sources.** For each of `flywp`, `flycommerce`, `klasio`:
   ```
   athena product add-source <slug> --kind docs --url <the product's docs>
   athena product add-source <slug> --kind status --url <its status page>
   athena product add-source <slug> --kind changelog --url <its changelog>
   athena product add-source <slug> --kind internal_kb --url <its folder in the internal KB repo>
   ```
   Then `athena product onboard <slug>`: it syncs the sources, extracts knowledge, writes the brief and proposes tone
   and signature. A person approves the brief, tone and signature on the product's page.
3. **Readiness.** `athena readiness --product <slug>` (task T, #113) must be green for each product: Jev reachable,
   models routed, alone mode set, a pager test sent, n8n workflows reachable, verified knowledge, metrics up.

The products' real channel names, docs, status and changelog URLs, mailbox ids and on-call people are the owner's to
fill in: nothing here guesses them.

### Rollout

In this order, each after its PR is merged and deployed (restart, then `/healthz`):

1. `features.jev: true` with `OPENROUTER_API_KEY` (#94), then `jev_triage: shadow` (#100) for the first days; read
   the `jev.shadow` audit rows, then `jev_triage: on`.
2. `features.pager: true` with the `pager:` block (#99); send one test page per product.
3. Hugo first on Crisp (#111) once the two extra web hooks are added.
4. `features.eval_cases: true` (#109).
5. `features.off_hours: true` with `off_hours: {holding_reply: false}` (#98, #103, #104) for one night: check who counts
   as on shift per product, what was queued, and the `athena:auto` entries in the audit log.
6. `off_hours.holding_reply: true` (#102), once Jev is on. FreeScout through `freescout_mcp` only saves drafts
   unless `send_replies` is on, so its customers get no holding reply; the FreeScout API connector and Crisp do.

## AppSumo, through n8n

The native connector (`appsumo-listing`, `features.marketplace`) now reads Klasio's listing itself; remove the n8n HTTP node below once it runs, or each question arrives twice. Before that, the existing n8n workflow, which polls Klasio's AppSumo listing every 15 minutes, also posts each new question or review to Athena. Add an **HTTP Request** node after the one that finds new items:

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
