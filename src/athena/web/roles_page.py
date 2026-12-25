"""Settings → Roles & permissions (round 9): what a Lead, an Engineer and a Viewer may do, as an Admin sets it.

One matrix: a row per permission (permissions.PERMISSIONS, grouped), a column per role, a switch per cell, and each
role's approval cap (L0–L5). The Admin column is fixed: an Admin always has everything. Admins change it; everyone who
opens the Admin pages (Leads and Viewers by default) may look. Every change and every reset is audited (who, what
changed) and listed on the page; a change applies on the next request, no restart (permissions.current is cached and
dropped on save).

- GET  /settings/roles                   the matrix (read-only unless you're an Admin)
- POST /settings/roles                   save the form: `perm:<role>:<key>` switches, `cap:<role>` selects (Admins)
- POST /settings/roles/reset             back to the defaults, round 8's four roles (Admins)
- GET  /api/permissions                  the list, the configuration, the defaults and the guardrails
- PUT  /api/permissions                  {role: {perms: {key: bool}, cap: 0-5}}, only what changes (Admins)
- POST /api/permissions/reset            back to the defaults (Admins)
- GET  /api/me/permissions               what the signed-in person may do ({key: bool, cap}); also in /api/auth/session
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select

from .. import permissions
from ..accounts import ROLE_LABELS
from ..db import AuditEvent
from ..identity import Principal
from . import forms
from .ui import SettingsLink, add_settings_link

if TYPE_CHECKING:
    from ..runtime import Athena
    from .auth import WebAuth

PAGE = "/settings/roles"
ACTIONS = ("permissions.updated", "permissions.reset")

add_settings_link(SettingsLink("roles", "Roles & permissions", PAGE, icon="shield-check", order=35, section="people",
                               desc="What Leads, Engineers and Viewers may do, and up to which approval level."))


def matrix(athena: Athena) -> dict[str, Any]:
    """What the page and GET /api/permissions show: the groups of rows, each role's switches and cap, the defaults."""
    config = permissions.current()
    groups: list[dict[str, Any]] = []
    for perm in permissions.PERMISSIONS:
        if not groups or groups[-1]["name"] != perm.group:
            groups.append({"name": perm.group, "rows": []})
        groups[-1]["rows"].append({
            "key": perm.key, "label": perm.label, "line": perm.line, "changes": perm.changes,
            "cells": {r: {"on": bool(config[r].perms.get(perm.key)), "default": permissions.base()[r].perms[perm.key],
                          "effective": permissions.allows(r, perm.key)} for r in permissions.CONFIGURABLE},
        })
    caps = {r: {"cap": config[r].cap, "default": permissions.DEFAULT_CAPS[r], "effective": permissions.cap(r)}
            for r in permissions.CONFIGURABLE}
    return {"groups": groups, "caps": caps, "roles": list(permissions.CONFIGURABLE),
            "change_on": {r: bool(config[r].perms.get("change")) for r in permissions.CONFIGURABLE},
            "labels": {r: ROLE_LABELS[r] for r in permissions.ALL_ROLES}, "guardrails": list(permissions.GUARDRAILS),
            "customized": [r for r in permissions.CONFIGURABLE if config[r] != permissions.base()[r]],
            "per_product": athena.access is not None,
            "summaries": {r: permissions.summary(r) for r in permissions.ALL_ROLES}}


def history(athena: Athena, limit: int = 12) -> list[dict[str, Any]]:
    """The latest changes, newest first, in words: who, when, what."""
    with athena.db.session() as s:
        rows = list(s.scalars(select(AuditEvent).where(AuditEvent.action.in_(ACTIONS))
                              .order_by(AuditEvent.id.desc()).limit(limit)))
    out = []
    for r in rows:
        who = athena.identity.get(r.actor)
        changes = (r.detail or {}).get("changes") or []
        out.append({"who": who.display_name if who else r.actor, "at": r.created_at, "reset": r.action == "permissions.reset",
                    "changes": [change_words(c) for c in changes]})
    return out


def change_words(c: dict[str, Any]) -> str:
    role = ROLE_LABELS.get(str(c.get("role")), str(c.get("role")))
    key = str(c.get("permission"))
    if key == "cap":
        return f"{role}: approval cap L{c.get('from')} → L{c.get('to')}"
    perm = permissions.BY_KEY.get(key)
    return f"{role}: {perm.label if perm else key} {'on' if c.get('to') else 'off'}"


