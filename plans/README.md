# Athena implementation plans (round 11)

Written on 2026-11-20 against commit `e867427` (branch `r10/private-chats`, the code live on athena.flywp.dev).
They come from a review of the whole repository and of the live install's own numbers. Each plan is a complete
brief for a coding agent that has seen none of that review. Executors: read `plans/EXECUTOR.md`, then your plan.

**What the review found, in one paragraph.** Athena takes tickets in but has never produced a draft on the live
install: the team's AI is off, no product has any knowledge, the one button that should draft only knows the
team's AI, nothing assigns tickets, and the alerts that should have said so were failing. Around that sit several
security gaps (two reachable by any signed-in account, several by a Lead), a loop that loses work during an
outage, and a chat app that renders untrusted text unsafely. The plans below fix those in an order that keeps the
live site safe at every step.

## How to run this with Claude Opus 5.5

### Once, before any plan

1. Commit this folder and create the integration branch (the operator or the orchestrating session does this):

   ```bash
   cd ~/Documents/GitHub/athena-r10-private
   git checkout -b r11/integration            # from r10/private-chats (e867427)
   git add plans && git commit -m "Round 11 plans: 25 briefs from the repository and live-install review"
   ```
2. The three owner decisions are settled (see "Decisions" below).
3. Do the operator actions marked "now" below. They need no code.

### Each plan: one Opus 5.5 session, one worktree, one branch

```bash
git worktree add -b r11/NNN-<slug> ../athena-r11-NNN r11/integration
cd ../athena-r11-NNN && claude --model claude-opus-5-5
```

First message to that session (replace NNN and the file name):

```text
You are implementing one plan in this repository. Read plans/EXECUTOR.md in full, then
plans/NNN-<slug>.md in full, before touching anything. Then do exactly what the plan says:
run its drift check first, follow its steps in order, and run each step's verification before
the next. Stay inside the plan's "In scope" files. If a STOP condition occurs, stop and tell
me what you found instead of working around it. Never deploy, push, or open a pull request.
When every done criterion holds, update the plan's row in plans/README.md, commit on this
branch, and report: files changed, test counts, decisions you made that the plan did not
specify, and the plan's deploy notes.
```

### Waves

Plans inside a wave touch different files (or different functions of one file) and can run in parallel, one
session each. Merge a wave into `r11/integration` before starting the next: for each finished branch, in plan
order, `git merge --no-ff r11/NNN-<slug>`, then run both test suites once on the merged branch.

| Wave | Plans | What it achieves |
|---|---|---|
| 1 | 001 002 003 004 005 006 007 008 009 | Closes the holes anyone can reach, stops the noise, makes the loop survive outages, makes knowledge trustworthy, adds backups, CI and the safety-net tests |
| 2 | 010 011 012 013 014 015 016 017 018 | Identity and approval gaps, lost-message protection, safe rendering, owner-SLA fixes, AI process containment, and the two changes that produce the first real drafts (017, 018) |
| 3 | 019 020 021 | Assignment without AI, auto-send guards, speed |
| 4 | 022 023 024 025 026 | Everyday bugs, less clutter, proof of value, the FreeScout-drafts design, and drafting without a click on each owner's own AI |

A few plans in the same wave edit different parts of one file. Each such plan carries a "Merge note"; the merge
orders that matter are:

