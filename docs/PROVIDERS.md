# Models and providers

Athena reaches a model through a *provider*, set with `model.provider` in `athena.yaml`. The three API providers run Athena's own tool loop in-process. The two CLI providers run a vendor's agent CLI headless and give it Athena's tools over MCP. Whichever you pick, every tool call passes through Athena's autonomy gate, L3+ actions wait for a human, every call is audited, and each case is capped at 6 runs per hour.

## Which should I use?

| Situation | Provider |
|---|---|
| Production, a team desk serving customers, or you distribute Athena | `anthropic` with an API key |
| One key for many models, or routing routine work to cheaper models | `openrouter` |
| Fully local or offline: nothing leaves the machine | `openai` pointed at Ollama |
| A personal desk on your existing Claude Pro or Max plan | `claude-code` |
| A personal desk on your existing ChatGPT plan | `codex` |

## Providers

| provider | What it calls | Auth | Default model |
|---|---|---|---|
| `anthropic` (default) | Claude API through the official Anthropic Python SDK; Athena's tool loop | `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, or an `ant auth login` profile | `claude-opus-5-5` |
| `openrouter` | OpenRouter Chat Completions (OpenAI format) with tool calling; Athena's tool loop | `OPENROUTER_API_KEY` | `anthropic/claude-opus-5.5` |
| `openai` | Any OpenAI-compatible Chat Completions endpoint: OpenAI, Ollama, vLLM, LM Studio, Groq, Together…; Athena's tool loop | `OPENAI_API_KEY` (optional for local endpoints) | none: `name` is required |
| `claude-code` | The Claude Code CLI, headless; Claude Code runs the loop with Athena's tools over MCP | whatever `claude` is signed in with: a Pro/Max plan or `ANTHROPIC_API_KEY` | Claude Code's default |
| `codex` | The Codex CLI, headless; Codex runs the loop with Athena's tools over MCP | whatever `codex` is signed in with: a ChatGPT plan or an API key | Codex's default |

## Configuration

```yaml
model:
  provider: anthropic      # anthropic | openrouter | openai | claude-code | codex
  name: claude-opus-5-5    # provider-specific model id; omit to use the provider default
  effort: high             # low | medium | high | xhigh | max (see "Effort" below)
  max_tokens: 16000
  max_turns: 30
  fallbacks: true          # anthropic only: server-side refusal fallback
  show_thinking: true      # stream reasoning to ACP clients where the provider exposes it
  api_key_env: null        # read the key from this env var instead of the provider's default
  base_url: null           # anthropic: gateway URL; openai: default https://api.openai.com/v1; openrouter: default https://openrouter.ai/api/v1
  cli_path: null           # claude-code / codex binary (default: found on PATH)
  timeout_seconds: 900     # max wall time per run for CLI providers
```

Keys stay in the environment. `api_key_env` names a variable; it never holds the key. Switching providers changes nothing else: policy, reviewers, connectors, and the database stay as they are.

**Effort** maps per provider:

| Provider | Sent as |
|---|---|
| `anthropic` | `output_config.effort`, all five levels |
| `openrouter` | `reasoning.effort`; `xhigh` and `max` become `high` |
| `openai`, at api.openai.com | `reasoning_effort`; `xhigh` and `max` become `high` |
| `openai`, at other endpoints | not sent |
| `claude-code`, `codex` | not sent; the CLI's own default applies |

## Several models

`model` is the default: the proactive loop always runs on it, and chats start on it. List more under `models`, and operators can switch between them per conversation from an ACP client's model menu. Agent WebUI shows the menu in its agent bar, grouped by provider.

```yaml
model:
  id: sonnet                       # the default model's id is "default" unless you name it
  label: Claude Sonnet 5.5 (OpenRouter)
  provider: openrouter
  name: anthropic/claude-sonnet-5.5
models:
  - {id: haiku, label: Claude Haiku 5.5 (OpenRouter), name: anthropic/claude-haiku-5.5}
  - {id: gpt-luna, label: GPT-6 Luna (OpenRouter), name: openai/gpt-6-luna}
  - {id: my-opus, label: Claude Opus 5.5 (my Claude account), provider: claude-code, name: claude-opus-5-5}
```

- Fields a choice leaves out come from `model`. A choice on another provider doesn't inherit `name`, `base_url`, or `api_key_env`, which belong to the default's provider.
- Ids must be unique, and a typo in a field name is an error.
- Each conversation keeps its history in its model's own format. When an operator switches models, the next model gets the conversation so far as text, without the earlier tool calls.
- `agent_runs.model` records which provider and model did each run. `GET /api/usage` sums runs and tokens by model.
- A model that can't run (no key, CLI not signed in) still shows in the menu, marked unavailable with the reason.

## Setup

Each setup ends with `athena doctor`. It reports the active provider and whether it found credentials (API providers) or the CLI and its login (CLI providers).

### anthropic

```bash
export ANTHROPIC_API_KEY=sk-ant-...   # or ANTHROPIC_AUTH_TOKEN, or `ant auth login`
athena doctor
```

