# Plan 044: Managed inbound webhook endpoints

> **Executor instructions**: Read `plans/EXECUTOR.md` first. The spec is GitHub issue #78. Plan branches do not edit
> `plans/README.md` (see PROGRESS.md).

## Status

- **Result**: DONE on `feature/78-inbound-webhook-endpoints`, merged with `r11/integration`. Behind
  `features: {inbound_webhooks: true}`, off until an Admin turns it on.
- **Priority**: P2
- **Effort**: L (service, API, Settings page, migration, tests, docs)
- **Depends on**: connectors and intake (`events.py`), the `connections` permission (`permissions.py`), the secret box
- **Category**: feature (intake)
- **Migration**: `1303_inbound_webhooks.py` (1302 is plan 030's)

## Why this matters

A helpdesk or chat tool that is not a built-in connector (or a built-in one that signs its own way) had no way to open
cases without code. Each sender now gets its own URL and secret, bound to one inbox, so it can be revoked on its own and
can only ever feed that inbox's scope.

## What it does

- `POST /webhooks/in/<id>` creates a customer message on the endpoint's inbox. `/api/webhook-endpoints` and Settings →
  Webhooks manage endpoints (create, update, disable, rotate, delete by typed name, test delivery, delivery log).
- **Authentication, by who makes the secret.** The default is Athena's secret in the URL (`?key=` or `?token=`) or a
  header, for senders that cannot sign (Crisp website hooks, Chatwoot before 4.13). Senders that sign with their own
  secret (Crisp plugin hooks, Chatwoot 4.13+, GitHub) use a `signature` scheme and a pasted `signing_secret`, which is
  encrypted, never shown again, and rotated the same way.
- **Binding.** Inbox, product and event type come from the endpoint. The effective product is the endpoint's own, else
  the inbox's attached product (`ConnectorRecord.product_id`); a contradiction is refused at create and gives a 422
  `binding_conflict` at delivery. Intake only joins cases of that product. A retried event (`Event.payload`, migration
  1201) keeps its binding.
- **Never sends.** No acknowledgment (`Dispatcher.acknowledge` refuses endpoint cases; intake skips it). A custom
  endpoint's `thread_ref` is `in:<endpoint id>:<ref>` and the case has `meta.no_reply_channel`; `has_reply_channel`
  guards delivery, closing, assigning and helpdesk lookups, and `approve` refuses a customer reply there. The Crisp and
  Chatwoot presets keep the tool's own conversation id and stay behind approval.
- **Model input.** Title and customer are marked untrusted; the whole case record and the task are redacted
  (`case_snapshot`, `_case_task`, `brain.py`, `verification.py`, `Toolbox.run` for `get_case`).
- **Logs.** `?token=` and `?key=` are stripped from Athena's own logs (`redact.forget_url_secrets`). DEPLOYMENT.md says
  the reverse proxy's access log must drop the query string for `/webhooks/in/`.

## Done when

- [x] The flag is off by default and `FEATURE_NEEDS` has its row.
- [x] Every B and C item of the integration review has a test (`tests/test_inbound.py`).
- [x] `pytest -n 2 -q` and `ruff check src tests webui` pass on the integration base.
- [x] CONNECTORS.md has the Crisp (both paths) and Chatwoot walkthroughs; DEPLOYMENT.md, SECURITY.md, FEATURES.md and
  CHANGELOG.md say what changed.

## Deploy notes

- The migration runs on its own at startup. Turn the flag on in `athena.yaml`; nothing else changes until an endpoint
  is made.
- Behind a reverse proxy: set `web.trusted_proxies`, keep `/webhooks/in/` public, and drop the query string from the
  proxy's access log for that path. With several workers, rate limits and the failed-attempt throttle are per worker.
