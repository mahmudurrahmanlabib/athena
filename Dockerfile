FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1

# Agent CLIs for the CLI providers (docs/PROVIDERS.md): AGENTS=claude adds Claude Code for `provider: claude-code`,
# which signs in with CLAUDE_CODE_OAUTH_TOKEN (`claude setup-token`). Empty by default: API providers need none.
ARG AGENTS=""
ARG CLAUDE_CODE_VERSION=2.1.322
RUN if [ -n "$AGENTS" ]; then \
      apt-get update && apt-get install -y --no-install-recommends nodejs npm ca-certificates \
      && case ",$AGENTS," in *",claude,"*) npm install -g "@anthropic-ai/claude-code@$CLAUDE_CODE_VERSION";; esac \
      && npm cache clean --force && rm -rf /var/lib/apt/lists/*; \
    fi

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install ".[postgres]" \
 && useradd --create-home --uid 10001 athena \
 && mkdir -p /data /config && chown athena /data

USER athena
WORKDIR /data
ENV ATHENA_CONFIG=/config/athena.yaml
EXPOSE 8088
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8088/healthz', timeout=4)"
CMD ["athena", "serve"]
