# Bring your own Claude

Each engineer's AI work runs on their own Claude plan, while Athena supplies the queue, the context, the rules and the audit trail (PRD R17). Athena is a **remote MCP server**: you add it to your Claude as a custom connector and sign in with your **Athena** account.

- **Router.** `my_queue` and `my_goals` say what to work on next: your cases, SLA risk, drafts you can approve, today's quests, and cases waiting for a person.
- **Context.** `get_case`, `search_cases` and `search_knowledge` serve the case, the customer history and the knowledge. Customer text is marked untrusted.
- **Guardrail.** Every tool call runs as you. It passes the L0–L5 gate under your scope (only your teams' products), customer replies stay drafts until a reviewer approves them, and Athena audits every call under your name.

## Compliance

Athena never asks for, stores or proxies claude.ai credentials, and it never runs one person's plan for other people's work.

- You sign in to Athena on Athena's own sign-in page, with your Athena email and password.
- Your Claude app holds the OAuth tokens Athena issues, and Athena keeps only hashes of them.
- Claude's reasoning runs in your session and counts against your plan.

Anthropic's terms forbid third-party apps from offering claude.ai login or routing requests through Free, Pro or Max credentials on behalf of their users; see [legal and compliance](https://code.claude.com/docs/en/legal-and-compliance). Background work therefore never uses personal plans (see below).

## Turning it on (Admins)

In athena.yaml:

```yaml
web:
  public_url: https://athena.example.com    # the OAuth issuer; the MCP URL is <public_url>/mcp
features:
  accounts: true
  remote_mcp: true
```

`athena serve` then serves `/mcp` and its OAuth endpoints:

- metadata: RFC 8414 and RFC 9728
- dynamic client registration
- authorization code with PKCE (S256 only)
- refresh-token rotation
- revocation

To run it on its own, without the proactive loop, use `athena mcp-serve --http --port 8090`.

**Behind a proxy:** route these paths to Athena, besides `/mcp`:

- `/.well-known/oauth-authorization-server`
- `/.well-known/oauth-protected-resource*`
- `/authorize`, `/token`, `/register`, `/revoke`
- `/oauth/*`, `/login`, `/logout`, `/account*`
- `/static/*`

Access tokens last an hour and refresh tokens 30 days. A refresh token works once: a reused one ends that connection. A disabled account, or one that hasn't chosen its own password yet, gets no tokens and its existing tokens stop working.

## Connecting your Claude

You need an Athena account (ask an Admin) and your own password set. The first time, your browser opens Athena's sign-in page, then a page asking you to allow the app. You can disconnect it any time under **Your account → Connected apps** (`/account/connections`).

**claude.ai:** in **Settings → Connectors**, add a custom connector with the URL `https://athena.example.com/mcp`, then **Connect**.

**Claude Desktop:** in **Settings → Connectors → Add custom connector**, use the same URL.

**Claude Code:**

```
claude mcp add --transport http athena https://athena.example.com/mcp
```

Then run `/mcp` in Claude Code and choose **athena → Authenticate**.

## What each role sees

| Role | Tools |
| --- | --- |
| Admin, Lead, Support engineer | `my_queue`, `get_case`, `search_knowledge`, `search_cases`, `add_note`, `draft_issue`, `draft_reply`, `approve_draft`, `my_goals` |
| Engineer | the read tools, `add_note`, `draft_issue`, `my_goals` |
| Viewer | `my_queue`, `get_case`, `search_knowledge`, `search_cases`, `my_goals` |
| Operator | `search_knowledge`, `my_goals` |

- **Scope:** everything is limited to your teams' products when per-team access is on (`team_scope`). Another team's case is "unknown case".
- **`approve_draft`:** goes through the same dispatcher as the console. It approves only up to your level on that product, and binds to the revision and hash you reviewed (`my_queue` shows them).
- **`draft_reply`:** creates a draft authored by you. It still needs a reviewer, and if it's L5, a reviewer other than you.
- **`my_goals`:** returns today's quests. Goals (PRD R16) come with Phase 4.

## Background work

Overnight triage and proactive drafts for unassigned cases can't use personal plans. With `features: {background_work: true}`, an Admin picks one mode in **Settings → Background** (or `PUT /api/background`):

| Mode | What runs proactive work |
| --- | --- |
| `default` | the model in athena.yaml, as before |
| `supervisor_only` | no model; the supervisor keeps SLAs, follow-ups and reminders going |
| `org_api_key` | the configured model on the organization's own API key, with a monthly budget in tokens and, given prices, dollars |
| `local_model` | one of `models:` in athena.yaml, such as a local Ollama or vLLM model |
| `wait_for_engineer` | no model; cases that need work wait as quests for the next engineer |

- **`org_api_key` alerts:** the team hears at 80% and 100% of the budget. With `pause_when_over`, Athena then waits for engineers instead of running.
- **Waiting for engineers:** the waiting cases show in Hello Athena quests and in `my_queue` as "waiting for a person". Working one through your Claude (a note or a draft) takes it off the list until there's new activity.

`GET /api/background` shows the mode, this month's usage and the cases waiting.