```yaml
model:
  provider: anthropic
  name: claude-opus-5-5
  effort: high
```

Athena uses adaptive thinking, the configured `effort`, explicit prompt caching (the tool list is sorted, so the prefix stays byte-stable), and server-side refusal fallback. To go through an LLM gateway, set `base_url` to the gateway URL.

### openrouter

```bash
export OPENROUTER_API_KEY=sk-or-...
athena doctor
```

```yaml
model:
  provider: openrouter
  name: anthropic/claude-sonnet-5.5   # any slug from openrouter.ai/models
  effort: medium                      # sent as OpenRouter's reasoning effort
```

Any slug works (`anthropic/claude-opus-5.5`, `openai/gpt-6.1-sol`, …) as long as the model supports tool calling. Billing is per token through your OpenRouter account.

### openai: OpenAI, Ollama, and other compatible endpoints

`name` is required for this provider.

```bash
export OPENAI_API_KEY=sk-...
athena doctor
```

```yaml
model:
  provider: openai
  name: gpt-6.1-sol
```

Fully local with Ollama (no key needed):

```bash
ollama pull qwen3:32b
athena doctor
```

```yaml
model:
  provider: openai
  name: qwen3:32b                       # any pulled model that supports tool calling
  base_url: http://localhost:11434/v1
```

Other endpoints take the same shape. Use `api_key_env` when the key lives in a different variable:

| Endpoint | `base_url` | Key |
|---|---|---|
| OpenAI | default | `OPENAI_API_KEY` |
| Ollama | `http://localhost:11434/v1` | none |
| vLLM | `http://localhost:8000/v1` | none, unless started with `--api-key` |
| LM Studio | `http://localhost:1234/v1` | none |
| Groq | `https://api.groq.com/openai/v1` | `api_key_env: GROQ_API_KEY` |
| Together | `https://api.together.xyz/v1` | `api_key_env: TOGETHER_API_KEY` |

### claude-code

Install the Claude Code CLI on the machine that runs Athena and sign in as the same OS user Athena runs as.

```bash
claude auth login      # Claude Pro/Max plan; or give the CLI an ANTHROPIC_API_KEY
claude auth status     # shows which login the CLI will use
athena doctor
```

```yaml
model:
  provider: claude-code
  name: sonnet           # optional: opus, sonnet, or a full model id
  timeout_seconds: 900
```

For each run, Athena starts `claude -p … --output-format stream-json` in an empty temporary directory with:

- every built-in tool disabled (`--tools ""`): no shell, file, or web access;
- only Athena's MCP server loaded (`--strict-mcp-config`), so your other MCP servers are ignored;
- Athena's prompt as the system prompt.

The stream-json events become the same text and tool-call updates that ACP clients and `athena ask` show.

#### Claude Code in Docker

Build the image with `AGENTS=claude` (`ATHENA_AGENTS=claude` in `.env` for the compose file) to add the `claude` CLI. A container has no Keychain or browser, so sign in with a long-lived token. On any machine where you're signed in to Claude Code, run `claude setup-token`, then put the token in `.env` as `CLAUDE_CODE_OAUTH_TOKEN`. On Linux, Athena marks `claude-code` models unavailable until it finds that token, `ANTHROPIC_API_KEY`, or `~/.claude/.credentials.json`.

### codex

Install the Codex CLI and sign in as the same OS user Athena runs as.

```bash
codex login                                            # ChatGPT plan
printenv OPENAI_API_KEY | codex login --with-api-key   # or an API key
codex login status
athena doctor
```

```yaml
model:
  provider: codex
  # name: ...            # optional; Codex's default otherwise
  timeout_seconds: 900
```

For each run, Athena starts `codex exec --json --ignore-user-config` with these settings:

- an empty temporary directory and a read-only sandbox;
- approvals off, and no inherited shell environment;
- only Athena's MCP server added, so your other Codex MCP servers and settings are ignored.

Codex normally asks before every MCP tool call. Athena's server is set to `default_tools_approval_mode = "approve"` because Athena's own gate makes that decision: L3+ calls become drafts. Codex's shell tool stays available inside the sandbox; see [Terms and safety](#terms-and-safety).

## How CLI providers get Athena's tools

`athena mcp-serve` runs Athena's toolbox as a stdio MCP server. During a CLI provider run, the CLI launches it as its only MCP server.

Athena gives that server an already-resolved copy of its config, including an absolute database URL. The copy is written to a private `0700` temp directory that is not the CLI's working directory, and it is deleted after the run. As a result, no secret appears on a command line, and the server works even when the CLI doesn't pass Athena's environment through. Case context travels in environment variables:

| Variable | Meaning |
|---|---|
| `ATHENA_CASE_ID` | the case being worked, if any |
| `ATHENA_INCIDENT_ID` | the incident being worked, if any |
| `ATHENA_ORIGIN` | what started the run: `proactive`, `acp`, `cli`, or `voice` (`mcp` when unset) |

Every tool call still goes through Athena's autonomy gate. L0–L2 run by policy, L3+ actions are queued as drafts for human approval exactly as with the API providers, and every call is audited.

