# Athena in the browser: Agent WebUI, Pydantic AI chat UI, AG-UI

`athena serve` speaks the chat protocol that [Agent WebUI](https://pypi.org/project/agent-webui/) and Pydantic AI's chat UI use. The UI is a React app built on the Vercel AI SDK's `useChat`. That makes Athena a drop-in backend for those UIs, and for any front end built on the AI SDK. AG-UI clients such as CopilotKit get their own endpoint.

| Endpoint | Speaks | Used by |
|---|---|---|
| `GET /api/configure` | `{models, builtinTools}` | Pydantic AI chat UI, Agent WebUI |
| `GET /api/health` | `{ok: true}` | the same |
| `POST /api/chat` | Vercel AI SDK UI message stream (v5+; approvals need v6+) | Pydantic AI chat UI, Agent WebUI 1.x, any `useChat` app |
| `POST /api/chats/messages` | the same stream | Agent WebUI 2.x, which mounts the chat transport here |
| `POST /api/ag-ui` | AG-UI events over SSE | CopilotKit and other AG-UI clients |
| `GET /chat` | the chat page | your browser |

Every endpoint except `/api/health` signs in like the console, with HTTP Basic auth as a reviewer. Requests must be `Content-Type: application/json`. Browsers can't send that cross-origin without a preflight, and the preflight fails unless the origin is listed in `web.cors_origins`. That stops another site from starting a run on your desk.

## The chat page

Open `http://localhost:8088/chat` and sign in as a reviewer (for example, `lead` with `ATHENA_LEAD_TOKEN` from `.env`). You land on a new conversation. Its address is a 21-character id, so you can bookmark or reload it, and the browser keeps your conversation list.

By default the page is Pydantic AI's chat UI, served from jsDelivr and pinned to version 2.1.0. It's cached in `data/chat-ui/` after the first load. To run without the CDN, or with a build of your own, point `web.chat_ui` at a local HTML file or another URL. Set `chat_ui: ""` to turn the page off. The API stays up either way.

## What you see

- **Streaming.** Answers, reasoning (with `model.show_thinking`), and every tool call with its input and result.
- **Approval cards.** An L3+ tool call pauses the stream with *Approval Required* and shows **Approve** and **Deny**. Approve resumes the same run, so the tool runs and Athena carries on. Deny means it never runs. The decision is recorded in the audit trail under the reviewer who is signed in. A reviewer whose `max_level` is below the tool's level gets a queued draft instead of a card, just as the proactive loop does. An unanswered card expires after 15 minutes.
- **Slash commands.** `/inbox`, `/approvals`, `/approve <draft>`, `/reject <draft> <note>`, `/case`, `/work`, `/tick`, and `/briefing`, handled in code as the signed-in reviewer.
- **Memory.** Athena keeps each conversation server-side, per reviewer and chat id, in the model provider's own format, so tool calls and thinking carry over between turns. A conversation Athena hasn't seen comes along as a transcript, for example one from another device or from before a restart.
- **Stop.** The UI's stop button cancels the run. It stops at the next step, like Esc in the terminal.

Providers that run their own tool loop (`claude-code`, `codex`) can't pause mid-run. On those, L3+ tools queue as drafts, and the chat tells you which ones.

## Agent WebUI

Agent WebUI's chat talks to a same-origin FastAPI host. You can connect it to Athena in two ways:

- **Same origin.** Put Athena and the Agent WebUI build behind one reverse proxy. Route `/api/chat`, `/api/chats/messages`, `/api/configure`, and `/api/health` to Athena, and serve the UI from the same host.
- **Separate origins.** Add the UI's origin to `web.cors_origins` and have it send the reviewer's Basic credentials.

Only the chat surface is Athena's. Agent WebUI's other workspace panels (graph, fleet, knowledge-graph views) need its own Arbora services and stay empty.

```yaml
web:
  cors_origins: [https://webui.example.com]
```

## AG-UI

`POST /api/ag-ui` takes a standard `RunAgentInput` (`threadId`, `runId`, `messages`, …) and streams these events:

- `RUN_STARTED`
- `TEXT_MESSAGE_START`, `TEXT_MESSAGE_CONTENT`, and `TEXT_MESSAGE_END` for each answer
- `TOOL_CALL_START`, `TOOL_CALL_ARGS`, `TOOL_CALL_END`, and `TOOL_CALL_RESULT` for each tool
- `RUN_FINISHED`, or `RUN_ERROR` if the run fails

Each thread keeps its own server-side conversation. AG-UI has no standard approval round trip yet, so L3+ tools queue as drafts here. Approve them in the console, on Telegram, or with `/approve`.

## Try it with curl

```bash
curl -N -u lead:$ATHENA_LEAD_TOKEN http://localhost:8088/api/chat \
  -H 'content-type: application/json' \
  -d '{"id":"curl-1","trigger":"submit-message","messages":[{"id":"u1","role":"user","parts":[{"type":"text","text":"/inbox"}]}]}'
```
