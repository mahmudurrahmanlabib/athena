"""Reviewer API for the tech and vulnerability watch: stacks, findings, digests and product health."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select

from .. import permissions, product_reach, routines
from ..config import Reviewer
from ..db import Product
from ..db_techwatch import VulnItem
from ..scope import scope_for
from ..techwatch.reports import product_health, tech_digest, vuln_row

if TYPE_CHECKING:
    from ..runtime import Athena



def techwatch_router(athena: Athena, reviewer: Callable[..., Reviewer]) -> APIRouter:
    router = APIRouter(prefix="/api/techwatch", tags=["techwatch"])

    def watch_on() -> None:
        if not athena.config.feature("vuln_watch"):
            raise HTTPException(404, "the tech and vulnerability watch is off (features: vuln_watch)")

    def product_for(slug: str, r: Reviewer) -> Product:
        product = athena.products.resolve(slug) or athena.products.get(slug)
        if product is None or not scope_for(athena.identity.get(r.id)).allows(product.id):
            raise HTTPException(404, f"unknown product {slug}")
        return product

    def require_lead(r: Reviewer) -> None:
        """The tech watch is a routine: "Sets goals, routines and watched pages" (Admins and Leads by default; without
        accounts, the L4 reviewers)."""
        p = athena.identity.get(r.id)
        if p is None or not (permissions.allows(p, "goals") or (athena.accounts is None and p.max_level >= 4
                                                                 and p.role != "viewer")):
            raise HTTPException(403, "only a lead or admin can change the watch")

    def summary(product: Product) -> dict[str, Any]:
        settings = athena.techwatch.settings(product)
        found = (product.settings or {}).get("stack_found") or {}
        return {"product": product.slug, "name": product.name, "stack": [i.to_dict() for i in athena.techwatch.stack(product)],
                "declared": (product.settings or {}).get("stack") or [], "repos": settings.get("repos") or [],
                "manifests": settings.get("manifests") or [], "security_owner": settings.get("security_owner"),
                "manifests_read_at": found.get("at"), "manifest_errors": found.get("errors") or [],
                "last_run": athena.db.kv_get("techwatch_last_ok", product.id)}

    @router.get("/products", dependencies=[Depends(watch_on)])
    async def products(r: Reviewer = Depends(reviewer)) -> list[dict[str, Any]]:
        scope = scope_for(athena.identity.get(r.id))
        return [summary(p) for p in athena.products.all() if scope.allows(p.id)]

    @router.get("/products/{slug}", dependencies=[Depends(watch_on)])
    async def product(slug: str, r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        return summary(product_for(slug, r))

    @router.put("/products/{slug}", dependencies=[Depends(watch_on)])
    async def configure(slug: str, payload: dict[str, Any], r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        """Body: any of {stack: [{ecosystem, name, version?, constraint?, cpe?}], repos: [owner/repo], manifests: [path],
        security_owner: person id}. Fields left out keep their value."""
        require_lead(r)
        product = product_for(slug, r)
        unknown = set(payload) - {"stack", "repos", "manifests", "security_owner"}
        if unknown:
            raise HTTPException(400, f"unknown field(s) {sorted(unknown)}")
        repos = [str(repo) for repo in payload.get("repos") or []]
        if refusal := product_reach.repos_refusal(athena, athena.identity.get(r.id), repos):
            raise HTTPException(403, refusal)
        try:
            athena.techwatch.configure(product.id, stack=payload.get("stack"), repos=payload.get("repos"),
                                       manifests=payload.get("manifests"), security_owner=payload.get("security_owner"),
                                       actor=r.id)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return summary(product_for(slug, r))

    @router.get("/products/{slug}/vulnerabilities", dependencies=[Depends(watch_on)])
    async def vulnerabilities(slug: str, status: str | None = None, r: Reviewer = Depends(reviewer)) -> list[dict[str, Any]]:
        product = product_for(slug, r)
        with athena.db.session() as s:
            stmt = select(VulnItem).where(VulnItem.product_id == product.id)
            stmt = stmt.where(VulnItem.status == status) if status else stmt.where(VulnItem.status.in_(("applies", "needs_review")))
            rows = s.scalars(stmt.order_by(VulnItem.first_seen_at.desc()).limit(500)).all()
        return [vuln_row(v) for v in rows]

    @router.get("/products/{slug}/digest", dependencies=[Depends(watch_on)])
    async def digest(slug: str, r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        product = product_for(slug, r)
        return athena.db.kv_get("techwatch_digest", product.id) or tech_digest(athena, product)

    @router.get("/products/{slug}/health", dependencies=[Depends(watch_on)])
    async def health(slug: str, days: int = 7, r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        return product_health(athena, product_for(slug, r), days=max(1, min(days, 90)))

    @router.post("/run", dependencies=[Depends(watch_on)])
    async def run_now(payload: dict[str, Any] | None = None, r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        """Run the watch now, for one product ({product: slug}) or all of them: all the ones you work on, when that isn't every
        product. Posts the digest like the daily run."""
        require_lead(r)
        slug = (payload or {}).get("product")
        target = product_for(slug, r) if slug else None
        scope = scope_for(athena.identity.get(r.id))
        if target is None and scope.everything:
            runs, seen = await athena.techwatch.run(None), athena.products.all()
        else:
            seen = [target] if target else [p for p in athena.products.all()
                                               if scope.allows(p.id) and routines.runs(athena.db, "tech_watch", p.id)]
            runs = [run for p in seen for run in await athena.techwatch.run(p.id)]
        for p in seen:
            await athena.techwatch.post_digest(p)
        athena.db.audit(athena.config.organization_id, r.id, "techwatch.run", product=slug)
        return {"products": [x.as_dict() for x in runs]}

    return router
