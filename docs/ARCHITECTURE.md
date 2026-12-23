# Architecture

Athena reduces the seven-layer, eleven-agent design in the original brief to one process with clear internal boundaries.

| Brief layer | Athena |
|---|---|
| 1. Data and event sources | `connectors/*` → `InboundEvent` |
| 2. Workflow orchestration (n8n) | `runtime.py` proactive loop + `supervisor.py` (n8n can still post to `/api/events`) |
| 3. Case management (FastAPI + Postgres) | `db.py`, `events.py`, `dispatch.py`, `supervisor.py`: the source of truth |
| 4. Multi-agent intelligence (Hermes) | `brain.py` + `providers/`: one agent (Claude by default) wearing ten hats (`skills/`) |
| 5. Shared memory | `knowledge.py`: sourced, versioned, tenant-scoped, review-gated |
| 6. Human operations (AgentWebUI) | `web/` console and Agent WebUI-compatible chat (`web/chat.py`: Vercel AI SDK stream, AG-UI), the terminal UI (`tui.py`), Telegram buttons, ACP clients |
| 7. Communication and execution | `dispatch.py` → connector `deliver()`; actions → approved tool execution |

## Principles carried over from the brief

1. **The database is authoritative.** The model and workflow runs are not. Every state change is a row, and every decision is an audit event.
2. **Policy lives in code.** `Policy.needs_human(level)` is checked when a tool is called (`Toolbox.call`) and again when anything is delivered (`Dispatcher._verify_authorization`).
3. **An approval binds to bytes.** It records the draft revision and a SHA-256 hash of body, subject, channel, destination, and action. Any edit creates a new revision, and approvals expire after `approval_ttl_hours`.
4. **Delivery is idempotent.** The `outbound.idempotency_key = <draft>:r<revision>` key is unique. A second execute returns the existing `sent` row. A send that never confirmed becomes `unknown` and is escalated to a human; it is never retried automatically.
5. **The supervisor is deterministic.** Follow-ups, ready-to-close marks, first-response SLA, stalled cases, overdue engineering updates, and stuck deliveries all run without the model. With `features.jev_supervisor`, Jev's typed answers feed it (see [The supervisor](#the-supervisor-jev-judges-code-decides)); without an answer it runs as before.
6. **Resolution needs evidence.** `Supervisor.resolve()` rejects an empty evidence list. Follow-ups are scheduled only from a real resolution, and only fire while the case is still resolved.

## Case lifecycle

```
new ──triage──► triaged/investigating ──draft info_request (approved)──► awaiting_customer
 │                    │   ▲                                                 │ customer replies
 │                    │   └─────────────────────────────────────────────────┘ (stale drafts superseded,
 │                    ├──escalate_to_engineering──► escalated                    follow-ups cancelled)
 │                    └──draft_resolution (approved, evidence) ──► resolved
 │                                                                     │ +24h follow-up 1 (approval)
 │                                                                     │ +72h follow-up 2 (approval)
 │                                                                     │ +48h no reply → ready to close → a person closes → learning pass
 └── any inbound on resolved/closed (within reopen window) ──► investigating (reopened)
```

### Sort, then route (Jev triage)

Before any Brain run on a customer's new message, Jev answers typed questions about it, and code routes on the
answers (`jev_triage.py`, sprint task F). Jev judges; the decision is the table in `jev_triage.route()`:

```
new customer message ──► Jev (one request): spam? no reply needed? which product? urgency (sev1-4)?
                         next action's level (L0-L5)? security risk? data risk? needs a deep look?
   │
   ├─ Jev can't answer (off, no key, over budget, an error) ──► fallback: today's path, the Brain decides
   ├─ security or data risk not ruled out (p >= 0.3) ────────► Brain (deep when the risk is likely)
   ├─ spam (p > 0.7) ─────────────────────────────────────────► mark spam      ┐ no Brain run; a person
   ├─ no reply needed (p > 0.7) ──────────────────────────────► mark no_reply  ┘ closes (closing.py)
   ├─ a verified knowledge answer (knowledge.best_verified_answer, features.knowledge_answers)
   │      ──► the draft model adapts that entry in one call (knowledge_answers.py); no fit or a failure: Brain
   └─ anything else ──────────────────────────────────────────► Brain via the model router (task B);
                                                                 deep for sev1, an L4/L5 action, or a deep look
```

