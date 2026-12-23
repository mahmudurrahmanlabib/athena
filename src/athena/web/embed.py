"""The chat app is the front door; the console is what it frames.

With the chat app's address known (web.chat_url or $ATHENA_CHAT_URL):
- a console page opened in a frame (the browser says `Sec-Fetch-Dest: iframe`, or `?embed=1`) renders without the
  console's own shell: no sidebar, top bar or wizard header. The chat app's Athena tab around it is the navigation.
- a console page opened directly in a browser tab goes to the chat app instead: Inbox, Approvals and Knowledge to the
  Athena tab's own views, every other page framed in the Athena tab (`#/athena/<section>?p=<console path>`).
  First-run setup with its token, the OAuth consent pages and anything that isn't a page (API, webhooks, files) stay.
- console pages may only be framed by the console itself and the chat app (frame-ancestors).
- a framed page follows the chat app's theme: the frame's address carries `athena_theme=light|dark` (kept in a cookie
  for the next pages in the frame), and the chat app posts `{type: 'athena:theme', theme}` when it changes (athena.js
  applies it at once). Outside the frame the console stays dark.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, quote, urlparse

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse, Response

if TYPE_CHECKING:
    from ..runtime import Athena

# Console pages people open in a browser. Everything else (API, webhooks, files, OAuth) is never redirected.
PAGES = ("/inbox", "/cases", "/approvals", "/drafts", "/knowledge", "/chat", "/morning", "/notifications", "/products",
         "/projects", "/settings", "/goals", "/watched-pages", "/routines", "/account", "/welcome", "/setup", "/login",
         "/incidents", "/to-post", "/releases")
KEEP = ("/account/avatar",)  # images and files under a page prefix
THEME_COOKIE = "athena_theme"
THEMES = ("light", "dark")


def chat_base(config: Any) -> str:
    return (config.web.chat_url or os.environ.get("ATHENA_CHAT_URL", "")).strip()


def origin(url: str) -> str:
    u = urlparse(url)
    return f"{u.scheme}://{u.netloc}" if u.scheme and u.netloc else ""


def section(path: str) -> str:
    """The Athena tab section a console page belongs to."""
    if path.startswith(("/products", "/projects")):
        return "projects"
    if path.startswith("/settings/users"):
        return "people"
    if path == "/goals" or (path.startswith("/routines/") and path.endswith("/goals")):
        return "goals"
    if path.startswith("/watched-pages"):
        return "watched"
    if path.startswith("/setup"):
        return "setup"
    return "settings"


def chat_hash(path: str, query: str = "") -> str:
    """Where in the chat app a console page lives."""
    q = parse_qs(query)
    if path in ("/", "/morning", "/notifications", "/login", "/login/forgot"):
        return "#/"
    if path == "/chat":
        ask = (q.get("ask") or [""])[0].strip()
        return "#/?ask=" + quote(ask, safe="") if ask else "#/"
    if path == "/inbox":
        kind = (q.get("kind") or [""])[0]
        return "#/athena/inbox" + (f"?kind={quote(kind, safe='')}" if kind else "")
    if path.startswith("/cases/"):
        return "#/athena/inbox/" + quote(path.split("/")[2], safe="")
    if path.startswith(("/approvals", "/drafts/")):
        return "#/athena/approvals"
    if path == "/knowledge":
        entry = (q.get("entry") or [""])[0].strip()  # one entry, from a search
        return "#/athena/knowledge" + ("?p=" + quote(f"/knowledge?entry={quote(entry, safe='')}", safe="/") if entry else "")
    if path == "/incidents":
        return "#/athena/incidents"
    if path.startswith("/incidents/"):
        return "#/athena/incidents/" + quote(path.split("/")[2], safe="")
    if path == "/guide":  # How Athena works lives only in the chat app
        part = (q.get("s") or [""])[0].strip()
        return "#/athena/guide" + ("?s=" + quote(part, safe="") if part else "")
    full = path + (f"?{query}" if query else "")
    return f"#/athena/{section(path)}?p=" + quote(full, safe="/")


def theme_of(request: Request) -> str:
    """The chat app's theme for a framed page ('light' or 'dark'): the frame's address, else the cookie it left."""
    asked = request.query_params.get(THEME_COOKIE) or request.cookies.get(THEME_COOKIE, "")
    return asked if asked in THEMES else "dark"


def _page(path: str) -> bool:
    if path.startswith(KEEP):
        return False
    return path == "/" or any(path == p or path.startswith(p + "/") for p in PAGES)


def _stays(athena: Athena, request: Request) -> bool:
    """Pages that must open on the console itself even with the chat app in front."""
    path, q = request.url.path, request.query_params
    if path.startswith("/setup") and (q.get("token") or (athena.accounts is not None and not athena.accounts.admins())):
        return True  # first run: the setup link creates the first Admin before anyone can sign in to the chat
    if path == "/login" and (q.get("next") or "").startswith(("/oauth", "/mcp")):
        return True  # someone adding Athena to their own Claude signs in here and goes back to the consent page
    return False


def install(app: FastAPI, athena: Athena) -> None:
    @app.get("/guide", include_in_schema=False)
    async def _guide(request: Request) -> Response:
        """How Athena works (the chat app's #/athena/guide): the console's first-day pages link here."""
        base = chat_base(athena.config)
        if not base:
            raise HTTPException(404, "How Athena works is in the chat app; set web.chat_url to its address")
        target = base.split("#")[0]
        target = target if target.endswith("/") else target + "/"
        return RedirectResponse(target + chat_hash("/guide", request.url.query), status_code=303)

    @app.middleware("http")
    async def _chat_front_door(request: Request, call_next: Any) -> Response:
        base = chat_base(athena.config)
        dest = request.headers.get("sec-fetch-dest", "")
        request.state.embed = bool(base) and (dest == "iframe" or request.query_params.get("embed") == "1")
        request.state.chat_origin = origin(base)
        request.state.theme = theme_of(request) if request.state.embed else "dark"
        if (base and request.method == "GET" and dest == "document" and _page(request.url.path)
                and not _stays(athena, request)):
            target = base.split("#")[0]
            target = target if target.endswith("/") else target + "/"
            return RedirectResponse(target + chat_hash(request.url.path, request.url.query), status_code=303)
        picked = request.query_params.get("athena_project") if request.state.embed else None
        if picked is not None:
            request.state.project = picked  # the chat app's project switcher: this page and the next ones in the frame
        response = await call_next(request)
        if picked is not None:
            from .ui import PROJECT_COOKIE

            if picked:
                response.set_cookie(PROJECT_COOKIE, picked, max_age=365 * 86400, httponly=True, samesite="lax", path="/")
            else:
                response.delete_cookie(PROJECT_COOKIE, path="/")
        if request.state.embed and request.query_params.get(THEME_COOKIE) in THEMES:
            # not HttpOnly: athena.js rewrites it when the chat app's theme changes while a page is open
            response.set_cookie(THEME_COOKIE, request.state.theme, max_age=365 * 86400, samesite="lax", path="/")
        if "text/html" in response.headers.get("content-type", "") and "frame-ancestors" not in response.headers.get(
                "content-security-policy", ""):
            allowed = " ".join(x for x in ("'self'", request.state.chat_origin) if x)
            policy = response.headers.get("content-security-policy")
            response.headers["Content-Security-Policy"] = (f"{policy}; " if policy else "") + f"frame-ancestors {allowed}"
        return response
