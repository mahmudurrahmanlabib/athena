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

Athena itself is a single Python process that idles at under 150 MB of RAM. Model calls are the cost driver. Every run is logged in `agent_runs` with token counts, and `/api/metrics` sums them. To spend less, lower `model.effort` for routine work, raise `proactive.interval_seconds`, or switch `model.name`.

## Backups

Back up the database (the `athena-data` volume or your Postgres) and `athena.yaml`. Everything else can be rebuilt.
