"""Athena configuration: one YAML file, with ${ENV_VAR} interpolation for secrets.

The console can change any setting without touching athena.yaml: it writes `athena.override.yaml` next to it (or in
data_dir when athena.yaml's folder isn't writable, or there is no athena.yaml), which load_config deep-merges over
athena.yaml (config_layer.py). Secrets never go in either file's dashboard part: they're ${VAR}s whose values the
console keeps in the .env beside the override.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator

_ENV_PATTERN = re.compile(r"\$\{([A-Z0-9_]+)(?::-([^}]*))?\}")
_ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")


# The runs an MCP server can be limited to (McpServerConfig.origins). "chat" is a person's chat in the chat app, an
# editor or a terminal: an alias, expanded by run_origins().
McpOrigin = Literal["proactive", "draft", "web", "acp", "cli", "slack", "mattermost", "mcp", "voice", "chat"]
# "chat": every run a person drives by chatting: the chat app, an editor, the terminal, and the Slack or Mattermost bot.
ORIGIN_ALIASES: dict[str, tuple[str, ...]] = {"chat": ("web", "acp", "cli", "slack", "mattermost")}

# "none": no model at all. Athena runs supervisor-only (the setup wizard's "Supervisor only" card).
ProviderName = Literal["anthropic", "openrouter", "openai", "claude-code", "codex", "none"]


class ModelConfig(BaseModel):
    # How chat clients (ACP model menu, dashboard) name this model. The default model's id is "default".
    id: str = "default"
    label: str | None = None
    # anthropic | openrouter | openai | claude-code | codex | none
    provider: ProviderName = "anthropic"
    name: str | None = None  # provider-specific model id; None = the provider's default
    effort: Literal["low", "medium", "high", "xhigh", "max"] = "high"
    max_tokens: int = 16000
    max_turns: int = 30
    # anthropic only: server-side refusal fallback, and streaming reasoning summaries to ACP clients
    fallbacks: bool = True
    show_thinking: bool = True
    api_key_env: str | None = None  # env var holding the key, if not the provider's usual one
    base_url: str | None = None  # Anthropic-compatible gateway, or an OpenAI-compatible endpoint (Ollama, vLLM, ...)
    cli_path: str | None = None  # claude / codex binary for the CLI providers
    timeout_seconds: float = 900  # wall-clock limit per run for the CLI providers


class ModelChoice(BaseModel):
    """One more model operators can pick in chat (`models:` in athena.yaml).

    Unset fields come from `model`. A choice on another provider doesn't inherit `name`, `base_url`, or
    `api_key_env`, which only make sense for the provider they were written for.
    """

    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
    label: str | None = None
    provider: ProviderName | None = None
    name: str | None = None
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    max_tokens: int | None = None
    max_turns: int | None = None
    fallbacks: bool | None = None
    show_thinking: bool | None = None
    api_key_env: str | None = None
    base_url: str | None = None
    cli_path: str | None = None
    timeout_seconds: float | None = None


class Reviewer(BaseModel):
    """A human allowed to approve Athena's actions, up to `max_level`."""

    id: str
    name: str = ""
    max_level: int = 3
    token: str = ""  # HTTP Basic password for the web console / API
    # Who they are elsewhere. Read through athena.identity, never directly.
    role: str | None = None  # admin | lead | engineer | viewer (old names: identity.ROLE_ALIASES); default from max_level
    email: str | None = None  # matches chat users whose id isn't listed (Slack users.info)
    telegram_id: int | None = None
    slack_user_id: str | None = None  # e.g. U012AB3CD
    mattermost_user_id: str | None = None
    discord_user_id: str | None = Field(None, coerce_numbers_to_str=True)  # 17 to 20 digits; quotes are optional
    acp: bool = False  # the operator driving Athena through an ACP client


class PolicyConfig(BaseModel):
    # Actions at or above this autonomy level wait for a human. L3 = individualized customer replies.
    human_approval_from: int = 3
    # L5 means "Athena calls a person" (owner decision 2026-12-08): the person reached by the page approves. Raise it to
    # 2 for a second, independent reviewer on every L5 action.
    # People who approve an L5 action. Unset: 1 with the pager on (the person it reached), 2 without it (as before).
    restricted_reviewers: int | None = Field(None, ge=1, le=3)
    # Highest level Athena may perform without anyone (L2 = templated acks, internal tasks).
    auto_allowed_up_to: int = 2
    approval_ttl_hours: float = 48
    # Off since issue #51: an acknowledgment reaches a customer without a person reading it, so an install asks for it.
    auto_acknowledge: bool = False
    acknowledgment_template: str = (
        "Hi {customer_name},\n\nThanks for reaching out. We've received your request "
        "(reference {case_id}) and are looking into it now. We'll follow up as soon as we "
        "have something useful to share.\n\n— {team_name}"
    )
    team_name: str = "Support Team"
    followups_require_approval: bool = True
    first_followup_hours: float = 24
    second_followup_hours: float = 72
    # AI never closes a case (closing.py): this long after the last follow-up with no reply, the case is marked
    # "Ready to close" and a person closes it. The old name close_after_followup_hours is still read, with a warning.
    mark_ready_after_followup_hours: float = 48
    reopen_window_days: float = 14
    stall_hours: float = 24
    # The first-reply target (min). With features.owner_sla (round 10) it is the target for tickets nobody has rated
    # yet (cases.severity_set_by empty); rated tickets use sla_<severity>_minutes below.
    first_response_minutes: float = 480
    incident_correlation_minutes: float = 30
    # Round 10, SLA (owner_sla.py, features.owner_sla). Targets: a product's own (settings.sla.first_response_minutes)
    # first, else these, by severity:
    sla_urgent_minutes: float = 30  # sev1
    sla_high_minutes: float = 60  # sev2
    sla_normal_minutes: float = 240  # sev3
    sla_low_minutes: float = 480  # sev4
    chat_response_minutes: float = 5  # the response target for live chats (Crisp, Chatwoot, Telegram)
    overdue_hours: float = 12  # still unanswered this long (or 1.5 × the target, if longer): overdue
    sla_digest_minutes: float = 30  # at most one SLA message per person this often
    sla_daily_cap: int = 10  # and at most this many a day; the rest waits for their start-of-shift message
    backlog_threshold: int = 5  # this many tickets past target in one inbox: one backlog message to its people
    backlog_every_hours: float = 2  # at most this often per inbox
    sla_warnings_live: bool = False  # off: warnings are only written to the audit log (shadow), nobody is messaged
    # Owners for waiting tickets nobody owns (assign.py): someone on the ticket's inbox, on shift, with the fewest
    # waiting. "suggest" shows the pick on the case and assigns nobody; "assign" also assigns in Athena and the helpdesk.
    # A product's own settings.auto_assign wins over this.
    auto_assign: Literal["off", "suggest", "assign"] = "suggest"
    auto_assign_max_open: int = 15  # nobody is given another ticket while they hold this many waiting ones
    # The helpdesk's owner counts even when Athena doesn't know them (hands_off.py): she writes no draft and sends no first
    # reply on a ticket FreeScout has assigned to such a person, and withdraws the drafts that wait on it.
    respect_helpdesk_owner: bool = False
    still_working_template: str = (
        "Hi {customer_name},\n\nA quick update: we're still working on your request (reference {case_id}) and haven't "
        "forgotten you. We'll reply as soon as we have a proper answer.\n\n— {sender_name}, {team_name}"
    )


    @model_validator(mode="before")
    @classmethod
    def _renamed(cls, data: Any) -> Any:
        if isinstance(data, dict) and "close_after_followup_hours" in data:
            import warnings

            data = dict(data)
            old = data.pop("close_after_followup_hours")
            data.setdefault("mark_ready_after_followup_hours", old)
            warnings.warn("policy.close_after_followup_hours is now policy.mark_ready_after_followup_hours: Athena only marks a "
                          "case ready to close, and a person closes it", DeprecationWarning, stacklevel=2)
        return data


