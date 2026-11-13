"""Settings → Teams (PRD R18): teams, their people and products, and per-product approval levels. Admins only.

Installed by web/auth.py when `features: {team_scope: true}` is on (with `accounts`).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ..accounts import ROLE_LABELS, ROLE_MAX_LEVEL, AccountError
from ..identity import Principal
from ..scope import scope_for

if TYPE_CHECKING:
    from ..access import Access
    from ..runtime import Athena


def team_row(access: Access, team: Any, products: dict[str, Any]) -> dict[str, Any]:
    return {"id": team.id, "slug": team.slug, "name": team.name, "members": access.members(team.id),
            "products": [{"id": pid, "slug": products[pid].slug, "name": products[pid].name}
                         for pid in access.team_products(team.id) if pid in products]}


def install(app: FastAPI, athena: Athena, *, page: Callable[..., HTMLResponse], check_csrf: Callable[[Any, str], None],
            require: Callable[..., Principal], admin: Callable[..., Principal]) -> None:
    access = athena.access
    accounts = athena.accounts
    assert access is not None and accounts is not None

    def products() -> dict[str, Any]:
        return {p.id: p for p in athena.products.all()}

    def levels_by(subject: str) -> dict[str, int]:
        return {row["product_id"]: row["max_level"] for row in access.product_levels() if row["subject"] == subject}

    async def form_of(request: Request, p: Principal) -> dict[str, list[str]]:
        form = await request.form()
        check_csrf(p, str(form.get("token", "")))
        return {k: [str(v) for v in form.getlist(k)] for k in form}

    def save_levels(form: dict[str, list[str]], *, by: str, user_id: str | None = None, team_id: str | None = None) -> None:
        for key, values in form.items():
            if not key.startswith("level:"):
                continue
            raw = values[-1].strip()
            access.set_level(key[6:], max_level=int(raw) if raw else None, by=by, user_id=user_id, team_id=team_id)

    # ----- console --------------------------------------------------------------------

    @app.get("/settings/teams", response_class=HTMLResponse, include_in_schema=False)
    async def teams_page(request: Request, p: Principal = Depends(admin)) -> HTMLResponse:
        prods = products()
        names = {u.id: u.name or u.email or u.id for u in accounts.list()}
        return page(request, "settings_teams.html", p, teams=[team_row(access, t, prods) for t in access.teams()], names=names,
                    products=list(prods.values()), unowned=[x for x in prods.values() if not any(
                        x.id in access.team_products(t.id) for t in access.teams())])

    @app.post("/settings/teams", include_in_schema=False)
    async def create_team_form(request: Request, p: Principal = Depends(admin)) -> Response:
        form = await form_of(request, p)
        try:
            team = access.create_team((form.get("name") or [""])[-1], by=p.id)
        except AccountError as e:
            return RedirectResponse(f"/settings/teams?error={quote(str(e))}", status_code=303)
        return RedirectResponse(f"/settings/teams/{team.id}", status_code=303)

    @app.get("/settings/teams/{team_id}", response_class=HTMLResponse, include_in_schema=False)
    async def team_page(team_id: str, request: Request, p: Principal = Depends(admin)) -> HTMLResponse:
        team = access.team(team_id)
        if team is None:
            raise HTTPException(404, "no such team")
        prods = products()
        return page(request, "settings_team.html", p, team=team_row(access, team, prods), users=accounts.list(include_disabled=False),
                    products=list(prods.values()), levels=levels_by(f"team:{team.id}"), labels=ROLE_LABELS)

    @app.post("/settings/teams/{team_id}", include_in_schema=False)
    async def team_form(team_id: str, request: Request, p: Principal = Depends(admin)) -> Response:
        form = await form_of(request, p)
        try:
            if form.get("delete"):
                access.delete_team(team_id, by=p.id)
                return RedirectResponse("/settings/teams?done=deleted", status_code=303)
            if form.get("name"):
                access.rename_team(team_id, form["name"][-1], by=p.id)
            access.set_members(team_id, form.get("members", []), by=p.id)
            access.set_products(team_id, form.get("products", []), by=p.id)
            save_levels(form, by=p.id, team_id=team_id)
        except (AccountError, ValueError) as e:
            return RedirectResponse(f"/settings/teams/{team_id}?error={quote(str(e))}", status_code=303)
        return RedirectResponse(f"/settings/teams/{team_id}?done=saved", status_code=303)

    @app.post("/settings/users/{user_id}/access", include_in_schema=False)
    async def user_access_form(user_id: str, request: Request, p: Principal = Depends(admin)) -> Response:
        form = await form_of(request, p)
        try:
            access.set_user_teams(user_id, form.get("teams", []), by=p.id)
            save_levels(form, by=p.id, user_id=user_id)
        except (AccountError, ValueError) as e:
            return RedirectResponse(f"/settings/users/{user_id}?error={quote(str(e))}", status_code=303)
        return RedirectResponse(f"/settings/users/{user_id}?done=access", status_code=303)

    # ----- JSON -----------------------------------------------------------------------

    @app.get("/api/teams", tags=["teams"])
    async def api_teams(p: Principal = Depends(admin)) -> list[dict[str, Any]]:
        prods = products()
        return [team_row(access, t, prods) for t in access.teams()]

    @app.post("/api/teams", tags=["teams"], status_code=201)
    async def api_create_team(payload: dict[str, Any], p: Principal = Depends(admin)) -> dict[str, Any]:
        try:
            team = access.create_team(str(payload.get("name", "")), by=p.id)
            _apply(team.id, payload, p.id)
        except AccountError as e:
            raise HTTPException(422, str(e)) from None
        return team_row(access, team, products())

    @app.patch("/api/teams/{team_id}", tags=["teams"])
    async def api_update_team(team_id: str, payload: dict[str, Any], p: Principal = Depends(admin)) -> dict[str, Any]:
        team = access.team(team_id)
        if team is None:
            raise HTTPException(404, "no such team")
        try:
            if payload.get("name"):
                access.rename_team(team.id, str(payload["name"]), by=p.id)
            _apply(team.id, payload, p.id)
        except AccountError as e:
            raise HTTPException(422, str(e)) from None
        return team_row(access, access.team(team.id), products())

    @app.delete("/api/teams/{team_id}", tags=["teams"])
    async def api_delete_team(team_id: str, p: Principal = Depends(admin)) -> dict[str, Any]:
        try:
            access.delete_team(team_id, by=p.id)
        except AccountError as e:
            raise HTTPException(404, str(e)) from None
        return {"deleted": team_id}

    def _apply(team_id: str, payload: dict[str, Any], by: str) -> None:
        if "members" in payload:
            access.set_members(team_id, [str(x) for x in payload["members"] or []], by=by)
        if "products" in payload:
            access.set_products(team_id, [str(x) for x in payload["products"] or []], by=by)

    @app.put("/api/users/{user_id}/teams", tags=["teams"])
    async def api_user_teams(user_id: str, payload: dict[str, Any], p: Principal = Depends(admin)) -> dict[str, Any]:
        if accounts.get(user_id) is None:
            raise HTTPException(404, "no such account")
        try:
            access.set_user_teams(user_id, [str(x) for x in payload.get("teams") or []], by=p.id)
        except AccountError as e:
            raise HTTPException(422, str(e)) from None
        return {"id": user_id, "teams": [t.id for t in access.teams_of(user_id)]}

    @app.get("/api/product-levels", tags=["teams"])
    async def api_levels(p: Principal = Depends(admin)) -> list[dict[str, Any]]:
        return access.product_levels()

    @app.put("/api/product-levels", tags=["teams"])
    async def api_set_level(payload: dict[str, Any], p: Principal = Depends(admin)) -> list[dict[str, Any]]:
        """{product_id, user_id | team_id, max_level}: a different approval level on one product. max_level null removes it."""
        try:
            access.set_level(str(payload.get("product_id", "")), max_level=payload.get("max_level"), by=p.id,
                             user_id=payload.get("user_id"), team_id=payload.get("team_id"))
        except (AccountError, TypeError, ValueError) as e:
            raise HTTPException(422, str(e)) from None
        return access.product_levels()

    @app.get("/api/me/scope", tags=["teams"])
    async def api_my_scope(p: Principal = Depends(require)) -> dict[str, Any]:
        """What the signed-in person may see and approve: their teams, products and per-product levels."""
        scope = scope_for(p)
        prods = products()
        visible = prods if scope.everything else {k: v for k, v in prods.items() if k in scope.products}
        return {"everything": scope.everything, "cases": scope.cases, "unassigned_cases": scope.unassigned,
                "linked_cases_only": scope.linked is not None, "role": p.role, "max_level": p.max_level,
                "role_cap": ROLE_MAX_LEVEL.get(p.role, 0),
                "teams": [{"id": t.id, "slug": t.slug, "name": t.name} for t in access.teams_of(p.id)],
                "products": [{"id": x.id, "slug": x.slug, "name": x.name, "level": scope.level_for(x.id)} for x in visible.values()]}
