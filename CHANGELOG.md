# Changelog

## Unreleased

### Phase 4 (own the desk)

- **Tech and vulnerability watch** (PRD R14, behind `features.vuln_watch`). A product's stack is declared through `PUT /api/techwatch/products/{slug}` or read from its repos' manifests. Once a day Athena asks OSV and GitHub Security Advisories (plus NVD by CPE and RSS advisory feeds when configured) about it, and decides in code, from the affected version ranges, whether each advisory applies. Items that apply open an internal `vulnerability` case and send a `security` notice naming the product's security owner. Undecidable items open a case for review, and the rest are recorded with the reason. Upgrades resolve open items on the next run. A daily tech digest and a weekly product report are posted per product, and `/api/techwatch/products/{slug}/health` gives the product owner's view. New table `vuln_items` (migration `0404_tech_watch`).
- **Satisfaction, voice of the customer and review invites** (PRD R21), each behind its own flag:
  - `csat_survey`: a one-question survey after a verified resolution, once per case (L2). A bare rating in reply, or the button on the linked page, records the answer without reopening the case. Low scores open a recovery task for the product lead.
  - `voice_of_customer`: a weekly per-product report with top issues, feature requests by linked issue and customer count, risk phrases, and the satisfaction trend.
  - `review_prompts`: Trustpilot-compliant review invites for every eligible customer when a case closes, drafted at L3 for the engineer. They never depend on the rating, skip customers who opted out or were invited within the cooldown, and use linted templates.
  - New tables `csat_responses` and `review_invites` (migration `0405_feedback`), the intake hook `Intake.interceptors`, draft kinds `survey` and `review_invite`, public pages under `/feedback/`, and `/api/feedback/*`.
- **VIP and risk flags** (PRD R22, behind `features.risk_flags`). Rules raise flags from records: refund, churn, legal and public-escalation phrases, long waits for a real answer, repeated reopens, low satisfaction, and VIP lists. The model raises anger and CRM value through the `flag_case` tool, with evidence. A new flag can raise severity (never lower it) and goes to the product lead, or on-call outside hours, with a next step, and Athena drafts a reply for approval. Flags never change what a customer is sent. Badges show on the case page and in the case record. New table `case_flags` (migration `0406_case_flags`), the `risk_flag` notice kind, and `/api/flags/*`.
- **Routine work at set levels** (PRD R10):
  - `n8n_tools`: n8n webhook workflows registered through `/api/n8n-tools` become `n8n_<name>` tools behind the usual gate. At L3+ a call becomes an action draft. Workflows that change customer data are L4 at least, carry an idempotency key per approval, and keep their secrets in environment variables.
  - `product_levels`: a lead overrides a tool's or draft kind's level per product (`/api/levels/products/{slug}`). Actions that need a person by default always do, and L4/L5 can only be raised. The tool gate (`Toolbox.call`) and `Dispatcher.create_draft` use the case's product.
  - New tables `n8n_tools` and `product_action_levels` (migration `0402_routine_work`).
- **Hybrid knowledge search** (behind `features.hybrid_search`, PostgreSQL with pgvector). Knowledge entries are embedded through any OpenAI-compatible endpoint (`embeddings:`) and re-embedded when they change. The `search_knowledge` tool merges PostgreSQL full-text and vector rankings by reciprocal-rank fusion, and vector hits pass the same tenancy filters as full-text ones. SQLite keeps full-text only. Migration `0409_knowledge_embeddings` adds `knowledge.embedding` where pgvector is installed, and the compose `db` service now uses `pgvector/pgvector:pg16`.

### Phase 1 (team chat)

- **Wave 0 contracts.** Shared interfaces so later phases can be built in parallel, with no change in behaviour (docs/ARCHITECTURE.md, "Contracts for later phases"):
  - `athena.identity`: a `Principal` per person and an `IdentityProvider`. Today it reads the reviewers in athena.yaml. The dispatcher, the tool gate and Telegram ask it instead of `config.reviewer()`. Reviewers gain optional `email`, `role`, `slack_user_id` and `mattermost_user_id`.
  - `athena.scope`: `scope_for(principal)`, which allows everything for now. The case API calls it.
  - A `products` table seeded from `products:`, and `cases.product_id`, set by intake and `update_case` when the product name matches.
  - `notify_team(..., case=, kind=)` and `Connector.notify(..., case=, kind=)`. Older connectors keep working. Supervisor and runtime notices name their case and kind, and the `notify_team` tool takes an optional `case_id`.
  - `features:` flags in athena.yaml, all off by default, with `config.feature("name")`. `athena doctor` lists them.
  - Numbered migrations in `src/athena/migrations/`, recorded in `schema_migrations`. `0101_team_chat` adds `team_members` and `quest_log` for Phase 1. The `agent_runs.model` column moved into `0001`.
