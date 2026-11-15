"""Athena configuration: one YAML file, with ${ENV_VAR} interpolation for secrets."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator

_ENV_PATTERN = re.compile(r"\$\{([A-Z0-9_]+)(?::-([^}]*))?\}")
_ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")


ProviderName = Literal["anthropic", "openrouter", "openai", "claude-code", "codex"]


class ModelConfig(BaseModel):
    # How chat clients (ACP model menu, dashboard) name this model. The default model's id is "default".
    id: str = "default"
    label: str | None = None
    # anthropic | openrouter | openai | claude-code | codex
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
    role: str | None = None  # admin | operator | lead | support_engineer | engineer | viewer; default from max_level
    email: str | None = None  # matches chat users whose id isn't listed (Slack users.info)
    telegram_id: int | None = None
    slack_user_id: str | None = None  # e.g. U012AB3CD
    mattermost_user_id: str | None = None
    acp: bool = False  # the operator driving Athena through an ACP client


class PolicyConfig(BaseModel):
    # Actions at or above this autonomy level wait for a human. L3 = individualized customer replies.
    human_approval_from: int = 3
    # Highest level Athena may perform without anyone (L2 = templated acks, internal tasks).
    auto_allowed_up_to: int = 2
    approval_ttl_hours: float = 48
    auto_acknowledge: bool = True
    acknowledgment_template: str = (
        "Hi {customer_name},\n\nThanks for reaching out. We've received your request "
        "(reference {case_id}) and are looking into it now. We'll follow up as soon as we "
        "have something useful to share.\n\n— {team_name}"
    )
    team_name: str = "Support Team"
    followups_require_approval: bool = True
    first_followup_hours: float = 24
    second_followup_hours: float = 72
    close_after_followup_hours: float = 48
    reopen_window_days: float = 14
    stall_hours: float = 24
    first_response_minutes: float = 30
    incident_correlation_minutes: float = 30


class ProactiveConfig(BaseModel):
    interval_seconds: float = 60
    max_concurrent_runs: int = 3
    daily_briefing_hour: int | None = 8  # local hour; None disables
    investigate_incidents: bool = True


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
    "remote_mcp": "Remote MCP server at /mcp with OAuth against Athena accounts, for each person's own Claude (PRD R17). Needs accounts",
    "background_work": "Settings → Background: supervisor-only, an org API key with a budget, a local model, or wait for engineers (PRD R17)",
    "companion_services": "Settings → Services: n8n and Uptime Kuma, bundled or connected; Kuma monitors for products (PRD R4)",
    "watched_pages": "Watched pages managed in the console, checked by the built-in webwatch on their own schedules (PRD R4)",
    "webwatch_js": "webwatch pages with render_js: fetched with a headless browser (needs Playwright installed)",
    "auto_send": "Athena sends a safe L3 reply as its assignee after a 60-second cancellable delay, when the project and the person allow it (autosend.py)",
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
    embeddings: EmbeddingsConfig = Field(default_factory=EmbeddingsConfig)

    _source_path: str | None = PrivateAttr(default=None)

    @property
    def source_path(self) -> str | None:
        """The athena.yaml this config came from, if any."""
        return self._source_path

    @model_validator(mode="after")
    def _unique_model_ids(self) -> Config:
        self.model_choices()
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


def _interpolate(value: Any) -> Any:
    if isinstance(value, str):
        # like the shell's ${VAR:-default}: the default also covers a variable set to "" (as .env.example leaves them)
        return _ENV_PATTERN.sub(lambda m: os.environ.get(m.group(1)) or m.group(2) or "", value)
    if isinstance(value, list):
        return [_interpolate(v) for v in value]
    if isinstance(value, dict):
        return {k: _interpolate(v) for k, v in value.items()}
    return value


def athena_home() -> Path:
    """Where a device-wide Athena keeps athena.yaml, .env, and its data, like ~/.claude or ~/.codex."""
    return Path(os.environ.get("ATHENA_HOME") or "~/.athena").expanduser()


def config_path() -> Path:
    """ATHENA_CONFIG, else ./athena.yaml (a project or deployment), else the device-wide one in ATHENA_HOME."""
    if os.environ.get("ATHENA_CONFIG"):
        return Path(os.environ["ATHENA_CONFIG"])
    local = Path("athena.yaml")
    return local if local.exists() else athena_home() / "athena.yaml"


def load_env(path: Path) -> None:
    """KEY=value lines from a .env file. Variables already in the environment win."""
    if not path.is_file():
        return
    for line in path.read_text().splitlines():
        m = _ENV_LINE.match(line)
        if m:
            value = m.group(2)
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            os.environ.setdefault(m.group(1), value)


def load_config(path: str | os.PathLike[str] | None = None) -> Config:
    p = Path(path) if path else config_path()
    if p.exists():
        load_env(p.parent / ".env")  # secrets live next to the config, so `athena` works from any directory
        config = Config.model_validate(_interpolate(yaml.safe_load(p.read_text()) or {}))
        config._source_path = str(p.resolve())
    else:
        config = Config()
    if os.environ.get("ATHENA_DATABASE_URL"):  # set for `athena mcp-serve` started by a CLI provider
        config.database_url = os.environ["ATHENA_DATABASE_URL"]
    return config
