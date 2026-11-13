# Changelog

## Unreleased

### Phase 4 (own the desk)

- **Tech and vulnerability watch** (PRD R14, behind `features.vuln_watch`). A product's stack is declared through `PUT /api/techwatch/products/{slug}` or read from its repos' manifests. Once a day Athena asks OSV and GitHub Security Advisories (plus NVD by CPE and RSS advisory feeds when configured) about it, and decides in code, from the affected version ranges, whether each advisory applies. Items that apply open an internal `vulnerability` case and send a `security` notice naming the product's security owner. Undecidable items open a case for review, and the rest are recorded with the reason. Upgrades resolve open items on the next run. A daily tech digest and a weekly product report are posted per product, and `/api/techwatch/products/{slug}/health` gives the product owner's view. New table `vuln_items` (migration `0404_tech_watch`).

### Phase 1 (team chat)

- **Wave 0 contracts.** Shared interfaces so later phases can be built in parallel, with no change in behaviour (docs/ARCHITECTURE.md, "Contracts for later phases"):
  - `athena.identity`: a `Principal` per person and an `IdentityProvider`. Today it reads the reviewers in athena.yaml. The dispatcher, the tool gate and Telegram ask it instead of `config.reviewer()`. Reviewers gain optional `email`, `role`, `slack_user_id` and `mattermost_user_id`.
  - `athena.scope`: `scope_for(principal)`, which allows everything for now. The case API calls it.
  - A `products` table seeded from `products:`, and `cases.product_id`, set by intake and `update_case` when the product name matches.
  - `notify_team(..., case=, kind=)` and `Connector.notify(..., case=, kind=)`. Older connectors keep working. Supervisor and runtime notices name their case and kind, and the `notify_team` tool takes an optional `case_id`.
  - `features:` flags in athena.yaml, all off by default, with `config.feature("name")`. `athena doctor` lists them.
  - Numbered migrations in `src/athena/migrations/`, recorded in `schema_migrations`. `0101_team_chat` adds `team_members` and `quest_log` for Phase 1. The `agent_runs.model` column moved into `0001`.