class ProactiveConfig(BaseModel):
    interval_seconds: float = 60
    max_concurrent_runs: int = 3
    daily_briefing_hour: int | None = 8  # local hour; None disables
    investigate_incidents: bool = True
    # Tell the team the moment a customer opens a ticket or chat, comes back to a closed one, or writes again after our
    # reply (notice kind `new_message`), instead of only when it runs late.
    new_message_alerts: bool = False
    # How many runs the loop starts, so a backlog (the model back after an outage) is worked a few cases at a time,
    # newest wait first, instead of all at once. Cases a person starts by hand don't count.
    max_starts_per_tick: int = 5
    max_starts_per_hour: int = 60  # a rolling hour


class WebConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8088
    public_url: str = "http://127.0.0.1:8088"
    intake_token: str = ""  # bearer token for /api/events and /api/intake
    # Athena's chat app (webui/) as people's browsers reach it, e.g. https://athena.example.com/chat/ or
    # http://localhost:3000. The console's Chat page shows it inside the console. Default: $ATHENA_CHAT_URL.
    chat_url: str = ""
    # Other origins allowed to call the chat API with credentials (an Agent WebUI or CopilotKit app on its own host).
    cors_origins: list[str] = Field(default_factory=list)
    # Proxies whose X-Forwarded-For / X-Forwarded-Proto are believed (IPs or CIDRs): Agent WebUI, nginx. Sign-in rate
    # limits and the login audit log use the address they report.
    trusted_proxies: list[str] = Field(default_factory=list)


# Features still being rolled out. Each is off until `features: {name: true}` in athena.yaml.
# Add a line here with the code it guards; remove it (and the checks) once the feature is always on.
FEATURES: dict[str, str] = {
    "slack_bot": "Slack bot connector (type: slack): case threads, approval buttons, @Athena, /athena",
    "chat_routing": "routes: on chat connectors, sending a product, severity, or case kind to its own channel",
    "crisp_history": "Crisp conversation-history and private-note tools, and the catch-up poll",
    "hello_athena": "\"Hello Athena\" DM setup, shift briefings with quests, nudges, and handoff notes",
    "mattermost_bot": "Mattermost bot connector (type: mattermost)",
    "discord_bot": "Discord bot connector (type: discord): reads chosen channels into cases, approval buttons, replies in threads",
    "accounts": "Multi-user accounts (PRD R15): email and password sign-in, Settings → Users and Access, 2FA",
    "team_scope": "Per-product and per-team access (PRD R18): teams own products, people see their teams' work. Needs accounts",
    "connector_store": "Connectors kept in the database with encrypted secrets, managed through /api/connectors (PRD R1)",
    "product_onboarding": "Product sources, the crawler, internal KB import, onboarding runs and proposals, Products pages",
    "marketplace": "Marketplace connector (type: marketplace): AppSumo questions, replies, and reviews; the to-post queue",
    "github_drafts": "draft_issue and draft_issue_comment, File as me / File as Athena / Link existing, GitHub account linking",
    "docs_drafts": "Docs gap detection (internal cases with a docs draft) and the open_docs_pr tool (draft PRs only)",
    "release_followups": "Releases matched to cases and known issues, follow-ups once deployed, readiness checklists, Releases page",
    "edit_learning": "Learning from reviewers' edits: edit tags, per-product style profiles, saved replies, factual corrections",
    "vuln_watch": "Daily tech and vulnerability watch per product (techwatch/), the tech digest, and product health reports",
    "csat_survey": "One-question satisfaction survey after a verified resolution, and recovery tasks for low scores",
    "voice_of_customer": "Weekly voice-of-the-customer report per product",
    "review_prompts": "Review (Trustpilot) invite drafts for every eligible customer when a case closes",
    "risk_flags": "VIP and risk flags on cases and customers (refund, legal, churn, anger), routed to the product lead or on-call",
    "n8n_tools": "n8n webhook workflows registered as Athena tools (n8n_<name>), gated by their level",
    "product_levels": "Per-product action levels: a lead raises or lowers a tool's or draft kind's level for one product",
    "hybrid_search": "Knowledge search by full-text plus pgvector similarity, merged by reciprocal-rank fusion (PostgreSQL)",
    "setup_ui": "First-run setup wizard, Test connection and the Health page in the console (PRD R1). Needs accounts",
    "remote_mcp": "Remote MCP server at /mcp with OAuth against Athena accounts, for each person's own Claude or Antigravity (PRD R17). Needs accounts",
    "background_work": "Settings → Background: supervisor-only, an org API key with a budget, a local model, or wait for engineers (PRD R17)",
    "companion_services": "Settings → Services: n8n, Uptime Kuma and the browser, bundled or connected; Kuma monitors for products (PRD R4)",
    "browser_tools": "Athena opens web pages in a real browser, reads them and keeps screenshots with the case; clicking and typing wait for a level 4 approval (browser.py). Set it up under Settings → Services → Browser",
    "watched_pages": "Watched pages managed in the console, checked by the built-in webwatch on their own schedules (PRD R4)",
    "webwatch_js": "webwatch pages with render_js: fetched with a headless browser (needs Playwright installed)",
    "owner_sla": "Round 10 SLA (owner_sla.py): a real-time clock with targets by severity; everyone sees the queue, one person at a time is nudged (Take it / I'm on it / Not me), backlog alerts, late acknowledgments; policy.sla_warnings_live off = audit only",
    "auto_send": "Athena sends a safe L3 reply as its assignee after a 60-second cancellable delay, when the product and the person allow it (autosend.py)",
    "first_reply": "A new ticket or chat nobody owns goes to one person and gets a first reply in their name: the full answer when auto-send clears it, else a short \"I'm on it\"; everything after it waits for approval (first_reply.py)",
    "weekly_digest": "A short weekly message to each Admin: drafts written and approved, reply times with and without a draft, against the baseline (adoption.py)",
    "helpdesk_drafts": "Athena's customer-facing drafts are also saved as a draft reply in the helpdesk ticket (FreeScout), for the ticket's owner",
    "slack_people": "Each person connects their own Slack: their chat can search, read and post as them (each post confirmed)",
    "knowledge_repo": "Verified knowledge added in Athena is saved to the product's GitHub repository as a draft pull request a person merges",
    "helpdesk_send_guard": "FreeScout replies: the conversation is read right before posting (gone, spam, deleted, draft, closed or not brought in: not sent), a lost answer is checked instead of resent, and replies go out as the approver",
    "no_reply_needed": "Athena can propose closing spam and other messages that need no answer; a person approves and nothing is sent",
    "external_investigation": "Remote MCP: a person's own agent finds a case by its helpdesk ticket and hands over its investigation as a draft for approval (investigations.py). Needs remote_mcp",
    "customer_technical_level": "A person sets each customer's technical level (beginner, intermediate, expert) and replies are written to match; Athena may only suggest one for a person to confirm (technical_level.py)",
    "draft_verification": "Before reviewers see a customer reply, a second model checks each claim in it against the draft's evidence; unsupported claims lower its confidence and add a warning (verification.py)",
    "recheck_approvals": "Waiting approvals kept current: resolving or closing a case withdraws its drafts that no longer apply, an action draft older than recheck.action_max_age_hours is refused on approval, and the scheduled check (recheck.scheduled) withdraws closed, answered or gone drafts (recheck.py)",
    "inbound_webhooks": "Managed inbound webhook endpoints at /webhooks/in/<id>: a secret per sender, bound to one inbox, with Crisp and Chatwoot presets or a JSON field mapping",
    "code_search": "Read-only code_search and read_file tools (L0) over the product checkouts athena.yaml names under `code:`, for investigating a ticket in the product's source (code_tools.py)",
    "jev": "Jev (TypeSafe's typed-judgment model) on OpenRouter: Choice, Score and yes/no questions with a daily budget (jev.py); judgments only, code decides",
    "pager": "L5 call and pager (connectors/pager.py): Slack urgent DM + @channel, phone call (Twilio or ElevenLabs) and PagerDuty, up the product's ladder until someone acknowledges; page_person tool",
    "off_hours": "Alone mode (coverage.py): Athena knows, per product, when nobody who covers it is on shift (from each person's working hours), shows it on the overview, the console header and /status, and records coverage.changed when that flips; the off_hours: block sets what each level may do then",
    "eval_cases": "Every rejected draft and every substantive edit is kept as an eval case (scrubbed of personal data), so `athena eval replay` can test a prompt or model change on past cases before a person approves it (evals.py)",
    "model_routing": "Named models per task (`routing:`, model_router.py): drafts on the draft model (Claude Sonnet 5.5), heavy work and deep triage on the heavy model (Claude Opus 5.5); drafts say which model wrote them",
    "model_ledger": "The model-call ledger: every model call (Claude, OpenRouter, OpenAI-compatible, Jev) is recorded with its tokens, cost and purpose, and each case shows its trace and total cost (ledger.py, trace.py)",
    "jev_supervisor": "Supervisor judgments from Jev (jev_supervisor.py): is the customer chasing, did the fix work, is a follow-up useful, who is a stalled case waiting on, is it ready to close; shown on the case and chat cards. Code decides; a person closes. Needs jev",
    "observability": "GET /metrics for Prometheus (behind its own token), more numbers and per-draft quality scores in /api/metrics, and alerts to the product's alert channel: cost over budget, Jev down, queue late, page not acknowledged (observability.py)",
    "knowledge_candidates": "Sent answers, reviewers' factual corrections, tickets solved with evidence and community answers are proposed as knowledge, scrubbed of personal data, for a person to verify (knowledge_candidates.py)",
    "knowledge_answers": "When Jev's triage is on and a verified entry answers the customer's message, the draft model adapts it instead of a full run; the draft waits for approval like any other (knowledge_answers.py)",
    "slack_intent": "Slack and Mattermost: Jev reads what a DM or @mention wants before any AI run. A command runs at once, a hello gets a hello, and an approval is pointed at the card's buttons; only questions go on (chat_intent.py)",
    "slack_knowledge_first": "Slack and Mattermost: a question a verified knowledge entry answers gets that entry, named as such; the AI runs only when none does",
    "slack_teach": "Slack and Mattermost: a Teach Athena button under Athena's answers proposes the answer as internal knowledge, for a person to verify",
    "slack_ask_budget": "Slack and Mattermost: each person's asks are also bounded by what they cost in a day (the connector's ask_cost_per_day_usd, 2.00 by default), read from the model-call ledger",
    "card_actions": "Approval cards in chat keep up with their draft (they close when it is decided elsewhere, and say what the customer was told), and Slack cards get Redraft, Edit, Skip, Investigate, quick rewrites and a More menu; Telegram cards get the ones that need no form.",
    "night_reply": "At night (nobody who covers the product is on shift), a new ticket that needs more from the customer gets a short first reply that asks for it, in the first-reply person's name, checked by rules and by Jev before it goes. Needs first_reply, auto_send and jev.",
    "urgent_wake": "At night (nobody who covers the product is on shift), a ticket that reports a site down, payments failing, a security problem or lost data pages the people on the pager's ladder. Needs pager and a ladder; uses Jev when it is on.",
}

