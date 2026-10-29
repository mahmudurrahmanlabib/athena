# Roadmap

How the original Proactive Support OS brief maps onto Athena.

| Brief phase | Status in v0.1 | Next |
|---|---|---|
| 1. Core platform (API, schema, ingestion, agent adapter, console, Telegram approvals, draft versioning, dispatch, audit) | ✅ | Per-team queues and assignment rules |
| 2. Shared memory | ✅ FTS search, scopes, review gate, provenance, `athena kb add` | pgvector hybrid retrieval; doc-site crawler; conflict detection |
| 3. Proactive monitoring | ✅ Kuma, Alertmanager, generic; correlation; external diagnostics | Prometheus queries as tools; hosting control-plane MCP |
| 4. Lifecycle and developer coordination | ✅ continuous conversations, GitHub issues/PRs/releases, overdue nudges, verified resolution, 24 h and 72 h follow-ups, briefings | Linear/Jira connectors; deploy-event ingestion (released ≠ deployed) |
| 5. Community and web intelligence | ✅ RSS/Atom, manual intake, page diffs, release intake | Facebook Pages via Graph API; Discourse; GitHub Discussions GraphQL |
| 6. Voice | ✅ post-call transcripts, mid-call tools, verified lookups | Outbound callbacks through ElevenLabs (approval-gated) |
| 7. Meetings | ⚠️ coordination hat and reminders only | Calendar connector; transcript intake (Meet/Zoom/Teams, where permitted) |
| 8. Hardening | ⚠️ tests for lifecycle, approvals, dispatch, ACP, webhooks, MCP | Agent eval suite; failure injection; RBAC by team; per-tenant keys |

Deliberately out of scope until validated separately: autonomous production remediation without L4 approval, unrestricted community publishing, unsupervised outbound voice, and silent meeting attendance.