- Wave 1: merge 003 and 009 before 008 (008's lint fixes and test-fixture change go last).
- Wave 2: merge 012, then 013, then 017 (all three edit `src/athena/runtime.py`; 012 and 013 also `health.py`).
  The others (010, 011, 014, 015, 016, 018) merge in number order.
- Wave 4: run 023 first and merge it; then 022, 024, 025 and 026 in parallel (024 and 025 each add one line to
  the tables 023 creates; merge 024 before 025; 026 edits `_dispatch_work` in `runtime.py`, 024 adds a tick step).
  If drafts without a click matter more than the rest, run 026 right after wave 3 instead.

If time is short, the smallest set that changes what the team experiences is **001, 004, 005, 006, 017, 018**.

### Review before each merge

Have a second session (or yourself) check each finished branch: re-run the plan's done criteria; read the diff for
anything outside the plan's scope; for security plans confirm the new tests fail on the old code
(`git stash`-free way: check out the test file onto the parent commit in a scratch worktree and run it).
`/code-review` on the branch is a good second pass.

### Deploying

Deploy after waves 1 and 2, not after every plan. Use the release script from plan 007 once it exists; before
that, the manual steps in `plans/007-backups-and-reproducible-deploys.md` "Current state". Always: back up first,
build before swapping, restart, check `/healthz`. Each plan's "Deploy notes" lists what to do or check for it.

## Execution order and status

| Plan | Title | Priority | Effort | Depends on | Status |
|------|-------|----------|--------|------------|--------|
| 001 | Webhooks refuse unsigned requests when no secret is set | P1 | S | — | TODO |
| 002 | A Lead can no longer make Athena run a program or send out a server secret | P1 | M | — | TODO |
| 003 | The chat app's file manager, Git and products respect roles everywhere | P1 | M | — | TODO |
| 004 | Risk flags mark the few tickets at risk, not every ticket | P1 | S | — | TODO |
| 005 | The proactive loop survives a model outage and a failing step | P1 | M | — | TODO |
| 006 | Knowledge search finds the product's own pages; a flaky crawl does not un-verify them | P1 | M | — | TODO |
| 007 | Nightly backups that restore, and a deploy that names its commit | P1 | S–M | — | TODO |
| 008 | CI runs on every branch, builds are repeatable, agents have a guide | P2 | M | — | TODO |
| 009 | Tests that prove the whole support loop and a real upgrade | P1 | M | — | TODO |
| 010 | A chat with no known person gets no one else's access; approvals honor per-product levels | P1 | M | 005 | TODO |
| 011 | Six small authorization and data-exposure fixes | P2 | M | — | TODO |
| 012 | Team notices are retried and never lost; Admins see when something is down | P1 | M | 005 | TODO |
| 013 | No customer message is lost at intake | P1 | M | 005 | TODO |
| 014 | Replies, shared chats and links cannot inject markup or steer the chat app | P1 | M–L | 003 | TODO |
| 015 | Owner SLA is safe to switch on | P2 | M | — | TODO |
| 016 | A person's own Codex or Claude run cannot read the server's secrets | P1 | M | — | TODO |
| 017 | "Draft a reply" works with the clicking person's own AI | P1 | M | 005, 006 | TODO |
| 018 | One page to teach Athena every product, and a truthful checklist | P1 | M | 002, 006 | TODO |
| 019 | New tickets get an owner without any AI | P2 | M | 015 | TODO |
| 020 | Auto-send is safe to switch on | P2 | M | 010, 012 | TODO |
| 021 | The chat app opens in two round trips instead of six | P2 | M | 003, 014 | TODO |
| 022 | Six everyday chat app bugs | P3 | M | 010, 014, 021 | TODO |
| 023 | Athena shows only what can work on this install | P3 | M | 004, 012 | TODO |
| 024 | A weekly message to the owner that shows whether Athena helps | P3 | M | 012, 017, 018 | TODO |
| 025 | (Design and prototype) Athena's drafts appear inside the FreeScout ticket | P3 | M | 017, 018 | TODO |
| 026 | Background drafting runs on each ticket owner's own AI | P1 | M | 005, 017, 019 | TODO |

Status values: TODO | IN PROGRESS | DONE | BLOCKED (one-line reason) | REJECTED (one-line reason)

## Dependency notes

- **005 before 010, 012, 013, 017**: they all build on its changes to `src/athena/runtime.py` and
  `src/athena/acp/server.py`, and 012 shows the "AI is down" marker 005 writes.
- **006 before 017 and 018**: drafts cite knowledge; search must return the right product's pages and a crawl
  hiccup must not empty it.
- **002 before 018, 003 before 014 and 021, 014 before 021 and 022**: same files, earlier plan first.
- **015 before 019**: both change `src/athena/owner_sla.py`; 019 reuses the fixed picker and time zones.
- **009 early**: plans 005, 013 and 017 name its tests in their done criteria ("if present": they pass with or
  without it, and are stronger with it).
- **021 before 022**: 022's steps 2 and 6 build on the boot and chat-list changes 021 makes.

Migration numbers are reserved so parallel plans cannot collide: `1201` plan 013, `1202` plan 021, `1203` plan
004, `1204` plan 012.

## Decisions (made by the owner on 2026-11-20)

| # | Decision | Affects | Answer |
|---|---|---|---|
| D1 | May a draft that a person starts ("Draft a reply") run on that person's own Claude Code or Codex plan? | 017 | **Yes.** |
| D2 | Who drafts in the background, when nobody pressed anything? | 026 (and 005, 017) | **All drafting is done on personal plans.** There is no team AI. Plan 026 builds it: each waiting ticket is drafted on its owner's own AI, with a per-person switch and daily cap. This replaces the earlier promise in the code and docs that background work never uses a personal plan; the docs keep their note that the providers' terms govern such use and that choosing this mode is the Admin's responsibility. |
| D3 | Auto-assign: start in "suggest" mode everywhere, switch to "assign" per product later? | 019 | **Yes.** |

## Operator actions (no code)

| When | Action |
|---|---|
| now | Fix the Telegram team chat id in Settings → Connections (it needs its leading minus sign) and rotate the bot token. About 120 notices a day are failing. |
| now | Run `athena sync helpdesk --open` once (reads FreeScout only) so every case's waiting time is exact. |
| now | Push the integration branch to the remote: production runs 122 commits that exist on one laptop. |
| before background drafting is switched on (plan 026) | Plan 005 must be live, or 225 queued cases start at once. Tell the team their own AI will draft their waiting tickets, and that each of them can switch it off or set a limit. |
| after plan 001 | Confirm `POST /webhooks/freescout` answers 401 from outside. |
| after plan 007 | Install the backup timer and set off-server storage. |
| after plan 016 | One Codex chat and one Claude chat to confirm both still work; rotate tokens at your convenience. |
| after plans 017 + 018 | A Lead teaches the four busiest products; someone presses **Draft a reply** on a real ticket. |
| before `owner_sla` is turned on | Plans 015 and 019 live; keep warnings in shadow mode for a week. |

## Findings considered and rejected or deferred

- **Server-side dashboard performance** (blocking database calls in polled endpoints, per-row queries): measured
  on a copy of the live database at 8–60 ms per call with 328 cases. Not worth doing now; plan 021 adds the
  indexes that matter as data grows. Re-measure at tens of thousands of cases.
- **Compressing static assets in the app**: the nginx in front already compresses.
- **`inbox_members` table empty**: by design; with no rows, people work every inbox of their products.
- **`product_onboarding` flag**: already on in production.
- **Splitting large modules and merging the `db_*.py` files**: no concrete cost; split when touched.
- **One UI instead of two** (console templates and chat app views render the same lists): real, large, and a
  product decision; not planned.
- **Learning from closed FreeScout tickets**: conflicts with the owner's "state, not text" decision; needs a
  decision before any design.
- **Console Content-Security-Policy**: the console has inline scripts and handlers; a separate pass after 014.
- **Per-person operating-system isolation for AI subprocesses**: the durable fix for 016's risk; recorded in
  plan 016 as the follow-up.
- **SSRF hardening of feed, marketplace and connection-test fetches** and DNS rebinding in the crawler: only
  people who manage connections can set those addresses; lower priority than the above. Not planned.
- **Chat users mapped by platform email**: covered inside plan 010.
- **A Lead granting themselves "Athena sends my replies"**: auto-send is off; revisit with plan 020's rollout.
- **Dead code `src/athena/web/chat.py`**: unreachable in both shipped setups but tested; left alone.

## Not audited

The email and voice handlers beyond the items in plan 011; `team.py` DM flows; `chatsetup.py` beyond its tick;
Postgres deployments; the Codex sandbox's real behavior in Docker (plan 016 starts by finding out); anything in
`vendor/`; accessibility beyond spot checks.