# What each feature needs on this install before it can do anything (readiness.py says it in words, Settings shows it).
# One row per flag in FEATURES; () when switching it on is enough. A new flag gets its row in the same commit. Needs:
#   "team_ai"  "knowledge"  "sent_drafts"  "resolved_cases"  "triaged_cases"  "n8n_tool"
#   "connector:<type>"  "setting:<dotted.path>"  "product_setting:<dotted.path>"  "feature:<flag>"
# and "a|b" when either will do.
FEATURE_NEEDS: dict[str, tuple[str, ...]] = {
    "slack_bot": ("connector:slack",),
    "chat_routing": (),
    "crisp_history": ("connector:crisp",),
    "hello_athena": ("connector:slack|connector:mattermost",),
    "mattermost_bot": ("connector:mattermost",),
    "discord_bot": ("connector:discord",),
    "accounts": (),
    "team_scope": ("feature:accounts",),
    "connector_store": (),
    "product_onboarding": (),
    "marketplace": ("connector:marketplace",),
    "github_drafts": (),
    "docs_drafts": ("resolved_cases|knowledge",),
    "release_followups": (),
    "edit_learning": ("sent_drafts",),
    "vuln_watch": (),
    "csat_survey": ("resolved_cases",),
    "voice_of_customer": ("triaged_cases",),
    "review_prompts": ("setting:feedback.reviews.invite_url|product_setting:feedback.invite_url",),
    "risk_flags": (),
    "n8n_tools": ("n8n_tool",),
    "product_levels": (),
    "hybrid_search": ("knowledge",),
    "setup_ui": ("feature:accounts",),
    "remote_mcp": ("feature:accounts",),
    "background_work": (),
    "companion_services": (),
    "browser_tools": ("feature:companion_services",),
    "watched_pages": (),
    "webwatch_js": (),
    "owner_sla": (),
    "auto_send": ("feature:accounts", "product_setting:auto_send"),
    "first_reply": ("feature:accounts", "feature:team_scope"),
    "weekly_digest": (),
    "helpdesk_drafts": ("connector:freescout",),
    "slack_people": ("connector:slack",),
    "knowledge_repo": ("connector:github",),
    "helpdesk_send_guard": ("connector:freescout",),
    "no_reply_needed": (),
    "external_investigation": ("feature:remote_mcp",),
    "customer_technical_level": (),
    "draft_verification": ("team_ai",),
    "recheck_approvals": (),
    "inbound_webhooks": (),
    "code_search": ("setting:code.checkouts",),
    "jev": ("jev_key",),
    "pager": ("pager_ladder",),
    "off_hours": (),
    "eval_cases": (),
    "model_routing": ("team_ai", "setting:routing"),
    "model_ledger": (),
    "jev_supervisor": ("feature:jev", "jev_key"),
    "observability": (),
    "knowledge_candidates": (),
    "knowledge_answers": ("feature:jev", "team_ai", "knowledge"),
    "slack_intent": ("connector:slack|connector:mattermost", "feature:jev"),
    "slack_knowledge_first": ("connector:slack|connector:mattermost", "knowledge"),
    "slack_teach": ("connector:slack|connector:mattermost",),
    "slack_ask_budget": ("connector:slack|connector:mattermost", "feature:model_ledger"),
    "card_actions": ("connector:slack|connector:mattermost|connector:discord|connector:telegram",),
    "night_reply": ("feature:first_reply", "feature:auto_send", "feature:jev", "jev_key"),
    "urgent_wake": ("feature:pager", "pager_ladder"),
}


