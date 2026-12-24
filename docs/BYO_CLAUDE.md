# Bring your own Claude

Each person brings their own AI account; the Admin doesn't provide one login for everyone. There are two ways, and a person can use both:

1. **Connect your AI** (inside Athena). Each person connects their own Claude Code (Claude Pro or Max plan) or Codex (ChatGPT plan, or an OpenAI API key), and Athena thinks with it in **their own chats**: the chat app, the console chat and their "Hello Athena" DMs. See [Connect your AI](#connect-your-ai) below and [docs/PROVIDERS.md](PROVIDERS.md#each-persons-own-ai) for the details.
2. **Athena in your Claude app** (outside Athena). Athena is a **remote MCP server**: you add it to claude.ai, Claude Desktop, Claude Code, Codex or Cursor and sign in with your **Athena** account. The rest of this page up to "Background work" is about this one. Google Antigravity connects to the same server: see [BYO_ANTIGRAVITY.md](BYO_ANTIGRAVITY.md).

Either way your plan only runs your own work, and Athena supplies the queue, the context, the rules and the audit trail (PRD R17).

## Connect your AI

Open **Connect your AI**: in the chat app, the account menu (bottom left) → Connect your AI; or the support agent's onboarding step of the same name; or `/account/ai` on the console.

- **Claude Code:** on your own computer run `claude setup-token` (it needs Claude Code there and a Claude Pro or Max plan), sign in, and paste the token it prints (it starts with `sk-ant-oat`). Athena tests it with one tiny message.
- **Codex:** press **Sign in with ChatGPT**, open the link Athena shows, enter the one-time code, and come back: the page notices. Or fold open **Use an OpenAI API key instead**.
- **Use for my chats:** Claude Code or Codex: which one new chats start on (the first one you connect is chosen for you). Chats in the chat app run only on your own AI, never on the team's; its model menu lists just **Claude Code** and **Codex**, and marks the one you haven't connected.
- **Test** and **Disconnect** are on each card. Disconnect deletes your token and your folder for it.

What's stored: your Claude Code token (and an OpenAI key, if you use one), encrypted with the server key; Codex's own sign-in file in your private folder on the server (`<data_dir>/ai/<you>/codex`, mode 700). Nobody sees your token again, not even you, and Admins see only whether it's connected and working. An Admin chooses which of the two people may connect (Settings → Background → Team AI); turning one off stops it being used at once.

Your plan runs only what you start yourself: your chats, and a draft when you press **Draft a reply** on a case (when the team has no AI that can run, the draft runs on yours, as you, and waits for approval like any other). In the Background mode *Each owner's own AI* it also drafts the waiting tickets you own, so a draft is ready when you open them: up to your daily limit (30 unless you change it), and only while **Draft my waiting tickets on my AI** is on in Connect your AI. Every other kind of background work never uses it (see below).

- **Router.** `my_queue` and `my_goals` say what to work on next: your cases, SLA risk, drafts you can approve, today's quests, and cases waiting for a person.
- **Context.** `get_case`, `search_cases` and `search_knowledge` serve the case, the customer history and the knowledge. Customer text is marked untrusted.
- **Guardrail.** Every tool call runs as you. It passes the L0–L5 gate under your scope (only your teams' products), customer replies stay drafts until a reviewer approves them, and Athena audits every call under your name.

## Compliance

Athena never runs one person's plan for other people's work. A person's AI only ever runs with that person's own sign-in, only for tickets they own, only while they allow it, and never more than their daily cap. This is the Background mode *Each owner's own AI*; an Admin chooses it in Settings → Background, and each person can switch it off for themselves (**Draft my waiting tickets on my AI** and its daily limit, on Connect your AI). Nothing else in the background ever uses a personal plan.

- **Athena in your Claude app:** Athena never asks for or stores claude.ai credentials. You sign in to Athena on Athena's own sign-in page, your Claude app holds the OAuth tokens Athena issues (Athena keeps only hashes of them), and Claude's reasoning runs in your session and counts against your plan.
- **Connect your AI:** Athena does store your Claude Code token (`claude setup-token`) or OpenAI key, encrypted with the server key, and runs the official CLI with it for your own work only: your chats, drafts you ask for, and, in *Each owner's own AI*, drafts for the tickets you own. Codex keeps its ChatGPT sign-in in your own folder on the server.

**Terms.** Anthropic's and OpenAI's terms govern using personal Claude or ChatGPT subscriptions in tools like this. Anthropic's terms restrict third-party apps from offering claude.ai login or routing requests through Free, Pro or Max credentials on behalf of their users; see [legal and compliance](https://code.claude.com/docs/en/legal-and-compliance). OpenAI has its own terms for each ChatGPT plan. The Admin should check them for their own use before allowing personal connections (Settings → Background → Team AI lets them turn either off). An OpenAI API key, or the team's model on an API key, avoids the question. Choosing this mode is the Admin's decision and responsibility under those terms.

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
- **`approve_draft`:** goes through the same dispatcher as the console. It approves only up to your level on that product, and binds to the revision and hash you reviewed (`my_queue` shows them). A reply that repeats an internal note (it
  carries `internal_list`) is approved by a person in Athena, never here: `my_queue` shows its whole body and an
  `approve_in_athena` link instead of a hash, and `approve_draft` refuses it.
- **`draft_reply`:** creates a draft authored by you. It still needs a reviewer, and if it's L5, a reviewer other than you.
- **`my_goals`:** returns today's quests. Goals (PRD R16) come with Phase 4.
- **`find_case` and `submit_investigation`** (reviewers, with `features: {external_investigation: true}`): for your own
  triage agent, which starts from the helpdesk. `find_case` takes a FreeScout `ticket_number`, a `conversation_id` or a
  Crisp `session_id` (and, if two helpdesks share a number, a `connector`) and returns the matching cases you may see;
  another team's ticket reads as "no case". `submit_investigation` hands over a draft reply with a summary for the
  reviewer, evidence (plain lines or `{claim, source, link, checked}`), what the agent could not confirm, and suggested
  tags or actions, which nobody applies. It is a draft like any `draft_reply`: it waits for a person, and shows under
  Approvals marked **External agent**. `approve_draft` refuses it, so a person approves it in Athena, not the agent
  that wrote it.

## Background work

Overnight triage and proactive drafts for unassigned cases never use personal plans: neither a connected Claude Code or Codex (Athena refuses to run one without its person) nor anyone's Claude app. With `features: {background_work: true}`, an Admin picks one mode in **Settings → Background** (or `PUT /api/background`):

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
