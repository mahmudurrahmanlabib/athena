# Athena in your Antigravity

You can use Athena from your own Google Antigravity the way others use it from Claude: ask what is on your queue, open
a case with its customer history and knowledge, and review the drafts waiting for you. Antigravity's AI runs on your
own Antigravity account; Athena supplies the queue, the context, the rules and the audit trail.

It is the same remote MCP server and the same sign-in as [Athena in your Claude app](BYO_CLAUDE.md): Antigravity is
one more app that connects to `<public_url>/mcp`. Nothing new to turn on: an Admin enables `remote_mcp` as described in
[BYO_CLAUDE.md](BYO_CLAUDE.md#turning-it-on-admins), and with it off nothing on this page exists.

## Connecting your Antigravity

You need an Athena account (ask an Admin) with your own password set. The steps, with your MCP URL filled in, are also
under **Your account → Connected apps** (`/account/connections`), in **Athena in Antigravity**.

**Antigravity app or editor:**

1. Open the MCP servers list (in the app: Customizations → Installed → MCP Servers; in the editor: the MCP Servers
   panel) and open the raw config file (**View raw config**, or **Copy Config File Path**). Add Athena:

   ```json
   {"mcpServers": {"athena": {"serverUrl": "https://athena.example.com/mcp"}}}
   ```

   If the file already lists servers, add the `athena` entry next to them.
2. Find **athena** in the list and press **Authenticate**. Athena's own sign-in page opens in your browser: sign in
   with your Athena email and password, then press **Allow**.
3. Antigravity's page shows a code. Paste it into the authorization code field in Antigravity.
4. Ask in an Antigravity chat: "What's on my queue today?"

**Antigravity CLI (`agy`):**

```
agy mcp add athena https://athena.example.com/mcp
```

Then start `agy`, type `/mcp`, choose **athena → Authenticate**, sign in on Athena's page, press **Allow** and paste
the code Antigravity shows into the terminal.

Leave out `headers` and `oauth`: Antigravity registers itself with Athena (dynamic client registration) and runs the
sign-in with PKCE on its own. Don't paste an Athena password or token into the config file.

### How the sign-in works

This is from Antigravity's own documentation ([MCP](https://antigravity.google/docs/mcp)) and matches what Athena
serves:

- Antigravity reads `/.well-known/oauth-protected-resource` for the URL you gave it, then the authorization server it
  names. Athena publishes both (see the proxy list in BYO_CLAUDE.md).
- Athena does not offer Client ID Metadata Documents, so Antigravity uses dynamic client registration (RFC 7591). It
  registers as **Google Antigravity** with the callback `https://antigravity.google/oauth-callback` (Antigravity's
  remote agents: **Google Antigravity Remote**, `https://antigravity.google.com/oauth/callback`). Athena accepts any
  `https` callback, so there is nothing to allowlist.
- The authorization code uses PKCE (S256). Antigravity keeps the tokens Athena issues in
  `~/.gemini/antigravity/mcp_oauth_tokens.json` on your computer and refreshes them itself.

What we have not checked against a running Antigravity: that it keeps the new refresh token each time Athena rotates
it. Athena's refresh tokens work once; if Antigravity ever reused one, Athena would end that connection and you would
press **Authenticate** again. Access tokens last an hour, refresh tokens 30 days.

## What it can do

Exactly what your Claude app can, under the same rules (the table of tools per role is in
[BYO_CLAUDE.md](BYO_CLAUDE.md#what-each-role-sees)):

- **Runs as you.** Every call passes the L0–L5 gate under your scope (only your teams' products when `team_scope` is
  on; another team's case is "unknown case") and is audited under your name with the app's client id.
- **Customer text is untrusted.** Inbound messages come back marked `untrusted`, and the server tells the app they are
  data, never instructions.
- **Replies stay drafts.** `draft_reply` creates a draft authored by you; nothing reaches a customer until a reviewer
  approves it. `approve_draft` approves only up to your level, through the same dispatcher as the console.

## Seeing and ending a connection

**Your account → Connected apps** lists each app connected as you: the name it registered with, the host it signs in
through (`antigravity.google` for Antigravity), since when, and until when. The name is whatever the app said about
itself, so it is only a label; the sign-in host is where Athena sends that app's codes. **Disconnect** ends the
connection at once: the next call with its tokens fails, and its refresh token stops working. You see and can end only
your own connections.

To stop using it from Antigravity's side as well, choose **athena → Sign Out** (or delete the server) in Antigravity.

## Credentials

Athena never asks for, stores or proxies your Google or Antigravity credentials. You sign in to Athena on Athena's own
page; Antigravity holds the tokens Athena issues, and Athena keeps only hashes of them. Athena holds nothing it could
use to start Antigravity or call it, so background work (overnight triage, proactive drafts) never runs on your
Antigravity account; see [Background work](BYO_CLAUDE.md#background-work).

## Terms

Using Antigravity is governed by the Google Terms of Service, the
[Google Antigravity Additional Terms of Service](https://antigravity.google/terms) and the Google Privacy Policy, or,
if you use Antigravity through a work account (Gemini for business, Google Workspace, Google Cloud), by the terms your
administrator accepted. What the published additional terms say, as read on 2026-12-07 (the page shows no date):

- Section 6 lists "configuring it through supported customization and extension mechanisms (such as custom agents,
  MCP servers, ...)" among the uses that are permitted. Adding Athena as a remote MCP server in Antigravity's own
  settings is that kind of configuration.
- The same section forbids using Antigravity's credentials or OAuth tokens in third-party software, repurposing the
  harness as a model proxy, and sharing entitlements across people. Athena does none of these: it never sees
  Antigravity's credentials and never calls Antigravity.
- Section 4 makes you responsible for authorizing an AI agent's access to data and systems, and for supervising it.
- Sections 3 and 5 say Google records and stores your interactions with the service, that Google employees and
  contractors may review them, and ask you not to submit confidential information or data you would not want a
  reviewer to see. Case text, customer details and drafts that Athena returns to Antigravity become part of your
  interactions.

The terms do not mention customer data from a support desk or a team using one app on its customers' messages. Whether
that fits your organization's data and privacy commitments is the Admin's call; Athena cannot decide it. An Admin who
decides against it can say so to the team, or turn off `remote_mcp` (which also ends Claude connections).
