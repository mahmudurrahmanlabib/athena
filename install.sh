#!/usr/bin/env bash
# Install Athena on a fresh VPS with Docker: writes .env (random secrets) and athena.yaml, then `docker compose up -d`.
#
#   git clone https://github.com/mahmudurrahmanlabib/athena.git && cd athena
#   ./install.sh --domain athena.example.com --admin-email you@example.com
#
# Options (all optional; it asks for what it needs when run in a terminal):
#   --domain NAME        public name for HTTPS through Caddy (the `https` profile). Without it, everything stays on
#                        127.0.0.1 and you reach it through an SSH tunnel.
#   --admin-email EMAIL  create the first Admin and print their temporary password
#   --sqlite             SQLite instead of PostgreSQL
#   --with LIST          companions to bundle, comma-separated: n8n,uptime-kuma,browser (default: none)
#   --build-webui        build the chat app from ./webui instead of pulling ghcr.io/mahmudurrahmanlabib/athena-webui
#   --webui-src PATH     build it from another AgentWebUI checkout (implies --build-webui)
#   --no-start           write the files only
#   -y, --yes            don't ask; take the defaults
# Existing .env and athena.yaml files are never overwritten. Re-running it is safe.
set -euo pipefail

cd "$(dirname "$0")"

DOMAIN="" ADMIN_EMAIL="" DB="postgres" WITH="" WEBUI_SRC="" START=1 YES=0
while [ $# -gt 0 ]; do
  case "$1" in
    --domain) DOMAIN="${2:-}"; shift 2 ;;
    --admin-email) ADMIN_EMAIL="${2:-}"; shift 2 ;;
    --sqlite) DB="sqlite"; shift ;;
    --with) WITH="${2:-}"; shift 2 ;;
    --build-webui) WEBUI_SRC="${WEBUI_SRC:-./webui}"; shift ;;
    --webui-src) WEBUI_SRC="${2:-}"; shift 2 ;;
    --no-start) START=0; shift ;;
    -y|--yes) YES=1; shift ;;
    -h|--help) sed -n '2,17p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $1 (see --help)" >&2; exit 2 ;;
  esac
done

say() { printf '\033[1m%s\033[0m\n' "$*"; }
die() { printf 'install.sh: %s\n' "$*" >&2; exit 1; }
ask() {  # ask VAR "question" default
  local __var="$1" __q="$2" __def="${3:-}" __ans=""
  if [ "$YES" = 1 ] || [ ! -t 0 ]; then printf -v "$__var" '%s' "$__def"; return; fi
  read -r -p "$__q${__def:+ [$__def]}: " __ans || true
  printf -v "$__var" '%s' "${__ans:-$__def}"
}
secret() { head -c 32 /dev/urandom | base64 | tr -d '\n=+/' | cut -c1-40; }
fernet_key() { head -c 32 /dev/urandom | base64 | tr '+/' '-_' | tr -d '\n'; }

# ----- Docker ------------------------------------------------------------------------------------
if ! command -v docker >/dev/null 2>&1; then
  die "Docker isn't installed. On Ubuntu or Debian: curl -fsSL https://get.docker.com | sh   (then run this again)"
fi
docker compose version >/dev/null 2>&1 || die "the Docker Compose plugin is missing (docker compose version failed)"
docker info >/dev/null 2>&1 || die "can't talk to Docker: is it running, and are you root or in the docker group?"
[ -f docker-compose.yml ] || die "run this from the athena repository (docker-compose.yml not found)"

# ----- choices ------------------------------------------------------------------------------------
[ -n "$DOMAIN" ] || ask DOMAIN "Public domain for HTTPS (empty: local only, reach it by SSH tunnel)" ""
[ -n "$ADMIN_EMAIL" ] || ask ADMIN_EMAIL "Email of the first Admin (empty: create one later)" ""
[ -n "$WITH" ] || ask WITH "Bundle companions (n8n,uptime-kuma,browser, or empty)" ""

PROFILES="core"
[ "$DB" = postgres ] && PROFILES="$PROFILES,postgres"
[ -n "$DOMAIN" ] && PROFILES="$PROFILES,https"
IFS=',' read -r -a extras <<< "$WITH"
for e in ${extras[@]+"${extras[@]}"}; do
  e="$(echo "$e" | tr -d ' ')"
  case "$e" in
    n8n|uptime-kuma|browser) PROFILES="$PROFILES,$e" ;;
    "") ;;
    *) die "unknown companion '$e' (n8n, uptime-kuma or browser)" ;;
  esac
done
PUBLIC_URL="http://127.0.0.1:3000"
[ -n "$DOMAIN" ] && PUBLIC_URL="https://$DOMAIN"

# ----- .env ---------------------------------------------------------------------------------------
if [ -f .env ]; then
  say "Keeping the existing .env"
