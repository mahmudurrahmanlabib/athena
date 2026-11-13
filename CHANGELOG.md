# Changelog

## Unreleased

### Phase 2 (onboarding, knowledge, engineering)

- **Products and onboarding** (PRD R5, R6; `features: {product_onboarding: true}`; docs/PRODUCTS.md):
  - Product sources (`product_sources`): website, docs, changelog, status, pricing, internal KB, GitHub repo, marketplace, each with a trust level, a schedule, and its own page cap.
  - A crawler (`athena.crawl`): sitemap first, then same-site links; obeys robots.txt, Crawl-delay and meta robots; caps pages, bytes, and rate; checks every request and redirect with the diagnostics SSRF guard and never leaves the site. Pages become clean markdown and verified, product-scoped knowledge. A re-sync revises entries in place (same id) and marks missing pages gone (`source_pages`).
  - Internal knowledge from an MCP server's read tool, a GitHub docs folder, or an upload (markdown, text, PDF with the `pdf` extra). `knowledge.visibility`: internal entries are marked for the team, left out of anything read to customers (voice), and a draft that repeats one word for word is refused.
  - `athena product onboard <slug>` / `POST /api/products/{id}/onboard`: sync, extract FAQs, limits, and known issues as proposed knowledge, write a brief in which every line must cite a real entry (uncited lines are dropped), and propose settings (categories, SLAs, routing, watched pages, monitors, acknowledgment template). The proposal is an L4 action draft: a lead approves it through the Dispatcher, which applies it and has Athena announce she owns the product. An approved acknowledgment template is used for that product's cases.
  - Console: Products list and product pages (sources, sync, onboard, uploads, the brief, the proposal and its edits). Tool `get_product` (L0).
  - `Tool.approved_only`: tools never offered to a model, run only as approved actions.
  - Migration `0201_phase2_products`: the tables above, the product fields from MASTER_PLAN Wave 0 (description, signature, tone, categories, style_profile) plus brief, and `knowledge.product_id`, `visibility`, `derived_from`.
- **Keeping knowledge current** (PRD R7):
  - Sources re-sync on their schedule in the background.
  - When a page changes, the knowledge derived from it goes to `needs_review`. When a page vanishes, its own entry does too.
  - Each flagged entry gets a review task (`knowledge_reviews`) and a quest (`quest_log`) for the product lead, and the team gets a notice.
  - `web.changed` for a known page re-crawls it at once.
  - The Knowledge page lists the entries that need review. A reviewer's decision closes the task and the quest.
  - Migration `0202_phase2_reviews`.
- **Marketplace connector** (PRD R4; `type: marketplace`; `features: {marketplace: true}`; docs/CONNECTORS.md):
  - One adapter per site. AppSumo, ported from the n8n workflow, reads the listing's `__NEXT_DATA__`.
  - Questions become cases, customer replies join them, and the team's own replies are recorded without waking Athena.
  - Reviews become cases with their rating, flagged below five stars. Counts whose text isn't readable still open a case per rating.
  - The first poll is a baseline.
  - An unreadable listing raises a monitor alert, which opens an incident and recovers on its own.
  - Approved answers wait in the to-post queue (`post_queue`): a team card, the To post page, and Mark posted. Athena marks an answer posted on its own once the team's reply appears on the page.
  - `Connector.auto_acknowledge`: marketplace threads get no automatic acknowledgment.
  - Intake takes `severity` and `case_meta` from a connector.
  - Migration `0203_phase2_post_queue`.
- **GitHub issues on behalf of an engineer** (PRD R12; `features: {github_drafts: true}`; docs/CONNECTORS.md):
  - `draft_issue` writes a structured, scrubbed report with a duplicate search and suggested labels and assignee. Routing and the approval level come from the product.
  - The card offers File as me, File as Athena, Edit, and Link existing. Who files it is part of what's approved.
  - `draft_issue_comment` posts "+N customers affected" on an existing issue.
  - GitHub App installation-token auth.
  - Personal GitHub links, by token or device flow, stored encrypted (`github_links`, migration `0204`).
  - `redact_personal()` scrubs customer emails, phone numbers, IP addresses and names.
- **Docs drafts and release follow-ups** (PRD R13; docs/PRODUCTS.md):
  - Flag `docs_drafts`:
    - A daily docs-gap scan: 3 or more uncited cases on the same cause or category in 30 days, or a stale docs page. Each gap opens an internal case with a docs draft built in code.
    - `open_docs_pr` (L2) opens a draft PR on the product's docs repo. It never merges.
  - Flag `release_followups`:
    - Release notes are matched against linked issues (including PRs that fix them), open cases, and known issues.
    - Follow-up drafts are created only once a release is marked deployed.
    - Each release gets a readiness checklist (`releases`, `release_checklists`; migration `0205`). Open items go into the daily briefing and become quests.
    - A Releases page and API.
- **Learning from edits** (PRD R20; `features: {edit_learning: true}`; docs/PRODUCTS.md):
  - Reviewers' edits are captured when a draft is sent (`draft_edits`, migration `0206`), scrubbed of personal data, and tagged by heuristics: tone, factual, policy, length, structure, saved_reply.
  - Factual edits become proposed corrections.
  - Weekly style profiles per product, approved by a lead at L4, are injected into case work for that product.
  - Answers sent 3 or more times become proposed saved replies.
  - `/api/metrics` gains `drafts_accepted_unedited`, overall, per product, and per reviewer.

### Phase 1 (team chat)

- **Wave 0 contracts.** Shared interfaces so later phases can be built in parallel, with no change in behaviour (docs/ARCHITECTURE.md, "Contracts for later phases"):
  - `athena.identity`: a `Principal` per person and an `IdentityProvider`. Today it reads the reviewers in athena.yaml. The dispatcher, the tool gate and Telegram ask it instead of `config.reviewer()`. Reviewers gain optional `email`, `role`, `slack_user_id` and `mattermost_user_id`.
  - `athena.scope`: `scope_for(principal)`, which allows everything for now. The case API calls it.
  - A `products` table seeded from `products:`, and `cases.product_id`, set by intake and `update_case` when the product name matches.
  - `notify_team(..., case=, kind=)` and `Connector.notify(..., case=, kind=)`. Older connectors keep working. Supervisor and runtime notices name their case and kind, and the `notify_team` tool takes an optional `case_id`.
  - `features:` flags in athena.yaml, all off by default, with `config.feature("name")`. `athena doctor` lists them.
  - Numbered migrations in `src/athena/migrations/`, recorded in `schema_migrations`. `0101_team_chat` adds `team_members` and `quest_log` for Phase 1. The `agent_runs.model` column moved into `0001`.
