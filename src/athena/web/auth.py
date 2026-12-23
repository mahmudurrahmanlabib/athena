"""Signing in (PRD R15): the console, the JSON API and Agent WebUI, plus Settings → Users, Access and Sign-ins.

With `features: {accounts: true}` people sign in with the email and password an Admin gave them:
- the console uses a session cookie (HttpOnly, SameSite=Strict, Secure over HTTPS) and the page at /login;
- Agent WebUI posts the sign-in to /api/auth/login and sends the session token back as `Authorization: Bearer`;
- HTTP Basic with a reviewer's id and token from athena.yaml still works for scripts and the dashboard bridge.
Without the flag only that HTTP Basic sign-in exists, exactly as before, and none of these pages do.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import ipaddress
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlparse

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.types import ASGIApp, Message, Receive, Send
from starlette.types import Scope as ASGIScope

from .. import permissions
from ..accounts import REVIEWER_ROLES, ROLE_LABELS, AccountError, NotAllowed, normalize_email, principal_of, user_row
from ..identity import GONE_WORDS, Principal, read_only, read_only_words
from ..scope import Scope, scope_for
from ..secretbox import SecretBoxError

if TYPE_CHECKING:
    from collections.abc import Callable

    from ..runtime import Athena

COOKIE = "athena_session"
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
# What an account that must change its password may still reach.
DURING_CHANGE = {"/api/auth/session", "/api/auth/password", "/api/auth/logout", "/account", "/account/password", "/logout"}
# The only writes a Viewer may make (round 8: Viewers see everything and change nothing): their own sign-in essentials
# (sign out, their password, two-factor, an MCP client's sign-in), chatting with Athena (whose tools refuse a Viewer
# anything that changes something: tools.Toolbox.call), its read-aloud and dictation, marking their own notifications
# seen, and searching (a read; a POST only to keep the words out of addresses). Every other POST, PUT, PATCH and DELETE
# is refused in WebAuth.require.
VIEWER_WRITES = frozenset({
    "/api/auth/login", "/api/auth/logout", "/api/auth/password", "/login", "/logout", "/account/password",
    *(f"{base}/{verb}" for base in ("/api/auth/totp", "/account/totp") for verb in ("setup", "enable", "disable")),
    "/oauth/consent", "/api/chat", "/api/chats/messages", "/api/ag-ui", "/api/voice/speak", "/api/voice/transcribe",
    "/notifications/seen", "/api/me/notifications/seen", "/api/search",
})
LOGIN_ERRORS = {
    "bad_credentials": (401, "Wrong email or password."),
    "otp_required": (401, "Enter the 6-digit code from your authenticator app."),
    "bad_otp": (401, "That code didn't match. Try the next one."),
    "rate_limited": (429, "Too many tries. Wait a few minutes, then try again."),
    "temp_expired": (401, "Your temporary password has expired. Ask your admin for a new one."),
}
_EMAILISH = re.compile(r"^[^@\s<>\"']{1,64}@[^@\s<>\"']{1,190}$")


class LoginRequired(Exception):
    def __init__(self, next_url: str):
        self.next_url = next_url


class GoTo(Exception):
    def __init__(self, url: str):
        self.url = url


@dataclass
class Who:
    principal: Principal
    via: str  # cookie | bearer | basic
    token: str | None = None
    must_change: bool = False


class CheckOnArrival:
    """Ask again who is sending, once a request's whole body is in. A route decides what someone may do before it reads
    the body, and the sender chooses how long that takes: meanwhile an Admin may have changed their role, taken a
    permission or a product away, or signed them out. Innermost, so the refusal is an answer like any other."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: ASGIScope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] in SAFE_METHODS:
            return await self.app(scope, receive, send)
        answering = False

        async def arriving() -> Message:
            message = await receive()
            if message["type"] == "http.request" and not message.get("more_body") and not answering:
                still = scope.get("state", {}).get("still_allowed")  # set by WebAuth.require; none before it ran
                if still is not None:
                    still()
            return message

        async def sending(message: Message) -> None:
            nonlocal answering
            answering = True
            await send(message)

        await self.app(scope, arriving, sending)


