"""Settings → Connections: where Athena listens and where she asks (design: Connectors, ConnectSlack, ConnectInbox,
ConnectGitHub, ConnectCommunity, ConnectVoice).

- `/settings/connections` is the hub: every kind of connection, grouped (Team chat, Customers, Engineering, Monitoring,
  Community & web, Voice & automation, Models, MCP), with a brand tile and a status taken from the real connectors
  (connected · needs attention · not set up). Kinds other slices own (n8n, Uptime Kuma, Page watch, Health, the setup
  steps) link to their pages only when those routes exist.
- One page per kind, each with a real form that saves through the connector store (secrets encrypted, shown as
  ••••last4), "Test connection" through health.test_connector, and a folded "For developers" section:
  Slack (bot or webhook, an existing channel, per-project channels in product `settings.slack_channel` (C5), counts-only
  posts in shared channels, people matched by email), FreeScout (API module or freescout-mcp, mailboxes → projects),
  GitHub (app or token, repos per project, issue level per project, the webhook), Community (feeds, AppSumo listings,
  manual intake), Discord (connections_discord.py), Voice (ElevenLabs secrets, mid-call tools on/off, how callers are verified), and a generic page for
  Mattermost, Telegram, Chatwoot, Crisp, Email and monitoring webhooks.
- `/settings/connectors` (the raw list) stays, under "For developers" in the Settings nav.

Admins and Leads (the roles that manage connectors; Viewers look). Saving needs `features: {connector_store: true}`; without it
the pages say how to turn it on and show what athena.yaml configures.
"""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlparse

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from starlette.routing import Match

from .. import chat_voice, health, permissions
from ..accounts import AccountError
from ..connector_forms import CUSTOMER_TYPES, TEAM_TYPES, FormField
from ..connector_store import row as connector_row
from ..connectors.base import REGISTRY
from ..db import Event, Product
from ..identity import Principal, is_admin
from ..redact import forget_known
from ..secretbox import SecretBoxError
from . import chat_voice as chat_voice_web
from . import connections_discord
from .ui import SettingsLink, add_settings_link

if TYPE_CHECKING:
    from ..runtime import Athena

# Who opens Connections: those who see every product look (Viewers by default; auth.WebAuth.require refuses their
# changes), those who manage connections change them. A live view of Settings → Roles & permissions.
MANAGERS = permissions.RolesWith("connections", readers=True)
BASE = "/settings/connections"

add_settings_link(SettingsLink("connections", "Connections", BASE, icon="plug", order=45,  # the Admin pages' rule
                               section="connections", desc="The inboxes, chats and bots Athena works in, under your name."))
# The raw list stays for people who want every setting and secret name: under "For developers".
add_settings_link(SettingsLink("connectors", "Connectors (raw list)", "/settings/connectors", icon="code", order=910,
                               group="developers", desc="Every connector as configured, with its settings and secret names."))
# admins only, folded away under "Developer tools"

# ----- the catalog -------------------------------------------------------------------------------------------------

GROUPS = (("team", "Team chat"), ("customer", "Customers"), ("eng", "Engineering"), ("monitor", "Monitoring"),
          ("community", "Community & web"), ("voice", "Voice & automation"), ("models", "Models"), ("mcp", "MCP"))
GROUP_LABELS = dict(GROUPS)


@dataclass(frozen=True)
class Kind:
    key: str
    group: str
    name: str
    desc: str
    io: str
    brand: str | None = None  # a brand_tile slug from web/brands.py
    icon: str | None = None  # an icon for kinds that aren't a brand (MCP servers, forwarded posts)
    page: str | None = None  # this module's page
    links: tuple[str, ...] = ()  # pages other slices own: the first that exists wins
    badge: str = ""
    feature: str | None = None  # the features flag its connector type needs


CATALOG: tuple[Kind, ...] = (
    Kind("slack", "team", "Slack", "Your own Slack app from our manifest. A thread per case, Approve and Reject buttons, /athena.",
         "Approvals · alerts · @Athena", brand="slack", page=f"{BASE}/slack", badge="Bot mode", feature="slack_bot"),
    Kind("mattermost", "team", "Mattermost", "Your own bot account, slash command and interactive approval cards.",
         "Approvals · alerts · @Athena", brand="mattermost", page=f"{BASE}/mattermost", badge="Bot mode", feature="mattermost_bot"),
    Kind("telegram", "team", "Telegram", "Your bot from BotFather. Alerts and one-tap approvals in your team group.",
         "Approvals · alerts", brand="telegram", page=f"{BASE}/telegram"),
    Kind("discord", "team", "Discord", "A bot that reads the channels you choose, asks your team to approve, and replies in the "
         "thread. Or a webhook, for notices only.", "Messages in · approvals · replies", brand="discord", page=f"{BASE}/discord",
         badge="Bot or webhook"),
    Kind("freescout", "customer", "FreeScout", "Through the API module, or freescout-mcp when you can't use it. Thread replies "
         "after approval.", "Poll · webhook · reply", brand="freescout", page=f"{BASE}/freescout"),
    Kind("chatwoot", "customer", "Chatwoot", "Signed webhooks in. Replies go out on the conversation's own channel.",
         "Webhook · reply", brand="chatwoot", page=f"{BASE}/chatwoot"),
    Kind("crisp", "customer", "Crisp", "Signed webhooks plus a catch-up poll, so a missed message still becomes a case.",
         "Webhook · poll · reply", brand="crisp", page=f"{BASE}/crisp"),
    Kind("email", "customer", "Email", "Any IMAP and SMTP mailbox. Replies stay threaded with the original message.",
         "IMAP in · SMTP out", brand="email", page=f"{BASE}/email"),
    Kind("github", "eng", "GitHub", "Issues, PRs and releases. Follows a fix from open to merged, released, deployed and verified.",
         "Issues · releases", brand="github", page=f"{BASE}/github", badge="Recommended"),
    Kind("linear", "eng", "Linear", "No built-in connector yet. Add Linear's MCP server under Tools & MCP, at a level you choose.",
         "Through MCP", brand="linear", links=("/setup/tools",)),
    Kind("uptime-kuma", "monitor", "Uptime Kuma", "Bundled or your own. Twenty sites down after one deploy become one incident, "
         "not twenty tickets.", "Webhook in", brand="uptime-kuma", links=("/settings/services/kuma", "/settings/services", f"{BASE}/monitoring"),
         badge="Bundled"),
    Kind("alertmanager", "monitor", "Alertmanager", "Prometheus alerts, correlated with your other monitors by root cause.",
         "Webhook in", brand="prometheus", page=f"{BASE}/monitoring"),
    Kind("json-alert", "monitor", "Any JSON alert", "Grafana or any monitor that can post JSON to a webhook.", "Webhook in",
         brand="grafana", page=f"{BASE}/monitoring"),
    Kind("page-watch", "monitor", "Page watch", "Pricing, changelog, docs and status pages, diffed and classified. Only changes "
         "that matter reach a person.", "Built in", brand="changedetection", links=("/watched-pages",)),
    Kind("browser", "monitor", "Browser", "Athena opens public pages in a real browser, reads them and keeps screenshots with the "
         "case. Clicking and typing wait for a person.", "Pages in · screenshots", icon="globe",
         links=("/settings/services/browser",), badge="Bundled", feature="browser_tools"),
    Kind("wordpress", "community", "WordPress.org", "Your plugin's support forum. Public replies are drafted for a moderator to "
         "approve.", "Feed in · to-post queue", brand="wordpress", page=f"{BASE}/community"),
    Kind("reddit", "community", "Reddit", "Keyword searches for your product. Real defects are escalated, noise is ignored.",
         "Feed in", brand="reddit", page=f"{BASE}/community"),
    Kind("rss", "community", "RSS and Atom", "Advisories, GitHub Discussions and any other feed.", "Feed in", brand="rss",
         page=f"{BASE}/community"),
    Kind("appsumo", "community", "AppSumo", "Listing questions and reviews become cases. Answers wait in a to-post queue.",
         "Listing in · to-post queue", brand="appsumo", page=f"{BASE}/community", feature="marketplace"),
    Kind("elevenlabs", "voice", "ElevenLabs", "Natural voices in the chat: read aloud, dictation and voice mode. Post-call "
         "transcripts continue the case; mid-call tools answer from verified knowledge.", "Chat voice · transcripts · voice tools",
         brand="elevenlabs", page=f"{BASE}/voice"),
    Kind("n8n", "voice", "n8n", "Workflows post events in. Your refund or licence workflow becomes a tool, gated by level.",
         "Events in · tools out", brand="n8n", links=("/settings/services/n8n", "/settings/services"), badge="Bundled"),
    Kind("model", "models", "Your AI", "Each person connects their own Claude Code or Codex. The team's AI, if any, runs background work.",
         "Chats · drafts · triage", links=("/account/ai", "/settings/background")),
    Kind("mcp-servers", "mcp", "MCP servers", "Tools Athena can call, each at its own autonomy level.", "Tools out",
         icon="server", links=("/setup/tools",)),
    Kind("claude", "mcp", "Athena in your Claude", "Each person adds Athena's remote MCP to their own Claude, Claude Code, Codex "
         "or Cursor.", "Remote MCP", brand="claude", links=("/setup/tools/claude", "/setup/claude", "/account/connections")),
)
KINDS = {k.key: k for k in CATALOG}

