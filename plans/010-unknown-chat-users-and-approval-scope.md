# Plan 010: A chat with no known person gets no one else's access, and approvals honor per-product levels

> **Executor instructions**: Read `plans/EXECUTOR.md` first. Follow this plan step by step and run each
> verification. If a STOP condition occurs, stop and report. When done, update this plan's row in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat e867427..HEAD -- src/athena/tools.py src/athena/connectors/chat_bot.py src/athena/connectors/slack.py src/athena/connectors/mattermost.py src/athena/acp/server.py webui/agentwebui/athena.py webui/agentwebui/server.py src/athena/web/templates/case.html`

## Status

- **Priority**: P1
- **Effort**: M
- **Risk**: MED (editor and terminal users rely on the implicit operator; that path must keep working)
- **Depends on**: 005 (both touch `src/athena/acp/server.py`; different functions)
- **Category**: security
- **Planned at**: commit `e867427`, 2026-11-20

## Why this matters

When Athena cannot tell who is driving a chat, it falls back to the reviewer marked `acp: true` in `athena.yaml`
(usually a Lead) and uses that person's access. The fallback was meant for a developer's own terminal or editor,
but it also applies to a Slack, Mattermost or Telegram user who is not mapped to an account, and to a chat-app
request whose session lookup came back empty. Such a user can read any case and run every tool that needs no
approval. Separately, the approval card shown in chat checks the person's global level, not their level for the
product in question, and ignores a per-product tool level when the case id arrives in the tool's input.

## Current state

```python
# src/athena/tools.py:156-159  (_chat_refusal)
who = ctx.operator or next((r.id for r in athena.config.reviewers if r.acp), None)
p = athena.identity.get(who) if who else None
if p is None:
    return None                      # nobody known: nothing is refused
# tools.py:225-230  (tool_scope)
if ctx.origin in UNSCOPED_ORIGINS:
    return Scope(None)
who = ctx.operator or next((r.id for r in athena.config.reviewers if r.acp), None)
return scope_for(athena.identity.get(who) if who else None)
```

```python
# tools.py:97-101  (Toolbox.call)
level = athena.levels.for_tool(tool, ctx.case_id)  # the product's override, never below the floor
if tool.confirm or athena.policy.needs_human(level):
    operator = athena.identity.get(ctx.operator or next((r.id for r in athena.config.reviewers if r.acp), None))
    if permission is not None and operator is not None and athena.policy.can_approve(operator, level) \
            and athena.policy.approvals_required(level) == 1:
```

`Policy.can_approve(reviewer, level, product_id=None)` (`src/athena/policy.py:44-52`) applies the per-product level
only when `product_id` is passed. The dispatcher passes it (`src/athena/dispatch.py:216`); `Toolbox.call` does not.

```python
# src/athena/connectors/chat_bot.py:420,431
who = await self.principal(msg.user)          # None when the chat user isn't mapped to an account
result = await self.ctx.runtime.ask(prompt, origin=self.surface, operator=who.id if who else None, case_id=case_id)
```

`ChatBot.principal` (`chat_bot.py:239-256`) also falls back to the email the chat platform reports, even when the
matching account already has a different explicit chat id.

```python
# src/athena/acp/server.py:327-346  (session/prompt): `person = _person(params)`; a missing person is allowed
# webui/agentwebui/athena.py  prompt_meta():
person = await person_meta(request, target)
if bridge.per_person and person is None:
    return None  # signed in per person, but no person: say nothing     <- the prompt is still sent, with no _meta
```

Origins: `ctx.origin` is `"acp"` for editor/chat-app sessions, `"cli"` for the terminal, the bot's surface name
(`"slack"`, `"mattermost"`, `"telegram"`) for chat bots, `"proactive"` for background work. `UNSCOPED_ORIGINS` is
defined near the top of `tools.py`.

Also in scope because it is in `tools.py`: `link_dev_issue` (`tools.py:539-543`) stores the model-supplied `url`
unchanged and `src/athena/web/templates/case.html:35` renders it as `<a href="{{ i.url }}">`; a non-web scheme there
would run in the console's origin when clicked.

## Scope

**In scope**: `src/athena/tools.py`, `src/athena/connectors/chat_bot.py`, `src/athena/connectors/slack.py` and
`mattermost.py` (their `lookup_email` methods only), `src/athena/acp/server.py` (the `session/prompt` handler only), `webui/agentwebui/athena.py` (`prompt_meta`) and `webui/agentwebui/server.py`
(only the two call sites of `prompt_meta`), `src/athena/web/templates/case.html`, `src/athena/issues.py` (`_link`
URL check only), tests.

**Out of scope**: `src/athena/policy.py`, `src/athena/scope.py`, `src/athena/dispatch.py`, the Slack/Mattermost
signature code, `src/athena/remote_mcp.py`.

**Merge note**: plan 017 (same wave) renames a button in `case.html` line 6 and plan 014 edits
`webui/agentwebui/server.py` (`_frame_policy`); your edits are at `case.html:35` and the two `prompt_meta` call
sites. Different lines: a plain merge works.

