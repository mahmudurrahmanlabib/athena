"""AUTH_MODE=athena: people sign in with their own Athena accounts instead of the shared PASSWORD.

The browser only ever talks to this server. Signing in posts the email and password (and a 2FA code) to Athena's
`/api/auth/login`; the session token Athena returns becomes this server's `awl_session` cookie (HttpOnly, the same
rules as the PASSWORD cookie). Every request after that is checked against Athena's `/api/auth/session` with the token
as `Authorization: Bearer`, cached for a few seconds, so disabling an account or resetting its password in Athena signs
the browser out here too. While Athena says the password must change, only the change-password route works.

The dashboard bridge (athena.py) sends the same token, so Athena answers as that person, with their access.
With ATHENA_CONSOLE_COOKIE (Athena's console published on this same host), the token is also set as Athena's own
session cookie, so one sign-in opens both; signing out here ends the session for both.
There is no password reset here: the sign-in page's "Forgot your password?" asks the person to ask an Admin, and
names the Admins when Athena lists them (`/api/account/admins`, open before sign-in, names only).
Athena-specific, and kept in this file so upstream merges stay easy; server.py only calls in.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from datetime import UTC, datetime
from typing import Any

import aiohttp
from aiohttp import web

from .config import Settings

log = logging.getLogger("agentwebui")
TIMEOUT = aiohttp.ClientTimeout(total=20)
CHECK_SECONDS = 30  # how long Athena's answer about a session is trusted before asking again
NO_STORE = {"Cache-Control": "no-store"}
DEFAULT_MAX_AGE = 60 * 60 * 24 * 7
# What a signed-in person who must change their password may still reach (besides server.OPEN_PATHS and /assets/).
DURING_CHANGE = {"/api/logout", "/api/account/password"}
OPEN = {"/api/account/admins"}  # before sign-in too: who to ask for a new password
# Sign-in answers that aren't a wrong guess, so they don't count against this server's limit: a right password
# waiting for its code, and a right temporary password that expired (only an Admin can issue a new one).
NOT_A_WRONG_TRY = {"otp_required", "temp_expired"}
ADMINS_SECONDS = 300  # how long Athena's list of Admins is kept
MAX_ADMINS = 20
SESSIONS = web.AppKey("athena_sessions", dict)  # sha256(token) -> (checked at, Athena's session answer)
ADMINS = web.AppKey("athena_admins", dict)  # "at" -> when asked, "names" -> what Athena answered
SETTINGS = web.AppKey("athena_auth_settings", Settings)


def setup(app: web.Application, settings: Settings) -> None:
    app[SESSIONS] = {}
    app[ADMINS] = {}
    app[SETTINGS] = settings
    app.add_routes([web.post("/api/account/password", change_password), web.get("/api/account/admins", admins)])


def enabled(settings: Settings) -> bool:
    return settings.auth_mode == "athena"


def _key(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _http(app: web.Application) -> aiohttp.ClientSession:
    from .athena import (
        BRIDGE,  # the bridge's client; AUTH_MODE=athena needs ATHENA_URL, so it exists
    )

    http = app[BRIDGE].http
    if http is None:
        raise web.HTTPServiceUnavailable(text='{"error": "Athena is not connected"}', content_type="application/json")
    return http


async def _call(request: web.Request, method: str, path: str, *, token: str | None = None,
                body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    """Ask Athena. The browser's address goes along as X-Forwarded-For, so Athena's sign-in limit and login log see
    the person, not this server (Athena believes it when web.trusted_proxies lists this server)."""
    from .athena import CONFIG_HEADER, note_config
    from .server import _client_ip

    settings = request.app[SETTINGS]
    headers = {"X-Forwarded-For": _client_ip(request) or "", "User-Agent": request.headers.get("User-Agent", "")[:300]}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    async with _http(request.app).request(method, f"{settings.athena_url}{path}", json=body, headers=headers,
                                          timeout=TIMEOUT, allow_redirects=False) as answer:
        try:
            data = await answer.json(content_type=None)
        except (ValueError, aiohttp.ContentTypeError):
            data = {}
        version = answer.headers.get(CONFIG_HEADER)
    await note_config(request.app, version)  # Athena's settings changed: its agents restart when idle
    return answer.status, data if isinstance(data, dict) else {}


def _error(status: int, message: str, code: str | None = None) -> web.Response:
    return web.json_response({"error": message, **({"code": code} if code else {})}, status=status, headers=NO_STORE)


def _unreachable(exc: BaseException) -> web.Response:
    log.warning("Athena is unreachable for sign-in: %s", type(exc).__name__)
    return _error(502, "Athena is unreachable", "athena_unreachable")


async def session_of(request: web.Request, token: str | None) -> dict[str, Any] | None:
    """Athena's answer about a session token, or None when Athena says it's over. Cached for CHECK_SECONDS."""
    if not token or len(token) > 200:
        return None
    cache = request.app[SESSIONS]
    key, now = _key(token), time.monotonic()
    hit = cache.get(key)
    if hit and now - hit[0] < CHECK_SECONDS:
        return hit[1]
    status, data = await _call(request, "GET", "/api/auth/session", token=token)
    if status == 401:
        cache.pop(key, None)
        return None
    if status != 200 or not data.get("signed_in"):
        raise web.HTTPBadGateway(text=f'{{"error": "Athena answered {status} about the session"}}',
                                 content_type="application/json")
    for old in [k for k, (at, _) in cache.items() if now - at >= CHECK_SECONDS]:
        del cache[old]
    cache[key] = (now, data)
    return data


def forget(app: web.Application, token: str | None) -> None:
    if token:
        app[SESSIONS].pop(_key(token), None)


def token_of(request: web.Request) -> str:
    """This server's session cookie; else, with ATHENA_CONSOLE_COOKIE, the console's own session (signed in there, so
    the chat inside the console needs no second sign-in). Athena checks either token the same way."""
    from .server import COOKIE

    token = request.cookies.get(COOKIE, "")
    shared = request.app[SETTINGS].athena_console_cookie
    return token or (request.cookies.get(shared, "") if shared else "")


async def guard(request: web.Request, open_paths: set[str]) -> web.Response | None:
    """For server.guard in athena mode: None lets the request through; otherwise the refusal to send."""
    path = request.path
    if path in open_paths or path in OPEN or path.startswith("/assets/"):
        return None
    try:
        session = await session_of(request, token_of(request))
    except (aiohttp.ClientError, TimeoutError) as exc:
        return _unreachable(exc)
    except web.HTTPException as exc:
        return web.Response(status=exc.status, text=exc.text, content_type="application/json")
    if session is None:
        return _error(401, "sign in first")
    if session.get("must_change_password") and path not in DURING_CHANGE:
        return _error(403, "change your password first", "password_change_required")
    return None


def _public(session: dict[str, Any] | None, settings: Settings) -> dict[str, Any]:
    return {"mode": "athena", "password_required": True, "email_required": True, "signed_in": session is not None,
            "must_change_password": bool(session and session.get("must_change_password")),
            "user": (session or {}).get("user"), "console_url": settings.athena_console_url or None,
            "one_sign_in": bool(settings.athena_console_cookie)}


async def session_state(request: web.Request) -> web.Response:
    settings = request.app[SETTINGS]
    try:
        session = await session_of(request, token_of(request))
    except (aiohttp.ClientError, TimeoutError) as exc:
        return _unreachable(exc)
    return web.json_response(_public(session, settings), headers=NO_STORE)


def _max_age(expires_at: Any) -> int:
    try:
        when = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
    except ValueError:
        return DEFAULT_MAX_AGE
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(60, int((when - datetime.now(UTC)).total_seconds()))


async def login(request: web.Request) -> web.Response:
    """Sign in with an Athena account. This server keeps its own per-address limit too, before Athena's."""
    from . import server

    settings = request.app[SETTINGS]
    tries = request.app[server.LOGINS]
    ip, now = server._client_ip(request), time.monotonic()
    recent = [t for t in tries.get(ip, []) if now - t < server.LOGIN_WINDOW]
    if len(recent) >= server.LOGIN_TRIES:
        return _error(429, "Too many tries. Wait ten minutes, then try again.", "rate_limited")
    body = await server._body(request)
    payload: dict[str, Any] = {"email": str(body.get("email", "")).strip(), "password": str(body.get("password", ""))}
    if str(body.get("otp") or "").strip():
        payload["otp"] = str(body["otp"]).strip()
    try:
        status, data = await _call(request, "POST", "/api/auth/login", body=payload)
    except (aiohttp.ClientError, TimeoutError) as exc:
        return _unreachable(exc)
    if status == 200 and data.get("token"):
        tries.pop(ip, None)
        token = str(data.pop("token"))
        request.app[SESSIONS][_key(token)] = (time.monotonic(), data)
        response = web.json_response(_public(data, settings), headers=NO_STORE)
        max_age = _max_age(data.get("expires_at"))
        response.set_cookie(server.COOKIE, token, max_age=max_age, **server._cookie_options(request))
        if settings.athena_console_cookie:  # Athena's console on this host: the same session, no second sign-in
            response.set_cookie(settings.athena_console_cookie, token, max_age=max_age, path="/", **server._cookie_options(request))
        return response
    code = str(data.get("code") or "")
    if status in (401, 403, 429) and (status != 403 or code):
        if code not in NOT_A_WRONG_TRY:
            tries[ip] = [*recent, now]
            await asyncio.sleep(1)
        if code == "temp_expired":
            return _error(status, "Your temporary password has expired. Ask an Admin for a new one.", code)
        return _error(status, str(data.get("error") or "Wrong email or password."), code or None)
    log.warning("Athena answered %s to a sign-in", status)
    return _error(502, f"Athena answered {status}")


