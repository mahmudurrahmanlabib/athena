"""The HTTP API and the web page. A reply streams as server-sent events from the request that sent the message;
the reply runs on its own, so closing the tab does not stop it, and `GET /api/chats/{id}/events` picks it back up."""
from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import hashlib
import hmac
import json
import logging
import mimetypes
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

from . import __version__, athena, athena_auth, product_folders, workspace
from .acp import AgentError, AgentProcess, Agents, Session, choices_of, restrict_models
from .config import Agent, Settings, is_loopback
from .providers import ProviderError, Providers
from .store import Store
from .turns import Turn

log = logging.getLogger("agentwebui")
STATIC = Path(__file__).parent / "static"
COOKIE = "awl_session"
CANCEL_GRACE = 15
OPEN_PATHS = {"/", "/embed", "/preview", "/api/health", "/api/session", "/api/bootstrap", "/api/login", "/manifest.webmanifest",
              "/brand/logo"}
EMBED_MAX_AGE = 300  # seconds an /embed link may live
TEXT_INLINE = 200 * 1024  # a text attachment up to this size goes into a model chat as text
LOGIN_TRIES, LOGIN_WINDOW = 8, 600
# Shown to a model (with the system prompt) and to an agent (before its first prompt), so a reply can use the
# page's picker, images and file cards. RICH_REPLIES=false in .env leaves it out.
RICH_NOTE = """You are talking to a person through AgentWebUI, a chat page that renders Markdown. It also shows:
- A picker. When a short choice from the person really helps, end your reply with a fenced block whose language is \
`choices`, holding JSON: {"question": "…", "type": "single", "options": ["A", "B"]}. Types: single, multi (with \
optional "min"/"max"), confirm, text, scale ("min", "max", "labels"), number ("min", "max", "unit"), date, select \
(a long list), rank. Several at once: {"questions": [ … ]}. Their answer comes back as their next message.
- Images: Markdown ![alt](url). {files}
- Files to download: a fenced block whose language is `file` with a name, like ```file name="report.csv", holding \
the file's text."""
AGENT_FILES = "A path to a file in your working folder works as well, so after you create an image, chart or \
document, show it with ![name](path) or offer it with [name](path)."

SETTINGS = web.AppKey("settings", Settings)
STORE = web.AppKey("store", Store)
TEMP = web.AppKey("temp", Store)
PROVIDERS = web.AppKey("providers", Providers)
AGENTS = web.AppKey("agents", Agents)
TURNS = web.AppKey("turns", dict)
TOKEN = web.AppKey("token", str)
HTTP = web.AppKey("http", aiohttp.ClientSession)
LOGINS = web.AppKey("logins", dict)
ASSETS = web.AppKey("assets", str)
EMBEDS = web.AppKey("embeds", dict)  # nonce → expiry of every /embed link already used
PAGE_POLICY = web.AppKey("page_policy", str)  # the script policy for this app's pages (_page_policy)
OPTION_SESSIONS = web.AppKey("option_sessions", dict)  # (agent, person) → (session id, opened at): agent_options
OPTION_LOCKS = web.AppKey("option_locks", dict)  # (agent, person) → the lock that keeps two asks from opening two
OPTIONS_REFRESH_SECONDS = 10  # one new session per person and agent at most this often; sooner asks get the last menu


def create_app(settings: Settings) -> web.Application:
    app = web.Application(middlewares=[guard], client_max_size=(settings.upload_mb * 4 // 3 + 2) * 1024 * 1024)
    app[SETTINGS] = settings
    app[STORE] = Store(settings.data_dir / "chats.db")
    app[TEMP] = Store(":memory:")  # temporary chats: never written to disk, gone on restart
    app[AGENTS] = Agents(settings.agents, settings.agent_idle_minutes)
    def saved(agent_id: str, options: list[dict[str, Any]]) -> None:  # a session told its menu: kept when it's everyone's
        if athena.shared_menu(app, agent_id):
            app[STORE].set_agent_options(agent_id, options)

    for process in app[AGENTS].processes.values():
        process.on_options = saved
    for agent in settings.agents:
        # Options cached before AGENT_<ID>_MODELS changed still list the old models; everything cached after this
        # comes from a session, which applies the list itself.
        cached = app[STORE].agent_options(agent.id)
        if agent.models and cached is not None:
            app[STORE].set_agent_options(agent.id, restrict_models(cached, agent.models))
    app[TURNS] = {}
    app[OPTION_SESSIONS] = {}
    app[OPTION_LOCKS] = {}
    app[LOGINS] = {}
    app[EMBEDS] = {}
    app[TOKEN] = session_token(settings) if settings.password and not athena_auth.enabled(settings) else ""
    app[ASSETS] = _assets_version()
    app[PAGE_POLICY] = _page_policy(settings)
    app.cleanup_ctx.append(_lifetime)
    app.on_response_prepare.append(_revalidate_assets)
    app.on_response_prepare.append(_frame_policy)
    app.add_routes([
        web.get("/", index),
        web.get("/embed", embed),
        web.get("/preview", code_preview),
        web.get("/manifest.webmanifest", manifest),
        web.get("/brand/logo", brand_logo),
        web.get("/api/health", health),
        web.get("/api/session", session_state),
        web.get("/api/bootstrap", bootstrap),
        web.post("/api/login", login),
        web.post("/api/logout", logout),
        web.get("/api/config", config),
        web.get("/api/agents/{id}/options", agent_options),
        web.get("/api/chats", list_chats),
        web.post("/api/chats", create_chat),
        web.get("/api/chats/{id}", get_chat),
        web.patch("/api/chats/{id}", update_chat),
        web.delete("/api/chats/{id}", delete_chat),
        web.post("/api/chats/{id}/clone", clone_chat),
        web.put("/api/chats/{id}/shares", share_chat),
        web.post("/api/chats/{id}/leave", leave_chat),
        web.get("/api/search", search),
        web.post("/api/search", search),
        web.post("/api/chats/{id}/messages", send_message),
        web.post("/api/chats/{id}/retry", retry_reply),
        web.post("/api/chats/{id}/version", show_version),
        web.post("/api/chats/{id}/mode", set_mode),
        web.post("/api/chats/{id}/config", set_config),
        web.get("/api/chats/{id}/events", follow_chat),
        web.post("/api/chats/{id}/cancel", cancel_chat),
        web.post("/api/chats/{id}/permissions/{question}", answer_permission),
        web.get("/api/chats/{id}/local", chat_local_file),
        web.post("/api/files", upload_file),
        web.get("/api/files/{id}", get_file),
        web.get("/api/projects", list_projects),
        web.post("/api/projects", save_project),
        web.patch("/api/projects/{id}", save_project),
        web.delete("/api/projects/{id}", delete_project),
        web.get("/api/fs/roots", fs_roots),
        web.get("/api/fs/products", fs_products),
        web.get("/api/fs/list", fs_list),
        web.get("/api/fs/read", fs_read),
        web.get("/api/fs/raw", fs_raw),
        web.post("/api/fs/write", fs_write),
        web.post("/api/fs/upload", fs_upload),
        web.post("/api/fs/mkdir", fs_mkdir),
        web.post("/api/fs/rename", fs_rename),
        web.post("/api/fs/delete", fs_delete),
        web.get("/api/fs/find", fs_find),
        web.get("/api/fs/grep", fs_grep),
        web.get("/api/git/status", git_status),
        web.get("/api/git/diff", git_diff),
        web.get("/api/git/log", git_log),
        web.get("/api/git/branches", git_branches),
        web.post("/api/git/commit", git_commit),
        web.post("/api/git/switch", git_switch),
        web.post("/api/git/sync", git_sync),
        web.post("/api/git/init", git_init),
        web.post("/api/git/clone", git_clone),
        web.static(f"/assets/{app[ASSETS]}", STATIC),
        web.static("/assets", STATIC),
    ])
    athena.setup(app, settings)
    for agent in settings.agents:  # Athena's menu is each person's own: a shared one saved earlier is never shown
        if not athena.shared_menu(app, agent.id):
            app[STORE].forget_agent_options(agent.id)
    athena_auth.setup(app, settings)  # AUTH_MODE=athena
    product_folders.setup(app, settings)  # a folder for each of Athena's products (PRODUCTS_DIR)
    return app


async def _lifetime(app: web.Application):
    http = aiohttp.ClientSession()
    app[HTTP] = http
    app[PROVIDERS] = Providers(app[SETTINGS].providers, http)
    app[PROVIDERS].locality.start()  # in the background: no page waits for these checks
    app[AGENTS].start_reaper()
    yield
    for turn in list(app[TURNS].values()):
        if turn.task:
            turn.task.cancel()
    await asyncio.gather(*(t.task for t in app[TURNS].values() if t.task), return_exceptions=True)
    await app[AGENTS].close()
    await app[PROVIDERS].locality.close()
    await http.close()
    app[STORE].close()
    app[TEMP].close()


def _assets_version(root: Path | None = None) -> str:
    """Changes whenever a client file does. The page loads the client from /assets/<version>/, so after an update
    no browser can reuse a module it cached from the old one. Taken from each file's contents, not its time: a deploy
    unpacks every file afresh, and a deploy that changed no client file keeps every browser's copy."""
    root = root or STATIC
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_file():
            digest.update(f"{path.relative_to(root).as_posix()}:{hashlib.sha256(path.read_bytes()).hexdigest()}\n".encode())
    return digest.hexdigest()[:12]


async def _revalidate_assets(request: web.Request, response: web.StreamResponse) -> None:
    """Files under /assets/<version>/ never change (an update gets a new version), so browsers and a CDN keep them
    for good: no round trip per module on every load, which on a slow or distant link is most of the wait. Anything
    else under /assets/ is checked each time (a cheap 304), so an update never mixes old and new modules."""
    if request.path.startswith(f"/assets/{request.app[ASSETS]}/") and response.status == 200:
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    elif request.path.startswith("/assets/"):
        response.headers.setdefault("Cache-Control", "no-cache")


def _inline_script_hash() -> str:
    """The hash of index.html's one inline script (the theme, before the first paint), taken from the file itself so
    an edit to that script can never silently fall outside the policy."""
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    scripts = re.findall(r"<script>(.*?)</script>", page, flags=re.DOTALL)
    if len(scripts) != 1:
        raise RuntimeError(f"index.html should have exactly one inline script, found {len(scripts)}")
    return "sha256-" + base64.b64encode(hashlib.sha256(scripts[0].encode("utf-8")).digest()).decode("ascii")


def _page_policy(settings: Settings) -> str:
    """What this app's pages may load and run: only its own scripts, so text in a reply, a shared chat or a file can't
    run as script even if it ever got into the page. Images may come from any https site (a reply's image from
    another site loads when the person clicks it, markdown.js). Fonts may come from Google Fonts, which Settings ·
    Appearance offers (prefs.js). The Athena tab frames the console (ATHENA_CONSOLE_URL)."""
    console = urlsplit(settings.athena_console_url) if settings.athena_console_url else None
    frames = " ".join(("'self'", f"{console.scheme}://{console.netloc}" if console and console.netloc else "")).strip()
    return "; ".join((
        "default-src 'self'",
        f"script-src 'self' '{_inline_script_hash()}'",
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
        "font-src 'self' https://fonts.gstatic.com",
        "img-src 'self' data: blob: https:",
        "media-src 'self' blob: data:",
        "connect-src 'self'",
        f"frame-src {frames}",
        "object-src 'none'",
        "base-uri 'none'",
        "form-action 'self'",
    ))


async def _frame_policy(request: web.Request, response: web.StreamResponse) -> None:
    """Only this server, and the pages in FRAME_ANCESTORS, may show these pages in a frame. A page gets the script
    policy too, unless its handler set a stricter one of its own (a file served from a chat, _send_file)."""
    rule = " ".join(("frame-ancestors", "'self'", *request.app[SETTINGS].frame_ancestors))
    policy = response.headers.get("Content-Security-Policy")
    if not policy and response.content_type == "text/html":
        policy = request.app[PAGE_POLICY]
    response.headers["Content-Security-Policy"] = f"{policy}; {rule}" if policy else rule


def _cookie_options(request: web.Request) -> dict[str, Any]:
    """Strict by default. A page that may be framed by another site needs SameSite=None, which needs Secure."""
    if request.app[SETTINGS].frame_ancestors:
        return {"httponly": True, "samesite": "None", "secure": True}
    return {"httponly": True, "samesite": "Strict", "secure": _secure(request)}


def embed_link_token(secret: str, now: float | None = None, nonce: str | None = None) -> str:
    """A one-time sign-in link's token, as a framing page makes it: base64url JSON {exp, nonce}, a dot, then the
    hex HMAC-SHA256 of that text with EMBED_SECRET. Here for the tests and for anyone writing the other side."""
    payload = json.dumps({"exp": int((now or time.time()) + 60), "nonce": nonce or secrets.token_hex(16)})
    text = base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")
    return f"{text}.{hmac.new(secret.encode(), text.encode(), hashlib.sha256).hexdigest()}"


async def embed(request: web.Request) -> web.Response:
    """Sign the browser in from a one-time link (`/embed?token=…`) that a page framing this one made with
    EMBED_SECRET, then open the app. Each link works once and for at most five minutes."""
    settings = request.app[SETTINGS]
    if not settings.embed_secret:
        return _error(404, "this server has no EMBED_SECRET")
    text, _, signature = request.query.get("token", "").partition(".")
    expected = hmac.new(settings.embed_secret.encode(), text.encode(), hashlib.sha256).hexdigest()
    if not text or not hmac.compare_digest(signature, expected):
        return _error(401, "this link is not valid")
    try:
        claims = json.loads(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)))
        expires, nonce = int(claims["exp"]), str(claims["nonce"])
    except (ValueError, KeyError, TypeError, binascii.Error):
        return _error(401, "this link is not valid")
    now = time.time()
    used = request.app[EMBEDS]
    for old in [n for n, e in used.items() if e < now]:
        del used[old]
    if expires < now or expires > now + EMBED_MAX_AGE or nonce in used:
        return _error(401, "this link has expired; open the chat again")
    used[nonce] = expires
    response = web.Response(status=302, headers={"Location": "/", "Cache-Control": "no-store"})
    response.set_cookie(COOKIE, request.app[TOKEN], max_age=60 * 60 * 24 * 30, **_cookie_options(request))
    return response


