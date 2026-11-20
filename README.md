![Athena: Agentic Technical Helpdesk with Evolutionary Neural Automation](docs/images/athena-banner.jpg)

# Athena

**One agent that does the work of an entire support crew. Humans approve what goes out.**

Athena is a self-hosted, proactive support agent. It watches your helpdesk, chat, email, monitors, releases, community forums, and web pages. It triages and investigates what it finds, drafts accurate replies, files engineering issues, chases updates, verifies fixes, runs follow-ups, and records what it learned. It runs on a $5 VPS or on your laptop.

It is a single agent, not ten. The brief that inspired it described a triage agent, an investigator, a customer-care writer, a monitoring agent, a developer liaison, a knowledge manager, a community watcher, a web-change analyst, a voice agent, and a meeting coordinator. Athena plays every one of those roles as a *hat* it puts on when a task calls for it, sharing one memory, one case record, and one set of guardrails.

```
            ┌──────────── signals ─────────────┐
 FreeScout · Chatwoot · Crisp · Email · Telegram · GitHub · Uptime Kuma · Alertmanager
 RSS/Reddit/WordPress.org · page watches · ElevenLabs calls · manual intake
            └───────────────┬──────────────────┘
                            ▼
   Intake: normalize → dedupe → link to case / correlate into incident
                            ▼
   Supervisor (deterministic, no LLM): SLAs · follow-ups · stalls · retries
                            ▼
   Athena (Claude) wears the right hat: triage → investigate → draft → escalate
          │ tools gated by autonomy level (L0–L5), enforced in code
          ▼
   Drafts ─► human approval (web console · Telegram · ACP client) ─► idempotent delivery
```

## What it does on its own

The complete list is in [docs/FEATURES.md](docs/FEATURES.md).


| | |
|---|---|
| **Notices first** | Monitor alerts are correlated into one incident per root cause (20 sites down after one deploy is one incident, not 20 tickets). Athena checks from outside, scopes the blast radius, and prepares customer notices. |
| **Answers with evidence** | Searches verified knowledge and past resolutions, runs read-only diagnostics (HTTP, DNS, TLS), and labels every finding *Confirmed* or *Suspected*. Cites knowledge entries by id. |
| **Never sends on its own** | Individual customer messages are drafts until a reviewer approves the *exact revision*. Sending is idempotent, so retries and double clicks never produce duplicates. |
| **Chases engineering** | Files structured issues and tracks them through open → merged → released → deployed → verified, and nudges when an update is overdue. |
| **Follows through** | After a verified resolution, sends follow-ups at 24 h and 72 h (through approval), then auto-closes and records the lesson. A customer reply at any point cancels stale follow-ups and drafts. |
| **Keeps working when the model can't** | The supervisor is plain code. Without model access, SLAs, follow-ups, alerts, and approvals keep running and humans are paged. |
| **Learns, carefully** | Turns resolved cases into *proposed* knowledge that a human verifies before it becomes official. |

## Connects to everything

- **ACP (Agent Client Protocol).** `athena acp` makes Athena an agent you can run inside Zed, JetBrains, or any ACP client. Ask it questions, have it work a case, or approve drafts from your editor. Privileged tool calls show up as ACP permission prompts, and MCP servers your client attaches become Athena tools. See [docs/ACP.md](docs/ACP.md).
- **MCP.** Any MCP server (your hosting control plane, Intercom, Linear, Zendesk, Slack, …) plugs in as a set of Athena tools. Each server gets an autonomy level and an optional tool allowlist. In the other direction, `athena mcp-serve` exposes Athena's own tools, still behind the autonomy gate, to Claude Desktop, Claude Code, Codex, or Cursor.
- **FlyWP.** [plugins/flywp](plugins/flywp/README.md) is a Claude Code plugin and a standalone MCP server for the FlyWP API. It covers servers, sites, backups, domains, SSL, git deploys, site config, monitoring, and scaling, with typed confirmation on deletes and restores. Install it in Claude Code with `/plugin install flywp --marketplace mahmudurrahmanlabib/athena`, or attach the same server to Athena as a read-only entry plus a gated actions entry.
- **Built-in connectors.** FreeScout (API or freescout-mcp), Chatwoot, Crisp, email (IMAP/SMTP), Telegram (alerts plus one-tap approvals), GitHub (issues, PRs, releases), Uptime Kuma, Prometheus Alertmanager, generic JSON alerts, RSS/Atom (WordPress.org forums, Reddit, advisories), page-change watching, ElevenLabs voice (post-call webhooks and mid-call tools), Slack/Mattermost/Discord webhooks, and manual intake for sources with no permitted API, such as Facebook Groups. See [docs/CONNECTORS.md](docs/CONNECTORS.md).

## Autonomy levels

Enforced in `dispatch.py` and `tools.py` at the point of execution. Prompts are not the security boundary.

| Level | Examples | Default policy |
|---|---|---|
| L0 | read cases, search knowledge, list incidents | automatic |
| L1 | read-only diagnostics, internal notes, drafting | automatic |
| L2 | templated acknowledgments, engineering tickets, team notices | automatic by policy |
| L3 | individual customer and community replies | one reviewer approves the exact revision |
| L4 | restarts, production config changes (connector or MCP tools) | reviewer cleared for L4 |
| L5 | deletion, credential rotation, destructive restores | two different reviewers |