class TeamConfig(BaseModel):
    """"Hello Athena" DMs (features.hello_athena)."""

    nudges_per_hour: int = 3  # most DMs a person gets in an hour during their shift, besides the briefing and handoff
    handoff_to_channel: bool = True  # also post each end-of-shift handoff note in the team channel


class TechWatchConfig(BaseModel):
    """The daily tech and vulnerability watch (`features: {vuln_watch: true}`). Each product's stack, repos and security
    owner live in its product settings; these are the install-wide defaults."""

    run_hour: int = Field(7, ge=0, le=23)  # local hour (config.timezone) of the daily run and digest
    sources: list[Literal["osv", "ghsa", "nvd"]] = Field(default_factory=lambda: ["osv", "ghsa"])
    github_connector: str | None = None  # whose token reads repos and GitHub advisories; default: the first github connector
    nvd_api_key_env: str = "NVD_API_KEY"  # NVD works without a key, slowly
    feeds: list[dict[str, Any]] = Field(default_factory=list)  # [{url, label}] advisory RSS/Atom feeds matched against stacks
    include_dev: bool = False  # also check development-only dependencies
    customer_lookback_days: int = 90  # customers who wrote about a product this recently count as possibly affected
    weekly_report_weekday: int | None = Field(0, ge=0, le=6)  # Monday = 0; None turns the weekly product report off


class CsatConfig(BaseModel):
    delay_hours: float = 1  # after a verified resolution
    max_age_days: float = 3  # cases resolved longer ago than this aren't surveyed (e.g. when the flag is first turned on)
    low_score: int = Field(2, ge=1, le=4)  # this score or lower opens a recovery task for the lead
    reply_window_days: float = 7  # how long a bare "1".."5" reply counts as the answer
    template: str = (
        "Hi {name},\n\nHow did we do with \"{title}\" ({case_id})? Reply with a number from 1 (poor) to 5 (excellent), "
        "or pick one:\n{links}\n\nA comment is welcome too.\n\n— {team}"
    )


class VocConfig(BaseModel):
    weekday: int = Field(0, ge=0, le=6)  # Monday = 0
    hour: int = Field(9, ge=0, le=23)  # local time (config.timezone)


class ReviewsConfig(BaseModel):
    invite_url: str = ""  # e.g. https://www.trustpilot.com/evaluate/example.com; a product can set its own
    cooldown_days: int = Field(180, ge=1)  # at most one invite per customer in this many days
    reply_window_days: float = 30  # how long "stop" in reply to an invite opts the customer out
    template: str = (
        "Hi {name},\n\nThanks for getting in touch about \"{title}\". We'd value your honest opinion of our support, "
        "whatever it is. If you'd like to share it, you can write a review here:\n{invite_url}\n\n"
        "To stop review requests from us, use this link or reply \"stop\": {opt_out_url}\n\n— {team}"
    )

    @model_validator(mode="after")
    def _compliant(self) -> ReviewsConfig:
        from .feedback.reviews import lint_invite

        problems = lint_invite(self.template)
        if problems:
            raise ValueError("feedback.reviews.template: " + "; ".join(problems))
        return self


class FeedbackConfig(BaseModel):
    """Satisfaction surveys, the voice-of-the-customer report and review invites (PRD R21). Per-product switches live in
    the product's settings (`feedback: {csat, reviews, invite_url, lead}`)."""

    csat: CsatConfig = Field(default_factory=CsatConfig)
    voc: VocConfig = Field(default_factory=VocConfig)
    reviews: ReviewsConfig = Field(default_factory=ReviewsConfig)


class RiskFlagsConfig(BaseModel):
    """VIP and risk flags (`features: {risk_flags: true}`). Flags route a case to a person; they never change what a
    customer is sent."""

    vip_emails: list[str] = Field(default_factory=list)  # customers who are always VIP
    vip_domains: list[str] = Field(default_factory=list)  # e.g. bigcustomer.com
    # A new flag raises the case to at least this severity. Never lowers it.
    raise_severity: dict[str, Literal["sev1", "sev2", "sev3"]] = Field(default_factory=lambda: {"legal": "sev2", "vip": "sev2"})
    long_wait_hours: float = 8  # a customer waiting this long for our reply is at risk
    reopen_threshold: int = Field(2, ge=1)  # reopened this many times: at risk


class AutoSendConfig(BaseModel):
    """Limits on auto-send (`features: {auto_send: true}`) for the whole team, on top of each product's and each person's
    own choice and the person's daily cap."""

    min_confidence: float = Field(0.8, ge=0, le=1)  # a draft Athena is less sure of than this waits for a person
    team_daily_cap: int = Field(100, ge=0)  # auto-sends for the whole team per day (config.timezone), scheduled ones included
    first_reply_only: bool = False  # only the first message to a customer may go out on its own; later ones wait for a person


class FirstReplyConfig(BaseModel):
    """Who takes new tickets and chats and how soon they get a first reply (`features: {first_reply: true}`,
    first_reply.py). The person must have auto-send on in their own profile."""

    person: str = ""  # an account id; empty: nothing happens
    products: list[str] = Field(default_factory=list)  # product slugs; empty: nothing happens
    # How long Athena may work on a full answer before the short reply goes out instead.
    ticket_wait_minutes: float = Field(10, ge=0)
    chat_wait_minutes: float = Field(2, ge=0)
    max_age_hours: float = Field(6, gt=0)  # an older one (Athena was down, a backlog) is left to a person
    ticket_text: str = (
        "Hi {customer_name},\n\nThanks for getting in touch. I have your message and I'm looking into it now. "
        "I'll write back here with an answer, or a question if I need something from you."
    )
    chat_text: str = "Hi {customer_name}, thanks for reaching out! I'm looking into this now and will write back here."


class JevConfig(BaseModel):
    """Jev, TypeSafe's typed-judgment model (`features: {jev: true}`, jev.py): Choice, Score and yes/no questions about
    text Athena already has. Jev judges; code decides. Any failure is "no answer", and the caller falls back to its rules."""

    enabled: bool = True  # with features.jev on; false stops every call without touching the flag
    # openrouter: OpenRouter's chat completions with `model`; typesafe: TypeSafe's own /v1/systemone (model jev-latest)
    endpoint: Literal["openrouter", "typesafe"] = "openrouter"
    base_url: str | None = None  # unset: https://openrouter.ai/api/v1, or https://api.typesafe.ai/v1
    model: str = "~typesafe/jev-latest"
    api_key_env: str = "OPENROUTER_API_KEY"  # the env var holding the key (TYPESAFE_API_KEY for the typesafe endpoint)
    timeout_seconds: float = Field(10, gt=0, le=120)  # per attempt; one retry follows a failure
    daily_budget_usd: float = Field(1.0, ge=0)  # once today's calls cost this much, Jev isn't asked until tomorrow
class ModelPrice(BaseModel):
    """What one model costs, in US dollars per million tokens (`prices:` in athena.yaml, features.model_ledger)."""

    model_config = ConfigDict(extra="forbid")
    input: float = Field(ge=0)
    output: float = Field(ge=0)
    cache_read: float | None = Field(None, ge=0)  # unset: a tenth of `input`
    cache_write: float | None = Field(None, ge=0)  # unset: 1.25 times `input`


class PagerProduct(BaseModel):
    """One product's ladder and where its @channel alert goes."""

    model_config = ConfigDict(extra="forbid")
    ladder: list[str] = Field(default_factory=list)  # person ids in order: on-call, backup, lead
    alert_channel: str | None = None  # a Slack or Mattermost channel; unset: the bot's alert_channel


