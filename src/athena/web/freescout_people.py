"""People's own FreeScout (redesign round 5, freescout_people.py): the person's card, the team's freescout-mcp, and the
Admin's checks on People.

Installed from web/app.py when accounts are on. Every POST carries the CSRF token (forms) or is JSON (API).
The person (Admins, Leads, Engineers), on Your accounts (/account/ai) and the step /welcome/freescout:
- POST /account/freescout             connect: method=password (fs_email, fs_password) or method=cookie (fs_cookie)
- POST /account/freescout/test        whoami + list_mailboxes as them, then compare with their projects
- POST /account/freescout/disconnect  forget it
- GET  /api/me/freescout · POST /api/me/freescout {method, email, password | cookie} · POST /api/me/freescout/test ·
  POST /api/me/freescout/disconnect
The team (Admins and Leads; Viewers look, Settings → Connections → FreeScout → People's own FreeScout access):
- POST /settings/connections/freescout/people          url, token (empty keeps the saved one)
- POST /settings/connections/freescout/people/test     GET /healthz, then MCP initialize with the token
- POST /settings/connections/freescout/people/remove   forget the address and token (environment defaults stay)
Admins, on People:
- POST /settings/freescout-access/check/{user_id}   check one person again ("Check again")
- POST /settings/freescout-access/check             check everyone who connected
- GET  /api/users/{user_id}/freescout · POST /api/users/{user_id}/freescout/check
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse, Response

from .. import freescout_people as fsp
from .. import permissions

if TYPE_CHECKING:
    from ..identity import Principal
    from ..runtime import Athena

BACKS = ("/account/ai", "/welcome/freescout")
TEAM = "/settings/connections/freescout"
# Those who see every product look (Viewers by default; auth.WebAuth.require refuses their changes), those who manage
# connections change it. A live view of Settings → Roles & permissions.
MANAGERS = permissions.RolesWith("connections", readers=True)


def card(athena: Athena, p: Principal) -> dict[str, Any]:
    """Context for templates/_freescout_card.html."""
    return {**fsp.me(athena, p), "team_ready": fsp.server(athena).ready, "roles_ok": p.role in fsp.ROLES}  # a live view (freescout_people.ROLES)


def install(app: FastAPI, athena: Athena, *, require: Callable[..., Principal], check_csrf: Callable[[Any, str], None]) -> None:
    if athena.accounts is None:
        return

    async def form_of(request: Request, p: Principal) -> dict[str, str]:
        form = await request.form()
        check_csrf(p, str(form.get("token") or ""))
        return {k: str(v) for k, v in form.items() if isinstance(v, str)}

    def back_to(form: dict[str, str], done: str = "", error: str = "") -> RedirectResponse:
        base = form.get("back") if form.get("back") in BACKS else "/account/ai"
        query = f"?error={quote(error)}" if error else (f"?done={quote(done)}" if done else "")
        return RedirectResponse(f"{base}{query}#freescout", status_code=303)

    async def json_of(request: Request) -> dict[str, Any]:
        media = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if media != "application/json":  # a cross-site form can't send JSON without a preflight
            raise HTTPException(415, "expected Content-Type: application/json")
        try:
            data = await request.json()
        except ValueError as e:
            raise HTTPException(400, "body is not JSON") from e
        if not isinstance(data, dict):
            raise HTTPException(400, "body must be a JSON object")
        return data

    def manager(request: Request) -> Principal:
        p = require(request)
        if p.role not in MANAGERS:
            raise HTTPException(403, f"only {permissions.holders_words('connections')} manage connections")
        return p

    def admin(request: Request) -> Principal:
        p = require(request)
        if p.role not in MANAGERS:
            raise HTTPException(403, f"only {permissions.holders_words('connections')} check other people's FreeScout access")
        return p

    def done_for(state: str) -> str:
        return {"connected": "fs-connected", "missing": "fs-missing"}.get(state, "fs-problem")

    # ----- the person ------------------------------------------------------------------------------------------------

    @app.post("/account/freescout", include_in_schema=False)
    async def fs_connect(request: Request, p: Principal = Depends(require)) -> Response:
        form = await form_of(request, p)
        try:
            out = await fsp.connect(athena, p, method=form.get("method", "password"), email=form.get("fs_email", ""),
                                    password=form.get("fs_password", ""), cookie=form.get("fs_cookie", ""))
        except fsp.ConnectError as e:
            return back_to(form, error=str(e))
        return back_to(form, done=done_for(out["state"]))

    @app.post("/account/freescout/test", include_in_schema=False)
    async def fs_test(request: Request, p: Principal = Depends(require)) -> Response:
        form = await form_of(request, p)
        try:
            out = await fsp.check(athena, p.id, by=p.id)
        except fsp.ConnectError as e:
            return back_to(form, error=str(e))
        return back_to(form, done=done_for(out["state"]))

    @app.post("/account/freescout/disconnect", include_in_schema=False)
    async def fs_disconnect(request: Request, p: Principal = Depends(require)) -> Response:
        form = await form_of(request, p)
        fsp.disconnect(athena, p.id, by=p.id)
        return back_to(form, done="fs-removed")

    @app.get("/api/me/freescout", tags=["me"])
    async def api_fs(p: Principal = Depends(require)) -> dict[str, Any]:
        """Your own FreeScout: connected or not, who you are there, your mailboxes and whether they cover your
        projects. Never the password or the cookie."""
        return fsp.me(athena, p)

    @app.post("/api/me/freescout", tags=["me"])
    async def api_fs_connect(request: Request, p: Principal = Depends(require)) -> dict[str, Any]:
        data = await json_of(request)
        method = str(data.get("method") or ("cookie" if data.get("cookie") else "password"))
        try:
            await fsp.connect(athena, p, method=method, email=str(data.get("email") or ""),
                              password=str(data.get("password") or ""), cookie=str(data.get("cookie") or ""))
        except fsp.ConnectError as e:
            raise HTTPException(422, str(e)) from None
        return fsp.me(athena, p)

    @app.post("/api/me/freescout/test", tags=["me"])
    async def api_fs_test(request: Request, p: Principal = Depends(require)) -> dict[str, Any]:
        await json_of(request)
        try:
            await fsp.check(athena, p.id, by=p.id)
        except fsp.ConnectError as e:
            raise HTTPException(422, str(e)) from None
        return fsp.me(athena, p)

    @app.post("/api/me/freescout/disconnect", tags=["me"])
    async def api_fs_disconnect(request: Request, p: Principal = Depends(require)) -> dict[str, Any]:
        await json_of(request)
        fsp.disconnect(athena, p.id, by=p.id)
        return fsp.me(athena, p)

    # ----- the team's freescout-mcp ------------------------------------------------------------------------------------

    def team_back(done: str = "", error: str = "") -> RedirectResponse:
        query = f"?error={quote(error)}" if error else (f"?done={quote(done)}" if done else "")
        return RedirectResponse(f"{TEAM}{query}#people-access", status_code=303)

    @app.post(f"{TEAM}/people", include_in_schema=False)
    async def team_save(request: Request, p: Principal = Depends(manager)) -> Response:
        form = await form_of(request, p)
        try:
            fsp.save_server(athena, url=form.get("url", ""), token=form.get("mcp_token", ""), by=p.id)
            result = await fsp.test_server(athena, by=p.id)
        except fsp.ConnectError as e:
            return team_back(error=str(e))
        return team_back(done="people-saved" if result["ok"] else "people-test-failed")

    @app.post(f"{TEAM}/people/test", include_in_schema=False)
    async def team_test(request: Request, p: Principal = Depends(manager)) -> Response:
        await form_of(request, p)
        try:
            result = await fsp.test_server(athena, by=p.id)
        except fsp.ConnectError as e:
            return team_back(error=str(e))
        return team_back(done="people-tested" if result["ok"] else "people-test-failed")

    @app.post(f"{TEAM}/people/remove", include_in_schema=False)
    async def team_remove(request: Request, p: Principal = Depends(manager)) -> Response:
        await form_of(request, p)
        fsp.clear_server(athena, by=p.id)
        return team_back(done="people-removed")

    # ----- Admins: check one person, or everyone ---------------------------------------------------------------------

    def person_or_404(user_id: str) -> None:
        if athena.accounts.get(user_id) is None:  # type: ignore[union-attr]
            raise HTTPException(404, "no such person")

    @app.post("/settings/freescout-access/check/{user_id}", include_in_schema=False)
    async def admin_check_one(user_id: str, request: Request, p: Principal = Depends(admin)) -> Response:
        await form_of(request, p)
        person_or_404(user_id)
        try:
            await fsp.check(athena, user_id, by=p.id)
            done = "fs-checked"
        except fsp.ConnectError as e:
            return RedirectResponse(f"/settings/users/{quote(user_id)}?error={quote(str(e))}#pp-fs-h", status_code=303)
        return RedirectResponse(f"/settings/users/{quote(user_id)}?done={done}#pp-fs-h", status_code=303)

    @app.post("/settings/freescout-access/check", include_in_schema=False)
    async def admin_check_all(request: Request, p: Principal = Depends(admin)) -> Response:
        await form_of(request, p)
        if not fsp.available(athena):
            return RedirectResponse(f"/settings/users?error={quote('Set up the team’s freescout-mcp first.')}", status_code=303)
        n = await fsp.daily(athena, force=True, pace=0.3) or 0
        return RedirectResponse(f"/settings/users?done=fs-checked-all&n={n}", status_code=303)

    @app.get("/api/users/{user_id}/freescout", tags=["users"])
    async def api_user_fs(user_id: str, p: Principal = Depends(admin)) -> dict[str, Any]:
        """One person's FreeScout access, for Admins: the state in words, never the sign-in."""
        person_or_404(user_id)
        return fsp.summary(athena, user_id)

    @app.post("/api/users/{user_id}/freescout/check", tags=["users"])
    async def api_user_fs_check(user_id: str, request: Request, p: Principal = Depends(admin)) -> dict[str, Any]:
        await json_of(request)
        person_or_404(user_id)
        try:
            await fsp.check(athena, user_id, by=p.id)
        except fsp.ConnectError as e:
            raise HTTPException(422, str(e)) from None
        return fsp.summary(athena, user_id)