An answer between 0.3 and 0.7 is unsettled and never marks or skips anything. In mode `on`, Jev's severity and product
fill a case's own only when nothing else set them, and the route goes in `case.meta.route` for the router. Every
triage is audited (`jev.triage`, with each answer and the route, "fallback" when Jev couldn't answer). A message is
triaged once.

`jev_triage: shadow` (athena.yaml) asks Jev and records its route next to what the Brain then did (`jev.shadow`:
drafts made, marks set, whether they agree), and changes nothing anyone sees. Run it for the first days, then
`jev_triage: on`. The default is `off`, and `features.jev` must be on for either.

### The supervisor (Jev judges, code decides)

The supervisor (`supervisor.py`) runs every tick on plain code: SLA clocks, follow-up and mark schedules, auto-assign
(`assign.py`) and notices. With `features: {jev: true, jev_supervisor: true}`, Jev answers typed questions at the four
points that turn on what people wrote (`jev_supervisor.py`, sprint task G), and code decides:

| When | Jev is asked | Code does |
|---|---|---|
| A follow-up is due, after the code rules let it through | Is a follow-up useful? Did the fix work? | Not useful: no draft. The fix worked too: mark ready to close, and drop the other follow-up. Follow-up 2 held without a confirmed fix: the mark is scheduled as if it had gone out |
| The mark is due (48 h after follow-up 2) | Is it ready to close? | Clearly not: no mark and no notice (audit `case.mark_held`) |
| The customer wrote on a resolved case (asked on the next tick) | Did the fix work? Is it ready to close? | Both yes: mark ready to close and tell the team. The case stays reopened |
| A stall alert is due | Who is it waiting on? Is the customer chasing? | Chasing: the alert says so. Waiting on the customer and not chasing: no alert today (audit `stall.held`) |

Yes is above 0.7 and no is below 0.3. Anything between, and any time Jev can't answer (flag off, no key, over budget, an
error), is the plain rule, unchanged. If the case moves on while Jev is answering, the answers are dropped. After one
failed ask Jev isn't asked again until the next tick.

Jev only holds back a draft or a notice, or adds a mark. It sends nothing, changes no status and closes nothing: a
person closes (`closing.py`). Each answer is audited (`jev.judged`) and kept on the case with its confidence
(`case.meta.judgments`); the case page and the chat cards show it as "Jev: chasing, 0.91". A new customer message clears
them.

## Event contract

```json
{
  "event_id": "evt_…",
  "event_type": "case.message.received",
  "schema_version": 1,
  "organization_id": "acme",
  "case_id": null,
  "source": "helpdesk",
  "idempotency_key": "thread:8812",
  "correlation_id": null,
  "timestamp": "2026-10-29T09:00:00",
  "payload": { "thread_ref": "4821", "subject": "…", "body": "…", "customer": { "email": "…" } }
}
```

Types: `case.message.received`, `voice.call.completed`, `monitor.alert`, `community.item`, `web.changed`, `release.published`, `dev.issue.updated`. Unknown types become internal cases. External automations (n8n, Zapier, cron) can post the same shape to `POST /api/events` with the intake token.

## Incident correlation

`monitor.alert` messages are normalized: hosts, URLs, ids, and numbers are stripped. While an incident is open, alerts that share a signature within `incident_correlation_minutes` attach to it as `incident_resources`. When every resource reports up, the incident moves to `recovering` (not resolved), and Athena verifies with fresh checks before resolving it with evidence.

## Data model

`customers`, `cases`, `messages`, `events`, `audit_events`, `drafts`, `approvals`, `outbound`, `scheduled_jobs`, `incidents`, `incident_resources`, `dev_issues`, `knowledge` (+ `knowledge_fts` on SQLite), `search_docs` (global search; filled by database triggers, + `search_fts` on SQLite), `agent_runs`, `model_calls`, `kv`, `products`, `team_members`, `quest_log`, `schema_migrations`.