class PagerConfig(BaseModel):
    """L5: Athena calls (`features: {pager: true}`, connectors/pager.py). A page goes to the first person on the product's
    ladder by Slack urgent DM, a phone call and PagerDuty (whichever are set), with @channel in the product's alert
    channel, and moves to the next person every `repeat_minutes` until someone acknowledges."""

    repeat_minutes: float = Field(10, gt=0, le=240)  # each person has this long to acknowledge before the next is paged
    rounds: int = Field(2, ge=1, le=10)  # times through the ladder before the page gives up and tells the whole team
    # When an L5 action waits for a person: "alone" pages only while nobody is on shift (alone mode, sprint task E),
    # "always" pages every time, "never" leaves it to the approval card.
    page_l5: Literal["alone", "always", "never"] = "alone"
    ladder: list[str] = Field(default_factory=list)  # the default ladder, for a product without its own
    products: dict[str, PagerProduct] = Field(default_factory=dict)  # by product slug
    phones: dict[str, str] = Field(default_factory=dict)  # person id -> phone number, as ${VAR}s from .env
    phone: Literal["none", "twilio", "elevenlabs"] = "none"
    twilio_account_sid: str = ""  # ${TWILIO_ACCOUNT_SID}
    twilio_auth_token: str = ""  # ${TWILIO_AUTH_TOKEN}
    twilio_from: str = ""  # the calling number, ${TWILIO_FROM}
    elevenlabs_api_key: str = ""  # ${ELEVENLABS_API_KEY}
    elevenlabs_agent_id: str = ""  # an ElevenLabs agent that reads the page out
    elevenlabs_phone_number_id: str = ""  # the agent's phone number id in ElevenLabs
    pagerduty_routing_key: str = ""  # ${PAGERDUTY_ROUTING_KEY}: Events v2 integration key; empty skips PagerDuty


class OffHoursConfig(BaseModel):
    """Alone mode (`features: {off_hours: true}`, coverage.py): what Athena may do for a product while nobody who covers
    it is on shift. Who covers a product: the people in `cover` for it, else the people assigned to it (directly or by a
    team) and its named lead, else everyone who works cases. Their working hours come from their own profiles."""

    enabled: bool = True  # with features.off_hours on; false makes every product count as covered without touching the flag
    auto_upto_level: int = Field(2, ge=0, le=5)  # alone, actions up to this level run on their own (logged)
    stall_levels: list[int] = Field(default_factory=lambda: [3, 4])  # alone, these levels stall: holding reply + queue
    page_level: int = Field(5, ge=0, le=5)  # alone, this level calls a person now (the pager)
    holding_reply: bool = True  # alone on a stalled level: send the customer a short personal holding reply
    one_holding_per_case: bool = True  # at most one holding reply per case, however often the customer writes
    cover: dict[str, list[str]] = Field(default_factory=dict)  # product slug -> person ids who cover it (overrides the rest)

    @model_validator(mode="after")
    def _levels_apart(self) -> OffHoursConfig:
        if any(n < 0 or n > 5 for n in self.stall_levels):
            raise ValueError("off_hours.stall_levels are levels 0 to 5")
        if any(n <= self.auto_upto_level or n == self.page_level for n in self.stall_levels):
            raise ValueError("off_hours.stall_levels must be above auto_upto_level and not the page_level")
        if self.page_level <= self.auto_upto_level:
            raise ValueError("off_hours.page_level must be above auto_upto_level")
        return self


class ObservabilityConfig(BaseModel):
    """Metrics and alerts (`features: {observability: true}`, observability.py). Costs need features.model_ledger too."""

    model_config = ConfigDict(extra="forbid")
    # What Prometheus sends to read GET /metrics, as ${ATHENA_METRICS_TOKEN}. It opens nothing else. Empty: only a
    # signed-in person who sees every product can read it.
    metrics_token: str = ""
    daily_cost_usd: float | None = Field(None, gt=0)  # alert when all model calls since 00:00 UTC cost more; unset: no alert
    product_daily_cost_usd: dict[str, float] = Field(default_factory=dict)  # the same per product, by slug
    jev_down_minutes: float = Field(10, ge=0)  # alert when Jev has not answered for longer than this
    # Alert when a queued action waits longer than this; unset: longer than its own case's first-reply target
    queue_sla_minutes: float | None = Field(None, gt=0)
    page_ack_minutes: float = Field(15, gt=0)  # alert when nobody acknowledged a page for longer than this


class RoutingConfig(BaseModel):
    """Which named model does which job (`features: {model_routing: true}`, model_router.py). The rules are in code;
    these are the model ids and the thresholds. Without `routing:` every run is on `model`, as before."""

    model_config = ConfigDict(extra="forbid")
    # Ids from `models:` (or the main model's id). Drafts, replies, holding replies and knowledge adaptations run on
    # `draft`; heavy work and deep triage on `heavy`.
    draft: str = "sonnet"
    heavy: str = "opus"
    # A draft on a case is heavy work when the case has this many customer and team messages (internal notes not counted)
    long_thread_messages: int = Field(12, ge=2, le=500)
    heavy_severities: list[str] = Field(default_factory=lambda: ["sev1"])  # a case rated one of these is an incident
    incidents: bool = True  # a case linked to an infrastructure incident is heavy work
    # A case whose last run used this many tool calls (it needed a long investigation) goes to `heavy` next time
    many_tool_turns: int = Field(20, ge=1, le=1000)


class VerificationConfig(BaseModel):
    """The second model that checks a customer reply's claims before reviewers see it (`features: {draft_verification:
    true}`, verification.py). It gets no tools; a failure or timeout leaves the draft marked "not verified"."""

    # Who checks: "model" is `verification.model`; "owner_ai" is the own Claude Code, Codex or Antigravity of the person
    # who owns the case, under the rules it has for background drafts, with `verification.model` (when set) as the fallback.
    checker: Literal["model", "owner_ai"] = "model"
    # The id of a model from `models:`; unset is the main model (`model`). Pick another model than the one that drafts,
    # so the check isn't the same model agreeing with itself. An API model, or the team's Claude Code or Codex: either
    # way the checker runs with no tools at all.
    model: str | None = None
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None  # the check's effort; unset is the model's own
    not_the_writer: bool = False  # never let the model that wrote a draft check it (the draft is "not verified" instead)
    timeout_seconds: float = Field(60, gt=0, le=600)  # the reply goes to reviewers "not verified" after this
    confidence_ceiling: float = Field(0.5, ge=0, le=1)  # the most confidence a reply with an unsupported claim keeps


class RecheckConfig(BaseModel):
    """Checking waiting approvals again (recheck.py). Check again and Dismiss always work for reviewers; the automatic
    parts below run only with `features: {recheck_approvals: true}`."""

    action_max_age_hours: float = Field(24, gt=0)  # an action draft older than this is refused on approval; check it again
    # A follow-up draft waiting longer than this is withdrawn by Check again (and the scheduled check): its moment passed
    followup_max_age_hours: float = Field(48, gt=0)
    scheduled: bool = False  # also run "check only" on a schedule, over drafts waiting longer than `scheduled_after_hours`
    scheduled_after_hours: float = Field(24, gt=0)
    scheduled_every_minutes: float = Field(60, ge=5)  # how often the scheduled check runs
    scheduled_batch: int = Field(50, ge=1, le=500)  # drafts read per scheduled run, oldest first
    live_read_timeout_seconds: float = Field(10, gt=0, le=120)  # a helpdesk read slower than this keeps the draft
    redrafts_per_hour: int = Field(20, ge=0)  # new drafts "Check and redraft" may start for the whole team, per hour
    redrafts_per_day: int = Field(100, ge=0)  # ... and per day (config.timezone)


