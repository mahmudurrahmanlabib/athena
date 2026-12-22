# python:3.12-slim, pinned by digest (2026-11-24)
FROM python:3.12-slim@sha256:37fc60d303cb9294d3718b5b48998a0210bb1c73611c1399ef5eb7964c0536e5

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1

# Agent CLIs for the CLI providers (docs/PROVIDERS.md): AGENTS=claude adds Claude Code, AGENTS=codex the Codex CLI,
# AGENTS=claude,codex both. People connect their own accounts to them (Connect your AI); as the team's model, Claude
# Code signs in with CLAUDE_CODE_OAUTH_TOKEN (`claude setup-token`). Empty by default: API providers need none.
ARG AGENTS=""
ARG CLAUDE_CODE_VERSION=2.1.322
ARG CODEX_VERSION=0.163.0
RUN if [ -n "$AGENTS" ]; then \
      apt-get update && apt-get install -y --no-install-recommends nodejs npm ca-certificates \
      && case ",$AGENTS," in *",claude,"*) npm install -g "@anthropic-ai/claude-code@$CLAUDE_CODE_VERSION";; esac \
      && case ",$AGENTS," in *",codex,"*) npm install -g "@openai/codex@$CODEX_VERSION";; esac \
      && npm cache clean --force && rm -rf /var/lib/apt/lists/*; \
    fi

# pg_dump and pg_restore for backups, of the version of compose's `db` (PostgreSQL 16). Debian's own is newer, and what a
# newer pg_dump writes can't always be restored into 16. From PostgreSQL's own package repository.
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates postgresql-common \
 && /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y \
 && apt-get install -y --no-install-recommends postgresql-client-16 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
# The exact, hash-checked versions from requirements.lock (base, postgres, s3 and dev extras), then Athena itself.
COPY requirements.lock ./
RUN pip install --require-hashes -r requirements.lock
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-deps . \
 && useradd --create-home --uid 10001 athena \
 && mkdir -p /data /config && chown athena /data

USER athena
WORKDIR /data
ENV ATHENA_CONFIG=/config/athena.yaml
EXPOSE 8088
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8088/healthz', timeout=4)"
CMD ["athena", "serve"]
