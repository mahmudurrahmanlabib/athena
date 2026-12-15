# Plan 011: Six small authorization and data-exposure fixes

> **Executor instructions**: Read `plans/EXECUTOR.md` first. Each step is independent: finish and verify one before
> starting the next, and commit per step. If a STOP condition occurs, stop and report. When done, update this
> plan's row in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat e867427..HEAD -- src/athena/web/flags_api.py src/athena/issues.py src/athena/web/issues.py src/athena/accounts.py src/athena/remote_mcp.py src/athena/web/setup_routes.py src/athena/setup.py src/athena/connectors/email.py src/athena/connector_tests.py src/athena/web/app.py`

## Status

- **Priority**: P2
- **Effort**: M (six S-sized steps)
- **Risk**: LOW
- **Depends on**: none
- **Category**: security
- **Planned at**: commit `e867427`, 2026-11-20

## Why this matters

Each item is a narrow gap where a check that exists elsewhere is missing on one route. None is dramatic alone;
together they are the difference between "roles are enforced" and "roles are mostly enforced".

## Steps

### Step 1: Marking a customer VIP respects product scope

`src/athena/web/flags_api.py:82-92`:

```python
@router.post("/customers/{customer_id}/vip", dependencies=[Depends(flags_on)])
async def set_vip(customer_id, payload, r: Reviewer = Depends(reviewer)):
    athena.riskflags.set_vip(customer_id, vip, actor=r.id, ...)
    if vip: await athena.riskflags.flag_open_cases_vip(customer_id)
    return athena.riskflags.for_customer(customer_id)          # unfiltered
```

The GET above it (`:71-80`) filters flags to cases the caller can see with
`scope_for(athena.identity.get(r.id)).filter_cases(...)`. Fix: before changing anything, require that the customer
has at least one case the caller's scope allows (else 404 "unknown customer"), require
`permissions.allows(principal, "work_cases")`, and filter the returned flags exactly as the GET does.

**Verify**: new test in `tests/test_riskflags.py`: `test_vip_needs_a_visible_case_and_hides_other_teams_flags`.

### Step 2: "File issue" checks permission before it creates a revision