class BaselineConfig(BaseModel):
    """The team's numbers from before Athena, so the weekly digest (`features: {weekly_digest: true}`) and /api/metrics
    can show them next to this week's. All optional; copy them from the helpdesk's own reports."""

    first_response_median_minutes: float | None = Field(None, ge=0)
    under_30_min_share: float | None = Field(None, ge=0, le=1)  # 0 to 1: first replies within 30 minutes
    close_median_minutes: float | None = Field(None, ge=0)
    measured: str | None = None  # what the numbers cover, e.g. "FreeScout, 30 days to 2026-11-18"


class EmbeddingsConfig(BaseModel):
    """The embeddings endpoint for hybrid search (`features: {hybrid_search: true}`): any OpenAI-compatible
    POST /embeddings, such as OpenAI, Ollama (http://localhost:11434/v1), vLLM, LiteLLM or Voyage."""

    base_url: str = "https://api.openai.com/v1"
    model: str = "text-embedding-3-small"
    api_key_env: str | None = "OPENAI_API_KEY"
    dimensions: int | None = None  # ask for this many dimensions, where the model supports it
    batch_size: int = Field(32, ge=1, le=512)
    batches_per_tick: int = Field(4, ge=1)  # entries embedded per proactive tick = batch_size x this
    timeout_seconds: float = 30


class ConnectorConfig(BaseModel):
    model_config = ConfigDict(extra="allow")

    type: str
    name: str | None = None
    enabled: bool = True

    @property
    def settings(self) -> dict[str, Any]:
        return dict(self.model_extra or {})


class McpServerConfig(BaseModel):
    """An MCP server whose tools Athena may use (stdio or streamable HTTP)."""

    name: str
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    # Autonomy level assigned to this server's tools; >= human_approval_from means each call is approved.
    level: int = 3
    allow: list[str] | None = None  # tool allowlist; None = all tools
    levels: dict[str, int] = Field(default_factory=dict)  # a level per tool name, over `level` (Setup → Tools & MCP)
    # Which runs are offered this server's tools (ToolContext.origin); None = every run. "chat" means web, acp and cli.
    origins: list[McpOrigin] | None = None


def run_origins(origins: list[str] | None) -> frozenset[str] | None:
    """The ToolContext.origin values a server limited to `origins` may be used from (None: every run)."""
    if origins is None:
        return None
    return frozenset(o for name in origins for o in ORIGIN_ALIASES.get(name, (name,)))


class CodeCheckout(BaseModel):
    """A local checkout of a product's source that the code tools may read (features.code_search)."""

    model_config = ConfigDict(extra="forbid")
    product: str  # the product's slug, name or id
    path: str  # an absolute directory on the Athena server; a link inside it may not lead out of it
    name: str = ""  # how the model names it when a product has more than one checkout; default: the folder's name
    allow: list[str] = Field(default_factory=list)  # glob patterns a file must match (e.g. "src/**"); empty = every file
    deny: list[str] = Field(default_factory=list)  # more patterns never read, on top of CodeConfig.deny


# Never read, whatever a checkout's allow says: secrets, keys, local databases and vendored code. A pattern matches a
# file's name or any folder on its path.
DEFAULT_CODE_DENY = [".env", ".env.*", "*.env", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore", "*.crt", "*.der",
                     "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*", ".git", ".npmrc", ".pypirc", ".netrc", ".htpasswd",
                     "auth.json", "*credential*", "*secret*", "*.tfstate*", "*.tfvars", "*.ppk", "*.ovpn", "*.sqlite", "*.sqlite3",
                     "*.db", "node_modules", "vendor"]


class N8nWorkflowConfig(BaseModel):
    """One n8n webhook workflow declared in athena.yaml for one product (sprint task R): registered as the tool
    n8n_<name>_<product slug>, at L4 when it changes customer data (refund, licence, plan). Like a workflow added in
    the console, a call above the auto level waits for a person cleared for its level, and runs once."""

    model_config = ConfigDict(extra="forbid")
    name: str  # refund | licence_reset | plan_change | ...
    product: str  # the product's name or slug
    url: str  # the workflow's webhook URL
    description: str
    input_schema: dict[str, Any] = Field(default_factory=dict)
    level: int = Field(4, ge=0, le=5)
    changes_customer_data: bool = True
    auth_header: str | None = None  # e.g. X-N8N-Token
    secret_env: str | None = None  # ATHENA_N8N_... holding that header's value
    timeout_seconds: float = 30
    enabled: bool = True


class N8nAutomationConfig(BaseModel):
    workflows: list[N8nWorkflowConfig] = Field(default_factory=list)


class AutomationConfig(BaseModel):
    n8n: N8nAutomationConfig = Field(default_factory=N8nAutomationConfig)


class CodeConfig(BaseModel):
    """The product checkouts the read-only code tools search (features.code_search). Set in athena.yaml only: the
    console's override can't add, change or point one elsewhere (YAML_ONLY)."""

    model_config = ConfigDict(extra="forbid")
    checkouts: list[CodeCheckout] = Field(default_factory=list)
    deny: list[str] = Field(default_factory=lambda: list(DEFAULT_CODE_DENY))
    max_file_bytes: int = Field(256 * 1024, ge=1024, le=10 * 1024 * 1024)  # a bigger file is neither searched nor read
    max_read_lines: int = Field(400, ge=10, le=5000)  # lines read_file returns at most per call
    max_matches: int = Field(50, ge=1, le=500)  # matching lines code_search returns at most
    max_output_chars: int = Field(12000, ge=1000, le=20000)  # characters either tool returns at most
    timeout_seconds: float = Field(15, gt=0, le=120)  # a search slower than this stops with what it found


class S3Config(BaseModel):
    """An S3-compatible bucket: AWS S3, Cloudflare R2, MinIO, Backblaze B2, DigitalOcean Spaces."""

    model_config = ConfigDict(extra="forbid")
    endpoint: str = ""  # https://<account>.r2.cloudflarestorage.com; empty = AWS S3
    region: str = ""  # e.g. eu-central-1; auto for R2
    bucket: str = ""
    prefix: str = ""  # a folder in the bucket, when other things live there too
    access_key_id: str = ""  # both keys empty = the server's own identity (IAM role, IRSA, workload identity, AWS_* variables)
    secret_access_key: str = ""
    encryption: Literal["auto", "sse-kms"] = "auto"  # auto = SSE-S3 where the provider has it
    kms_key_id: str = ""


class StorageConfig(BaseModel):
    """Where original uploads (and backups sent to the bucket) are kept. Settings → Storage wins over this once saved."""

    model_config = ConfigDict(extra="forbid")
    backend: Literal["local", "s3"] = "local"
    s3: S3Config = Field(default_factory=S3Config)


class BackupsConfig(BaseModel):
    """Where Settings → Backups puts archives kept on this server. The schedule and the rest are set on that page."""

    model_config = ConfigDict(extra="forbid")
    dir: str = ""  # empty = backups/ in data_dir; another disk is better


