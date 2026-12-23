"""/api/connectors and Settings → Connectors: connectors kept in the database, secrets masked (PRD R1).

Admins and Leads manage them; Viewers look. Connectors from athena.yaml are listed as "managed in athena.yaml" and can't be
changed here. The setup wizard, Test connection and the Health page (Session E) build on this.
Installed by web/auth.py when `features: {connector_store: true}` is on (with `accounts`).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse

from .. import permissions
from ..accounts import AccountError
from ..connector_store import row
from ..connectors.base import REGISTRY
from ..identity import Principal, is_admin
from ..secretbox import SecretBoxError

if TYPE_CHECKING:
    from ..runtime import Athena

# Those who see every product look (Viewers by default; auth.WebAuth.require refuses their changes), those who manage
# connections change them. A live view of Settings → Roles & permissions.
MANAGERS = permissions.RolesWith("connections", readers=True)


def install(app: FastAPI, athena: Athena, *, page: Callable[..., HTMLResponse], require: Callable[..., Principal]) -> None:
    store = athena.connector_store
    assert store is not None

    def manager(request: Request) -> Principal:
        p = require(request)
        if p.role not in MANAGERS:
            raise HTTPException(403, f"only {permissions.holders_words('connections')} manage connectors")
        return p

    def admin(request: Request) -> Principal:
        p = require(request)
        if p.role not in MANAGERS:
            raise HTTPException(403, f"the raw connector list is for {permissions.holders_words('connections')}")
        return p

    def rows() -> list[dict[str, Any]]:
        out = [row(yaml=c, live=athena.connectors.get(c.name or c.type)) for c in athena.config.connectors]
        out += [row(c, live=athena.connectors.get(c.record.name)) for c in store.all()]
        return out

    def one(name: str) -> dict[str, Any]:
        found = next((r for r in rows() if r["name"] == name), None)
        if found is None:
            raise HTTPException(404, "no such connector")
        return found

    def refuse_yaml(name: str) -> None:
        if name in store.yaml_names:
            raise HTTPException(409, f"'{name}' is managed in athena.yaml; change it there")

    @app.get("/settings/connectors", response_class=HTMLResponse, include_in_schema=False)
    async def connectors_page(request: Request, p: Principal = Depends(admin)) -> HTMLResponse:
        return page(request, "settings_connectors.html", p, connectors=rows(), key_source=athena.secret_box.source)

    @app.get("/api/connectors", tags=["connectors"])
    async def api_connectors(p: Principal = Depends(manager)) -> list[dict[str, Any]]:
        """Every connector: from athena.yaml (read-only) and from the database. Secrets are masked."""
        return rows()

    @app.get("/api/connectors/types", tags=["connectors"])
    async def api_connector_types(p: Principal = Depends(manager)) -> list[dict[str, Any]]:
        return [{"type": t, "capabilities": sorted(cls.capabilities), "feature": getattr(cls, "feature", None)}
                for t, cls in sorted(REGISTRY.items())]

    @app.get("/api/connectors/{name}", tags=["connectors"])
    async def api_connector(name: str, p: Principal = Depends(manager)) -> dict[str, Any]:
        return one(name)

    @app.post("/api/connectors", tags=["connectors"], status_code=201)
    async def api_create_connector(payload: dict[str, Any], p: Principal = Depends(manager)) -> dict[str, Any]:
        """{type, name, settings, enabled?, owner_user_id?, shared_with_team_id?, product_id?}. Secret settings (tokens,
        passwords, keys, webhook secrets, MCP env and headers) are encrypted and never shown again in full."""
        settings = payload.get("settings", {})
        if settings is None:
            settings = {}
        if not isinstance(settings, dict):
            raise HTTPException(422, "settings must be an object")
        try:
            store.create(type=str(payload.get("type", "")), name=str(payload.get("name", "")), settings=settings, by=p.id,
                         enabled=bool(payload.get("enabled", True)), owner_user_id=payload.get("owner_user_id"),
                         shared_with_team_id=payload.get("shared_with_team_id"), product_id=payload.get("product_id"),
                         admin=is_admin(athena.identity, p.id))
        except (AccountError, SecretBoxError) as e:
            raise HTTPException(422, str(e)) from None
        await _reload(str(payload["name"]))
        return one(str(payload["name"]))

    @app.patch("/api/connectors/{name}", tags=["connectors"])
    async def api_update_connector(name: str, payload: dict[str, Any], p: Principal = Depends(manager)) -> dict[str, Any]:
        """Change settings. Send a secret back as it was shown (masked), or leave it out, to keep it. `remove` drops keys."""
        refuse_yaml(name)
        fields = {k: payload[k] for k in ("owner_user_id", "shared_with_team_id", "product_id") if k in payload}
        try:
            store.update(name, by=p.id, settings=payload.get("settings") or {}, enabled=payload.get("enabled"),
                         remove=[str(k) for k in payload.get("remove") or []], admin=is_admin(athena.identity, p.id), **fields)
        except (AccountError, SecretBoxError) as e:
            raise HTTPException(404 if str(e) == "no such connector" else 422, str(e)) from None
        await _reload(name)
        return one(name)

    @app.delete("/api/connectors/{name}", tags=["connectors"])
    async def api_delete_connector(name: str, p: Principal = Depends(manager)) -> dict[str, Any]:
        refuse_yaml(name)
        try:
            store.delete(name, by=p.id)
        except AccountError as e:
            raise HTTPException(404, str(e)) from None
        await _reload(name)
        return {"deleted": name}

    async def _reload(name: str) -> None:
        try:
            await athena.reload_connector(name)
        except Exception as e:  # a bad setting shows on the connector, not as a 500 for the save
            raise HTTPException(422, f"saved, but the connector didn't start: {type(e).__name__}: {e}") from None
