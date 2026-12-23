"""The console's shared UI plumbing: what templates/_ui.html, base.html and settings_nav.html call.

Installed once from web/app.py (`ui.install(app, athena, templates, require=...)`). It
- puts `athena` on `app.state` so the shell can reach services from `request.app.state.athena`;
- registers Jinja globals: icon paths, brand tiles, avatars, the project switcher, the Settings nav;
- adds GET /project, which remembers the project picked in the switcher (a cookie) and goes back.

Slices add a Settings entry with one call from their own module, e.g.
    from .ui import SettingsLink, add_settings_link
    add_settings_link(SettingsLink("projects", "Products", "/settings/projects", icon="layers", order=15,
                                   section="products", desc="Each product's inboxes, channels, knowledge and people."))
The entry shows only when its route exists and the person's role is in `roles`. It is listed on the Settings home
(/settings, settings_home.html) under its `section` (SETTINGS_SECTIONS; add one with add_settings_section) with its
`desc`, and in the console's own Settings nav. Without a `section` it sits with its neighbour by `order`.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from . import brands

if TYPE_CHECKING:
    from ..identity import Principal
    from ..runtime import Athena

PROJECT_COOKIE = "athena_project"

# ----- icons ---------------------------------------------------------------------------------------------------------
# Inline stroke icons (24x24, 2px, lucide-style), mostly lifted from the design files. icon(name) draws nothing for a
# name that isn't here. Add new ones as plain SVG inner markup.

ICONS: dict[str, str] = {
    "check": '<path d="M20 6 9 17l-5-5"/>',
    "x": '<path d="M18 6 6 18M6 6l12 12"/>',
    "plus": '<path d="M12 5v14M5 12h14"/>',
    "minus": '<path d="M5 12h14"/>',
    "arrow-right": '<path d="M5 12h14M13 6l6 6-6 6"/>',
    "arrow-left": '<path d="M19 12H5M11 18l-6-6 6-6"/>',
    "chevron-left": '<path d="m15 18-6-6 6-6"/>',
    "chevron-right": '<path d="m9 18 6-6-6-6"/>',
    "chevron-down": '<path d="m6 9 6 6 6-6"/>',
    "chevron-up": '<path d="m18 15-6-6-6 6"/>',
    "key": '<circle cx="7.5" cy="15.5" r="5.5"/><path d="m21 2-9.6 9.6"/><path d="m15.5 7.5 3 3L22 7l-3-3"/>',
    "lock": '<rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/>',
    "unlock": '<rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 7.9-1"/>',
    "eye": '<path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/>',
    "eye-off": '<path d="M9.9 4.2A10 10 0 0 1 12 4c6.5 0 10 8 10 8a17 17 0 0 1-2.2 3.2"/><path d="M6.6 6.6A17 17 0 0 0 2 12s3.5 8 10 8a9.7 9.7 0 0 0 5.4-1.6"/><path d="M9.9 9.9a3 3 0 0 0 4.2 4.2"/><path d="M3 3l18 18"/>',
    "copy": '<rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15H4a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1h10a1 1 0 0 1 1 1v1"/>',
    "mail": '<rect x="2" y="4" width="20" height="16" rx="2"/><path d="m22 7-10 6L2 7"/>',
    "inbox": '<path d="M3 13h5l1.5 3h5L16 13h5"/><path d="M5.5 5h13L21 13v5a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-5z"/>',
    "send": '<path d="m22 2-7 20-4-9-9-4z"/><path d="M22 2 11 13"/>',
    "user": '<circle cx="12" cy="8" r="4"/><path d="M4 21a8 8 0 0 1 16 0"/>',
    "users": '<circle cx="9" cy="8" r="3.5"/><path d="M2.5 20a6.5 6.5 0 0 1 13 0"/><path d="M16 4.5a3.5 3.5 0 0 1 0 7M18 14.5a6.5 6.5 0 0 1 3.5 5.5"/>',
    "shield": '<path d="M12 3 4 6v6c0 5 3.5 8 8 9 4.5-1 8-4 8-9V6z"/>',
    "shield-check": '<path d="M12 3 4 6v6c0 5 3.5 8 8 9 4.5-1 8-4 8-9V6z"/><path d="m9 12 2 2 4-4"/>',
    "bell": '<path d="M6 8a6 6 0 0 1 12 0c0 7 3 9 3 9H3s3-2 3-9"/><path d="M10.3 21a1.94 1.94 0 0 0 3.4 0"/>',
    "calendar": '<rect x="3" y="4" width="18" height="18" rx="2"/><path d="M16 2v4M8 2v4M3 10h18"/>',
    "clock": '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    "history": '<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/><path d="M12 7v5l3 2"/>',
    "plug": '<path d="M9 2v6M15 2v6M6 8h12v3a6 6 0 0 1-12 0zM12 17v5"/>',
    "link": '<path d="M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-1.7 1.7"/><path d="M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l1.7-1.7"/>',
    "external-link": '<path d="M15 3h6v6M10 14 21 3M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/>',
    "server": '<rect x="3" y="4" width="18" height="7" rx="2"/><rect x="3" y="13" width="18" height="7" rx="2"/><path d="M7 7.5h.01M7 16.5h.01"/>',
    "database": '<ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M3 5v14c0 1.7 4 3 9 3s9-1.3 9-3V5"/><path d="M3 12c0 1.7 4 3 9 3s9-1.3 9-3"/>',
    "settings": '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/>',
    "sparkles": '<path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9z"/><path d="M19 3v4M17 5h4"/>',
    "wand": '<path d="M3 21 14 10"/><path d="m14 10 3-3 3 3-3 3z"/><path d="M6 3v4M4 5h4M19 15v4M17 17h4"/>',
    "book": '<path d="M4 4.5A1.5 1.5 0 0 1 5.5 3H20v15H5.5A1.5 1.5 0 0 0 4 19.5z"/><path d="M4 19.5A1.5 1.5 0 0 0 5.5 21H20"/>',
    "file-text": '<path d="M15 3H5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V9z"/><path d="M15 3v6h6M8 13h8M8 17h5"/>',
    "search": '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/>',
    "filter": '<path d="M22 3H2l8 9.5V19l4 2v-8.5z"/>',
    "refresh": '<path d="M21 12a9 9 0 1 1-2.6-6.4L21 8"/><path d="M21 3v5h-5"/>',
    "alert-triangle": '<path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/><path d="M12 9v4M12 17h.01"/>',
    "alert-circle": '<circle cx="12" cy="12" r="9"/><path d="M12 8v4M12 16h.01"/>',
    "info": '<circle cx="12" cy="12" r="9"/><path d="M12 16v-4M12 8h.01"/>',
    "help-circle": '<circle cx="12" cy="12" r="9"/><path d="M9.5 9a2.5 2.5 0 1 1 3.5 2.3c-.6.3-1 .9-1 1.6v.6M12 17h.01"/>',
    "check-circle": '<circle cx="12" cy="12" r="9"/><path d="m8.5 12 2.5 2.5 4.5-5"/>',
    "x-circle": '<circle cx="12" cy="12" r="9"/><path d="m15 9-6 6M9 9l6 6"/>',
    "circle": '<circle cx="12" cy="12" r="9"/>',
    "activity": '<path d="M22 12h-4l-3 9L9 3l-3 9H2"/>',
    "git-branch": '<path d="M6 3v12"/><circle cx="18" cy="6" r="3"/><circle cx="6" cy="18" r="3"/><path d="M18 9a9 9 0 0 1-9 9"/>',
    "message-square": '<path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/>',
    "message-circle": '<path d="M21 12a8 8 0 0 1-11.6 7.1L4 20l1-4.6A8 8 0 1 1 21 12z"/>',
    "hash": '<path d="M4 9h16M4 15h16M10 3 8 21M16 3l-2 18"/>',
    "phone": '<path d="M22 16.9v3a2 2 0 0 1-2.2 2 19.8 19.8 0 0 1-8.6-3.1 19.5 19.5 0 0 1-6-6A19.8 19.8 0 0 1 2.1 4.2 2 2 0 0 1 4.1 2h3a2 2 0 0 1 2 1.7c.1.9.4 1.8.7 2.7a2 2 0 0 1-.5 2.1L8 9.8a16 16 0 0 0 6 6l1.3-1.3a2 2 0 0 1 2.1-.4c.9.3 1.8.6 2.7.7a2 2 0 0 1 1.7 2z"/>',
    "smartphone": '<rect x="6" y="2" width="12" height="20" rx="2.5"/><path d="M11 18h2"/>',
    "headphones": '<path d="M3 14h3a2 2 0 0 1 2 2v3a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-7a9 9 0 0 1 18 0v7a2 2 0 0 1-2 2h-1a2 2 0 0 1-2-2v-3a2 2 0 0 1 2-2h3"/>',
    "globe": '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18"/>',
    "zap": '<path d="M13 2 3 14h9l-1 8 10-12h-9z"/>',
    "layers": '<path d="m12 2 10 5-10 5L2 7z"/><path d="m2 17 10 5 10-5"/><path d="m2 12 10 5 10-5"/>',
    "package": '<path d="M21 8 12 3 3 8v8l9 5 9-5z"/><path d="M3 8l9 5 9-5M12 13v8"/>',
    "archive": '<path d="M3 4h18v5H3z"/><path d="M5 9v11h14V9M10 13h4"/>',
    "folder": '<path d="M4 20h16a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.7-.9l-.8-1.2A2 2 0 0 0 7.9 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2z"/>',
    "upload": '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="m17 8-5-5-5 5M12 3v12"/>',
    "download": '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="m7 10 5 5 5-5M12 15V3"/>',
    "trash": '<path d="M3 6h18M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/>',
    "edit": '<path d="M12 20h9M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z"/>',
    "log-out": '<path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><path d="m16 17 5-5-5-5"/><path d="M21 12H9"/>',
    "log-in": '<path d="M15 3h4a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2h-4"/><path d="m10 17 5-5-5-5M15 12H3"/>',
    "sun": '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/>',
    "moon": '<path d="M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5z"/>',
    "briefcase": '<rect x="2" y="7" width="20" height="14" rx="2"/><path d="M16 21V5a2 2 0 0 0-2-2h-4a2 2 0 0 0-2 2v16"/>',
    "target": '<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="5"/><circle cx="12" cy="12" r="1"/>',
    "trophy": '<path d="M6 9H4.5a2.5 2.5 0 0 1 0-5H6M18 9h1.5a2.5 2.5 0 0 0 0-5H18M4 22h16M10 14.7V17c0 .6-.5 1-1 1.2C7.9 18.8 7 20.2 7 22M14 14.7V17c0 .6.5 1 1 1.2 1.1.6 2 2 2 3.8M18 2H6v7a6 6 0 0 0 12 0z"/>',
    "star": '<path d="m12 3 2.8 5.7 6.2.9-4.5 4.4 1 6.2L12 17.3 6.5 20.2l1-6.2L3 9.6l6.2-.9z"/>',
    "flame": '<path d="M12 2c1 4 5 5.5 5 11a5 5 0 0 1-10 0c0-2.5 1.2-4 2.5-5 .2 2 1.2 3 2.5 3-1-3 0-6 0-9z"/>',
    "lightbulb": '<path d="M9 18h6M10 22h4M12 2a7 7 0 0 0-4 12.7V17h8v-2.3A7 7 0 0 0 12 2z"/>',
    "eye-watch": '<path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/><path d="M12 2v2M4.5 4.5l1.4 1.4M19.5 4.5l-1.4 1.4"/>',
    "grid": '<rect x="3" y="3" width="7" height="9" rx="1.5"/><rect x="14" y="3" width="7" height="5" rx="1.5"/><rect x="14" y="12" width="7" height="9" rx="1.5"/><rect x="3" y="16" width="7" height="5" rx="1.5"/>',
    "home": '<path d="m3 10 9-7 9 7v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/><path d="M9 22V12h6v10"/>',
    "cpu": '<rect x="5" y="5" width="14" height="14" rx="3"/><rect x="9" y="9" width="6" height="6" rx="1"/><path d="M9 2v3M15 2v3M9 19v3M15 19v3M2 9h3M2 15h3M19 9h3M19 15h3"/>',
    "code": '<path d="m16 18 6-6-6-6M8 6l-6 6 6 6"/>',
    "terminal": '<path d="m4 17 6-6-6-6M12 19h8"/>',
    "menu": '<path d="M4 6h16M4 12h16M4 18h16"/>',
    "more-horizontal": '<path d="M5 12h.01M12 12h.01M19 12h.01"/>',
    "list": '<path d="M8 6h13M8 12h13M8 18h13M3 6h.01M3 12h.01M3 18h.01"/>',
    "tag": '<path d="M12.6 2.6A2 2 0 0 0 11.2 2H4a2 2 0 0 0-2 2v7.2a2 2 0 0 0 .6 1.4l8.7 8.7a2.4 2.4 0 0 0 3.4 0l6.6-6.6a2.4 2.4 0 0 0 0-3.4z"/><path d="M7.5 7.5h.01"/>',
    "play": '<path d="m6 3 14 9-14 9z"/>',
    "pause": '<path d="M6 4h4v16H6zM14 4h4v16h-4z"/>',
    "sliders": '<path d="M21 4h-7M10 4H3M21 12h-9M8 12H3M21 20h-5M12 20H3M14 2v4M8 10v4M16 18v4"/>',
    "qr-code": '<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><path d="M14 14h3v3h-3zM20 14v.01M14 20h.01M17 20h4v-3"/>',
}
ICONS["box"] = ICONS["package"]
ICONS["pencil"] = ICONS["edit"]
ICONS["chat"] = ICONS["message-circle"]
ICONS["brain"] = ICONS["cpu"]

# Avatar and project tile gradients, from the design's people list.
GRADIENTS = ("#8B6CFF, #5B43D6", "#F0A35E, #C2603A", "#5EC8F0, #2F7FD0", "#6AA8FF, #3A5FC9", "#E46FA5, #9C3567",
             "#C98A3A, #7E5214", "#6FB552, #3A6E26", "#4FD1B5, #1F8A74")


def gradient_for(key: str | None) -> str:
    digest = hashlib.sha256((key or "?").encode()).digest()
    return GRADIENTS[digest[0] % len(GRADIENTS)]


# ----- the steps of a person's own setup (agent onboarding) ----------------------------------------------------------
# Shown on the first-password page and by the agent onboarding flow. Keys match profile.ONBOARDING_STEPS.

AGENT_SETUP_STEPS = [
    {"key": "password", "title": "Your password", "sub": "Choose your own", "icon": "key"},
    {"key": "freescout", "title": "FreeScout", "sub": "Your own FreeScout account", "icon": "inbox"},  # when set up (round 5)
    {"key": "crisp", "title": "Crisp", "sub": "Your operator account", "icon": "message-circle"},  # with a Crisp connection
    {"key": "claude", "title": "Connect your AI", "sub": "Claude Code or Codex, your own plan", "icon": "sparkles"},
    {"key": "hours", "title": "Working hours", "sub": "Days, hours, places", "icon": "clock"},
    {"key": "slack", "title": "Slack", "sub": "Athena in your DMs", "icon": "hash"},
]


def _agent_setup_steps(athena: Any) -> list[dict[str, Any]]:
    """The first-password page's preview of a person's setup: only the steps this install offers (agent_setup.steps_for)."""
    from ..agent_setup import steps_for

    order = ("password", *steps_for(athena))
    return [x for x in AGENT_SETUP_STEPS if x["key"] in order]


# ----- Settings nav ----------------------------------------------------------------------------------------------------


@dataclass
class SettingsLink:
    key: str  # the `tab` a page sets to mark it current
    label: str
    href: str
    icon: str = "settings"
    order: int = 100
    group: str = "settings"  # settings | developers
    roles: tuple[str, ...] = ("admin", "lead", "viewer")  # the Admin pages: Leads too, and Viewers read them
    count: Callable[[Any], int | None] | None = None  # (athena) -> a number shown on the right, or None
    when: Callable[[Any], bool] | None = None  # (athena) -> show it? Default: the route exists.
    extra: dict[str, Any] = field(default_factory=dict)
    section: str = ""  # its group on the Settings home (SETTINGS_SECTIONS); "" = beside its neighbour by order
    desc: str = ""  # one line under the label on the Settings home


@dataclass
class SettingsSection:
    key: str
    title: str
    desc: str = ""
    order: int = 100
    fold: bool = False  # shown folded at the end of the Settings home (Developer tools)


SETTINGS_SECTIONS: dict[str, SettingsSection] = {}


def add_settings_section(section: SettingsSection) -> None:
    """Add (or replace, by key) a group on the Settings home."""
    SETTINGS_SECTIONS[section.key] = section


for _section in (
    SettingsSection("people", "People and access", "Who can sign in, and what each person may do.", order=10),
    SettingsSection("products", "Products and routines", "What Athena supports, and the work she does on her own.", order=20),
    SettingsSection("connections", "Connections and services", "Where Athena listens and answers, and the tools beside her.",
                    order=30),
    SettingsSection("system", "Running Athena", "Her health, background work, configuration and data.", order=40),
    SettingsSection("more", "More settings", order=90),
    SettingsSection("developers", "Developer tools", "References for people building on Athena.", order=100, fold=True),
):
    add_settings_section(_section)


def _people_count(athena: Any) -> int | None:
    return athena.accounts.count() if getattr(athena, "accounts", None) is not None else None


def _team_count(athena: Any) -> int | None:
    return len(athena.access.teams()) if getattr(athena, "access", None) is not None else None


SETTINGS_LINKS: dict[str, SettingsLink] = {}


def add_settings_link(link: SettingsLink) -> None:
    """Add (or replace, by key) an entry in the Settings nav."""
    SETTINGS_LINKS[link.key] = link


for _link in (
    SettingsLink("users", "People", "/settings/users", icon="users", order=10, count=_people_count, section="people",
                 desc="Accounts, roles, and the products each person works."),
    SettingsLink("teams", "Teams", "/settings/teams", icon="users", order=30, count=_team_count, section="people",
                 desc="Give many people the same products at once."),
    SettingsLink("access", "Access", "/settings/access", icon="shield", order=40, section="people",
                 desc="Who may have an account, password rules, how long a sign-in lasts."),
    SettingsLink("connectors", "Connectors", "/settings/connectors", icon="plug", order=50, section="connections",
                 desc="Every connector Athena reads from and answers through."),
    SettingsLink("services", "Services", "/settings/services", icon="package", order=60, section="connections",
                 desc="n8n, Uptime Kuma and the other companions next to Athena."),
    SettingsLink("background", "Background", "/settings/background", icon="moon", order=70, section="system",
                 desc="Who does Athena's work when nobody is watching."),
    SettingsLink("health", "Health", "/settings/health", icon="activity", order=80, section="system",
                 desc="Everything athena doctor checks, in one place."),
    SettingsLink("setup", "Rerun setup", "/setup", icon="refresh", order=999, roles=("admin", "lead"),  # always last
                 section="system", desc="Go through the Admin setup steps again."),
    SettingsLink("sign-ins", "Sign-ins", "/settings/sign-ins", icon="log-in", order=90, section="people",
                 desc="Every sign-in, sign-out and password change, newest first."),
    SettingsLink("api", "API reference", "/api/docs", icon="code", order=990, group="developers",
                 desc="Athena's HTTP API, with every endpoint."),
):
    add_settings_link(_link)


def route_exists(app: FastAPI, path: str) -> bool:
    return any(getattr(r, "path", None) == path for r in app.router.routes)


def settings_links(request: Request, me: Any, counts: bool = True) -> list[dict[str, Any]]:
    """The Settings nav entries this person may open, in order, each with its count (or None; always None when
    `counts` is false, as for the shell's own Settings link)."""
    athena = getattr(request.app.state, "athena", None)
    from ..permissions import opens_link

    out = []
    for link in sorted(SETTINGS_LINKS.values(), key=lambda x: (x.group != "settings", x.order, x.label)):
        if not opens_link(me, link.href, link.roles):  # Settings → Roles & permissions decides (permissions.opens)
            continue
        shown = link.when(athena) if link.when else route_exists(request.app, link.href)
        if not shown:
            continue
        count = None
        if counts and link.count is not None and athena is not None:
            try:
                count = link.count(athena)
            except Exception:  # a count is a nicety; never break the page over one
                count = None
        out.append({"key": link.key, "label": link.label, "href": link.href, "icon": link.icon, "group": link.group,
                    "count": count, "section": section_of(link), "desc": link.desc, **link.extra})
    return out


def section_of(link: SettingsLink) -> str:
    """The Settings home group a link sits in: its own `section`, else that of the nearest link before it by order
    (same group), so a page added with only an order lands beside its neighbours. Developer tools stay together."""
    if link.group == "developers":
        return "developers"
    if link.section in SETTINGS_SECTIONS:
        return link.section
    before = [x for x in SETTINGS_LINKS.values() if x.group == link.group and x.section in SETTINGS_SECTIONS
              and x.key != link.key and x.order <= link.order]
    return max(before, key=lambda x: x.order).section if before else "more"


def settings_groups(links: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """settings_links() grouped for the Settings home: each section that has a link, in order, with its links."""
    groups = []
    for sec in sorted(SETTINGS_SECTIONS.values(), key=lambda x: (x.fold, x.order, x.title)):
        mine = [x for x in links if x["section"] == sec.key]
        if mine:
            groups.append({"key": sec.key, "title": sec.title, "desc": sec.desc, "fold": sec.fold, "links": mine})
    return groups


def settings_label(tab: str | None) -> str:
    link = SETTINGS_LINKS.get(tab or "")
    return link.label if link else ""


# ----- avatars ---------------------------------------------------------------------------------------------------------


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def avatar_info(athena: Any, user: Any, size: int = 36, photo: bool = True) -> dict[str, Any]:
    """What the avatar macro draws for a person (a Principal, a users row, or a user_row dict): a photo URL when they
    have one (profile.avatar_url), else initials on a gradient picked from their id."""
    from ..profile import avatar_url, initials

    name = _get(user, "name") or _get(user, "email") or _get(user, "id") or ""
    key = _get(user, "id") or name
    url = None
    if photo and user is not None and _get(user, "id"):
        accounts = getattr(athena, "accounts", None)
        row = user
        if _get(user, "profile", None) is None and accounts is not None:
            row = accounts.get(_get(user, "id")) or user
        try:
            url = avatar_url(row, None, accounts.settings() if accounts is not None else None, size=max(64, int(size) * 2))
        except Exception:  # a photo is a nicety; initials always work
            url = None
    return {"url": url, "initials": initials(name), "gradient": gradient_for(key), "name": name, "size": int(size)}


# ----- the project switcher --------------------------------------------------------------------------------------------


def current_project_id(request: Request) -> str:
    """The project picked in the switcher ('' for all projects). Check it against shell_projects before trusting it."""
    picked = getattr(request.state, "project", None)  # the chat app's own switcher, handed to a framed page (embed.py)
    return picked if picked is not None else request.cookies.get(PROJECT_COOKIE, "")


def shell_projects(request: Request, me: Any) -> list[dict[str, Any]]:
    """The projects (products) this person may see, for the switcher: id, name, logo (product.settings.logo or None),
    letter and gradient for a letter tile, and whether it's the current one."""
    athena = getattr(request.app.state, "athena", None)
    if athena is None or me is None:
        return []
    from ..access import projects_for

    try:
        products = projects_for(athena.db, me, team_scope=getattr(athena, "access", None) is not None)
    except Exception:  # the switcher must never take a page down
        return []
    current = current_project_id(request)
    return [{"id": p.id, "slug": p.slug, "name": p.name or p.slug, "logo": (p.settings or {}).get("logo") or None,
             "letter": (p.name or p.slug or "?")[:1].upper(), "gradient": gradient_for(p.id), "current": p.id == current}
            for p in products]


def alone_line(request: Request, me: Any) -> dict[str, str] | None:
    """The console header's alone-mode pill: the products this person sees (or the one picked) that nobody is on shift
    for. None while features.off_hours is off, or when someone is on shift for every one of them."""
    athena = getattr(request.app.state, "athena", None)
    if athena is None or me is None or getattr(athena, "alone", None) is None or not athena.alone.enabled:
        return None
    try:
        from ..overview import coverage_rows

        picked = current_project_id(request)
        rows = coverage_rows(athena, me) or []
        if picked and any(r["product_id"] == picked for r in rows):
            rows = [r for r in rows if r["product_id"] == picked]
        alone = [r for r in rows if r["alone"]]
    except Exception:  # the header must never take a page down
        return None
    if not alone:
        return None
    text = alone[0]["label"] if len(alone) == 1 else f"Alone for {len(alone)} products"
    return {"label": text, "title": " · ".join(r["label"] for r in alone)}


# ----- install -------------------------------------------------------------------------------------------------------


_STATIC_SEEN: list[Any] = [0.0, ""]


def _static_version() -> str:
    """A short token that changes whenever a file in web/static changes (checked at most every 2 seconds)."""
    import time

    now = time.monotonic()
    if now - _STATIC_SEEN[0] > 2:
        stamp = max((f.stat().st_mtime_ns for f in (Path(__file__).parent / "static").rglob("*") if f.is_file()), default=0)
        _STATIC_SEEN[:] = [now, hashlib.sha256(str(stamp).encode()).hexdigest()[:10]]
    return str(_STATIC_SEEN[1])


def _can(who: Any, key: str) -> bool:
    from ..permissions import allows

    return bool(who) and allows(who, key)


def install(app: FastAPI, athena: Athena, templates: Jinja2Templates, *, require: Callable[..., Principal],
            page: Callable[..., Any] | None = None) -> None:
    app.state.athena = athena
    templates.env.globals.update(
        static_v=_static_version, icon_paths=ICONS, brand_tile_info=brands.brand_tile, brand_registry=brands.BRANDS,
        brand_categories=brands.CATEGORIES, gradient_for=gradient_for,
        avatar_info=lambda user, size=36, photo=True: avatar_info(athena, user, size, photo),
        shell_projects=shell_projects, alone_line=alone_line, settings_links=settings_links, settings_label=settings_label,
        settings_groups=settings_groups,
        route_exists=lambda request, path: route_exists(request.app, path), agent_setup_steps=lambda: _agent_setup_steps(athena),
        can=_can,  # {% if can(me, 'people') %}: Settings → Roles & permissions (permissions.allows)
    )

    @app.get("/settings", include_in_schema=False)
    async def settings_home(request: Request, p: Principal = Depends(require)) -> Any:
        """The Settings home: every section this person may open, in a few groups, each with one line on what it's for
        (settings_home.html). Without a page renderer (a bare app in tests), the first page instead."""
        links = settings_links(request, p)
        if not any(x["group"] == "settings" for x in links):
            raise HTTPException(403, "your role has no settings to change")
        if page is not None:
            return page(request, "settings_home.html", p, groups=settings_groups(links))
        first = next((x["href"] for x in links if x["key"] == "health"), None) or next(
            (x["href"] for x in links if x["group"] == "settings"), None)
        return RedirectResponse(first, status_code=303)

    @app.get("/project", include_in_schema=False)
    async def switch_project(request: Request, to: str = "", next: str = "/", p: Principal = Depends(require)) -> RedirectResponse:
        """The project switcher: remember the picked project (empty: all projects) and go back to the page."""
        from .auth import safe_next

        response = RedirectResponse(safe_next(next), status_code=303)
        if to and to in {x["id"] for x in shell_projects(request, p)}:
            response.set_cookie(PROJECT_COOKIE, to, max_age=365 * 86400, httponly=True, samesite="lax", path="/")
        else:
            response.delete_cookie(PROJECT_COOKIE, path="/")
        return response