### Using Athena's tools from your own MCP client

Any MCP client (Claude Desktop, interactive Claude Code, Codex, Cursor) can attach `athena mcp-serve` and use Athena's tools directly, under the same gate. `ATHENA_CONFIG` must point at the same `athena.yaml` your Athena uses, and `${VAR}` references in that file are read from the server's environment.

Claude Code:

```bash
claude mcp add athena -e ATHENA_CONFIG=/path/to/athena/athena.yaml -- athena mcp-serve
```

Codex, in `~/.codex/config.toml`:

```toml
[mcp_servers.athena]
command = "athena"
args = ["mcp-serve"]
env = { ATHENA_CONFIG = "/path/to/athena/athena.yaml" }
```

Claude Desktop (`claude_desktop_config.json`) and Cursor (`~/.cursor/mcp.json`):

```json
{
  "mcpServers": {
    "athena": {
      "command": "/path/to/athena/.venv/bin/athena",
      "args": ["mcp-serve"],
      "env": { "ATHENA_CONFIG": "/path/to/athena/athena.yaml" }
    }
  }
}
```

Desktop apps don't inherit your shell's `PATH`, so give the full path to the venv's `athena`. A relative `data_dir` such as `./data` resolves against the directory the client starts the server in, so use an absolute `data_dir` (or `database_url`) to keep everyone on the same database.

## Feature matrix

| Feature | `anthropic` | `openrouter` / `openai` | `claude-code` | `codex` |
|---|---|---|---|---|
| Athena autonomy gate and approvals | yes | yes | yes (inside the MCP server) | yes (inside the MCP server) |
| ACP permission prompts for L3+ | yes | yes | no: queued as drafts | no: queued as drafts |
| Streamed reasoning to ACP (`show_thinking`) | summaries | when the model returns reasoning | thinking blocks, when present | reasoning items, and a note for each shell command |
| Streamed tool calls and text to ACP/CLI | yes | yes | yes (from stream-json) | best-effort (from JSONL events) |
| Refusal fallback | yes | no | n/a | n/a |
| Prompt caching | explicit | provider-dependent | handled by Claude Code | handled by Codex |
| Token accounting in `agent_runs` | exact | from `usage` when returned | from result usage | from turn usage when reported |
| MCP servers an ACP client attaches to a session | yes | yes | not passed through | not passed through |
| Billing | per-token API | per-token via OpenRouter | your Claude plan's usage limits (or API, if the CLI uses a key) | your ChatGPT plan's limits (or API) |

## Terms and safety

- **Credentials.** Athena never reads, stores, or proxies Claude or ChatGPT subscription credentials. It only runs the official CLI that you signed in to yourself.
- **Claude subscriptions.** Anthropic's documentation says that, unless previously approved, third-party developers may not offer claude.ai login or rate limits in their products. `claude-code` is therefore for running your own Athena on your own subscription. For a team desk serving customers, for production, or if you distribute Athena, use `provider: anthropic` with an API key. Subscription usage limits apply and a busy desk can hit them; Athena's per-case cap (6 runs per hour) still applies.
- **ChatGPT plans.** The same pattern holds for `codex`. Your plan's limits apply, check OpenAI's terms for your plan, and prefer an API key for production.
- **Codex's shell tool.** It can't be fully disabled. Athena runs it read-only in an empty directory with no inherited environment, but it can still read any file the OS user can read. Run Athena under a dedicated user or in a container when you use `provider: codex`. Claude Code's built-in tools are fully disabled (`--tools ""`), so it can only call Athena's tools.
- **Local models.** `openai` with Ollama keeps all data on the machine, but tool-calling quality varies a lot by model. Use a model that handles tool calling well.

Tested with Claude Code 2.1.312 and Codex CLI 0.163.0. Both CLIs change quickly; if a run fails right after you upgrade one, run `athena doctor`, then try a one-line `athena ask`.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `athena doctor` reports no credentials; the log says supervisor-only | Athena keeps running without a model: cases are still tracked, SLAs and follow-ups run, and humans are paged. Set the provider's key variable (or `api_key_env`), or sign the CLI in. |
| CLI not found | Install it, or set `model.cli_path` to the binary. Services started by systemd or Docker don't see your shell's `PATH`. |
| Claude Code not logged in | Run `claude auth login` as the OS user Athena runs as, then check `claude auth status`. |
| Codex not logged in | Run `codex login` (or `codex login --with-api-key`) as the OS user Athena runs as, then check `codex login status`. |
| CLI runs are cut off | A run hit `timeout_seconds` (default 900). Raise it. |
| OpenRouter returns 404 for the model | The slug is wrong or retired. Copy it exactly from openrouter.ai/models, e.g. `anthropic/claude-sonnet-5.5`. |
| A local model answers without calling tools, or prints tool JSON as text | The model doesn't handle tool calling well. Pick one that supports tools (Ollama tags them `tools`). |
| `provider: openai` with no `name` | Set `model.name`; this provider has no default. |