def _narrower(before: frozenset[str] | None, now: frozenset[str] | None) -> bool:
    return now is not None and (before is None or bool(before - now))


@dataclass(frozen=True)
class Reach:
    """What someone may do at one moment, to tell whether they lost any of it since."""

    role: str
    max_level: int
    config: permissions.RoleConfig | None  # None for an Admin, who may do everything
    scope: Scope

    @classmethod
    def of(cls, p: Principal) -> Reach:
        return cls(p.role, p.max_level, permissions.current().get(p.role), scope_for(p))

    def lost_since(self, before: Reach) -> bool:
        if self.role != before.role or self.max_level < before.max_level:
            return True
        if self.config is not None and before.config is not None and (
                self.config.cap < before.config.cap or any(on and not self.config.perms.get(k) for k, on in before.config.perms.items())):
            return True
        was, now = before.scope, self.scope
        if any(now.levels.get(k, self.max_level) < was.levels.get(k, before.max_level) for k in was.levels.keys() | now.levels.keys()):
            return True
        return (not now.everything and (was.everything or bool(was.products - now.products) or (was.unassigned and not now.unassigned))
                or _narrower(was.inboxes, now.inboxes) or _narrower(was.mailboxes, now.mailboxes))


class WebAuth:
    def __init__(self, athena: Athena, templates: Jinja2Templates):
        self.athena = athena
        self.accounts = athena.accounts  # None while the `accounts` flag is off
        self.templates = templates
        self.networks = [ipaddress.ip_network(n, strict=False) for n in athena.config.web.trusted_proxies]

    @property
    def on(self) -> bool:
        return self.accounts is not None

    # ----- who is asking ----------------------------------------------------------------

    def _trusted(self, host: str | None) -> bool:
        try:
            ip = ipaddress.ip_address(host or "")
        except ValueError:
            return False
        return any(ip in n for n in self.networks)

    def client_ip(self, request: Request) -> str:
        """The browser's address. A trusted proxy (web.trusted_proxies, such as Agent WebUI or nginx) may say it in
        X-Forwarded-For; the right-most address that isn't itself a trusted proxy is the client."""
        peer = request.client.host if request.client else ""
        if not self._trusted(peer):
            return peer
        hops = [h.strip() for h in request.headers.get("x-forwarded-for", "").split(",") if h.strip()]
        for hop in reversed(hops):
            if not self._trusted(hop):
                return hop
        return hops[0] if hops else peer

    def secure(self, request: Request) -> bool:
        if self.athena.config.web.public_url.startswith("https://") or request.url.scheme == "https":
            return True
        proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip()
        return proto == "https" and self._trusted(request.client.host if request.client else None)

    def identify(self, request: Request) -> Who | None:
        scheme, _, value = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() == "basic":
            return self._basic(value.strip())
        if not self.on:
            return None
        if scheme.lower() == "bearer" and value.strip():
            token, via = value.strip(), "bearer"
        else:
            token, via = request.cookies.get(COOKIE), "cookie"
        live = self.accounts.session(token) if token else None  # type: ignore[union-attr]
        if live is None:
            return None
        user, _ = live
        return Who(principal_of(user), via, token, user.must_change_password)

    def _basic(self, value: str) -> Who | None:
        """A reviewer from athena.yaml with their token: the console and API sign-in from before accounts."""
        try:
            name, _, password = base64.b64decode(value, validate=True).decode().partition(":")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            return None
        r = self.athena.config.reviewer(name)
        if r is None or not r.token or not hmac.compare_digest(r.token.encode(), password.encode()):
            return None
        p = self.athena.identity.get(name)  # with accounts on, a disabled account can't use its yaml token either
        return Who(p, "basic") if p else None

    def require(self, request: Request) -> Principal:
        who = self.identify(request)
        path = request.url.path
        page = request.method in ("GET", "HEAD") and not path.startswith("/api/")
        if who is None:
            if self.on and page:
                raise LoginRequired(path + (f"?{request.url.query}" if request.url.query else ""))
            raise HTTPException(401, "sign in first" if self.on else "unknown reviewer",
                                headers={"WWW-Authenticate": 'Basic realm="Athena"'})
        if who.via == "cookie" and request.method not in SAFE_METHODS:
            self.check_origin(request)
        if who.must_change and path not in DURING_CHANGE:
            if page:
                raise GoTo("/account/password")
            raise HTTPException(403, "change your password first (POST /api/auth/password)")
        if request.method not in SAFE_METHODS and path not in VIEWER_WRITES:
            # The real guards: whatever a page shows, someone read-only (a Viewer by default) changes nothing, and a
            # write in an area (People, Settings, connections, goals and routines: permissions.AREAS) needs that
            # area's permission (Settings → Roles & permissions), whatever the route itself checks.
            if read_only(who.principal):
                raise HTTPException(403, read_only_words(who.principal))
            area = permissions.area_of(path)
            if area is not None and permissions.lacks(who.principal, area):
                raise HTTPException(403, permissions.only_words(area))
        request.state.who = who
        if request.method not in SAFE_METHODS and not hasattr(request.state, "still_allowed"):
            before = Reach.of(who.principal)
            request.state.still_allowed = lambda: self._still_allowed(request, who.principal.id, before)
        return who.principal

    def _still_allowed(self, request: Request, person: str, before: Reach) -> None:
        """Refuse a request whose sender may do less than when it started, or is no longer signed in."""
        who = self.identify(request)
        if who is None or (who.must_change and request.url.path not in DURING_CHANGE):
            raise HTTPException(403, GONE_WORDS if self.athena.identity.get(person) is None else
                                "you were signed out while this was being sent, so nothing was saved: sign in again")
        if Reach.of(who.principal).lost_since(before):
            raise HTTPException(403, "what you may do changed while this was being sent, so it stopped: reload the page")

    def require_admin(self, request: Request) -> Principal:
        """The Admin pages (People, Settings, connections, Health…): open to those who see every product (Admins,
        Leads and Viewers by default; Viewers read them, require refuses their writes) and to those who hold the
        page's permission (permissions.opens). A Lead never changes an Admin's account: accounts.Accounts.check_actor."""
        p = self.require(request)
        if not permissions.opens(p, request.url.path):
            raise HTTPException(403, "your role can't open this page: an Admin sets what each role may do in Settings → "
                                     "Roles & permissions")
        return p

    def require_manager(self, request: Request) -> Principal:
        """Those who manage People (Admins and Leads by default), reads included (someone read-only gets the same 403
        as for any write)."""
        p = self.require(request)
        if not permissions.allows(p, "people"):
            raise HTTPException(403, read_only_words(p) if read_only(p) else permissions.only_words("people"))
        return p

    def require_owner(self, request: Request) -> Principal:
        """Admins only, whatever Settings → Roles & permissions says: what would let someone change an Admin's account
        (athena.yaml reviewers, the first Admin) or what others may do (the permissions themselves)."""
        p = self.require(request)
        if p.role != "admin":
            raise HTTPException(403, read_only_words(p) if read_only(p) else "only Admins can do that")
        return p

    def check_origin(self, request: Request) -> None:
        """A browser always names the page a cross-site POST comes from; refuse any that isn't us or an allowed origin."""
        origin = request.headers.get("origin")
        if not origin:
            return
        allowed = self.athena.config.web.cors_origins
        if urlparse(origin).netloc != request.headers.get("host", "") and origin.rstrip("/") not in allowed:
            raise HTTPException(403, "cross-site request refused")

    # ----- cookies ----------------------------------------------------------------------

    def set_cookie(self, response: Response, request: Request, token: str) -> None:
        hours = self.accounts.settings().session_hours  # type: ignore[union-attr]
        response.set_cookie(COOKIE, token, max_age=int(hours * 3600), httponly=True, samesite="strict",
                            secure=self.secure(request), path="/")

    def clear_cookie(self, response: Response, request: Request) -> None:
        response.delete_cookie(COOKIE, httponly=True, samesite="strict", secure=self.secure(request), path="/")

    # ----- routes -----------------------------------------------------------------------

    def install(self, app: FastAPI, *, page: Callable[..., HTMLResponse], csrf: Callable[[Any], str],
                check_csrf: Callable[[Any, str], None]) -> None:
        @app.exception_handler(LoginRequired)
        async def _login_required(request: Request, exc: LoginRequired) -> HTMLResponse:
            return self._login_page(request, next_url=exc.next_url, status=401)

        @app.exception_handler(GoTo)
        async def _go(request: Request, exc: GoTo) -> RedirectResponse:
            return RedirectResponse(exc.url, status_code=303)

        if not self.on:
            return
        accounts = self.accounts
        assert accounts is not None
        require, admin = self.require, self.require_admin
        if self.athena.access is not None:  # features.team_scope: Settings → Teams (before /settings/users/{id}/{verb})
            from . import teams

            teams.install(app, self.athena, page=page, check_csrf=check_csrf, require=require, admin=admin)
        if self.athena.setup is not None:  # features.setup_ui: /setup, Settings → Health, Test connection
            from . import setup_routes

            setup_routes.install(app, self.athena, self, page=page, check_csrf=check_csrf)
        if self.athena.connector_store is not None:  # features.connector_store: /api/connectors, Settings → Connectors
            from . import connectors_api

            connectors_api.install(app, self.athena, page=page, require=require)

        def ip_ua(request: Request) -> dict[str, str]:
            return {"ip": self.client_ip(request), "user_agent": request.headers.get("user-agent", "")[:300]}

        def session_who(request: Request) -> Who:
            who: Who = request.state.who
            if who.via == "basic":
                raise HTTPException(403, "sign in with your email and password for this")
            return who

        # --- sign-in, both for the console (forms) and Agent WebUI (JSON) ---

        @app.get("/login", response_class=HTMLResponse, include_in_schema=False)
        async def login_page(request: Request, next: str = "/") -> Response:
            who = self.identify(request)
            if who is not None and who.via == "cookie":
                return RedirectResponse(safe_next(next), status_code=303)
            return self._login_page(request, next_url=next)

        @app.post("/login", include_in_schema=False)
        async def login_form(request: Request, email: str = Form(""), password: str = Form(""), otp: str = Form(""),
                             next: str = Form("/")) -> Response:
            self.check_origin(request)
            result = accounts.login(email, password, otp=otp or None, **ip_ua(request))
            if not result.ok:
                status, message = LOGIN_ERRORS[result.reason]
                return self._login_page(request, next_url=next, email=email, error=message, status=status,
                                        ask_otp=result.reason in ("otp_required", "bad_otp"))
            target = "/account/password" if result.user.must_change_password else safe_next(next)
            response = RedirectResponse(target, status_code=303)
            self.set_cookie(response, request, result.token or "")
            return response

        @app.get("/login/forgot", response_class=HTMLResponse, include_in_schema=False)
        async def forgot_page(request: Request, email: str = "") -> HTMLResponse:
            """No self-service reset: tell the person to ask an Admin, by name (never their emails), with a message to copy."""
            email = normalize_email(email)
            admins = sorted(({"name": (u.name or "").strip()} for u in accounts.admins()),
                            key=lambda a: (not a["name"], a["name"].lower()))
            return self.templates.TemplateResponse(
                request, "login_forgot.html", {"org": self.athena.config.organization_name, "host": self.host(request),
                                               "admins": admins, "email": email if _EMAILISH.match(email) else "",
                                               "totp_allowed": accounts.settings().totp_allowed})

        @app.get("/api/auth/admins", tags=["auth"])
        async def admin_names() -> JSONResponse:
            """Who can reset a password, for sign-in pages elsewhere (the chat app's "Forgot your password?"). Works
            signed out, so it gives names only: never emails or ids. Admins without a name aren't listed."""
            names = sorted({" ".join((u.name or "").split()) for u in accounts.admins()} - {""}, key=str.lower)
            return JSONResponse({"admins": [{"name": n} for n in names]}, headers={"Cache-Control": "no-store"})

        @app.post("/logout", include_in_schema=False)
        async def logout_form(request: Request) -> Response:
            self.check_origin(request)
            accounts.logout(request.cookies.get(COOKIE), **ip_ua(request))
            response = RedirectResponse("/login", status_code=303)
            self.clear_cookie(response, request)
            return response

        @app.post("/api/auth/login", tags=["auth"])
        async def api_login(request: Request, payload: dict[str, Any]) -> Response:
            """Email and password (and `otp` once 2FA is on). Sets the session cookie and also returns the token, for
            a same-site proxy such as Agent WebUI to send back as `Authorization: Bearer`."""
            self.check_origin(request)
            result = accounts.login(str(payload.get("email", "")), str(payload.get("password", "")),
                                    otp=str(payload.get("otp") or "") or None, **ip_ua(request))
            if not result.ok:
                status, message = LOGIN_ERRORS[result.reason]
                return JSONResponse({"error": message, "code": result.reason}, status_code=status)
            body = {**_session_body(result.user, result.session), "token": result.token}
            response = JSONResponse(body, headers={"Cache-Control": "no-store"})
            self.set_cookie(response, request, result.token or "")
            return response

        @app.get("/api/auth/session", tags=["auth"])
        async def api_session(request: Request) -> Response:
            who = self.identify(request)
            if who is None:
                return JSONResponse({"error": "sign in first", "signed_in": False}, status_code=401)
            if who.via == "basic":
                p = who.principal
                return JSONResponse({"signed_in": True, "via": "basic", "must_change_password": False,
                                     "user": {"id": p.id, "name": p.name, "email": p.email, "role": p.role, "max_level": p.max_level,
                                              "can": permissions.effective(p)}})
            live = accounts.session(who.token)
            assert live is not None
            return JSONResponse({**_session_body(*live), "via": who.via}, headers={"Cache-Control": "no-store"})

        @app.post("/api/auth/logout", tags=["auth"])
        async def api_logout(request: Request) -> Response:
            who = self.identify(request)
            if who is not None and who.token:
                accounts.logout(who.token, **ip_ua(request))
            response = JSONResponse({"signed_in": False})
            self.clear_cookie(response, request)
            return response

        @app.post("/api/auth/password", tags=["auth"])
        async def api_password(request: Request, payload: dict[str, Any], p: Principal = Depends(require)) -> dict[str, Any]:
            who = session_who(request)
            try:
                accounts.change_password(p.id, str(payload.get("current_password", "")), str(payload.get("new_password", "")),
                                         keep_session=who.token)
            except AccountError as e:
                raise HTTPException(422, str(e)) from None
            return {"ok": True, "must_change_password": False}

        @app.post("/api/auth/totp/{verb}", tags=["auth"])
        async def api_totp(verb: str, request: Request, payload: dict[str, Any], p: Principal = Depends(require)) -> dict[str, Any]:
            session_who(request)
            try:
                if verb == "setup":
                    secret, uri = accounts.begin_totp(p.id)
                    return {"secret": secret, "uri": uri}
                if verb == "enable":
                    accounts.enable_totp(p.id, str(payload.get("code", "")))
                    return {"totp_enabled": True}
                if verb == "disable":
                    accounts.disable_totp(p.id, by=p.id, password=str(payload.get("password", "")))
                    return {"totp_enabled": False}
            except (AccountError, SecretBoxError) as e:
                raise HTTPException(422, str(e)) from None
            raise HTTPException(404)

        # --- the console: your account ---

        @app.get("/account", response_class=HTMLResponse, include_in_schema=False)
        async def account_page(request: Request, p: Principal = Depends(require)) -> HTMLResponse:
            return page(request, "account.html", p, user=accounts.get(p.id), via=request.state.who.via,
                        settings=accounts.settings(), labels=ROLE_LABELS)

        @app.get("/account/password", response_class=HTMLResponse, include_in_schema=False)
        async def password_page(request: Request, p: Principal = Depends(require)) -> HTMLResponse:
            user, settings = accounts.get(p.id), accounts.settings()
            if user is not None and user.must_change_password and request.state.who.via != "basic":
                return page(request, "account_password.html", p, user=user, settings=settings,
                            role_label=ROLE_LABELS.get(p.role, p.role), **self._first_password(user, p, settings))
            return page(request, "account.html", p, user=user, via=request.state.who.via,
                        settings=settings, labels=ROLE_LABELS, focus="password")

        @app.post("/account/password", include_in_schema=False)
        async def password_form(request: Request, token: str = Form(""), current_password: str = Form(""),
                                new_password: str = Form(""), confirm_password: str = Form(""), totp: str = Form(""),
                                p: Principal = Depends(require)) -> Response:
            check_csrf(p, token)
            who = session_who(request)
            first = who.must_change
            try:
                if new_password != confirm_password:
                    raise AccountError("the two new passwords don't match")
                accounts.change_password(p.id, current_password, new_password, keep_session=who.token)
            except AccountError as e:
                return RedirectResponse(f"/account/password?error={quote(str(e))}", status_code=303)
            who.must_change = False
            user = accounts.get(p.id)
            if totp == "on" and accounts.settings().totp_allowed and user is not None and not user.totp_enabled:
                try:  # "Turn on two-factor sign-in" on the first-password page: straight to the key and its code
                    secret, uri = accounts.begin_totp(p.id)
                except (AccountError, SecretBoxError) as e:
                    return RedirectResponse(f"/account?done=password&error={quote(str(e))}", status_code=303)
                return page(request, "account.html", p, user=user, via=who.via, settings=accounts.settings(),
                            labels=ROLE_LABELS, totp_secret=secret, totp_uri=uri)
            return RedirectResponse(self._after_first_password(request, p) if first else "/account?done=password", status_code=303)

        @app.post("/account/totp/{verb}", include_in_schema=False)
        async def totp_form(verb: str, request: Request, token: str = Form(""), code: str = Form(""), password: str = Form(""),
                            p: Principal = Depends(require)) -> Response:
            check_csrf(p, token)
            session_who(request)
            try:
                if verb == "setup":
                    secret, uri = accounts.begin_totp(p.id)
                    return page(request, "account.html", p, user=accounts.get(p.id), via="cookie", settings=accounts.settings(),
                                labels=ROLE_LABELS, totp_secret=secret, totp_uri=uri)
                if verb == "enable":
                    accounts.enable_totp(p.id, code)
                elif verb == "disable":
                    accounts.disable_totp(p.id, by=p.id, password=password)
                else:
                    raise HTTPException(404)
            except (AccountError, SecretBoxError) as e:
                return RedirectResponse(f"/account?error={quote(str(e))}", status_code=303)
            return RedirectResponse(f"/account?done=totp-{verb}", status_code=303)

        # --- Settings → People (Admins): the list, a person's access, inviting (web/people.py) ---

        from . import people

        people.install(app, self.athena, self, page=page, check_csrf=check_csrf)

        @app.get("/settings/access", response_class=HTMLResponse, include_in_schema=False)
        async def access_page(request: Request, p: Principal = Depends(admin)) -> HTMLResponse:
            return page(request, "settings_access.html", p, settings=accounts.settings())

        @app.post("/settings/access", include_in_schema=False)
        async def access_form(request: Request, p: Principal = Depends(admin)) -> Response:
            form = {k: v for k, v in (await request.form()).items() if isinstance(v, str)}
            check_csrf(p, form.pop("token", ""))
            changes: dict[str, Any] = {
                "allowed_email_domains": [d for d in str(form.get("allowed_email_domains", "")).replace(",", " ").split() if d],
                "password_min_length": form.get("password_min_length") or 12,
                "session_hours": form.get("session_hours") or 168,
                "login_max_tries": form.get("login_max_tries") or 8,
                "login_window_minutes": form.get("login_window_minutes") or 10,
            }
            for flag in ("password_require_mixed_case", "password_require_digit", "password_require_symbol", "totp_allowed"):
                changes[flag] = form.get(flag) == "on"
            if "temp_password_hours" in form:  # Settings → Access: people (temporary passwords and photos)
                changes["temp_password_hours"] = form.get("temp_password_hours") or 72
                changes["gravatar_lookup"] = form.get("gravatar_lookup") == "on"
            try:
                accounts.update_settings(changes, by=p.id)
            except AccountError as e:
                return RedirectResponse(f"/settings/access?error={quote(str(e))}", status_code=303)
            return RedirectResponse("/settings/access?done=saved", status_code=303)

        @app.get("/settings/sign-ins", response_class=HTMLResponse, include_in_schema=False)
        async def signins_page(request: Request, p: Principal = Depends(admin)) -> HTMLResponse:
            return page(request, "settings_signins.html", p, events=accounts.login_events(limit=300))

        # --- the same, as JSON (Admins) ---

        @app.get("/api/people/directory", tags=["users"])
        async def people_directory(p: Principal = Depends(require)) -> JSONResponse:
            """Everyone with an active account, for any signed-in person: whom a chat can be shared with in the chat
            app (round 10, private chats). Id, name and email only; no roles, products or sign-in details."""
            people = [{"id": u.id, "name": " ".join((u.name or "").split()) or u.id, "email": u.email or ""}
                      for u in accounts.list(include_disabled=False)]
            return JSONResponse({"people": people, "me": p.id}, headers={"Cache-Control": "no-store"})

        @app.get("/api/users", tags=["users"])
        async def api_users(p: Principal = Depends(admin)) -> list[dict[str, Any]]:
            return [user_row(u) for u in accounts.list()]

        @app.post("/api/users", tags=["users"], status_code=201)
        async def api_create_user(payload: dict[str, Any], p: Principal = Depends(admin)) -> dict[str, Any]:
            """Returns the temporary password once (`temporary_password`). The person must change it at first sign-in."""
            try:
                user, temp = accounts.create(by=p.id, source="api", **_user_fields(payload, json=True))
            except (AccountError, TypeError) as e:
                raise HTTPException(_status(e), str(e)) from None
            return {**user_row(user), "temporary_password": temp}

        @app.get("/api/users/{user_id}", tags=["users"])
        async def api_user(user_id: str, p: Principal = Depends(admin)) -> dict[str, Any]:
            user = accounts.get(user_id)
            if user is None:
                raise HTTPException(404, "no such account")
            return user_row(user)

        @app.patch("/api/users/{user_id}", tags=["users"])
        async def api_update_user(user_id: str, payload: dict[str, Any], p: Principal = Depends(admin)) -> dict[str, Any]:
            try:
                return user_row(accounts.update(user_id, by=p.id, **_user_fields(payload, json=True, editing=True)))
            except (AccountError, TypeError) as e:
                raise HTTPException(_status(e), str(e)) from None

        @app.post("/api/users/{user_id}/reset-password", tags=["users"])
        async def api_reset_password(user_id: str, p: Principal = Depends(admin)) -> dict[str, Any]:
            try:
                return {"id": user_id, "temporary_password": accounts.reset_password(user_id, by=p.id), "must_change_password": True}
            except AccountError as e:
                raise HTTPException(_status(e), str(e)) from None

        @app.post("/api/users/{user_id}/reset-2fa", tags=["users"])
        async def api_reset_totp(user_id: str, p: Principal = Depends(admin)) -> dict[str, Any]:
            try:
                accounts.disable_totp(user_id, by=p.id)
            except AccountError as e:
                raise HTTPException(_status(e, 404), str(e)) from None
            return {"id": user_id, "totp_enabled": False}

        @app.get("/api/access", tags=["users"])
        async def api_access(p: Principal = Depends(admin)) -> dict[str, Any]:
            return accounts.settings().model_dump()

        @app.put("/api/access", tags=["users"])
        async def api_update_access(payload: dict[str, Any], p: Principal = Depends(admin)) -> dict[str, Any]:
            try:
                return accounts.update_settings(payload, by=p.id).model_dump()
            except AccountError as e:
                raise HTTPException(422, str(e)) from None

        @app.get("/api/auth/events", tags=["users"])
        async def api_login_events(limit: int = 200, user_id: str | None = None, p: Principal = Depends(admin)) -> list[dict[str, Any]]:
            """The login audit log: every sign-in attempt, sign-out and password change, newest first."""
            return accounts.login_events(limit=limit, user_id=user_id)

    def _login_page(self, request: Request, *, next_url: str = "/", email: str = "", error: str = "", status: int = 200,
                    ask_otp: bool = False) -> HTMLResponse:
        return self.templates.TemplateResponse(
            request, "login.html", {"org": self.athena.config.organization_name, "next": safe_next(next_url), "email": email,
                                    "error": error, "ask_otp": ask_otp, "on": self.on, "host": self.host(request)},
            status_code=status)

    def host(self, request: Request) -> str:
        """Where this Athena lives, for the sign-in pages' "Self-hosted · <host>" line."""
        return urlparse(self.athena.config.web.public_url or "").netloc or request.headers.get("host", "") or request.url.netloc

    def _after_first_password(self, request: Request, p: Principal) -> str:
        """Where the first password leads: a person's own setup (/welcome, web/agent.py) while it's unfinished. Admins
        have their own setup; Viewers change nothing, so they have none."""
        if p.role != "admin" and not read_only(p) and any(getattr(r, "path", None) == "/welcome" for r in request.app.router.routes):
            from ..agent_setup import unfinished
            from ..profile import get_profile

            if [s for s in unfinished(get_profile(self.athena.db, p.id)) if s != "password"]:
                return "/welcome"
        return "/account?done=password"

    def _first_password(self, user: Any, p: Principal, settings: Any) -> dict[str, Any]:
        """For the first-password page: who set the account up, which projects and inboxes they gave, and how long the
        temporary password still works. All of it optional: the page never fails over a missing detail."""
        out: dict[str, Any] = {"creator": None, "project_names": "", "inbox_count": 0, "expires_in": ""}
        creator = self.accounts.get(user.created_by) if self.accounts is not None and user.created_by else None
        if creator is not None and (creator.name or "").strip():
            out["creator"] = {"id": creator.id, "name": creator.name.strip()}
        try:
            from ..access import user_inboxes, user_projects

            ids = set(user_projects(self.athena.db, user.id))
            names = [x.name or x.slug for x in self.athena.products.all() if x.id in ids]
            out["project_names"] = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1] if names else ""
            out["inbox_count"] = len(user_inboxes(self.athena.db, user.id))
        except Exception:  # the people contract (access.py) is optional here
            pass
        age = getattr(self.accounts, "temp_password_age", lambda _u: None)(user)
        hours = getattr(settings, "temp_password_hours", None)
        if age is not None and hours:
            left = hours - age.total_seconds() / 3600
            out["expires_in"] = (f"{round(left / 24)} days" if left >= 48 else f"{int(left)} hours" if left >= 2
                                 else "under 2 hours" if left > 0 else "")
        return out


