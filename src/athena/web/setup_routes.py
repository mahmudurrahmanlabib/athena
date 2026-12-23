"""The admin setup wizard (/setup/*), the install guide, Tools & MCP, the Health page (/settings/health) and Test
connection (PRD R1).

Installed by web/auth.py when `features: {setup_ui: true}` is on (with `accounts`). The pages, in order:
/setup (welcome) → /setup/account → /setup/brain → /setup/workspace → /setup/connections → /setup/tools
(and /setup/tools/claude) → /setup/product → /setup/done. /setup/install explains the three ways to run Athena.
The forms post to the older endpoints (/setup/admin, /setup/model, /setup/organization, /setup/users,
/setup/channel/{which}, /setup/product, /setup/skip/{step}), so scripts that used them keep working.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlencode
from zoneinfo import available_timezones

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError

from .. import ai_connections, health, mcp_store, permissions
from ..accounts import ROLE_LABELS, ROLE_MAX_LEVEL, AccessSettings, AccountError, effective_level
from ..config import McpServerConfig
from ..config_layer import PROVIDER_KEY_ENV
from ..connector_forms import CUSTOMER_TYPES, TEAM_TYPES, parse
from ..db import now
from ..identity import ROLES, SETUP, Principal, actor_role, is_admin
from ..redact import forget_known
from ..secretbox import SecretBoxError
from ..setup import KNOWN_MODELS, STEPS, WIZARD, WIZARD_IDS, announce_token
from ..tool_levels import may_lower
from ..tooling import ToolContext
from . import brands, tool_levels
from .ui import ICONS, SettingsLink, add_settings_link, route_exists

if TYPE_CHECKING:
    from ..runtime import Athena
    from .auth import WebAuth

# Health: those who see every product read it (Viewers by default; auth.WebAuth.require refuses their actions), those
# who manage connections, services and Health act. A live view of Settings → Roles & permissions.
HEALTH_ROLES = permissions.RolesWith("connections", readers=True)

ICONS.setdefault("mic", '<rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3"/>')
ICONS.setdefault("laptop", '<rect x="4" y="5" width="16" height="11" rx="2"/><path d="M2 20h20"/>')
add_settings_link(SettingsLink("install", "Install", "/setup/install", icon="terminal", order=950, group="developers",
                               desc="Install and run commands for this server."))

# ----- what the pages show -------------------------------------------------------------------------------------------

HATS = (("Triage", "filter"), ("Investigation", "search"), ("Customer care", "message-circle"), ("Monitoring", "activity"),
        ("Developer liaison", "git-branch"), ("Knowledge", "book"), ("Community", "users"), ("Web changes", "globe"),
        ("Voice", "mic"), ("Coordination", "calendar"))
STEP_INTRO = {
    "account": ("1 min", "The first Admin, a password, and optional two-factor sign-in."),
    "workspace": ("3 min", "Your organization, the team's sign-off, and who may approve what."),
    "connections": ("3 min", "Your own team bot, the inboxes customers write to, your monitors."),
    "tools": ("2 min", "MCP servers become Athena's tools, each behind an autonomy level."),
    "product": ("1 min, then she learns", "Its website and docs. Athena writes a cited brief and asks before taking over."),
}
# The Connect AI step, in this order. Personal ones each person connects with their own account (ai_connections.py,
# Connect your AI); the Admin only says whether people may. The rest are the team's AI: background work (and Slack or
# Mattermost answers for people who haven't connected their own; chats in the chat app never use it); one, or none.
PROVIDER_CARDS = (
    {"id": "claude-code", "name": "Claude Code", "brands": ("claude-code",), "badge": "Each person's own", "personal": True,
     "desc": "Everyone connects their own Claude plan. It runs only their own chats, never anyone else's work."},
    {"id": "codex", "name": "Codex", "brands": ("codex",), "badge": "Each person's own", "personal": True,
     "desc": "Everyone signs in with their own ChatGPT plan or OpenAI key. It runs only their own chats."},
    {"id": "antigravity", "name": "Antigravity", "brands": ("antigravity",), "badge": "Each person's own", "personal": True,
     "desc": "Everyone signs in with their own Google account. Off until you turn it on; check Google's terms fit your team."},
    {"id": "openrouter", "name": "OpenRouter", "brands": ("openrouter",), "badge": "Team key",
     "desc": "Many models behind one team key, for Athena's background work. People's chats use their own AI."},
    {"id": "openai", "name": "Local or compatible", "brands": ("ollama", "vllm"), "badge": "Private",
     "desc": "Ollama, vLLM or any OpenAI-compatible endpoint. With a local model, nothing leaves your network."},
    {"id": "anthropic", "name": "Anthropic API", "brands": ("anthropic",), "badge": "Team key",
     "desc": "Claude on your organization's API key, for Athena's background work. People's chats use their own AI."},
    {"id": "none", "name": "Supervisor only", "brands": (), "badge": "",
     "desc": "No team AI. SLAs, follow-ups and alerts keep running; people chat with their own AI."},
)
TEAM_PROVIDERS = tuple(c["id"] for c in PROVIDER_CARDS if not c.get("personal"))
LEVELS = (
    (0, "Read cases, search knowledge"), (1, "Diagnostics, internal notes, drafts"),
    (2, "Acknowledgments, tickets, team notices"), (3, "Each reply to a customer"),
    (4, "Restarts, production config"), (5, "Deletes, credential rotation"),
)
ROLE_NOTES = {"viewer": "never · read-only"}
APPROVER_ORDER = ("admin", "lead", "engineer", "viewer")
# Remote MCP servers with a public URL and a bearer token. Command servers go in athena.yaml.
MCP_PRESETS = {
    "github": {"name": "github", "url": "https://api.githubcopilot.com/mcp/", "label": "GitHub",
               "hint": "Bearer and a GitHub personal access token"},
    "linear": {"name": "linear", "url": "https://mcp.linear.app/mcp", "label": "Linear",
               "hint": "Bearer and a Linear API key"},
}
# Bring your own Claude: per client, how to add Athena's remote MCP server ({url} is <public_url>/mcp).
CLIENTS = (
    ("code", "Claude Code", "claude-code", "remote MCP", (
        ("Add Athena as an MCP server from your terminal.", "claude mcp add --transport http athena {url}"),
        ("In Claude Code, run /mcp, choose athena, then Authenticate.", ""),
        ("Sign in with your Athena email and password, then Allow. Ask “what’s on my queue?”", ""))),
    ("web", "claude.ai", "claude", "custom connector", (
        ("Open Settings, then Connectors, and add a custom connector with this URL.", "{url}"),
        ("Press Connect. Athena’s sign-in page opens in a new tab.", ""),
        ("Sign in with your Athena account and Allow.", ""))),
    ("desktop", "Claude Desktop", "claude", "custom connector", (
        ("Open Settings, then Connectors, then Add custom connector, with this URL.", "{url}"),
        ("Sign in with your Athena account in the window that opens, then Allow.", ""))),
    ("codex", "Codex", "codex", "remote MCP", (
        ("Add Athena as an MCP server from your terminal.", "codex mcp add athena --url {url}"),
        ("Sign in to it. Your browser opens Athena’s sign-in page.", "codex mcp login athena"),
        ("Sign in with your Athena account and Allow.", ""))),
    ("cursor", "Cursor", "cursor", "MCP server", (
        ("Add Athena to ~/.cursor/mcp.json (or the project’s .cursor/mcp.json).", '{{"mcpServers": {{"athena": {{"url": "{url}"}}}}}}'),
        ("Cursor asks you to sign in: use your Athena account, then Allow.", ""))),
)
DOMAIN = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")
EMAIL = re.compile(r"^[^@\s]{1,64}@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")
REPO = "https://github.com/mahmudurrahmanlabib/athena.git"
TEST_PROMPT = ("This is a connection test from Athena's setup page. Reply with the single word OK and nothing else. "
               "Don't call any tools.")


def timezones() -> list[str]:
    return sorted(z for z in available_timezones() if "/" in z and not z.startswith(("Etc/", "SystemV/", "posix/", "right/"))) + ["UTC"]


def split_emails(raw: str) -> list[str]:
    out: list[str] = []
    for part in re.split(r"[\s,;]+", raw or ""):
        part = part.strip().strip("<>").lower()
        if part and part not in out:
            out.append(part)
    return out


def parse_domains(raw: str) -> list[str]:
    """Allowed sign-in domains from a comma- or space-separated field. Raises ValueError with a message to show."""
    try:
        return AccessSettings(allowed_email_domains=[d for d in re.split(r"[\s,;]+", raw or "") if d.strip()]).allowed_email_domains
    except ValidationError as e:
        raise ValueError(str(e.errors()[0]["msg"]).removeprefix("Value error, ")) from None


def install_plan(q: dict[str, str]) -> dict[str, Any]:
    """The Install page's choices (from its GET form) and the commands they make. Only flags install.sh, README.md and
    docs/DEPLOYMENT.md document."""
    where = q.get("where") if q.get("where") in ("laptop", "server", "docker") else "server"
    chosen = q.get("set") == "1"  # the form was sent: unchecked boxes are off
    domain = (q.get("domain") or "").strip().lower()
    bad_domain = bool(domain) and not DOMAIN.match(domain)
    if bad_domain:
        domain = ""
    admin_email = (q.get("admin_email") or "").strip()
    bad_email = bool(admin_email) and not EMAIL.match(admin_email)
    if bad_email:
        admin_email = ""
    db = "sqlite" if q.get("db") == "sqlite" else "postgres"
    n8n = chosen and q.get("n8n") == "on"
    kuma = chosen and q.get("kuma") == "on"
    build = chosen and q.get("build") == "on"
    chat = not chosen or q.get("chat") == "on"
    clone = f"git clone {REPO} && cd athena"
    profiles = [p for p, on in (("core", chat or where == "server"), ("postgres", db == "postgres"), ("https", bool(domain)),
                                ("n8n", n8n), ("uptime-kuma", kuma)) if on]
    lines: list[tuple[str, str]] = []  # (command, comment)
    if where == "laptop":
        lines = [(clone, ""), ("pipx install --editable .", "puts athena on your PATH"),
                 ("athena init", "~/.athena: athena.yaml, .env with fresh tokens, the database"),
                 ("athena demo", "optional: a sample ticket, 3 alerts and 1 knowledge entry"),
                 ("athena serve", "the console at http://localhost:8088, chat at /chat")]
    elif where == "server":
        flags = []
        if domain:
            flags.append(f"--domain {domain}")
        if admin_email:
            flags.append(f"--admin-email {admin_email}")
        if db == "sqlite":
            flags.append("--sqlite")
        extras = [x for x, on in (("n8n", n8n), ("uptime-kuma", kuma)) if on]
        if extras:
            flags.append(f"--with {','.join(extras)}")
        if build:
            flags.append("--build-webui")
        lines = [(clone, ""), (" ".join(["./install.sh", *flags]), "")]
    else:
        lines = [(clone, ""), ("cp .env.example .env", "fill in the secrets, ATHENA_SECRET_KEY first"),
                 ("cp src/athena/example_config.yaml athena.yaml", "connectors, policy, features")]
        if build and chat:
            lines.append(("docker compose build webui", "the chat app from webui/"))
        lines += [("docker compose up -d --build", f"with COMPOSE_PROFILES={','.join(profiles)} in .env" if profiles else
                   "no profiles: Athena alone"), ("docker compose logs -f athena", "the setup link is printed here")]
    return {"where": where, "domain": domain, "bad_domain": bad_domain, "admin_email": admin_email, "bad_email": bad_email,
            "db": db, "n8n": n8n, "kuma": kuma, "build": build, "chat": chat, "profiles": profiles, "lines": lines,
            "script": "\n".join(cmd for cmd, _ in lines),
            "token_cmd": "athena setup-token" if where == "laptop" else "docker compose exec athena athena setup-token",
            "key_cmd": "grep ATHENA_SECRET_KEY ~/.athena/.env" if where == "laptop" else "grep ATHENA_SECRET_KEY .env",
            "public_url": f"https://{domain}" if domain else ("http://localhost:8088" if where == "laptop" else "http://127.0.0.1:3000")}


def install(app: FastAPI, athena: Athena, auth: WebAuth, *, page: Callable[..., HTMLResponse],
            check_csrf: Callable[[Any, str], None]) -> None:
    setup, accounts = athena.setup, athena.accounts
    assert setup is not None and accounts is not None
    announce_token(athena)

    def admin(request: Request) -> Principal:
        return auth.require_admin(request)

    def operator(request: Request) -> Principal:
        p = auth.require(request)
        if p.role not in HEALTH_ROLES:
            raise HTTPException(403, f"only {permissions.holders_words('see_all')} see Health")
        return p

    def first_run() -> bool:
        """No enabled Admin at all. An Admin copied from athena.yaml without a password closes it too: they get a
        password from `athena users reset-password`, not from a setup link."""
        return not accounts.admins()

    async def form(request: Request, p: Principal) -> dict[str, str]:
        data = {k: v for k, v in (await request.form()).items() if isinstance(v, str)}
        check_csrf(p, data.pop("token", ""))
        return data

    def link(request: Request, path: str) -> str | None:
        """A path, only when that page exists here (other slices' pages may not be installed)."""
        return path if route_exists(request.app, path.split("?")[0]) else None

    # ----- the steps, with what's real behind each ------------------------------------------------

    def facts() -> dict[str, bool]:
        """What's true whatever the wizard recorded: a part that's set up counts as done when it's skipped or revisited."""
        conns = athena.connectors.all()
        return {"admin": not first_run(), "model": setup.yaml_sets_model() or bool(setup.model_row().get("provider")),
                "organization": setup.yaml_sets_org() or bool(athena.db.kv_get("setup", "organization")),
                "users": accounts.count() > 1,
                "team_channel": any(c.type in TEAM_TYPES for c in conns),
                "customer_channel": any(c.type in CUSTOMER_TYPES for c in conns),
                "tools": bool(athena.config.mcp_servers), "product": bool(athena.products.all())}

    def settle(parts: tuple[str, ...] | list[str], how: str = "skipped") -> None:
        """Record parts as passed: done when they're set up, else `how`. A part already done stays done."""
        st, f = setup.state(), facts()
        for part in parts:
            if st.get(part) == "done":
                continue
            setup.mark(part, "done" if f.get(part) else how)

    def notice_done(parts: tuple[str, ...]) -> None:
        """Parts set up elsewhere (the Connections hub, the projects flow) count once they exist."""
        st, f = setup.state(), facts()
        for part in parts:
            if part not in st and f.get(part):
                setup.mark(part, "done")

    def connector_label(c: Any) -> str:
        b = brands.brand(c.type)
        return b["name"] if b else c.type.replace("_", " ").title()

    def summaries() -> dict[str, str]:
        st, out = setup.state(), {}
        if setup.yaml_sets_model() or setup.model_row().get("provider"):
            out["brain"] = athena.brain.describe()
        elif st.get("model"):
            out["brain"] = "Supervisor only"
        if st.get("organization") or setup.yaml_sets_org():
            n = accounts.count()
            out["workspace"] = f"{athena.config.organization_name or 'No name yet'} · {n} {'person' if n == 1 else 'people'}"
        names = [connector_label(c) for c in athena.connectors.all() if c.type in TEAM_TYPES or c.type in CUSTOMER_TYPES]
        if names:
            out["connections"] = " · ".join(dict.fromkeys(names))
        servers = athena.config.mcp_servers
        if servers:
            tools = sum(len(conn.as_tools()) for conn in athena.mcp.connections)
            out["tools"] = f"{len(servers)} server{'s' if len(servers) != 1 else ''}" + (f" · {tools} tools" if tools else "")
        products = athena.products.all()
        if products:
            out["product"] = ", ".join(p.name or p.slug for p in products[:2]) + (f" +{len(products) - 2}" if len(products) > 2 else "")
        return out

    def steps_nav(signed_in: bool) -> list[dict[str, Any]]:
        sums = summaries()
        out = []
        for w in setup.wizard():
            sub = sums.get(w["id"]) or ("Skipped for now" if w["state"] == "skipped" else w["sub"])
            out.append({"key": w["id"], "title": w["title"], "sub": sub, "icon": w["icon"],
                        "href": w["href"] if signed_in else None, "done": w["state"] == "done", "state": w["state"]})
        return out

    def after(step: str) -> str:
        """The page after a wizard step."""
        i = WIZARD_IDS.index(step)
        return f"/setup/{WIZARD_IDS[i + 1]}" if i + 1 < len(WIZARD_IDS) else "/setup/done"

    def render(request: Request, p: Principal | None, template: str, step: str | None, status: int = 200,
               **ctx: Any) -> HTMLResponse:
        if p is not None and "admin" not in setup.state():
            setup.mark("admin")  # made with `athena users add`, or copied from athena.yaml
        common = {"wizard_steps": steps_nav(p is not None), "wizard_current": step, "wizard_title": "Setup",
                  "wizard_badge": "Admin setup", "wizard_steps_title": "Admin setup", "first_run": p is None,
                  "brain": athena.brain, "config": athena.config, "link": lambda path: link(request, path), **ctx}
        if p is None:  # before the first Admin: a page without the console's navigation
            return auth.templates.TemplateResponse(request, template, {"me": None, "csrf": "", "org": athena.config.organization_name,
                                                                       **common}, status_code=status)
        response = page(request, template, p, **common)
        response.status_code = status
        return response

    def go(path: str, error: str | None = None, **params: str) -> RedirectResponse:
        q = {k: v for k, v in params.items() if v}
        if error:
            q["error"] = error
        return RedirectResponse(path + (f"?{urlencode(q, quote_via=quote)}" if q else ""), status_code=303)

    # ----- welcome --------------------------------------------------------------------------------

    OLD_STEPS = {"admin": "account", "model": "brain", "organization": "workspace", "users": "workspace",
                 "team_channel": "connections", "customer_channel": "connections", "tools": "tools", "product": "product",
                 "done": "done"}

    @app.get("/setup", response_class=HTMLResponse, include_in_schema=False)
    async def setup_page(request: Request) -> Response:
        old = request.query_params.get("step")
        if old in OLD_STEPS or old in WIZARD_IDS:  # links from before the wizard had pages
            q = {k: v for k, v in request.query_params.items() if k != "step"}
            if old in ("team_channel", "customer_channel"):
                q["which"] = old.split("_")[0]
            target = OLD_STEPS.get(old, old)
            return RedirectResponse(f"/setup/{target}" + (f"?{urlencode(q)}" if q else ""), status_code=303)
        if first_run():
            token = request.query_params.get("token", "")
            return render(request, None, "setup_welcome.html", None, token=token, token_ok=setup.token_ok(token),
                          intro=STEP_INTRO, hats=HATS, wizard_layout="solo")
        p = admin(request)
        if "admin" not in setup.state():
            setup.mark("admin")
        nxt = setup.next_wizard_step()
        return render(request, p, "setup_welcome.html", None, intro=STEP_INTRO, hats=HATS, complete=setup.complete(),
                      next_href=f"/setup/{nxt}" if nxt else "/setup/done", wizard_layout="solo")

    # ----- 1 · your account ------------------------------------------------------------------------

    def approvers() -> list[dict[str, Any]]:
        return [{"role": r, "label": ROLE_LABELS[r], "level": ROLE_MAX_LEVEL[r], "note": ROLE_NOTES.get(r)} for r in APPROVER_ORDER]

    def account_page(request: Request, p: Principal | None, status: int = 200, **ctx: Any) -> HTMLResponse:
        settings = accounts.settings()
        user = accounts.get(p.id) if p else None
        return render(request, p, "setup_account.html", "account", status=status, approvers=approvers(), settings=settings,
                      user=user, domains=", ".join(settings.allowed_email_domains), **ctx)

    @app.get("/setup/account", response_class=HTMLResponse, include_in_schema=False)
    async def setup_account(request: Request) -> HTMLResponse:
        if first_run():
            token = request.query_params.get("token", "")
            return account_page(request, None, token=token, token_ok=setup.token_ok(token))
        p = admin(request)
        return account_page(request, p)

    @app.post("/setup/admin", include_in_schema=False)
    async def setup_admin(request: Request) -> Response:
        """The first Admin, with the one-time setup token. Afterwards this route refuses."""
        auth.check_origin(request)
        data = {k: v for k, v in (await request.form()).items() if isinstance(v, str)}
        if not first_run():
            return go("/setup", "there is already an Admin: sign in")
        token = data.get("setup_token", "")
        if not setup.token_ok(token):
            return account_page(request, None, status=403, token="", token_ok=False, values=data,
                                error="That setup link has expired or was already used. Run `athena setup-token` on the "
                                      "server for a new one.")
        try:
            if data.get("password") != data.get("confirm"):
                raise AccountError("the two passwords don't match")
            problem = accounts.password_problem(data.get("password", ""), email=data.get("email"))
            if problem:
                raise AccountError(problem)
            domains = parse_domains(data.get("allowed_domains", ""))
            if domains and data.get("email", "").strip().lower().rsplit("@", 1)[-1] not in domains:
                raise AccountError("your own email must use one of the allowed domains")
            user, _ = accounts.create(email=data.get("email", ""), name=data.get("name", ""), role="admin", by=SETUP,
                                      password=data.get("password"), source="setup", must_change=False)
            if domains:
                accounts.update_settings({"allowed_email_domains": domains}, by=user.id)
        except (AccountError, ValueError) as e:
            return account_page(request, None, status=422, token=token, token_ok=True, values=data, error=str(e))
        setup.burn_token()
        setup.mark("admin")
        session, _ = accounts.start_session(user.id, ip=auth.client_ip(request), user_agent=request.headers.get("user-agent", ""))
        response = go("/setup/account", done="created", totp="1" if data.get("totp") == "on" else "")
        auth.set_cookie(response, request, session)
        return response

    @app.post("/setup/account", include_in_schema=False)
    async def setup_account_save(request: Request, p: Principal = Depends(admin)) -> Response:
        data = await form(request, p)
        try:
            allowed = parse_domains(data.get("allowed_domains", ""))
            if allowed and (p.email or "").rsplit("@", 1)[-1] not in allowed:
                raise ValueError("your own email must use one of the allowed domains")
            if allowed != accounts.settings().allowed_email_domains:
                accounts.update_settings({"allowed_email_domains": allowed}, by=p.id)
        except (AccountError, ValueError) as e:
            return go("/setup/account", str(e))
        setup.mark("admin")
        return go(after("account"))

    @app.post("/setup/account/totp/{verb}", include_in_schema=False)
    async def setup_totp(verb: str, request: Request, p: Principal = Depends(admin)) -> Response:
        data = await form(request, p)
        try:
            if verb == "setup":
                secret, uri = accounts.begin_totp(p.id)
                return account_page(request, p, totp_secret=secret, totp_uri=uri)
            if verb == "enable":
                accounts.enable_totp(p.id, data.get("code", "").replace(" ", ""))
                return go("/setup/account", done="totp")
        except AccountError as e:
            return go("/setup/account", str(e))
        raise HTTPException(404)

    # ----- 2 · Connect AI ------------------------------------------------------------------------

    def provider_default(pid: str) -> str:
        """The model a provider uses when none is named (what the empty Model field means)."""
        from ..providers import PROVIDERS as PROVIDER_CLASSES
        from ..providers.anthropic import DEFAULT_MODEL

        if pid == "anthropic":
            return DEFAULT_MODEL
        return str(getattr(PROVIDER_CLASSES.get(pid), "default_model", None) or "")

    def team_ai(request: Request) -> dict[str, Any]:
        """Settings → Background's Team AI card: the team's provider (OpenRouter, local, Anthropic API, or none) with
        its rows, and which personal AI people may connect. People's own Claude Code and Codex aren't set here."""
        layer = athena.config_layer
        running = athena.config.model
        configured = "model" in layer.merged_raw() or bool(setup.model_row().get("provider"))
        asked = request.query_params.get("provider", "")
        chosen = asked if asked in TEAM_PROVIDERS else (
            (running.provider if running.provider in TEAM_PROVIDERS else "") if configured
            else ("none" if setup.state().get("model") else ""))  # nothing picked: saving keeps what athena.yaml says
        personal = ai_connections.team_choices(athena.db)
        env = layer.environ()
        cards = []
        for card in PROVIDER_CARDS:
            pid = card["id"]
            default_env = PROVIDER_KEY_ENV.get(pid, "")
            has_key = bool(env.get(f"ATHENA_CFG_MODEL_{pid.upper().replace('-', '_')}_API_KEY") or (
                running.provider == pid and env.get(running.api_key_env or default_env)) or (default_env and env.get(default_env)))
            known = list(KNOWN_MODELS.get(pid, ()))
            known += [m.name for m in athena.config.model_choices() if m.provider == pid and m.name and m.name not in known]
            cards.append({**card, "default_name": provider_default(pid), "has_key": has_key, "known": known,
                          "model_name": running.name if running.provider == pid and running.name else "",
                          "base_url": running.base_url if running.provider == pid and running.base_url else "",
                          **personal.get(pid, {}), "on": pid == chosen})
        legacy = running.provider if configured and running.provider not in TEAM_PROVIDERS else ""
        return {"ta_cards": cards, "ta_chosen": chosen, "ta_legacy": legacy, "ta_dashboard_on": layer.enabled(),
                "ta_yaml_model": "model" in layer.read_base(), "ta_test": setup.model_test(), "ta_brain": athena.brain}

    app.state.team_ai = team_ai  # Settings → Background shows it (web/background.py)

    @app.get("/setup/brain", include_in_schema=False)
    async def setup_brain(request: Request, p: Principal = Depends(admin)) -> RedirectResponse:
        """No longer a setup step: each person connects their own AI; the team's AI is in Settings → Background."""
        if athena.background is None:  # without background work, the team's model is in Settings → Configuration
            return RedirectResponse("/settings/config?s=model", status_code=303)
        q = request.url.query
        return RedirectResponse("/settings/background" + (f"?{q}" if q else "") + "#team-ai", status_code=303)

    @app.post("/setup/model", include_in_schema=False)
    async def setup_model(request: Request, p: Principal = Depends(admin)) -> Response:
        """The provider, model, endpoint and key go into the dashboard's override of athena.yaml (config_layer.py) and
        apply at once; the background mode into Settings → Background's setting."""
        data = await form(request, p)
        provider = data.get("provider", "")
        layer = athena.config_layer
        back = "/settings/background" if athena.background is not None else "/settings/config"
        if data.get("personal_posted"):  # which AI each person may connect with their own account, and which lists show
            try:
                ai_connections.set_team_choices(athena.db, {x: data[f"personal__{x}"] for x in ai_connections.PERSONAL
                                                            if f"personal__{x}" in data}, by=p.id, org_id=athena.config.organization_id)
            except ValueError as e:
                return go(back, str(e))
        if provider and provider not in TEAM_PROVIDERS:
            return go(back, "Claude Code and Codex are each person's own: people connect them in Connect your AI")
        try:
            if provider:  # the provider cards are read-only (and not posted) while dashboard overrides are off
                if not layer.enabled():
                    raise ValueError("Changes to athena.yaml from the console are off: turn on “Overrides athena.yaml” "
                                     "in Settings → Configuration")
                before = layer.effective().model_dump(mode="json")
                changed = layer.save_model(provider=provider, name=data.get(f"name__{provider}", data.get("name", "")),
                                           base_url=data.get("base_url", ""),
                                           api_key=data.get(f"api_key__{provider}", data.get("api_key", "")), by=p.id)
                # An older install's wizard model: the override has it now. Its key is an Admin's, so only they let go of it.
                if athena.db.kv_get("setup", "model") and is_admin(athena.identity, p.id):
                    athena.db.kv_set("setup", "model", None)
                if changed:
                    setup.record_model_test(None)  # a new model hasn't been tested yet
                    athena.db.audit(athena.config.organization_id, p.id, "setup.model_saved", provider=provider,
                                    paths=changed)
                layer.apply_live(athena, before)
            if athena.background is not None and data.get("mode"):
                from ..background import BackgroundError, form_changes

                try:
                    athena.background.update(form_changes(data, full=False), by=p.id)
                except BackgroundError as e:
                    raise ValueError(str(e)) from None
        except (ValueError, SecretBoxError) as e:
            return go(back, str(e), provider=provider)
        if provider:
            setup.mark("model")
        return go(back, done="saved")

    @app.post("/setup/brain/test", include_in_schema=False)
    async def setup_brain_test(request: Request, p: Principal = Depends(admin)) -> Response:
        """One short message through Athena's normal run (logged with its tokens), to prove the model answers."""
        await form(request, p)
        describe = athena.brain.describe()
        started = time.monotonic()
        if not athena.brain.available:
            result = {"ok": False, "summary": f"{describe}: {athena.brain.provider.unavailable_reason}"}
        else:
            try:
                run = await asyncio.wait_for(athena.brain.run(TEST_PROMPT, ctx=ToolContext(origin="onboarding", actor=p.id)), 120)
                answered = run.stop_reason in ("end_turn", "max_tokens") and bool(run.text.strip())
                result = {"ok": answered, "summary": f"{describe} answered in {time.monotonic() - started:.1f} s" if answered
                          else f"{describe} stopped without an answer ({run.stop_reason})"}
            except TimeoutError:
                result = {"ok": False, "summary": f"{describe} didn't answer within 2 minutes"}
            except Exception as e:  # noqa: BLE001  (any failure is the test's answer)
                result = {"ok": False, "summary": forget_known(f"{describe} failed: {type(e).__name__}: {e}")[:300]}
        setup.record_model_test({**result, "at": now().isoformat() + "Z"})
        athena.db.audit(athena.config.organization_id, p.id, "setup.model_tested", ok=result["ok"])
        return RedirectResponse("/settings/background#team-ai" if athena.background is not None else "/settings/config?s=model", status_code=303)

    # ----- 3 · workspace and people ------------------------------------------------------------------

    def people() -> list[dict[str, Any]]:
        out = []
        for u in accounts.list():
            age = accounts.temp_password_age(u) if u.must_change_password else None
            out.append({"user": u, "role_label": ROLE_LABELS.get(u.role, u.role), "level": effective_level(u.role, u.max_level),
                        "waiting": u.must_change_password,
                        "expired": u.must_change_password and accounts.temp_password_expired(u),
                        "age_hours": int(age.total_seconds() // 3600) if age is not None else None})
        return out

    def workspace_page(request: Request, p: Principal, status: int = 200, **ctx: Any) -> HTMLResponse:
        policy = athena.config.policy
        org = athena.db.kv_get("setup", "organization") or {}
        role = request.query_params.get("role") if request.query_params.get("role") in ROLES else "engineer"
        roles = tuple(r for r in ROLES if p.role == "admin" or r != "admin")  # a Lead never makes anyone an Admin
        return render(request, p, "setup_workspace.html", "workspace", status=status, people=people(),
                      admins=len(accounts.admins()), roles=roles, labels=ROLE_LABELS, role=role,
                      yaml_org=setup.yaml_sets_org(), yaml_tz=setup.yaml_sets("timezone"),
                      yaml_l2=setup.yaml_sets_policy("auto_allowed_up_to"), yaml_ack=setup.yaml_sets_policy("auto_acknowledge"),
                      timezones=timezones(), timezone=org.get("timezone") or athena.config.timezone or "UTC",
                      levels=[{"n": n, "what": what, "alone": not athena.policy.needs_human(n)} for n, what in LEVELS],
                      l2_on_own=not athena.policy.needs_human(2), auto_ack=policy.auto_acknowledge,
                      sign_in_url=athena.config.web.public_url.rstrip("/") + "/",
                      people_href=link(request, "/settings/people") or link(request, "/settings/users"),
                      teams_href=link(request, "/settings/teams"), temp_hours=int(accounts.settings().temp_password_hours), **ctx)

    @app.get("/setup/workspace", response_class=HTMLResponse, include_in_schema=False)
    async def setup_workspace(request: Request, p: Principal = Depends(admin)) -> HTMLResponse:
        return workspace_page(request, p)

    @app.post("/setup/organization", include_in_schema=False)
    async def setup_org(request: Request, p: Principal = Depends(admin)) -> Response:
        data = await form(request, p)
        try:
            if not setup.yaml_sets_org():
                setup.save_org(organization_name=data.get("organization_name", ""), team_name=data.get("team_name", ""),
                               timezone=data.get("timezone"), by=p.id)
            if data.get("approvals") == "1":
                setup.save_approvals(templated_on_own=data.get("templated_on_own") == "on",
                                     auto_acknowledge=data.get("auto_acknowledge") == "on", by=p.id)
            athena.apply_setup()
        except ValueError as e:
            return go("/setup/workspace", str(e))
        setup.mark("organization")
        if "users" not in setup.state():
            settle(["users"])
        return go(after("workspace"))

    @app.post("/setup/users", include_in_schema=False)
    async def setup_users(request: Request, p: Principal = Depends(admin)) -> Response:
        """Invite one or more people. Each temporary password is shown once, here, for the admin to hand over."""
        data = await form(request, p)
        emails = split_emails(data.get("emails", "") or data.get("email", ""))
        role = data.get("role", "engineer")
        if not emails:
            return workspace_page(request, p, status=422, invite_error="enter at least one work email", values=data)
        created, failed = [], []
        for email in emails:
            try:
                user, temp = accounts.create(email=email, name=data.get("name", "") if len(emails) == 1 else "", role=role,
                                             by=p.id, source="setup")
            except AccountError as e:
                failed.append({"email": email, "error": str(e)})
                continue
            created.append({"id": user.id, "email": user.email, "name": user.name, "role_label": ROLE_LABELS.get(role, role),
                            "password": temp})
        if created:
            setup.mark("users")
        return workspace_page(request, p, status=200 if created or not failed else 422, created=created, failed=failed,
                              values=data if failed and not created else None)

    # ----- 4 · connections --------------------------------------------------------------------------

    def connections_page(request: Request, p: Principal, **ctx: Any) -> HTMLResponse:
        notice_done(("team_channel", "customer_channel"))
        conns = athena.connectors.all()
        rows = []
        for c in conns:
            test = athena.db.kv_get("connector_test", c.name) or {}
            poll = athena.db.kv_get("connector_poll", c.name) or {}
            bad = test.get("ok") is False or (poll and not poll.get("ok"))
            rows.append({"name": c.name, "type": c.type, "label": connector_label(c), "slug": c.type,
                         "group": "team" if c.type in TEAM_TYPES else "customer" if c.type in CUSTOMER_TYPES else "other",
                         "status": "bad" if bad else "ok" if test.get("ok") or poll.get("ok") else "set",
                         "summary": test.get("summary") or (poll.get("error") if bad else "")})
        which = ctx.pop("which", None) or request.query_params.get("which")
        kind = ctx.pop("chosen", None) or request.query_params.get("type")
        if kind and not which:
            which = "team" if kind in TEAM_TYPES else "customer" if kind in CUSTOMER_TYPES else None
        return render(request, p, "setup_connections.html", "connections", rows=rows, team_types=TEAM_TYPES,
                      customer_types=CUSTOMER_TYPES, store_on=athena.connector_store is not None, which=which, kind=kind,
                      hub=link(request, "/settings/connections"), state=setup.state(), **ctx)

    @app.get("/setup/connections", response_class=HTMLResponse, include_in_schema=False)
    async def setup_connections(request: Request, p: Principal = Depends(admin)) -> HTMLResponse:
        return connections_page(request, p)

    @app.post("/setup/channel/{which}", include_in_schema=False)
    async def setup_channel(which: str, request: Request, p: Principal = Depends(admin)) -> Response:
        if which not in ("team", "customer"):
            raise HTTPException(404)
        step = f"{which}_channel"
        data = await form(request, p)
        types = TEAM_TYPES if which == "team" else CUSTOMER_TYPES
        kind = data.get("type", "")
        if kind not in types:
            return go("/setup/connections", "choose a connector type", which=which)
        if athena.connector_store is None:
            return go("/setup/connections", "turn on `features: {connector_store: true}` in athena.yaml to add connectors here",
                      which=which)
        name = (data.get("name") or kind).strip().lower()
        try:
            settings = parse(kind, data)
            athena.connector_store.create(type=kind, name=name, settings=settings, by=p.id)
            await athena.reload_connector(name)
        except (ValueError, AccountError, SecretBoxError) as e:
            return connections_page(request, p, error=str(e), values=data, chosen=kind, which=which)
        result = await health.test_connector(athena, name) if athena.connectors.get(name) else None
        if result is None or result["ok"] is not False:
            setup.mark(step)
        return connections_page(request, p, tested={"name": name, **(result or {"ok": None, "summary": "saved"})},
                                chosen=kind, which=which)

    # ----- 5 · tools and MCP ---------------------------------------------------------------------------

    def servers() -> list[dict[str, Any]]:
        stored = {s["name"]: s for s in setup.mcp.list()}
        out = []
        for cfg in athena.config.mcp_servers:
            conn = mcp_store.connection(athena, cfg.name)
            levels = sorted({cfg.levels.get(t.name, cfg.level) for t in conn.tools if cfg.allow is None or t.name in cfg.allow}) \
                if conn else []
            out.append({"name": cfg.name, "url": cfg.url, "command": " ".join([cfg.command or "", *cfg.args]).strip(),
                        "level": cfg.level, "levels": levels, "running": conn is not None,
                        "tools": len(conn.tools) if conn else None, "allowed": len(conn.as_tools()) if conn else None,
                        "stored": cfg.name in stored, "headers": stored.get(cfg.name, {}).get("headers", [])})
        return out

    def taken() -> set[str]:
        return {m.name for m in athena.config.mcp_servers} | {s["name"] for s in setup.mcp.list()}

    def tool_rows(infos: list[mcp_store.ToolInfo], cfg: McpServerConfig | None, by_hand: set[str] | None = None) -> list[dict[str, Any]]:
        rows = []
        for t in infos:
            allowed = cfg is None or cfg.allow is None or t.name in cfg.allow
            level = cfg.levels.get(t.name, cfg.level) if cfg is not None else t.suggested
            if not allowed and t.hint == "destructive" and t.name not in cfg.levels:  # nobody chose one yet
                level = t.suggested
            rows.append({**vars(t), "allowed": allowed, "level": level, "was": level, "was_allowed": allowed,
                         "by_hand": t.name in (by_hand or ()), "bulk": False})
        return rows

    def reviewers(level: int) -> int:
        """How many people approve a call at this level."""
        return athena.policy.approvals_required(level) if athena.policy.needs_human(level) else 0

    def server_rows(cfg: McpServerConfig) -> list[dict[str, Any]]:
        """A running server's tools as they are saved. One it has added since is off and starts from its own hints."""
        conn, stored = mcp_store.connection(athena, cfg.name), setup.mcp.get(cfg.name)
        infos = mcp_store.tool_infos(conn.each_tool(), cfg.level, cfg.url) if conn else []
        if stored and cfg.allow is not None:
            fresh = {t.name: t.suggested for t in infos if t.name not in cfg.levels and t.name not in cfg.allow}
            cfg = cfg.model_copy(update={"levels": {**fresh, **cfg.levels}})
        return tool_rows(infos, cfg, mcp_store.set_by_hand(stored, infos) if stored else None)

    async def read_draft(request: Request, rows: list[dict[str, Any]], cfg: McpServerConfig, *,
                         more: bool = False) -> tuple[tool_levels.Draft, bool]:
        """The posted tool table, with the bulk change it asks for applied; and whether to save it now. A bulk change
        that was filled in but not previewed is previewed, never skipped. `more`: saving does more than the table says."""
        raw = await request.form()
        draft = tool_levels.Draft.read(raw, rows, cfg, reviewers=reviewers, more=more)
        to, do, preview = str(raw.get("bulk_to") or ""), raw.get("do"), False
        default = str(raw.get("default_to") or draft.new_default)
        if do == "default" or default != str(draft.new_default):
            draft.set_default(default, str(raw.get("default_for") or "kept"))
            preview = True
        if (do == "bulk" or to) and not draft.error:
            draft.set_many(to, names=str(raw.get("bulk_names") or ""), by_hand_too=bool(raw.get("bulk_by_hand")))
            preview = True
        if preview:
            return draft, False
        draft.asked = draft.must_show()
        return draft, not draft.asked

    def tally(rows: list[dict[str, Any]]) -> dict[str, int]:
        on = [r for r in rows if r["allowed"]]
        needs = [r for r in on if athena.policy.needs_human(r["level"])]
        return {"total": len(rows), "allowed": len(on), "reviewer": sum(1 for r in needs if r["level"] < 5),
                "two": sum(1 for r in on if r["level"] >= 5)}

    def tools_page(request: Request, p: Principal, status: int = 200, draft: tool_levels.Draft | None = None,
                   server: str | None = None, origins: Any = ..., **ctx: Any) -> HTMLResponse:
        """`draft`: a tool table posted but not saved, for `server`, or for the server under review when that is None."""
        def opened(cfg: McpServerConfig, rows: list[dict[str, Any]]) -> str:
            """What this page shows as saved. After an error nothing was shown, so the page keeps the mark it came with."""
            return draft.opened if draft and draft.error and draft.opened else tool_levels.version(cfg, rows)

        q = request.query_params
        runs = "command" if q.get("runs") == "command" else "url"
        preset = MCP_PRESETS.get(q.get("preset", ""))
        review = None
        if q.get("review") == "1" or (draft is not None and server is None):
            found = setup.mcp.pending(p.id)
            if found:
                cfg, infos = found
                rows = draft.rows if draft else tool_rows(infos, None)
                review = {"name": cfg.name, "url": cfg.url, "level": cfg.level, "headers": sorted(cfg.headers), "tools": rows,
                          "tally": tally(rows), "opened": opened(cfg, rows)}
        editing = None
        name = server or q.get("server")
        if name:
            cfg = next((m for m in athena.config.mcp_servers if m.name == name), None)
            if cfg is None:
                raise HTTPException(404, "no such MCP server")
            conn = mcp_store.connection(athena, name)
            rows = draft.rows if draft else server_rows(cfg)
            editing = {"name": name, "url": cfg.url, "stored": setup.mcp.get(name) is not None, "running": conn is not None,
                       "tools": rows, "tally": tally(rows), "level": draft.new_default if draft else cfg.level, "opened": opened(cfg, rows),
                       "origins": cfg.origins if origins is ... else origins}
        snippet = None
        if runs == "command" and q.get("command"):
            cmd_name = re.sub(r"[^a-z0-9_-]", "", (q.get("name") or "").lower())[:40] or "tools"
            args = [a for a in (q.get("args") or "").split() if a]
            lvl = q.get("level", "3")
            snippet = "\n".join(["mcp_servers:", f"  - name: {cmd_name}", f"    command: {json.dumps(q.get('command', '').strip())}",
                                 f"    args: {json.dumps(args)}",
                                 f"    level: {lvl if lvl.isdigit() and int(lvl) <= 5 else 3}",
                                 "    # env: {API_KEY: ${MY_SERVICE_API_KEY}}   # secrets go in .env, referenced like this"])
        return render(request, p, "setup_tools.html", "tools", status=status, servers=servers(), runs=runs, preset=preset,
                      presets=MCP_PRESETS, review=review, editing=editing, snippet=snippet, remote_on=athena.remote_mcp is not None,
                      origin_choices=mcp_store.ORIGIN_CHOICES, draft=draft, changes=draft.changes if draft else None,
                      level_people=[tool_levels.people(reviewers(n)) for n in range(6)], level_reviewers=[reviewers(n) for n in range(6)],
                      may_lower=may_lower(actor_role(athena.identity, p.id)), **ctx)

    @app.get("/setup/tools", response_class=HTMLResponse, include_in_schema=False)
    async def setup_tools(request: Request, p: Principal = Depends(admin)) -> HTMLResponse:
        return tools_page(request, p)

    @app.post("/setup/tools/check", include_in_schema=False)
    async def setup_tools_check(request: Request, p: Principal = Depends(admin)) -> Response:
        """Find tools: connect once and list them. Nothing is added until the admin has reviewed them."""
        data = await form(request, p)
        name, url = data.get("name", "").strip().lower(), data.get("url", "").strip()
        level = int(data["level"]) if data.get("level", "").isdigit() else 3
        try:
            setup.mcp.check(name=name, url=url, level=level, taken=taken())
            auth_value = data.get("authorization", "").strip()
            cfg = McpServerConfig(name=name, url=url, level=level, headers={"Authorization": auth_value} if auth_value else {})
            tools = await mcp_store.probe(cfg)
        except mcp_store.McpStoreError as e:
            return tools_page(request, p, status=422, add_error=str(e), values=data)
        setup.mcp.stash(p.id, cfg, mcp_store.tool_infos(tools, level))
        return RedirectResponse("/setup/tools?review=1#review", status_code=303)

    @app.post("/setup/tools/add", include_in_schema=False)
    async def setup_tools_add(request: Request, p: Principal = Depends(admin)) -> Response:
        await form(request, p)
        found = setup.mcp.pending(p.id)
        if found is None:
            return go("/setup/tools", "that server's tool list expired; find its tools again")
        cfg, infos = found
        draft, save = await read_draft(request, tool_rows(infos, None), cfg, more=True)
        if not save:
            return tools_page(request, p, status=422 if draft.error else 200, draft=draft)
        new = draft.stored()  # the default level was chosen with the URL; the review only sets the tools'
        cfg = cfg.model_copy(update={"allow": new["allow"], "levels": new["levels"]})
        try:
            setup.mcp.add(cfg, by=p.id, taken=taken(), tools=infos, by_hand=new["by_hand"], lost_reviewer=new["lost_reviewer"])
        except mcp_store.McpStoreError as e:
            return go("/setup/tools", str(e), review="1")
        setup.mcp.drop_pending(p.id)
        athena.apply_setup()
        setup.mark("tools")
        try:
            await mcp_store.start(athena, cfg)
        except mcp_store.McpStoreError as e:
            return go("/setup/tools", f"saved {cfg.name}, but {e}")
        return go("/setup/tools", done=f"added:{cfg.name}")

    @app.post("/setup/tools/{name}/tools", include_in_schema=False)
    async def setup_tools_edit(name: str, request: Request, p: Principal = Depends(admin)) -> Response:
        await form(request, p)
        cfg = next((m for m in athena.config.mcp_servers if m.name == name), None)
        conn, stored = mcp_store.connection(athena, name), setup.mcp.get(name)
        if stored is None or cfg is None or conn is None:
            return go("/setup/tools", f"{name} isn't running or wasn't added here")
        # One in athena.yaml may run under this name: its hints say nothing about the stored server's tools. With both a
        # program and an address, the program is what runs.
        same = not conn.cfg.command and conn.cfg.url == stored["url"]
        infos = mcp_store.tool_infos(conn.each_tool(), stored["level"], stored["url"]) if same else None
        raw = await request.form()
        origins: list[str] | None | object = ...  # a form without the "Offered to" boxes leaves them as they were
        if raw.get("origins_shown"):
            picked = [o for o in raw.getlist("origins") if isinstance(o, str)]
            origins = None if set(picked) >= set(mcp_store.ORIGIN_CHOICES) else picked
        moved = origins is not ... and set(origins or mcp_store.ORIGIN_CHOICES) != set(cfg.origins or mcp_store.ORIGIN_CHOICES)
        draft, save = await read_draft(request, server_rows(cfg), cfg, more=moved)
        if not save:
            return tools_page(request, p, status=422 if draft.error else 200, draft=draft, server=name, origins=origins)
        try:
            setup.mcp.set_tools(name, **draft.stored(), by=p.id, origins=origins, tools=infos)
        except mcp_store.McpStoreError as e:
            return go("/setup/tools", str(e), server=name)
        athena.apply_setup()
        cfg = next(m for m in athena.config.mcp_servers if m.name == name)
        mcp_store.retool(athena, cfg)
        return go("/setup/tools", done=f"saved:{name}")

    @app.get("/setup/tools/add", include_in_schema=False)
    @app.get("/setup/tools/{name}/tools", include_in_schema=False)
    async def setup_tools_reload(name: str = "", p: Principal = Depends(admin)) -> Response:
        """A preview is the answer to a POST; opening its address again goes back to the saved tools."""
        return go("/setup/tools", server=name) if name else go("/setup/tools", review="1")

    @app.post("/setup/tools/{name}/start", include_in_schema=False)
    async def setup_tools_start(name: str, request: Request, p: Principal = Depends(admin)) -> Response:
        await form(request, p)
        cfg = next((m for m in athena.config.mcp_servers if m.name == name), None)
        if cfg is None:
            raise HTTPException(404, "no such MCP server")
        try:
            await mcp_store.start(athena, cfg)
        except mcp_store.McpStoreError as e:
            return go("/setup/tools", str(e), server=name)
        return go("/setup/tools", server=name)

    @app.post("/setup/tools/{name}/remove", include_in_schema=False)
    async def setup_tools_remove(name: str, request: Request, p: Principal = Depends(admin)) -> Response:
        await form(request, p)
        if setup.mcp.get(name) is None:
            return go("/setup/tools", f"{name} is set in athena.yaml; remove it there")
        await mcp_store.stop(athena, name)
        setup.mcp.remove(name, by=p.id)
        athena.apply_setup()
        return go("/setup/tools", done=f"removed:{name}")

    @app.get("/setup/tools/claude", response_class=HTMLResponse, include_in_schema=False)
    async def setup_claude(request: Request, p: Principal = Depends(admin)) -> HTMLResponse:
        url = athena.config.web.public_url.rstrip("/") + "/mcp"
        pick = request.query_params.get("client") or "code"
        clients = [{"id": cid, "name": name, "brand": brand, "via": via, "selected": cid == pick,
                    "steps": [{"text": text, "code": code.format(url=url)} for text, code in steps]}
                   for cid, name, brand, via, steps in CLIENTS]
        current = next((c for c in clients if c["selected"]), clients[0])
        provider = athena.remote_mcp
        return render(request, p, "setup_claude.html", "tools", clients=clients, current=current, mcp_url=url,
                      remote_on=provider is not None, connections=provider.connections(p.id) if provider else [],
                      background_href=link(request, "/settings/background"))

    # ----- 6 · first product, and done ------------------------------------------------------------------

    @app.get("/setup/product", response_class=HTMLResponse, include_in_schema=False)
    async def setup_product_page(request: Request, p: Principal = Depends(admin)) -> HTMLResponse:
        notice_done(("product",))
        products = athena.products.all()
        return render(request, p, "setup_product.html", "product", products=products,
                      add_href=link(request, "/projects/new"), onboarding_on=athena.config.feature("product_onboarding"))

    @app.post("/setup/product", include_in_schema=False)
    async def setup_product(request: Request, p: Principal = Depends(admin)) -> Response:
        data = await form(request, p)
        name = data.get("name", "").strip()
        if not name:
            return go("/setup/product", "give the product a name")
        sources = {k: data[k].strip() for k in ("website", "docs", "app") if data.get(k, "").strip()}
        bad = [v for v in sources.values() if not v.startswith(("https://", "http://"))]
        if bad:
            return go("/setup/product", f"{bad[0]} isn't a web address")
        athena.products.sync([name])
        product = athena.products.resolve(name)
        if product is not None and sources:
            from ..db import Product

            with athena.db.session() as s:
                row = s.get(Product, product.id)
                row.settings = {**(row.settings or {}), "sources": {**(row.settings or {}).get("sources", {}), **sources}}
        athena.db.audit(athena.config.organization_id, p.id, "setup.product_added", product=name, sources=sorted(sources))
        setup.mark("product")
        return go(after("product"))

    @app.get("/setup/done", response_class=HTMLResponse, include_in_schema=False)
    async def setup_done(request: Request, p: Principal = Depends(admin)) -> HTMLResponse:
        nxt = setup.next_wizard_step()
        return render(request, p, "setup_done.html", None, complete=setup.complete(), wizard_layout="solo",
                      next_href=f"/setup/{nxt}" if nxt else None, health_href=link(request, "/settings/health"))

    @app.post("/setup/skip/{step}", include_in_schema=False)
    async def setup_skip(step: str, request: Request, p: Principal = Depends(admin)) -> Response:
        """Skip a step (a wizard step, or one of its parts). What's already set up still counts as done."""
        await form(request, p)
        wizard = {w[0]: w[4] for w in WIZARD}
        if step in wizard and step != "account":
            settle(wizard[step])
            return go(after(step))
        if step not in dict(STEPS) or step == "admin":
            raise HTTPException(404)
        settle([step])
        return go(after(OLD_STEPS[step]))

    @app.get("/api/setup", tags=["setup"])
    async def api_setup(p: Principal = Depends(admin)) -> dict[str, Any]:
        """The five steps (id = their page under /setup/), each with its state (null, done or skipped) and its parts."""
        steps = [{"id": w["id"], "label": w["title"], "state": w["state"], "href": w["href"], "parts": w["parts"]}
                 for w in setup.wizard()]
        nxt = setup.next_wizard_step()
        return {"steps": steps, "complete": setup.complete(), "next": nxt, "next_href": f"/setup/{nxt}" if nxt else None}

    # ----- install --------------------------------------------------------------------------------------

    @app.get("/setup/install", response_class=HTMLResponse, include_in_schema=False)
    async def setup_install(request: Request, p: Principal = Depends(admin)) -> HTMLResponse:
        plan = install_plan(dict(request.query_params))
        return render(request, p, "setup_install.html", None, plan=plan, wizard_layout="solo", wizard_title="Install",
                      wizard_badge=None, wizard_steps=[])

    # ----- Health and Test connection ----------------------------------------------------

    @app.get("/settings/health", response_class=HTMLResponse, include_in_schema=False)
    async def health_page(request: Request, p: Principal = Depends(operator)) -> HTMLResponse:
        return page(request, "settings_health.html", p, health=health.collect(athena))

    @app.post("/settings/health/test/{name}", include_in_schema=False)
    async def health_test(name: str, request: Request, p: Principal = Depends(operator)) -> Response:
        data = await form(request, p)
        try:
            await health.test_connector(athena, name, send=data.get("send") == "1")
        except KeyError:
            raise HTTPException(404, "no such connector") from None
        return RedirectResponse("/settings/health#connectors", status_code=303)

    @app.post("/settings/health/check-all", include_in_schema=False)
    async def health_all(request: Request, p: Principal = Depends(operator)) -> Response:
        await form(request, p)
        for c in athena.connectors.all():
            await health.test_connector(athena, c.name)
        await health.check_webhooks(athena)
        return RedirectResponse("/settings/health", status_code=303)

    @app.get("/api/health/details", tags=["health"])
    async def api_health_details(p: Principal = Depends(operator)) -> dict[str, Any]:
        """The Health page as JSON: doctor's checks, every connector's last poll and last test, model and MCP access."""
        return health.collect(athena)

    @app.post("/api/connectors/{name}/test", tags=["health"])
    async def api_test_connector(name: str, payload: dict[str, Any] | None = None, p: Principal = Depends(operator)) -> dict[str, Any]:
        """Test connection: a read-only call that proves the settings work. `{"send": true}` also posts a test message
        where that's the only way to check (incoming webhooks)."""
        try:
            return await health.test_connector(athena, name, send=bool((payload or {}).get("send")))
        except KeyError:
            raise HTTPException(404, "no such connector") from None

    @app.post("/api/health/webhooks", tags=["health"])
    async def api_check_webhooks(p: Principal = Depends(operator)) -> dict[str, Any]:
        return await health.check_webhooks(athena)