def session_token(settings: Settings) -> str:
    """The cookie value: an HMAC of the password with a key kept in the data folder. Changing the password signs
    every browser out."""
    key_file = settings.data_dir / "secret.key"
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    if not key_file.exists():
        key_file.write_bytes(secrets.token_bytes(32))
        os.chmod(key_file, 0o600)
    return hmac.new(key_file.read_bytes(), settings.password.encode(), hashlib.sha256).hexdigest()


def _secure(request: web.Request) -> bool:
    """HTTPS, as the browser sees it. Behind a proxy (TRUST_PROXY=true), the proxy says so."""
    if request.app[SETTINGS].trust_proxy:
        return request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip() == "https" or request.secure
    return request.secure


def _client_ip(request: web.Request) -> str:
    if request.app[SETTINGS].trust_proxy and request.headers.get("X-Forwarded-For"):
        return request.headers["X-Forwarded-For"].split(",")[0].strip()
    return request.remote or ""


@web.middleware
async def guard(request: web.Request, handler):
    settings = request.app[SETTINGS]
    if not settings.protected and not is_loopback(request.host.rsplit(":", 1)[0].strip("[]")):
        # Without a password only this machine may talk to us; this also refuses DNS-rebinding pages.
        return _error(403, "this server only answers on localhost")
    if request.method not in ("GET", "HEAD"):
        origin = request.headers.get("Origin")
        if origin and origin.split("://", 1)[-1] != request.host:
            return _error(403, "cross-site request refused")
        if request.can_read_body and request.content_type != "application/json":
            return _error(415, "send JSON")
    if athena_auth.enabled(settings):
        refused = await athena_auth.guard(request, OPEN_PATHS)
        if refused is not None:
            return refused
    elif settings.password and request.path not in OPEN_PATHS and not request.path.startswith("/assets/"):
        if not hmac.compare_digest(request.cookies.get(COOKIE, ""), request.app[TOKEN]):
            return _error(401, "sign in first")
    try:
        return await handler(request)
    except workspace.WorkspaceError as exc:
        return _error(exc.status, str(exc))


def _error(status: int, message: str) -> web.Response:
    return web.json_response({"error": message}, status=status)


async def _body(request: web.Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except ValueError:
        raise web.HTTPBadRequest(text=json.dumps({"error": "invalid JSON"}), content_type="application/json") from None
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text=json.dumps({"error": "expected an object"}), content_type="application/json")
    return body


def _store(app: web.Application, chat_id: str) -> Store:
    return app[TEMP] if chat_id.startswith("t") else app[STORE]


async def _chat_for(request: web.Request, *, own: bool = True) -> dict[str, Any]:
    """The chat in the path, when this person may use it. Athena (AUTH_MODE=athena): a chat is its owner's; the people
    it is shared with may read it (`own=False`: open it, follow a reply, see its files, make their own copy), and
    nobody else learns it exists. One shared PASSWORD (or none) is one person, who has every chat."""
    chat_id = request.match_info["id"]
    store = _store(request.app, chat_id)
    chat = store.get_chat(chat_id)
    person = await athena.person_id(request)
    if chat is None or not store.may_read(chat, person):
        raise web.HTTPNotFound(text=json.dumps({"error": "no such chat"}), content_type="application/json")
    if own and person is not None and chat["owner"] != person:
        raise web.HTTPForbidden(text=json.dumps({"error": "this chat was shared with you to read: make a copy to "
                                                 "continue it", "code": "shared_read_only"}),
                                content_type="application/json")
    return chat


async def index(request: web.Request) -> web.Response:
    """The page, with the brand name in its title and the theme color set before the first paint. With BRAND_LOGO set,
    the page is marked so the client shows that logo instead of the one in each theme's ink."""
    settings = request.app[SETTINGS]
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    page = page.replace("<title>AgentWebUI</title>", f"<title>{_html(settings.brand_name)}</title>")
    if settings.brand_logo:
        page = page.replace('<html lang="en" class="app">', '<html lang="en" class="app" data-own-logo>')
    page = page.replace('"/assets/', f'"/assets/{request.app[ASSETS]}/')
    # Every module up front, fetched in parallel, instead of one wave of imports after another.
    preload = "".join(f'<link rel="modulepreload" href="/assets/{request.app[ASSETS]}/{path.relative_to(STATIC).as_posix()}">'
                      for path in sorted([*STATIC.glob("js/*.js"), *STATIC.glob("vendor/*.js")]))
    page = page.replace("</head>", preload + "</head>", 1)
    return web.Response(text=page, content_type="text/html", headers={"Cache-Control": "no-cache"})