All tables are org-scoped where it matters. Knowledge is additionally scoped per customer: an entry with `customer_id` is only ever returned for that customer's cases.

### Migrations

`Database.create_all()` runs on every start. It creates the base tables, then runs each file in `src/athena/migrations/` that this database hasn't had, in order, and records it in `schema_migrations`.

- Files are numbered `NNNN_what.py`: `00xx` for the base and shared contracts, `01xx` for Phase 1, `02xx` for Phase 2, and so on, so phases built in parallel don't collide. Two files with the same number stop Athena at start.
- A file lists the tables it creates in `TABLES` and changes the schema in `upgrade(engine)`. It must be safe to run twice, because `athena serve` and `athena acp` may start against one database at once. The helpers `create_tables`, `add_column` and `create_index` handle that.

## Contracts for later phases

These interfaces exist so later phases can be built in parallel without reworking each other's code. Each does the simplest thing today.

| Contract | Where | Today | Later |
|---|---|---|---|
| **Identity.** A `Principal` (id, email, role, max level, Slack, Mattermost and Telegram ids) from an `IdentityProvider`: `get(id)`, `find_by_chat(surface, user_id)`, `find_by_email(email)`, `all()`. | `identity.py`, `athena.identity` | `ConfigIdentityProvider` reads the reviewers in athena.yaml. | Accounts in the database (R15). The dispatcher, tool gate, and chat bots already ask the provider, never `config.reviewer()`. |
| **Scope.** `scope_for(principal)` returns a `Scope` with `filter_cases(query)` and `allows(product_id)`. | `scope.py` | Allows everything. | Per-product and per-team access (R18). Case list and read paths already call it. |
| **Products.** A `products` table (id, slug, name, settings), seeded from `products:`, and `cases.product_id`. | `products.py`, `athena.products` | Intake and `update_case` set `product_id` when the product name matches. | Product onboarding (R5–R7), routing and per-product SLAs. |
| **Notices.** `Dispatcher.notify_team(text, *, draft=None, case=None, kind=None)` and `Connector.notify(text, *, draft=None, case=None, kind=None)`. `case` is `Dispatcher.case_brief()`: id, title, product, severity, kind, status and console link, with no customer details. `kind` is one of `dispatch.NOTICE_KINDS`. | `dispatch.py`, `connectors/base.py` | Supervisor and runtime notices name their case and kind. | Chat bots route and thread by them. Connectors whose `notify()` takes neither keep working. |
| **Feature flags.** `features:` in athena.yaml and `config.feature("name")`. Names live in `config.FEATURES`. A connector class with `feature = "name"` stays off until the flag is on. | `config.py` | Every Phase 1 feature is off by default. `athena doctor` lists flags and connectors left off. | Remove a flag once its feature is always on. |

## Learning loop

Every miss becomes a tested fix: pattern, then fix, then replay on past cases, then a person approves, then ship
(`evals.py`, sprint task N, `features: {eval_cases: true}`).

```
reviewer rejects a draft (Slack, console, API) ─┐
reviewer edits a draft substantively ────────────┴─► eval_cases row: the customer's message and a short thread,
  (similarity < 0.9, or it fixed a fact or a policy)    the bad draft, the expected fix or the reject reason (scrubbed)
                                                            │
athena eval replay --since 7d --change model=<id> | prompt=<file>
  each case drafted twice in shadow: today's setup and the changed one; one model call each, no tools,
  nothing written to a case, a draft or a helpdesk
                                                            │
report: per case better / same / worse (closer to the expected fix than today's draft by more than 0.05, in code,
  not by a model), "needs a person" for rejects (no expected text), and the cost delta (tokens; dollars with prices)
                                                            │
--post: to the team (notice eval_report) ──► a person: athena eval approve <report> --as <them> (audit eval.approved)
                                                            │
the operator ships the change; nothing is applied by Athena
```