## Steps

### Step 1: The operator fallback is for the operator's own tools only

In `tools.py`, add one helper and use it in the three places above:

```python
OPERATOR_ORIGINS = frozenset({"acp", "cli"})  # a developer's own editor or terminal: the `acp: true` reviewer drives it

def driver(athena: Athena, ctx: ToolContext) -> Principal | None:
    """Who is driving this run: the named person; for the operator's own editor or terminal, the `acp: true`
    reviewer; otherwise nobody."""
```

- `tool_scope`: with nobody driving and an origin outside `UNSCOPED_ORIGINS`, return `scope_for(None)` (sees
  nothing once per-team access is on; read `scope.py:142-146`).
- `_chat_refusal`: with nobody driving and a chat-bot origin, refuse every tool that changes something with
  "I can't tell who you are in Athena, so I can only answer from what everyone may see. Ask an Admin to link your
  chat account." Read-only tools stay available within `scope_for(None)`.
- `Toolbox.call`: use `driver(...)` for `operator`.

**Verify**: `$PY -m pytest -q -p no:cacheprovider tests -k "tools or scope or acp or slack or mattermost"` → pass.

### Step 2: Approval cards honor the product

In `Toolbox.call`: resolve `case_id = tool_input.get("case_id") or ctx.case_id` (only when it is a string), use it
for `athena.levels.for_tool(tool, case_id)`, load that case's `product_id` (one short session) and pass it:
`athena.policy.can_approve(operator, level, product_id)`. For `update_incident`, refuse `case_ids` that
`tool_scope(...)` does not allow (`tools.py:581-584`).

**Verify**: new tests `test_a_lowered_product_level_hides_the_approval_card`,
`test_a_products_raised_tool_level_applies_when_the_case_comes_in_the_input`.

### Step 3: Chat bots do not guess identities

In `chat_bot.py` `principal()`: skip the platform-email fallback when an account with that email already has a
different chat id for this surface. The platform's "guest" and "verified" facts are dropped inside each
connector's `lookup_email`, which returns only the email (`slack.py:161-163`, `mattermost.py:148-149`): make
`lookup_email` return `None` for a user the platform marks as external or guest (Slack: `is_restricted`,
`is_ultra_restricted`, `is_stranger`, or a `team_id` different from the bot's) or whose email is unverified
(Mattermost: `email_verified` false), using only fields already present in the response those methods fetch. In `answer()`, when `who` is None, prefix the prompt handling so the reply is read-only (step 1 enforces
it) and send DM answers through `private()` like channel answers.

**Verify**: new tests `test_an_unmapped_chat_user_reads_nothing_private_and_changes_nothing`,
`test_a_guest_with_an_admins_email_is_not_the_admin`.

### Step 4: The chat app refuses to send a prompt for nobody

- `webui/agentwebui/athena.py` `prompt_meta`: when `bridge.per_person` and no person is found, raise
  `web.HTTPUnauthorized` (JSON `{"error": "sign in first"}`) instead of returning `None`.
- `src/athena/acp/server.py` `session/prompt`: remember the first named person on the session (`session.person` is
  already set by `_settle_model`); refuse a later prompt naming a different person with one line
  ("This chat belongs to someone else.") and `stopReason: "end_turn"`. A session started with no person (editor
  use) keeps accepting prompts with no person.

**Verify**: `cd webui && $WPY -m pytest -q -p no:cacheprovider tests/test_athena.py tests/test_athena_auth.py` → pass;
new console test `test_a_session_is_its_first_persons`.

### Step 5: Issue links are web links

`tools.py` `link_dev_issue` and `issues.py` `_link`: accept only `http://` or `https://` URLs (else return a tool
error "the issue link must be a web address"). In `case.html:35`, render the link only when
`i.url.startswith(("http://", "https://"))`; otherwise show the text without a link.

**Verify**: new test `test_an_issue_link_must_be_a_web_address`.

## Done criteria

- [ ] `grep -n "if r.acp" src/athena/tools.py` shows the fallback only inside `driver()`
- [ ] The six named tests exist and pass; full console suite and chat app suite pass (known failure aside); ruff clean
- [ ] `tests/test_support_loop_e2e.py` (plan 009) still passes if present
- [ ] `plans/README.md` row updated

## STOP conditions

- Existing ACP/editor tests show the operator fallback is needed for an origin other than `acp`/`cli`.
- `scope_for(None)` does not mean "sees nothing" when per-team access is on.
- The Slack or Mattermost user objects do not carry the fields named in step 3 (use what the connector already
  fetches; do not add API calls).

## Maintenance notes

Any new origin must be added to exactly one of `UNSCOPED_ORIGINS` or `OPERATOR_ORIGINS`, or it is treated as an
unknown person. Reviewers: try the unmapped-user path by hand in a test Slack workspace before enabling
`slack_bot` on production.
