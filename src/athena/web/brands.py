"""Brand tiles: the logos of the tools Athena connects to, as finished light tiles that read on the dark theme.

Each tile is a PNG at static/brands/<slug>.png (256 px, already rounded). Templates never use these paths directly:
they call the `brand_tile(slug, size)` macro in templates/_ui.html, which asks `brand_tile()` below. An unknown slug
gives a neutral tile with the first letter of the name, so a new connector type never breaks a page.

To add a brand: drop the PNG in static/brands/ (lowercase, hyphenated slug) and add a line to BRANDS.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

STATIC = Path(__file__).parent / "static"

# slug -> name, category, file (relative to /static). `placeholder` marks a stand-in logo.
BRANDS: dict[str, dict[str, Any]] = {
    # models and providers
    "anthropic": {"name": "Anthropic", "category": "model"},
    "claude": {"name": "Claude", "category": "model"},
    "openai": {"name": "OpenAI", "category": "model"},
    "openrouter": {"name": "OpenRouter", "category": "model"},
    "ollama": {"name": "Ollama", "category": "model"},
    "vllm": {"name": "vLLM", "category": "model"},
    # coding agents and editors (MCP clients)
    "claude-code": {"name": "Claude Code", "category": "coding"},
    "codex": {"name": "Codex", "category": "coding"},
    "cursor": {"name": "Cursor", "category": "coding"},
    "zed": {"name": "Zed", "category": "coding"},
    "jetbrains": {"name": "JetBrains", "category": "coding"},
    # helpdesks and inboxes
    "crisp": {"name": "Crisp", "category": "helpdesk"},
    "chatwoot": {"name": "Chatwoot", "category": "helpdesk"},
    "freescout": {"name": "FreeScout", "category": "helpdesk"},
    "intercom": {"name": "Intercom", "category": "helpdesk"},
    "zendesk": {"name": "Zendesk", "category": "helpdesk"},
    "email": {"name": "Email", "category": "helpdesk"},
    "gmail": {"name": "Gmail", "category": "helpdesk"},
    # team chat
    "slack": {"name": "Slack", "category": "chat"},
    "mattermost": {"name": "Mattermost", "category": "chat"},
    "discord": {"name": "Discord", "category": "chat"},
    "telegram": {"name": "Telegram", "category": "chat"},
    "whatsapp": {"name": "WhatsApp", "category": "chat"},
    # monitoring and watching
    "uptime-kuma": {"name": "Uptime Kuma", "category": "monitoring"},
    "grafana": {"name": "Grafana", "category": "monitoring"},
    "prometheus": {"name": "Prometheus", "category": "monitoring"},
    "changedetection": {"name": "changedetection.io", "category": "monitoring"},
    # engineering and automation
    "github": {"name": "GitHub", "category": "engineering"},
    "linear": {"name": "Linear", "category": "engineering"},
    "docker": {"name": "Docker", "category": "engineering"},
    "postgresql": {"name": "PostgreSQL", "category": "engineering"},
    "n8n": {"name": "n8n", "category": "automation"},
    # knowledge and community
    "notion": {"name": "Notion", "category": "knowledge"},
    "wordpress": {"name": "WordPress", "category": "knowledge"},
    "rss": {"name": "RSS", "category": "knowledge"},
    "reddit": {"name": "Reddit", "category": "community"},
    "appsumo": {"name": "AppSumo", "category": "community"},
    # calendars and calls
    "google-calendar": {"name": "Google Calendar", "category": "calendar"},
    "google-meet": {"name": "Google Meet", "category": "calendar"},
    "zoom": {"name": "Zoom", "category": "calendar"},
    "tidycal": {"name": "TidyCal", "category": "calendar", "placeholder": True},
    # voice and identity
    "elevenlabs": {"name": "ElevenLabs", "category": "voice"},
    "gravatar": {"name": "Gravatar", "category": "identity"},
}
for _slug, _b in BRANDS.items():
    _b.setdefault("file", f"brands/{_slug}.png")
    _b.setdefault("placeholder", False)

CATEGORIES = {"model": "Models", "coding": "Coding agents", "helpdesk": "Helpdesks and inboxes", "chat": "Team chat",
              "monitoring": "Monitoring", "engineering": "Engineering", "automation": "Automation",
              "knowledge": "Knowledge", "community": "Community", "calendar": "Calendars and calls", "voice": "Voice",
              "identity": "Identity"}

# Other names the same brand goes by (connector types, provider ids), so callers can pass what they have.
ALIASES = {"claudecode": "claude-code", "claude_code": "claude-code", "kuma": "uptime-kuma", "uptime_kuma": "uptime-kuma",
           "inbox": "email", "imap": "email", "smtp": "email", "google_calendar": "google-calendar",
           "googlecalendar": "google-calendar", "google_meet": "google-meet", "changedetection.io": "changedetection",
           "postgres": "postgresql", "elevenlabs_voice": "elevenlabs", "voice": "elevenlabs", "monitoring": "uptime-kuma"}


def normalize(slug: str | None) -> str:
    s = (slug or "").strip().lower()
    return ALIASES.get(s, s.replace("_", "-").replace(" ", "-"))


def brand(slug: str | None) -> dict[str, Any] | None:
    """The registry entry for a slug (or one of its aliases), or None."""
    return BRANDS.get(normalize(slug))


def brand_tile(slug: str | None, size: int = 32, name: str | None = None) -> dict[str, Any]:
    """What the brand_tile macro draws: the tile's src (None for an unknown slug), a name for alt text, the letter for
    the neutral fallback, and the corner radius (about 23% of the size, like the tiles themselves)."""
    entry = brand(slug)
    label = (entry or {}).get("name") or name or (slug or "?").replace("-", " ").strip().title() or "?"
    return {"slug": normalize(slug), "name": label, "src": f"/static/{entry['file']}" if entry else None,
            "letter": label[:1].upper(), "size": int(size), "radius": max(4, round(int(size) * 0.23)),
            "placeholder": bool(entry and entry["placeholder"])}


def missing_files() -> list[str]:
    """Registered brands whose PNG is missing (the tests keep this empty)."""
    return [slug for slug, b in BRANDS.items() if not (STATIC / b["file"]).is_file()]
