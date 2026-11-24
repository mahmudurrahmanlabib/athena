# Athena's chat app: webui/ (Athena's copy of github.com/HackersHostel/AgentWebUI, see webui/UPSTREAM.md) with
# Athena as its ACP agent. Build context: this repository; webui/ comes in as the `agentwebui` build context
# (docker-compose.agentwebui.yml and docker-compose.yml set it). Its agents: Athena, and Claude Code as each person's
# own (AGENT_CLAUDE_*: `athena ai-exec` runs claude-agent-acp on that person's connected Claude sign-in).
# Node 22 for the agent CLIs (claude-agent-acp needs 22 or later; Debian's own is 20).
# node:22.23.5-trixie-slim, pinned by digest (2026-11-24)
FROM node:22.23.5-trixie-slim@sha256:68c76cfad89921b927eae28ba21407475e29d0ce450afcdbe70c1532db042b64 AS node
# python:3.12-slim, pinned by digest (2026-11-24)
FROM python:3.12-slim@sha256:37fc60d303cb9294d3718b5b48998a0210bb1c73611c1399ef5eb7964c0536e5

RUN apt-get update && apt-get install -y --no-install-recommends git curl ca-certificates openssh-client \
 && rm -rf /var/lib/apt/lists/*

# Same uid as the athena service, so both can write Athena's SQLite database in the shared volume.
RUN useradd --create-home --uid 10001 agentwebui \
 && mkdir -p /data /work /athena-data && chown agentwebui /data /work /athena-data

# The agent CLIs people connect their own AI to (Connect your AI): Claude Code and Codex. Their chats run in this
# container (`athena acp`), each with that person's own sign-in. With claude, also claude-agent-acp: Claude Code
# itself as a chat app agent (AGENT_CLAUDE_COMMAND), one process per person.
ARG AGENTS="claude"
ARG CLAUDE_CODE_VERSION=2.1.322
ARG CLAUDE_AGENT_ACP_VERSION=0.106.0
ARG CODEX_VERSION=0.163.0
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && if [ -n "$AGENTS" ]; then \
      case ",$AGENTS," in *",claude,"*) npm install -g "@anthropic-ai/claude-code@$CLAUDE_CODE_VERSION" \
                                           "@agentclientprotocol/claude-agent-acp@$CLAUDE_AGENT_ACP_VERSION";; esac \
      && case ",$AGENTS," in *",codex,"*) npm install -g "@openai/codex@$CODEX_VERSION";; esac \
      && npm cache clean --force; \
    fi

# Athena in its own virtualenv, so its dependencies stay apart from AgentWebUI's: the exact, hash-checked versions
# from requirements.lock, then Athena itself.
COPY requirements.lock /tmp/athena/
RUN python -m venv /opt/athena && /opt/athena/bin/pip install --no-cache-dir --require-hashes -r /tmp/athena/requirements.lock
COPY pyproject.toml README.md /tmp/athena/
COPY src /tmp/athena/src
RUN /opt/athena/bin/pip install --no-cache-dir --no-deps /tmp/athena && rm -rf /tmp/athena

# AgentWebUI from its own requirements.lock. An upstream AgentWebUI checkout (install.sh --webui-src) may have none
# (the [k] matches the file only when it's there), and then pip resolves its dependencies itself.
WORKDIR /app
COPY --from=agentwebui pyproject.toml README.md requirements.loc[k] ./
COPY --from=agentwebui agentwebui ./agentwebui
RUN if [ -f requirements.lock ]; then \
      pip install --no-cache-dir --require-hashes -r requirements.lock && pip install --no-cache-dir --no-deps .; \
    else pip install --no-cache-dir .; fi \
 && mkdir -p /app/brand
COPY src/athena/web/static/owl.svg /app/brand/athena.svg

USER agentwebui
ENV HOST=0.0.0.0 PORT=3000 DATA_DIR=/data WORKSPACE_DIR=/work FILES_ROOTS=/work AWL_ENV_FILE=/app/.env \
    ATHENA_CONFIG=/config/athena.yaml ATHENA_DATABASE_URL=sqlite:////athena-data/athena.db
EXPOSE 3000
HEALTHCHECK --interval=30s --timeout=5s CMD curl -fsS http://127.0.0.1:3000/api/health || exit 1
CMD ["agentwebui"]