async def admins(request: web.Request) -> web.Response:
    """The names of Athena's Admins, for "Forgot your password?": only an Admin can reset one. Names only, kept for a
    few minutes. An Athena that doesn't list them (or doesn't answer) gives an empty list, and the page says
    "an Admin" instead."""
    if not enabled(request.app[SETTINGS]):
        return _error(404, "only with AUTH_MODE=athena")
    cache, now = request.app[ADMINS], time.monotonic()
    if "names" not in cache or now >= cache["until"]:
        names: list[str] = []
        keep = ADMINS_SECONDS
        try:
            status, data = await _call(request, "GET", "/api/auth/admins")
            listed = data.get("admins") if status == 200 else None
            for item in listed if isinstance(listed, list) else []:
                name = item.get("name") if isinstance(item, dict) else item
                if isinstance(name, str) and name.strip() and len(names) < MAX_ADMINS:
                    names.append(" ".join(name.split())[:80])
        except (aiohttp.ClientError, TimeoutError, web.HTTPException) as exc:
            log.warning("couldn't list Athena's Admins: %s", type(exc).__name__)
            keep = 30  # Athena is away: ask again soon, but not for every visitor
        cache.update(until=now + keep, names=names)
    return web.json_response({"admins": cache["names"]}, headers=NO_STORE)


