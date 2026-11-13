"""Settings → Services, Watched pages, and Uptime Kuma monitor proposals (Phase 3 §4, PRD R4).

Installed from web/app.py. Each part exists only when its flag is on (companion_services, watched_pages):
- Services (Admins, Operators): n8n and Uptime Kuma, bundled or connected; secrets masked.
- Watched pages (Admins, Leads, Operators): pages the built-in webwatch checks. With per-team access a Lead manages
  only their products' pages (and pages with no product).
- Monitors (Admins, Leads, Operators): propose Uptime Kuma monitors for a product, and ask for the chosen ones, which
  becomes an L2 action draft through the dispatcher.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ..accounts import AccountError
from ..companions import SPECS, proposed_monitors
from ..db import Product
from ..identity import Principal
from ..scope import scope_for
from ..secretbox import SecretBoxError
from ..watch import EDITABLE, page_row

if TYPE_CHECKING:
    from ..runtime import Athena

SERVICE_ROLES = ("admin", "operator")
WATCH_ROLES = ("admin", "lead", "operator")


def install(app: FastAPI, athena: Athena, *, page: Callable[..., HTMLResponse], require: Callable[..., Principal],
            check_csrf: Callable[[Any, str], None]) -> None:
    services, kuma, watches = getattr(athena, "services", None), getattr(athena, "kuma", None), getattr(athena, "watches", None)
    app.state.companions = {"services": services is not None, "watched": watches is not None}
    if services is None and watches is None:
        return

    def role_in(roles: tuple[str, ...]) -> Callable[[Request], Principal]:
        def dep(request: Request) -> Principal:
            p = require(request)
            if p.role not in roles:
                raise HTTPException(403, f"only {', '.join(r.replace('_', ' ').title() + 's' for r in roles)} can do that")
            return p
        return dep

    service_admin, watcher = role_in(SERVICE_ROLES), role_in(WATCH_ROLES)

    def products_for(p: Principal) -> list[Product]:
        scope = scope_for(p)
        return [x for x in athena.products.all() if scope.everything or p.role == "operator" or x.id in scope.products]

    def product_ids(p: Principal) -> set[str] | None:
        scope = scope_for(p)
        return None if scope.everything or p.role == "operator" else set(scope.products)

    def own_product(p: Principal, product_id: str | None) -> None:
        ids = product_ids(p)
        if product_id and ids is not None and product_id not in ids:
            raise HTTPException(404, "no such product")

    async def form_of(request: Request, p: Principal) -> dict[str, str]:
        form = {k: v for k, v in (await request.form()).items() if isinstance(v, str)}
        check_csrf(p, form.pop("token", ""))
        return form

    # ----- Settings → Services ------------------------------------------------------------------

    if services is not None:
        @app.get("/settings/services", response_class=HTMLResponse, include_in_schema=False)
        async def services_page(request: Request, p: Principal = Depends(service_admin)) -> HTMLResponse:
            return page(request, "settings_services.html", p, services=services.rows(), specs=SPECS)

        @app.post("/settings/services/{name}", include_in_schema=False)
        async def service_form(name: str, request: Request, p: Principal = Depends(service_admin)) -> Response:
            form = await form_of(request, p)
            values = {k[4:]: v for k, v in form.items() if k.startswith("set_")}
            try:
                services.save(name, by=p.id, mode=form.get("mode", "off"), url=form.get("url"), values=values)
            except (AccountError, SecretBoxError) as e:
                return RedirectResponse(f"/settings/services?error={quote(str(e))}", status_code=303)
            return RedirectResponse("/settings/services?done=saved", status_code=303)

        @app.get("/api/services", tags=["services"])
        async def api_services(p: Principal = Depends(service_admin)) -> list[dict[str, Any]]:
            """n8n and Uptime Kuma: off, bundled (a compose profile) or an existing instance. Secrets are masked."""
            return services.rows()

        @app.put("/api/services/{name}", tags=["services"])
        async def api_save_service(name: str, payload: dict[str, Any], p: Principal = Depends(service_admin)) -> dict[str, Any]:
            """{mode: off|bundled|existing, url?, settings: {...}}. A secret sent back masked, or left out, is kept."""
            values = payload.get("settings") or {}
            if not isinstance(values, dict):
                raise HTTPException(422, "settings must be an object")
            try:
                return services.save(name, by=p.id, mode=str(payload.get("mode", "off")), url=payload.get("url"), values=values)
            except (AccountError, SecretBoxError) as e:
                raise HTTPException(404 if str(e).startswith("unknown service") else 422, str(e)) from None

    # ----- Uptime Kuma monitors for a product ---------------------------------------------------

    if kuma is not None:
        def product_or_404(p: Principal, product_id: str) -> Product:
            own_product(p, product_id)
            with athena.db.session() as s:
                product = s.get(Product, product_id)
            if product is None:
                raise HTTPException(404, "no such product")
            return product

        @app.get("/api/products/{product_id}/monitors", tags=["services"])
        async def api_proposed_monitors(product_id: str, p: Principal = Depends(watcher)) -> dict[str, Any]:
            """Monitors Athena proposes for the product's website, docs, app and status URLs."""
            product = product_or_404(p, product_id)
            return {"connected": kuma.connected(), "monitors": proposed_monitors(athena.db, product)}

        @app.post("/api/products/{product_id}/monitors", tags=["services"], status_code=202)
        async def api_request_monitors(product_id: str, payload: dict[str, Any], p: Principal = Depends(watcher)) -> dict[str, Any]:
            """{urls: [...]} from the proposal. Queued as an L2 action draft: policy or a reviewer decides, then Kuma."""
            product_or_404(p, product_id)
            try:
                draft = await kuma.request(product_id, [str(u) for u in payload.get("urls") or []], by=p.id)
            except AccountError as e:
                raise HTTPException(422, str(e)) from None
            return {"draft": athena.dispatcher.describe(draft)}

    # ----- Watched pages ------------------------------------------------------------------------

    if watches is not None:
        def page_or_404(p: Principal, page_id: str) -> Any:
            row = watches.get(page_id)
            ids = product_ids(p)
            if row is None or (ids is not None and row.product_id and row.product_id not in ids):
                raise HTTPException(404, "no such watched page")
            return row

        @app.get("/watched-pages", response_class=HTMLResponse, include_in_schema=False)
        async def watched_page(request: Request, p: Principal = Depends(watcher)) -> HTMLResponse:
            return page(request, "watched_pages.html", p, pages=[page_row(x) for x in watches.all(product_ids=product_ids(p))],
                        products=products_for(p), js_on=athena.config.feature("webwatch_js"),
                        names={x.id: x.name or x.slug for x in athena.products.all()})

        @app.post("/watched-pages", include_in_schema=False)
        async def watched_form(request: Request, p: Principal = Depends(watcher)) -> Response:
            form = await form_of(request, p)
            try:
                if form.get("from_product"):
                    own_product(p, form["from_product"])
                    added = watches.add_product_defaults(form["from_product"], by=p.id)
                    return RedirectResponse(f"/watched-pages?done={len(added)}+added", status_code=303)
                fields = {k: v for k, v in form.items() if k in ("url", "label", "product_id", "every_minutes", "css", "region_regex",
                                                               "ignore_regex", "min_changed_chars") and v != ""}
                fields["render_js"] = form.get("render_js") == "on"
                own_product(p, fields.get("product_id"))
                watches.add(by=p.id, **fields)
            except AccountError as e:
                return RedirectResponse(f"/watched-pages?error={quote(str(e))}", status_code=303)
            return RedirectResponse("/watched-pages?done=added", status_code=303)

        @app.post("/watched-pages/{page_id}/{verb}", include_in_schema=False)
        async def watched_action(page_id: str, verb: str, request: Request, p: Principal = Depends(watcher)) -> Response:
            await form_of(request, p)
            page_or_404(p, page_id)
            if verb == "remove":
                watches.remove(page_id, by=p.id)
            elif verb in ("pause", "resume"):
                watches.update(page_id, by=p.id, enabled=verb == "resume")
            else:
                raise HTTPException(404)
            return RedirectResponse("/watched-pages", status_code=303)

        @app.get("/api/watched-pages", tags=["watch"])
        async def api_watched(p: Principal = Depends(watcher)) -> list[dict[str, Any]]:
            return [page_row(x) for x in watches.all(product_ids=product_ids(p))]

        @app.post("/api/watched-pages", tags=["watch"], status_code=201)
        async def api_add_watch(payload: dict[str, Any], p: Principal = Depends(watcher)) -> dict[str, Any]:
            """{url, label?, product_id?, every_minutes?, css? | region_regex?, ignore_regex?, min_changed_chars?, render_js?}"""
            own_product(p, payload.get("product_id"))
            if set(payload) - set(EDITABLE):
                raise HTTPException(422, f"unknown field: {', '.join(sorted(set(payload) - set(EDITABLE)))}")
            try:
                return page_row(watches.add(by=p.id, **payload))
            except (AccountError, TypeError) as e:
                raise HTTPException(422, str(e)) from None

        @app.post("/api/watched-pages/from-product/{product_id}", tags=["watch"], status_code=201)
        async def api_watch_product(product_id: str, p: Principal = Depends(watcher)) -> list[dict[str, Any]]:
            """Watch the product's changelog, status, pricing, docs and website pages (from its sources)."""
            own_product(p, product_id)
            try:
                return [page_row(x) for x in watches.add_product_defaults(product_id, by=p.id)]
            except AccountError as e:
                raise HTTPException(404, str(e)) from None

        @app.patch("/api/watched-pages/{page_id}", tags=["watch"])
        async def api_update_watch(page_id: str, payload: dict[str, Any], p: Principal = Depends(watcher)) -> dict[str, Any]:
            page_or_404(p, page_id)
            own_product(p, payload.get("product_id"))
            try:
                return page_row(watches.update(page_id, by=p.id, **payload))
            except (AccountError, TypeError) as e:
                raise HTTPException(422, str(e)) from None

        @app.delete("/api/watched-pages/{page_id}", tags=["watch"])
        async def api_remove_watch(page_id: str, p: Principal = Depends(watcher)) -> dict[str, Any]:
            page_or_404(p, page_id)
            watches.remove(page_id, by=p.id)
            return {"deleted": page_id}