# Connector types → the kinds they make "connected" (chat_webhook and feeds are decided per connector below).
TYPE_KINDS: dict[str, tuple[str, ...]] = {
    "slack": ("slack",), "mattermost": ("mattermost",), "telegram": ("telegram",), "discord": ("discord",),
    "freescout": ("freescout",), "freescout_mcp": ("freescout",), "chatwoot": ("chatwoot",), "crisp": ("crisp",), "email": ("email",),
    "github": ("github",), "monitoring": ("alertmanager", "json-alert"), "webwatch": ("page-watch",),
    "marketplace": ("appsumo",), "elevenlabs": ("elevenlabs",), "manual": ("community",),
}
PROVIDER_BRANDS = {"anthropic": "anthropic", "openai": "openai", "openrouter": "openrouter", "claude-code": "claude-code",
                   "codex": "codex"}

# ----- forms for the generic kind page -------------------------------------------------------------------------------

MONITORING_FIELDS = [FormField("token", "Bearer token", "secret", False,
                               "Senders put it in Authorization: Bearer <token>. Without one, anyone who finds the URL can post.")]


@dataclass(frozen=True)
class Generic:
    """A kind whose page is the connector_forms schema: one connector type, one form."""

    kind: str
    type: str
    default_name: str
    title: str
    lede: str
    fields: list[FormField]
    fixed: tuple[tuple[str, Any], ...] = ()  # settings the form doesn't ask for


GENERIC: dict[str, Generic] = {
    "mattermost": Generic("mattermost", "mattermost", "mattermost", "Connect your Mattermost bot",
                          "Athena posts as your own bot account, with approval cards and the /athena command.",
                          TEAM_TYPES["mattermost"][1]),
    "telegram": Generic("telegram", "telegram", "telegram", "Connect your Telegram bot",
                        "Alerts and one-tap approvals in your team group, from a bot you make with BotFather.",
                        TEAM_TYPES["telegram"][1]),
    "chatwoot": Generic("chatwoot", "chatwoot", "chatwoot", "Connect Chatwoot",
                        "Signed webhooks bring conversations in. Approved replies go out on the conversation's own channel.",
                        CUSTOMER_TYPES["chatwoot"][1]),
    "crisp": Generic("crisp", "crisp", "crisp", "Connect a Crisp website",
                     "Connect each Crisp website once. Agents then confirm which inboxes are theirs in their own setup.",
                     CUSTOMER_TYPES["crisp"][1]),
    "email": Generic("email", "email", "email", "Connect an email inbox",
                     "Any IMAP and SMTP mailbox. Replies stay threaded with the original message, and only after approval.",
                     CUSTOMER_TYPES["email"][1]),
    "monitoring": Generic("monitoring", "monitoring", "monitoring", "Connect monitoring alerts",
                          "Uptime Kuma, Alertmanager or any monitor that posts JSON. Many alerts after one deploy become one "
                          "incident, not many tickets.", MONITORING_FIELDS),
}

VOICE_TOOLS = (
    ("find_customer_case", "Finds the caller's case. The email they give must match it.", "caller verified", "ok"),
    ("get_case_status", "Status and the last update, in one speakable sentence.", "caller verified", "ok"),
    ("search_product_knowledge", "Verified, customer-facing knowledge only. Internal entries are never spoken.", "verified only", "ok"),
    ("get_known_incidents", "Open incidents, so a caller hears about an outage first.", "read-only", "muted"),
    ("create_support_case", "Opens a case from the call when the caller has none.", "writes to a case", "info"),
    ("append_case_note", "Adds what the caller said to their verified case.", "caller verified", "ok"),
    ("request_callback", "Records the preferred time on a case and alerts the team.", "alerts the team", "warn"),
    ("request_human_transfer", "Tells the team, on the case, that the caller wants a person.", "alerts the team", "warn"),
)
CALLER_CHECKS = ("status_only", "email")

SLACK_MANIFEST = """display_information:
  name: Athena
  description: The AI support engineer on your desk. Approvals, case threads, and answers.
  background_color: "#1f2937"
features:
  app_home:
    home_tab_enabled: false
    messages_tab_enabled: true
    messages_tab_read_only_enabled: false
  bot_user:
    display_name: Athena
    always_online: true
  slash_commands:
    - command: /athena
      url: {url}
      description: The inbox, approvals, a case, or today's briefing
      usage_hint: inbox | approvals | case <id> | briefing | monitor [name] | help
      should_escape: false
    - command: /monitor
      url: {url}
      description: Uptime Kuma - what's down and what's up
      usage_hint: "[name]"
      should_escape: false
oauth_config:
  redirect_urls:
    - {callback}
  scopes:
    bot:
      - chat:write
      - app_mentions:read
      - im:history
      - im:write
      - channels:history
      - channels:read
      - groups:history
      - groups:read
      - users:read
      - users:read.email
      - commands
    user:
      - search:read
      - channels:history
      - groups:history
      - im:history
      - mpim:history
      - channels:read
      - groups:read
      - im:read
      - mpim:read
      - users:read
      - chat:write
settings:
  event_subscriptions:
    request_url: {url}
    bot_events:
      - app_mention
      - message.im
  interactivity:
    is_enabled: true
    request_url: {url}
  org_deploy_enabled: false
  socket_mode_enabled: false
  token_rotation_enabled: false
"""

POLL_CHOICES = ((300, "Every 5 minutes"), (900, "Every 15 minutes"), (1800, "Every 30 minutes"), (3600, "Every hour"))
DONE = {"saved": "Saved.", "tested": "Tested. The result is below.", "projects": "Product settings saved.",
        "feed": "Feeds saved.", "listing": "Listings saved.", "tools": "Voice settings saved.",
        "chat_saved": "Voice for chat saved.", "chat_tested": "Tested. The result is below.",
        "chat_picked": "Saved. Athena started you on the account's first ready-made voice; choose another any time.",
        "chat_forgot": "The saved key is forgotten."}


def route_exists(app: FastAPI, path: str) -> bool:
    """A GET route answers this exact path (literal or with parameters)."""
    scope = {"type": "http", "path": path, "method": "GET"}
    for route in app.router.routes:
        try:
            if route.matches(scope)[0] == Match.FULL:
                return True
        except Exception:  # a mount or an odd route type: not ours to judge
            continue
    return False


def first_route(app: FastAPI, paths: tuple[str, ...]) -> str | None:
    return next((p for p in paths if route_exists(app, p)), None)