def _status(e: Exception, default: int = 422) -> int:
    """The HTTP status for an account refusal: 403 when the person may not, 404 for no such account."""
    if isinstance(e, NotAllowed):
        return 403
    return 404 if str(e) == "no such account" else default


def safe_next(url: str | None, default: str = "/") -> str:
    """Only a path on this site: never another host, so the sign-in page can't be used to send people elsewhere."""
    url = (url or default).strip()
    if not url.startswith("/") or url.startswith("//") or url.startswith("/\\") or "://" in url.split("?")[0]:
        return default
    return url


def _session_body(user: Any, session: Any) -> dict[str, Any]:
    p = principal_of(user)
    return {"signed_in": True, "must_change_password": user.must_change_password,
            "expires_at": session.expires_at.isoformat() + "Z" if session else None,
            "user": {"id": p.id, "email": p.email, "name": p.name, "role": p.role, "role_label": ROLE_LABELS.get(p.role, p.role),
                     "max_level": p.max_level, "reviewer": p.role in REVIEWER_ROLES, "totp_enabled": user.totp_enabled,
                     "can": permissions.effective(p)}}


def _user_fields(form: dict[str, Any], *, json: bool = False, editing: bool = False) -> dict[str, Any]:
    """The account fields an Admin may set, from a form or a JSON body. Blank form fields clear chat ids on edit."""
    keys = ("email", "name", "role", "max_level", "slack_user_id", "mattermost_user_id", "telegram_id", "discord_user_id",
            "github_login")
    out: dict[str, Any] = {}
    for key in keys:
        if key not in form:
            continue
        value = form[key]
        if key == "max_level":
            if value in ("", None):
                continue
            try:
                value = int(value)
            except (TypeError, ValueError):
                raise AccountError("the approval level is a number from 0 to 5") from None
        elif isinstance(value, str):
            value = value.strip()
        if not editing and value in ("", None) and key not in ("email", "role"):
            continue
        out[key] = value
    if json:
        if "disabled" in form and editing:
            out["disabled"] = bool(form["disabled"])
        if "password" in form and not editing:
            out["password"] = str(form["password"])
    for key in ("email", "role"):
        if not editing and key not in out:
            raise AccountError(f"{key} is required")
    return out
