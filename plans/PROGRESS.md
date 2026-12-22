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
| 010 | DONE | cfbab78 | 1348p 1s / chat 291p+1 known | No known person → nobody's access (fallback reviewer only for acp/cli origins); chat bots stop guessing identities (Slack guests/other workspaces, Mattermost unverified email); approval cards use the named case's product level; issue links http(s) only; chat app refuses an anonymous prompt before storing it. |
| 011 | DONE | fdc06e0 | 1348p 1s / chat 291p+1 known | VIP needs a visible case; file-issue checks approval first; session revocation also ends MCP grants; setup closes once any Admin exists, setup link 24h; IMAP/SMTP verify certificates (ca_file); voice joins a case only for the matching customer email. |
| 012 | DONE | d781ddf | 1348p 1s / chat 291p+1 known | Notice outbox (migration 1204) with retries, circuit breaker and 7-day cleanup; Telegram tries every chat, saves offsets, hides customer details; bell + Health show channels not arriving, AI down and failing steps. |
| 013 | DONE | ea77b69 | 1348p 1s / chat 291p+1 known | Events recorded first, handled after (migration 1201: processed_at/attempts/last_error); retried by a tick step, given up after 5 with Health red; reply-address changes need a person. |
| 014 | DONE | ffc563c | 1348p 1s / chat 291p+1 known | Chat app markdown renderer builds tags once; remote images wait for a click; error boundary; ?ask= only fills the box; Athena tab frames console pages only; script CSP with a /preview page; 26 JS tests. |
| 015 | DONE | 3c2e5cd | 1348p 1s / chat 291p+1 known | Owner SLA: claims are atomic per case, shadow mode sends customers nothing, helpdesk re-checked before an ack, account time zone defaults to the install's. |
| 016 | DONE | 7c51ca2 | 1348p 1s / chat 291p+1 known | Codex runs with commands and view_image disabled; helper gets Config.for_mcp_serve (no reviewer tokens/webhook secrets) and a private .env; person's CLI env is a short allowlist; ai-exec reuses it. |
| 017 | DONE | c26e32d | 1348p 1s / chat 291p+1 known | Draft a reply runs on the team AI if it can, else on the clicking person's own Claude Code/Codex (origin draft, their scope); audited case.drafted / case.draft_failed; chat app polls for the draft. |
| 018 | DONE | 969bf00 | 1348p 1s / chat 291p+1 known | /products/teach: one page for every product's website and docs (3 reads at once); checklist counts verified knowledge, 'Teach Athena N of M products'. |
| 027 | DONE | eb8d51a | 1348p 1s / chat 291p+1 known | A GitHub source can be a whole repository: skips AGENTS.md/CLAUDE.md, splits long Markdown by heading, leave-out patterns, plain error sentences. |
| 029 | DONE | 62c25f3 | 1348p 1s / chat 291p+1 known | Twelve more FreeScout read tools per person (reports, folders, tags...), SERVER_TOOLS table; delete/email tools refused before reaching FreeScout. |
| 019 | DONE | 61dfc04 | 1384p 1s / chat 302p+1 known | Auto-assign without AI (suggest mode everywhere, D3): picks an on-shift inbox member with the least waiting work; Assign / Take it in the chat app; routine auto_assign called from runtime.tick before owner_sla. |
| 020 | DONE | 2605558 | 1384p 1s / chat 302p+1 known | Auto-send guards: Admin pause/resume, held when requested in chat, min_confidence 0.8 (supervisor templates exempt), team_daily_cap 100, strict helpdesk check before approval. Flag stays off. |
| 021 | DONE | 87def0b | 1384p 1s / chat 302p+1 known | GET /api/bootstrap (one request to open), home reuses its loads, chat list ETag/304 and one share query, versions in one pass, content-hashed asset versions, splash 1.2 MB → 340 KB (target 300 KB not reachable at equal quality; plan allows best result), migration 1202 indexes. |
| 032 | DONE | 061e9bb | 1384p 1s / chat 302p+1 known | Run bridge: loopback per-run token; mcp-serve is a proxy with no config/secrets; tool calls run in the chat process with its permission callback, so Allow cards work on Claude Code/Codex; Codex tool_timeout_sec=900 + required=true, Claude MCP_TOOL_TIMEOUT=900000. |
| 022 | DONE | 0f02c75 | 1466p 1s / chat 303p+1 known | Six chat app bugs: rename box keeps text, sign-out resets every per-person cache, touch row actions 40px, list-request counter on edits, one model-menu session per agent+person (Athena drops never-prompted sessions after 30 min / above 200), approval cards expire (cancelled / 10 min). |
| 023 | DONE | 792de2d | 1466p 1s / chat 303p+1 known | FEATURE_NEEDS + readiness.py: Settings → Features shows Working / On but waiting for… / Off; ticks skip until their needs exist; first-day steps only for connected channels; private notices instead of TODOs. |
| 024 | DONE | ae39f8f | 1466p 1s / chat 303p+1 known | Adoption numbers in /api/metrics for Admins, weekly digest to each Admin (flag weekly_digest off; set baseline from R10-CHECKS first). |
| 025 | DONE | aafc6e7 | 1466p 1s / chat 303p+1 known | Design doc HELPDESK-DRAFTS.md + FreeScout.save_draft prototype behind helpdesk_drafts (off). Before turning on: SLA nudges would stop and a draft approved in Athena could be sent twice from FreeScout. |
| 026 | DONE | b966194 | 1466p 1s / chat 303p+1 known | Background mode 'Each owner's own AI': owner's Claude Code/Codex drafts their waiting tickets, per-person switch (on) + cap 30/day, origin draft with the owner's scope (plan corrected: 'proactive' is unscoped). Off until an Admin picks the mode. |
| 028 | DONE | 7979ecc | 1466p 1s / chat 303p+1 known | knowledge_repo (off): verified Athena knowledge saved as one draft PR a day per source; markers tie files to entries; Admin-only public-repo opt-in. |
| 031 | DONE | 32b1d02 | 1466p 1s / chat 303p+1 known | slack_people (off): Slack OAuth user tokens (migration 1301), my_slack_search/read/channels (L0) and my_slack_post (L3, confirmed); person_tools.py created here because 030 Part B is blocked. |
| 030 | PART A DONE, PART B BLOCKED | 5eefb4d | 1466p 1s | Part A: mcp_store guard keeps Crisp's official MCP visitor-messaging/delete tools at L3+ (notes keep the Admin's level). Part B (own Crisp sign-in, crisp-mcp, my_crisp_*) BLOCKED: the owner's Step 0 has not been run. |
| 037 | DONE | (branch r11/037-freescout-send-guardrails) | 1495p 1s 1f (pre-existing) | Issue #65. send_mailboxes + sending: off (settings, checked on the live conversation; refusal = draft back to review, approvals withdrawn, dispatch.refused audited); helpdesk_send_guard (off): live state check, lost-answer re-read (sent / unknown + notice), duplicate check on re-send, send as the approver (unmapped_sender fallback|refuse); always: escaped text, no http:// (allow_http Admin-only), no redirects, untrusted get_conversation output. Reviewed by Gemini 4 Neon: 3 fixes + 1 partial. |
| 033 | DONE | (this branch) | see commit | Issue #50: run bridge opens under a lock (one socket per loop), async close aborts connections and waits; failing/cancelled runs leave no socket or temp dir (asyncio + uvloop tests, soak); stale athena-claude/codex/cfg dirs removed on start; compose nofile 65536; agent_failed one per error type per hour with a count. Health-check notice left out (needs an outside watcher). |
| 034 | DONE | 74d2288 | 1495p 1s, 1 known (riskflags on-call, fails on base 03961d4 too) | no_reply_needed (off): propose_no_reply (L1) makes a no_reply card at L3+ (never below a level the policy holds for a person); approving runs the approved-only close_without_reply, which re-reads FreeScout/Crisp live, then closes there (FreeScout PUT status closed as the approver, Crisp resolve) and in Athena; nothing sent; not editable. Neon review: 4 findings fixed. |
| 035 | DONE | ba4ef61 (+ review fix) | 1482p 1s, 1 pre-existing fail / chat 298p, 6 git-env fails | external_investigation (off, needs remote_mcp): remote MCP find_case (ticket number, conversation id, Crisp session id) and submit_investigation (a draft_reply through Toolbox.call, marked meta.investigation); approve_draft over MCP refuses a hand-over. Pre-existing on 03961d4: test_riskflags::test_refund_language_raises_a_routed_flag_once ('lead (on call)', date-dependent). Chat app git tests get 409 on this machine; webui Python unchanged. |
| 036 | DONE | (this branch) | 1483p 1s + 1 pre-existing failure | Issue #53: a product's tone, signature and brief reach every run that drafts for its cases (case task `<product_voice>` block; `get_case` `product_voice` for chats). FreeScout (`adds_signature`) gets "closing line only, no name". No flag, no migration. All four paths failed before. |
| 039 | DONE | (branch r11/039-customer-technical-level) | 1591p 1s | Issue #61: customer_technical_level (off): beginner/intermediate/expert in customer.meta, set/cleared by work_cases people on the case page or /api/customers/{id}/technical-level; suggest_technical_level (L1) stores a pending suggestion only, a person confirms (409 if it changed) or dismisses; snapshot shows the confirmed level only while on; the rules join the customer-care hat only while on. No migration. |
| 040 | DONE | (branch r11/040-draft-verification) | 1619p 1s (37 new) | Issue #60. draft_verification (off, needs team_ai): before reviewers are notified, a second model (verification.model, an API provider; default the main model) with no tools lists each claim in a customer reply as supported/unsupported/unverifiable against its evidence; strict JSON, else 'not verified'; timeout (verification.timeout_seconds) or error = 'not verified', never held back; unsupported caps confidence at verification.confidence_ceiling (0.5) + warning; meta.verification per revision; shown on console, /api/approvals, chat app, Slack/Mattermost/Telegram cards; AgentRun origin verify. A person's edit is marked not verified, not re-checked. |
| 041 | DONE | (this branch) | 1590p 1s / chat 298p, 6 git-signing fails (no webui change) / js 34p | Issue #64: Antigravity connects to the existing /mcp (DCR + PKCE, confirmed from Antigravity's docs and app, not live); Connected apps gets an Antigravity section (MCP URL, app/editor and agy steps), names the sign-in host per connection, no longer Claude-only; docs/BYO_ANTIGRAVITY.md with a terms note from the published terms. No new flag, credential or migration. |
| 042 | DONE | (branch r11/042-claim-check-cli-and-personal-ai) | 1657p 1s (21 new) | Issue #74. Under draft_verification: the checker may be the team's Claude Code or Codex (only when verification.model names it; run with no tools: no Athena MCP, built-in tools off, a tool call = 'not verified') or each case owner's own AI (verification.checker: owner_ai; their sign-in only, their switch, own counter background_checks against background_daily_cap; else the team checker if verification.model is set, else 'not verified' with the reason). verification.effort, verification.not_the_writer; a person's check_model/check_effort on /account/ai. Card and AgentRun say agent, model, effort and whose account. Gemini reasoning_effort left out. |
| 043 | DONE | (branch r11/043-antigravity-personal-ai) | 1698p 1s after merging integration d7ef001 (34 in test_antigravity) / chat 298p, 6 git-signing fails (machine) | Issue #75, plus Antigravity as the owner's claim checker (#74): Antigravity as a person's own AI only, on Athena's server. `agy acp` over ACP per run: person's GEMINI_HOME (+ AGY_ACP_FORCE_FILE_STORAGE, SSH_CONNECTION), server Google keys scrubbed, empty work folder, timeout, mcp_config lists only athena during the run, hooks.json removed; permission allowed only for athena tools, anything else refused and the run stops. Sign in with Google = `agy acp --login` link + pasted code (never kept). Off by default; Admin allow-list; Test, Disconnect, background_ok and daily cap as Claude Code/Codex; one run per person (flock). Open: verify file sign-in, tool titles and option values with a real Google test account. |
| 044 | DONE | (branch feature/78-inbound-webhook-endpoints) | 1815p 1s on the integration base / ruff clean | Issue #78: managed inbound webhook endpoints (`inbound_webhooks`, off by default; migration 1303). Secret in the URL (`?key=`/`?token=`) by default, or the sender's own signing secret (Crisp plugin hooks, Chatwoot 4.13+); effective product = endpoint's, else the inbox's attached one (conflict refused); never acknowledges; custom endpoints' cases have a namespaced thread_ref and no reply channel (approve refuses); retries keep their binding; title/customer untrusted and the record redacted on every model path; `?token=`/`?key=` stripped from Athena's logs; Settings → Webhooks. |
| 045 | DONE | (branch feature/59-background-investigation-tools) | 1801p 1s (57 new: 53 in test_code_tools, 2 readiness, 1 autosend, 1 config form) / chat 300p, 6 git fails (machine signing; no webui change) | Issue #59. Diagnosis: MCP tools did reach owner-AI background drafts; the draft task's fixed 'search knowledge, then draft_reply' recipe kept runs to ~2 tool calls. draft_steps now says investigate first and names the read-only tools the run has by source (MCP servers, connectors, code). MCP servers get `origins` (proactive, draft, web, acp, cli, mcp, voice; chat = web+acp+cli): left out of definitions() and refused in call() for other runs; console 'Offered to'. code_search flag (off): code_search + read_file, L0, over code.checkouts (athena.yaml only, YAML_ONLY: override and console refuse it), resolved paths kept inside the root, default deny list, size/line/match/output/time caps, scope_for, rg else Python, redacted. Claude Code init event logged (tools offered, Athena's, from MCP). Review fixes: no regex without rg (Python search is literal, deadline per line, wait_for), rg exit 2 is an error; unset origins round-trip through the config form; allow patterns open folders; a missing path in one checkout doesn't stop the rest; case runs pinned to the case's product and auto-send holds a case whose code was read (read_code); O_NOFOLLOW; user glob before deny globs; more deny patterns; the draft task lists only reading tools; slack and mattermost origins in chat. Open: confirm on a real run that bridged MCP names (up to 77 chars) arrive and aren't deferred. |
| 046 | DONE | (branch fix/87-freescout-notes-entities) | 1763p 1s (17 in test_freescout_notes, 10 from the review) / chat 300p, 6 git-signing fails (machine; no webui change) | Issue #87. FreeScout API connector: internal notes come in as case.note.added and are kept as internal messages (text, FreeScout user as author, FreeScout time, deduped by thread id), untrusted in get_case and the draft prompt; never open, reopen or wake a case, never touch waiting_since or count as a reply. Emitted after the customer's messages so the dashboard note lands on the case it opens. Teammate replies stay outbound without text (D1, unchanged). A sync (and the daily pass) brings in older notes of existing cases; dry run counts them. Bodies: entities decoded once, <br/> handled. A "Technical Experience:" line (or product settings.technical_level_label) sets case.meta.stated_technical_level and, with customer_technical_level on, a suggestion for a person to confirm. Review fixes: a reply or note without a case waits for the conversation's first message (poll holds it and its seen mark; intake retries it after a failed message) and leaves no processed record; stated level stored as {answer redacted, level, untrusted}, first note wins; helpdesk notes untrusted by connector alone; snapshot ties sorted numerically by thread id; sync skips replies and notes already recorded and counts per case in one query; <div>/<li>/<tr>/<h1-6> become lines; negated answers never read as expert; case page marks notes "from FreeScout". No flag, no migration. |
| 047 | DONE | (branch fix/86-88-followups-quote-guard) | 1967p 1s (with review fixes) / ruff clean | Issue #88: the internal-quote guard (`Knowledge.internal_quote`) leaves out of the draft only links the entry also has (compared lower-case, trailing `/` dropped); any other link in the draft counts as words, so internal text hidden in an address is caught. In the entry every link breaks the run, so phrases around different links never join. Links are http(s)://, www. or a plausible domain/path (`v1.2/something` stays prose); token by token, no backtracking regex ("a."*25000 checked in a test). A public docs link plus a few shared words passes; a 12-word prose copy, with or without a link inside it, is still refused. Threshold unchanged, no flag. |
| 048 | DONE | (branch fix/86-88-followups-quote-guard) | 1967p 1s (with review fixes) / ruff clean | Issue #86: Check again (and `recheck.scheduled`) withdraws a follow-up draft on a resolved case waiting longer than `recheck.followup_max_age_hours` (48) as `followup_window_passed` (in ENDED, so no redraft); the customer-wrote and teammate-replied checks come first, so a reopened case can still be redrafted. The supervisor drafts no follow-up (audited `followup.skipped`) for a case `no_reply.closed_quietly` (until the customer writes again), a case in category spam/marketing/bounce/auto_reply/no_reply, a case whose inbound mail looks automated (intake records `meta.automated_inbound` from Auto-Submitted / Precedence / List-Unsubscribe / List-Id / X-Autoreply headers other than no/false/0, which the mail connector passes on with `get_all`, or a noreply@-style sender; only a message from a confirmed customer address sets `meta.person_inbound`), or where the team never replied (a helpdesk team reply per `is_team_reply`, or a sent Athena answer; the acknowledgment does not count). No flag (it only drafts less), no migration. Open: FreeScout and Crisp pass no mail headers, so there only the sender address and the case marks apply; the 282 already-waiting drafts need one Check again after deploy. |