class Config(BaseModel):
    organization_id: str = "default"
    organization_name: str = ""  # the company Athena works for; empty = Athena names no company
    products: list[str] = Field(default_factory=list)
    data_dir: str = "./data"
    database_url: str | None = None
    timezone: str = "UTC"
    model: ModelConfig = Field(default_factory=ModelConfig)  # the proactive loop's model, and chat's default
    models: list[ModelChoice] = Field(default_factory=list)  # more models operators can switch to in chat
    policy: PolicyConfig = Field(default_factory=PolicyConfig)
    proactive: ProactiveConfig = Field(default_factory=ProactiveConfig)
    web: WebConfig = Field(default_factory=WebConfig)
    reviewers: list[Reviewer] = Field(default_factory=list)
    connectors: list[ConnectorConfig] = Field(default_factory=list)
    mcp_servers: list[McpServerConfig] = Field(default_factory=list)
    diagnostics_allow_private_targets: bool = False
    # Autonomy level for tools from MCP servers an ACP client attaches; L3+ asks the operator each call.
    acp_client_mcp_level: int = 3
    team: TeamConfig = Field(default_factory=TeamConfig)
    # Feature flags (FEATURES above). Everything new is off by default.
    features: dict[str, bool] = Field(default_factory=dict)
    techwatch: TechWatchConfig = Field(default_factory=TechWatchConfig)
    feedback: FeedbackConfig = Field(default_factory=FeedbackConfig)
    risk_flags: RiskFlagsConfig = Field(default_factory=RiskFlagsConfig)
    auto_send: AutoSendConfig = Field(default_factory=AutoSendConfig)
    first_reply: FirstReplyConfig = Field(default_factory=FirstReplyConfig)
    embeddings: EmbeddingsConfig = Field(default_factory=EmbeddingsConfig)
    baseline: BaselineConfig = Field(default_factory=BaselineConfig)  # before-Athena numbers (adoption.py)
    verification: VerificationConfig = Field(default_factory=VerificationConfig)  # features.draft_verification
    routing: RoutingConfig | None = None  # features.model_routing: named models per task (model_router.py); unset = `model`
    jev: JevConfig = Field(default_factory=JevConfig)  # features.jev: typed judgments (jev.py)
    # Jev sorts a customer's new message before any Brain run (jev_triage.py): off; shadow = record only; on = follow
    jev_triage: Literal["off", "shadow", "on"] = "off"
    recheck: RecheckConfig = Field(default_factory=RecheckConfig)  # checking waiting approvals again (recheck.py)
    code: CodeConfig = Field(default_factory=CodeConfig)  # product checkouts for the code tools (athena.yaml only)
    pager: PagerConfig = Field(default_factory=PagerConfig)  # features.pager: L5 calls and pages (connectors/pager.py)
    automation: AutomationConfig = Field(default_factory=AutomationConfig)  # n8n workflows per product (features.n8n_tools)
    off_hours: OffHoursConfig = Field(default_factory=OffHoursConfig)  # features.off_hours: alone mode (coverage.py)
    observability: ObservabilityConfig = Field(default_factory=ObservabilityConfig)  # features.observability: metrics and alerts
    storage: StorageConfig = Field(default_factory=StorageConfig)  # original uploads: this server or a bucket (storage.py)
    backups: BackupsConfig = Field(default_factory=BackupsConfig)
    # Model prices for the ledger (features.model_ledger), by model id: they win over Athena's own table (ledger.PRICES)
    prices: dict[str, ModelPrice] = Field(default_factory=dict)

    _source_path: str | None = PrivateAttr(default=None)
    _override_path: str | None = PrivateAttr(default=None)  # the dashboard's athena.override.yaml, when merged in
    _override_error: str | None = PrivateAttr(default=None)  # why the override was left out at load, if it was
    _base_raw: dict[str, Any] | None = PrivateAttr(default=None)  # athena.yaml as written (before ${VAR}s)
    _boot_dump: dict[str, Any] | None = PrivateAttr(default=None)  # the whole config as loaded, before anything changed it

    @property
    def source_path(self) -> str | None:
        """The athena.yaml this config came from, if any."""
        return self._source_path

    @property
    def override_path(self) -> str | None:
        """The dashboard's override file merged into this config at load, if any."""
        return self._override_path

    @model_validator(mode="after")
    def _unique_model_ids(self) -> Config:
        choices = self.model_choices()
        if self.verification.model is not None and self.verification.model not in {m.id for m in choices}:
            raise ValueError(f"verification.model '{self.verification.model}' is not one of the models: "
                             f"{', '.join(m.id for m in choices)}")
        if self.routing is not None:
            for key in ("draft", "heavy"):
                mid = getattr(self.routing, key)
                if mid not in {m.id for m in choices}:
                    raise ValueError(f"routing.{key} '{mid}' is not one of the models: {', '.join(m.id for m in choices)}. "
                                     "Add it under models: (docs/PROVIDERS.md#named-models-per-task)")
        return self

    def model_choices(self) -> list[ModelConfig]:
        """`model` first, then each of `models` filled in from it. Ids are unique."""
        base = self.model
        choices = [base]
        for choice in self.models:
            if any(c.id == choice.id for c in choices):
                raise ValueError(f"model id '{choice.id}' is used twice (the default model's id is '{base.id}')")
            fields = choice.model_dump(exclude_unset=True)
            fields.setdefault("label", None)  # a label names one model; never inherit the default's
            if fields.get("provider", base.provider) != base.provider:
                for key in ("name", "base_url", "api_key_env"):
                    fields.setdefault(key, None)
            choices.append(base.model_copy(update=fields))
        return choices

    @property
    def db_url(self) -> str:
        if self.database_url:
            return self.database_url
        data = Path(self.data_dir).expanduser().resolve()
        data.mkdir(parents=True, exist_ok=True)
        return f"sqlite:///{data / 'athena.db'}"

    def reviewer(self, reviewer_id: str) -> Reviewer | None:
        return next((r for r in self.reviewers if r.id == reviewer_id), None)

    def feature(self, name: str) -> bool:
        """Whether a flagged feature is on. Asking about a name missing from FEATURES is a bug, so it raises."""
        if name not in FEATURES:
            raise KeyError(f"unknown feature '{name}'. Known: {', '.join(sorted(FEATURES))}")
        return bool(self.features.get(name, False))

    def unknown_features(self) -> list[str]:
        """Flags in athena.yaml this version doesn't know (a typo, or a config from a newer Athena)."""
        return sorted(set(self.features) - set(FEATURES))


OVERRIDE_NAME = "athena.override.yaml"
# Where an MCP server or connector connects: its secrets are sent there, so moving it is moving them.
ADDRESS_FIELDS = ("url", "base_url", "host", "imap_host", "smtp_host", "imap_port", "smtp_port")
# A connector's secrets that only check what comes in (webhooks, Slack's signature, Mattermost's slash command): never sent
# to its address, so it may move with them. A secret that is also sent anywhere doesn't belong here.
INBOUND_ONLY_SETTINGS = frozenset({"webhook_secret", "signing_secret", "command_token"})
DASHBOARD_KEY = "_dashboard"  # the override's own settings: {enabled: true|false, updated_at, updated_by}
REMOVE_KEY = "_remove"  # in an override's connectors or mcp_servers: {name: x, _remove: true} drops x
KEYED_LISTS = {"connectors": "name", "mcp_servers": "name"}  # merged item by item; every other list replaces
# Settings only athena.yaml may hold: the console's override never changes them. `code` names folders on the server
# that the model may read, so only whoever runs the install chooses them. `storage` says where files go: in the console
# it has its own page for Admins (Settings → Storage), never Configuration, which Leads can edit. `backups` names a folder
# Athena writes to and deletes from.
YAML_ONLY = frozenset({"code", "storage", "backups"})
FILE_ENV: set[str] = set()  # variables load_env took from a .env file (a restart reads those files again)