Eval cases live in the database, not in files: they hold customer text, so retention unlinks them from a purged case
like draft edits. `--change rule=...` (routing) comes once task F stores Jev's raw answers to replay against.

## Trace and cost

Every model call is one row in `model_calls`, and each case shows its timeline and what it cost (`ledger.py`,
`trace.py`, sprint task D, `features: {model_ledger: true}`; off, nothing is written and no trace is shown).

```
Anthropic provider ──── one row per request: tokens (cache reads apart), cost from the price table ──┐
OpenRouter / OpenAI ─── one row per completion: OpenRouter's own usage.cost, else the price table ──┤
Claude Code / Codex ─── one row per run (the CLI hides its calls), tokens only ──────────────────────┼─► model_calls
Jev ─────────────────── one row per ask, purpose jev, "<caller's purpose>:<question ids>" ──────────┘   case, run,
                                                                                                         purpose, cost
GET /api/cases/{id}/trace, the case page:
  event in ─► sort (jev.triage) ─► route ─► draft (runs) ─► check ─► gate (level) ─► approval ─► send ─► mark
  each step with its model calls' cost; the total is every row on the case
```

- **Who writes.** Brain.run, the draft checker and `athena eval replay` give each run a ledger (`RunRequest.ledger`); the
  provider writes one row per request with the run's `case_id` and `run_id`. The purpose comes from the run's origin
  (`proactive` and `draft` are `draft`, `verify` is `check`, chats are `ask`), or from `ctx.extra["purpose"]` when the
  caller says (`holding`, `triage`). Other code calls `ledger.record_model_call(athena, *, provider, model, purpose, ...)`;
  it never raises.
- **Prices.** OpenRouter's reply carries the call's cost. Otherwise `ledger.PRICES` (Anthropic's list prices, per
  million tokens: input, output, cache read; a cache write is 1.25 times input), overridden per model by `prices:` in
  athena.yaml. A model with no price is recorded with its tokens and a null cost, and the trace counts it as unpriced.
- **The trace** is built from tables Athena already keeps: `events` (in), the audit log (sort, route, draft, check, gate,
  approval, send, mark), `agent_runs` with their calls folded in, and the ledger rows outside a run (Jev). Route is read
  from Jev's sort and from assignments, the gate from the level a draft was created at. Same sign-in and product scope as
  `GET /api/cases/{id}`.
- **Spend.** `ledger.spend(db, since=..., by="day" | "model" | "purpose" | "provider" | "product" | "asker")` totals calls for
  metrics; `ledger.case_cost(db, case_id)` totals one case. Retention unlinks a purged case's rows, so the spend stays.
  A chat's rows also name who asked (`asker`); `ledger.asker_cost(db, asker)` is what they have cost today.

## The agent loop

`Brain` owns each run (system prompt, cancellation, `agent_runs` accounting) and delegates the model calls to a provider in `providers/`. The in-process providers (`anthropic`, `openrouter`, `openai`) run Athena's own tool loop, described below. The CLI providers (`claude-code`, `codex`) run the vendor's agent loop with Athena's tools exposed over MCP (`athena mcp-serve`), and the autonomy gate still runs inside Athena on every call. See [PROVIDERS.md](PROVIDERS.md).

With `provider: anthropic`, each request carries:

- a stable system prompt: `skills/athena.md` plus all hats and the org line;
- the full tool list, sorted for cache stability;
- adaptive thinking (summaries streamed to ACP);
- the configured `effort`;
- top-level `cache_control`;
- `fallbacks: "default"`.

It runs tools sequentially, returns every tool result in one user message, and appends assistant content unchanged, which keeps thinking blocks valid. It stops on `end_turn`, `refusal`, `max_tokens`, cancel, or `max_turns`.

Tool output is redacted (`redact.py`) before the model sees it. Customer messages reach the model inside the case record marked `"untrusted": true`.

Proactive runs are limited per case (6 per hour) and back off after 3 consecutive failures, after which the case is handed to a human.
