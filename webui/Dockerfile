# AgentWebUI with Claude Code and Codex. See README › Docker. Published as ghcr.io/hackershostel/agentwebui;
# the -slim tags are built with AGENTS= and have no agents (or Node.js), only model providers.
# Node 22 and the agent CLIs come from a pinned Node image (claude-agent-acp needs 22 or later; Debian's own is 20),
# at the versions deploy/agentwebui/Dockerfile pins. They're gathered in /out, which stays empty without AGENTS.
# node:22.23.5-trixie-slim, pinned by digest (2026-11-24)
FROM node:22.23.5-trixie-slim@sha256:68c76cfad89921b927eae28ba21407475e29d0ce450afcdbe70c1532db042b64 AS agents
ARG AGENTS="claude,codex"
ARG CLAUDE_CODE_VERSION=2.1.322
ARG CLAUDE_AGENT_ACP_VERSION=0.106.0
ARG CODEX_VERSION=0.163.0
ARG CODEX_ACP_VERSION=2.10.0
RUN mkdir -p /out \
    && if [ -n "$AGENTS" ]; then \
         mkdir -p /out/bin /out/lib/node_modules \
         && cp /usr/local/bin/node /out/bin/node \
         && cp -a /usr/local/lib/node_modules/npm /out/lib/node_modules/npm \
         && ln -s ../lib/node_modules/npm/bin/npm-cli.js /out/bin/npm \
         && ln -s ../lib/node_modules/npm/bin/npx-cli.js /out/bin/npx \
         && case ",$AGENTS," in *",claude,"*) npm install -g --prefix /out "@anthropic-ai/claude-code@$CLAUDE_CODE_VERSION" \
                                                "@agentclientprotocol/claude-agent-acp@$CLAUDE_AGENT_ACP_VERSION";; esac \
         && case ",$AGENTS," in *",codex,"*) npm install -g --prefix /out "@openai/codex@$CODEX_VERSION" \
                                               "@agentclientprotocol/codex-acp@$CODEX_ACP_VERSION";; esac \
         && npm cache clean --force; \
       fi

# python:3.12-slim, pinned by digest (2026-11-24)
FROM python:3.12-slim@sha256:37fc60d303cb9294d3718b5b48998a0210bb1c73611c1399ef5eb7964c0536e5

RUN apt-get update && apt-get install -y --no-install-recommends git curl ca-certificates openssh-client \
    && rm -rf /var/lib/apt/lists/*
COPY --from=agents /out/ /usr/local/

RUN useradd --create-home --uid 1000 agentwebui && mkdir -p /data /work && chown agentwebui /data /work
WORKDIR /app
# The exact, hash-checked versions from requirements.lock, then AgentWebUI itself.
COPY requirements.lock ./
RUN pip install --no-cache-dir --require-hashes -r requirements.lock
COPY pyproject.toml README.md ./
COPY agentwebui ./agentwebui
RUN pip install --no-cache-dir --no-deps .

USER agentwebui
# TRUST_PROXY stays off: with it on and no proxy in front, a client could claim any address and dodge the sign-in
# limit. docker-compose.yml turns it on for Caddy.
ENV HOST=0.0.0.0 PORT=3000 DATA_DIR=/data WORKSPACE_DIR=/work FILES_ROOTS=/work AWL_ENV_FILE=/app/.env
EXPOSE 3000
VOLUME ["/data", "/work", "/home/agentwebui"]
HEALTHCHECK --interval=30s --timeout=5s CMD curl -fsS http://127.0.0.1:3000/api/health || exit 1
CMD ["agentwebui"]
