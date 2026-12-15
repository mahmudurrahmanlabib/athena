# Athena over ACP

[Agent Client Protocol](https://agentclientprotocol.com) is JSON-RPC 2.0 over stdio between a *client* (an editor or console) and an *agent*. `athena acp` makes Athena an ACP agent. Any ACP client can then:

- **talk to Athena** ("what's stuck?", "investigate case_…", "draft a reply to the backup ticket"), with reasoning and tool calls streamed back;
- **approve work**: `/approvals`, `/approve <draft> <rev> <hash>` (as `/approvals` shows them), `/reject <draft> <note>`. These commands are handled in code, never by the model;
- **attach tools**: MCP servers the client passes in `session/new` become Athena tools for that session;
- **gate privileged calls**: any L3+ tool call becomes a `session/request_permission` prompt (Allow once / Reject).

## Zed

`~/.config/zed/settings.json`:

```json
{
  "agent_servers": {
    "Athena": {
      "command": "/path/to/athena/.venv/bin/athena",
      "args": ["acp"],
      "env": {
        "ATHENA_CONFIG": "/path/to/athena/athena.yaml",
        "ANTHROPIC_API_KEY": "sk-ant-..."
      }
    }
  }
}
```

Open the Agent Panel, start a new **Athena** thread, and type `/inbox`. If you use another model provider, pass its key instead (`OPENROUTER_API_KEY`, `OPENAI_API_KEY`), or none for `claude-code` and `codex`.

Other ACP clients (JetBrains IDEs, Neovim plugins, custom consoles) take the same command and arguments.

## Who approves over ACP

Mark one reviewer in `athena.yaml` with `acp: true`. That reviewer's identity and `max_level` apply to `/approve` and to permission prompts. Approvals are audited with `via: acp`. Restricted (L5) actions always need two different reviewers, so they are never approved from a single ACP prompt; they are queued as drafts instead. If no reviewer has `acp: true`, high-level tool calls are queued as drafts for the web console or Telegram. The same reviewer is the operator in an `athena` terminal session, where approvals are audited with `via: cli`.

A client that knows who is typing names them on each prompt: `session/prompt` with `_meta: {"athena": {"person": "<account id>"}}`. Athena's chat app does this with `AUTH_MODE=athena`, so each message runs with that person's access (their cases, their projects, their role) and permission prompts go to them, not to the `acp: true` reviewer. An unknown or disabled account gets no answer but a short refusal.

## Setting Athena up by chatting

People can ask Athena to set things up: a project's goals, its routines and their levels, watched pages, a new project to learn, who works which project (Admins), their own working hours, time zone and auto-send, feature flags and settings (Admins), and the setup checklist (`chatsetup.py`). Each tool checks the person's role exactly as the matching console page does. Reads are L0. Every change is a `confirm` tool at L3 (L4 for Admin-only ones): it always becomes a permission prompt whose title says the change in words ("Set your working hours to Mon–Fri 08:00–17:30 (UTC) …"), whatever `policy` says, and it is never queued as a draft for someone else. Where no prompt can be shown (AG-UI, `claude-code`, `codex`), nothing changes and Athena says where to make the change instead. Accounts and passwords are never changed from chat. A project added from `athena acp` starts learning on the server's next proactive round; settings changed from chat say when Athena needs a restart.

## Model providers

Permission prompts need Athena's own tool loop, so they work with the in-process providers (`anthropic`, `openrouter`, `openai`). With `claude-code` or `codex`, the vendor's CLI runs the loop and reaches Athena's tools over MCP, so L3+ tool calls are queued as drafts instead: approve them with `/approve`, the web console, or Telegram. With those two providers, MCP servers the client attaches to a session are not passed through either. See [PROVIDERS.md](PROVIDERS.md).

## Running the proactive loop too

`athena acp --proactive` also runs the polling and supervision loop inside the editor's process. For production, run `athena serve` on a server and use `athena acp` as a lightweight operator console. Both point at the same database.

## Protocol details

| Method | Notes |
|---|---|
| `initialize` | `protocolVersion: 1`; `promptCapabilities.embeddedContext: true`; `mcpCapabilities.http: true` |
| `session/new` | stdio and HTTP MCP servers from the client are attached at `acp_client_mcp_level` (default L3) |
| `session/prompt` | text, `resource`, and `resource_link` blocks; slash commands are deterministic; `_meta.athena.person` names who wrote it |
| `session/update` | `agent_message_chunk`, `agent_thought_chunk`, `tool_call`, `tool_call_update`, `available_commands_update` |
| `session/request_permission` | sent for gated tools; `allow_once` / `reject_once` |
| `session/cancel` | stops the turn; open tool calls are sealed with a "cancelled" result so history stays valid |

> **Agent Client Protocol vs. Agent Communication Protocol.** IBM's *Agent Communication Protocol* was folded into Google's A2A in 2025. Athena implements the editor-facing Agent Client Protocol. Its connector contract (`connectors/base.py`) and MCP bridge handle the tool side, so an A2A front door can be added without touching the core.
