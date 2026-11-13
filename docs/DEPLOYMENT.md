# Deployment

## VPS with Docker Compose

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
