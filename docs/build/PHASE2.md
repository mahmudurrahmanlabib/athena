# Athena build brief: Phase 2 (Onboarding, knowledge, engineering)

Source of truth: `docs/PRD.md`. Covers PRD **R5–R7, R12, R13, R20, and the marketplace part of R4**. It builds on Phase 1 (chat bots, routing, `team_members`) and on the **Wave 0 foundation** in `MASTER_PLAN.md` (the `products` table).

Ground rules are the same as Phase 1: the dispatcher gate for everything, untrusted external text, deterministic counts in code, offline tests with fakes, `ruff` clean, and docs updated.

## 1. Product object and onboarding (R5, R6)

The `products` table and model come from Wave 0. This phase adds:
- **Sources** per product, in a `product_sources` table: `kind` (website | docs | internal_kb | changelog | status | pricing | marketplace | github_repo), `url` or `mcp_server`, `trust` (official | internal), `schedule`, `last_synced_at`, `status`.
- **Crawler** (`knowledge/crawl.py`):
  - sitemap first, then same-domain links
  - obeys robots.txt
  - page cap and rate limit per source
  - reuses the existing SSRF guard (refuse private and loopback hosts, check every redirect)
  - HTML to clean markdown, with nav, footer and boilerplate stripped
  - stores pages as knowledge entries: `status=verified` for official sources, `kind=doc`, `source=url`, product-scoped
- **Internal KB import:** from an MCP server listed under `mcp_servers` (read tools only), an upload (markdown, PDF or text), or a Git repo docs folder. Entries are marked `internal: true` and are never quoted verbatim to customers. Add a `visibility` column and enforce it in `search_knowledge` results for customer-facing drafts.
- **Onboarding run** (`athena product onboard <slug>`, plus API `POST /api/products/{id}/onboard`):
  1. Sync all sources.
  2. Extract FAQs, limits and known issues as `proposed` knowledge.
  3. Generate a **product brief**: a model run with a fixed template, stored on the product, with every claim cited by entry id.
  4. Propose settings: SLAs, triage categories, routing, watched pages, monitors, an acknowledgment template. These are stored as a pending `product_proposal` the lead approves.
  5. On approval, apply the settings and post the "I now own support for X" message to the product's channel.
- Console pages (existing FastAPI and Jinja console): Products list, Product detail (sources, brief, proposal approve/edit).

## 2. Keeping knowledge current (R7)

- A scheduler re-syncs each source (default nightly) and diffs pages by content hash.
- A changed or removed page marks dependent knowledge `needs_review` and adds a review task (quest) for the product lead.
- `web.changed` events for a docs URL trigger an immediate re-crawl of that page.

## 3. Marketplace connector with per-site adapters (R4 decision)

- `connectors/marketplace.py`, `type: marketplace`. Settings: `listings: [{site: appsumo, url, product}]`, `poll_seconds` (default 900).
- Adapter interface `MarketplaceAdapter.fetch(listing) -> list[Item]`, where an item is a question, reply or review, with `id`, `parent_id`, `author`, `is_vendor`, `title`, `body`, `url`, `created`, and `rating` for reviews.
- **AppSumo adapter:** port the logic from the n8n workflow "Klasio AppSumo - Q&A alerts":
  - parse `__NEXT_DATA__` from `/products/<slug>/questions/?page=1..N`
  - comments have `parent_id` and `answer_type == "partner"` for vendor replies
  - the review count is at `deal.deal_review.review_count`
  - fetch the reviews page for review text and rating where it's available

  Prefer an official API, RSS or partner email if one exists. The adapter must fail loudly (alert to the alert channel) when the page can't be parsed.
- Mapping:
  - a question becomes a case (`kind=customer`, `source=marketplace`)
  - a customer reply joins its question's case
  - vendor replies are recorded but don't wake Athena
  - a review becomes a case with the rating, and below 5 stars it's flagged
  - first run sets a baseline and alerts nothing
- Delivery: approved answers go to the existing `manual` "to post" queue. The chat card shows the final text, a link, and a **Mark posted** button.
- When this ships, document switching off the n8n workflow.

## 4. GitHub issues on behalf of an engineer (R12)

- Extend `connectors/github.py`:
  - GitHub App auth (installation token) alongside the existing token
  - per-user linking (OAuth device flow or a personal token), stored encrypted on `team_members`/users
- New tool `draft_issue` (L1) creates an action draft with:
  - title and impact
  - affected versions and the number of linked customer cases
  - environment, repro, expected vs actual
  - redacted logs and case links
  - the duplicate-search result
  - suggested labels and assignee

  `required_level` = 3 by default, configurable per product (2 = automatic).
- The approval card gets the buttons **File as me**, **File as Athena**, **Edit**, **Link existing**. File-as-me uses the clicker's linked token. If none is linked, fall back with a clear message.
- Tool `draft_issue_comment` (L1 → approval) for "+N customers affected".
- Repo routing per product from `product_sources(kind=github_repo)`.

## 5. Docs drafts and release follow-ups (R13)

- **Docs gap detection:** at least 3 resolved cases in 30 days with the same root cause or category and no KB citation, or a `needs_review` docs page. That creates an internal case with a markdown docs draft.
- Tool `open_docs_pr` (L2): opens a **draft PR** to the product's docs repo with the draft. It never merges.
- **Release intake** (extends the existing release handling): for each new release, match its notes against open cases, known issues and linked dev issues. Then:
  - draft follow-ups for affected cases (kind `followup`, L3), sent only once the release is marked deployed or available
  - update or deprecate KB entries (proposed)
  - draft docs changes
- **Release readiness checklist** per product, in a `release_checklists` table: known issues documented, KB updated, saved replies updated, team briefed, follow-ups sent. Unchecked items appear in the daily briefing and as quests.

## 6. Learning from edits (R20)

- When a draft is edited before approval (the existing `Dispatcher.edit` keeps revisions), store `{original, final, product, editor}` in a `draft_edits` table.
- Classifier (a cheap model call or heuristics) tags each edit: tone, factual, policy, length, structure, saved_reply. Customer personal data is stripped before storing (reuse `redact.py`, plus email, phone and name scrubbing).
- **Style profile** per product (`products.style_profile`): proposed updates aggregated weekly, verified by the lead, injected into the customer-care hat for that product.
- **Saved replies:** answers approved at least 3 times with high similarity become proposed `saved_reply` knowledge entries. Drafts can cite them.
- **Factual edits** become `propose_knowledge` corrections, with the case as the source.
- A metric for drafts accepted without edits, per product and per engineer, in `/api/metrics`.

## Tests

- Crawler: robots, cap, SSRF, HTML→markdown.
- Onboarding proposal approve flow.
- Marketplace AppSumo adapter on fixture HTML: question/reply/vendor threading, baseline, and the parse-failure alert.
- `draft_issue` gating and file-as-me versus file-as-app.
- Docs PR stays a draft.
- Release follow-up waits for deployed.
- Edit capture, redaction and the saved-reply threshold.