def install(app: FastAPI, athena: Athena, *, page: Callable[..., HTMLResponse], require: Callable[..., Principal],
            check_csrf: Callable[[Any, str], None]) -> None:
    if athena.accounts is None:
        return

    def manager(request: Request) -> Principal:
        p = require(request)
        if p.role not in MANAGERS:
            raise HTTPException(403, f"only {permissions.holders_words('connections')} manage connections")
        return p

    # ----- what is connected -----------------------------------------------------------------------------------------

    def public(path: str) -> str:
        return f"{athena.config.web.public_url.rstrip('/')}{path}"

    def status_of(r: dict[str, Any]) -> tuple[str, str, str]:
        """(state, words, why) for one connector: ok · warn · bad · off."""
        test, poll = r.get("test") or {}, r.get("poll") or {}
        if not r["enabled"]:
            return "off", "Turned off", "Turned off: it doesn't poll, post or receive."
        if r.get("gated"):
            return "warn", "Waiting for a switch", f"Off until features.{r['gated']} is turned on in athena.yaml."
        if not r["running"]:
            return "bad", "Not running", "Saved, but it didn't start. Check its settings and test it."
        if test.get("ok") is False:
            return "bad", "Test failed", str(test.get("summary") or "")
        if poll and poll.get("ok") is False:
            return "bad", "Last check failed", str(poll.get("error") or "")
        return "ok", "Connected", str(test.get("summary") or "")

    def inventory() -> list[dict[str, Any]]:
        out = [connector_row(yaml=c, live=athena.connectors.get(c.name or c.type)) for c in athena.config.connectors]
        if athena.connector_store is not None:
            out += [connector_row(c, live=athena.connectors.get(c.record.name)) for c in athena.connector_store.all()]
        for r in out:
            cls = REGISTRY.get(r["type"])
            flag = getattr(cls, "feature", None)
            r["gated"] = athena.connectors.gated.get(r["name"]) or (flag if flag and not athena.config.feature(flag) else None)
            r["test"] = athena.db.kv_get("connector_test", r["name"])
            r["poll"] = athena.db.kv_get("connector_poll", r["name"])
            r["state"], r["words"], r["why"] = status_of(r)
            r["kinds"] = kinds_of(r)
            r["webhook_url"] = public(f"/webhooks/{r['name']}")
        return out

    def kinds_of(r: dict[str, Any]) -> tuple[str, ...]:
        if r["type"] == "chat_webhook":
            return ("discord",) if r["settings"].get("style") == "discord" else ("slack",)
        if r["type"] == "feeds":
            urls = [str(f.get("url") if isinstance(f, dict) else f) for f in r["settings"].get("feeds") or []]
            kinds = {"wordpress" if "wordpress.org" in u else "reddit" if "reddit.com" in u else "rss" for u in urls}
            return tuple(sorted(kinds)) or ("rss",)
        return TYPE_KINDS.get(r["type"], ())

    def services_row(name: str) -> dict[str, Any] | None:
        services = getattr(athena, "services", None)
        try:
            return services.row(name) if services is not None else None
        except Exception:
            return None

    def kind_card(request: Request, kind: Kind, mine: list[dict[str, Any]]) -> dict[str, Any]:
        href = kind.page or first_route(request.app, kind.links)
        state, words, sub = "none", "Not set up", ""
        brand = kind.brand
        if mine:
            states = {c["state"] for c in mine}
            state = "bad" if "bad" in states else "warn" if "warn" in states else "ok" if "ok" in states else "off"
            words = {"bad": "Needs attention", "warn": "Needs attention", "ok": "Connected", "off": "Turned off"}[state]
            sub = ", ".join(c["name"] for c in mine)
        elif kind.key in ("uptime-kuma", "n8n", "browser"):
            svc = services_row(kind.key.replace("-", "_"))
            if svc and svc["connected"]:
                state, words, sub = "ok", "Connected", "Bundled" if svc["mode"] == "bundled" else "Your own"
        elif kind.key == "page-watch" and athena.config.feature("watched_pages"):
            state, words, sub = "ok", "Built in", "Watched pages are on"
        elif kind.key == "model":
            brand = PROVIDER_BRANDS.get(athena.config.model.provider, "anthropic")
            reason = athena.brain.provider.unavailable_reason
            state, words = ("ok", "Connected") if reason is None else ("bad", "Needs attention")
            sub = athena.brain.describe() if reason is None else str(reason)
            if href is None and route_exists(request.app, "/setup"):
                href = "/setup?step=model"
        elif kind.key == "mcp-servers":
            servers = athena.config.mcp_servers
            live = {conn.cfg.name for conn in athena.mcp.connections}
            if servers:
                missing = [s.name for s in servers if s.name not in live]
                state, words = ("bad", "Needs attention") if missing else ("ok", "Connected")
                sub = f"{len(servers)} server{'s' if len(servers) != 1 else ''}" + (f", {', '.join(missing)} not reachable" if missing else "")
        elif kind.key == "claude" and athena.config.feature("remote_mcp"):
            state, words, sub = "ok", "On", "Remote MCP at /mcp"
        if kind.key == "elevenlabs" and chat_voice.settings(athena).key:  # round 6: the chat app's voice
            sub = ", ".join(x for x in (sub, "Voice for chat") if x)
            if state == "none":
                state, words = "ok", "Connected"
        return {"key": kind.key, "name": kind.name, "group": kind.group, "group_label": GROUP_LABELS[kind.group],
                "desc": kind.desc, "io": kind.io, "brand": brand, "icon": kind.icon, "href": href, "badge": kind.badge,
                "state": state, "words": words, "sub": sub, "feature_off": bool(kind.feature and not athena.config.feature(kind.feature))}

    def hub_ctx(request: Request, group: str, q: str, p: Principal) -> dict[str, Any]:
        rows = inventory()
        cards = [kind_card(request, k, [r for r in rows if k.key in r["kinds"]]) for k in CATALOG]
        other = [r for r in rows if not r["kinds"]]
        shown = [c for c in cards if (group in ("", "all") or c["group"] == group)
                 and (not q or q.lower() in f"{c['name']} {c['desc']} {c['group_label']}".lower())]
        team = [c.name for c in athena.connectors.with_capability("notify")]
        customer = [c.name for c in athena.connectors.with_capability("deliver")]
        return {"cards": shown, "groups": GROUPS, "group": group if group in GROUP_LABELS else "all", "q": q,
                "team_ready": team, "customer_ready": customer, "other": other, "total": len(CATALOG),
                "store_on": athena.connector_store is not None, "key_source": athena.secret_box.source,
                "health_href": first_route(request.app, ("/settings/health",)),
                "raw_href": first_route(request.app, ("/settings/connectors",)) if p.role in MANAGERS else None}

    # ----- one kind: its connectors, the one this page edits ------------------------------------------------------

    def of_types(types: tuple[str, ...], rows: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        return [r for r in (rows if rows is not None else inventory()) if r["type"] in types]

    def editable(rows: list[dict[str, Any]], default: str) -> tuple[dict[str, Any] | None, str, bool]:
        """(the row this page edits or None, its name, read_only). A database connector wins; an athena.yaml one is shown
        read-only; else a new one named `default` (or default-2… if that name is taken)."""
        db = next((r for r in rows if not r["read_only"]), None)
        if db is not None:
            return db, db["name"], False
        # An athena.yaml connector that's switched on is managed there (or in Settings → Configuration). A switched-off
        # one, such as the example config's placeholders, doesn't stop anyone setting this up here.
        yaml = next((r for r in rows if r["read_only"] and r.get("enabled", True)), None)
        if yaml is not None:
            return yaml, yaml["name"], True
        taken = {r["name"] for r in inventory()} | (athena.connector_store.yaml_names if athena.connector_store else set())
        name, n = default, 1
        while name in taken:
            n += 1
            name = f"{default}-{n}"
        return None, name, False

    def stored(name: str) -> dict[str, Any]:
        """A database connector's plain settings and decrypted secrets, for Athena's own use (never shown in full)."""
        got = athena.connector_store.get(name) if athena.connector_store else None
        return {**(got.record.settings or {}), **got.secrets} if got else {}

    async def save(type_: str, name: str, settings: dict[str, Any], by: str, *, remove: list[str] | None = None,
                   **fields: Any) -> str | None:
        """Create or update a database connector and swap it in. Returns a problem to show, or None."""
        store = athena.connector_store
        if store is None:
            return "Saving here needs the connector store: turn on features: {connector_store: true} in athena.yaml."
        if name in store.yaml_names:
            return f"'{name}' is managed in athena.yaml; change it there."
        admin = is_admin(athena.identity, by)  # what starts a program is an Admin's to set
        try:
            if store.get(name) is not None:
                store.update(name, by=by, settings=settings, remove=remove, admin=admin, **fields)
            else:
                store.create(type=type_, name=name, settings=settings, by=by, admin=admin, **fields)
        except (AccountError, SecretBoxError) as e:
            return str(e)
        try:
            await athena.reload_connector(name)
        except Exception as e:  # a bad setting shows on the page, not as a 500
            return f"Saved, but it didn't start: {forget_known(f'{type(e).__name__}: {e}')[:300]}"
        return None

    async def test(name: str, send: bool = False) -> None:
        if athena.connectors.get(name) is not None:
            await health.test_connector(athena, name, send=send)

    async def form_of(request: Request, p: Principal) -> dict[str, Any]:
        """The posted form after the CSRF check: one value per key, lists for keys posted more than once."""
        raw = await request.form()
        data: dict[str, Any] = {}
        for k in raw:
            values = [v for v in raw.getlist(k) if isinstance(v, str)]
            data[k] = values if len(values) > 1 else (values[0] if values else "")
        check_csrf(p, str(data.pop("token", "")))
        return data

    def back(path: str, *, done: str | None = None, error: str | None = None, anchor: str = "") -> RedirectResponse:
        query = f"error={quote(error)}" if error else (f"done={done}" if done else "")
        joined = f"{path}{'&' if '?' in path else '?'}{query}" if query else path
        return RedirectResponse(f"{joined}{anchor}", status_code=303)

    def parse(fields: list[FormField], data: dict[str, Any], *, creating: bool) -> dict[str, Any]:
        """Settings from a form. A secret left empty keeps the stored one; required fields are checked on create."""
        out: dict[str, Any] = {}
        for f in fields:
            raw = str(data.get(f.key, "") or "").strip()
            if not raw:
                if f.required and (creating or f.kind != "secret"):
                    raise ValueError(f"{f.label} is required")
                continue
            if f.kind == "number":
                if not raw.lstrip("-").isdigit():
                    raise ValueError(f"{f.label} is a number")
                out[f.key] = int(raw)
            elif f.kind in ("list", "words"):  # words (tag_prefixes) stay text, even "2024_"
                items = [x.strip() for x in raw.replace("\n", ",").split(",") if x.strip()]
                out[f.key] = items if f.kind == "words" else [int(x) if x.lstrip("-").isdigit() else x for x in items]
            else:
                out[f.key] = raw
        return out

    def products() -> list[Product]:
        return athena.products.all()

    def set_product(product_id: str, by: str, **changes: Any) -> None:
        """Merge (or, with None, drop) keys in a product's settings, and audit it."""
        with athena.db.session() as s:
            row = s.get(Product, product_id)
            if row is None:
                raise HTTPException(404, "no such product")
            merged = dict(row.settings or {})
            for k, v in changes.items():
                if v in (None, ""):
                    merged.pop(k, None)
                else:
                    merged[k] = v
            row.settings = merged
        athena.db.audit(athena.config.organization_id, by, "connections.project_settings", product_id=product_id,
                        changed=sorted(changes))

    def kind_page(request: Request, p: Principal, template: str, kind: str, **ctx: Any) -> HTMLResponse:
        done = request.query_params.get("done", "")
        return page(request, template, p, kind=KINDS.get(kind), done=DONE.get(done, ""), store_on=athena.connector_store is not None,
                    hub=BASE, public_url=athena.config.web.public_url.rstrip("/"), **ctx)

    # ----- the hub ---------------------------------------------------------------------------------------------------

    @app.get(BASE, response_class=HTMLResponse, include_in_schema=False)
    async def connections_hub(request: Request, group: str = "all", q: str = "", p: Principal = Depends(manager)) -> HTMLResponse:
        return page(request, "connections.html", p, **hub_ctx(request, group, q.strip()[:80], p))

    @app.post(f"{BASE}/test", include_in_schema=False)
    async def connections_test(request: Request, p: Principal = Depends(manager)) -> Response:
        """Test connection for one or more connectors (form `name`, repeatable), then back to the page that asked."""
        data = await form_of(request, p)
        names = data.get("name") or []
        names = [names] if isinstance(names, str) else names
        to = str(data.get("back") or BASE)
        if not to.startswith(BASE):
            to = BASE
        for name in names:
            if athena.connectors.get(name) is None:
                continue
            await test(name, send=data.get("send") == "1")
        return back(to, done="tested", anchor="#test")

    # ----- Slack -------------------------------------------------------------------------------------------------------

    async def slack_channels(name: str) -> tuple[list[dict[str, Any]], str | None]:
        """Existing channels to pick from, when the bot runs and may list them (channels:read)."""
        conn = athena.connectors.get(name)
        if conn is None or conn.type != "slack":
            return [], None
        try:
            data = await asyncio.wait_for(conn.read("conversations.list", types="public_channel", exclude_archived="true",
                                                    limit=200), timeout=8)
        except Exception as e:
            return [], forget_known(str(e))[:200] or type(e).__name__
        chans = [{"id": c.get("id"), "name": c.get("name") or c.get("id"), "member": bool(c.get("is_member"))}
                 for c in data.get("channels") or [] if c.get("id")]
        return sorted(chans, key=lambda c: c["name"]), None

    @app.get(f"{BASE}/slack", response_class=HTMLResponse, include_in_schema=False)
    async def slack_page(request: Request, mode: str = "", p: Principal = Depends(manager)) -> HTMLResponse:
        rows = inventory()
        bots = of_types(("slack",), rows)
        hooks = [r for r in of_types(("chat_webhook",), rows) if r["settings"].get("style") != "discord"]
        mode = mode if mode in ("bot", "webhook") else ("webhook" if hooks and not bots else "bot")
        current, name, read_only = editable(bots if mode == "bot" else hooks, "slack" if mode == "bot" else "slack-notices")
        channels, channel_error = await slack_channels(name) if mode == "bot" and current else ([], None)
        users = [u for u in athena.accounts.list(include_disabled=False)]
        live = athena.connectors.get(name)
        return kind_page(request, p, "connections_slack.html", "slack", mode=mode, conn=current, cname=name,
                         read_only=read_only, channels=channels, channel_error=channel_error, users=users,
                         live=live is not None and live.type == "slack", products=products(),
                         manifest=SLACK_MANIFEST.format(url=public(f"/webhooks/{name}"), callback=public("/oauth/slack/callback")), feature_on=athena.config.feature("slack_bot"),
                         routing_on=athena.config.feature("chat_routing"))

    @app.post(f"{BASE}/slack", include_in_schema=False)
    async def slack_save(request: Request, p: Principal = Depends(manager)) -> Response:
        data = await form_of(request, p)
        mode = "webhook" if data.get("mode") == "webhook" else "bot"
        rows = inventory()
        if mode == "bot":
            current, name, read_only = editable(of_types(("slack",), rows), "slack")
            fields = [*TEAM_TYPES["slack"][1], FormField("alert_channel", "Alerts channel")]
            try:
                settings = parse(fields, data, creating=current is None)
            except ValueError as e:
                return back(f"{BASE}/slack", error=str(e))
            settings["shared_counts"] = data.get("shared_counts") == "on"
            remove = ["alert_channel"] if not settings.get("alert_channel") and current else None
            problem = await save("slack", name, settings, p.id, remove=remove)
        else:
            hooks = [r for r in of_types(("chat_webhook",), rows) if r["settings"].get("style") != "discord"]
            current, name, read_only = editable(hooks, "slack-notices")
            url = str(data.get("url") or "").strip()
            if url and not url.startswith("https://"):
                return back(f"{BASE}/slack?mode=webhook", error="The webhook URL starts with https://")
            if not url and current is None:
                return back(f"{BASE}/slack?mode=webhook", error="Paste the incoming webhook URL from Slack.")
            problem = await save("chat_webhook", name, {"style": "slack", **({"url": url} if url else {})}, p.id)
        if problem:
            return back(f"{BASE}/slack" + ("?mode=webhook" if mode == "webhook" else ""), error=problem)
        if mode == "bot":
            await test(name)
        return back(f"{BASE}/slack" + ("?mode=webhook" if mode == "webhook" else ""), done="saved")

    @app.post(f"{BASE}/slack/people", include_in_schema=False)
    async def slack_people(request: Request, p: Principal = Depends(manager)) -> Response:
        """Match everyone without a Slack id by their sign-in email (users.lookupByEmail)."""
        await form_of(request, p)
        current, name, _ = editable(of_types(("slack",)), "slack")
        conn = athena.connectors.get(name)
        if conn is None or conn.type != "slack":
            return back(f"{BASE}/slack", error="Connect the Slack bot first; matching asks Slack for each email.")
        matched, missing = 0, 0
        for u in athena.accounts.list(include_disabled=False):
            if u.slack_user_id or not u.email:
                continue
            try:
                found = await asyncio.wait_for(conn.read("users.lookupByEmail", email=u.email), timeout=8)
                athena.accounts.update(u.id, by=p.id, slack_user_id=str(found["user"]["id"]))
                matched += 1
            except Exception:  # not in this workspace, or the id is already someone else's
                missing += 1
        athena.db.audit(athena.config.organization_id, p.id, "connections.slack_matched", matched=matched, missing=missing)
        return back(f"{BASE}/slack", done="saved", anchor="#people")

    @app.post(f"{BASE}/slack/projects", include_in_schema=False)
    async def slack_projects(request: Request, p: Principal = Depends(manager)) -> Response:
        """Each project's own channel (product settings.slack_channel, C5). Empty: the shared team channel."""
        data = await form_of(request, p)
        for product in products():
            key = f"channel_{product.id}"
            if key not in data:
                continue
            value = str(data[key] or "").strip()
            if value != str((product.settings or {}).get("slack_channel") or ""):
                set_product(product.id, p.id, slack_channel=value or None)
        return back(f"{BASE}/slack", done="projects", anchor="#projects")

    # ----- FreeScout --------------------------------------------------------------------------------------------------

    @app.get(f"{BASE}/freescout", response_class=HTMLResponse, include_in_schema=False)
    async def freescout_page(request: Request, mode: str = "", p: Principal = Depends(manager)) -> HTMLResponse:
        return freescout_view(request, p, mode)

    def freescout_view(request: Request, p: Principal, mode: str = "", revealed: dict[str, str] | None = None) -> HTMLResponse:
        rows = inventory()
        api, mcp = of_types(("freescout",), rows), of_types(("freescout_mcp",), rows)
        mode = mode if mode in ("api", "mcp") else ("mcp" if mcp and not api else "api")
        current, name, read_only = editable(api if mode == "api" else mcp, "freescout" if mode == "api" else "freescout-mcp")
        found = athena.db.kv_get("connections", f"freescout:{name}") or {}
        test_details = ((current or {}).get("test") or {}).get("details") or {}
        mailboxes = found.get("mailboxes") or test_details.get("mailboxes") or {}
        teams = athena.access.teams() if athena.access is not None else []
        live = athena.connectors.get(name) if mode == "mcp" else None
        from ..freescout_people import team_view  # round 5: People's own FreeScout access (the team's freescout-mcp)

        return kind_page(request, p, "connections_freescout.html", "freescout", mode=mode, conn=current, cname=name,
                         read_only=read_only, mailboxes=mailboxes, fs_users=found.get("users") or [], teams=teams,
                         products=products(), revealed=revealed, people_access=team_view(athena),
                         people_done=request.query_params.get("done", ""),
                         delivery_mode=live.delivery_mode() if live is not None and hasattr(live, "delivery_mode") else "",
                         boxes=mailbox_rows(name, (current or {}).get("settings") or {}, mailboxes) if mode == "api" else None)

    def mailbox_rows(name: str, settings: dict[str, Any], mailboxes: dict[str, Any]) -> dict[str, Any]:
        """Round 6: each mailbox FreeScout lists, with its project, whether it's brought in, and the cases it brought."""
        from ..connectors.freescout import included_mailboxes
        from ..freescout_mailboxes import counts, product_for, product_refs

        wanted = included_mailboxes(settings)
        per, waiting = counts(athena, name)
        refs = product_refs(products())
        mapping = settings.get("mailbox_products") or {}
        rows = []
        for mid, label in sorted(mailboxes.items(), key=lambda kv: (str(kv[1] or "").lower(), str(kv[0]))):
            project = product_for(mapping.get(str(mid)), refs)
            rows.append({"id": str(mid), "name": label or f"Mailbox {mid}", "project": project.slug if project else "",
                         "project_name": (project.name or project.slug) if project else "",
                         "in": wanted is None or str(mid) in wanted, "cases": per.get(str(mid), 0)})
        others = sum(n for mid, n in per.items() if str(mid) not in {str(k) for k in mailboxes})
        how = ("one mailbox (mailbox_id)" if str(settings.get("mailbox_id") or "").strip() else
               "ticked" if isinstance(settings.get("bring_in"), list | tuple) else
               "mapped" if wanted is not None else "all")
        return {"rows": rows, "waiting": waiting, "others": others, "how": how,
                "pulled": sum(1 for r in rows if r["in"]), "total": len(rows)}

    async def freescout_discover(name: str) -> None:
        """After a test: the mailboxes and users this API key sees, for the pickers (kept in kv, no secrets)."""
        conn = athena.connectors.get(name)
        if conn is None or conn.type != "freescout":
            return
        out: dict[str, Any] = dict(athena.db.kv_get("connections", f"freescout:{name}") or {})
        try:
            out["mailboxes"] = await conn.mailbox_names(fresh=True)  # every page of /api/mailboxes (round 6)
            out["mailboxes_at"] = time.time()
            r = await conn.http.get(f"{conn.base}/api/users", headers=conn.headers, timeout=10)
            r.raise_for_status()
            out["users"] = [{"id": u["id"], "name": " ".join(filter(None, [u.get("firstName"), u.get("lastName")])) or u.get("email")}
                            for u in (r.json().get("_embedded") or {}).get("users", [])]
        except Exception:  # what we got so far is still useful; the test says what failed
            pass
        if out:
            athena.db.kv_set("connections", f"freescout:{name}", out)

    def bad_assignees(settings: dict[str, Any]) -> str | None:
        from ..connectors.freescout import included_assignees

        try:
            included_assignees(settings)
        except ValueError as e:
            return str(e)
        return None

    @app.post(f"{BASE}/freescout", include_in_schema=False)
    async def freescout_save(request: Request, p: Principal = Depends(manager)) -> Response:
        data = await form_of(request, p)
        mode = "mcp" if data.get("mode") == "mcp" else "api"
        here = f"{BASE}/freescout" + ("?mode=mcp" if mode == "mcp" else "")
        rows = inventory()
        fields: dict[str, Any] = {}
        if mode == "api":
            current, name, _ = editable(of_types(("freescout",), rows), "freescout")
            schema = [f for f in CUSTOMER_TYPES["freescout"][1] if f.key != "webhook_secret"]
            if current is None:  # the first save only needs the address and the key; the rest is picked after the test
                schema = [FormField(f.key, f.label, f.kind, f.key in ("url", "api_key"), f.help) for f in schema]
            try:
                settings = parse(schema, data, creating=current is None)
            except ValueError as e:
                return back(here, error=str(e))
            before = dict(((current or {}).get("settings") or {}).get("mailbox_products") or {})
            remove = ["mailbox_id"] if current is not None and "mailbox_id" in data and not settings.get("mailbox_id") else None
            if current is not None:
                boxes = {k[len("mailbox_product_"):]: str(v).strip() for k, v in data.items() if k.startswith("mailbox_product_")}
                if boxes:
                    settings["mailbox_products"] = {k: v for k, v in boxes.items() if v}
                if data.get("mailbox_table") == "1":  # round 6: which mailboxes to bring in, ticked per mailbox
                    ticked = data.get("bring_in") or []
                    ticked = {str(x) for x in ([ticked] if isinstance(ticked, str) else ticked) if str(x).strip()}
                    # Picking a project for a mailbox that had none brings it in too.
                    ticked |= {k for k, v in boxes.items() if v and not before.get(k)}
                    settings["bring_in"] = sorted(ticked, key=lambda x: (not x.isdigit(), int(x) if x.isdigit() else 0, x))
                    remove = ["mailbox_id"]  # the one-mailbox setting gives way to the list
                    settings.pop("mailbox_id", None)
            # Sending (plan 037): only known values; an emptied mailbox list means any mailbox again.
            for key, allowed in (("sending", ("on", "off")), ("unmapped_sender", ("fallback", "refuse"))):
                if key in settings and str(settings[key]).lower() not in allowed:
                    return back(here, error=f"{key} is {' or '.join(allowed)}")
                if key in settings:
                    settings[key] = str(settings[key]).lower()
            for key in ("send_mailboxes", "assignees", "tag_prefixes"):  # an emptied list means "any" again
                if current is not None and key in data and not settings.get(key):
                    remove = [*(remove or []), key]
            if (wrong := bad_assignees(settings)) is not None:
                return back(here, error=wrong)
            # Issue 178: what a reply may do to its ticket. Only known values.
            if "status_after_reply" in settings:
                settings["status_after_reply"] = str(settings["status_after_reply"]).lower()
                if settings["status_after_reply"] not in ("active", "pending"):
                    return back(here, error="status_after_reply is active or pending")
            if "allow_close_on_send" in settings:
                if str(settings["allow_close_on_send"]).lower() not in ("on", "off"):
                    return back(here, error="allow_close_on_send is on or off")
                settings["allow_close_on_send"] = str(settings["allow_close_on_send"]).lower() == "on"
            if "allow_tags_on_send" in settings:
                if str(settings["allow_tags_on_send"]).lower() not in ("on", "off"):
                    return back(here, error="allow_tags_on_send is on or off")
                settings["allow_tags_on_send"] = str(settings["allow_tags_on_send"]).lower() == "on"
            owner = str(data.get("belongs") or "")
            if owner in ("me", "team") or owner.startswith("team:"):
                fields = {"owner_user_id": p.id if owner == "me" else None,
                          "shared_with_team_id": owner[5:] if owner.startswith("team:") else None}
            problem = await save("freescout", name, settings, p.id, remove=remove, **fields)
            if not problem and "mailbox_products" in settings:
                from ..freescout_mailboxes import retag  # cases of a newly mapped mailbox join its project

                retag(athena, name, before, settings["mailbox_products"], by=p.id)
        else:
            current, name, _ = editable(of_types(("freescout_mcp",), rows), "freescout-mcp")
            url = str(data.get("url") or "").strip()
            if url and urlparse(url).scheme not in ("http", "https"):
                return back(here, error="The freescout-mcp address starts with http:// or https://")
            if not url and current is None:
                return back(here, error="Give the freescout-mcp server's address.")
            settings = {k: v for k, v in {"url": url}.items() if v}
            if str(data.get("mailbox_id") or "").strip().isdigit():
                settings["mailbox_id"] = int(str(data["mailbox_id"]).strip())
            if str(data.get("bearer") or "").strip():
                settings["headers"] = {"Authorization": f"Bearer {str(data['bearer']).strip()}"}
            if data.get("switches") == "1":  # the form was shown with its switches: one that isn't ticked is off
                settings.update({k: data.get(k) == "on" for k in ("send_replies", "ticket_actions") if current is not None or data.get(k) == "on"})
            remove = None
            if "assignees" in data:
                settings["assignees"] = [x.strip() for x in str(data["assignees"]).split(",") if x.strip()]
                if (wrong := bad_assignees(settings)) is not None:
                    return back(here, error=wrong)
                settings["assignees"] = [int(x) for x in settings["assignees"]]
                if not settings["assignees"]:
                    del settings["assignees"]
                    remove = ["assignees"] if current is not None else None
            # Issue 178: what a sent reply may do to its ticket, as on the API module's form. Only known values; an
            # emptied status or prefix list is removed (the status stays as it is; any tag the helpdesk has).
            for key in ("allow_close_on_send", "allow_tags_on_send"):
                if key in data:
                    said = str(data.get(key) or "").strip().lower()
                    if said not in ("on", "off"):
                        return back(here, error=f"{key} is on or off")
                    settings[key] = said == "on"
            gone: list[str] = []
            if "status_after_reply" in data:
                chosen = str(data.get("status_after_reply") or "").strip().lower()
                if chosen not in ("", "active", "pending"):
                    return back(here, error="status_after_reply is active, pending, or empty to leave the status as it is")
                if chosen:
                    settings["status_after_reply"] = chosen
                else:
                    gone.append("status_after_reply")
            if "tag_prefixes" in data:
                prefixes = [x.strip() for x in str(data["tag_prefixes"]).split(",") if x.strip()]
                if prefixes:
                    settings["tag_prefixes"] = prefixes
                else:
                    gone.append("tag_prefixes")
            if gone and current is not None:
                remove = [*(remove or []), *gone]
            problem = await save("freescout_mcp", name, settings, p.id, remove=remove)
        if problem:
            return back(here, error=problem)
        await test(name)
        await freescout_discover(name)
        return back(here, done="saved")

    @app.post(f"{BASE}/freescout/discover", include_in_schema=False)
    async def freescout_test(request: Request, p: Principal = Depends(manager)) -> Response:
        await form_of(request, p)
        current, name, _ = editable(of_types(("freescout",)), "freescout")
        await test(name)
        await freescout_discover(name)
        return back(f"{BASE}/freescout", done="tested", anchor="#test")

    # ----- secrets Athena makes (webhook secrets, the voice tool secret, the intake token): shown once ---------------

    SECRET_SLOTS = {  # page → (connector types, default name, setting)
        "freescout:webhook_secret": (("freescout",), "freescout", "webhook_secret"),
        "github:webhook_secret": (("github",), "github", "webhook_secret"),
        "voice:webhook_secret": (("elevenlabs",), "voice", "webhook_secret"),
        "voice:tool_secret": (("elevenlabs",), "voice", "tool_secret"),
        "community:token": (("manual",), "community-intake", "token"),
    }

    @app.post(f"{BASE}/{{kind}}/secret/{{setting}}", response_class=HTMLResponse, include_in_schema=False)
    async def make_secret(kind: str, setting: str, request: Request, p: Principal = Depends(manager)) -> Response:
        """Make a new random secret, save it encrypted, and show it once on the page that asked (copy it now)."""
        slot = SECRET_SLOTS.get(f"{kind}:{setting}")
        if slot is None:
            raise HTTPException(404)
        await form_of(request, p)
        types, default, key = slot
        current, name, read_only = editable(of_types(types), default)
        if read_only:
            return back(f"{BASE}/{kind}", error=f"'{name}' is managed in athena.yaml; set {key} there.")
        if current is None and kind in ("freescout", "github"):
            return back(f"{BASE}/{kind}", error="Save the connection first, then make its webhook secret.")
        value = secrets.token_urlsafe(32)
        first = {"caller_check": "status_only"} if kind == "voice" and current is None else {}  # new voice: status only
        problem = await save(types[0], name, {key: value, **first}, p.id)
        if problem:
            return back(f"{BASE}/{kind}", error=problem)
        athena.db.audit(athena.config.organization_id, p.id, "connections.secret_made", name=name, setting=key)
        revealed = {"key": key, "value": value}
        if kind == "freescout":
            return freescout_view(request, p, "api", revealed)
        if kind == "github":
            return github_view(request, p, "", revealed)
        if kind == "voice":
            return voice_view(request, p, revealed)
        return community_view(request, p, revealed)

    # ----- GitHub ------------------------------------------------------------------------------------------------------

    def project_repo(product_id: str) -> tuple[str | None, str]:
        """(source id, owner/repo) of a project's github_repo source."""
        from ..db_sources import ProductSource

        with athena.db.session() as s:
            src = s.scalars(select(ProductSource).where(ProductSource.product_id == product_id,
                                                        ProductSource.kind == "github_repo")).first()
        if src is None or not src.url:
            return None, ""
        path = urlparse(src.url).path.strip("/").split("/")
        return src.id, "/".join(path[:2]) if len(path) >= 2 else src.url

    @app.get(f"{BASE}/github", response_class=HTMLResponse, include_in_schema=False)
    async def github_page(request: Request, auth: str = "", p: Principal = Depends(manager)) -> HTMLResponse:
        return github_view(request, p, auth)

    def github_view(request: Request, p: Principal, auth: str = "", revealed: dict[str, str] | None = None) -> HTMLResponse:
        rows = of_types(("github",))
        current, name, read_only = editable(rows, "github")
        settings = (current or {}).get("settings") or {}
        secrets_ = (current or {}).get("secrets") or {}
        auth = auth if auth in ("app", "token") else ("app" if settings.get("app_id") else "token")
        people = []
        for u in athena.accounts.list(include_disabled=False):
            link = athena.github_links.get(u.id)
            people.append({"user": u, "login": link.login if link else None, "method": link.method if link else None})
        projects = [{"product": x, "repo": project_repo(x.id)[1], "level": int((x.settings or {}).get("issue_level") or 3)}
                    for x in products()]
        return kind_page(request, p, "connections_github.html", "github", conn=current, cname=name, read_only=read_only,
                         auth=auth, settings=settings, secret_names=secrets_, people=people, gh_projects=projects,
                         drafts_on=athena.config.feature("github_drafts"), link_href=first_route(request.app, ("/github",)),
                         poll_choices=POLL_CHOICES, revealed=revealed)

    @app.post(f"{BASE}/github", include_in_schema=False)
    async def github_save(request: Request, p: Principal = Depends(manager)) -> Response:
        data = await form_of(request, p)
        auth = "app" if data.get("auth") == "app" else "token"
        here = f"{BASE}/github?auth={auth}"
        current, name, _ = editable(of_types(("github",)), "github")
        repo = _repo(str(data.get("repo") or ""))
        if not repo:
            return back(here, error="Name the repository issues go to, as owner/repo.")
        settings: dict[str, Any] = {"repo": repo,
                                    "release_repos": [r for r in (_repo(x) for x in str(data.get("release_repos") or "").replace("\n", ",").split(",")) if r],
                                    "labels": [x.strip() for x in str(data.get("labels") or "support").split(",") if x.strip()] or ["support"]}
        if str(data.get("poll_seconds") or "").isdigit() and int(data["poll_seconds"]) in dict(POLL_CHOICES):
            settings["poll_seconds"] = int(data["poll_seconds"])
        if str(data.get("oauth_client_id") or "").strip():
            settings["oauth_client_id"] = str(data["oauth_client_id"]).strip()
        remove: list[str] = []
        if auth == "app":
            for key in ("app_id", "installation_id"):
                value = str(data.get(key) or "").strip()
                if value and not value.isdigit():
                    return back(here, error=f"The {key.replace('_', ' ')} is a number.")
                if value:
                    settings[key] = value
            if str(data.get("private_key") or "").strip():
                settings["private_key"] = str(data["private_key"]).strip()
            have = stored(name)
            if not all(settings.get(k) or have.get(k) for k in ("app_id", "installation_id", "private_key")):
                return back(here, error="A GitHub App needs its app id, installation id and private key.")
            remove.append("token")
        else:
            if str(data.get("gh_token") or "").strip():
                settings["token"] = str(data["gh_token"]).strip()
            elif not stored(name).get("token"):
                return back(here, error="Paste a fine-grained token with Issues: read and write.")
            remove += ["app_id", "installation_id", "private_key"]
        problem = await save("github", name, settings, p.id, remove=[k for k in remove if current is not None] or None)
        if problem:
            return back(here, error=problem)
        await test(name)
        return back(here, done="saved")

    @app.post(f"{BASE}/github/projects", include_in_schema=False)
    async def github_projects(request: Request, p: Principal = Depends(manager)) -> Response:
        """Each project's repo (its github_repo source) and how its issues are filed (settings.issue_level 3 or 2)."""
        from ..db_sources import ProductSource
        from ..sources import SourceError

        data = await form_of(request, p)
        for product in products():
            level = str(data.get(f"level_{product.id}") or "")
            if level in ("2", "3") and int(level) != int((product.settings or {}).get("issue_level") or 3):
                set_product(product.id, p.id, issue_level=int(level))
            if f"repo_{product.id}" not in data:
                continue
            repo = _repo(str(data.get(f"repo_{product.id}") or ""))
            source_id, current = project_repo(product.id)
            if repo == current:
                continue
            if source_id is not None:
                with athena.db.session() as s:
                    src = s.get(ProductSource, source_id)
                    if repo:
                        src.url = f"https://github.com/{repo}"
                    elif not (src.settings or {}).get("docs"):
                        s.delete(src)
                athena.db.audit(athena.config.organization_id, p.id, "source.updated", source_id=source_id, product_id=product.id,
                                url=f"https://github.com/{repo}" if repo else None)
            elif repo:
                try:
                    athena.sources.add(product.id, kind="github_repo", url=f"https://github.com/{repo}", actor=p.id)
                except SourceError as e:
                    return back(f"{BASE}/github", error=str(e))
        return back(f"{BASE}/github", done="projects", anchor="#gh_projects")

    # ----- Community and marketplaces ----------------------------------------------------------------------------------

    def community_ctx() -> dict[str, Any]:
        rows = inventory()
        feeds_row, feeds_name, feeds_ro = editable(of_types(("feeds",), rows), "community-feeds")
        market_row, market_name, market_ro = editable(of_types(("marketplace",), rows), "appsumo")
        intake_row, intake_name, intake_ro = editable(of_types(("manual",), rows), "community-intake")
        feeds = [dict(f, i=i, platform=f.get("platform") or _platform(str(f.get("url") or "")))
                 for i, f in enumerate((feeds_row or {}).get("settings", {}).get("feeds") or []) if isinstance(f, dict)]
        listings = [dict(x, i=i) for i, x in enumerate((market_row or {}).get("settings", {}).get("listings") or []) if isinstance(x, dict)]
        waiting = None
        if athena.config.feature("marketplace"):
            from ..connectors.marketplace import PostQueue

            waiting = len(PostQueue(athena.db, athena.config.organization_id).queued())
        tested = [r for r in (feeds_row, market_row, intake_row) if r is not None]
        return {"feeds_row": feeds_row, "feeds_name": feeds_name, "feeds_ro": feeds_ro, "feeds": feeds,
                "market_row": market_row, "market_name": market_name, "market_ro": market_ro, "listings": listings,
                "intake_row": intake_row, "intake_name": intake_name, "intake_ro": intake_ro, "waiting": waiting,
                "tested": tested, "market_on": athena.config.feature("marketplace"), "products": products(),
                "poll_choices": POLL_CHOICES[1:], "intake_url": public(f"/webhooks/{intake_name}")}

    @app.get(f"{BASE}/community", response_class=HTMLResponse, include_in_schema=False)
    async def community_page(request: Request, p: Principal = Depends(manager)) -> HTMLResponse:
        return community_view(request, p)

    def community_view(request: Request, p: Principal, revealed: dict[str, str] | None = None) -> HTMLResponse:
        return kind_page(request, p, "connections_community.html", "wordpress", to_post_href=first_route(request.app, ("/to-post",)),
                         revealed=revealed, **community_ctx())

    @app.post(f"{BASE}/community/feeds", include_in_schema=False)
    async def community_feeds(request: Request, p: Principal = Depends(manager)) -> Response:
        """Add a feed, pause or resume one, or remove one (`action`: add | toggle | remove, `i` for the last two)."""
        data = await form_of(request, p)
        here = f"{BASE}/community"
        current, name, _ = editable(of_types(("feeds",)), "community-feeds")
        feeds = [dict(f) for f in ((current or {}).get("settings", {}).get("feeds") or []) if isinstance(f, dict)]
        action = str(data.get("action") or "")
        if action == "add":
            url = str(data.get("url") or "").strip()
            if urlparse(url).scheme not in ("http", "https") or not urlparse(url).hostname:
                return back(here, error="A feed address starts with http:// or https://")
            if any(f.get("url") == url for f in feeds):
                return back(here, error="That feed is already watched.")
            kind = "advisory" if data.get("kind") == "advisory" else "community"
            keywords = [k.strip() for k in str(data.get("keywords") or "").split(",") if k.strip()]
            feed: dict[str, Any] = {"url": url, "platform": _platform(url), "kind": kind}
            if keywords:
                feed["keywords"] = keywords
            if str(data.get("label") or "").strip():
                feed["label"] = str(data["label"]).strip()[:80]
            feeds.append(feed)
        elif action in ("toggle", "remove") and str(data.get("i") or "").isdigit() and int(data["i"]) < len(feeds):
            i = int(data["i"])
            if action == "remove":
                feeds.pop(i)
            elif feeds[i].get("enabled") is False:
                feeds[i].pop("enabled")
            else:
                feeds[i]["enabled"] = False
        else:
            raise HTTPException(400, "unknown feed action")
        problem = await save("feeds", name, {"feeds": feeds}, p.id)
        return back(here, error=problem) if problem else back(here, done="feed", anchor="#feeds")

    @app.post(f"{BASE}/community/listings", include_in_schema=False)
    async def community_listings(request: Request, p: Principal = Depends(manager)) -> Response:
        """AppSumo listings the marketplace connector reads (`action`: add | remove, plus `poll_seconds`)."""
        data = await form_of(request, p)
        here = f"{BASE}/community"
        current, name, _ = editable(of_types(("marketplace",)), "appsumo")
        listings = [dict(x) for x in ((current or {}).get("settings", {}).get("listings") or []) if isinstance(x, dict)]
        action = str(data.get("action") or "")
        settings: dict[str, Any] = {}
        if action == "add":
            url = str(data.get("url") or "").strip()
            host = urlparse(url).hostname or ""
            if urlparse(url).scheme != "https" or not (host == "appsumo.com" or host.endswith(".appsumo.com")):
                return back(here, error="Give the AppSumo listing's address, like https://appsumo.com/products/your-product/")
            if any(x.get("url") == url for x in listings):
                return back(here, error="That listing is already read.")
            listing: dict[str, Any] = {"site": "appsumo", "url": url}
            product = athena.products.get(str(data.get("product") or ""))
            if product is not None:
                listing["product"] = product.name or product.slug
            pages = str(data.get("pages") or "")
            if pages.isdigit() and 1 <= int(pages) <= 5:
                listing["pages"] = int(pages)
            listings.append(listing)
        elif action == "remove" and str(data.get("i") or "").isdigit() and int(data["i"]) < len(listings):
            listings.pop(int(data["i"]))
        elif action != "schedule":
            raise HTTPException(400, "unknown listing action")
        if str(data.get("poll_seconds") or "").isdigit() and int(data["poll_seconds"]) in dict(POLL_CHOICES):
            settings["poll_seconds"] = int(data["poll_seconds"])
        problem = await save("marketplace", name, {"listings": listings, **settings}, p.id)
        return back(here, error=problem) if problem else back(here, done="listing", anchor="#listings")

    # ----- Voice (ElevenLabs) ------------------------------------------------------------------------------------------

    @app.get(f"{BASE}/voice", response_class=HTMLResponse, include_in_schema=False)
    async def voice_page(request: Request, p: Principal = Depends(manager)) -> HTMLResponse:
        await chat_voice.voices(athena)  # the account's voices for "Voice for chat" (kept half an hour)
        return voice_view(request, p)

    def voice_view(request: Request, p: Principal, revealed: dict[str, str] | None = None) -> HTMLResponse:
        current, name, read_only = editable(of_types(("elevenlabs",)), "voice")
        settings = (current or {}).get("settings") or {}
        secret_names = (current or {}).get("secrets") or {}
        off = set(settings.get("tools_off") or [])
        tools = [{"name": t, "desc": d, "tag": tag, "tone": tone, "on": t not in off} for t, d, tag, tone in VOICE_TOOLS]
        replies = [c for c in athena.connectors.with_capability("deliver") if c.type != "elevenlabs"]
        reply = settings.get("reply_connector")
        with athena.db.session() as s:
            last_call = s.scalars(select(Event.created_at).where(Event.source == name).order_by(Event.created_at.desc())).first()
        checks = [
            ("ok" if secret_names.get("webhook_secret") else "bad",
             "Webhook secret set · checked on every call" if secret_names.get("webhook_secret") else "No webhook secret yet: make one below"),
            ("ok" if secret_names.get("tool_secret") else "bad",
             "Tool secret set · a tool call without it gets 401" if secret_names.get("tool_secret") else "No tool secret yet: the tools refuse every call"),
            ("ok" if reply and athena.connectors.get(reply) else "warn",
             f"Reply connector \"{reply}\" is connected" if reply and athena.connectors.get(reply) else
             "Choose how follow-ups go out" if not reply else f"Reply connector \"{reply}\" isn't running"),
            ("ok" if last_call else "wait",
             f"Last post-call webhook {last_call.strftime('%d %b, %H:%M')} UTC" if last_call else "Waiting for ElevenLabs' first post-call webhook…"),
        ]
        first_line = (f"Hi, you've reached {athena.config.organization_name} support. " if athena.config.organization_name else
                      "Hi, you've reached support. ") + "I'm an AI assistant, and I can look up your case or get a person to call you back."
        return kind_page(request, p, "connections_voice.html", "elevenlabs", conn=current, cname=name, read_only=read_only,
                         settings=settings, secret_names=secret_names, tools=tools, replies=replies, reply=reply,
                         caller_check=settings.get("caller_check") or "status_only",
                         checks=checks, first_line=first_line, revealed=revealed, chat=chat_voice_web.page_context(athena, p))

    @app.post(f"{BASE}/voice", include_in_schema=False)
    async def voice_save(request: Request, p: Principal = Depends(manager)) -> Response:
        data = await form_of(request, p)
        current, name, _ = editable(of_types(("elevenlabs",)), "voice")
        on = data.get("tool_on") or []
        on = {on} if isinstance(on, str) else set(on)
        settings: dict[str, Any] = {"tools_off": [t for t, *_ in VOICE_TOOLS if t not in on]}
        check = str(data.get("caller_check") or "status_only")
        settings["caller_check"] = check if check in CALLER_CHECKS else "status_only"
        reply = str(data.get("reply_connector") or "").strip()
        remove = None
        if reply:
            if athena.connectors.get(reply) is None:
                return back(f"{BASE}/voice", error=f"No running connector named {reply}.")
            settings["reply_connector"] = reply
        elif current is not None:
            remove = ["reply_connector"]
        problem = await save("elevenlabs", name, settings, p.id, remove=remove)
        return back(f"{BASE}/voice", error=problem) if problem else back(f"{BASE}/voice", done="tools")

    # ----- the generic kinds: Mattermost, Telegram, Discord, Chatwoot, Crisp, Email, monitoring ------------------------

    connections_discord.install(app, athena, manager, SimpleNamespace(  # before the pages that take any kind
        inventory=inventory, of_types=of_types, editable=editable, products=products, kind_page=kind_page, form_of=form_of,
        back=back, save=save, test=test))

    @app.get(f"{BASE}/{{kind}}", response_class=HTMLResponse, include_in_schema=False)
    async def generic_page(kind: str, request: Request, p: Principal = Depends(manager)) -> HTMLResponse:
        spec = GENERIC.get(kind)
        if spec is None:
            raise HTTPException(404, "no such connection")
        rows = of_types((spec.type,))
        current, name, read_only = editable(rows, spec.default_name)
        catalog_kind = "alertmanager" if kind == "monitoring" else kind
        brands = ("uptime-kuma", "prometheus", "grafana") if kind == "monitoring" else (KINDS[catalog_kind].brand,)
        feature = KINDS[catalog_kind].feature
        return kind_page(request, p, "connections_kind.html", catalog_kind, spec=spec, rows=rows, conn=current, cname=name,
                         read_only=read_only, brands=brands, feature=feature,
                         feature_on=not feature or athena.config.feature(feature))

    @app.post(f"{BASE}/{{kind}}", include_in_schema=False)
    async def generic_save(kind: str, request: Request, p: Principal = Depends(manager)) -> Response:
        spec = GENERIC.get(kind)
        if spec is None:
            raise HTTPException(404, "no such connection")
        data = await form_of(request, p)
        here = f"{BASE}/{kind}"
        rows = of_types((spec.type,))
        current, name, _ = editable(rows, spec.default_name)
        values = {k[4:]: v for k, v in data.items() if k.startswith("set_")}  # set_<key>: never clashes with the CSRF `token`
        try:
            settings = {**parse(spec.fields, values, creating=current is None), **dict(spec.fixed)}
        except ValueError as e:
            return back(here, error=str(e))
        problem = await save(spec.type, name, settings, p.id)
        if problem:
            return back(here, error=problem)
        await test(name)
        return back(here, done="saved")


# ----- small helpers ---------------------------------------------------------------------------------------------------


def _repo(value: str) -> str:
    """owner/repo from "owner/repo" or a github.com URL; "" when it isn't one."""
    value = value.strip()
    if value.startswith(("https://", "http://")):
        parsed = urlparse(value)
        if parsed.hostname not in ("github.com", "www.github.com"):
            return ""
        value = parsed.path
    parts = [x for x in value.strip("/").removesuffix(".git").split("/") if x]
    if len(parts) != 2 or not all(x.replace("-", "").replace("_", "").replace(".", "").isalnum() for x in parts):
        return ""
    return f"{parts[0]}/{parts[1]}"


def _platform(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    if host.endswith("wordpress.org"):
        return "wordpress.org"
    if host.endswith("reddit.com"):
        return "reddit"
    if host.endswith("github.com"):
        return "github-discussions"
    return "feed"
