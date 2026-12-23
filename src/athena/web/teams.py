"""Settings → Teams (PRD R18, design: Teams): a shortcut for giving many people the same projects. Admins only.

Access is per person (Settings → People): each person has their own projects, inboxes and levels. A team adds the
projects it gives to everyone in it, at the team's level unless the person has their own; a person works the union.
The Teams page also holds who-sees-what, whether cases with no project yet are visible to everyone who triages, and
which team a personal connector is shared with.

Installed by web/auth.py when `features: {team_scope: true}` is on (with `accounts`).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from .. import access as access_mod
from ..accounts import ROLE_LABELS, ROLE_MAX_LEVEL, AccountError
from ..identity import Principal
from ..scope import scope_for
from .people import INBOX_TYPES, People, first_name, wants_json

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

    def levels_of(form: dict[str, list[str]]) -> dict[str, int | None]:
        """The per-product levels a form sets: product id -> level, or None to remove it."""
        return {k[6:]: int(v[-1].strip()) if v[-1].strip() else None for k, v in form.items() if k.startswith("level:")}

    def save_levels(form: dict[str, list[str]], *, by: str, user_id: str | None = None, team_id: str | None = None,
                    dry_run: bool = False, checked: bool = False) -> None:
        for key, values in form.items():
            if not key.startswith("level:"):
                continue
            raw = values[-1].strip()
            access.set_level(key[6:], max_level=int(raw) if raw else None, by=by, user_id=user_id, team_id=team_id,
                             dry_run=dry_run, checked=checked)

    # ----- console --------------------------------------------------------------------

    def personal_connectors() -> list[dict[str, Any]]:
        """Connectors with an owner: who owns each, which team it's shared with, and whether it can be changed here
        (kept in the database) or lives in athena.yaml."""
        store = getattr(athena, "connector_store", None)
        stored = {c.record.name: c.record for c in store.all()} if store is not None else {}
        types = {c.name: c.type for c in athena.connectors.all()}
        types.update({n: r.type for n, r in stored.items()})
        owners = dict(access.connector_access())
        for n, r in stored.items():  # also ones that aren't running (turned off)
            if r.owner_user_id and n not in owners:
                team = access.team(r.shared_with_team_id) if r.shared_with_team_id else None
                owners[n] = (r.owner_user_id, team.id if team else None)
        out = []
        for name, (owner, shared) in sorted(owners.items()):
            user = accounts.get(owner) if owner else None
            team = access.team(shared) if shared else None
            ctype = types.get(name, "")
            out.append({"name": name, "type": ctype, "brand": INBOX_TYPES.get(ctype, ("", ctype.replace("_", "-")))[1],
                        "owner": owner, "owner_name": (user.name or user.email) if user else owner,
                        "owner_first": first_name(user) if user else owner, "shared": team.id if team else "",
                        "shared_name": (team.name or team.slug) if team else "", "editable": name in stored})
        return out

    def who_sees(unassigned: bool) -> list[tuple[str, str]]:
        extra = ", plus cases with no product yet" if unassigned else ""
        return [("Admin", "Everything, on every product. Approves up to L5."),
                ("Lead", "Everything, on every product, but never an Admin’s account. Approves up to L4."),
                ("Engineer", f"Only the products given to them or their teams{extra}. Approves up to L3."),
                ("Viewer", "Everything, on every product, read-only.")]

    @app.get("/settings/teams", response_class=HTMLResponse, include_in_schema=False)
    async def teams_page(request: Request, p: Principal = Depends(admin)) -> HTMLResponse:
        prods = products()
        users = {u.id: u for u in accounts.list()}
        cards = []
        for t in access.teams():
            gives = [prods[pid] for pid in access.team_products(t.id) if pid in prods]
            levels = levels_by(f"team:{t.id}")
            cards.append({"team": t, "members": [users[m] for m in access.members(t.id) if m in users], "gives": gives,
                          "levels": [(x.name or x.slug, levels[x.id]) for x in gives if x.id in levels]})
        settings = accounts.settings()
        return page(request, "settings_teams.html", p, cards=cards, labels=ROLE_LABELS, settings=settings,
                    who=who_sees(settings.unassigned_cases_visible), personal=personal_connectors(), teams=access.teams(),
                    unworked=[x for x in prods.values() if not access_mod.project_members(athena.db, x.id)],
                    done=request.query_params.get("done", ""))

    @app.post("/settings/teams/unassigned", include_in_schema=False)
    async def unassigned_form(request: Request, p: Principal = Depends(admin)) -> Response:
        """Cases with no product yet: visible to Engineers too (so someone triages), or only to those who see every product."""
        form = await form_of(request, p)
        try:
            accounts.update_settings({"unassigned_cases_visible": (form.get("visible") or [""])[-1] == "on"}, by=p.id)
        except AccountError as e:
            if wants_json(request):
                return JSONResponse({"ok": False, "error": str(e)}, status_code=422)
            return RedirectResponse(f"/settings/teams?error={quote(str(e))}", status_code=303)
        if wants_json(request):
            return JSONResponse({"ok": True, "saved": "Saved"})
        return RedirectResponse("/settings/teams?done=saved", status_code=303)

    @app.post("/settings/teams/connectors/{name}", include_in_schema=False)
    async def share_connector_form(name: str, request: Request, p: Principal = Depends(admin)) -> Response:
        """Share a personal connector (kept in the database) with one team, or keep it private to its owner and Admins."""
        form = await form_of(request, p)
        store = getattr(athena, "connector_store", None)
        team_id = (form.get("team") or [""])[-1]
        try:
            if store is None or store.get(name) is None:
                raise AccountError("only connectors kept in Athena can be shared here; edit athena.yaml for the others")
            if team_id and access.team(team_id) is None:
                raise AccountError("no such team")
            store.update(name, by=p.id, shared_with_team_id=team_id or None)
        except AccountError as e:
            if wants_json(request):
                return JSONResponse({"ok": False, "error": str(e)}, status_code=422)
            return RedirectResponse(f"/settings/teams?error={quote(str(e))}", status_code=303)
        if wants_json(request):
            return JSONResponse({"ok": True, "saved": "Saved"})
        return RedirectResponse("/settings/teams?done=saved", status_code=303)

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
        row = team_row(access, team, prods)
        people = People(athena)
        reach = []
        for uid in row["members"]:
            u = accounts.get(uid)
            if u is None or u.disabled:
                continue
            own, teams_ = people.levels(uid)
            cells = []
            for x in row["products"]:
                if ROLE_MAX_LEVEL.get(u.role, 0) == 0:
                    cells.append({"name": x["name"] or x["slug"], "text": "never approves", "level": None})
                    continue
                level, source = people.level_on(u, x["id"], own, teams_)
                cells.append({"name": x["name"] or x["slug"], "level": level,
                              "text": {"own": "their own level", "team": "from a team", "account": "their usual level"}[source]})
            reach.append({"user": u, "cells": cells})
        return page(request, "settings_team.html", p, team=row, users=accounts.list(include_disabled=False),
                    products=list(prods.values()), levels=levels_by(f"team:{team.id}"), labels=ROLE_LABELS, caps=ROLE_MAX_LEVEL,
                    reach=reach, done=request.query_params.get("done", ""))

    @app.post("/settings/teams/{team_id}", include_in_schema=False)
    async def team_form(team_id: str, request: Request, p: Principal = Depends(admin)) -> Response:
        form = await form_of(request, p)
        try:
            if form.get("delete"):
                access.delete_team(team_id, by=p.id)
                return RedirectResponse("/settings/teams?done=deleted", status_code=303)
            # Every part is checked before any is saved, so a refused part leaves the team as it was. Whether the
            # person's own level rises is a question for the whole save (joining and lowering the level in one save
            # doesn't), so the parts leave it to check_team_save.
            access.set_members(team_id, form.get("members", []), by=p.id, dry_run=True, checked=True)
            access.set_products(team_id, form.get("products", []), by=p.id, dry_run=True)
            save_levels(form, by=p.id, team_id=team_id, dry_run=True, checked=True)
            access.check_team_save(team_id, form.get("members", []), levels_of(form), by=p.id)
            if form.get("name"):
                access.rename_team(team_id, form["name"][-1], by=p.id)
            access.set_members(team_id, form.get("members", []), by=p.id, checked=True)
            access.set_products(team_id, form.get("products", []), by=p.id)
            save_levels(form, by=p.id, team_id=team_id, checked=True)
        except (AccountError, ValueError) as e:
            return RedirectResponse(f"/settings/teams/{team_id}?error={quote(str(e))}", status_code=303)
        return RedirectResponse(f"/settings/teams/{team_id}?done=saved", status_code=303)

    @app.post("/settings/users/{user_id}/access", include_in_schema=False)
    async def user_access_form(user_id: str, request: Request, p: Principal = Depends(admin)) -> Response:
        form = await form_of(request, p)
        try:
            if accounts.get(user_id) is None:
                raise AccountError("no such account")
            access.set_user_teams(user_id, form.get("teams", []), by=p.id, dry_run=True, checked=True)
            save_levels(form, by=p.id, user_id=user_id, dry_run=True, checked=True)
            access.check_user_save(user_id, form.get("teams", []), levels_of(form), by=p.id)  # the whole save
            access.set_user_teams(user_id, form.get("teams", []), by=p.id, checked=True)
            save_levels(form, by=p.id, user_id=user_id, checked=True)
        except (AccountError, ValueError) as e:
            if wants_json(request):
                return JSONResponse({"ok": False, "error": str(e)}, status_code=422)
            return RedirectResponse(f"/settings/users/{user_id}?error={quote(str(e))}", status_code=303)
        if wants_json(request):
            return JSONResponse({"ok": True, "saved": "Saved"})
        return RedirectResponse(f"/settings/users/{user_id}?done=access", status_code=303)

    # ----- JSON -----------------------------------------------------------------------

    @app.get("/api/teams", tags=["teams"])
    async def api_teams(p: Principal = Depends(admin)) -> list[dict[str, Any]]:
        prods = products()
        return [team_row(access, t, prods) for t in access.teams()]

    @app.post("/api/teams", tags=["teams"], status_code=201)
    async def api_create_team(payload: dict[str, Any], p: Principal = Depends(admin)) -> dict[str, Any]:
        try:
            _apply("", payload, p.id, dry_run=True)  # a new team: nothing in it yet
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
            _apply(team.id, payload, p.id, dry_run=True)  # every part checked before any is written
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

    def _apply(team_id: str, payload: dict[str, Any], by: str, *, dry_run: bool = False) -> None:
        if "members" in payload:
            access.set_members(team_id, [str(x) for x in payload["members"] or []], by=by, dry_run=dry_run)
        if "products" in payload:
            access.set_products(team_id, [str(x) for x in payload["products"] or []], by=by, dry_run=dry_run)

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
