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

- **Agent WebUI and the browser.** `athena serve` speaks the chat protocol of Agent WebUI and Pydantic AI's chat UI: `/api/chat` streams the Vercel AI SDK protocol, and `/api/configure` and `/api/health` sit alongside it. `/chat` opens that UI in your browser. L3+ tool calls become Approve/Deny cards that resume the same run. AG-UI is at `/api/ag-ui`. See [docs/WEBUI.md](docs/WEBUI.md).
- **ACP (Agent Client Protocol).** `athena acp` makes Athena an agent you can run inside Zed, JetBrains, or any ACP client. Ask it questions, have it work a case, or approve drafts from your editor. Privileged tool calls show up as ACP permission prompts, and MCP servers your client attaches become Athena tools. See [docs/ACP.md](docs/ACP.md).
- **MCP.** Any MCP server (your hosting control plane, Intercom, Linear, Zendesk, Slack, …) plugs in as a set of Athena tools. Each server gets an autonomy level and an optional tool allowlist. In the other direction, `athena mcp-serve` exposes Athena's own tools, still behind the autonomy gate, to Claude Desktop, Claude Code, Codex, or Cursor.
- **Built-in connectors.** FreeScout (API or freescout-mcp), Chatwoot, Crisp, email (IMAP/SMTP), Telegram (alerts plus one-tap approvals), GitHub (issues, PRs, releases), Uptime Kuma, Prometheus Alertmanager, generic JSON alerts, RSS/Atom (WordPress.org forums, Reddit, advisories), page-change watching, ElevenLabs voice (post-call webhooks, mid-call tools, and natural voices for the chat's read aloud, voice mode and dictation), Slack/Mattermost/Discord webhooks, and manual intake for sources with no permitted API, such as Facebook Groups. See [docs/CONNECTORS.md](docs/CONNECTORS.md).

## Autonomy levels

Enforced in `dispatch.py` and `tools.py` at the point of execution. Prompts are not the security boundary.

| Level | Examples | Default policy |
|---|---|---|
| L0 | read cases, search knowledge, list incidents | automatic |
| L1 | read-only diagnostics, internal notes, drafting | automatic |
| L2 | templated acknowledgments, engineering tickets, team notices | automatic by policy |
| L3 | individual customer and community replies | one reviewer approves the exact revision |
| L4 | restarts, production config changes (connector or MCP tools) | reviewer cleared for L4 |
| L5 | deletion, credential rotation, destructive restores | with the pager, Athena pages a person, who approves; without it, two different reviewers |

## Quick start (local)

```bash
git clone git@github.com:mahmudurrahmanlabib/athena.git && cd athena
pipx install --editable .         # puts `athena` on your PATH (or: python3 -m venv .venv && pip install -e ".[dev]")

athena init                       # sets up ~/.athena: athena.yaml, .env with fresh tokens, the database
                                  # then add ANTHROPIC_API_KEY to ~/.athena/.env, or pick another model.provider
athena demo                       # a sample ticket, 3 correlated alerts, 1 knowledge entry
athena                            # the terminal UI, in the style of Claude Code
athena serve                      # console at http://localhost:8088 and chat at /chat (user: lead, password: ATHENA_LEAD_TOKEN in ~/.athena/.env)
```

Like `claude` and `codex`, Athena lives in a home directory, `~/.athena` (set `ATHENA_HOME` to move it), so `athena` works from any directory. It reads `.env` from next to `athena.yaml`, so nothing needs exporting. A `./athena.yaml` in the current directory, or `ATHENA_CONFIG`, takes precedence, for a project checkout or a deployment.

In the terminal UI, ask anything, or type `/` for the command menu: `/inbox`, `/approvals`, `/approve <draft>`, `/case <id>`, `/work <id>`, `/tick`, `/briefing`, `/status`, `/clear`, `/help`, and `/exit`. Draft and case ids are suggested as you type. L3+ tool calls ask for permission in place, Esc interrupts, and messages typed while Athena works are queued. Approvals are made as the reviewer marked `acp: true`. `ATHENA_TUI=plain` gives the line-by-line session. Piped input gets a one-shot answer: `echo "what's stuck?" | athena`.

To use OpenRouter, OpenAI, a local model through Ollama, or your Claude Code or Codex login instead, set `model.provider` in `~/.athena/athena.yaml`. See [Models and API keys](#models-and-api-keys).

Other commands: `athena ask "what's stuck right now?"`, `athena tick`, `athena kb add ./docs --product hosting`, `athena doctor`, `athena acp`.

New here? Follow [Try it: a guided tour](#try-it-a-guided-tour).

## Try it: a guided tour

Ten minutes, all local: the terminal UI first, then the browser chat.

### 1. Install and check

```bash
cd athena
pipx install --editable . --force   # --force also picks up new dependencies after a pull
athena init                         # first time only: ~/.athena with athena.yaml, .env, and the database
athena doctor                       # should end with "Ready."
athena demo                         # a sample ticket, 3 correlated alerts, 1 knowledge entry
athena
```

You don't need an API key to try it. Set `model.provider: claude-code` (or `codex`) in `~/.athena/athena.yaml`, and Athena uses the CLI you're already signed in to.

### 2. What you'll see

`athena` first prints Athena's banner, the same kind of big-text wordmark Hermes opens with. Above it is Athena's picture: a real image in iTerm2, kitty, Ghostty, WezTerm, and Warp, braille dots elsewhere. Then the session starts:

```
 █████╗ ████████╗██╗  ██╗███████╗███╗   ██╗ █████╗
██╔══██╗╚══██╔══╝██║  ██║██╔════╝████╗  ██║██╔══██╗
███████║   ██║   ███████║█████╗  ██╔██╗ ██║███████║
██╔══██║   ██║   ██╔══██║██╔══╝  ██║╚██╗██║██╔══██║
██║  ██║   ██║   ██║  ██║███████╗██║ ╚████║██║  ██║
╚═╝  ╚═╝   ╚═╝   ╚═╝  ╚═╝╚══════╝╚═╝  ╚═══╝╚═╝  ╚═╝

╭──────────────────────────────────────────────────────────╮
│ ✻ Athena 0.1.0  your support desk, in a terminal         │
│                                                          │
│   model   anthropic · claude-opus-5-5                    │
│   config  ~/.athena/athena.yaml                          │
│   desk    1 need attention · 1 draft waiting             │
│                                                          │
│   /help for commands · esc to interrupt · ctrl-d to exit │
╰──────────────────────────────────────────────────────────╯

› refund the double charge on A-1042

⏺ Let me check the open incidents first.

⏺ list_incidents()
  ⎿  0 results

⏺ refund(order: A-1042, reason: double charge)
╭──────────────────────────────────────────────────────────────────────────╮
│ Athena wants to run refund (L3)                                          │
│   order: A-1042                                                          │
│   reason: double charge                                                  │
│                                                                          │
│ Allow it?                                                                │
│ ❯ 1. Yes                                                                 │
│   2. No, and tell Athena not to (esc)                                    │
╰──────────────────────────────────────────────────────────────────────────╯
  ↑↓ to choose · ⏎ to confirm · esc to decline   claude-opus-5-5 · 1 need attention · 1 waiting
```

- Answers render as Markdown. Tool calls show as `⏺ name(args)` with a one-line `⎿ result`.
- While Athena works, a spinner sits above the input: `✻ Investigating… (8s · esc to interrupt)`.
- The bottom line shows the model, cases needing attention, and drafts waiting.
- Typing `/` opens the command menu under the input:

```
› /appro
────────────────────────────────────────────────
  /approvals                    Drafts waiting for approval
  /approve draft_id revision hash  Approve a draft as the operator
```

`ATHENA_BANNER=off` hides the banner (`text` or `image` forces a form). `NO_COLOR` drops the colours. `ATHENA_TUI=plain` gives the line-by-line session instead.

### 3. Things to type

| Type | What happens |
|---|---|
| `/status` | model, config, operator, connectors, tools |
| `/` | the command menu: ↑↓ or Tab to move, Enter to run |
| `what needs my attention right now?` | the spinner, `⏺ list_cases(…)` / `⎿ …` tool lines, and a Markdown answer |
| `/inbox` | the attention queue, straight from the database, with no model involved |
| `investigate the backup ticket and draft a reply to Priya` | knowledge search and case updates, ending with "Waiting for approval: drf_…" |
| `/approvals` | the draft Athena just wrote |
| `/reject ` then Enter, pick the draft, then type `make it shorter` | the draft goes back to Athena with your note |
| `/tick` | one proactive cycle: Athena reworks the rejected draft |
| `/case ` then Enter | case ids are suggested; pick the backup ticket |
| `are the three site alerts one incident or three?` | how Athena correlated the alerts into one incident |

| Key | Does |
|---|---|
| Esc | interrupt a reply (twice to force) · decline a permission prompt |
| Enter while Athena works | queue the message; it's sent when the reply finishes |
| `⌥⏎`, Ctrl-J, or `\` then Enter | new line |
| ↑ / → | history / take the ghost-text suggestion |
| Ctrl-C | interrupt, clear the line, or (twice) exit |
| Ctrl-D | exit |

A few notes:

- **Demo drafts:** use `/reject`, not `/approve`. Approving sends a draft through its case's channel.
- **The permission box:** it appears for L3+ tools from connectors or MCP servers (Athena's built-in tools stop at L2). It also needs a provider that runs Athena's own tool loop: `anthropic`, `openrouter`, or `openai`. With `claude-code` and `codex`, those calls become drafts, which you handle with `/approvals`.
- **Speed:** `claude-code` and `codex` start their CLI for every run, so replies take a few seconds to begin.

### 4. The browser chat

```bash
athena serve
grep ATHENA_LEAD_TOKEN ~/.athena/.env   # your password
```

Open http://localhost:8088/chat and sign in as `lead`. This is Pydantic AI's chat UI, the same protocol Agent WebUI speaks. It streams answers and tool calls, and an L3+ tool call becomes an **Approve / Deny** card that resumes the same run. The console (Inbox, Approvals, Knowledge) is at http://localhost:8088. See [docs/WEBUI.md](docs/WEBUI.md) for Agent WebUI, AG-UI, and curl.

### 5. Laptop or server?

| Where | Run | Good for |
|---|---|---|
| Your laptop | `athena` and `athena serve` | trying it, a one-person desk |
| A server | `athena serve` under Docker Compose behind TLS ([Deploy on a VPS](#deploy-on-a-vps)) | the always-on loop, webhooks, the console, and `/chat` for the team from anywhere |
| The server's desk from a terminal | `ssh you@server`, then `athena`, or `docker compose exec -it athena athena` | the terminal UI on the shared database |

The terminal UI runs Athena in its own process, using the `athena.yaml` and database on the machine you start it on. It doesn't connect to a remote server, so to use it on a team desk, open it on the server itself. Running it beside `athena serve` there is fine.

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
  web/            webhooks, JSON API, approval console, browser chat (Vercel AI SDK, AG-UI), voice tools
  tui.py          the terminal UI
  skills/         Athena's operating principles and its ten hats
```

## Development

```bash
pip install -e ".[dev]"
pytest            # about 1,400 tests across both packages (webui/ has its own), SQLite, no network or API key needed
ruff check src tests
```

## Status

v0.1 covers the brief's MVP: one ticket provider and more, investigation, shared knowledge, approvals over web, Telegram, and ACP, idempotent dispatch, case persistence, monitoring with correlation, engineering escalation, two follow-ups, reporting, and reviewed knowledge extraction. [docs/ROADMAP.md](docs/ROADMAP.md) maps the rest of the brief: pgvector retrieval, live meeting attendance, and autonomous remediation behind L4 approvals.