else
  say "Writing .env (random secrets; keep a copy of ATHENA_SECRET_KEY somewhere safe)"
  umask 077
  PG_PASSWORD="$(secret)"
  {
    echo "# Written by install.sh on $(date -u +%Y-%m-%dT%H:%MZ). Keep this file private."
    echo "COMPOSE_PROFILES=$PROFILES"
    echo "ATHENA_DOMAIN=${DOMAIN:-localhost}"
    echo "ATHENA_PUBLIC_URL=$PUBLIC_URL"
    echo "ATHENA_SECRET_KEY=$(fernet_key)"
    echo "ATHENA_INTAKE_TOKEN=$(secret)"
    echo "ATHENA_MONITORING_TOKEN=$(secret)"
    echo "POSTGRES_PASSWORD=$PG_PASSWORD"
    if [ "$DB" = postgres ]; then
      echo "ATHENA_DATABASE_URL=postgresql+psycopg://athena:$PG_PASSWORD@db:5432/athena"
    fi
    echo "N8N_ENCRYPTION_KEY=$(secret)"
    echo "BROWSER_SERVICE_TOKEN=$(secret)"
    echo "# A model key, so Athena can draft and investigate (it runs supervisor-only without one):"
    echo "ANTHROPIC_API_KEY="
    echo "# OPENROUTER_API_KEY="
  } > .env
  chmod 600 .env
fi

# ----- athena.yaml --------------------------------------------------------------------------------
if [ -f athena.yaml ]; then
  say "Keeping the existing athena.yaml"
else
  say "Writing athena.yaml"
  cat > athena.yaml <<'YAML'
# Written by install.sh. Everything else can be set up in the console and in chat. See src/athena/example_config.yaml.
organization_id: default
organization_name: ""
data_dir: /data                  # the athena-data volume (SQLite, unless ATHENA_DATABASE_URL points at PostgreSQL)

model:
  provider: anthropic            # or openrouter, openai, claude-code, codex (docs/PROVIDERS.md)

web:
  host: 0.0.0.0
  port: 8088
  public_url: ${ATHENA_PUBLIC_URL:-http://127.0.0.1:3000}
  intake_token: ${ATHENA_INTAKE_TOKEN}
  # athena-webui, Caddy and the companions reach Athena from the compose network; believe their X-Forwarded-For.
  trusted_proxies: [172.16.0.0/12, 192.168.0.0/16, 10.0.0.0/8]

features:
  accounts: true                 # sign in with Athena accounts (docs/ACCOUNTS.md)
  setup_ui: true                 # the setup wizard at /setup, Test connection and Settings → Health
  companion_services: true       # Settings → Services: n8n and Uptime Kuma
  watched_pages: true            # Watched pages in the console

connectors:
  # Uptime Kuma (bundled or yours): add a webhook notification to http://athena:8088/webhooks/monitoring
  # with the header "Authorization: Bearer <ATHENA_MONITORING_TOKEN from .env>".
  - type: monitoring
    name: monitoring
    token: ${ATHENA_MONITORING_TOKEN}

reviewers: []                    # people are accounts now: athena users add ... (below)
YAML
  case ",$PROFILES," in
    *,browser,*)  # the tools; an Admin still switches the service on in Settings → Services → Browser
      sed -i.bak 's/^  watched_pages: true .*/&\
  browser_tools: true            # Athena opens public pages in the bundled browser/' athena.yaml && rm -f athena.yaml.bak ;;
  esac
fi

# ----- the chat app's image ---------------------------------------------------------------------------
if [ -n "$WEBUI_SRC" ]; then
  [ -d "$WEBUI_SRC/agentwebui" ] || die "--webui-src: $WEBUI_SRC isn't an AgentWebUI checkout"
  say "Building the chat app from $WEBUI_SRC"
  docker build -f deploy/agentwebui/Dockerfile --build-context "agentwebui=$WEBUI_SRC" -t athena-webui:local .
  grep -q '^ATHENA_WEBUI_IMAGE=' .env || echo "ATHENA_WEBUI_IMAGE=athena-webui:local" >> .env
fi

[ "$START" = 1 ] || { say "Files written. Start with: docker compose up -d --build"; exit 0; }

# ----- start ----------------------------------------------------------------------------------------
say "Starting: profiles $(grep '^COMPOSE_PROFILES=' .env | cut -d= -f2)"
docker compose up -d --build

say "Waiting for Athena to answer"
ok=0
for _ in $(seq 1 60); do
  if docker compose exec -T athena python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8088/healthz', timeout=3)" >/dev/null 2>&1; then
    ok=1; break
  fi
  sleep 3
done
[ "$ok" = 1 ] || die "Athena didn't come up in 3 minutes: docker compose logs athena"

if [ -n "$ADMIN_EMAIL" ]; then
  say "Creating the first Admin"
  docker compose exec -T athena athena users add "$ADMIN_EMAIL" --role admin || true
fi

cat <<EOF

Athena is running.
  Chat and dashboard:  ${PUBLIC_URL}
  Athena console:      on the server at http://127.0.0.1:8088 (ssh -L 8088:127.0.0.1:8088 <server>)

Next:
  1. ${ADMIN_EMAIL:+(done) }Create the first Admin, if you haven't:
       docker compose exec athena athena users add you@example.com --role admin
     It prints a temporary password; sign in with it and choose your own.
  2. Put a model key in .env (ANTHROPIC_API_KEY or another provider), then: docker compose up -d
  3. In the console, finish setup at /setup: the model, your workspace and people, connections, tools and
     the first product. Settings → Services has n8n, Uptime Kuma and the browser.
  4. Check everything: docker compose exec athena athena doctor
EOF