`src/athena/issues.py:190-206` `file()` calls `dispatcher.create_draft(...)` (which supersedes the pending draft in
the thread) and only then `dispatcher.approve(...)`, where reviewer and scope are checked. Fix: before
`create_draft`, check that the approver is a reviewer, that the draft's case is in their scope, and that
`policy.can_approve(approver, d.required_level, product_id)` holds; raise `DispatchError("you can't approve this
draft")` otherwise. Find the dispatcher's existing private checks (`grep -n "_out_of_scope\|is_reviewer" src/athena/dispatch.py`)
and call them, or add one public helper `dispatcher.may_approve(draft_id, approver) -> None` there if a private
one must be exposed (then `dispatch.py` joins this step's scope for that one method).

**Verify**: new test `test_filing_an_issue_you_cannot_approve_changes_nothing` (the original draft is still pending).

### Step 3: Signing someone out everywhere also ends their connected Claude apps

`src/athena/accounts.py:623-630` `revoke_sessions` only revokes `UserSession` rows. It is what sign-out-everywhere,
password reset and disabling an account call. Remote MCP grants (model `OAuthToken` in `src/athena/db_mcp.py:51`, imported as `TokenRow` in
`src/athena/remote_mcp.py:43`; refresh tokens last 30 days) keep working, and `_active` (`remote_mcp.py:259-262`) only
checks "disabled" and "must change password", so they resume after the person picks a new password. Fix: in
`revoke_sessions`, when `keep` is None, also set `revoked_at = now()` on every unrevoked `TokenRow` of that user
(read `remote_mcp.py:250-258` for how a grant is revoked). Audit `user.mcp_grants_revoked` with the count.

**Verify**: new tests in `tests/test_accounts.py`: after reset, disable and sign-out-everywhere, a previously valid
MCP access token and refresh token are both refused.

### Step 4: First-run setup closes once any Admin exists

`src/athena/web/setup_routes.py:219-220`: `first_run()` is `not accounts.admins_with_password()`, so an install
whose Admins came from `athena.yaml` without passwords keeps `/setup/admin` open and prints a new setup token to
the log at every start (`src/athena/setup.py:296-303`); the token never expires. Fix: `first_run()` is true only
when there is **no enabled Admin account at all** (`accounts.admins()`); give the token a 24-hour lifetime (store
its creation time next to the hash in kv and refuse older ones); burn the token whenever an Admin is created by
any path.

**Verify**: `$PY -m pytest -q -p no:cacheprovider tests/test_setup_wizard.py` + new tests
`test_setup_is_closed_when_a_yaml_admin_exists`, `test_the_setup_token_expires_after_a_day`.

### Step 5: The email connector verifies certificates

`src/athena/connectors/email.py:27` opens `imaplib.IMAP4_SSL(host, port)` and `:72-75` opens
`smtplib.SMTP_SSL(...)` / calls `smtp.starttls()` with no SSL context. Python's default for these does not verify
the certificate. Fix: build one context with `ssl.create_default_context(cafile=self.setting("ca_file") or None)`
and pass it to all three calls (`ssl_context=` for IMAP4_SSL, `context=` for SMTP_SSL and `starttls`). Do the same
at `src/athena/connector_tests.py:185-199`. Add `FormField("ca_file", "CA bundle path", "text", False, "Only for a
mail server with a private certificate.")` to the email form in `connector_forms.py`.

**Verify**: new test `test_the_email_connector_verifies_certificates` (monkeypatch `imaplib.IMAP4_SSL` and
`smtplib.SMTP` to capture the context; assert `verify_mode == ssl.CERT_REQUIRED` and `check_hostname`).

### Step 6: A phone caller cannot redirect another customer's replies

`src/athena/web/app.py:682-692`: the voice tools `create_support_case`, `request_callback` and
`request_human_transfer` build an event with `case_id=p.get("case_id")` and `"reply_to": p.get("email")` straight
from the caller-influenced payload. The other voice tools go through `verified_case(s)` (`:645-651`), which
requires the case's customer email to match. Fix: for these three tools, pass `case_id` only when
`verified_case(s)` returns the case; otherwise create a new case (drop `case_id`).

**Verify**: new test next to the existing voice-tool tests in `tests/test_web.py` (about line 83; not
`tests/test_chat_voice.py`, which tests read-aloud): `test_a_caller_who_names_someone_elses_case_gets_a_new_case` (the other case's status, drafts and destination are
unchanged).

(Hiding customer details in Telegram team notices is done in plan 012, which rewrites the same function.)

## Scope

**In scope**: the files named in each step, `src/athena/connector_forms.py` (one field), `src/athena/db_mcp.py`
(read only), and the matching test files. `src/athena/dispatch.py` only if step 2 needs the one public helper.

**Out of scope**: `src/athena/events.py` (the email-thread destination overwrite is fixed in plan 013),
`src/athena/tools.py` (plan 010), `src/athena/web/products.py` (plan 002), `src/athena/connectors/telegram.py`
(plan 012).

**Merge note**: plans 013 and 017 (same wave) also edit `src/athena/web/app.py` (the webhook loop and the work
routes; yours is the voice tools block), and plan 015 edits `accounts.create` while you edit
`accounts.revoke_sessions`. Different functions: a plain merge works.

## Done criteria

- [ ] Each step has its named test(s) and they pass
- [ ] Full console suite passes; ruff clean
- [ ] `grep -n "IMAP4_SSL(host, int" src/athena/connectors/email.py` → no match without `ssl_context`
- [ ] `plans/README.md` row updated

## STOP conditions

- Step 3: `TokenRow` has no per-user column (then revoke by grant: find the user's grants first).
- Step 4: an existing install relies on re-running first-run setup with a passwordless YAML Admin (the production
  install does not: its Admin has a password).
- Step 5: the project supports Python versions where the context parameter names differ.

## Deploy notes

Step 3 means everyone who connected a Claude app to Athena must reconnect it after their next password reset.
Step 5: a mail server with a self-signed certificate needs `ca_file` set before upgrading (production uses no
email connector).

## Maintenance notes

When a new route takes an id from the path or body, the review question is always: "which scope filter proves
this caller may see that object?" The tests here are the examples to copy.
