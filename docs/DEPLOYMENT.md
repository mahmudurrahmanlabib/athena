# Deployment

## One-command install (fresh VPS)

```bash
git clone https://github.com/mahmudurrahmanlabib/athena.git && cd athena
./install.sh --domain athena.example.com --admin-email you@example.com
```

`install.sh`:

1. Checks Docker and the Compose plugin.
2. Writes `.env` with random secrets (`ATHENA_SECRET_KEY`, the intake and monitoring tokens, the PostgreSQL password, n8n's encryption key, the browser's secret) and `chmod 600`. Keep a copy of `ATHENA_SECRET_KEY`: without it, the secrets stored in the database can't be read.
3. Writes a minimal `athena.yaml`: accounts and the setup wizard on, Services and Watched pages on, `web.trusted_proxies` covering the compose network, and the Uptime Kuma webhook connector.
4. Runs `docker compose up -d --build`.
5. Waits for Athena, and creates the first Admin when you pass `--admin-email`. It prints the temporary password; sign in and choose your own.

It never overwrites an existing `.env` or `athena.yaml`, so running it again is safe.

Options:
- `--sqlite`: SQLite instead of PostgreSQL.
- `--with n8n,uptime-kuma,browser`: bundle the companions.
- `--build-webui`: build the chat app from `webui/` in this repository instead of pulling its image. `--webui-src PATH` builds it from another AgentWebUI checkout.
- `--no-start`: write the files only.
- `-y`: take the defaults without asking.

Then put a model key in `.env` and run `docker compose up -d`.

### Compose profiles

`docker compose up -d` without profiles starts Athena alone, which is how existing installs (including the AgentWebUI overlay in `deploy/agentwebui/`) keep running. `COMPOSE_PROFILES` in `.env` adds the rest:

| Profile | Adds | Instead, connect your own |
| --- | --- | --- |
| `core` | the chat app from `webui/` (`ghcr.io/mahmudurrahmanlabib/athena-webui`, `ATHENA_WEBUI_IMAGE`, or `docker compose build webui`) on `127.0.0.1:3000`. People sign in with Athena accounts (`AUTH_MODE=athena`). | — |
| `postgres` | PostgreSQL. Set `ATHENA_DATABASE_URL=postgresql+psycopg://athena:<POSTGRES_PASSWORD>@db:5432/athena` (install.sh does). Without it, Athena uses SQLite in `athena-data`. | `ATHENA_DATABASE_URL` pointing elsewhere |
| `https` | Caddy on ports 80 and 443 with automatic HTTPS for `ATHENA_DOMAIN`. It routes `/` to the chat app and `/webhooks/`, `/voice/tools/`, `/api/events` and `/healthz` to Athena (`deploy/Caddyfile`). | your own proxy, as in `deploy/agentwebui/nginx.conf` |
| `n8n` | n8n on `127.0.0.1:5678`. Set it to "Bundled" in Settings → Services. | Settings → Services → n8n → existing (URL and API key) |
| `uptime-kuma` | Uptime Kuma on `127.0.0.1:3001`. Point its webhook notification at `http://athena:8088/webhooks/monitoring` with `Authorization: Bearer <ATHENA_MONITORING_TOKEN>`. | Settings → Services → Uptime Kuma → existing |
| `freescout-mcp` | [freescout-mcp](https://github.com/ma-04/freescout-mcp) in HTTP mode, built from GitHub at commit `36f6c17`, for people's own FreeScout (below). Not published: only the compose network reaches `http://freescout-mcp:8787/mcp`. | your own freescout-mcp: its address and token in Settings → Connections → FreeScout |
| `browser` | A browser (Chromium) Athena uses to look at web pages and take screenshots (below). Not published: only Athena and the chat app reach `http://browser:8090`, with a secret. It may use up to 2 GB of memory. | the same service on another server: its address and secret in Settings → Services → Browser |

Athena's own console isn't published by any profile. Reach it on the server at `127.0.0.1:8088`.

### People's own FreeScout (the `freescout-mcp` profile)

New tickets come in through the Admin's `freescout` connector (the API & Webhooks module). Separately, each support
agent can connect their own FreeScout account, so Athena checks it sees their projects' mailboxes and works FreeScout as
them in their chats (docs/CONNECTORS.md). That goes through one shared freescout-mcp server:

1. In `.env`:

   ```sh
   COMPOSE_PROFILES=core,freescout-mcp          # add it to the profiles you already use
   FREESCOUT_URL=https://help.example.com       # your FreeScout (https; http only for localhost)
   FREESCOUT_MCP_TOKEN=$(openssl rand -hex 32)  # paste the value; at least 32 characters
   FREESCOUT_MCP_URL=http://freescout-mcp:8787/mcp
   ```

2. `docker compose up -d --build freescout-mcp`, then restart `athena` and `webui` so they read the two variables.
   The image is built from `https://github.com/ma-04/freescout-mcp.git` at commit
   `36f6c17fb16bd8808812cd0b75d055c316c3717f`; to move to a newer commit, change it in `docker-compose.yml` after
   reading what changed.
3. Settings → Connections → FreeScout → **People's own FreeScout access** shows the server (from the environment) and
   **Test** checks `/healthz` and that it accepts the token. Saving an address and token there overrides the
   environment, for a freescout-mcp you run elsewhere (on a Tailscale address, say).
4. Map each mailbox to its project on the same page (the API connector's "Which project each mailbox is for"). People
   then connect in Your accounts, or in their first-day setup.

Leave `FREESCOUT_REPLY_ENABLED` unset on this server: then it has no tool that emails a customer, and Athena never asks for
one on a person's behalf either way. Customer replies are approved in Athena and delivered by the API connector, as before.

If the team's inbox itself comes in through freescout-mcp (a `freescout_mcp` connector) and approved replies should be sent, not
saved as drafts, run a separate freescout-mcp for it with `FREESCOUT_REPLY_ENABLED=1` and `FREESCOUT_REPLY_MAILBOXES` (the
mailbox ids it may reply in), and set `send_replies: true` on the connector. See "Sending through freescout-mcp" in
[CONNECTORS.md](CONNECTORS.md).

### The browser (the `browser` profile)

Athena can open a web page the way a customer sees it, read it and keep a screenshot with the case
([CONNECTORS.md](CONNECTORS.md#browser)). Chromium runs in its own container, never inside Athena. A new install gets it
with `./install.sh --with browser`. On an install you already have:

1. In `.env`:

   ```sh
   COMPOSE_PROFILES=core,browser                  # add it to the profiles you already use
   BROWSER_SERVICE_TOKEN=$(openssl rand -hex 32)  # paste the value; at least 24 characters
   ```

2. In `athena.yaml`, or in Settings → Configuration:

   ```yaml
   features:
     companion_services: true
     browser_tools: true
   ```

3. `docker compose up -d --build`. The first build downloads Chromium and takes a few minutes. Athena and the chat app
   restart too, because they join the browser's network and read the secret.
4. Settings → Services → **Browser**: choose **Bundled**, list the sites Athena may open, save, and press
   **Test the browser**. The test starts Chromium and opens no site.
5. Optional: Settings → **Site logins** adds accounts Athena may sign in with ([CONNECTORS.md](CONNECTORS.md#site-logins)).

The container has no published port, a read-only disk, no Linux capabilities and none of Athena's other secrets. It
keeps nothing: screenshots go to Athena, under `data_dir`, so back that folder up with the database.

**If the test says the browser didn't start.** Chromium's own sandbox needs user namespaces. Some servers (Ubuntu 23.10
and later, hardened kernels) refuse them to containers. Look at `docker compose logs browser`, then either allow them on
the server (`sysctl kernel.apparmor_restrict_unprivileged_userns=0` on Ubuntu), or set `BROWSER_SANDBOX=0` in `.env` and
restart the browser. Without the sandbox, only the container stands between a hostile page and the server, so keep the
list of sites short if you do that.

**On another server.** Build `deploy/browser`, run it with `BROWSER_SERVICE_TOKEN` and the same limits as in
`docker-compose.yml`, and put HTTPS in front. In Settings → Services → Browser choose **Your own** and enter its address and
secret. Athena never sends the bundled browser's secret from `.env` to another address.

Images for amd64 and arm64 are built by `.github/workflows/images.yml` and pushed to GHCR on version tags (`v*`): `athena` from the `Dockerfile`, and `athena-webui` from `deploy/agentwebui/Dockerfile` with `webui/`.

## VPS with Docker Compose, by hand

```bash
git clone git@github.com:mahmudurrahmanlabib/athena.git && cd athena
cp .env.example .env                          # secrets
cp src/athena/example_config.yaml athena.yaml # connectors, reviewers, policy
docker compose up -d --build
docker compose logs -f athena
```

- Data lives in the `athena-data` volume (SQLite, WAL mode). For PostgreSQL, run `docker compose --profile postgres up -d` and set `database_url: postgresql+psycopg://athena:${POSTGRES_PASSWORD}@db:5432/athena`.
- The container listens on `127.0.0.1:8088`. Expose it through your reverse proxy:

```caddy
athena.example.com {
    reverse_proxy 127.0.0.1:8088
}
```

- Set `web.public_url` so Telegram and Slack approval links point at the console.
- Webhook endpoints: `/webhooks/<connector-name>`. Generic events: `POST /api/events` with `Authorization: Bearer $ATHENA_INTAKE_TOKEN`.
- Managed inbound webhooks (`features: {inbound_webhooks: true}`): each endpoint is `POST /webhooks/in/<id>`, with its own secret, so a sender can be revoked without touching the others. Set `web.public_url` so the URL shown for an endpoint is the one senders can reach, and keep this path public in the reverse proxy (it authenticates with the endpoint's secret or signature, not a session).
  - **The reverse proxy's access log must not keep the query string for `/webhooks/in/`.** Senders that can't set headers (Crisp's website hooks) put the secret in the URL as `?key=` or `?token=`. Athena strips it from its own logs, but it can't reach your proxy's. In Caddy, use the log `filter` encoder with `request>uri query { delete key  delete token }` (one action per line); in nginx, log `$uri` instead of `$request` for that location.
  - Per-endpoint rate limits and the failed-attempt throttle are counted in each worker process, so with several workers the real limit is up to that many times the setting.
  - The failed-attempt throttle is per client address and runs before the secret is checked. Set `web.trusted_proxies` to your proxy, or every sender will share its address and one sender's wrong secrets can lock out the others.
  - Setup, both ways to sign in, and Crisp and Chatwoot walkthroughs: [CONNECTORS.md](CONNECTORS.md#managed-inbound-webhook-endpoints). The migration (`1303_inbound_webhooks`) adds two tables and runs on its own at startup.
- Health check: `GET /healthz`. It answers 200 while Athena runs. `model_available` is false while the team's model
  can't run: it isn't set up, or its runs fail (a Claude Code or Codex sign-in that stopped working, no credits). Then
  `model_reason` says why in a few fixed words, never the provider's own error text, and `model_down_since` says since
  when. The next run that works clears both, and so does an hour with no
  failed run. When background drafts or claim checks run on each owner's own AI,
  `owner_ai` counts people by state (`ready`, `failing`, `not_connected`, `switched_off`, `over_cap`) without naming
  anyone. Settings → Health names them.
- A full example deployment, weDevs' pilot, is in [`deploy/wedevs.example.yaml`](../deploy/wedevs.example.yaml) with its guide [`deploy/wedevs.md`](../deploy/wedevs.md). The guide covers the Slack app, Telegram alerts, FreeScout, Crisp, and AppSumo questions arriving from n8n through `/api/events`.

### Model providers in Docker

API-key providers only need their variable in `.env` (`ANTHROPIC_API_KEY`, `OPENROUTER_API_KEY`, or `OPENAI_API_KEY`) and `model.provider` in `athena.yaml`. To reach Ollama on the Docker host, set `base_url: http://host.docker.internal:11434/v1`. On Linux, also add `extra_hosts: ["host.docker.internal:host-gateway"]` to the service and start Ollama with `OLLAMA_HOST=0.0.0.0`, since it listens only on loopback by default.

`claude-code` and `codex` need two things the default image doesn't have:

1. **The CLI.** Both ship on npm. Add this to the `Dockerfile` before `USER athena`, keeping only the one you use:

   ```dockerfile
   RUN apt-get update && apt-get install -y --no-install-recommends nodejs npm \
    && npm install -g @anthropic-ai/claude-code @openai/codex \
    && rm -rf /var/lib/apt/lists/*
   ```

2. **Its login state**, mounted writable into the container user's home, because the CLIs refresh their tokens:

   ```yaml
       volumes:
         - ./athena.yaml:/config/athena.yaml:ro
         - athena-data:/data
         - ~/.claude:/home/athena/.claude   # provider: claude-code
         - ~/.codex:/home/athena/.codex     # provider: codex
   ```

   The container runs as uid 10001, so it must be able to read and write those directories. On macOS, Claude Code keeps its login in the Keychain rather than in `~/.claude`, so mounting a Mac's directory doesn't carry the login.

A subscription login belongs to one person, can expire, and shares that person's plan limits. For a server, prefer an API key. If you do run `codex` this way, the container also limits which files its read-only shell tool can see. See [PROVIDERS.md](PROVIDERS.md).

## Bare metal with systemd

```bash
sudo useradd -r -m -d /opt/athena athena
sudo -u athena git clone … /opt/athena/app && cd /opt/athena/app
sudo -u athena python3 -m venv .venv && sudo -u athena .venv/bin/pip install ".[postgres]"
sudo cp deploy/athena.service /etc/systemd/system/ && sudo systemctl enable --now athena
```

Secrets go in `/opt/athena/athena.env`, which the unit file references.

## Local device

`athena serve` on a laptop works the same. Use a tunnel (Cloudflare Tunnel, Tailscale Funnel) if webhooks need to reach it. To work only from your editor, `athena acp --proactive` runs everything inside Zed.

## Changing settings from the console

Settings → Configuration (Admins) shows every athena.yaml setting with where its value comes from (default,
athena.yaml, environment, the setup wizard, or the console) and changes any of them without touching athena.yaml:
the console writes `athena.override.yaml` beside it, which `load_config` deep-merges over athena.yaml at every start.
Mappings merge and lists replace; `connectors` and `mcp_servers` merge by name, and `{name: x, _remove: true}` drops
one. Secrets never go into the override: each is a `${ATHENA_CFG_…}` variable in the `.env` beside it (mode 600).
The previous override and `.env` are kept in `.athena-backups/` (the last 10). `_dashboard: {enabled: false}` in the
file, or the switch at the top of the page, makes Athena use athena.yaml alone.
Each save also writes `athena.override.yaml.trusted.json` (hashes, no secrets): which secret an Admin sends to which
address, and which secrets a Lead pasted. A Lead's save may not send an Admin's secret anywhere else. Without this file
every secret in the override counts as an Admin's: a Lead who wants to move a server of their own pastes its key again.

Where the files go: beside athena.yaml when its folder is writable, else in `data_dir` (Docker mounts athena.yaml
read-only, so the override lands in the `athena-data` volume), or wherever `ATHENA_OVERRIDE` points.

The model, extra models, organization name, time zone and approval policy apply at once. Everything else shows
**Restart needed**: **Restart Athena** finishes the request, shuts down gracefully and re-executes the same command
(`athena serve`, Docker's `CMD`, systemd's `ExecStart` keep their PID). The chat app's `athena acp` agents restart
themselves before their next message when the config files change (Athena sends their version as `X-Athena-Config`).

## Per-product readiness

`athena readiness [--product <slug>]` prints one line per check for each product, and exits 1 unless every check is
green:

- **onboarded:** the product's brief is written.
- **models routed:** the team's AI answers, or each owner's own AI drafts.
- **Jev reachable** (#94).
- **alone mode set** (#98).
- **pager test sent** (#99): a page reached someone for this product in the last 30 days.
- **n8n reachable:** at least one workflow is offered as a tool.
- **verified knowledge:** the product has verified knowledge entries.
- **metrics up.**

A check whose PR isn't in the build says `n/a` (not in this build) and keeps the product from going green. After a
deploy: restart, check `/healthz`, then run it for every product.

## Monitoring

`features: {observability: true}` turns on three things (`src/athena/observability.py`, issue #108). Turn on
`model_ledger` too: costs and Jev calls are counted from the model-call ledger and read 0 without it.

### `GET /metrics` for Prometheus

Set a token in `.env` (`ATHENA_METRICS_TOKEN=$(openssl rand -hex 32)`), name it in `athena.yaml`, and restart Athena:

```yaml
features: {observability: true, model_ledger: true}
observability:
  metrics_token: ${ATHENA_METRICS_TOKEN}
```

```yaml
# prometheus.yml, with Prometheus on Athena's compose network (from the host: 127.0.0.1:8088)
scrape_configs:
  - job_name: athena
    scrape_interval: 60s
    authorization: {type: Bearer, credentials_file: /etc/prometheus/athena-metrics-token}
    static_configs: [{targets: ["athena:8088"]}]
```

- **It is never public.** Without the token the answer is 401 (404 while the feature is off). The token only reads this
  page; it is not the intake token, which can create cases. A signed-in person who sees every product can open the page
  too. The shipped nginx and Caddy configs don't route `/metrics` to Athena, so scrape it over the compose network or
  `127.0.0.1:8088`; don't add a public route for it.
- **What is in it:** product slugs, model names, counts, dollars and ages. No customer, case or person.
- Every metric is a gauge. `_24h` means the last 24 hours up to the scrape, so read it as it is: don't use `rate()` or
  `increase()` on it. Numbers with nothing behind them are 0; an average or a share with nothing behind it is absent.

| Metric | Labels | What it says |
|---|---|---|
| `athena_cases_24h` | `level`, `route` | cases by their latest sort; `untriaged`: Jev never sorted it |
| `athena_jev_up`, `athena_jev_unavailable_seconds` | | whether Jev answers, and for how long it hasn't |
| `athena_jev_calls_24h`, `athena_jev_fallbacks_24h` | `outcome` (calls) | Jev calls, and messages the Brain had to sort |
| `athena_model_calls_24h`, `athena_model_cost_usd_24h` | `product`, `model` | model calls and their cost |
| `athena_model_unpriced_calls_24h` | | calls the cost leaves out, because no price is known |
| `athena_model_cost_today_usd`, `athena_model_cost_budget_usd` | `product` (cost) | since 00:00 UTC, and the daily budget (0: none) |
| `athena_drafts_approved_24h`, `athena_drafts_approved_unedited_24h` | `product` | drafts a person approved, and those nobody edited |
| `athena_drafts_approved_unedited_ratio` | | the share of the two |
| `athena_drafts_rejected_24h` | `reason` | rejects, grouped from the reviewer's note by keywords |
| `athena_draft_quality_score`, `athena_drafts_scored_24h` | `component` | average quality, and how many drafts it covers |
| `athena_cases_answered_24h` | `source` | cases sent an answer: `knowledge` (a verified entry was adapted) or `run` |
| `athena_holding_replies_24h`, `athena_auto_actions_24h` | `product` (replies) | what Athena did on her own off hours |
| `athena_pages_24h`, `athena_pages_open`, `athena_page_ack_seconds` | `status`, `stat` | pages, and the time to acknowledge |
| `athena_queue_items`, `athena_queue_oldest_age_seconds` | `product` | what waits for the next shift, and since when |
| `athena_alerts_active` | `alert` | the alerts below that hold now |
| `athena_metrics_errors` | | parts of this list that couldn't be read; Athena's log says why |

The first 50 products and the 20 busiest models keep their names; the rest are summed as `other`.

`/api/metrics?days=7` has the same numbers for a longer period in an `observability` block, within the caller's own
products, with the cost per day, product and model, and the latest 50 drafts with their **quality scores** from 0 to 1:

- `jev_check`: Jev's score of the draft, today the holding reply's (`meta.jev_check`);
- `verification`: the share of its claims that aren't unsupported (`features.draft_verification`);
- `reviewer`: 1 approved as written, 0.5 approved after an edit, 0 rejected;
- `overall`: the average of the ones that are known.

### Alerts

They go through the team notice outbox, so a channel that is down gets them later. An alert about one product goes to
its alert channel (`pager.products.<slug>.alert_channel`, else the product's own Slack channel), the rest to the bot's
`alert_channel`. With `chat_routing`, a route with `notice: ops_alert` wins. Each one is sent once, and again only after
its condition cleared; the audit log has `alert.raised` and `alert.cleared`.

| Alert | When | Setting under `observability:` |
|---|---|---|
| Cost over budget | today's model calls (from 00:00 UTC) cost more than the budget; nothing is stopped | `daily_cost_usd`, `product_daily_cost_usd: {slug: usd}`; unset: no alert |
| Jev unavailable | its calls fail, or it has no key or budget left, for more than 10 minutes | `jev_down_minutes` |
| Queue late | a queued action waits longer than its case's first-reply target while somebody is on shift | `queue_sla_minutes` for one fixed limit |
| Page not acknowledged | nobody took a page within 15 minutes | `page_ack_minutes` |

Athena can't tell you that she is down. Watch `/healthz` from outside, for example with Uptime Kuma.

### Grafana

`deploy/grafana/athena.json` is an optional dashboard: Dashboards → New → Import, upload it, and pick your Prometheus.

## Sizing

Athena itself is a single Python process that idles at under 150 MB of RAM. Model calls are the cost driver. Every run is logged in `agent_runs` with token counts, and `/api/metrics` sums them. To spend less, lower `model.effort` for routine work, raise `proactive.interval_seconds`, or switch `model.name` or `model.provider` ([PROVIDERS.md](PROVIDERS.md)).

## File storage

Athena keeps the original file of each Knowledge upload, so the people who may open the entry can download it. By
default the files are in `storage/` in the data folder, and there is nothing to set up. They can go to an S3-compatible
bucket instead (AWS S3, Cloudflare R2, MinIO, Backblaze B2, DigitalOcean Spaces): **Settings → Storage**, Admins only.

- **Test connection** writes a tiny file, reads it back, checks that a request without credentials is refused, and
  deletes it. Saving runs the same test, so a bucket that doesn't work, or that anyone can read, is never saved.
- **Credentials**: an access key (saved encrypted with the server's secret key, covered by `athena secret-key --rotate`),
  or the server's own identity: an IAM role, IRSA, workload identity or `AWS_*` variables. Either needs to read, write,
  list and delete objects under the folder you chose.
- **Encryption at rest** is SSE-S3 where the provider has it, or SSE-KMS with your own key.
- The endpoint must be a public https address. A MinIO on your own network needs `diagnostics_allow_private_targets: true`
  in `athena.yaml`, which also allows http there.
- Files are downloaded through Athena, which checks the person's access to the entry each time. Nobody gets a link into
  the bucket.
- The secret key file and the live database never go to the bucket.

The same settings can live in `athena.yaml` (`storage:`, see the example file); what an Admin saves on the page wins.
The Docker image has the S3 client; on bare metal run `pip install ".[s3]"` in Athena's folder. Health shows the storage in use and
whether it answers.

### Move files between this server and a bucket

Changing the setting affects new uploads only; older files keep working where they are. To move them, run this where
Athena runs (in Docker, `docker compose exec athena athena ...`):

```bash
athena storage test               # does the storage in use answer?
athena storage migrate --to s3    # copy to the bucket set in Settings → Storage
athena storage migrate --to local # copy back to this server
```

It moves uploaded originals and the backups listed in Settings → Backups. Every copy is read back and checked before
Athena uses it. The old copies stay until you add `--remove-source`. It is
safe to run again: it takes only what is still in the other place.

**To go back to local:** choose "This server" in Settings → Storage and save, then run
`athena storage migrate --to local --remove-source`. Do it in that order, so no new upload lands in the bucket meanwhile.
Keep the bucket's credentials until it says every file moved.

If the bucket has versioning on, it keeps earlier versions of files Athena deletes, including those of a customer whose
data was deleted. Add a lifecycle rule that removes old versions after the days your privacy policy allows.

## Backups

Two ways, and you can use both:

- **Settings → Backups** (Admins only): whole backups on a schedule, on this server or in the bucket of Settings →
  Storage. Works with SQLite and PostgreSQL. It is off until an Admin turns it on.
- **The nightly job** in `deploy/backup/`: a copy of the SQLite database, the console's changes and the chat app's chats,
  taken from outside the containers.

Everything that can't be rebuilt from the repository:

| What | Where it lives | Settings → Backups | Nightly job |
|---|---|---|---|
| Athena's database: cases, drafts, knowledge, people, connectors, audit | `athena.db` in the `athena-data` volume, or PostgreSQL | yes | SQLite only |
| The console's changes | `athena.override.yaml` and `athena.override.yaml.trusted.json` in the `athena-data` volume | yes | yes |
| `athena.yaml` | the compose folder (`/opt/athena/app`) | yes | keep a copy off the server |
| Uploaded originals, avatars, logos | the `athena-data` volume | yes; those in a bucket are listed, not copied | no |
| The chat app's chats | `chats.db` in the chat app's data volume | no | yes |
| People's own AI sign-ins | `ai/` in the `athena-data` volume | no: people connect their AI again | no |
| `.env`, `agentwebui.env` | the compose folder | **no: by hand, in a password manager** | no |

**The secret key is never in a backup.** `ATHENA_SECRET_KEY` (in `.env`) or `secret.key` (in the data folder) reads the
secrets Athena stores: connector tokens, API keys, 2FA. Without it even a perfect backup can't bring those back. Keep
`.env` in the team's password manager and update it there whenever it changes. A file in the data folder that holds the
key stops the backup, with a message that names the file.

### Settings → Backups

- **Schedule**: every hour, day or week, in the install's `timezone`. It runs inside `athena serve`, whatever Settings →
  Background says and with nobody signed in. A time that passed while Athena was down is recorded as missed, and a backup
  is made as soon as Athena is back.
- **Back up now** makes one in the background. One runs at a time.
- **Where**: `backups/` in the data folder (or `backups.dir` in `athena.yaml`, such as another disk), or the bucket. A
  backup on the same disk as Athena is lost with that disk.
- **How long**: the newest N, everything younger than N days, or both, in which case either rule keeps a backup. Backups
  made by hand count too. Old ones go only after a new good one; the last good one and files Athena didn't make always stay.
- **Encryption** (optional): AES-256-GCM with `ATHENA_BACKUP_KEY` from `.env`, at least 16 characters
  (`openssl rand -base64 32`). Keep that key in the password manager as well: nobody can open an encrypted backup
  without it. Changing it does not change older backups, which still need the old key.
- **When one fails** or is missed, the team is told once, and Health shows it until the next good one.

Every archive is read back in full before it counts. It is a `.tar.gz` with a `manifest.json` that holds the version,
the database type, the applied migrations and a SHA-256 for every file. An archive holds every case and every customer
message, so treat a downloaded one like the database itself. When you delete a customer's data, older backups keep it
until they are rotated away. With a bucket, turn on versioning, so a deleted original can be brought back.

The Docker image has `pg_dump` 16, like the `db` service. On bare metal with PostgreSQL, install the client programs of
your server's version.

On the command line (in Docker, `docker compose exec athena athena ...`):

```bash
athena backup create      # one whole backup now, where Settings → Backups says
athena backup list        # the archives here and in the bucket
```

### `athena backup` alone: the database's copy

`athena backup [--out DIR] [--keep N] [--verify]` writes a consistent copy of the SQLite database while Athena runs,
named `athena-<UTC time>.db` (mode 600), plus `athena.override-<UTC time>.yaml` and its
`athena.override-<UTC time>.trusted.json` when the console has saved changes.
It prints the paths, keeps the newest `--keep` copies (default 14) and leaves other files in the folder alone.
`--verify` opens the copy and runs SQLite's integrity check before it counts. The default folder is `backups/` beside
`athena.yaml`. Run it as the user Athena runs as. With PostgreSQL it stops and points you to `pg_dump`:
use Settings → Backups or `athena backup create` there.

### The nightly job (Docker Compose)

`deploy/backup/athena-backup.sh` runs `athena backup --verify` in the `athena` container and `agentwebui backup` in the
`agentwebui` container, copies both files (and the override with its record) out of the volumes into `/opt/athena/backups` (mode
700, files 600), keeps the newest 30 of each, and with `ATHENA_BACKUP_REMOTE` set runs `rclone copy` of that folder
off the server. It prints one line, and exits non-zero on any failure. Install it with its systemd timer (every night
at 20:30 UTC; a night missed while the server was off runs at the next boot):

```bash
sudo install -m 700 deploy/backup/athena-backup.sh /usr/local/sbin/athena-backup
sudo install -m 644 deploy/backup/athena-backup.service deploy/backup/athena-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now athena-backup.timer
```

It doesn't copy the browser's screenshots (`storage/` in Athena's data folder). If you use the browser, copy them too, for
example with `docker compose cp athena:/data/storage /opt/athena/backups/storage` after the job.

Then run `sudo athena-backup` once and check two new files in `/opt/athena/backups`. Settings go in
`/etc/default/athena-backup` (mode 600): `ATHENA_BACKUP_REMOTE=<rclone remote:path>` (configure that remote with
`sudo rclone config` first), and if your layout differs, `ATHENA_APP_DIR`, `ATHENA_BACKUP_DIR`, `ATHENA_BACKUP_KEEP`.
Until `ATHENA_BACKUP_REMOTE` is set, a lost disk still loses everything. `journalctl -u athena-backup` shows each
night's line; `systemctl list-timers athena-backup` shows the next run. Backups you make by hand in the same folder are
never rotated away, as long as their names differ from the nightly ones (for example `athena-before-upgrade.db`).

On bare metal (systemd, no Docker), run `athena backup --verify` from a timer or cron as the `athena` user instead.

### Restore

`athena backup restore <name or file>` puts a whole backup back. It is on the command line only. Before it changes
anything it reads the whole archive and refuses a wrong checksum, a file that isn't the one Athena made under that name,
an `.enc` file that isn't encrypted, a backup from a newer Athena, one from the other database type, one that needs more
disk than is free, and a data folder that a running Athena or chat app uses (`--force` skips only that last check). What
was there before moves to `before-restore-<time>/` in the data folder. If a step fails, everything goes back.

A new install has no record of the backup's checksum, so it can't tell whether somebody replaced the file. With
`ATHENA_BACKUP_KEY` set, an encrypted backup proves it was made with your key, and restore warns about one that isn't
encrypted.

In Docker, from the compose folder:

```bash
cd /opt/athena/app
sudo docker compose exec athena athena backup list
sudo docker compose stop athena agentwebui
sudo docker compose run --rm --no-deps athena athena backup restore <name>
sudo docker compose up -d
sudo docker compose exec athena athena doctor
```

With PostgreSQL, leave the `db` service running. Only Athena's own tables are in a backup and replaced by a restore: anything else in
that database stays as it is and needs its own backup. To restore a file from outside the volume, add
`-v /path/to/folder:/restore:ro` to `run` and name `/restore/<file>`. It must be readable by uid 10001.

**Onto a new server:** install Athena as usual, put the original `.env` back first, then restore. If the backup is in a
bucket, set `storage.s3` in `athena.yaml` first, or download the file with the bucket's own tools: a bucket that was set
in the console isn't known to a new install.

Afterwards:

- Everybody signs in again, and people connect their own AI again.
- Someone removed since the backup is back. Check Settings → People.
- Replies Athena had planned to send by itself wait for a person.
- Tickets since the backup come in again as new messages. A connector that acknowledges automatically may do so twice.
- `athena.yaml` is mounted read-only in Docker, so it isn't replaced. When it differs, the backup's copy is
  `athena.yaml.from-backup` in the data folder: compare them by hand.
- Delete `before-restore-<time>/` once all is well: it holds the old database.

### Restore a nightly copy

Restore onto a stopped stack, so nothing writes while the file is replaced. From the compose folder, with the backup
you want (here `athena-20261124T203000Z.db`):

```bash
cd /opt/athena/app
sudo docker compose stop athena agentwebui
sudo docker compose run --rm --no-deps --user root -v /opt/athena/backups:/restore:ro athena sh -c \
  'cp /restore/athena-20261124T203000Z.db /data/athena.db && rm -f /data/athena.db-wal /data/athena.db-shm && chown 10001 /data/athena.db'
sudo docker compose up -d
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8088/healthz     # 200
sudo docker compose exec athena athena doctor
```

The `-wal` and `-shm` files belong to the database that was replaced; left in place they would be replayed over the
restored copy. To restore the chat app's chats, do the same with the `agentwebui` service, its `chats-….db` file and
`/data/chats.db`. To restore the console's changes, copy `athena.override-….yaml` to `/data/athena.override.yaml` the
same way, and `athena.override-….trusted.json` of the same time to `/data/athena.override.yaml.trusted.json`. If that
backup has no `.trusted.json`, delete the one in `/data`: a record that belongs to another override could let a Lead
move an Admin's secret, while a missing one only makes Leads paste their own keys again. A release that went wrong is rolled back first (see Releases); restore the database only if the release
changed it in a way the previous version can't read.

**Restore drill.** Once a quarter, restore last night's file on your laptop and check it opens:
copy it to `./restore.db`, then `ATHENA_DATABASE_URL=sqlite:///./restore.db athena doctor`. A backup that has never
been restored is a hope, not a backup.

## Releases

`deploy/release.sh <ssh-target> <git-ref>` ships one commit of this repository to a Docker Compose install under
`/opt/athena` and records exactly what was shipped:

1. refuses to run from a work tree with uncommitted changes, and resolves the ref to its full commit SHA;
2. runs the nightly backup on the server first;
3. unpacks `git archive <sha>` into a fresh folder beside the running one, copies in the server-only files (`.env`,
   `agentwebui.env`, `athena.yaml`) without printing them, and writes `DEPLOYED_REV` as
   `<ref> @ <UTC time> (<full sha>)`;
4. tags the running images `:pre-<short sha>`, then builds the new ones while the old version keeps serving;
5. swaps the folders (the old one stays as `app.prev-<short sha>`) and runs `docker compose up -d --build`;
6. waits for `/healthz` to answer 200, and if it doesn't, prints the commands that roll back to the previous folder
   and images.

`deploy/release.sh --dry-run <ssh-target> <git-ref>` prints every command instead of running it. The ssh user needs
passwordless `sudo` (or log in as root with `ATHENA_SUDO=""`). Remove old `app.prev-*` folders and `:pre-*` images
once a release has proved itself.

Production should always run a commit that exists on the remote: push the branch before releasing, so the code
survives the laptop it was released from and has been through CI. The script warns when the commit is on no remote
branch. `cat /opt/athena/app/DEPLOYED_REV` says what is running.