def _interpolate(value: Any, env: dict[str, str] | None = None) -> Any:
    env = os.environ if env is None else env
    if isinstance(value, str):
        # like the shell's ${VAR:-default}: the default also covers a variable set to "" (as .env.example leaves them)
        return _ENV_PATTERN.sub(lambda m: env.get(m.group(1)) or m.group(2) or "", value)
    if isinstance(value, list):
        return [_interpolate(v, env) for v in value]
    if isinstance(value, dict):
        return {k: _interpolate(v, env) for k, v in value.items()}
    return value


def item_key(item: Any, field: str) -> str | None:
    """A connector's (or MCP server's) identity in a merge: its name, else its type (as Athena names connectors)."""
    if not isinstance(item, dict):
        return None
    key = item.get(field) or (item.get("type") if field == "name" else None)
    return str(key) if key else None


def merge_config(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    """`over` deep-merged into `base` (neither is changed). Mappings merge; lists replace, except connectors and
    mcp_servers, which merge item by item by name (`{name: x, _remove: true}` drops x; new names are added last).
    Keys starting with "_" (the override's own settings) never reach the config."""
    out = dict(base)
    for key, value in over.items():
        if key.startswith("_") or key in YAML_ONLY:
            continue
        if key in KEYED_LISTS and isinstance(value, list) and isinstance(base.get(key), list):
            out[key] = _merge_items(base[key], value, KEYED_LISTS[key])
        elif isinstance(value, dict) and isinstance(base.get(key), dict):
            out[key] = _merge_maps(base[key], value)
        else:
            out[key] = _strip_meta(value)
    return out


def _merge_maps(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in over.items():
        out[key] = _merge_maps(base[key], value) if isinstance(value, dict) and isinstance(base.get(key), dict) else value
    return out


def _merge_items(base: list[Any], over: list[Any], field: str) -> list[Any]:
    out = list(base)
    for item in over:
        key = item_key(item, field)
        at = next((i for i, b in enumerate(out) if key is not None and item_key(b, field) == key), None)
        if isinstance(item, dict) and item.get(REMOVE_KEY):
            if at is not None:
                out.pop(at)
            continue
        if at is None:
            out.append(_strip_meta(item))
        else:
            out[at] = _merge_maps(out[at], _strip_meta(item)) if isinstance(out[at], dict) else _strip_meta(item)
    return out


def _strip_meta(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip_meta(v) for k, v in value.items() if k != REMOVE_KEY}
    if isinstance(value, list):
        return [_strip_meta(v) for v in value]
    return value


def override_enabled(over: dict[str, Any] | None) -> bool:
    """Whether the dashboard's override applies (its `_dashboard: {enabled: …}` switch; on unless turned off)."""
    meta = (over or {}).get(DASHBOARD_KEY)
    return not isinstance(meta, dict) or meta.get("enabled", True) is not False


def _writable_dir(path: Path) -> bool:
    return path.is_dir() and os.access(path, os.W_OK)


def override_location(config_file: Path | None, base_raw: dict[str, Any]) -> Path:
    """Where the dashboard's override lives: ATHENA_OVERRIDE; else athena.override.yaml beside athena.yaml (when one is
    there already, or that folder is writable); else in data_dir (Docker mounts athena.yaml read-only)."""
    if os.environ.get("ATHENA_OVERRIDE"):
        return Path(os.environ["ATHENA_OVERRIDE"]).expanduser()
    data_dir = Path(os.environ.get("ATHENA_DATA_DIR") or str(_interpolate(base_raw.get("data_dir") or "./data"))).expanduser()
    if config_file is not None and config_file.exists():
        beside = config_file.parent / OVERRIDE_NAME
        if beside.exists() or (not (data_dir / OVERRIDE_NAME).exists() and _writable_dir(config_file.parent)):
            return beside
    return data_dir / OVERRIDE_NAME


def athena_home() -> Path:
    """Where a device-wide Athena keeps athena.yaml, .env, and its data, like ~/.claude or ~/.codex."""
    return Path(os.environ.get("ATHENA_HOME") or "~/.athena").expanduser()


def config_path() -> Path:
    """ATHENA_CONFIG, else ./athena.yaml (a project or deployment), else the device-wide one in ATHENA_HOME."""
    if os.environ.get("ATHENA_CONFIG"):
        return Path(os.environ["ATHENA_CONFIG"])
    local = Path("athena.yaml")
    return local if local.exists() else athena_home() / "athena.yaml"


def parse_env_value(raw: str) -> str:
    """A .env value: quotes stripped; inside double quotes, \\n, \\" and \\\\ are unescaped (as python-dotenv does)."""
    value = raw
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        quote, value = value[0], value[1:-1]
        if quote == '"' and "\\" in value:
            value = re.sub(r'\\([n"\\])', lambda m: {"n": "\n", '"': '"', "\\": "\\"}[m.group(1)], value)
    return value


def read_env_file(path: Path) -> dict[str, str]:
    try:
        text = path.read_text() if path.is_file() else ""
    except OSError:  # another user's .env (mode 600), as for a chat agent in its own container: nothing to read
        return {}
    out: dict[str, str] = {}
    for line in text.split("\n"):  # not splitlines(): a pasted secret holding U+2028 or \x85 would start a line of its own
        m = _ENV_LINE.match(line)
        if m and not line.lstrip().startswith("#"):
            out[m.group(1)] = parse_env_value(m.group(2))
    return out


def load_env(path: Path) -> None:
    """KEY=value lines from a .env file. Variables already in the environment win."""
    for key, value in read_env_file(path).items():
        if key not in os.environ:
            os.environ[key] = value
            FILE_ENV.add(key)


def load_config(path: str | os.PathLike[str] | None = None) -> Config:
    p = Path(path) if path else config_path()
    base: dict[str, Any] = {}
    if p.exists():
        load_env(p.parent / ".env")  # secrets live next to the config, so `athena` works from any directory
        base = yaml.safe_load(p.read_text()) or {}
        if not isinstance(base, dict):
            raise ValueError(f"{p} must be a mapping of settings")
    raw, over_path, error = base, override_location(p if p.exists() else None, base), None
    over: dict[str, Any] = {}
    if over_path.is_file():
        if over_path.parent != p.parent:
            load_env(over_path.parent / ".env")
        try:
            loaded = yaml.safe_load(over_path.read_text()) or {}
            over = loaded if isinstance(loaded, dict) else {}
        except (yaml.YAMLError, OSError) as e:
            error = f"{over_path} was left out: {e}"
    if over and override_enabled(over):
        try:
            config = Config.model_validate(_interpolate(merge_config(base, over)))
            raw = merge_config(base, over)
        except ValueError as e:  # a broken override never stops Athena: athena.yaml alone still starts her
            error = f"{over_path} was left out: {e}"
            config = Config.model_validate(_interpolate(base))
    else:
        config = Config.model_validate(_interpolate(base))
    if error:
        import logging

        logging.getLogger("athena.config").error("%s", error)
    config._source_path = str(p.resolve()) if p.exists() else None
    config._override_path = str(over_path.resolve()) if over_path.is_file() and raw is not base else None
    config._override_error = error
    config._base_raw = base
    if os.environ.get("ATHENA_DATABASE_URL"):  # set for `athena mcp-serve` started by a CLI provider
        config.database_url = os.environ["ATHENA_DATABASE_URL"]
    if os.environ.get("ATHENA_DATA_DIR"):  # the chat app's container sees Athena's data volume at another path
        config.data_dir = os.environ["ATHENA_DATA_DIR"]
    config._boot_dump = config.model_dump(mode="json")
    return config
