"""The Athena dashboard's bridge. `/api/athena/{path}` forwards a short list of Athena's reviewer endpoints to
ATHENA_URL/api/{path}, signed in as ATHENA_REVIEWER with ATHENA_REVIEWER_TOKEN, so the token never reaches the
browser. With AUTH_MODE=athena it signs in as the person instead, with their own Athena session (athena_auth.py), so
Athena shows and allows only what that person may. It sits behind the server's guard like every other route: the session, the JSON rule and the cross-site
check apply before anything is forwarded. Athena-specific, and kept in this file so upstream merges stay easy."""
from __future__ import annotations

import base64
import logging
import re
from dataclasses import dataclass

import aiohttp
from aiohttp import web

from .config import Settings

log = logging.getLogger("agentwebui")
TIMEOUT = aiohttp.ClientTimeout(total=30)
NO_STORE = {"Cache-Control": "no-store"}  # cases, drafts and customers: never kept in a cache
_ID = r"[A-Za-z0-9_-]+"
# Everything the dashboard reads or does; any other path or method is a 404 and never reaches Athena.
# The home and the Setup tab also read the person's own morning, projects and profile (`me/…`), the setup checklist
# and Health; they save the person's own profile (PUT) and test a connector. Athena decides who may: an older Athena
# without a route answers 404 and the page leaves that part out.
ALLOWED = {
    "GET": re.compile(rf"inbox|status|usage|metrics|cases|cases/{_ID}|drafts|incidents|incidents/{_ID}|knowledge"
                      r"|me/morning|me/projects|me/profile|setup|health/details"),
    "POST": re.compile(rf"cases/{_ID}/work|drafts/{_ID}/(?:approve|reject|edit)|knowledge|knowledge/{_ID}/status"
                       rf"|connectors/{_ID}/test"),
    "PUT": re.compile(r"me/profile"),
}


@dataclass
class Bridge:
    url: str
    reviewer: str
    authorization: str  # the Basic header, made here: aiohttp's BasicAuth is deprecated and its successor is new
    http: aiohttp.ClientSession | None = None
    per_person: bool = False  # AUTH_MODE=athena: each request carries the signed-in person's own session


BRIDGE = web.AppKey("athena", Bridge)


def setup(app: web.Application, settings: Settings) -> None:
    """Add the route. With ATHENA_URL set, the bridge also gets its own HTTP client for the app's lifetime."""
    enabled = bool(settings.athena_url)
    pair = f"{settings.athena_reviewer}:{settings.athena_reviewer_token}".encode()
    app[BRIDGE] = Bridge(settings.athena_url, settings.athena_reviewer, f"Basic {base64.b64encode(pair).decode()}",
                         per_person=settings.auth_mode == "athena")
    app.add_routes([web.get("/api/athena/{path:.+}", forward, allow_head=False),
                    web.post("/api/athena/{path:.+}", forward),
                    web.put("/api/athena/{path:.+}", forward)])
    if enabled:
        app.cleanup_ctx.append(_client)


def client_config(settings: Settings) -> dict[str, bool]:
    """What the page needs to know: whether to show the dashboard."""
    return {"enabled": bool(settings.athena_url)}


async def _client(app: web.Application):
    async with aiohttp.ClientSession() as http:
        app[BRIDGE].http = http
        yield
        app[BRIDGE].http = None


def _error(status: int, message: str) -> web.Response:
    return web.json_response({"error": message}, status=status, headers=NO_STORE)


async def forward(request: web.Request) -> web.Response:
    """Athena's status and JSON as they are. Two exceptions: Athena refusing our reviewer becomes a 502, because a
    401 here means the browser's own session ended; and an answer that isn't JSON becomes a 502. In athena mode the
    session *is* the browser's, so Athena's 401 passes through and signs the page out."""
    bridge = request.app[BRIDGE]
    path = request.match_info["path"]
    if bridge.http is None:
        return _error(404, "the Athena dashboard is off: set ATHENA_URL in .env")
    if not ALLOWED[request.method].fullmatch(path):
        return _error(404, "no such Athena route")
    body = None
    if request.method in ("POST", "PUT"):
        try:
            body = await request.json() if request.can_read_body else {}
        except ValueError:
            return _error(400, "invalid JSON")
        if not isinstance(body, dict):
            return _error(400, "expected an object")
    authorization = bridge.authorization
    if bridge.per_person:
        from .athena_auth import token_of

        authorization = f"Bearer {token_of(request)}"
    try:
        async with bridge.http.request(request.method, f"{bridge.url}/api/{path}", params=request.query, json=body,
                                       headers={"Authorization": authorization}, timeout=TIMEOUT,
                                       allow_redirects=False) as upstream:
            status, kind, data = upstream.status, upstream.content_type, await upstream.read()
    except (aiohttp.ClientError, TimeoutError) as exc:
        log.warning("Athena at %s is unreachable: %s", bridge.url, type(exc).__name__)
        return _error(502, "Athena is unreachable")
    if status == 401 and bridge.per_person:
        from .athena_auth import forget, token_of

        forget(request.app, token_of(request))
        return _error(401, "your Athena session ended; sign in again")
    if status == 401:
        log.warning("Athena refused reviewer %r: check ATHENA_REVIEWER and ATHENA_REVIEWER_TOKEN", bridge.reviewer)
        return _error(502, "Athena refused this server's reviewer: check ATHENA_REVIEWER and ATHENA_REVIEWER_TOKEN")
    if not data:
        return web.Response(status=status, headers=NO_STORE)
    if kind != "application/json":
        return _error(502, f"Athena answered {status} without JSON")
    return web.Response(body=data, status=status, content_type="application/json", headers=NO_STORE)