async def logout(request: web.Request) -> web.Response:
    from . import server

    token = token_of(request)
    if token:
        try:
            await _call(request, "POST", "/api/auth/logout", token=token)
        except (aiohttp.ClientError, TimeoutError, web.HTTPException) as exc:
            log.warning("couldn't end the Athena session: %s", type(exc).__name__)
        forget(request.app, token)
    response = web.json_response({"signed_in": False}, headers=NO_STORE)
    response.del_cookie(server.COOKIE, **server._cookie_options(request))
    if request.app[SETTINGS].athena_console_cookie:
        response.del_cookie(request.app[SETTINGS].athena_console_cookie, path="/", **server._cookie_options(request))
    return response


async def change_password(request: web.Request) -> web.Response:
    """The signed-in person's own password, changed in Athena. Their other sessions end; this one stays."""
    from . import server

    if not enabled(request.app[SETTINGS]):
        return _error(404, "passwords are changed in .env (PASSWORD) unless AUTH_MODE=athena")
    body = await server._body(request)
    token = token_of(request)
    try:
        status, data = await _call(request, "POST", "/api/auth/password", token=token,
                                   body={"current_password": str(body.get("current_password", "")),
                                         "new_password": str(body.get("new_password", ""))})
    except (aiohttp.ClientError, TimeoutError) as exc:
        return _unreachable(exc)
    forget(request.app, token)
    if status == 200:
        return web.json_response({"ok": True, "must_change_password": False}, headers=NO_STORE)
    if status == 401:
        return _error(401, "sign in first")
    detail = data.get("detail") or data.get("error") or f"Athena answered {status}"
    return _error(422 if status in (400, 422) else 502, str(detail))
