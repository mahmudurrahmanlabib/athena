"""Reviewer API for routine work at set levels: n8n workflow tools and per-product action levels. Leads change them."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException

from .. import permissions
from ..automation.levels import LevelError, LevelNotAllowed
from ..automation.n8n import N8nError, describe
from ..config import Reviewer
from ..scope import scope_for

if TYPE_CHECKING:
    from ..runtime import Athena



def automation_router(athena: Athena, reviewer: Callable[..., Reviewer]) -> APIRouter:
    router = APIRouter(prefix="/api", tags=["automation"])

    def require_lead(r: Reviewer, perm: str = "connections") -> None:
        """n8n tools are services ("Manages connections, services and Health"); a product's action levels are the
        product's ("Adds and edits products"). Admins and Leads by default; without accounts, the L4 reviewers."""
        p = athena.identity.get(r.id)
        if p is None or not (permissions.allows(p, perm) or (athena.accounts is None and p.max_level >= 4
                                                              and p.role != "viewer")):
            raise HTTPException(403, "only a lead or admin can change this")

    def n8n_on() -> None:
        if not athena.config.feature("n8n_tools"):
            raise HTTPException(404, "n8n workflow tools are off (features: n8n_tools)")

    def levels_on() -> None:
        if not athena.config.feature("product_levels"):
            raise HTTPException(404, "per-product action levels are off (features: product_levels)")

    # ----- n8n workflow tools -----------------------------------------------------------

    @router.get("/n8n-tools", dependencies=[Depends(n8n_on)])
    async def list_tools(r: Reviewer = Depends(reviewer)) -> list[dict[str, Any]]:
        return [describe(t) for t in athena.n8n.all()]

    @router.post("/n8n-tools", status_code=201, dependencies=[Depends(n8n_on)])
    async def create_tool(payload: dict[str, Any], r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        """{name, description, url, input_schema?, level?, changes_customer_data?, product?, auth_header?, secret_env?,
        timeout_seconds?, enabled?}"""
        require_lead(r)
        try:
            return describe(athena.n8n.save(payload, actor=r.id))
        except N8nError as e:
            raise HTTPException(400, str(e)) from e

    @router.patch("/n8n-tools/{tool}", dependencies=[Depends(n8n_on)])
    async def update_tool(tool: str, payload: dict[str, Any], r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        require_lead(r)
        row = athena.n8n.get(tool)
        if row is None:
            raise HTTPException(404, "unknown workflow tool")
        try:
            return describe(athena.n8n.save(payload, actor=r.id, existing=row))
        except N8nError as e:
            raise HTTPException(400, str(e)) from e

    @router.delete("/n8n-tools/{tool}", status_code=204, dependencies=[Depends(n8n_on)])
    async def delete_tool(tool: str, r: Reviewer = Depends(reviewer)) -> None:
        require_lead(r)
        row = athena.n8n.get(tool)
        if row is None:
            raise HTTPException(404, "unknown workflow tool")
        try:
            athena.n8n.delete(row, actor=r.id)
        except N8nError as e:
            raise HTTPException(403, str(e)) from e

    # ----- per-product action levels --------------------------------------------------

    def product_for(slug: str, r: Reviewer) -> Any:
        product = athena.products.resolve(slug) or athena.products.get(slug)
        if product is None or not scope_for(athena.identity.get(r.id)).allows(product.id):
            raise HTTPException(404, f"unknown product {slug}")
        return product

    @router.get("/levels/products/{slug}", dependencies=[Depends(levels_on)])
    async def levels(slug: str, r: Reviewer = Depends(reviewer)) -> list[dict[str, Any]]:
        return athena.levels.table(product_for(slug, r).id)

    @router.put("/levels/products/{slug}", dependencies=[Depends(levels_on)])
    async def set_level(slug: str, payload: dict[str, Any], r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        """{action, level (null resets it to the default), note?}"""
        require_lead(r, "products")
        product = product_for(slug, r)
        if "action" not in payload or "level" not in payload:
            raise HTTPException(400, "send {action, level}; level null resets it")
        try:
            return athena.levels.set(product.id, str(payload["action"]), payload["level"], actor=r.id,
                                     note=str(payload.get("note") or ""))
        except LevelNotAllowed as e:
            raise HTTPException(403, str(e)) from e
        except LevelError as e:
            raise HTTPException(400, str(e)) from e

    return router