## Quick start (local)

```bash
git clone git@github.com:mahmudurrahmanlabib/athena.git && cd athena
pipx install --editable .         # puts `athena` on your PATH (or: python3 -m venv .venv && pip install -e ".[dev]")

athena init                       # sets up ~/.athena: athena.yaml, .env with fresh tokens, the database
                                  # then add ANTHROPIC_API_KEY to ~/.athena/.env, or pick another model.provider
athena demo                       # a sample ticket, 3 correlated alerts, 1 knowledge entry
athena                            # talk to Athena in any terminal, like `claude` or `codex`
athena serve                      # console at http://localhost:8088 (user: lead, password: ATHENA_LEAD_TOKEN in ~/.athena/.env)
```

Like `claude` and `codex`, Athena lives in a home directory, `~/.athena` (set `ATHENA_HOME` to move it), so `athena` works from any directory. It reads `.env` from next to `athena.yaml`, so nothing needs exporting. A `./athena.yaml` in the current directory, or `ATHENA_CONFIG`, takes precedence, for a project checkout or a deployment.

In a session, ask anything, or use `/inbox`, `/approvals`, `/approve <draft>`, `/case <id>`, `/work <id>`, `/tick`, `/briefing`, `/clear`, `/help`, and `/exit`. Approvals are made as the reviewer marked `acp: true`. Piped input gets a one-shot answer: `echo "what's stuck?" | athena`.

To use OpenRouter, OpenAI, a local model through Ollama, or your Claude Code or Codex login instead, set `model.provider` in `~/.athena/athena.yaml`. See [Models and API keys](#models-and-api-keys).

Other commands: `athena ask "what's stuck right now?"`, `athena tick`, `athena kb add ./docs --product hosting`, `athena doctor`, `athena acp`.

## Deploy on a VPS

```bash
cp .env.example .env               # fill in secrets
cp src/athena/example_config.yaml athena.yaml   # enable your connectors
docker compose up -d --build
```

SQLite is the default; add `--profile postgres` and set `database_url` for PostgreSQL. Put the console behind your reverse proxy with TLS. [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) covers Caddy, systemd, and webhook URLs.

## Models and API keys

Athena runs on Claude (`claude-opus-5-5`) through the official Anthropic SDK by default. Set `model.provider` in `athena.yaml` to use another:

| provider | Runs on | Credentials |
|---|---|---|
| `anthropic` (default) | Claude API | `ANTHROPIC_API_KEY` or `ant auth login` |
| `openrouter` | any OpenRouter model with tool calling | `OPENROUTER_API_KEY` |
| `openai` | OpenAI or any compatible endpoint (Ollama, vLLM, LM Studio, Groq, …) | `OPENAI_API_KEY` (optional for local) |
| `claude-code` | the Claude Code CLI, headless | your `claude` login (Pro/Max plan or API key) |
| `codex` | the Codex CLI, headless | your `codex` login (ChatGPT plan or API key) |

The autonomy gate, approvals, and audit trail work the same on every provider. With `anthropic`, Athena also uses adaptive thinking, an explicit `effort`, prompt caching (the tool list is sorted, so the prefix stays byte-stable), and server-side refusal fallback. Every run is recorded in `agent_runs` with token counts, and each case is limited to 6 runs per hour, so a runaway loop can't drain your budget or plan limits. `claude-code` and `codex` are for running your own desk on your own subscription; use an API key for a team desk or production. [docs/PROVIDERS.md](docs/PROVIDERS.md) covers setup, feature differences, and terms.

## Layout

```
src/athena/
  runtime.py      wiring + the proactive loop
  brain.py        agent runs (append-only history, cancel, usage accounting), delegated to a provider
  providers/      anthropic · openai-compatible (OpenRouter, OpenAI, Ollama) · claude-code · codex
  tools.py        built-in tools + the autonomy gate
  dispatch.py     drafts, approvals bound to revision + hash, idempotent delivery
  supervisor.py   deterministic follow-ups, SLAs, stalls, stuck deliveries
  events.py       event contract, intake, dedupe, incident correlation
  knowledge.py    tenant-scoped, sourced knowledge with FTS search and a review gate
  acp/            Agent Client Protocol server
  connectors/     support-tool connectors + MCP bridge
  web/            webhooks, JSON API, approval console, voice tools
  skills/         Athena's operating principles and its ten hats
plugins/flywp/    Claude Code plugin + MCP server for the FlyWP API (marketplace: .claude-plugin/)
```

## Development

```bash
pip install -e ".[dev]"
pytest            # 59 tests, SQLite, no network or API key needed
ruff check src tests plugins
```

## Status

v0.1 covers the brief's MVP: one ticket provider and more, investigation, shared knowledge, approvals over web, Telegram, and ACP, idempotent dispatch, case persistence, monitoring with correlation, engineering escalation, two follow-ups, reporting, and reviewed knowledge extraction. [docs/ROADMAP.md](docs/ROADMAP.md) maps the rest of the brief: pgvector retrieval, live meeting attendance, and autonomous remediation behind L4 approvals.
