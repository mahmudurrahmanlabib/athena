# Models and providers

Athena reaches a model through a *provider*, set with `model.provider` in `athena.yaml`. The three API providers run Athena's own tool loop in-process. The two CLI providers run a vendor's agent CLI headless and give it Athena's tools over MCP. Whichever you pick, every tool call passes through Athena's autonomy gate, L3+ actions wait for a human, every call is audited, and each case is capped at 6 runs per hour.

## Which should I use?

| Situation | Provider |
|---|---|
| Production, a team desk serving customers, or you distribute Athena | `anthropic` with an API key |
| One key for many models, or routing routine work to cheaper models | `openrouter` |
| Fully local or offline: nothing leaves the machine | `openai` pointed at Ollama |
| Each person chats with Athena on their own Claude Pro or Max plan | `claude-code`, connected per person ([Each person's own AI](#each-persons-own-ai)) |
| Each person chats with Athena on their own ChatGPT plan (or OpenAI key) | `codex`, connected per person ([Each person's own AI](#each-persons-own-ai)) |

## Providers

| provider | What it calls | Auth | Default model |
|---|---|---|---|
| `anthropic` (default) | Claude API through the official Anthropic Python SDK; Athena's tool loop | `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, or an `ant auth login` profile | `claude-opus-5-5` |
| `openrouter` | OpenRouter Chat Completions (OpenAI format) with tool calling; Athena's tool loop | `OPENROUTER_API_KEY` | `anthropic/claude-opus-5.5` |
| `openai` | Any OpenAI-compatible Chat Completions endpoint: OpenAI, Ollama, vLLM, LM Studio, Groq, Together…; Athena's tool loop | `OPENAI_API_KEY` (optional for local endpoints) | none: `name` is required |
| `claude-code` | The Claude Code CLI, headless; Claude Code runs the loop with Athena's tools over MCP | each person's own token (`claude setup-token`), for their own chats; as the team's model, whatever the server's `claude` is signed in with | Claude Code's default |
| `codex` | The Codex CLI, headless; Codex runs the loop with Athena's tools over MCP | each person's own ChatGPT sign-in or OpenAI key, for their own chats; as the team's model, whatever the server's `codex` is signed in with | Codex's default |

The team's model (`model` in athena.yaml, or Settings → Background → Team AI) runs background work and answers people who haven't connected their own AI. Claude Code and Codex are meant to be **each person's own**: see below.

## Each person's own AI

Each person connects their own Claude Code (with their Claude Pro or Max plan) or Codex (with their ChatGPT plan, or an OpenAI API key) in **Connect your AI**: the console page `/account/ai`, shown inside the chat app at `#/athena/settings?p=/account/ai`, in the chat app's account menu, and as a support agent's onboarding step (`/welcome/claude`). The Admin doesn't provide one login for everyone.

**Which ones people may connect** is an Admin's choice (Settings → Background → Team AI, under "Which AI people may connect themselves"; `ai_connections.set_allowed`). Both are allowed by default. Turning one off stops every connection to it from being used at once (chats fall back to the team's AI); people can still disconnect what they had.

**Hiding one nobody uses.** Hiding only takes a provider out of lists (*Your AI*, the chat app's model menu) and out of "not set up" reminders. Nothing is disconnected, no key is deleted, and chats that use it keep working.

- **For everyone**: an Admin picks **Hidden** in the same place. **Off** is the stronger choice: it also stops the connections people have.
- **For yourself**: **Hide** on the card in *Your AI*. It moves to **Hidden** at the bottom of the same page, with **Show again**. What an Admin hid, only an Admin can show again.
- **The chat app's own model providers and agents** (from `.env`): **Hide** in Settings → Providers and agents, for you, in this browser. To take one away for everyone, comment out its lines in `.env`.

**Connecting:**

- **Claude Code.** On their own computer the person runs `claude setup-token` (it needs Claude Code there and a Claude Pro or Max plan), signs in, and pastes the long-lived token it prints (it starts with `sk-ant-oat`). Athena checks it with a one-line `claude -p` run.
- **Codex, Sign in with ChatGPT.** Athena runs `codex login --device-auth` for that person in the background and shows the link (`https://auth.openai.com/codex/device`) and the one-time code. The page notices when they've signed in (`codex login status`); the code expires after 15 minutes.
- **Codex, OpenAI API key.** The key is piped to `codex login --with-api-key`.

**What's stored where:**

| What | Where | How |
|---|---|---|
| Claude Code token | `ai_connections.secret` (one row per person and AI, migration 0801) | encrypted with the server key (`ATHENA_SECRET_KEY`), like connector secrets |
| OpenAI API key | `ai_connections.secret`, and Codex's own `auth.json` | encrypted in the database; Codex's file is mode 600 |
| ChatGPT sign-in | Codex's own `auth.json` in the person's `CODEX_HOME` | Codex keeps and refreshes it; mode 600 |
| The person's folders | `<data_dir>/ai/<user id>/claude` (`CLAUDE_CONFIG_DIR`) and `…/codex` (`CODEX_HOME`) | mode 700, created empty; removed on Disconnect |
| Their choice for chats | key-value store `ai.preferred` | `claude-code`, `codex` or `team` |
| Status | `ai_connections.status`, `detail`, `checked_at` | Connected · checked 2 min ago / Not connected / Problem: what the CLI said |

Tokens are never shown back, not even in part, on any page or in any API answer. An Admin sees on People (`/settings/users/<id>`) which AI each person connected and whether it works, never the secret.

**Which runs use it:** only that person's own work. What they start themselves: their own chats (the chat app, where `athena acp` hears who sent each message; the console's `/api/chat`; their "Hello Athena" DMs), and a draft they ask for with **Draft a reply** on a case; and, in the Background mode *Each owner's own AI*, drafts for the waiting tickets they own (below). A draft they ask for runs on the team's AI when it can run, else on the person's own Claude Code or Codex (`Athena.draft_for`), as them: their products only, and the draft waits for approval like any other. In the chat app a person's chats run **only** on their own AI (round 8): the chat app names the person when a session opens, and the model menu then lists just **Claude Code** and **Codex** (model ids `personal:claude-code`, `personal:codex`, as the Admin allows them), never the team's models. A new chat starts on what the person chose under **Use for my chats** (the first AI they connect is chosen for them), else their connected Claude Code, else Codex. A chat set to a team model before (`sonnet`) moves to their own AI; picking a team model is refused in words. If they pick one they haven't connected, Athena answers with one line and the link to Connect your AI. Elsewhere (their DMs, the console's `/api/chat`) their own AI is used once connected, else the team's; with no team AI at all (supervisor only) and nothing connected, Athena says so and how to connect. An editor's ACP session (no person) lists the team's models only.

**Background work uses a personal connection only for that person's own tickets.** A person's AI only ever runs with that person's own sign-in, only for tickets they own, only while they allow it, and never more than their daily cap. This is the Background mode *Each owner's own AI*; an Admin chooses it in Settings → Background, and each person can switch it off for themselves (**Draft my waiting tickets on my AI**, on by default, and a daily limit, 30 by default, on Connect your AI). In that mode the proactive loop drafts each waiting ticket on its owner's own AI: the assignee, else whoever took it on, else the person Athena suggested for it (`assign.py`), else the owner of the inbox it came in on (the connector's `inbox_owner`, or for a FreeScout mailbox its `mailbox_owners` entry, mailbox id → person; a personal connector's owner counts too), who drafts it without being assigned. Someone whose access doesn't show them the ticket is passed over. A ticket nobody owns, or whose owner has no AI, has switched it off or reached the limit, waits. A background run that ends without a draft isn't repeated for that ticket until the customer writes again. One run per person at a time. A sign-in that stops working pauses that person's background drafts and tells them, once a day, until a Test or reconnect works. The supervisor, onboarding crawls, Setup's model test, incidents and every other mode run on the team's AI. In code: a `personal:` model runs only with a person's own sign-in (`ai_connections.run_env`), which only `Athena.ask` (their chat) and `Athena.draft_for` (their Draft a reply, and in that mode the loop's draft for a ticket they own) pass for that person; any other call is refused.

**Each run is isolated.** A run for person X gets `CLAUDE_CODE_OAUTH_TOKEN` (X's token) and `CLAUDE_CONFIG_DIR` (X's folder), or `CODEX_HOME` (X's folder), and the server's own AI sign-ins are removed from its environment (`ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_BASE_URL`, `CLAUDE_CODE_USE_BEDROCK`, `CLAUDE_CODE_USE_VERTEX`, `CLAUDE_CONFIG_DIR`, `OPENAI_API_KEY`, `CODEX_API_KEY`, `OPENAI_BASE_URL`, `CODEX_HOME`), so the server's own login is never used. Everything else is as described for each CLI below: no built-in tools for Claude Code, a read-only sandbox for Codex, only Athena's tools, the same L0–L5 gate under the person's own access.

**Usage.** Runs on a person's own AI are recorded as `personal:claude-code` / `personal:codex` in `agent_runs`. Their plan pays for them, so they don't count toward the background budget (Settings → Background); Usage lists them as "people's own plans".

**Installing the CLIs.** The `claude` and `codex` CLIs must be on the Athena server (people only bring their sign-in). Athena finds them through `$ATHENA_CLAUDE_CLI` / `$ATHENA_CODEX_CLI`, then any `cli_path` of a model with that provider, then `PATH`. In Docker, build with `AGENTS=claude,codex`. A card says so when its CLI is missing.

**Terms.** Anthropic's and OpenAI's terms govern using a personal Claude or ChatGPT subscription in a tool like this. Anthropic's documentation says that, unless previously approved, third-party developers may not offer claude.ai login or rate limits in their products; OpenAI has its own terms for each plan. Check them for how your team uses Athena before you allow personal connections; an OpenAI API key, or the team's model on an API key, avoids the question for that provider. Choosing this mode is the Admin's decision and responsibility under those terms.

### Antigravity: each person's own Google account

Antigravity (Google's `agy` CLI) is a third AI a person can connect, with their own Google account. It is only ever a person's own AI: `model.provider` can't name it, so it never runs the team's work.

- **Off until an Admin turns it on** (Settings → Background → Team AI, "Which AI people may connect themselves"). Check that Google's terms for Antigravity fit how your team uses Athena first.
- **Sign in with Google.** Athena runs `agy acp --login` on the server, in that person's own folder, and shows them the Google sign-in link. They sign in on their own computer; Antigravity's page then shows a code, which they paste back on Connect your AI (or paste that page's whole address). Athena passes the code to agy once and doesn't keep it. agy keeps the sign-in in `<data_dir>/ai/<user id>/antigravity/antigravity-acp/acp_token.json` (mode 600) and refreshes it; Athena only checks that the file is there. The sign-in counts as done once agy has written that file after this sign-in started, whatever agy's exit code; a file left from an earlier sign-in doesn't count. The sign-in expires after 15 minutes if no code comes back.
- **Each run** is one `agy acp` process speaking the Agent Client Protocol, with `GEMINI_HOME` set to the person's folder (and `AGY_ACP_FORCE_FILE_STORAGE=1`, so the sign-in stays in that folder and not in one keyring entry shared by everyone), an empty working folder and the run's time limit. The server's own Google keys and projects (`GEMINI_API_KEY`, `GOOGLE_API_KEY`, `GOOGLE_APPLICATION_CREDENTIALS`, `GOOGLE_CLOUD_PROJECT` and the like) are removed, so only the person's own sign-in can run.
- **Only Athena's tools.** For the run, the person's `config/mcp_config.json` lists Athena's MCP server and nothing else, and it is emptied again when the run ends; a `hooks.json` is deleted. agy runs in its `default` mode, where it asks before every action; a session in another mode is set back to `default`, and one that can't be is not run ("Antigravity started in a mode where it acts without asking first…"). Athena allows a call to one of Athena's own tools once (never "always allow"; if agy offers no once-only choice, the call is refused; the autonomy gate still decides, so L3+ actions become drafts) and refuses anything else: a command, a file, the web or another MCP server. agy reads and writes files in its own working folder without asking, so any other tool call it reports, asked or not, stops the run too; only agy thinking is let through. A refused request stops the run, and the person sees "Antigravity tried to use one of its own tools … so I stopped it", as with a Codex run that tries a command.
- **agy's own rules as a second lock.** Before every run Athena rewrites `antigravity-cli/settings.json` in the person's folder: `permissions` denies `command(*)`, `unsandboxed(*)`, `read_file(*)`, `write_file(*)`, `read_url(*)`, `execute_url(*)` and `download_url(*)`, asks about `mcp(athena/*)` and allows nothing; `toolPermission` is `request-review` and `agentMode` is `""` (default). An edit there lasts only until the next run.
- **One run at a time per person**, because agy reads that one folder's settings: a person's runs take turns (a lock file in their folder).
- **Test** sends one tiny turn with no tools. **Disconnect** deletes the folder, sign-in and all.
- Chats, Draft a reply and background drafts for their own tickets follow the same rules as Claude Code and Codex above: their own sign-in only, their switch and daily limit.
- The model and thinking level are agy's own choice for that account. A person's own AI is built from the team's model settings, so the team's `model.effort` is not passed on.
- Install `agy` on the Athena server; Athena finds it through `$ATHENA_ANTIGRAVITY_CLI`, then `PATH`.

<details><summary>For developers: the API</summary>

- `GET /api/me/ai`: allowed, `listed` (allowed and not hidden), each connection's state in words, `connected`, `use`, the team's AI. Never a secret. (The chat app's bridge allows this one GET.)
- `POST /api/me/ai/claude {token}`, `POST /api/me/ai/codex/key {key}`, `POST|GET /api/me/ai/codex/device`, `POST /api/me/ai/codex/cancel`, `POST|GET /api/me/ai/antigravity/login`, `POST /api/me/ai/antigravity/code {code}`, `POST /api/me/ai/antigravity/cancel`, `POST /api/me/ai/{claude-code|codex|antigravity}/test`, `POST /api/me/ai/{claude-code|codex}/disconnect`, `POST /api/me/ai/{claude-code|codex|antigravity}/hide` and `/show`, `POST /api/me/ai/use {use}`: JSON bodies only (a cross-site form can't send one), the signed-in person's own connections only.
- The console page posts forms with the CSRF token to the same actions under `/account/ai/…`.
- Code: `src/athena/ai_connections.py` (connect, test, disconnect, `status_for`, `preferred`, `run_env`, `for_chat`), `src/athena/web/personal_ai.py`, `templates/_ai_cards.html`.

</details>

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

`model` is the default: the proactive loop runs on it (unless [named models per task](#named-models-per-task) are on), and chats start on it. List more under `models`, and operators can switch between them per conversation from an ACP client's model menu. Agent WebUI shows the menu in its agent bar, grouped by provider.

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

### Named models per task (`routing:`)

With `features: {model_routing: true}` and a `routing:` block, Athena picks the model per job instead of always using `model` (`src/athena/model_router.py`). Jev judges, Claude writes, and the cheaper model goes first: Claude Sonnet 5.5 drafts, Claude Opus 5.5 takes heavy work and deep triage.

| Model | id under `models:` | `anthropic` name | `openrouter` name | Does |
|---|---|---|---|---|
| Claude Sonnet 5.5 | `sonnet` (`routing.draft`) | `claude-sonnet-5-5` | `anthropic/claude-sonnet-5.5` | drafts and replies, holding replies, knowledge answers adapted to a customer |
| Claude Opus 5.5 | `opus` (`routing.heavy`) | `claude-opus-5-5` | `anthropic/claude-opus-5.5` | incidents, long or complex cases, deep triage asked by Jev or a person |
| Jev | (`jev:`, not a `models:` entry) | | `~typesafe/jev-latest` | typed judgments only ([Jev on OpenRouter](#jev-on-openrouter)); never writes |

```yaml
model: {provider: anthropic, name: claude-opus-5-5}      # chat's default, and the fallback
models:
  - {id: sonnet, label: Claude Sonnet 5.5, name: claude-sonnet-5-5}
  - {id: opus, label: Claude Opus 5.5, name: claude-opus-5-5}
routing:
  draft: sonnet                 # an id from models: (or the main model's id)
  heavy: opus
  long_thread_messages: 12      # customer + team messages (internal notes not counted)
  heavy_severities: [sev1]
  incidents: true               # a case linked to an infrastructure incident
  many_tool_turns: 20           # tool calls in the case's last run
features: {model_routing: true}
```

The rules, in code:

| Task (callers pass it) | Model |
|---|---|
| `draft`, `reply`: the loop's run on a case, "Draft a reply" on the team's AI | `routing.draft`; `routing.heavy` when the case is heavy work |
| `holding`, `adapt`: a holding reply, a verified answer adapted to the customer | always `routing.draft` |
| `heavy`, `triage`: an incident run, the Brain's deep triage | always `routing.heavy` |

A case is heavy work when any of these holds: `deep_triage=True` from the caller, Jev's triage route says `deep` (`case.meta.route.model`, jev_triage.py), `case.meta.deep_triage` is set (a hook for a person's "deep triage" button; nothing sets it yet), the case is linked to an incident (`incidents`), its severity is in `heavy_severities`, it has `long_thread_messages` messages, or its last run used `many_tool_turns` tool calls.

- `routing.draft` and `routing.heavy` must be model ids, or the config fails to load.
- Without the flag or without `routing:`, every run is on `model` exactly as before.
- Never routed: a person's own AI (`personal:…`), Background's local model, chats (each person picks their model), and the claim checker (`verification.model`).
- A routed model that can't run (no key, marked down) falls back to the model the run would have used.
- With `verification.not_the_writer` on and no separate `verification.model`, a draft Opus wrote and Opus would check is "not verified": name a third model as the checker.
- `agent_runs.model` records the routed provider and model (`anthropic · claude-sonnet-5-5`); each routed run is audited as `model.routed` with its task, tier and reasons.
- Drafts from a routed run say which model wrote them: a chip on the console's draft ("Sonnet 5.5", "Opus 5.5") and a "Written by:" line on the Slack, Mattermost and Telegram approval cards.
- From code: `model_router.route(athena, task=..., case=..., deep_triage=...)` returns a `Choice` whose `model_id` goes to `Brain.run(model_id=...)` (None: the usual model).

### The claim checker (`verification:`)

With `features: {draft_verification: true}`, a second model checks each customer reply's claims against its evidence before reviewers see it ([FEATURES.md](FEATURES.md#draft-verification)).

```yaml
verification:
  model: haiku             # an id from models: (or the main model's id); unset = the main model
  timeout_seconds: 60      # after this the draft goes to reviewers marked "not verified"
  confidence_ceiling: 0.5  # the most confidence a draft with an unsupported claim keeps
  checker: model           # model (a team model) | owner_ai (each case owner's own Claude Code, Codex or Antigravity)
  effort: null             # low | medium | high | xhigh | max; unset = the model's own
  not_the_writer: false    # true: the model that wrote a draft never checks it
```

- `model` must be one of the model ids, or the config fails to load. It runs with no tools and one turn. An API model gets no tools. A `claude-code` or `codex` model runs as a checker only when `verification.model` names it (the main model on a CLI is never used for checks):
  - **Claude Code** (checked against 2.1.337 `--help`): `--tools ""` turns every built-in tool off, `--strict-mcp-config` with no `--mcp-config` loads no MCP server, `--setting-sources local` skips user and project settings and hooks, `--permission-mode dontAsk`, and `--effort <level>` when an effort is set.
  - **Codex** (checked against 0.166 `--help` and `codex features list`): `--ignore-user-config` and no `mcp_servers` entries (no MCP server), `--sandbox read-only`, every command tool off (`shell_tool`, `unified_exec`, `view_image`) and the other tools that are on by default (`apps`, `plugins`, `multi_agent`, `image_generation`, `browser_use`, `computer_use`) off with `--disable`; web search is off unless `--search` is given. Effort goes as `-c model_reasoning_effort="<level>"`.
  - Athena stops the run at the first tool call it sees (a `tool_use` block from Claude Code, any Codex item other than its message or reasoning), and the draft is "not verified".
- `checker: owner_ai` runs the check on the case owner's own AI with their sign-in (the same `run_env` as their chats), under their background rules: their switch on, not paused, under their daily limit (`background_checks` counts checks apart from `background_runs`). Their model and effort come from their account page (`check_model`, `check_effort`); their effort falls back to `verification.effort`. When their AI can't be used, `model` (when set) checks instead.
  - **Antigravity** (a person's own only; `verification.model` can't name it): the person's `mcp_config.json` lists no MCP server, `antigravity-cli/settings.json` also denies `mcp(*)`, every permission request is refused, and any tool call other than agy thinking stops the check ("the checker tried to use a tool"). Their `check_model` and effort are set on the session when agy offers them: an effort it doesn't offer is skipped, a model it doesn't offer fails the check with "Antigravity model '…' isn't available for this Google account. It offers: …".
- Each check is recorded in `agent_runs` with origin `verify`: provider, model, effort, and `for <user id>` for a person's own AI (those start with `personal:` and stay out of the team budget), with its tokens and tool calls. No token or key is recorded.
- Gemini's OpenAI-compatible endpoint is not sent `reasoning_effort` (it would change the writer's requests too).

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

As each person's own AI, nothing is set here: install the CLI on the server and people connect their own ([Each person's own AI](#each-persons-own-ai)). The rest of this section is `claude-code` as the **team's model**, signed in once on the server; then everyone without their own AI, and background work, use that one login.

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

Build the image with `AGENTS=claude` (`ATHENA_AGENTS=claude` in `.env` for the compose file) to add the `claude` CLI (`AGENTS=claude,codex` for both). A container has no Keychain or browser, so sign in with a long-lived token. On any machine where you're signed in to Claude Code, run `claude setup-token`, then put the token in `.env` as `CLAUDE_CODE_OAUTH_TOKEN`. On Linux, Athena marks `claude-code` models unavailable until it finds that token, `ANTHROPIC_API_KEY`, or `~/.claude/.credentials.json`.

### codex

As each person's own AI, nothing is set here: install the CLI on the server and people connect their own ([Each person's own AI](#each-persons-own-ai)). The rest of this section is `codex` as the **team's model**, signed in once on the server.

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

Under a run it is only a proxy. The process that runs the chat (`athena serve` or `athena acp`) opens a **run bridge** for that run: a socket on `127.0.0.1` and a random token that works only for this run, and only until it ends. The helper gets two variables and nothing else: no configuration, no key, no database, not even whose run it is.

| Variable | Meaning |
|---|---|
| `ATHENA_BRIDGE` | the bridge's address, `127.0.0.1:<port>` |
| `ATHENA_RUN_TOKEN_FILE` | a `0600` file with the run's token, in a private `0700` temp directory that is not the CLI's working directory, deleted after the run |

The helper forwards every tool list and tool call to the bridge, so each call runs inside Athena as the chat's person, on the chat's case and product, with that run's own tools (a person's FreeScout, for example). Every tool call goes through Athena's autonomy gate. L0–L2 run by policy, L3+ actions are queued as drafts for human approval exactly as with the API providers, and every call is audited. A change the person must confirm shows its approval card in the chat app, as with any other model. So a person has time to answer a card, Claude Code runs with `MCP_TOOL_TIMEOUT=900000` and Codex with `mcp_servers.athena.tool_timeout_sec=900`; Codex also gets `mcp_servers.athena.required=true`, so its first turn waits for Athena's tools. A card still open when the run ends is withdrawn: a late Allow runs nothing.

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

## Jev on OpenRouter

Jev is TypeSafe's typed-judgment model. Athena asks it short questions about text it already has: a **Choice** (which
product is this about?), a **Score** (how upset is the customer?) or a **yes/no** (is this spam?). Jev gives each
answer as typed data with probabilities, and Athena's own code decides what happens next: *judgments from Jev,
decisions in code*. Jev never writes a reply. Claude does that.

Turn it on with `features: {jev: true}` and a key in `.env`:

```yaml
features: {jev: true}
jev:
  endpoint: openrouter             # OpenRouter chat completions (the owner's choice, 2026-12-08)
  model: ~typesafe/jev-latest
  api_key_env: OPENROUTER_API_KEY
  timeout_seconds: 10              # per attempt; one retry follows a failure
  daily_budget_usd: 1.0            # once spent, nothing asks Jev again until tomorrow
```

`endpoint: typesafe` posts the same request straight to TypeSafe (`https://api.typesafe.ai/v1/systemone`), with
`model: jev-latest` and `api_key_env: TYPESAFE_API_KEY`.

- **No answer is never "no".** With the flag off, no key, the day's budget spent, a timeout, an HTTP error or an
  answer that doesn't parse, Athena gets no answer and uses the rule it used before Jev. Every caller is written that way.
- **Strict answers.** An option or level that wasn't asked, a probability outside 0 to 1, or the wrong type of answer
  counts as no answer.
- **Yes/no thresholds.** Above 0.7 reads as yes, below 0.3 as no; in between the question isn't settled, and the
  caller treats it as its own case.
- **Cost.** Each call's cost (OpenRouter's `usage.cost`, else TypeSafe's list price per input token) adds up to today's
  total against `daily_budget_usd`, and goes to the model-call ledger with its purpose, question ids, case and latency.
- **Health.** `/healthz` has `jev: {enabled, reachable, words, since}` while the flag is on; Settings → Health shows the
  provider's own words and today's spend.
- **Smoke test.** `athena jev ask "Is this spam?" --text "You won a prize, click here"` prints the typed answer.
  `--choice billing,bug,how_to` asks a Choice, `--score` a Score.

## Feature matrix

| Feature | `anthropic` | `openrouter` / `openai` | `claude-code` | `codex` |
|---|---|---|---|---|
| Athena autonomy gate and approvals | yes | yes | yes (inside Athena, through the run bridge) | yes (inside Athena, through the run bridge) |
| ACP permission prompts for L3+ | yes | yes | yes (through the run bridge) | yes (through the run bridge) |
| Streamed reasoning to ACP (`show_thinking`) | summaries | when the model returns reasoning | thinking blocks, when present | reasoning items, and a note for each shell command |
| Streamed tool calls and text to ACP/CLI | yes | yes | yes (from stream-json) | best-effort (from JSONL events) |
| Refusal fallback | yes | no | n/a | n/a |
| Prompt caching | explicit | provider-dependent | handled by Claude Code | handled by Codex |
| Token accounting in `agent_runs` | exact | from `usage` when returned | from result usage | from turn usage when reported |
| MCP servers an ACP client attaches to a session | yes | yes | not passed through | not passed through |
| Billing | per-token API | per-token via OpenRouter | your Claude plan's usage limits (or API, if the CLI uses a key) | your ChatGPT plan's limits (or API) |

## Terms and safety

- **Credentials.** As the team's model, Athena runs the official CLI the server was signed in to and never reads that login. With [each person's own AI](#each-persons-own-ai), Athena keeps each person's Claude Code token (and an OpenAI key, if they use one) encrypted with the server key, Codex keeps its own sign-in in that person's folder, and a person's sign-in only ever runs what that person starts: their chats and their Draft a reply.
- **Terms.** Anthropic's and OpenAI's terms govern using personal Claude or ChatGPT subscriptions in tools like this. Anthropic's documentation says that, unless previously approved, third-party developers may not offer claude.ai login or rate limits in their products. The Admin should check both providers' terms for their own use before allowing personal connections. For a team desk serving customers, for production, or if you distribute Athena, use an API key (`provider: anthropic`, or an OpenAI key) for the team's model. Subscription usage limits apply and a busy person can hit them; Athena's per-case cap (6 runs per hour) still applies. Choosing the Background mode *Each owner's own AI* is the Admin's decision and responsibility under those terms.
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
| Connect your AI: "isn't installed on the Athena server" | Install `claude` / `codex` on the server (Docker: `AGENTS=claude,codex`), or point `ATHENA_CLAUDE_CLI` / `ATHENA_CODEX_CLI` at it. |
| Connect your AI: "Claude refused this token" | The token expired or was revoked. Run `claude setup-token` again and paste the new one. |
| Connect your AI: Codex is signed out | Press Sign in with ChatGPT again (the code lasts 15 minutes), or use an OpenAI API key. |
| Connect your AI: Antigravity is signed out | Press Sign in with Google again and paste the code Antigravity's page shows. |
| A chat says "Antigravity tried to use one of its own tools" | agy tried a command, a file or the web on the server, which Athena refuses. Ask again; it usually answers with Athena's tools the next time. |
| A person's chats don't use their AI | Check Use for my chats on their Connect your AI page, and that an Admin still allows that AI (Settings → Background → Team AI). |
| OpenRouter returns 404 for the model | The slug is wrong or retired. Copy it exactly from openrouter.ai/models, e.g. `anthropic/claude-sonnet-5.5`. |
| A local model answers without calling tools, or prints tool JSON as text | The model doesn't handle tool calling well. Pick one that supports tools (Ollama tags them `tools`). |
| `provider: openai` with no `name` | Set `model.name`; this provider has no default. |
