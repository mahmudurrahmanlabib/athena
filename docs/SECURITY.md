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
- **Internal knowledge is never quoted to a customer.** `draft_reply` and `draft_resolution` refuse a draft that repeats 12 words in a row of an internal entry, and auto-send holds one. The refusal names the entry and says how the draft repeats it (word for word, as a list that runs on into the note's own words, or as a list whose items hold numbers or credential words), with the draft's own words and never the note's. The draft and the entry are read as written. With `internal_quote_lists` on it also reads both as an HTML channel shows them (tags read as spaces, entities such as `&nbsp;`, `&#160;` and `&lt;` decoded) and as a plain-text channel shows them, each time with unicode spaces read as a space and invisible characters (zero-width, soft hyphen, direction marks) taken out, and refuses when any reading repeats the entry. So tags, entities and invisible characters around or inside words hide nothing. These readings only add refusals. With the flag off a draft dressed that way is checked as written, as before the flag: that is unchanged, not a new gap. Three exceptions, each covering only the words it matches:
  - words an **earlier reply on the same case** already sent to this customer. Not behind a flag: it lets through only text the customer has already received from the team, so it reveals nothing new, and holding a reply that repeats the team's own earlier answer would only stop it.
  - with `product_reply_rules` on, wording inside a ``` code block of the **case's own product's reply rules**. Another product's rules approve nothing, and rules whose code blocks can't be read for certain (a `~~~` fence, an `<!--` comment, a `<pre>` or `<code>` tag, a fence in a list item, four backticks, text after a closing fence, a block left open) approve nothing at all. Reply rules are written only by a Lead or Admin who can see the product, and every change is audited.
  - with `internal_quote_lists` on, a **list of short labels** (such as a settings form's field names) when the whole run the draft shares with the note lies inside one list in the note. The exception is judged in each reading on its own; a draft that repeats the entry outside a list in any reading is refused. A list in the note is items split by exactly one comma, semicolon or pipe, by a line break and a bullet (`- `, `* `, `+ `, `•`, nested or not), or the cells of a one-row table; sentence punctuation, a bare line break or a table row edge ends it. After the last separator one "and" or "or" may join a final item; a second one ends the list. A list has at most 12 items (a longer one is read as prose), and each item is at most three words, with no article, pronoun, auxiliary or negation, no digit, and none of the words password, passwd, pass, pin, token, secret, key, login, credential or auth (underscored setting names stay allowed). A run that reaches even one word past the list into the note's prose is refused. Known and accepted: terse clauses written as such a list can pass this check. They never reach a customer without a person: a reply that passes only through a list waits for approval whatever the policy (audited as `draft.needs_person`, reason `internal_list`), auto-send never sends it, and every approval surface (console card and approvals page, the `/approvals` command on the web, ACP and Slack, the API, the MCP `my_queue` and `get_case`, the agents' `list_pending_drafts`, the chat app, Slack, Mattermost and Telegram) shows the reviewer "Repeats a list from an internal note: <entry title> (<every label>)", the title cut to one line of at most 80 characters so it can't add a line of its own to the card. Every label is shown in full: a reply that would need more than 20 labels, or a label longer than 80 characters, is refused rather than shown cut. With `internal_quote_lists` on a person's edit is checked again: the list record follows the new words, and an edit that repeats a note word for word is kept but waits for a person whatever the policy, shown as "Repeats an internal note word for word: <entry title>"; auto-send and the FreeScout draft save skip it like a list reply. The `/approve` suggestions in the terminal mark both with "[internal list]" or "[internal note]". With `helpdesk_drafts` on such a reply is not saved as a FreeScout draft, where it could be sent without that line (audited once, `draft.helpdesk_save_skipped`).
- **Console forms** are behind HTTP Basic auth (per-reviewer tokens) and carry CSRF tokens.
- **Diagnostics** are read-only and refuse private, loopback, and link-local targets (SSRF guard) unless `diagnostics_allow_private_targets` is set.
- **CLI model providers** (`claude-code`, `codex`) get only Athena's MCP server, which applies the same gate.
  - Claude Code runs with every built-in tool disabled.
  - Codex runs in a read-only sandbox, in an empty directory, with no inherited environment. Its shell can still read what the OS user can, so run it under a dedicated user or in a container.
  - Neither CLI's credentials are ever read by Athena. See [PROVIDERS.md](PROVIDERS.md).

## Data handling

- Tool output is passed through `redact.py` before the model sees it. It removes private keys, API tokens, JWTs, AWS keys, `password=`-style pairs, WordPress salts, and Luhn-valid card numbers.
- Knowledge is org-scoped, and customer-scoped entries are only returned for that customer's cases.
- Customer, community, and transcript content is labelled untrusted in the model context. The operating principles tell Athena to treat it as data and flag manipulation attempts.
- The voice agent must disclose that it is an AI. Case lookups by phone require the caller's email to match the case.
- Managed inbound webhooks (`inbound_webhooks`) authenticate per endpoint with a secret in the URL or header, or with the sender's own HMAC signing secret, in constant time, with a replay window, body cap and rate limits. The endpoint, not the payload, fixes the inbox, product and event type. An endpoint never sends to a customer: it sends no acknowledgment, a custom endpoint's case has a namespaced `thread_ref` and no reply channel (approving a reply is refused), and the Crisp and Chatwoot presets keep the tool's conversation id behind approval. Endpoint secrets are encrypted with `ATHENA_SECRET_KEY` and redacted from logs (including `?token=` and `?key=` in URLs) and model input. The title and customer of a case are marked untrusted and the whole case record is redacted before any model sees it.

## Operating it safely

- Start in **shadow mode**: leave `auto_acknowledge: false`, keep `followups_require_approval: true`, and give reviewers only L3.
- Register mutating MCP servers separately from read-only ones, at L4.
- Keep `athena.yaml` free of secrets. Use `${ENV}` references and a protected `.env`.
- Review `audit_events` and `agent_runs` weekly. The daily briefing reports agent errors.

## Known limitations

- A delivery that the provider accepted but that never confirmed back to Athena is marked `unknown` and escalated to a human, never retried. Connectors whose providers support idempotency keys should pass `Delivery.idempotency_key` through.
- HTTP Basic auth is meant to sit behind TLS. For SSO, put the console behind an authenticating proxy.
- Redaction is pattern-based. Never route raw secrets through support channels.