def from_form(form: dict[str, Any], keys: list[str]) -> dict[str, dict[str, Any]]:
    """The switches posted (`perm:<role>:<key>`, unticked ones are absent) and the caps (`cap:<role>`), for the roles
    the form showed (`roles`)."""
    wanted: dict[str, dict[str, Any]] = {}
    shown = [r for r in str(form.get("roles") or "").split(",") if r]
    for role in shown:
        if role not in permissions.CONFIGURABLE:
            raise permissions.PermissionsError(f"no such role: {role}", 422)
        wanted[role] = {"perms": {k: f"perm:{role}:{k}" in keys for k in permissions.KEYS}}
        if f"cap:{role}" in form:
            wanted[role]["cap"] = form[f"cap:{role}"]
    return wanted


def install(app: FastAPI, athena: Athena, *, auth: WebAuth, page: Callable[..., HTMLResponse],
            check_csrf: Callable[[Any, str], None]) -> None:
    store: permissions.PermissionStore = athena.permissions

    def back(error: str = "", done: str = "") -> RedirectResponse:
        return RedirectResponse(f"{PAGE}{forms.message_query(done, error)}", status_code=303)

    def refused(e: permissions.PermissionsError) -> HTTPException:
        return HTTPException(e.status, str(e))

    @app.get(PAGE, response_class=HTMLResponse, include_in_schema=False)
    async def roles_page(request: Request, p: Principal = Depends(auth.require_admin)) -> HTMLResponse:
        return page(request, "settings_roles.html", p, tab="roles", m=matrix(athena), history=history(athena),
                    editable=p.role == "admin", done=request.query_params.get("done", ""),
                    error=request.query_params.get("error", ""))

    @app.post(PAGE, include_in_schema=False)
    async def roles_save(request: Request, p: Principal = Depends(auth.require_owner)) -> Response:
        raw = await request.form()
        check_csrf(p, str(raw.get("token") or ""))
        form = {k: v for k, v in raw.items() if isinstance(v, str)}
        try:
            changed = store.save(from_form(form, list(raw.keys())), actor=p)
        except permissions.PermissionsError as e:
            return back(error=str(e))
        return back(done=f"Saved: {len(changed)} change{'s' if len(changed) != 1 else ''}" if changed else "Nothing changed")

    @app.post(f"{PAGE}/reset", include_in_schema=False)
    async def roles_reset(request: Request, p: Principal = Depends(auth.require_owner)) -> Response:
        raw = await request.form()
        check_csrf(p, str(raw.get("token") or ""))
        try:
            store.reset(actor=p)
        except permissions.PermissionsError as e:
            return back(error=str(e))
        return back(done="Back to the defaults")

    @app.get("/api/permissions", tags=["users"])
    async def api_permissions(p: Principal = Depends(auth.require_admin)) -> dict[str, Any]:
        """Every permission with each role's setting, the caps, the defaults and the guardrails."""
        config = permissions.current()
        return {"permissions": [{"key": x.key, "group": x.group, "label": x.label, "line": x.line,
                                 "defaults": {r: permissions.base()[r].perms[x.key] for r in permissions.CONFIGURABLE}} for x in permissions.PERMISSIONS],
                "roles": {"admin": {"fixed": True, "cap": permissions.TOP_LEVEL},
                          **{r: config[r].as_dict() for r in permissions.CONFIGURABLE}},
                "effective": {r: permissions.effective(r) for r in permissions.ALL_ROLES},
                "defaults": {r: permissions.base()[r].as_dict() for r in permissions.CONFIGURABLE},
                "guardrails": list(permissions.GUARDRAILS), "can_change": p.role == "admin"}

    @app.put("/api/permissions", tags=["users"])
    async def api_set_permissions(payload: dict[str, Any], p: Principal = Depends(auth.require_owner)) -> dict[str, Any]:
        """{role: {perms: {key: true|false}, cap: 0-5}} for lead, engineer and viewer; only what's given changes."""
        try:
            changed = store.save(payload, actor=p)
        except permissions.PermissionsError as e:
            raise refused(e) from None
        return {"changed": changed, "effective": {r: permissions.effective(r) for r in permissions.ALL_ROLES}}

    @app.post("/api/permissions/reset", tags=["users"])
    async def api_reset_permissions(p: Principal = Depends(auth.require_owner)) -> dict[str, Any]:
        try:
            changed = store.reset(actor=p)
        except permissions.PermissionsError as e:
            raise refused(e) from None
        return {"changed": changed, "effective": {r: permissions.effective(r) for r in permissions.ALL_ROLES}}

    @app.get("/api/me/permissions", tags=["me"])
    async def api_my_permissions(p: Principal = Depends(auth.require)) -> dict[str, Any]:
        """What you may do: {key: bool…, cap}. The chat app reads the same from /api/auth/session (user.can)."""
        return {"role": p.role, "can": permissions.effective(p)}
