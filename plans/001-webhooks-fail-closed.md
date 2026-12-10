# Plan 001: Webhooks refuse unsigned requests when no secret is set

> **Executor instructions**: Read `plans/EXECUTOR.md` first. Follow this plan step by step and run each
> verification. If a STOP condition occurs, stop and report. When done, update this plan's row in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat e867427..HEAD -- src/athena/connectors src/athena/connector_forms.py src/athena/health.py`
> If an in-scope file changed, compare the excerpts below with the live code; on a mismatch, stop.

## Status

- **Priority**: P1
- **Effort**: S
- **Risk**: MED (an install with a webhook configured but no secret stops receiving events until a secret is set)
- **Depends on**: none
- **Category**: security
- **Planned at**: commit `e867427`, 2026-11-20

## Why this matters

`POST /webhooks/<connector name>` is published to the internet. Six connectors verify the request only *if* a secret
is configured, and the setup form marks the secret optional. On the production install an unsigned post to the
FreeScout webhook is accepted (HTTP 200). Anyone who can reach the host can create cases, inject messages under a
customer's name, close cases, or raise fake incidents. After this plan, a webhook with no secret answers 401 and
Health says which connectors are missing one.

## Current state

- `src/athena/web/app.py:187-206` — the route. It maps `PermissionError` to 401 and `ValueError` to 400. Do not change it.
- Each connector's check is skipped when the secret is empty:

```python
# src/athena/connectors/freescout.py:457-459
secret = self.setting("webhook_secret")
if secret and not hmac.compare_digest(headers.get("x-athena-secret", ""), secret):
    raise PermissionError("bad webhook secret")
```
```python
# src/athena/connectors/chatwoot.py:41-44  (verify)
secret = self.setting("webhook_secret")
if not secret:
    return
```
```python
# src/athena/connectors/crisp.py:118-123
secret = self.setting("webhook_secret")
if secret:
    ts, sig = headers.get("x-crisp-request-timestamp", ""), headers.get("x-crisp-signature", "")
    expected = hmac.new(secret.encode(), f"[{ts};{body.decode()}]".encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        raise PermissionError("bad Crisp signature")
```
```python
# src/athena/connectors/github.py:109-113      -> `if secret:` then HMAC of x-hub-signature-256
# src/athena/connectors/monitoring.py:20-23    -> `if token and not (...)` Bearer or x-athena-token
# src/athena/connectors/chatops.py:48-50       -> `if token and not ...` Bearer
```

- The FreeScout handler also trusts threads posted in the body and only reads the conversation from FreeScout when
  none were posted (`freescout.py:464-467`):

```python
if not (conv.get("_embedded") or {}).get("threads"):
    r = await self.http.get(f"{self.base}/api/conversations/{conv['id']}", params={"embed": "threads"}, headers=self.headers)
```

- `src/athena/connector_forms.py:50,57,63` — the form fields: `FormField("webhook_secret", "Webhook secret", "secret", False, ...)`
  (fourth argument is "required").
- `src/athena/health.py:20-24` defines `Check(level, area, text)` with `level` in `ok | warn | bad`; `collect()`
  (from line 27) builds the list; lines 66-72 list connectors with their `webhook_url`.
- Connectors that already fail closed and are the pattern to match: `slack.py:193`, `elevenlabs.py:21`,
  `mattermost.py:223`. Chatwoot's `verify` already checks a timestamp window (`tolerance: int = 300`); Crisp does not.

## Scope

**In scope**
- `src/athena/connectors/freescout.py`, `chatwoot.py`, `crisp.py`, `github.py`, `monitoring.py`, `chatops.py`
- `src/athena/connectors/base.py` (one small helper)
- `src/athena/connector_forms.py`, `src/athena/health.py`
- `tests/test_webhook_auth.py` (create)
- `docs/CONNECTORS.md` (one paragraph)

**Out of scope**
- `src/athena/web/app.py` — the route already maps errors correctly.
- Polling (`poll()` methods). Polling keeps working without a webhook secret; do not touch it.
- `slack.py`, `mattermost.py`, `elevenlabs.py`, `telegram.py`.

## Steps

### Step 1: One helper that fails closed

In `src/athena/connectors/base.py`, add a method on `Connector`:

