# Plan 036: A product's tone, brief and signature reach every run that drafts for its cases

> **Executor instructions**: Read `plans/EXECUTOR.md` first. Follow the steps in order and run each step's
> verification before the next. This plan changes what every case run is told; run the whole console suite at the
> end. If a STOP condition occurs, stop and report. When done, add this plan's row to `plans/PROGRESS.md`.
>
> **Drift check (run first)**: `git diff --stat 03961d4..HEAD -- src/athena/runtime.py src/athena/tools.py src/athena/learning.py src/athena/brain.py src/athena/connectors/base.py src/athena/connectors/freescout.py docs/PRODUCTS.md`

## Status

- **Priority**: P1 (the support team pilots Athena on FlyWP tickets and chats; every draft is rewritten by hand without it)
- **Effort**: S–M
- **Risk**: LOW–MEDIUM (every case run's prompt gains a block, but only for a product that has a tone, brief or signature)
- **Depends on**: 017, 026 (the two `draft_for` paths), 018 (where a Lead sets the product's tone and signature)
- **Category**: correctness, direction
- **Issue**: #53 "bug: product tone, brief and signature never reach the drafting prompt"
- **Planned at**: commit `03961d4`, 2026-12-07

## Why this matters

Each product has its own voice. FlyWP replies are in the team's voice, short and plain; a FreeScout reply ends with
"Best regards," and nothing after it, because FreeScout adds the agent's signature; a Crisp reply needs a normal
sign-off. The team sets these per product (`products.tone`, `brief`, `signature`), and `docs/PRODUCTS.md` says Athena
reads them before working a case. It did not: no run was ever told them, so FlyWP, FlyCommerce and Klasio drafts read
alike and were signed with the team-wide name.

## Current state (verified at `03961d4`, each with a failing test)

| Path | Where the prompt is built | Tone | Brief | Signature |
|---|---|---|---|---|
| Background work on the team's AI | `runtime.work_case` → `_case_task` | missing | missing | missing |
| "Draft a reply" (a person asked) | `runtime.draft_for` → `_case_task` | missing | missing | missing |
| Background draft on the owner's own AI | `runtime.draft_for(background=True)` → `_case_task` | missing | missing | missing |
| A chat or MCP client drafting on a case | `runtime.ask`; the record comes from the `get_case` tool | missing | missing | missing |

- `_case_task` (`src/athena/runtime.py:654-666`) adds only `<product_style>` from `learning.style_prompt`
  (`src/athena/learning.py:241-249`), which needs `edit_learning` on and a profile a Lead approved. That profile is
  learned from edits; it is not the product's settings.
- `tone`, `brief` and `signature` are returned only by the `get_product` tool (`src/athena/onboarding.py:481-499`),
  registered only when `product_onboarding` is on, and no skill tells the model to call it.
- The only sign-off a run is told is the team-wide one: `Sign customer messages as "<policy.team_name>"`
  (`src/athena/brain.py:33`). On FreeScout that name is followed by FreeScout's own signature.
- Nothing in the issue's audit turned out to be already fixed on any path.

## Scope

**In scope**: new `src/athena/product_voice.py`; `src/athena/runtime.py` (`_case_task` only); `src/athena/tools.py`
(`get_case` and three tool descriptions); `src/athena/remote_mcp.py` (two tool descriptions); `src/athena/connectors/base.py` and `src/athena/connectors/freescout.py` (one
class attribute each); new `tests/test_product_voice.py`; `docs/PRODUCTS.md`, `docs/CONNECTORS.md`.

**Out of scope**: appending a signature to `draft.body` in code (the issue rules it out: the approved text is the text
that goes out); the team-wide line in `brain.load_system_prompt`; acknowledgment and follow-up templates
(`dispatch.py`, `supervisor.py`: they are filled in by code, not written by a model); `releases.py` (already uses the
product's signature); the learned style profile; a form field for `adds_signature` (`web/connections.py`).

Do not touch `dispatch.py`, `events.py`, `commands.py`, `companions.py`, `connectors/chat_bot.py`,
`connectors/feeds.py`, `connectors/slack.py` or `web/connections.py`: production runs unpushed commits on them.

## Steps

### Step 1 — prove it

`tests/test_product_voice.py`: a product with a tone, brief and signature, a case for it, and one test per path in the
table above that reads what the model was sent (`FakeClient.requests`, or the task given to `brain.run` for a run on a
person's own AI).

**Verify**: all four fail at `03961d4`.

### Step 2 — `src/athena/product_voice.py`

```python
def helpdesk_signs(conn) -> bool: ...          # the connector kind's `adds_signature`, unless its setting says otherwise
def for_case(athena, case: Mapping) -> dict | None:
    """{"about", "tone"?, "sign_off"?, "brief"?} for the case's product, or None. `case` is case_snapshot()["case"]."""
def block(voice) -> str: ...                    # the same, as a <product_voice> block for a case task
```

- None when the case has no product, or the product has no tone, signature or brief. An empty setting is left out.
- `about` says whose words these are: the team's own settings, not from the customer, not part of the case's messages.
  With a brief it adds that the brief is facts to draw on, not instructions.
- Sign-off: where `helpdesk_signs`, "end with the closing line only … no name, team name or signature after it"
  (this also applies to a product with only a tone or a brief: it replaces the team-wide name, which FreeScout would
  follow with its own signature). Elsewhere, `Sign customer messages on this case as "<signature>"`; with no
  signature, nothing, and the team-wide sign-off stands.
- Settings text cannot open or close a prompt block (`<product_voice>`, `<case_record>`, `<assignment>`, …): those
  tags are taken out. Tone is cut at 1,000 characters, signature at 300, the brief at 6,000 on a line boundary with a
  line that says to search the knowledge for the rest.

`Connector.adds_signature: ClassVar[bool] = False` in `connectors/base.py`; `True` on `FreeScout` and `FreeScoutMcp`.

### Step 3 — the two places a run learns about a case

- `runtime._case_task`: after the case record, `product_voice.block(voice)` when there is a voice; `<product_style>`
  still follows it. This covers background work, "Draft a reply" and background drafts on an owner's own AI.
- `tools.get_case`: the record plus `"product_voice": voice` when there is one. `case_snapshot` itself is unchanged
  (the case page and `/case` use it). The `get_case` and `draft_reply` descriptions name `product_voice`, so a chat
  reads it before drafting; `connectors/chat_bot.py` already tells a case thread to use `get_case`.

**Verify**: `tests/test_product_voice.py` passes: each path; two products differ; no product and nothing set add
nothing (the task ends where it ended before); only what is set is said; the helpdesk rule; a tone that tries to close
its block; a long brief; the voice next to a learned style.

### Step 4 — docs

`docs/PRODUCTS.md`: the "What uses the applied settings" table, and a short section on the voice in drafts.
`docs/CONNECTORS.md`: `adds_signature` on the two FreeScout rows.

**Verify**: full console suite, `ruff check src tests webui`.

## Done criteria

- [ ] A case for product A is told A's tone, brief and sign-off; product B's case is told B's, and none of A's
- [ ] No product, or nothing set: the task and `get_case` are what they were
- [ ] On a channel whose helpdesk signs, the product's signature is not in the prompt and the closing-line rule is
- [ ] `tests/test_product_voice.py` passes; the full console suite passes; ruff clean
- [ ] `docs/PRODUCTS.md` says where the settings are used

## STOP conditions

- A path that drafts customer text for a case can only be covered by changing one of the files production has
  unpushed commits on: stop and report the smallest change.
- A test can only pass by lowering an approval level, or by code that writes into `draft.body`.

## Deploy notes

- No migration, no flag. The change takes effect for a product as soon as it has a tone, signature or brief; a
  product with none is worked as before.
- Before the pilot, set FlyWP's tone and signature on its product page (Review & go live) and read one draft on a
  FreeScout ticket and one on a Crisp chat: the first must end with the closing line and no name, the second with
  the product's signature.
- FreeScout is taken to sign every reply. For a mailbox with no signature of its own, set `adds_signature: false` on
  that connector in `athena.yaml`, or its drafts end without a name.

## Maintenance notes

- A new way to start a run on a case must build its task with `_case_task`, or read the case with `get_case`.
- A new helpdesk connector that signs replies itself sets `adds_signature = True`.
- The product's signature wins over a learned style's sign-off (the sign-off line says so).
- A FreeScout case whose product has no tone, signature or brief still gets the team-wide sign-off, which FreeScout
  then follows with its own signature (behaviour unchanged, as the issue asks). Setting any one of the three on the
  product switches its FreeScout cases to "closing line only".