## Checkpoint: wave 1 merged (2116958)

All of 001–009 DONE. Console 1249 passed, 1 skipped (3.5 min alone, thanks to 008's template database); chat app 282 passed
plus the known macOS failure; ruff (src, tests, webui) clean. Nothing blocked.

## Checkpoint: wave 2 merged

All of 010–018, 027, 029 DONE. After merging: console 1348 passed, 1 skipped (after fixing two 017 tests whose fake CLI
read its log path from the environment that 016 now strips); chat app 291 passed + the known macOS failure; JS 26 passed;
ruff clean. Conflict resolved: `health.py` (012 `down()` and 013 `_intake()` both kept).

## Checkpoint: wave 3 merged (8c3d537)

019, 020, 021, 032 DONE. Console 1384 passed, 1 skipped; chat app 302 passed + known macOS failure; JS 29; ruff clean.

## Checkpoint: wave 4 merged (9151c35)

All 32 plans handled: 31 DONE, 030 Part A done / Part B blocked. Console 1466 passed, 1 skipped; chat app 303 passed + the
known macOS failure; JS 34; ruff (src, tests, webui) clean. Also merged: r11/claude-agent 718db25 (live product logos).

## Corrections made to plans

- 026: background runs use origin `draft` with the owner as operator (+ `ctx.extra["background"]`), because `proactive` is unscoped and would show every product; daily cap counted in kv; bell needs a `notifications.py` source.
- 028: Admin-only check is `p.role == "admin"` (`is_admin` is true for Leads and Viewers).
- 030: the MCP page is Setup → Tools & MCP (`/setup/tools`); `Principal.email` is in `identity.py`.
- 031: creates `person_tools.py` (030 Part B blocked); 030 removed from its dependencies; manifest redirect URL filled from the public URL.

- 019: the routine is called from `runtime.tick` (the Supervisor has no Athena object), not `supervisor.tick`.
- 032: test files are `test_providers.py`/`test_personal_ai_r4.py`/`test_draft_on_demand.py` (not test_cli.py/test_mcp.py); 016's private `.env` also removed; bridge variables travel in the helper's MCP settings, not 016's allowlist.

- 014: `node --test webui/tests/js/` does not accept a directory on Node 24; use `node --test webui/tests/js/*.test.mjs` (EXECUTOR.md still shows the old form).
- 018: the product list template is `projects.html`, not `products.html`.
- 027: line references moved; `_store` marks a page gone after two complete syncs (plan 006).
- 029: module docstring lines 21–26.

- 006 step 5: `KnowledgeReview` has no note field; the note goes in the `knowledge.verified` audit (plan text updated on its branch).

## Noticed, not fixed

- `reports.py` (the briefing's run counts) and `health_report.py` (last run) count `verify` runs like any other once
  `draft_verification` is on; only the adoption numbers leave them out (040).
- The Slack, Mattermost and Telegram approval cards and the `get_case` tool show no evidence at all, in either form (040).
- `tests/test_riskflags.py::test_refund_language_raises_a_routed_flag_once` fails on 03961d4 too on 2026-12-07: the note says "for lead (on call)" where the test expects "for lead" (depends on the on-call schedule or clock) (037).
- An Outbound row retried after `failed`/`unknown` keeps its first `created_at`, so after 10 min the in-flight guard and after 15 min `_stuck_deliveries` read the old age (pre-existing; 037 refreshes it only for its new `refused` status, since moving it would narrow the duplicate check).
- `tests/test_riskflags.py::test_refund_language_raises_a_routed_flag_once` fails at some hours of the day: the note says "lead (on call)" when the on-call schedule covers the current time (seen 07:09 UTC 2026-12-07, also on r11/integration; found by 036).

- During 031's development one test made a real `oauth.v2.access` request to slack.com with fake values (answered invalid_code); the test file was fixed so it cannot happen again.
- `webui/agentwebui/static/guide/overview.md:78` still says a person's AI never does background work (026).
- `chatsetup.py` still lists the fixed four first-day steps; `deploy/wedevs.md` still lists OPENROUTER_API_KEY (023).

- `tests/test_webhook_auth.py::test_crisp_refuses_an_old_timestamp[+10 min]` fixes its timestamps at collection; can flake when a serial run takes > ~5 min.
- `Config.for_mcp_serve` (016) has no callers after 032.
- Auto-assign mode `assign` can only be set by editing product settings directly (019).

- Knowledge → Sources → "Add a source": the form has two inputs named `url` (one hidden by CSS only), the server keeps the last, so a website/docs source added from a browser arrives with an empty URL (pre-existing; found by 027). **Fixed 2026-11-24 after deploy:** each kind has its own field (`url_web`, `url_github`); a plain `url` still works for the API.
- Owner SLA: with `owner_sla` on and `sla_warnings_live` off (shadow), customers get no acknowledgment at all (intake skips it, owner_sla only audits). `test_shadow_mode_only_audits_acknowledgments` asserts this, so it is current intent; decide before turning owner_sla on (found by 015).
- Voice tool route: on an intake failure it now gets an empty case id and would say "Your reference is None" (013).
- The "intake" Health check has no group in `health_report.AREA_GROUP`; shows under Features (013).
- Codex starts its first turn before Athena's MCP helper is ready unless `-c mcp_servers.athena.required=true` (016; passed to plan 032).
- An action draft is still recorded on the chat's case, not the case named in the tool input (010).
- `docs/PROVIDERS.md:56` and `docs/WEBUI.md:18` describe old behaviour (016, 014).
- `ai_connections.py` docstring still says a person's connection only runs their own chats (017 now drafts on it).

- GitHub docs-folder import (`sources._from_github`) skips a file it fails to fetch without marking the sync incomplete (006's two-miss rule now covers it).
- Hybrid (vector) search needs the same filter-before-ranking as 006 if it is ever switched on.
- `tests/test_providers.py::test_mcp_serve_exposes_gated_tools` starts `athena mcp-serve` from the shared venv (another worktree's code) with a 30 s timeout; flaky under load.
- Issue #87: customer messages stored before the fix keep their HTML entities (`I&#039;m`); only new ones are decoded. `freescout_mcp` doesn't bring notes in. A form's technical level is only suggested, never set, and the customer's own words in their message are left to the model.
- Docker images now contain pytest/pytest-asyncio/pytest-xdist (008's lockfile includes dev extras because CI installs with --no-deps).

## Deploy checklist

# Sprint 8-11 Dec 2026 (athena-target.html, Project 9)

Merged to `main` on 15 Dec: A, C, F, J, S. The rest was finished on 22 Dec as one chain of PRs, each on top of the one
before it, so they merge in this order. Every new behaviour is behind a flag that is off by default. Nothing here is deployed.

| Task | Issue | State |
|---|---|---|
| N Eval cases and replay | #109 | PR #152 |
| R n8n workflows as L4 tools per product | #105 | PR #155; what waits overnight is in the off-hours PR |
| Q weDevs config for three products | #112 | PR #153: config and docs. Onboarding and readiness on the server are the owner's |
| T E2E ladder, `athena readiness --product` | #113 | PR #154; the overnight ladder is in the off-hours PR. Green on the server after a deploy |
| E, B, D Alone mode, model routing, model-call ledger | #98, #95, #97 | one PR |
| P, I, H, K Off hours: L0-L2 run, queue and cards, holding reply, callback | #104, #103, #102, #106 | one PR: they share the queue and the draft hooks |
| G Supervisor judgments from Jev | #101 | own PR |
| M Metrics, quality scores, alerts | #108 | own PR |
| L Knowledge as trained data | #107 | own PR |
| O Slack bot: intent, knowledge first, cost per asker | #110 | own PR |

Not proven yet: Jev, Slack, Crisp, n8n and the models were faked in every test. Follow the rollout order in
`deploy/wedevs.md`. FreeScout through `freescout_mcp` only saves drafts, so its customers get no holding reply (#55).

Review of the chain: the findings are fixed in one more PR on top (`sprint/review-fixes`), to merge right after the last one.
Not built: `athena eval replay --change rule=...` (#109), which needs Jev's raw answers stored first.