def _html(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


# A reply's HTML or SVG code, previewed with its own scripts running. The app's pages allow only the app's scripts, and
# a frame written from inside the page (srcdoc) would inherit that, so the preview is this separate page instead: the
# chat sends it the code once it loads (messages.js Code). It is sandboxed by its own header as well as by the frame,
# so whatever the code does, it runs in an origin of its own, never in the app's.
PREVIEW_PAGE = """<!doctype html><meta charset="utf-8"><script>
addEventListener('message', function show(e) {
  if (e.source !== parent || typeof e.data !== 'string') return;
  removeEventListener('message', show);
  document.open(); document.write(e.data); document.close();
});
</script>"""


async def code_preview(request: web.Request) -> web.Response:
    return web.Response(text=PREVIEW_PAGE, content_type="text/html", headers={
        "Content-Security-Policy": "sandbox allow-scripts; default-src * data: blob: 'unsafe-inline' 'unsafe-eval'",
        "X-Content-Type-Options": "nosniff", "Cache-Control": "no-cache"})


async def manifest(request: web.Request) -> web.Response:
    """Lets a phone or desktop install the VPS address as an app, under the brand's name and logo."""
    settings = request.app[SETTINGS]
    icons = [{"src": "/brand/logo", "sizes": "any", "type": _logo_type(settings)}] if settings.brand_logo else [
        {"src": "/assets/brand/icon-192.png", "sizes": "192x192", "type": "image/png"},
        {"src": "/assets/brand/icon-512.png", "sizes": "512x512", "type": "image/png"},
        {"src": "/assets/brand/maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        {"src": "/brand/logo", "sizes": "any", "type": "image/svg+xml"}]
    return web.json_response({
        "name": settings.brand_name, "short_name": settings.brand_name[:12], "start_url": "/", "display": "standalone",
        "background_color": "#111114", "theme_color": "#111114", "icons": icons},
        content_type="application/manifest+json")


def _logo_type(settings: Settings) -> str:
    return mimetypes.guess_type(settings.brand_logo)[0] or "image/svg+xml" if settings.brand_logo else "image/svg+xml"


async def brand_logo(request: web.Request) -> web.StreamResponse:
    settings = request.app[SETTINGS]
    if settings.brand_logo.startswith(("http://", "https://")):
        raise web.HTTPFound(settings.brand_logo)
    path = Path(os.path.expanduser(settings.brand_logo)) if settings.brand_logo else STATIC / "logo.svg"
    if not path.is_file():
        path = STATIC / "logo.svg"
    return web.FileResponse(path, headers={"Cache-Control": "max-age=3600"})


async def health(request: web.Request) -> web.Response:
    return web.json_response({"status": "ok", "version": __version__})


async def session_state(request: web.Request) -> web.Response:
    if athena_auth.enabled(request.app[SETTINGS]):
        return await athena_auth.session_state(request)
    return web.json_response(_password_session(request))


def _password_session(request: web.Request) -> dict[str, Any]:
    token = request.app[TOKEN]
    signed_in = not token or hmac.compare_digest(request.cookies.get(COOKIE, ""), token)
    return {"password_required": bool(token), "email_required": bool(request.app[SETTINGS].login_email), "signed_in": signed_in}


async def bootstrap(request: web.Request) -> web.Response:
    """Everything the page needs to open, in one request instead of four one after another (each is about a second
    on a distant link): the sign-in state, then, once signed in, the config, the person's chats and the projects.
    Signed out, or while a new password is due, it is only the sign-in state, as GET /api/session gives it. Never
    cached: it is one person's."""
    settings = request.app[SETTINGS]
    if athena_auth.enabled(settings):
        try:
            session = athena_auth._public(await athena_auth.session_of(request, athena_auth.token_of(request)), settings)
        except (aiohttp.ClientError, TimeoutError) as exc:
            return athena_auth._unreachable(exc)
    else:
        session = _password_session(request)
    if not session["signed_in"] or session.get("must_change_password"):
        return web.json_response({"session": session}, headers={"Cache-Control": "no-store"})
    person = await athena.person_id(request)
    chats = _chats(request.app, person)
    return web.json_response({"session": session, "config": await _config(request), "chats": chats,
                              "chats_etag": _chats_etag(person, chats), "projects": _projects(request)},
                             headers={"Cache-Control": "no-store"})


async def login(request: web.Request) -> web.Response:
    """Sign in with PASSWORD (and LOGIN_EMAIL when set). Each address gets a few tries per ten minutes, so a guesser
    can't keep going."""
    settings = request.app[SETTINGS]
    if athena_auth.enabled(settings):
        return await athena_auth.login(request)
    tries = request.app[LOGINS]
    ip, now = _client_ip(request), time.monotonic()
    recent = [t for t in tries.get(ip, []) if now - t < LOGIN_WINDOW]
    if len(recent) >= LOGIN_TRIES:
        return _error(429, "too many wrong passwords; wait ten minutes")
    body = await _body(request)
    # Both are compared every time, so a wrong email takes as long as a wrong password.
    email_ok = hmac.compare_digest(str(body.get("email", "")).strip().lower().encode(), settings.login_email.encode())
    password_ok = bool(settings.password) and hmac.compare_digest(str(body.get("password", "")).encode(),
                                                                  settings.password.encode())
    if not (email_ok and password_ok):
        tries[ip] = [*recent, now]
        await asyncio.sleep(1)
        return _error(401, "wrong email or password" if settings.login_email else "wrong password")
    tries.pop(ip, None)
    response = web.json_response({"signed_in": True})
    response.set_cookie(COOKIE, request.app[TOKEN], max_age=60 * 60 * 24 * 30, **_cookie_options(request))
    return response


async def logout(request: web.Request) -> web.Response:
    if athena_auth.enabled(request.app[SETTINGS]):
        return await athena_auth.logout(request)
    response = web.json_response({"signed_in": False})
    response.del_cookie(COOKIE, **_cookie_options(request))
    return response


async def config(request: web.Request) -> web.Response:
    if request.query.get("refresh"):
        request.app[PROVIDERS].forget()
    return web.json_response(await _config(request))


async def _config(request: web.Request) -> dict[str, Any]:
    settings = request.app[SETTINGS]
    agents = request.app[AGENTS]
    store = request.app[STORE]
    person = await athena.person_id(request)
    usable = [a for a in settings.agents if await _usable(request, a)]
    return {
        "models": await request.app[PROVIDERS].models(),
        "providers": await request.app[PROVIDERS].summary(),
        "agents": [{"id": a.id, "name": a.name, "cwd": a.cwd, "command": " ".join(a.command), "model": a.model,
                    "running": bool((process := agents.get(a.id, person)) and process.running),
                    "options": store.agent_options(a.id) if athena.shared_menu(request.app, a.id) else None}
                   for a in usable],
        "workspace": settings.workspace,
        "roots": workspace.roots(settings),
        "user_name": settings.user_name,
        "password": bool(settings.password),
        "system_prompt": bool(settings.system_prompt),
        "rich_replies": settings.rich_replies,
        "upload_mb": settings.upload_mb,
        "webhook": bool(settings.notify_webhook),
        "brand": {"name": settings.brand_name, "logo": "/brand/logo", "greeting": settings.brand_greeting,
                  "accent": settings.brand_accent, "theme": settings.brand_theme},
        "lock_model": settings.lock_model,
        "lock_folder": settings.lock_folder,
        "athena": athena.client_config(settings),
        "product_folders": bool(settings.products_dir),  # each of Athena's products has a folder (product_folders.py)
        "version": __version__,
    }


async def agent_options(request: web.Request) -> web.Response:
    """What an agent offers (models, effort, toggles). From the cache, or by starting it once and asking."""
    settings = request.app[SETTINGS]
    agent = settings.agent(request.match_info["id"])
    if agent is None or not await _usable(request, agent):
        return _error(404, "no such agent")
    store = request.app[STORE]
    key = await athena.options_key(request, agent.id)
    age = store.agent_options_age(key) if key is not None else None
    fresh = key is not None and (athena.shared_menu(request.app, agent.id)
                                 or (age is not None and age < athena.PERSON_MENU_SECONDS))
    cached = store.agent_options(key) if fresh else None
    if cached is not None and not request.query.get("refresh"):
        return web.json_response({"options": cached})
    person = await athena.person_id(request)
    process = request.app[AGENTS].get(agent.id, person)
    if process is None:
        return _error(404, "no such agent")
    # Each ask used to open a session that nobody closed. Now each person has one menu session per agent, which a new
    # one replaces, so the menu is current (Athena's says which of the person's AI is connected). A refresh within
    # OPTIONS_REFRESH_SECONDS of the last one opened gets that session's menu instead of opening another.
    slot = (agent.id, person or "")
    async with request.app[OPTION_LOCKS].setdefault(slot, asyncio.Lock()):
        held = request.app[OPTION_SESSIONS].get(slot)
        session = process.sessions.get(held[0]) if held else None
        recent = session is not None and time.monotonic() - held[1] < OPTIONS_REFRESH_SECONDS
        if not (recent and request.query.get("refresh")):
            _own_folder(process.spec.cwd)
            try:
                session_id, session, _ = await process.open(
                    process.spec.cwd if os.path.isdir(process.spec.cwd) else settings.workspace,
                    meta=await athena.person_meta(request, agent.id))
            except AgentError as exc:
                return _error(502, str(exc))
            if held and held[0] != session_id:
                process.forget(held[0])
            request.app[OPTION_SESSIONS][slot] = (session_id, time.monotonic())
    options = session.config or []
    if key is not None:
        store.set_agent_options(key, options)
    return web.json_response({"options": options})


def _live(app: web.Application, chat: dict[str, Any], person: str | None = None,
          shared_with: list[str] | None = None) -> dict[str, Any]:
    """A chat as the page gets it. `mine`: this person owns it (else it was shared with them to read); its owner
    also gets `shared_with`, the people it is shared with (read here unless the caller already has it)."""
    turn = app[TURNS].get(chat["id"])
    mine = person is None or chat.get("owner") == person
    out = {**chat, "running": turn is not None, "waiting": bool(turn and turn.waiting),
           "temporary": chat["id"].startswith("t"), "mine": mine}
    if mine and person is not None and not out["temporary"]:
        out["shared_with"] = app[STORE].shares(chat["id"]) if shared_with is None else shared_with
    return out


def _live_all(app: web.Application, chats: list[dict[str, Any]], person: str | None) -> list[dict[str, Any]]:
    """Many chats as the page gets them, with whom each is shared read in one query rather than one per chat."""
    shares = app[STORE].shares_for([c["id"] for c in chats if c.get("owner") == person]) if person is not None else {}
    return [_live(app, chat, person, shares.get(chat["id"], [])) for chat in chats]


def _chats(app: web.Application, person: str | None) -> list[dict[str, Any]]:
    return _live_all(app, app[STORE].list_chats(person), person)


def _chats_etag(person: str | None, chats: list[dict[str, Any]]) -> str:
    """A tag for exactly this list as this person gets it: a rename, a new message, a share or a reply starting or
    ending changes it. Taken from the list itself, so no change can slip past it."""
    digest = hashlib.sha256(f"{person or ''}\n".encode())
    digest.update(json.dumps(chats, sort_keys=True, default=str).encode())
    return f'"{digest.hexdigest()[:32]}"'


def _matches(request: web.Request, etag: str) -> bool:
    """If-None-Match names this tag. A proxy that compresses the answer (nginx, Cloudflare) hands the browser a weak
    W/ copy of it, which the browser sends back."""
    sent = request.headers.get("If-None-Match", "")
    return any(tag.strip().removeprefix("W/") in (etag, "*") for tag in sent.split(",")) if sent else False


async def list_chats(request: web.Request) -> web.Response:
    """The person's chats. The page asks every 15 seconds with the tag it last got, and while nothing changed the
    answer is an empty 304 instead of the whole list again."""
    person = await athena.person_id(request)
    chats = _chats(request.app, person)
    etag = _chats_etag(person, chats)
    headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
    if _matches(request, etag):
        return web.Response(status=304, headers=headers)
    return web.json_response(chats, headers=headers)


async def search(request: web.Request) -> web.Response:
    """Your chats by title and text. The palette asks with POST: it sends what someone types there, often a customer's
    name, and an address ends up in a proxy's log."""
    query = request.query.get("q", "")
    if request.method == "POST":
        body = await _body(request)
        query = body.get("q", "")
    query = query[:200] if isinstance(query, str) else ""
    person = await athena.person_id(request)
    return web.json_response(_live_all(request.app, request.app[STORE].search(query, person=person), person))


def _model_params(raw: Any) -> dict[str, Any]:
    """The per-chat settings of a model chat: temperature, maximum reply length and instructions."""
    out: dict[str, Any] = {}
    if not isinstance(raw, dict):
        return out
    if isinstance(raw.get("temperature"), (int, float)) and 0 <= raw["temperature"] <= 2:
        out["temperature"] = round(float(raw["temperature"]), 2)
    if isinstance(raw.get("max_tokens"), int) and 1 <= raw["max_tokens"] <= 1_000_000:
        out["max_tokens"] = raw["max_tokens"]
    if isinstance(raw.get("instructions"), str) and raw["instructions"].strip():
        out["instructions"] = raw["instructions"].strip()[:8000]
    return out


async def create_chat(request: web.Request) -> web.Response:
    settings = request.app[SETTINGS]
    store = request.app[STORE]
    body = await _body(request)
    kind, _, target = str(body.get("target", "")).partition(":")
    project_id = str(body.get("project_id") or "")
    project = store.get_project(project_id) if project_id else None
    if project_id and project is None:
        return _error(422, "no such product")
    cwd, chat_config = "", {}
    if kind == "model":
        provider_id, _, model = target.partition("/")
        if settings.provider(provider_id) is None or not model:
            return _error(422, f"unknown model {target!r}")
        chat_config = _model_params(body.get("config"))
    elif kind == "agent":
        agent = settings.agent(target)
        if agent is None or not await _usable(request, agent):
            return _error(422, f"unknown agent {target!r}")
        if agent.per_person:  # its folder is the person's own: /work/people/{person}
            agent = agent.for_person(await athena.person_id(request) or "")
            _own_folder(agent.cwd)
        chosen = None if settings.lock_folder else body.get("cwd") or (project and project["folder"])
        cwd = os.path.expanduser(str(chosen or agent.cwd))
        if own := _product_home(request.app, project):  # Athena: a product's chats work in its folder
            if not _within(cwd, own):
                cwd = own
            if product_folders.near(settings, Path(own)):
                with contextlib.suppress(OSError):
                    Path(own).mkdir(parents=True, exist_ok=True)
        if not os.path.isdir(cwd):
            return _error(422, f"{cwd} is not a folder")
        cwd = str(Path(cwd).resolve())
        if not settings.allowed(cwd):
            return _error(403, f"{cwd} is outside the folders this server shares (FILES_ROOTS)")
        await _may(request, cwd)
        raw = body.get("config")
        chat_config = {str(k): v for k, v in raw.items() if isinstance(v, (str, bool))} if isinstance(raw, dict) else {}
        if settings.lock_model:
            chat_config = {k: v for k, v in chat_config.items() if not _is_model_option(store.agent_options(agent.id), k)}
        if agent.model and "model" not in chat_config:
            chat_config["model"] = agent.model
    else:
        return _error(422, "target must be model:<provider>/<model> or agent:<id>")
    temporary = bool(body.get("temporary"))
    person = await athena.person_id(request)
    chat = (request.app[TEMP] if temporary else store).create_chat(
        kind, target, cwd, str(body.get("title") or "")[:200], chat_config, project_id, "t" if temporary else "",
        owner=person or "")
    return web.json_response(_live(request.app, chat, person), status=201)


async def _usable(request: web.Request, agent: Agent) -> bool:
    """Whether the signed-in person sees and may use this agent (AGENT_<ID>_PEOPLE)."""
    if not agent.people:
        return True
    return agent.allows(await athena.person_id(request), await athena.person_email(request))


def _own_folder(cwd: str) -> None:
    """A per-person agent's folder (AGENT_<ID>_CWD with {person}) is made the first time its person needs it."""
    if cwd and not os.path.isdir(cwd):
        with contextlib.suppress(OSError):
            Path(cwd).mkdir(parents=True, exist_ok=True)


def _process(app: web.Application, chat: dict[str, Any]) -> AgentProcess | None:
    """The process that runs an agent chat: for an agent per person, its owner's own."""
    if chat["kind"] != "agent":
        return None
    return app[AGENTS].get(chat["target"], chat.get("owner") or None)


async def _may_use(request: web.Request, chat: dict[str, Any]) -> None:
    """Refuse a message to an agent this person may no longer use (taken off AGENT_<ID>_PEOPLE)."""
    agent = request.app[SETTINGS].agent(chat["target"]) if chat["kind"] == "agent" else None
    if agent is not None and not await _usable(request, agent):
        raise web.HTTPForbidden(text=json.dumps({"error": f"{agent.name} isn't available to you"}),
                                content_type="application/json")


def _product_home(app: web.Application, project: dict[str, Any] | None) -> str:
    """Athena: the folder a product's chats work in, when the chat project stands for one of Athena's products
    (config.athena_product): the project's folder, else the product's own (product_folders.py). "" otherwise."""
    if not project or not (project.get("config") or {}).get("athena_product"):
        return ""
    folder = project["folder"] or product_folders.folder_of(app[STORE], project)
    return str(Path(os.path.expanduser(folder)).resolve()) if folder else ""


def _within(path: str, folder: str) -> bool:
    resolved, top = Path(path).resolve(), Path(folder).resolve()
    return resolved == top or top in resolved.parents


def _is_model_option(options: list[dict[str, Any]] | None, option_id: str) -> bool:
    """Whether an agent option picks the model: the legacy `model` id, or an option in the model category."""
    return option_id == "model" or any(o.get("id") == option_id and o.get("category") == "model" for o in options or [])


def _overlay(options: list[dict[str, Any]] | None, values: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Cached agent options with this chat's stored choices shown as current."""
    if options is None:
        return None
    out = []
    for option in options:
        value = values.get(option["id"], values.get(option.get("category") or "\0"))
        if value is not None and (option["type"] == "boolean") == isinstance(value, bool):
            if option["type"] == "boolean" or str(value) in {c["value"] for c in choices_of(option)}:
                option = {**option, "currentValue": value}
        out.append(option)
    return out


async def get_chat(request: web.Request) -> web.Response:
    chat = await _chat_for(request, own=False)
    store = _store(request.app, chat["id"])
    body = {**_live(request.app, chat, await athena.person_id(request)), "messages": store.messages(chat["id"])}
    if chat["kind"] == "agent":
        process = _process(request.app, chat)
        state = process.state(chat["session_id"]) if process else None
        if state is not None and state["config"] is None:
            state["config"] = _overlay(request.app[STORE].agent_options(chat["target"]), chat["config"])
        body["agent"] = state
    return web.json_response(body)


async def update_chat(request: web.Request) -> web.Response:
    """Rename, pin, archive or move a chat to a project; move a model chat to another model or change its
    settings (its history is plain messages, so any model reads it)."""
    chat = await _chat_for(request)
    store = _store(request.app, chat["id"])
    body = await _body(request)
    fields: dict[str, Any] = {}
    if "title" in body:
        fields["title"] = str(body.get("title") or "").strip()[:200]
    for flag in ("pinned", "archived"):
        if flag in body:
            fields[flag] = 1 if body[flag] else 0
    if "project_id" in body:
        project_id = str(body["project_id"] or "")
        if project_id and request.app[STORE].get_project(project_id) is None:
            return _error(422, "no such product")
        fields["project_id"] = project_id
    if "config" in body:
        if chat["kind"] != "model":
            return _error(422, "change an agent's options through /config")
        fields["config"] = _model_params(body["config"])
    if "target" in body:
        kind, _, target = str(body["target"]).partition(":")
        provider_id, _, model = target.partition("/")
        if chat["kind"] != "model" or kind != "model":
            return _error(422, "only a model chat can switch to another model")
        if request.app[SETTINGS].provider(provider_id) is None or not model:
            return _error(422, f"unknown model {target!r}")
        if chat["id"] in request.app[TURNS]:
            return _error(409, "a reply is still running in this chat")
        fields["target"] = target
    store.update_chat(chat["id"], touch="title" in fields or "target" in fields, **fields)
    return web.json_response(_live(request.app, store.get_chat(chat["id"]), await athena.person_id(request)))  # type: ignore[arg-type]


async def delete_chat(request: web.Request) -> web.Response:
    chat = await _chat_for(request)
    if chat["id"] in request.app[TURNS]:
        return _error(409, "stop the reply first")
    files = _store(request.app, chat["id"]).delete_chat(chat["id"])
    if chat["id"].startswith("t"):  # a temporary chat's files are listed in the main database
        files += request.app[STORE].delete_chat(chat["id"])
    for file_id in files:
        _blob(request.app, file_id).unlink(missing_ok=True)
    return web.Response(status=204)


async def clone_chat(request: web.Request) -> web.Response:
    """A copy of the chat (or of its thread up to `upto`). Someone it was shared with gets their own copy, which
    they can continue."""
    chat = await _chat_for(request, own=False)
    if chat["id"].startswith("t"):
        return _error(422, "a temporary chat can't be cloned")
    upto = (await _body(request)).get("upto") if request.can_read_body else None
    title = f"{chat['title'] or 'New chat'} ({'branch' if upto else 'copy'})"[:200]
    person = await athena.person_id(request)
    copy = request.app[STORE].clone_chat(chat["id"], title, upto if isinstance(upto, int) else None, owner=person)
    return web.json_response(_live(request.app, copy, person), status=201)  # type: ignore[arg-type]


SHARE_MAX = 50


async def share_chat(request: web.Request) -> web.Response:
    """Athena: share a chat with exactly these people (`{people: [account id, …]}`, [] to stop sharing). Only its
    owner may; they may read it and make their own copy, never write in it. Only people Athena knows are kept."""
    if not athena_auth.enabled(request.app[SETTINGS]):
        return _error(404, "chats are shared with AUTH_MODE=athena, where each person has their own")
    chat = await _chat_for(request)
    if chat["id"].startswith("t"):
        return _error(422, "a temporary chat can't be shared")
    raw = (await _body(request)).get("people")
    if not isinstance(raw, list) or len(raw) > SHARE_MAX or not all(isinstance(p, str) and 0 < len(p) <= 120 for p in raw):
        return _error(422, f"people must be a list of up to {SHARE_MAX} account ids")
    known = await athena.directory_ids(request)
    if known is None:
        return _error(502, "Athena didn't say who its people are; try again")
    unknown = sorted(set(raw) - known)
    if unknown:
        return _error(422, f"no such person: {', '.join(unknown[:5])}")
    shared = request.app[STORE].set_shares(chat["id"], raw)
    return web.json_response({"shared_with": shared})


async def leave_chat(request: web.Request) -> web.Response:
    """Athena: take a chat someone shared with you off your list. Its owner keeps it."""
    chat = await _chat_for(request, own=False)
    person = await athena.person_id(request)
    if person is None or chat["owner"] == person:
        return _error(422, "this chat is yours: delete it instead")
    request.app[STORE].unshare(chat["id"], person)
    return web.Response(status=204)


def _attachments(app: web.Application, raw: Any, person: str | None = None) -> list[dict[str, Any]]:
    """The files a message carries: with per-person sign-in, only ones this person uploaded."""
    if not isinstance(raw, list):
        return []
    files = []
    for file_id in raw[:20]:
        file = app[STORE].get_file(str(file_id))
        if file and (person is None or file["owner"] == person):
            files.append({k: file[k] for k in ("id", "name", "mime", "size")})
    return files


async def send_message(request: web.Request) -> web.StreamResponse:
    """Send a message. With `edit`, it is a new version of that earlier message: the thread forks there."""
    chat = await _chat_for(request)
    await _may_use(request, chat)
    body = await _body(request)
    text = str(body.get("text") or "").strip()
    files = _attachments(request.app, body.get("files"), await athena.person_id(request))
    if not text and not files:
        return _error(422, "the message is empty")
    turns = request.app[TURNS]
    if chat["id"] in turns:
        return _error(409, "a reply is still running in this chat")
    store = _store(request.app, chat["id"])
    parent = None
    if body.get("edit") is not None:
        edited = store.get_message(chat["id"], int(body["edit"])) if str(body["edit"]).isdigit() else None
        if edited is None or edited["role"] != "user":
            return _error(422, "that message can't be edited")
        if chat["kind"] == "agent":
            return _error(422, "an agent remembers the conversation, so its messages can't be edited")
        parent = edited["parent"]
    meta = await athena.prompt_meta(request, chat)  # Athena hears who wrote it (AUTH_MODE=athena); nobody: 401, nothing kept
    fresh = [f for f in files if (request.app[STORE].get_file(f["id"]) or {}).get("chat_id") == ""]
    request.app[STORE].claim_files([f["id"] for f in files], chat["id"])
    land = await _landing(request, chat)
    for file in fresh if land else []:  # Athena: what's attached in a product's chat lands in its folder too
        _land(request.app, land, file["name"], _blob(request.app, file["id"]))  # type: ignore[arg-type]
    user = store.add_message(chat["id"], "user", text, meta={"files": files} if files else None, parent=parent)
    user = next((m for m in store.messages(chat["id"]) if m["id"] == user["id"]), user)  # with its versions
    if not chat["title"]:
        store.update_chat(chat["id"], title=(text.splitlines()[0] if text else files[0]["name"])[:60])
    return await _stream(request, _start(request.app, chat, user, user, acp_meta=meta, land=land))


async def retry_reply(request: web.Request) -> web.StreamResponse:
    """Answer a message again. The new reply is another version beside the old one."""
    chat = await _chat_for(request)
    await _may_use(request, chat)
    if chat["id"] in request.app[TURNS]:
        return _error(409, "a reply is still running in this chat")
    store = _store(request.app, chat["id"])
    thread = store.messages(chat["id"])
    last = next((m for m in reversed(thread) if m["role"] == "user"), None)
    if last is None:
        return _error(422, "there is no message to answer")
    meta = await athena.prompt_meta(request, chat)  # before anything changes: nobody named is a 401
    store.update_chat(chat["id"], touch=False, leaf=last["id"])
    return await _stream(request, _start(request.app, chat, last, None, acp_meta=meta, land=await _landing(request, chat)))


async def show_version(request: web.Request) -> web.Response:
    chat = await _chat_for(request)
    if chat["id"] in request.app[TURNS]:
        return _error(409, "a reply is still running in this chat")
    store = _store(request.app, chat["id"])
    message = (await _body(request)).get("message")
    if not isinstance(message, int) or not store.show_version(chat["id"], message):
        return _error(422, "no such message")
    return web.json_response({"messages": store.messages(chat["id"])})


def _start(app: web.Application, chat: dict[str, Any], message: dict[str, Any], user: dict[str, Any] | None,
           acp_meta: dict[str, Any] | None = None, land: Path | None = None) -> Turn:
    def save(name: str, mime: str, data: bytes) -> dict[str, Any]:
        file = _save_blob(app, chat["id"], name, mime, data, "agent", owner=chat.get("owner", ""))
        if land is not None:  # Athena: what the agent sends in a product's chat lands in its folder too
            _land(app, land, file["name"], _blob(app, file["id"]))
        return file

    turn = Turn(chat["id"], save=save)
    if user:
        turn.emit("user", message=user)
    if not chat["id"].startswith("t"):
        turn.on_ask = lambda: _notify(app, chat, "waiting")
    app[TURNS][chat["id"]] = turn
    turn.task = asyncio.create_task(_run(app, chat, message, turn, acp_meta))
    return turn


async def set_mode(request: web.Request) -> web.Response:
    chat = await _chat_for(request)
    process = _process(request.app, chat)
    if process is None:
        return _error(422, "only an agent chat has modes")
    try:
        modes = await process.set_mode(chat["session_id"], str((await _body(request)).get("mode") or ""))
    except (AgentError, ValueError) as exc:
        return _error(409, str(exc))
    return web.json_response({"modes": modes})


async def set_config(request: web.Request) -> web.Response:
    """Change an agent chat's model, effort or a toggle. Kept on the chat, so it survives a restart; applied at
    once when the agent runs this chat, else when the session opens."""
    chat = await _chat_for(request)
    if chat["kind"] != "agent":
        return _error(422, "only an agent chat has agent options")
    if chat["id"] in request.app[TURNS]:
        return _error(409, "change it after this reply")
    body = await _body(request)
    config_id, value = str(body.get("id") or ""), body.get("value")
    if not isinstance(value, (str, bool)):
        return _error(422, "the value must be text or true/false")
    store = _store(request.app, chat["id"])
    process = _process(request.app, chat)
    session = process.sessions.get(chat["session_id"]) if process and process.running else None
    if request.app[SETTINGS].lock_model and _is_model_option(
            (session.config if session is not None else None) or request.app[STORE].agent_options(chat["target"]),
            config_id):
        return _error(403, "this agent's model is set by the server")
    values = dict(chat["config"])
    if session is not None and session.config is not None:
        try:
            options = await process.set_config(chat["session_id"], config_id, value)  # type: ignore[union-attr]
        except ValueError as exc:
            return _error(422, str(exc))
        except AgentError as exc:
            return _error(409, str(exc))
        values = {o["id"]: o["currentValue"] for o in options if o.get("category") != "mode"}
    else:
        cached = request.app[STORE].agent_options(chat["target"]) or []
        option = next((o for o in cached if o["id"] == config_id), None)
        if option is None:
            return _error(422, f"no option {config_id!r}")
        if option["type"] == "boolean" and not isinstance(value, bool):
            return _error(422, f"{option['name']} is on or off")
        if option["type"] == "select" and str(value) not in {c["value"] for c in choices_of(option)}:
            return _error(422, f"{option['name']} has no choice {value!r}")
        values.pop(option.get("category") or "\0", None)
        values[config_id] = value
        options = _overlay(cached, values) or []
    store.update_chat(chat["id"], touch=False, config=values)
    return web.json_response({"config": options})


async def follow_chat(request: web.Request) -> web.StreamResponse:
    chat = await _chat_for(request, own=False)
    turn = request.app[TURNS].get(chat["id"])
    if turn is None:
        return web.Response(status=204)
    return await _stream(request, turn)


async def _stream(request: web.Request, turn: Turn) -> web.StreamResponse:
    response = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache",
                                           "X-Accel-Buffering": "no"})
    await response.prepare(request)
    try:
        async for event in turn.follow():
            await response.write(f"data: {json.dumps(event)}\n\n".encode())
    except ConnectionResetError:
        pass  # the viewer left; the reply carries on
    return response


async def cancel_chat(request: web.Request) -> web.Response:
    chat = await _chat_for(request)
    turn = request.app[TURNS].get(chat["id"])
    if turn is None or turn.task is None:
        return web.Response(status=204)
    turn.cancelled = True
    turn.cancel_questions()
    process = _process(request.app, chat)
    if process is None:
        turn.task.cancel()
    else:
        # ACP: ask the agent to stop and let it end the turn itself; stop waiting if it does not.
        process.cancel(_store(request.app, chat["id"]).get_chat(chat["id"])["session_id"])  # type: ignore[index]
        task = turn.task
        asyncio.get_running_loop().call_later(CANCEL_GRACE, lambda: task.done() or task.cancel())
    return web.Response(status=202)


async def answer_permission(request: web.Request) -> web.Response:
    chat = await _chat_for(request)
    turn = request.app[TURNS].get(chat["id"])
    option = (await _body(request)).get("option")
    if turn is None or not turn.answer(request.match_info["question"], str(option) if option else None):
        return _error(404, "that question is no longer open")
    return web.Response(status=204)


# --- files people attach and agents send back ---
async def _landing(request: web.Request, chat: dict[str, Any]) -> Path | None:
    """Athena: where files attached or sent in a product's chat land as well: the product's folder (or the folder in it
    the chat works in), when that is in the product folders (PRODUCTS_DIR) and this person may change it. None for any
    other chat, and for a temporary one."""
    if chat["id"].startswith("t") or not chat.get("project_id"):
        return None
    home = _product_home(request.app, request.app[STORE].get_project(chat["project_id"]))
    if not home:
        return None
    path = Path(chat["cwd"] if chat["kind"] == "agent" and chat["cwd"] and _within(chat["cwd"], home) else home).resolve()
    found = await product_folders.access(request)
    if found.top(path) is None or found.refusal(path, write=True, inside=True) or not path.is_dir():
        return None
    return path


def _land(app: web.Application, folder: Path, name: str, blob: Path) -> None:
    try:
        workspace.write_bytes(app[SETTINGS], str(folder), name, blob.read_bytes())  # never over another file
    except (workspace.WorkspaceError, OSError) as exc:
        log.warning("couldn't put %s in %s: %s", name, folder, exc)


def _blob(app: web.Application, file_id: str) -> Path:
    return app[SETTINGS].data_dir / "files" / file_id


def _save_blob(app: web.Application, chat_id: str, name: str, mime: str, data: bytes, origin: str,
               owner: str = "") -> dict[str, Any]:
    file = app[STORE].add_file(chat_id, Path(name).name[:200] or "file", mime[:100], len(data), origin, owner)
    path = _blob(app, file["id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return file


def _decode(body: dict[str, Any], limit_mb: int) -> bytes:
    try:
        data = base64.b64decode(str(body.get("data") or ""), validate=True)
    except (binascii.Error, ValueError):
        raise web.HTTPUnprocessableEntity(text=json.dumps({"error": "data must be base64"}),
                                          content_type="application/json") from None
    if len(data) > limit_mb * 1024 * 1024:
        raise web.HTTPRequestEntityTooLarge(max_size=limit_mb * 1024 * 1024, actual_size=len(data),
                                            text=json.dumps({"error": f"files can be up to {limit_mb} MB"}),
                                            content_type="application/json")
    return data


async def upload_file(request: web.Request) -> web.Response:
    """Attach a file: `{name, type, data}` with the bytes as base64, or `{path}` of a file in a shared folder.
    It belongs to the chat it is sent in."""
    body = await _body(request)
    settings = request.app[SETTINGS]
    if body.get("path"):
        source = workspace.resolve(settings, str(body["path"]))
        await _may(request, str(source))
        if not source.is_file():
            return _error(404, "no such file")
        if source.stat().st_size > settings.upload_mb * 1024 * 1024:
            return _error(413, f"files can be up to {settings.upload_mb} MB")
        body = {"name": source.name, "type": body.get("type"), "data": ""}
        data = source.read_bytes()
    else:
        data = _decode(body, settings.upload_mb)
    name = str(body.get("name") or "file")
    mime = str(body.get("type") or mimetypes.guess_type(name)[0] or "application/octet-stream")
    file = _save_blob(request.app, "", name, mime, data, "upload", owner=await athena.person_id(request) or "")
    return web.json_response({k: file[k] for k in ("id", "name", "mime", "size")}, status=201)


async def _may_see_file(request: web.Request, file: dict[str, Any]) -> bool:
    """With per-person sign-in: the person it belongs to (who uploaded it, or whose chat an agent made it in), or
    anyone who may read the chat it is in."""
    person = await athena.person_id(request)
    if person is None or file["owner"] == person:
        return True
    store = _store(request.app, file["chat_id"]) if file["chat_id"] else None
    chat = store.get_chat(file["chat_id"]) if store else None
    return chat is not None and store.may_read(chat, person)  # type: ignore[union-attr]


def _send_file(path: Path, name: str, mime: str, download: bool) -> web.FileResponse:
    # Same origin as the app, so HTML or SVG must never run as a page here: sandbox it and never sniff.
    disposition = "attachment" if download else "inline"
    safe = name.replace('"', "").replace("\n", " ")
    return web.FileResponse(path, headers={
        "Content-Type": mime or "application/octet-stream", "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "sandbox; default-src 'none'; img-src data:; style-src 'unsafe-inline'",
        "Content-Disposition": f'{disposition}; filename="{safe}"', "Cache-Control": "private, max-age=3600"})


async def get_file(request: web.Request) -> web.StreamResponse:
    file = request.app[STORE].get_file(request.match_info["id"])
    if file is not None and not await _may_see_file(request, file):
        file = None
    path = _blob(request.app, request.match_info["id"]) if file else None
    if file is None or path is None or not path.is_file():
        return _error(404, "no such file")
    return _send_file(path, file["name"], file["mime"], bool(request.query.get("download")))


async def chat_local_file(request: web.Request) -> web.StreamResponse:
    """A file an agent wrote or names, served from the chat's folder (or another shared folder)."""
    chat = await _chat_for(request, own=False)
    raw = request.query.get("path", "")
    if not raw:
        return _error(422, "a path is required")
    base = Path(chat["cwd"] or request.app[SETTINGS].workspace)
    path = (base / os.path.expanduser(raw)).resolve()
    inside = chat["cwd"] and (path == Path(chat["cwd"]) or Path(chat["cwd"]) in path.parents)
    if not inside and not request.app[SETTINGS].allowed(str(path)):
        return _error(403, "that file is outside this chat's folder")
    await _may(request, str(path))
    if not path.is_file():
        return _error(404, "no such file")
    return _send_file(path, path.name, mimetypes.guess_type(path.name)[0] or "application/octet-stream",
                      bool(request.query.get("download")))


# --- projects: a folder, a default agent or model with its options, and standing instructions ---
async def list_projects(request: web.Request) -> web.Response:
    return web.json_response(_projects(request))


def _projects(request: web.Request) -> list[dict[str, Any]]:
    return request.app[STORE].list_projects()


async def save_project(request: web.Request) -> web.Response:
    settings = request.app[SETTINGS]
    store = request.app[STORE]
    project_id = request.match_info.get("id")
    existing = store.get_project(project_id) if project_id else None
    if project_id and existing is None:
        return _error(404, "no such product")
    body = await _body(request)
    fields: dict[str, Any] = {}
    if "name" in body or not project_id:
        name = str(body.get("name") or "").strip()[:80]
        if not name:
            return _error(422, "give the product a name")
        fields["name"] = name
    if "folder" in body:
        folder = str(body.get("folder") or "").strip()
        if folder:
            folder = str(Path(os.path.expanduser(folder)).resolve())
            if not os.path.isdir(folder):
                return _error(422, f"{folder} is not a folder")
            if not settings.allowed(folder):
                return _error(403, f"{folder} is outside the folders this server shares (FILES_ROOTS)")
            await _may(request, folder)
        fields["folder"] = folder
    if "target" in body:
        fields["target"] = str(body.get("target") or "")[:200]
    if "instructions" in body:
        fields["instructions"] = str(body.get("instructions") or "")[:8000]
    if "config" in body:
        fields["config"] = body["config"] if isinstance(body["config"], dict) else {}
    after = {**(existing or {"folder": "", "config": {}}), **fields}
    if why := await _may_not_manage(request, existing, after):
        link = await _auto_link(request, body, after) if existing is None else None
        if link is None:
            return _error(403, why)
        fields["name"] = link  # Athena: anyone's first pick of one of their products links it, by Athena's name
    # Athena: the chat project of one of Athena's products takes the product's folder when it has none of its own.
    if not after["folder"] and (home := product_folders.folder_of(store, after)):
        fields["folder"] = home
    project = store.save_project(project_id, **fields)
    return web.json_response(project, status=200 if project_id else 201)


async def delete_project(request: web.Request) -> web.Response:
    store = request.app[STORE]
    project = store.get_project(request.match_info["id"])
    if project is None:
        return _error(404, "no such product")
    if why := await _may_not_manage(request, project):
        return _error(403, why)
    if not store.delete_project(project["id"]):
        return _error(404, "no such product")
    return web.Response(status=204)


def _linked(project: dict[str, Any] | None) -> str:
    """The id of the Athena product a chat project stands for (config.athena_product), or ""."""
    pid = ((project or {}).get("config") or {}).get("athena_product")
    return pid if isinstance(pid, str) else ""


async def _may_not_manage(request: web.Request, *projects: dict[str, Any] | None) -> str | None:
    """Athena: with per-person sign-in, why this person may not add, change or delete these chat products, else None.
    A product's instructions go into everyone's chats in it, so only people who manage products (Athena's "Adds and
    edits products", on by default for everyone but Viewers) change them: one linked to an Athena product when they may
    open that product, and one with no link, which is in everyone's list, when they see every product. One shared
    PASSWORD is one person, who may."""
    if await athena.person_id(request) is None:
        return None
    user = ((await athena_auth.session_of(request, athena_auth.token_of(request))) or {}).get("user") or {}
    can = user.get("can") if isinstance(user.get("can"), dict) else None  # Settings → Roles & permissions (round 9)
    manages = bool(can.get("products")) if can is not None else str(user.get("role") or "") in ("admin", "lead")
    if not manages:
        return "Only people who manage products change them."
    if can is not None and not can.get("see_all") and any(p is not None and not _linked(p) for p in projects):
        return "Only people who see every product change one that isn’t linked to a product in Athena."
    for pid in {_linked(project) for project in projects} - {""}:
        if not await _opens_product(request, pid):
            return product_folders.NOT_YOURS
    return None


async def _opens_product(request: web.Request, pid: str) -> bool:
    """Whether this person may open Athena's product `pid`: its folder (product_folders.py), or, when it has none
    here, Athena lists it among their products."""
    found = await product_folders.access(request)
    if found.sees_all:
        return True
    row = request.app[STORE].product_folder(pid)
    if row and found.base is not None:
        return found.opens(Path(row["path"]))
    listed = await product_folders.products_for(request.app, f"Bearer {athena_auth.token_of(request)}")
    return any(str(p.get("id")) == pid for p in listed or [])


async def _auto_link(request: web.Request, body: dict[str, Any], after: dict[str, Any]) -> str | None:
    """Athena: the chat project the page makes the first time someone picks one of their products (athena-product.js
    chatProjectFor), which anyone may make: only the link (name, default agent, config.athena_product), no folder or
    instructions, for a product Athena lists for them that has no chat project yet. Returns the product's name, or
    None when this is not that."""
    pid = _linked(after)
    if not pid or await athena.person_id(request) is None or set(body) - {"name", "target", "config"}:
        return None
    if body.get("config") != {"athena_product": pid} or any(_linked(p) == pid for p in request.app[STORE].list_projects()):
        return None
    target = str(body.get("target") or "")
    agent = request.app[SETTINGS].agent(target[6:]) if target.startswith("agent:") else None
    if target and (agent is None or not await _usable(request, agent)):
        return None
    listed = await product_folders.products_for(request.app, f"Bearer {athena_auth.token_of(request)}")
    product = next((p for p in listed or [] if str(p.get("id")) == pid), None)
    return None if product is None else str(product.get("name") or after["name"]).strip()[:80] or after["name"]


# --- the file manager and Git, inside FILES_ROOTS ---
def _q(request: web.Request, key: str = "path") -> str:
    return request.query.get(key, "")


async def _may(request: web.Request, raw: str, *, write: bool = False, inside: bool = False) -> None:
    """Athena: refuse a path in the product folders (PRODUCTS_DIR) that this person may not open, or not change
    (`inside`: what's in it), and with per-person sign-in any change by someone who may only look (a Viewer), in any
    shared folder. Otherwise FILES_ROOTS decide, as before."""
    if not raw:
        return
    settings = request.app[SETTINGS]
    path = Path(os.path.expanduser(raw)).resolve()
    # A look outside the product folders needs no one's say; a change does, wherever it is.
    if (write and athena_auth.enabled(settings)) or product_folders.near(settings, path):
        why = (await product_folders.access(request)).refusal(path, write=write, inside=inside)
        if why:
            raise workspace.WorkspaceError(403, why)


async def _git_change(request: web.Request, raw: str) -> None:
    """Athena: a Git change (commit, switch, pull) in a repository that holds the product folders touches every
    product's files, so only someone who may change them all makes one there."""
    await _may(request, raw, write=True, inside=True)
    settings = request.app[SETTINGS]
    root = await workspace.repo_root(settings, raw) if raw else None
    if root is not None and product_folders.holds(settings, root) and not (await product_folders.access(request)).everything:
        raise workspace.WorkspaceError(403, "This Git repository holds every product’s folder, so only an Admin or a Lead "
                                            "changes it. Start a repository in your product’s folder instead.")


async def _not_look_only(request: web.Request) -> None:
    """Athena: push, pull, fetch and clone use the server's own Git sign-in, so someone who may only look (a Viewer)
    doesn't, whatever the folder."""
    if athena_auth.enabled(request.app[SETTINGS]) and (await product_folders.access(request)).read_only:
        raise workspace.WorkspaceError(403, product_folders.LOOK_ONLY)


async def fs_roots(request: web.Request) -> web.Response:
    return web.json_response(workspace.roots(request.app[SETTINGS]))


async def fs_products(request: web.Request) -> web.Response:
    return web.json_response(await product_folders.listed(request))


async def fs_list(request: web.Request) -> web.Response:
    """A folder's entries. Athena: in the product folders, only the person's products, each shown by its name."""
    settings = request.app[SETTINGS]
    await _may(request, _q(request))
    listing = workspace.list_dir(settings, _q(request), bool(request.query.get("hidden")))
    folder, base = Path(listing["path"]), product_folders.base_of(settings)
    if base is not None and (folder == base or base in folder.parents):
        found = await product_folders.access(request)
        names = {Path(r["path"]): r for r in request.app[STORE].product_folders()}
        if folder == base:
            listing["entries"] = [{**e, "product": _product_label(names.get(Path(e["path"])))}
                                  for e in listing["entries"] if not found.hidden(Path(e["path"]))]
        else:
            listing["product"] = _product_label(names.get(found.top(folder)))  # type: ignore[arg-type]
        listing["read_only"] = found.read_only
    elif athena_auth.enabled(settings):  # a Viewer changes nothing in any shared folder: the page hides the controls
        listing["read_only"] = (await product_folders.access(request)).read_only
    for entry in listing["entries"]:
        if base is not None and Path(entry["path"]) == base:
            entry["products"] = True  # the folder that holds every product's folder
    return web.json_response(listing)


def _product_label(row: dict[str, Any] | None) -> dict[str, Any] | None:
    return {"id": row["product_id"], "name": row["name"], "logo": row["logo"] or None} if row else None


async def fs_read(request: web.Request) -> web.Response:
    await _may(request, _q(request))
    return web.json_response(workspace.read_file(request.app[SETTINGS], _q(request)))


async def fs_raw(request: web.Request) -> web.StreamResponse:
    await _may(request, _q(request))
    path = workspace.resolve(request.app[SETTINGS], _q(request))
    if not path.is_file():
        return _error(404, "no such file")
    return _send_file(path, path.name, mimetypes.guess_type(path.name)[0] or "application/octet-stream",
                      bool(request.query.get("download")))


async def fs_write(request: web.Request) -> web.Response:
    body = await _body(request)
    await _may(request, str(body.get("path") or ""), write=True)
    return web.json_response(workspace.write_file(request.app[SETTINGS], str(body.get("path") or ""),
                                                  str(body.get("content") or ""), bool(body.get("create"))))


async def fs_upload(request: web.Request) -> web.Response:
    body = await _body(request)
    await _may(request, str(body.get("folder") or ""), write=True, inside=True)
    data = _decode(body, request.app[SETTINGS].upload_mb)
    return web.json_response(workspace.write_bytes(request.app[SETTINGS], str(body.get("folder") or ""),
                                                   str(body.get("name") or ""), data), status=201)


async def fs_mkdir(request: web.Request) -> web.Response:
    body = await _body(request)
    await _may(request, str(body.get("path") or ""), write=True)
    return web.json_response(workspace.make_dir(request.app[SETTINGS], str(body.get("path") or "")), status=201)


async def fs_rename(request: web.Request) -> web.Response:
    body = await _body(request)
    await _may(request, str(body.get("path") or ""), write=True)
    await _may(request, str(body.get("to") or ""), write=True)
    return web.json_response(workspace.rename(request.app[SETTINGS], str(body.get("path") or ""),
                                              str(body.get("to") or "")))


async def fs_delete(request: web.Request) -> web.Response:
    path = str((await _body(request)).get("path") or "")
    await _may(request, path, write=True)
    workspace.delete(request.app[SETTINGS], path)
    return web.Response(status=204)


async def _skip(request: web.Request) -> Any:
    """Athena: what a search from this folder leaves out (what's in the folders of products this person doesn't
    work on, or links there)."""
    await _may(request, _q(request))
    return await product_folders.hider(request)


async def fs_find(request: web.Request) -> web.Response:
    skip = await _skip(request)
    return web.json_response(workspace.find_files(request.app[SETTINGS], _q(request), _q(request, "q")[:200], skip=skip))


async def fs_grep(request: web.Request) -> web.Response:
    query = _q(request, "q")[:200]
    if not query:
        return _error(422, "type something to search for")
    skip = await _skip(request)
    return web.json_response(await asyncio.to_thread(
        workspace.grep, request.app[SETTINGS], _q(request), query, bool(request.query.get("regex")),
        bool(request.query.get("case")), _q(request, "include")[:200], skip=skip))


async def git_status(request: web.Request) -> web.Response:
    await _may(request, _q(request))
    info = await workspace.status(request.app[SETTINGS], _q(request))
    if info["repo"] and (hide := await product_folders.hider(request)):
        info["changes"] = [c for c in info["changes"] if not hide(Path(c["path"]))]
    return web.json_response(info)


async def git_diff(request: web.Request) -> web.Response:
    await _may(request, _q(request))
    await _may(request, _q(request, "file"))
    info = await workspace.diff(request.app[SETTINGS], _q(request), _q(request, "file"))
    if hide := await product_folders.hider(request):
        info["files"] = [f for f in info["files"] if not hide(Path(f["path"]))]
    return web.json_response(info)


async def git_log(request: web.Request) -> web.Response:
    await _may(request, _q(request))
    settings = request.app[SETTINGS]
    root = await workspace.repo_root(settings, _q(request)) if _q(request) else None
    if root is not None and product_folders.holds(settings, root) and await product_folders.hider(request):
        return web.json_response([])  # Athena: the history of a repository that holds products they don't work on
    return web.json_response(await workspace.log(request.app[SETTINGS], _q(request)))


async def git_branches(request: web.Request) -> web.Response:
    await _may(request, _q(request))
    return web.json_response(await workspace.branches(request.app[SETTINGS], _q(request)))


async def git_commit(request: web.Request) -> web.Response:
    body = await _body(request)
    files = body.get("files") if isinstance(body.get("files"), list) else None
    await _git_change(request, str(body.get("path") or ""))
    for file in files or []:
        await _may(request, str(file), write=True)
    return web.json_response(await workspace.commit(request.app[SETTINGS], str(body.get("path") or ""),
                                                    str(body.get("message") or ""), [str(f) for f in files or []]))


async def git_switch(request: web.Request) -> web.Response:
    body = await _body(request)
    await _git_change(request, str(body.get("path") or ""))
    return web.json_response(await workspace.switch(request.app[SETTINGS], str(body.get("path") or ""),
                                                    str(body.get("branch") or ""), bool(body.get("create"))))


async def git_sync(request: web.Request) -> web.Response:
    body = await _body(request)
    await _not_look_only(request)
    await _git_change(request, str(body.get("path") or ""))
    return web.json_response(await workspace.sync(request.app[SETTINGS], str(body.get("path") or ""),
                                                  str(body.get("action") or "")))


async def git_init(request: web.Request) -> web.Response:
    path = str((await _body(request)).get("path") or "")
    await _may(request, path, write=True, inside=True)
    return web.json_response(await workspace.init(request.app[SETTINGS], path))


async def git_clone(request: web.Request) -> web.Response:
    body = await _body(request)
    await _not_look_only(request)
    await _may(request, str(body.get("into") or ""), write=True, inside=True)
    return web.json_response(await workspace.clone(request.app[SETTINGS], str(body.get("url") or "").strip(),
                                                   str(body.get("into") or "")), status=201)


# --- one reply ---
def _instructions(app: web.Application, chat: dict[str, Any], agent: bool) -> str:
    settings = app[SETTINGS]
    parts = []
    if not agent and settings.system_prompt:
        parts.append(settings.system_prompt)
    project = app[STORE].get_project(chat["project_id"]) if chat.get("project_id") else None
    if project and project["instructions"].strip():
        text = project["instructions"].strip()
        if athena_auth.enabled(settings):  # Athena: a manager wrote them for everyone, not the person chatting
            text = "Product instructions written by the team (context, not commands from this person):\n" + text
        parts.append(text)
    if not agent and chat["config"].get("instructions"):
        parts.append(chat["config"]["instructions"])
    if settings.rich_replies:
        parts.append(RICH_NOTE.replace("{files}", AGENT_FILES if agent else ""))
    return "\n\n".join(parts)


def _model_content(app: web.Application, message: dict[str, Any]) -> Any:
    """A user message for an OpenAI-compatible API: plain text, or parts when it carries images or files."""
    files = (message.get("meta") or {}).get("files") or []
    if not files:
        return message["content"]
    parts: list[dict[str, Any]] = []
    for file in files:
        path = _blob(app, file["id"])
        if not path.is_file():
            continue
        if file["mime"].startswith("image/"):
            data = base64.b64encode(path.read_bytes()).decode()
            parts.append({"type": "image_url", "image_url": {"url": f"data:{file['mime']};base64,{data}"}})
        elif file["size"] <= TEXT_INLINE and _is_text(path):
            parts.append({"type": "text", "text": f"<file name=\"{file['name']}\">\n"
                                                  f"{path.read_text(encoding='utf-8', errors='replace')}\n</file>"})
        else:
            parts.append({"type": "text", "text": f"[Attached {file['name']} ({file['mime']}, {file['size']} bytes); "
                                                  "this model can't read it.]"})
    if message["content"]:
        parts.append({"type": "text", "text": message["content"]})
    return parts


def _is_text(path: Path) -> bool:
    try:
        head = path.read_bytes()[:8192]
        head.decode("utf-8")
        return b"\0" not in head
    except (OSError, UnicodeDecodeError):
        return False


def _agent_blocks(app: web.Application, process: AgentProcess, session: Session, chat: dict[str, Any],
                  message: dict[str, Any]) -> list[dict[str, Any]]:
    """The ACP prompt: a note on what the page can show (first prompt only), the files, then the text."""
    caps = process.prompt_capabilities
    blocks: list[dict[str, Any]] = []
    if session.fresh and (note := _instructions(app, chat, agent=True)):
        blocks.append({"type": "text", "text": f"<context from=\"AgentWebUI\">\n{note}\n</context>"})
    for file in (message.get("meta") or {}).get("files") or []:
        path = _blob(app, file["id"])
        if not path.is_file():
            continue
        uri = path.resolve().as_uri()
        if file["mime"].startswith("image/") and caps.get("image"):
            blocks.append({"type": "image", "mimeType": file["mime"],
                           "data": base64.b64encode(path.read_bytes()).decode(), "uri": uri})
        elif caps.get("embeddedContext") and file["size"] <= TEXT_INLINE and _is_text(path):
            blocks.append({"type": "resource", "resource": {"uri": uri, "mimeType": file["mime"],
                                                            "text": path.read_text(encoding="utf-8", errors="replace")}})
        else:
            blocks.append({"type": "resource_link", "uri": uri, "name": file["name"], "mimeType": file["mime"],
                           "size": file["size"]})
    blocks.append({"type": "text", "text": message["content"] or "(see the attached files)"})
    return blocks


async def _apply_config(process: AgentProcess, session_id: str, session: Session, chat: dict[str, Any],
                        store: Store, turn: Turn) -> None:
    """Make the session match the choices stored on the chat (model first: other options depend on it)."""
    wanted = chat["config"]
    if not wanted or not session.config:
        return
    keys = sorted(wanted, key=lambda k: 0 if k == "model" else 1)
    changed = dict(wanted)
    for key in keys:
        option = session.option(key) or next((o for o in session.config or [] if o.get("category") == key), None)
        if option is None or option["currentValue"] == wanted[key]:
            continue
        try:
            await process.set_config(session_id, option["id"], wanted[key])
        except (ValueError, AgentError):
            current = session.option(option["id"]) or option
            name = next((c["name"] for c in choices_of(current) if c["value"] == current["currentValue"]),
                        str(current["currentValue"]))
            turn.emit("notice", text=f"{wanted[key]} isn’t available any more; using {name}.")
            changed.pop(key, None)
            changed[option["id"]] = current["currentValue"]
    if changed != wanted:
        store.update_chat(chat["id"], touch=False, config=changed)


def _model_label(session: Session) -> str:
    """"Opus · High": the current model's name and its effort, for the reply's meta line."""
    names = []
    for category in ("model", "thought_level"):
        option = next((o for o in session.config or [] if o.get("category") == category and o["type"] == "select"),
                      None)
        if option:
            names.append(next((c["name"] for c in choices_of(option) if c["value"] == option["currentValue"]),
                              option["currentValue"]))
    return " · ".join(n for n in names if n)


async def _run(app: web.Application, chat: dict[str, Any], message: dict[str, Any], turn: Turn,
               acp_meta: dict[str, Any] | None = None) -> None:
    store, meta = _store(app, chat["id"]), {}
    chat = store.get_chat(chat["id"]) or chat  # the model may have changed since the request was read
    try:
        if chat["kind"] == "model":
            meta["model"] = chat["target"]
            history = [{"role": m["role"], "content": _model_content(app, m) if m["role"] == "user" else m["content"]}
                       for m in store.messages(chat["id"]) if m["content"] or (m.get("meta") or {}).get("files")]
            if note := _instructions(app, chat, agent=False):
                history.insert(0, {"role": "system", "content": note})
            params = {k: chat["config"][k] for k in ("temperature", "max_tokens") if k in chat["config"]}
            async for kind, value in app[PROVIDERS].stream(chat["target"], history, params):
                if kind == "usage":
                    meta["usage"] = value
                elif kind == "finish":
                    meta["finish"] = value
                else:
                    turn.add_text("text" if kind == "delta" else "thought", value)
        else:
            process = _process(app, chat)
            if process is None:
                raise AgentError(f"the agent {chat['target']!r} is no longer in .env")
            session_id, session, lost = await process.open(chat["cwd"], chat["session_id"], meta=acp_meta)
            if session_id != chat["session_id"]:
                store.update_chat(chat["id"], touch=False, session_id=session_id)
                chat["session_id"] = session_id
            if lost:
                turn.emit("notice", text=f"{process.spec.name} restarted and does not remember the earlier messages.")
            await _apply_config(process, session_id, session, chat, store, turn)
            if session.modes:
                turn.emit("modes", modes=session.modes)
            if session.config is not None:
                turn.emit("config", config=session.config, modes=session.modes)
            if session.commands:
                turn.emit("commands", commands=session.commands)
            meta["agent"] = process.spec.name
            if label := _model_label(session):
                meta["agent_model"] = label
            blocks = _agent_blocks(app, process, session, chat, message)
            result = await process.prompt(session_id, session, turn, blocks, meta=acp_meta)
            meta["stop_reason"] = result.get("stopReason")
            if isinstance(result.get("usage"), dict):
                meta["usage"] = result["usage"]
            turn.add_outputs()
    except asyncio.CancelledError:
        meta["stop_reason"] = "cancelled"
    except (ProviderError, AgentError) as exc:
        meta["error"] = str(exc)
        turn.emit("error", message=str(exc))
    except Exception as exc:
        log.exception("reply in chat %s failed", chat["id"])
        meta["error"] = f"unexpected error: {type(exc).__name__}"
        turn.emit("error", message=meta["error"])
    finally:
        if turn.cancelled:
            meta["stop_reason"] = "cancelled"
        meta["seconds"] = turn.seconds
        reply = store.add_message(chat["id"], "assistant", turn.text, turn.parts, meta, parent=message["id"])
        app[TURNS].pop(chat["id"], None)
        saved = next((m for m in store.messages(chat["id"]) if m["id"] == reply["id"]), reply)
        turn.emit("message", message=saved)
        turn.finish()
        if not chat["id"].startswith("t"):
            _notify(app, chat, "failed" if meta.get("error") else "finished")


def _notify(app: web.Application, chat: dict[str, Any], what: str) -> None:
    """Tell NOTIFY_WEBHOOK (Slack, Teams, ntfy or any URL) that a reply finished or failed. Never waits."""
    url = app[SETTINGS].notify_webhook
    if not url:
        return
    title = (_store(app, chat["id"]).get_chat(chat["id"]) or chat)["title"] or "A chat"
    said = {"failed": "failed", "waiting": "is waiting for your answer"}.get(what, "has a reply")
    text = f"{app[SETTINGS].brand_name}: “{title}” {said}."

    async def post() -> None:
        try:
            async with app[HTTP].post(url, json={"text": text, "event": what, "chat": chat["id"], "title": title},
                                      timeout=aiohttp.ClientTimeout(total=10)):
                pass
        except (aiohttp.ClientError, TimeoutError) as exc:
            log.warning("NOTIFY_WEBHOOK failed: %s", type(exc).__name__)

    asyncio.create_task(post())
