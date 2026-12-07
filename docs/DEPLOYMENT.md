# Deployment

## One-command install (fresh VPS)

```bash
git clone https://github.com/mahmudurrahmanlabib/athena.git && cd athena
./install.sh --domain athena.example.com --admin-email you@example.com
```

`install.sh`:

1. Checks Docker and the Compose plugin.
2. Writes `.env` with random secrets (`ATHENA_SECRET_KEY`, the intake and monitoring tokens, the PostgreSQL password, n8n's encryption key) and `chmod 600`. Keep a copy of `ATHENA_SECRET_KEY`: without it, the secrets stored in the database can't be read.
3. Writes a minimal `athena.yaml`: accounts on, Services and Watched pages on, `web.trusted_proxies` covering the compose network, and the Uptime Kuma webhook connector.
4. Runs `docker compose up -d --build`.
5. Waits for Athena, and creates the first Admin when you pass `--admin-email`. It prints the temporary password; sign in and choose your own.

It never overwrites an existing `.env` or `athena.yaml`, so running it again is safe.

Options:
- `--sqlite`: SQLite instead of PostgreSQL.
- `--with n8n,uptime-kuma`: bundle the companions.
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

Athena's own console isn't published by any profile. Reach it on the server at `127.0.0.1:8088`.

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
- Managed inbound webhooks (`features: {inbound_webhooks: true}`): each endpoint is `POST /webhooks/in/<id>`, with its own secret, so a sender can be revoked without touching the others. Set `web.public_url` so the URL shown for an endpoint is the one senders can reach, and keep this path public in the reverse proxy (it authenticates with the endpoint's secret or signature, not a session). Per-endpoint rate limits are counted in each worker process. If senders are behind your proxy, set `web.trusted_proxies` so the failed-attempt throttle sees the real client address. Prefer a header or signature to `?token=`, since URLs reach proxy logs. Setup and a Crisp walkthrough: [CONNECTORS.md](CONNECTORS.md#managed-inbound-webhook-endpoints). The migration (`0410_inbound_webhooks`) adds two tables and runs on its own at startup.
- Health check: `GET /healthz`.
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

## Sizing

Athena itself is a single Python process that idles at under 150 MB of RAM. Model calls are the cost driver. Every run is logged in `agent_runs` with token counts, and `/api/metrics` sums them. To spend less, lower `model.effort` for routine work, raise `proactive.interval_seconds`, or switch `model.name` or `model.provider` ([PROVIDERS.md](PROVIDERS.md)).

## Backups

Back up the database (the `athena-data` volume or your Postgres) and `athena.yaml`. Everything else can be rebuilt.
