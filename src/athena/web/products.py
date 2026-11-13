"""Products in the console and API (PRD R5, R6): sources, sync, onboarding, the brief, and the settings proposal.

Everything here is behind the `product_onboarding` feature flag. Reading needs any reviewer whose scope includes the
product; adding sources, syncing, onboarding, uploads, and editing proposals need a lead (L4). Approving a proposal
is an ordinary L4 draft approval, so it goes through the Dispatcher like every other approval.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import ValidationError
from sqlalchemy import func, select

from ..config import Reviewer
from ..db import Knowledge, Product
from ..onboarding import FEATURE, source_rows
from ..policy import Level
from ..scope import scope_for
from ..sources import SourceError

if TYPE_CHECKING:
    from ..runtime import Athena


def register(app: FastAPI, athena: Athena, *, reviewer: Callable[..., Reviewer], page: Callable[..., HTMLResponse],
             check_csrf: Callable[[Reviewer, str], None]) -> None:

    def enabled() -> None:
        if not athena.config.feature(FEATURE):
            raise HTTPException(404, "products are off (features: {product_onboarding: true})")

    def visible(product_id: str, r: Reviewer) -> Product:
        p = athena.products.get(product_id) or athena.products.resolve(product_id)
        if p is None or not scope_for(athena.identity.get(r.id)).allows(p.id):
            raise HTTPException(404, f"unknown product {product_id}")
        return p

    def lead(r: Reviewer) -> None:
        principal = athena.identity.get(r.id)
        if principal is None or principal.max_level < Level.PRIVILEGED:
            raise HTTPException(403, "only a lead (L4) can change a product's sources or settings")

    def entry_counts() -> dict[str, int]:
        with athena.db.session() as s:
            rows = s.execute(select(Knowledge.product_id, func.count()).where(Knowledge.product_id.is_not(None))
                             .group_by(Knowledge.product_id))
            return {pid: n for pid, n in rows}

    def summary(p: Product, counts: dict[str, int]) -> dict[str, Any]:
        return {"id": p.id, "slug": p.slug, "name": p.name, "description": p.description or "",
                "onboarded_at": p.onboarded_at.isoformat(timespec="minutes") if p.onboarded_at else None,
                "knowledge_entries": counts.get(p.id, 0), "onboarding": athena.onboarding.status(p.id)}

    def detail(p: Product) -> dict[str, Any]:
        prp = athena.onboarding.pending_proposal(p.id)
        return {
            **summary(p, entry_counts()),
            "tone": p.tone or "", "signature": p.signature or "", "categories": p.categories or [],
            "settings": p.settings or {}, "brief": p.brief or "", "brief_meta": p.brief_meta or {},
            "sources": source_rows(athena.sources.list(p.id), athena.sources.page_counts(p.id)),
            "proposal": None if prp is None else {"id": prp.id, "draft_id": prp.draft_id, "settings": prp.settings,
                                                  "note": prp.note, "created_by": prp.created_by,
                                                  "created_at": prp.created_at.isoformat(timespec="minutes")},
        }

    def add_source(p: Product, payload: dict[str, Any], r: Reviewer) -> dict[str, Any]:
        settings = payload.get("settings") or {}
        if isinstance(settings, str):
            settings = json.loads(settings or "{}")
        try:
            src = athena.sources.add(p.id, kind=str(payload.get("kind") or ""), url=payload.get("url"), mcp_server=payload.get("mcp_server"),
                                     trust=payload.get("trust") or None, schedule=payload.get("schedule") or "nightly",
                                     settings=settings, actor=r.id)
        except SourceError as e:
            raise HTTPException(400, str(e)) from e
        return source_rows([src], {})[0]

    def start(p: Product, r: Reviewer) -> None:
        try:
            athena.onboarding.start(p.id, actor=r.id)
        except RuntimeError as e:
            raise HTTPException(409, str(e)) from e

    # ----- API ---------------------------------------------------------------------------

    @app.get("/api/products", dependencies=[Depends(enabled)])
    async def api_products(r: Reviewer = Depends(reviewer)) -> list[dict[str, Any]]:
        scope, counts = scope_for(athena.identity.get(r.id)), entry_counts()
        return [summary(p, counts) for p in athena.products.all() if scope.allows(p.id)]

    @app.get("/api/products/{product_id}", dependencies=[Depends(enabled)])
    async def api_product(product_id: str, r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        return detail(visible(product_id, r))

    @app.post("/api/products/{product_id}/sources", status_code=201, dependencies=[Depends(enabled)])
    async def api_add_source(product_id: str, payload: dict[str, Any], r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        p = visible(product_id, r)
        lead(r)
        return add_source(p, payload, r)

    @app.post("/api/products/{product_id}/sync", dependencies=[Depends(enabled)])
    async def api_sync(product_id: str, r: Reviewer = Depends(reviewer)) -> list[dict[str, Any]]:
        p = visible(product_id, r)
        lead(r)
        return [{"source_id": x.source_id, "summary": x.summary(), "error": x.error}
                for x in await athena.sources.sync_product(p.id, actor=r.id)]

    @app.post("/api/products/{product_id}/onboard", status_code=202, dependencies=[Depends(enabled)])
    async def api_onboard(product_id: str, r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        p = visible(product_id, r)
        lead(r)
        start(p, r)
        return {"status": "started", "product_id": p.id, "check": f"/api/products/{p.id}"}

    @app.post("/api/products/{product_id}/proposal", dependencies=[Depends(enabled)])
    async def api_edit_proposal(product_id: str, payload: dict[str, Any], r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        p = visible(product_id, r)
        lead(r)
        prp = athena.onboarding.pending_proposal(p.id)
        if prp is None:
            raise HTTPException(404, "no pending proposal; run onboarding first")
        try:
            new = await athena.onboarding.revise(prp.id, payload.get("settings") or {}, editor=r.id)
        except ValidationError as e:
            raise HTTPException(400, f"invalid settings: {e.errors()[0]['msg']}") from e
        except (ValueError, PermissionError) as e:
            raise HTTPException(400, str(e)) from e
        return {"proposal_id": new.id, "draft_id": new.draft_id}

    @app.post("/api/products/{product_id}/knowledge/upload", status_code=201, dependencies=[Depends(enabled)])
    async def api_upload(product_id: str, file: UploadFile = File(...), visibility: str = Form("internal"),
                         r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        p = visible(product_id, r)
        lead(r)
        try:
            entry = await athena.sources.import_upload(p.id, file.filename or "upload.md", await file.read(),
                                                       visibility="public" if visibility == "public" else "internal", actor=r.id)
        except SourceError as e:
            raise HTTPException(400, str(e)) from e
        return {"id": entry.id, "title": entry.title, "visibility": entry.visibility, "status": entry.status}

    # ----- console -------------------------------------------------------------------------

    @app.get("/products", response_class=HTMLResponse, dependencies=[Depends(enabled)])
    async def products_page(request: Request, r: Reviewer = Depends(reviewer)) -> HTMLResponse:
        scope, counts = scope_for(athena.identity.get(r.id)), entry_counts()
        return page(request, "products.html", r, products=[summary(p, counts) for p in athena.products.all() if scope.allows(p.id)])

    @app.get("/products/{product_id}", response_class=HTMLResponse, dependencies=[Depends(enabled)])
    async def product_page(product_id: str, request: Request, r: Reviewer = Depends(reviewer)) -> HTMLResponse:
        p = visible(product_id, r)
        d = detail(p)
        principal = athena.identity.get(r.id)
        return page(request, "product.html", r, p=d, is_lead=bool(principal and principal.max_level >= Level.PRIVILEGED),
                    proposal_json=json.dumps(d["proposal"]["settings"], indent=2) if d["proposal"] else "")

    @app.post("/ui/products/{product_id}/{verb}", dependencies=[Depends(enabled)])
    async def ui_product(product_id: str, verb: str, request: Request, r: Reviewer = Depends(reviewer)) -> RedirectResponse:
        form = await request.form()
        check_csrf(r, str(form.get("token") or ""))
        p = visible(product_id, r)
        lead(r)
        back = f"/products/{p.id}"
        try:
            if verb == "sources":
                add_source(p, {k: (str(v) if v is not None else None) for k, v in form.items() if k != "token"}, r)
            elif verb == "sync":
                await athena.sources.sync_product(p.id, actor=r.id)
            elif verb == "onboard":
                start(p, r)
            elif verb == "upload":
                upload = form.get("file")
                if upload is None or isinstance(upload, str) or not upload.filename:
                    raise ValueError("choose a file to upload")
                await athena.sources.import_upload(p.id, upload.filename, await upload.read(),
                                                   visibility="public" if form.get("visibility") == "public" else "internal", actor=r.id)
            elif verb == "proposal":
                prp = athena.onboarding.pending_proposal(p.id)
                if prp is None:
                    raise ValueError("no pending proposal")
                await athena.onboarding.revise(prp.id, json.loads(str(form.get("settings") or "{}")), editor=r.id)
            else:
                raise HTTPException(404)
        except HTTPException as e:
            if e.status_code == 404:
                raise
            return RedirectResponse(f"{back}?error={quote(str(e.detail))}", status_code=303)
        except ValidationError as e:
            return RedirectResponse(f"{back}?error={quote('invalid settings: ' + e.errors()[0]['msg'])}", status_code=303)
        except (ValueError, PermissionError, SourceError) as e:
            return RedirectResponse(f"{back}?error={quote(str(e))}", status_code=303)
        return RedirectResponse(back, status_code=303)