```python
def webhook_secret(self, key: str = "webhook_secret") -> str:
    """The secret a webhook must prove it knows. No secret set means no webhook: the caller gets 401."""
    secret = self.setting(key)
    if not secret:
        raise PermissionError(f"connector '{self.name}' has no {key.replace('_', ' ')}: set one before using its webhook")
    return str(secret)
```

**Verify**: `$PY -m ruff check src` → `All checks passed!`

### Step 2: Use it in the six connectors

Replace each `secret = self.setting(...)` / `if secret ...` with `secret = self.webhook_secret()` (for monitoring
and chatops: `self.webhook_secret("token")`) and make the comparison unconditional. In `chatwoot.verify`, remove the
early `return`. In `crisp.handle_webhook`, also refuse when the timestamp is not digits or is more than 300 seconds
from now (copy Chatwoot's check; note Crisp timestamps may be in milliseconds: accept either seconds or
milliseconds by dividing values above 10**11 by 1000).

In `freescout.handle_webhook`, always read the conversation from FreeScout by id and ignore posted threads:
remove the `if not (conv.get("_embedded") ...)` condition so the GET always runs.

**Verify**: `$PY -m pytest -q -p no:cacheprovider tests -k "webhook or freescout or chatwoot or crisp or github or monitoring"` → all pass.
Existing tests that post without a secret will fail: fix them by giving the test connector a secret and sending the
header or signature, never by weakening the check.

### Step 3: Form and Health

- `connector_forms.py`: keep the three `webhook_secret` fields optional (a form field's "required" flag is fixed
  per type, and FreeScout and Crisp can also poll). Change each hint to say what happens without it. FreeScout:
  "Needed only if FreeScout calls Athena's webhook. Without it the webhook answers 401 and Athena polls instead."
  Chatwoot and Crisp: "Without it this connection's webhook answers 401."
- `health.py` `collect()`: for each connector with `"webhook" in c.capabilities` and no secret (`webhook_secret`,
  or `token` for monitoring/manual types), add
  `Check("warn", "webhooks", f"{c.name}: no webhook secret, so its webhook is closed")`.

**Verify**: `$PY -m pytest -q -p no:cacheprovider tests -k "health or connector_forms or setup"` → all pass.

### Step 4: Tests

Create `tests/test_webhook_auth.py`, modeled on how `tests/test_slack.py` builds its own `TestClient` from
`tmp_path` (lines 113-115; there is no shared `client` fixture) and posts to `/webhooks/<name>` in
`test_signed_requests_only`. One parametrized test per connector type
(freescout, chatwoot, crisp, github, monitoring, manual):

1. no secret configured → 401, and no case, message or incident row was created;
2. secret configured, missing or wrong signature → 401;
3. secret configured, correct signature → 200.

Plus: `test_freescout_webhook_reads_the_conversation_from_freescout` (posted threads are ignored; the fake HTTP
transport is asked for the conversation), and `test_crisp_refuses_an_old_timestamp`.

**Verify**: `$PY -m pytest -q -p no:cacheprovider tests/test_webhook_auth.py` → all pass.

## Done criteria

- [ ] `grep -nE "if (secret|token) and not|if not secret:|if secret:" src/athena/connectors/{freescout,chatwoot,crisp,github,monitoring,chatops}.py` returns nothing in `handle_webhook`/`verify`
- [ ] `$PY -m pytest -q -p no:cacheprovider tests` passes, including the new file
- [ ] `$PY -m ruff check src tests` → `All checks passed!`
- [ ] `docs/CONNECTORS.md` says a webhook without a secret is closed
- [ ] `plans/README.md` row updated

## STOP conditions

- A connector's signature scheme in the code differs from the excerpts above.
- More than about ten existing tests depend on unsigned webhooks in ways a fixture secret cannot fix.

## Deploy notes (for the operator)

Production currently has **no** FreeScout webhook secret and relies on polling, so nothing breaks. If FreeScout is
later configured to call the webhook, set the same secret on both sides first. After deploy:
`curl -s -o /dev/null -w "%{http_code}" -X POST -H 'content-type: application/json' -d '{}' https://athena.flywp.dev/webhooks/freescout`
must print `401`.

## Maintenance notes

Any new connector with the `webhook` capability must call `self.webhook_secret()`; the test file is parametrized so
adding the type there is one line. Reviewers: check that no branch still returns events before the comparison.
