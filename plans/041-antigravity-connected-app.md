# Plan 041: Google Antigravity as a connected app

> **Executor instructions**: Read `plans/EXECUTOR.md` first. The spec is GitHub issue #64, its "Proposed behaviour"
> and "Done when" lists. Everything is behind the existing `features.remote_mcp` (no new flag). Plan branches do not
> edit `plans/README.md` (see PROGRESS.md).

## Status

- **Priority**: P2 (people want their own Antigravity; Claude already works)
- **Effort**: S
- **Risk**: LOW (no change to the OAuth server, the tools or the gate; page text, one display field, docs)
- **Depends on**: remote MCP (`remote_mcp.py`, migration 0304), Connected apps page
- **Category**: feature
- **Planned at**: commit `5d39911`, 2026-12-07

## Why this matters

"Bring your own Claude" lets a person use Athena from their own Claude app, as themselves. Engineers also use Google
Antigravity, and the Connected apps page spoke only of Claude, with no setup steps for anything else.

## The open questions, answered first

1. **Does Antigravity's MCP client do the OAuth `/mcp` uses?** Yes, confirmed from documentation, not from a live
   connection. Antigravity's [MCP docs](https://antigravity.google/docs/mcp) say it handles OAuth 2.0 with PKCE for
   remote servers that support CIMD or DCR: it reads `/.well-known/oauth-protected-resource` (the `resource` must
   match the URL), then the first authorization server, then registers with RFC 7591 when there is a
   `registration_endpoint` (client name "Google Antigravity", callback `https://antigravity.google/oauth-callback`;
   remote agents "Google Antigravity Remote", `https://antigravity.google.com/oauth/callback`). Tokens are kept in
   `~/.gemini/antigravity/mcp_oauth_tokens.json` and "expired tokens are refreshed automatically". Remote servers use
   Streamable HTTP and a `serverUrl` (or `url`) entry; the CLI adds one with `agy mcp add <name> <url>` (checked with
   `agy mcp add --help`, agy 1.5.25). The installed app (2.0.6) ships a language server whose strings include dynamic
   client registration, `code_challenge_method`, `registration_endpoint` and the protected-resource and
   authorization-server metadata paths. Athena already serves all of this, accepts any `https` callback, and does not
   advertise CIMD, so Antigravity takes the DCR path. Not confirmed: that Antigravity stores each rotated refresh
   token (Athena ends a grant whose refresh token is reused). The user doc says so. No live sign-in was tried (this
   machine's Antigravity config and the production server were left alone).
2. **Fallback.** Not needed. No new kind of credential was added.
3. **Terms.** From the [Google Antigravity Additional Terms](https://antigravity.google/terms) (no date on the page,
   read 2026-12-07): section 6 permits configuring Antigravity "through supported customization and extension
   mechanisms (such as custom agents, MCP servers, ...)", and forbids using Antigravity's credentials or OAuth tokens in
   third-party software, using the harness as a model proxy, and sharing entitlements. Sections 3 and 5: Google
   records interactions and reviewers may see them; don't submit confidential data. Work accounts follow their
   administrator's terms. The terms say nothing about support-desk customer data; `docs/BYO_ANTIGRAVITY.md` leaves
   that call to the Admin.

## What was built

- **Connected apps** (`/account/connections`): the page is "Connected apps" for AI apps such as Claude or Antigravity.
  A new **Athena in Antigravity** section shows the MCP URL with a copy button, and steps for the Antigravity app or
  editor (`mcp_config.json` with `serverUrl`, Authenticate, paste the code) and for `agy`. The empty state names
  Antigravity, points at the section and names `docs/BYO_ANTIGRAVITY.md`.
- Each connection shows the host it signs in through (`connections()` gains `redirect_host`, the registered
  callback's host; `/api/mcp/connections` returns it too). The client name stays display-only and escaped; an
  Antigravity connection gets a lettered tile.
- The consent page and two error messages no longer say "Claude app".
- Docs: `docs/BYO_ANTIGRAVITY.md` (new), a pointer in `docs/BYO_CLAUDE.md`, a Remote MCP line in `docs/FEATURES.md`,
  and the flag's description in `config.py`.

## Files

`src/athena/remote_mcp.py`, `src/athena/web/remote_mcp.py`, `src/athena/web/templates/account_connections.html`,
`src/athena/web/templates/oauth_consent.html`, `src/athena/config.py` (one description), `docs/BYO_ANTIGRAVITY.md`,
`docs/BYO_CLAUDE.md`, `docs/FEATURES.md`, `tests/test_remote_mcp.py`, `plans/PROGRESS.md`.

## Done criteria (issue #64)

`tests/test_remote_mcp.py` connects a client that registers exactly as Antigravity does and proves: tools run as the
signed-in person under their scope (another team's case is unknown) and are audited with the client id; inbound
customer text is marked untrusted; a reply stays a pending draft with no outbound row, and a Viewer's Antigravity can't
approve; refresh rotates; Connected apps lists it with name, sign-in host and dates; Disconnect makes the very next call
fail (401) and the refresh token useless; a person sees and can end only their own connections; a hostile client name
is escaped; Athena keeps only token hashes and no client secret, and a tick makes no MCP call; with `remote_mcp` off the
page and the OAuth routes are absent.

## Decisions and differences from the issue

- The doc is named, not linked, from the empty state: the repository is private and the app doesn't serve `docs/`, so
  a link would 404 for most people. The empty state links to the on-page Antigravity steps instead.
- The Antigravity steps live on Connected apps only, not in the `/welcome/claude` onboarding picker (that page is
  about Claude; `web/agent.py` is unchanged).
- Antigravity's remote agents (Google's cloud) can connect too, as "Google Antigravity Remote". They run only when the
  person starts them, like claude.ai, so nothing blocks them; the doc names them.
- "Done when: in an Antigravity chat see their queue, open a case and review a draft" is proven with the same protocol
  calls in tests, not in a live Antigravity.

## Deploy notes

None beyond `remote_mcp` (already on in production if Claude connections are in use). Proxy routes are the ones in
BYO_CLAUDE.md.
