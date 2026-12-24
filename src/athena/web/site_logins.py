"""Settings → Site logins and /api/site-logins (issue #49, phase 2): the accounts Athena's browser signs in with.

Admins only, whatever Settings → Roles & permissions gives the others: a login says where a password may be typed. Passwords and
two-factor keys go in and never come out; the page and the API only say that there is one. Installed from web/app.py while the browser's
features are on.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ..accounts import AccountError
from ..identity import Principal
from ..secretbox import SecretBoxError
from . import forms, ui

if TYPE_CHECKING:
    from ..runtime import Athena

PAGE = "/settings/site-logins"
DONE = {"added": "Saved. Test it now to be sure Athena can sign in.", "saved": "Saved.", "deleted": "Deleted. Athena can't sign in there any more."}

ui.add_settings_link(ui.SettingsLink("site-logins", "Site logins", PAGE, icon="key", order=65, section="connections", roles=("admin",),
                                     desc="Accounts Athena may sign in with to look at a site. No AI sees the passwords."))


def install(app: FastAPI, athena: Athena, *, auth: Any, page: Callable[..., HTMLResponse], check_csrf: Callable[[Any, str], None]) -> None:
    store = getattr(athena, "site_logins", None)
    if store is None:
        return
    owner = auth.require_owner  # Admins
    form_of = partial(forms.strings_without_token, check_csrf=check_csrf)

    def people() -> list[dict[str, str]]:
        return [{"id": p.id, "name": p.display_name} for p in athena.identity.all()]

    def teams() -> list[dict[str, str]]:
        return [{"id": t.id, "name": t.name or t.slug} for t in athena.access.teams()] if athena.access is not None else []

    def products() -> list[dict[str, str]]:
        return [{"id": x.id, "name": x.name or x.slug} for x in athena.products.all()]

    def save(values: dict[str, Any], p: Principal, login_id: str | None = None) -> dict[str, Any]:
        row = store.save(values, by=p.id, login_id=login_id, people={x["id"] for x in people()}, teams={x["id"] for x in teams()})
        return store.public(row)

    def found(login_id: str) -> dict[str, Any]:
        try:
            return store.public(store.get(login_id))
        except AccountError as e:
            raise HTTPException(404, str(e)) from None

    def who(row: dict[str, Any]) -> str:
        names = {x["id"]: x["name"] for x in [*people(), *teams(), *products()]}
        if row["owner_user_id"]:
            shared = f" and the team {names.get(row['shared_with_team_id'], 'that was deleted')}" if row["shared_with_team_id"] else ""
            return f"Only {names.get(row['owner_user_id'], row['owner_user_id'])}{shared}"
        return f"Only work on {names.get(row['product_id'], 'a deleted product')}" if row["product_id"] else "All of Athena's work"

    def from_form(form: dict[str, str]) -> dict[str, Any]:
        """Only the choice that is picked counts: the other ones' fields are hidden, and may still hold something."""
        use = form.get("use", "all")
        return {**{k: form.get(k, "") for k in ("name", "login_url", "username", "password", "totp", "allowed_domains")},
                "clear_totp": form.get("clear_totp") == "on", "product_id": form.get("product_id", "") if use == "product" else "",
                "owner_user_id": form.get("owner_user_id", "") if use == "person" else "",
                "shared_with_team_id": form.get("shared_with_team_id", "") if use == "person" else ""}

    def show(request: Request, p: Principal, row: dict[str, Any] | None, *, typed: dict[str, Any] | None = None, error: str = "",
             tested: tuple[bool, str] | None = None, use: str = "") -> HTMLResponse:
        values = {**(row or {}), **({k: v for k, v in typed.items() if k not in ("password", "totp")} if typed else {})}
        sites = values.get("allowed_domains") or []
        values["allowed_domains"] = sites if isinstance(sites, str) else "\n".join(sites)
        use = use or ("person" if values.get("owner_user_id") else "product" if values.get("product_id") else "all")
        response = page(request, "settings_site_login.html", p, tab="site-logins", row=row, v=values, use=use, people=people(), teams=teams(),
                        products=products(), problem=error, tested=tested, saved=DONE.get(request.query_params.get("done", "")),
                        private_ok=athena.config.diagnostics_allow_private_targets is True)
        response.status_code = 400 if error else 200
        return response

    @app.get(PAGE, response_class=HTMLResponse, include_in_schema=False)
    async def logins_page(request: Request, p: Principal = Depends(owner)) -> HTMLResponse:
        rows = [store.public(r) for r in store.all()]
        return page(request, "settings_site_logins.html", p, tab="site-logins", browser_on=athena.services.row("browser")["connected"],
                    rows=[{**r, "host": urlsplit(r["login_url"]).hostname, "who": who(r)} for r in rows],
                    saved=DONE.get(request.query_params.get("done", "")))

    @app.get(f"{PAGE}/new", response_class=HTMLResponse, include_in_schema=False)
    async def new_login(request: Request, p: Principal = Depends(owner)) -> HTMLResponse:
        return show(request, p, None)

    @app.post(PAGE, include_in_schema=False)
    async def add_login(request: Request, p: Principal = Depends(owner)) -> Response:
        form = await form_of(request, p)
        values = from_form(form)
        try:
            row = save(values, p)
        except (AccountError, SecretBoxError) as e:
            return show(request, p, None, typed=values, error=f"Not saved: {e}.", use=form.get("use", ""))
        return RedirectResponse(f"{PAGE}/{row['id']}?done=added", status_code=303)

    @app.get(PAGE + "/{login_id}", response_class=HTMLResponse, include_in_schema=False)
    async def one_login(login_id: str, request: Request, p: Principal = Depends(owner)) -> HTMLResponse:
        return show(request, p, found(login_id))

    @app.post(PAGE + "/{login_id}", include_in_schema=False)
    async def change_login(login_id: str, request: Request, p: Principal = Depends(owner)) -> Response:
        form = await form_of(request, p)
        row, values = found(login_id), from_form(form)
        try:
            save(values, p, login_id)
        except (AccountError, SecretBoxError) as e:
            return show(request, p, row, typed=values, error=f"Not saved: {e}.", use=form.get("use", ""))
        return RedirectResponse(f"{PAGE}/{login_id}?done=saved", status_code=303)

    @app.post(PAGE + "/{login_id}/test", include_in_schema=False)
    async def test_login(login_id: str, request: Request, p: Principal = Depends(owner)) -> Response:
        await form_of(request, p)
        found(login_id)
        tested = await athena.browser.try_login(store.get(login_id), by=p.id)
        return show(request, p, found(login_id), tested=tested)

    @app.post(PAGE + "/{login_id}/delete", include_in_schema=False)
    async def delete_login(login_id: str, request: Request, p: Principal = Depends(owner)) -> Response:
        form = await form_of(request, p)
        row = found(login_id)
        if form.get("sure") != "on":
            return show(request, p, row, error="Not deleted: tick the box first.")
        store.delete(login_id, by=p.id)
        return RedirectResponse(f"{PAGE}?done=deleted", status_code=303)

    # ----- JSON ---------------------------------------------------------------------------------------------------

    @app.get("/api/site-logins", tags=["site-logins"])
    async def api_logins(p: Principal = Depends(owner)) -> list[dict[str, Any]]:
        """Every site login. Passwords are masked and two-factor keys only said to be there; nothing returns them in full."""
        return [store.public(r) for r in store.all()]

    @app.post("/api/site-logins", tags=["site-logins"], status_code=201)
    async def api_add_login(payload: dict[str, Any], p: Principal = Depends(owner)) -> dict[str, Any]:
        """{name, login_url, username?, password, totp?, allowed_domains?, owner_user_id?, shared_with_team_id?, product_id?}.
        `totp` is the site's setup key or its otpauth:// address. Without `allowed_domains`: the sign-in page's own site."""
        try:
            return save(payload, p)
        except (AccountError, SecretBoxError) as e:
            raise HTTPException(422, str(e)) from None

    @app.patch("/api/site-logins/{login_id}", tags=["site-logins"])
    async def api_change_login(login_id: str, payload: dict[str, Any], p: Principal = Depends(owner)) -> dict[str, Any]:
        """Change what is given. A password or key left out, or sent back masked, stays; `clear_totp: true` removes the key."""
        found(login_id)
        try:
            return save(payload, p, login_id)
        except (AccountError, SecretBoxError) as e:
            raise HTTPException(422, str(e)) from None

    @app.post("/api/site-logins/{login_id}/test", tags=["site-logins"])
    async def api_test_login(login_id: str, p: Principal = Depends(owner)) -> dict[str, Any]:
        """Sign in once and close the page again."""
        found(login_id)
        ok, words = await athena.browser.try_login(store.get(login_id), by=p.id)
        return {"ok": ok, "detail": words}

    @app.delete("/api/site-logins/{login_id}", tags=["site-logins"])
    async def api_delete_login(login_id: str, p: Principal = Depends(owner)) -> dict[str, Any]:
        found(login_id)
        store.delete(login_id, by=p.id)
        return {"deleted": login_id}
