# Security model

## Boundaries enforced in code

- **Autonomy levels** are checked when a tool is called and again when anything is delivered. A prompt that tells the model not to act is never treated as a control.
- **Approvals** need a configured reviewer whose `max_level` covers the action. They bind to the draft revision and a content hash, expire, and are unique per reviewer. L5 requires two different reviewers, and the draft's author cannot be one of them.
- **Telegram, ACP, the terminal, and the browser chat are surfaces, not authorities.** A button press maps the Telegram user id to a reviewer, then goes through the same `Dispatcher.approve` checks as the web console. A browser approval card resolves a permission only for the signed-in reviewer, and only when that reviewer's `max_level` covers the tool. The answer must be a JSON boolean, and the chat API accepts `application/json` only, so another site can't start a run (see [WEBUI.md](WEBUI.md)).
- **Webhooks are verified:**
  - GitHub: `X-Hub-Signature-256`.
  - ElevenLabs: HMAC with timestamp tolerance.
  - Crisp: signature, when configured.
  - Chatwoot: `X-Chatwoot-Signature` with a 5-minute timestamp window, when configured.
  - Monitoring and manual intake: bearer tokens.
  - FreeScout: shared header.
- **The Discord bot takes no webhooks.** Clicks arrive on a TLS connection the bot opens to Discord with its own token, so there is no request to forge or replay from outside. The clicker's Discord user id maps to a reviewer, then goes through the same `Dispatcher` checks. The bot token is only ever sent to discord.com: no setting changes that address. Everything it posts pings nobody.
- **Console forms** are behind HTTP Basic auth (per-reviewer tokens) and carry CSRF tokens.
- **Diagnostics** are read-only and refuse private, loopback, and link-local targets (SSRF guard) unless `diagnostics_allow_private_targets` is set.
- **The browser** (`features.browser_tools`, off by default) runs in its own container behind a secret, with no published port.
  - Every connection a page makes (redirects, frames, pop-ups, WebSockets, workers, downloads) goes through a filtering proxy in that container. It looks a name up once, checks the address with the same rules as diagnostics, and connects to the address it checked, so a name can't point somewhere else in between. The list of allowed sites is checked in the same place.
  - Reading is L1. Clicking, typing and choosing are L4: the approval holds one page, and nothing happens if that page, or what its form would send, changed or is gone. The picture shows the element, and the card's text can't be edited.
  - Each run has its own browser context with no cookies from any other run.
  - **Site logins** (Settings → Site logins, Admins only) are encrypted with `ATHENA_SECRET_KEY`; no page or API returns them, not even in part. The browser service gets the password and the codes for the next minutes in the one call that signs in, never the two-factor key, and only inside the network or over https.
  - Before a password or code is typed, and again before the form is sent, the service checks the kind of field, the address of its frame and of every frame around it, and where the form sends to: all on the login's allowed sites, over https. A failed check types nothing, closes the page and is in the audit log (`browser.sign_in_refused`).
  - From the moment a password or code is typed until that page closes, the proxy lets the page reach the login's allowed sites only: no redirect, script, WebSocket or worker gets anything out to another one, and connections already open to other sites are cut. Only https goes through from then on, unless private addresses are allowed. The rest of the run is held to the same sites. A sign-in that is redirected to another site fails and is audited.
  - A browser service older than Athena is never given a secret to type: those steps have names it doesn't know.
  - What was typed is taken out of everything the service answers, also percent-encoded, escaped or in base64. In screenshots password fields show dots, a field that holds a typed secret is covered, and no picture is taken while the secret can be read anywhere else on the page.
  - Only Admins turn `browser_tools` on or off, and change where the browser runs and which sites it may open. Turning on `diagnostics_allow_private_targets` in Settings is for Admins too, for the browser and for diagnostics.
- **CLI model providers** (`claude-code`, `codex`) get only Athena's MCP server, which applies the same gate.
  - Claude Code runs with every built-in tool disabled.
  - Codex runs in a read-only sandbox, in an empty directory, with no inherited environment. Its shell can still read what the OS user can, so run it under a dedicated user or in a container.
  - Neither CLI's credentials are ever read by Athena. See [PROVIDERS.md](PROVIDERS.md).

## Data handling

- Tool output is passed through `redact.py` before the model sees it. It removes private keys, API tokens, JWTs, AWS keys, `password=`-style pairs, WordPress salts, and Luhn-valid card numbers.
- Knowledge is org-scoped, and customer-scoped entries are only returned for that customer's cases.
- Global search applies the person's scope before ranking, paging and snippets, matches only redacted text, and keeps search words out of addresses, logs and the audit log. A chat app that signs in as one shared reviewer searches as that reviewer.
- Customer, community, and transcript content is labelled untrusted in the model context. The operating principles tell Athena to treat it as data and flag manipulation attempts.
- Everything the browser reads (page text, console, requests) is marked untrusted. `browser_network` leaves out Cookie, Set-Cookie and Authorization, and secrets in addresses are hidden.
- Screenshots are files under `data_dir`. `GET /attachments/{id}` checks that the person may see the case, and answers the same 404 when they may not. They are never sent to customers or trackers, and reach the AI only if an Admin turns that on.
- The voice agent must disclose that it is an AI. Case lookups by phone require the caller's email to match the case.
- Managed inbound webhooks (`inbound_webhooks`) authenticate per endpoint with a secret in the URL or header, or with the sender's own HMAC signing secret, in constant time, with a replay window, body cap and rate limits. The endpoint, not the payload, fixes the inbox, product and event type. An endpoint never sends to a customer: it sends no acknowledgment, a custom endpoint's case has a namespaced `thread_ref` and no reply channel (approving a reply is refused), and the Crisp and Chatwoot presets keep the tool's conversation id behind approval. Endpoint secrets are encrypted with `ATHENA_SECRET_KEY` and redacted from logs (including `?token=` and `?key=` in URLs) and model input. The title and customer of a case are marked untrusted and the whole case record is redacted before any model sees it.

## Operating it safely

- Start in **shadow mode**: leave `auto_acknowledge` off (the default), keep `followups_require_approval: true`, and give reviewers only L3.
- Register mutating MCP servers separately from read-only ones, at L4.
- Keep `athena.yaml` free of secrets. Use `${ENV}` references and a protected `.env`.
- Review `audit_events` and `agent_runs` weekly. The daily briefing reports agent errors.

## Known limitations

- A delivery that the provider accepted but that never confirmed back to Athena is marked `unknown` and escalated to a human, never retried. Connectors whose providers support idempotency keys should pass `Delivery.idempotency_key` through.
- HTTP Basic auth is meant to sit behind TLS. For SSO, put the console behind an authenticating proxy.
- Redaction is pattern-based. Never route raw secrets through support channels.
- The browser reads pages other people write. A hostile page could try to talk Athena into opening an address that carries case details. Listing the allowed sites is what stops that, so set the list.
- A screenshot can show personal data, and redaction can't read a picture.
- A signed-in run reads what the account can read, and opening an address can change something on a badly built site. Use accounts that can only read. The browser reaches no other site for that run afterwards, but Athena's other tools still work, so what she read can end up in a draft or a note: people approve what reaches a customer. Auto-send never sends a reply on a case once a run that signed in to a site was about it or wrote to it (reason `signed_in`).
- An allowed site is trusted with the password. If its own page shows the password in a way Athena doesn't recognise (reversed, drawn as a picture), Athena can't hide it.
- With `diagnostics_allow_private_targets` on, the browser can reach your internal services too, Athena's own console included.
