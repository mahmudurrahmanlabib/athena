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

## Corrections made to plans

## Noticed, not fixed

## Deploy checklist
