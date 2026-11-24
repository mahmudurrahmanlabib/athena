# Round 11 progress

Started 2026-11-24 by the orchestrating session (Opus 5.5), at the owner's request "make it a goal, complete the
changes, redeploy Athena". The owner's instruction to redeploy overrides GOAL.md's "never deploy" for the final
release only.

## Setup

- `r11/integration` = `r10/private-chats` (e867427 + plans 7c81cb0) **plus `r11/claude-agent` cc8a9a2**, which has
  been live since 2026-11-24 07:08 UTC (Claude Code as each person's own chat app agent). It was included so a deploy
  of `r11/integration` does not take that feature away. Plans 027–032 committed as dc4acc7.
- Plan branches are `r11/NNN-<slug>` in worktrees `~/Documents/GitHub/athena-r11-NNN`, one subagent per plan, each
  reviewed by the orchestrator before `git merge --no-ff`.
- Deviation from EXECUTOR.md: plan branches do not edit `plans/README.md`; the orchestrator sets each row on
  `r11/integration` after the merge (the shared table would conflict on every merge).
- Plan 030 Step 0 (owner's Crisp sign-in check by hand): **not passed / not run**. Part B is blocked until it is.

## Baseline (r11/integration dc4acc7)

- Console: `1176 passed, 1 skipped` (57 min under the load of nine parallel plan sessions; ~5 min alone). Ruff clean.
- Chat app: `275 passed, 1 failed` (the known macOS-only `test_a_file_in_a_shared_folder_can_be_attached`), after fixing
  two imports in `webui/tests/test_athena_own_agent.py` (from cc8a9a2): `from conftest` / `from test_athena_private_chats`
  did not collect under this suite's package layout; now `from .conftest` / `from .test_athena_private_chats`. Test only.

## Plans

| Plan | Status | Branch commit | Tests after merge | Notes |
|---|---|---|---|---|
| 001 | DONE | 6a7ba4e | 1249p 1s / chat 282p+1 known | Six webhooks answer 401 without a secret; FreeScout webhook re-reads the conversation; Crisp 300 s timestamp window; Health warns per connection. New tests fail on the parent (10/22). |
| 002 | DONE | c8b96c9 | 1249p 1s / chat 282p+1 known | Leads can't add/change MCP commands, CLI paths (also models.*.cli_path, connectors.*.command), freescout_mcp command via API; n8n tools only N8N_ vars; product members via People guards. New tests fail on parent (5/6). |
| 003 | DONE | 2cd4358 | 1249p 1s / chat 282p+1 known | Chat app: nothing written under .git, Git with minimal env + safe.bareRepository=explicit; Viewers read-only in every shared folder; only product managers change chat products (first pick of a listed product still links). Out-of-scope: test_athena_auth.py setup only. |
| 004 | DONE | c9d3c6a | 1249p 1s / chat 282p+1 known | Long-wait flag follows waiting_since, clears itself, one notice per tick; churn/public phrases need intent; migration 1203 clears stale wait flags. |
| 005 | DONE | 914766f | 1249p 1s / chat 282p+1 known | Model-down marker with 5-min retry, per-step tick guards (tick_errors), start caps 5/check 60/hour, answered cases leave the queue (audited case.unqueued). |
| 006 | DONE | 07e3da4 | 1249p 1s / chat 282p+1 known | Search filters before ranking; Unicode-aware fts_terms (Bengali whole words); rejected/deprecated leave the index; a page is gone only after two complete syncs miss it; transient crawl errors never un-verify. Out-of-scope: test_onboarding.py gone-check moved to the third sync. |
| 007 | DONE | e21a252 | 1249p 1s / chat 282p+1 known | athena backup (verified, rotated), nightly systemd timer + rclone remote, deploy/release.sh (backup, archive, build, swap, healthz). |
| 008 | DONE | 0af7122 | 1249p 1s / chat 282p+1 known | CI workflow, hashed lockfiles (uv, universal), digest-pinned images, AGENTS.md, template test DB; ruff now covers webui/. |
| 009 | DONE | af8cce8 | 1249p 1s / chat 282p+1 known | End-to-end support loop tests and an upgrade test from a v0.2 SQL fixture (example.com data only). |

## Checkpoint: wave 1 merged (2116958)

All of 001–009 DONE. Console 1249 passed, 1 skipped (3.5 min alone, thanks to 008's template database); chat app 282 passed
plus the known macOS failure; ruff (src, tests, webui) clean. Nothing blocked.

## Corrections made to plans

- 006 step 5: `KnowledgeReview` has no note field; the note goes in the `knowledge.verified` audit (plan text updated on its branch).

## Noticed, not fixed

- GitHub docs-folder import (`sources._from_github`) skips a file it fails to fetch without marking the sync incomplete (006's two-miss rule now covers it).
- Hybrid (vector) search needs the same filter-before-ranking as 006 if it is ever switched on.
- `tests/test_providers.py::test_mcp_serve_exposes_gated_tools` starts `athena mcp-serve` from the shared venv (another worktree's code) with a 30 s timeout; flaky under load.
- Docker images now contain pytest/pytest-asyncio/pytest-xdist (008's lockfile includes dev extras because CI installs with --no-deps).

## Deploy checklist
