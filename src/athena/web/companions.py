"""Settings → Services (n8n, Uptime Kuma), Watched pages, and Uptime Kuma monitor proposals (Phase 3 §4, PRD R4).
Designs: ConnectN8n (04f), ConnectKuma (04g), ConnectWatch (04h).

Installed from web/app.py. Each part exists only when its flag is on (companion_services, watched_pages):
- Services (Admins, Operators): /settings/services lists them; /settings/services/n8n and /settings/services/kuma set
  each one up (bundled, yours, or off), test the connection, and show how events and alerts reach Athena. Secrets are
  masked. n8n's webhook workflows become Athena tools (features.n8n_tools) with a level each; Leads and Admins change
  those, as in /api/n8n-tools.
- Watched pages (Admins, Leads, Operators): pages the built-in webwatch checks, the watcher's mode, check all now. With
  per-team access a Lead manages only their products' pages (and pages with no product).
- Monitors (Admins, Leads, Operators): propose Uptime Kuma monitors for a product, and ask for the chosen ones, which
  becomes an L2 action draft through the dispatcher.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select

from ..accounts import AccountError
from ..companions import SPECS, WATCH_MODES, check_service, last_test, proposed_monitors, service_name, set_watch_mode, watch_mode
from ..connector_store import masked
from ..db import Case, Event, Incident, Message, Product
from ..identity import Principal
from ..scope import scope_for
from ..secretbox import SecretBoxError
from ..watch import EDITABLE, page_row
from .ui import route_exists

if TYPE_CHECKING:
    from ..runtime import Athena

SERVICE_ROLES = ("admin", "operator")
WATCH_ROLES = ("admin", "lead", "operator")
# Where "Save and continue" goes: the setup flow's order (design: n8n → monitoring → watched pages → tools).
NEXT = {"n8n": "/settings/services/n8n", "kuma": "/settings/services/kuma", "watch": "/watched-pages",
        "services": "/settings/services"}
LEVELS = [(0, "Reads", "Runs on its own"), (1, "Notes and drafts", "Automatic, logged on the case"),
          (2, "Templated, internal", "By your team's policy"), (3, "Reaches a customer", "One reviewer approves the exact input"),
          (4, "Changes customer data", "A reviewer cleared for L4"), (5, "Deletes or rotates credentials", "Two different reviewers")]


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

    def go(url: str, *, error: str | None = None, done: str | None = None, anchor: str = "") -> RedirectResponse:
        query = f"error={quote(error)}" if error else f"done={quote(done)}" if done else ""
        return RedirectResponse(url + (("&" if "?" in url else "?") + query if query else "") + anchor, status_code=303)

    def shared(request: Request) -> dict[str, Any]:
        """What every connection page shows: where "All connections" goes, and whether this is part of setup."""
        setup = getattr(athena, "setup", None)
        return {"hub": "/settings/connections" if route_exists(app, "/settings/connections") else "/settings/services",
                "in_setup": setup is not None and not setup.complete(),
                "public_url": athena.config.web.public_url.rstrip("/"),
                "intake_token": masked(athena.config.web.intake_token) if athena.config.web.intake_token else None,
                "tools_url": "/setup/tools" if route_exists(app, "/setup/tools") else None}

    def outside_events(limit: int = 5) -> list[dict[str, Any]]:
        """Recent events that came through /api/events: not from a connector Athena runs, not from voice tools."""
        names = {c.name for c in athena.connectors.all()} | {"voice"}
        with athena.db.session() as s:
            rows = list(s.scalars(select(Event).where(Event.source.not_in(sorted(names))).order_by(Event.created_at.desc()).limit(limit)))
            return [{"source": e.source, "type": e.event_type, "key": e.idempotency_key, "case_id": e.case_id,
                     "at": e.created_at} for e in rows]

    # ----- Settings → Services ------------------------------------------------------------------

    if services is not None:
        @app.get("/settings/services", response_class=HTMLResponse, include_in_schema=False)
        async def services_page(request: Request, p: Principal = Depends(service_admin)) -> HTMLResponse:
            rows = [{**services.row(n), "test": last_test(athena, n), "slug": "kuma" if n == "uptime_kuma" else n} for n in SPECS]
            watch = None
            if watches is not None:
                pages = watches.all(product_ids=product_ids(p))
                watch = {"mode": watch_mode(athena.db), "count": len(pages), "failing": sum(1 for x in pages if x.enabled and x.last_error)}
            return page(request, "settings_services.html", p, services=rows, specs=SPECS, watch=watch, **shared(request))

        @app.post("/settings/services/{name}", include_in_schema=False)
        async def service_form(name: str, request: Request, p: Principal = Depends(service_admin)) -> Response:
            form = await form_of(request, p)
            name = service_name(name)
            values = {k[4:]: v for k, v in form.items() if k.startswith("set_")}
            back = NEXT["kuma" if name == "uptime_kuma" else name] if name in SPECS else "/settings/services"
            if form.get("from") == "services":
                back = "/settings/services"
            mode = form.get("mode", "off")
            try:
                services.save(name, by=p.id, mode=mode, url=form.get("url") if mode == "existing" else None, values=values)
            except (AccountError, SecretBoxError) as e:
                return go(back, error=str(e))
            nxt = form.get("next", "")
            if nxt == "tools":
                return go("/setup/tools" if route_exists(app, "/setup/tools") else "/settings/services", done="saved")
            return go(NEXT.get(nxt, back), done="saved")

        @app.get("/settings/services/n8n", response_class=HTMLResponse, include_in_schema=False)
        async def n8n_page(request: Request, p: Principal = Depends(service_admin)) -> HTMLResponse:
            tools_on = athena.config.feature("n8n_tools")
            from ..automation.n8n import describe

            tools = [describe(t) for t in athena.n8n.all()] if tools_on else []
            test = last_test(athena, "n8n")
            offered = {t["url"] for t in tools}
            found = [{**w, "offered": w["url"] in offered, "suggest": _tool_name(w["name"])}
                     for w in ((test or {}).get("workflows") or [])]
            return page(request, "service_n8n.html", p, svc=services.row("n8n"), test=test, tools_on=tools_on, tools=tools,
                        found=found, products=products_for(p), names={x.id: x.name or x.slug for x in athena.products.all()},
                        can_edit_tools=_can_edit_tools(p), levels=LEVELS, events=outside_events(), **shared(request))

        @app.post("/settings/services/{slug}/test", include_in_schema=False)
        async def service_test(slug: str, request: Request, p: Principal = Depends(service_admin)) -> Response:
            await form_of(request, p)
            name = service_name(slug)
            if name not in SPECS:
                raise HTTPException(404, "no such service")
            await check_service(athena, services, name)
            return go(NEXT["kuma" if name == "uptime_kuma" else name], done="tested", anchor="#test")

        def tools_lead(p: Principal) -> None:
            if not athena.config.feature("n8n_tools"):
                raise HTTPException(404, "n8n workflow tools are off (features: n8n_tools)")
            if not _can_edit_tools(p):
                raise HTTPException(403, "only a Lead or Admin can change which workflows Athena may call")

        @app.post("/settings/services/n8n/tools", include_in_schema=False)
        async def n8n_add_tool(request: Request, p: Principal = Depends(service_admin)) -> Response:
            """Offer a webhook workflow to Athena as the tool n8n_<name>, at a level."""
            from ..automation.n8n import N8nError

            tools_lead(p)
            form = await form_of(request, p)
            data: dict[str, Any] = {"name": form.get("name", "").strip(), "description": form.get("description", "").strip(),
                                    "url": form.get("url", "").strip(), "changes_customer_data": form.get("changes_customer_data") == "on"}
            if form.get("level", "") != "":
                data["level"] = form["level"]
            if form.get("product"):
                own_product(p, form["product"])
                data["product"] = form["product"]
            if form.get("auth_header") or form.get("secret_env"):
                data["auth_header"], data["secret_env"] = form.get("auth_header", ""), form.get("secret_env", "")
            try:
                athena.n8n.save(data, actor=p.id)
            except (N8nError, ValueError) as e:
                return go("/settings/services/n8n", error=str(e), anchor="#tools")
            return go("/settings/services/n8n", done="offered to Athena", anchor="#tools")

        @app.post("/settings/services/n8n/tools/{tool_id}", include_in_schema=False)
        async def n8n_change_tool(tool_id: str, request: Request, p: Principal = Depends(service_admin)) -> Response:
            """Change a workflow tool's level, or turn it on or off for Athena; `remove` deletes it."""
            from ..automation.n8n import N8nError

            tools_lead(p)
            form = await form_of(request, p)
            row = athena.n8n.get(tool_id)
            if row is None:
                raise HTTPException(404, "unknown workflow tool")
            if form.get("remove") == "1":
                athena.n8n.delete(row, actor=p.id)
                return go("/settings/services/n8n", done="removed", anchor="#tools")
            changes: dict[str, Any] = {"enabled": form.get("enabled") == "on"}
            if form.get("level", "") != "":
                changes["level"] = form["level"]
            try:
                athena.n8n.save(changes, actor=p.id, existing=row)
            except (N8nError, ValueError) as e:
                return go("/settings/services/n8n", error=str(e), anchor="#tools")
            return go("/settings/services/n8n", done="saved", anchor="#tools")

        @app.get("/settings/services/kuma", response_class=HTMLResponse, include_in_schema=False)
        async def kuma_page(request: Request, src: str = "kuma", product: str = "",
                            p: Principal = Depends(service_admin)) -> HTMLResponse:
            mine = products_for(p)
            chosen = next((x for x in mine if x.id == product), mine[0] if mine else None)
            monitors = proposed_monitors(athena.db, chosen) if chosen is not None and kuma is not None else []
            hooks = [c for c in athena.connectors.all() if c.type == "monitoring"]
            hook = hooks[0] if hooks else None
            token = hook.setting("token") if hook else None
            svc = services.row("uptime_kuma")
            with athena.db.session() as s:
                alerts = list(s.scalars(select(Event).where(Event.source.in_([h.name for h in hooks] or [""]))
                                        .order_by(Event.created_at.desc()).limit(5)))
                incidents = list(s.scalars(select(Incident).where(Incident.org_id == athena.config.organization_id)
                                           .order_by(Incident.last_seen.desc()).limit(3)))
                linked = {i.id: len(list(s.scalars(select(Case.id).where(Case.incident_id == i.id)))) for i in incidents}
            return page(request, "service_kuma.html", p, svc=svc, test=last_test(athena, "uptime_kuma"),
                        src=src if src in ("kuma", "am", "json") else "kuma", products=mine, chosen=chosen, monitors=monitors,
                        hook=hook, token=masked(token) if token else None, port=athena.config.web.port,
                        alerts=alerts, incidents=incidents, linked=linked, **shared(request))

        if kuma is not None:
            @app.post("/settings/services/kuma/monitors", include_in_schema=False)
            async def kuma_monitors(request: Request, p: Principal = Depends(service_admin)) -> Response:
                """The monitors picked from a product's proposal, as one L2 action draft (policy runs it, or a reviewer)."""
                form = await request.form()
                check_csrf(p, str(form.get("token", "")))
                product_id = str(form.get("product_id", ""))
                own_product(p, product_id)
                urls = [str(u) for u in form.getlist("url")]
                back = f"/settings/services/kuma?product={quote(product_id)}"
                if not urls:
                    return go(back, error="choose at least one monitor", anchor="#monitors")
                try:
                    draft = await kuma.request(product_id, urls, by=p.id)
                except AccountError as e:
                    return go(back, error=str(e), anchor="#monitors")
                done = "monitors created in Kuma" if draft.status == "sent" else "asked: the request waits for a reviewer"
                return go(back, done=done, anchor="#monitors")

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
                return services.save(service_name(name), by=p.id, mode=str(payload.get("mode", "off")), url=payload.get("url"), values=values)
            except (AccountError, SecretBoxError) as e:
                raise HTTPException(404 if str(e).startswith("unknown service") else 422, str(e)) from None

        @app.post("/api/services/{name}/test", tags=["services"])
        async def api_test_service(name: str, p: Principal = Depends(service_admin)) -> dict[str, Any]:
            """Read-only checks: it answers; n8n's API key lists workflows (webhook ones kept); Athena can sign in to Kuma."""
            try:
                return await check_service(athena, services, service_name(name))
            except AccountError as e:
                raise HTTPException(404, str(e)) from None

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

        def latest_change(p: Principal) -> dict[str, Any] | None:
            """The most recent web change case this person may see, with its diff, for the preview."""
            with athena.db.session() as s:
                case = s.scalars(scope_for(p).filter_cases(select(Case).where(
                    Case.org_id == athena.config.organization_id, Case.kind == "web_change")).order_by(Case.created_at.desc())).first()
                if case is None:
                    return None
                first = s.scalars(select(Message).where(Message.case_id == case.id).order_by(Message.created_at)).first()
                body = first.body if first else ""
                diff = body.split("Diff:\n", 1)[1] if "Diff:\n" in body else ""
                lines = [ln for ln in diff.splitlines() if ln[:1] in "+-" and not ln.startswith(("+++", "---"))][:14]
                return {"id": case.id, "title": case.title, "status": case.status, "at": case.created_at,
                        "resolution": case.resolution, "lines": lines}

        @app.get("/watched-pages", response_class=HTMLResponse, include_in_schema=False)
        async def watched_page(request: Request, p: Principal = Depends(watcher)) -> HTMLResponse:
            rows = [page_row(x) for x in watches.all(product_ids=product_ids(p))]
            products = products_for(p)
            names = {x.id: x.name or x.slug for x in athena.products.all()}
            groups: list[dict[str, Any]] = [{"id": x.id, "name": names[x.id], "pages": [r for r in rows if r["product_id"] == x.id]}
                                            for x in products]
            loose = [r for r in rows if not r["product_id"] or r["product_id"] not in {x.id for x in products}]
            if loose:
                groups.append({"id": "", "name": "No project", "pages": loose})
            checked = [r for r in rows if r["enabled"] and r["last_checked_at"]]
            return page(request, "watched_pages.html", p, pages=rows, groups=[g for g in groups if g["pages"]],
                        products=products, js_on=athena.config.feature("webwatch_js"), names=names, mode=watch_mode(athena.db),
                        modes=WATCH_MODES, change=latest_change(p),
                        stats={"enabled": sum(1 for r in rows if r["enabled"]), "checked": len(checked),
                               "failing": [r for r in rows if r["enabled"] and r["last_error"]],
                               "js": [r for r in rows if r["enabled"] and r["render_js"]]},
                        can_mode=p.role in ("admin", "operator"), **shared(request))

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

        @app.post("/watched-pages/mode", include_in_schema=False)
        async def watched_mode(request: Request, p: Principal = Depends(watcher)) -> Response:
            """Built-in watcher, your own detector, or off. Admins and Operators: it changes what Athena fetches."""
            form = await form_of(request, p)
            if p.role not in ("admin", "operator"):
                raise HTTPException(403, "only Admins and Operators change how pages are watched")
            try:
                set_watch_mode(athena.db, athena.config.organization_id, form.get("mode", ""), by=p.id)
            except AccountError as e:
                return go("/watched-pages", error=str(e))
            nxt = form.get("next", "")
            if nxt == "tools":
                return go("/setup/tools" if route_exists(app, "/setup/tools") else "/watched-pages", done="saved")
            return go("/watched-pages", done="saved")

        @app.post("/watched-pages/check", include_in_schema=False)
        async def watched_check(request: Request, p: Principal = Depends(watcher)) -> Response:
            """Check all pages now: each page this person manages is fetched at once, and a real change opens its case."""
            await form_of(request, p)
            if watch_mode(athena.db) != "builtin":
                return go("/watched-pages", error="the built-in watcher is off, so Athena doesn't fetch pages")
            mine = {x.url for x in watches.all(product_ids=product_ids(p)) if x.enabled}
            changed = 0
            for conn in athena.connectors.all():
                if conn.type != "webwatch":
                    continue
                for pg in conn.pages():
                    if pg["url"] in mine:
                        conn.save_cursor(f"checked:{pg['url']}", 0)
                for ev in await conn.poll():
                    result = await athena.ingest(ev)
                    changed += 0 if result.deduped else 1
            athena.db.audit(athena.config.organization_id, p.id, "watch.checked_now", pages=len(mine), changed=changed)
            return go("/watched-pages", done=f"checked {len(mine)} page{'s' if len(mine) != 1 else ''}, {changed} changed",
                      anchor="#pages")

        @app.post("/watched-pages/{page_id}/{verb}", include_in_schema=False)
        async def watched_action(page_id: str, verb: str, request: Request, p: Principal = Depends(watcher)) -> Response:
            form = await form_of(request, p)
            page_or_404(p, page_id)
            if verb == "remove":
                watches.remove(page_id, by=p.id)
            elif verb in ("pause", "resume"):
                watches.update(page_id, by=p.id, enabled=verb == "resume")
            elif verb == "edit":
                fields = {k: form.get(k, "") for k in ("label", "every_minutes", "css", "region_regex", "ignore_regex", "min_changed_chars")
                          if k in form}
                if "every_minutes" in fields and fields["every_minutes"] == "":
                    fields.pop("every_minutes")
                if "min_changed_chars" in fields and fields["min_changed_chars"] == "":
                    fields.pop("min_changed_chars")
                fields["render_js"] = form.get("render_js") == "on"
                fields["enabled"] = form.get("enabled") == "on"
                try:
                    watches.update(page_id, by=p.id, **fields)
                except AccountError as e:
                    return go("/watched-pages", error=str(e), anchor=f"#wp-{page_id}")
                return go("/watched-pages", done="saved", anchor=f"#wp-{page_id}")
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

        @app.get("/api/watched-pages/mode", tags=["watch"])
        async def api_watch_mode(p: Principal = Depends(watcher)) -> dict[str, Any]:
            """builtin | own | off: whether the built-in watcher fetches the pages managed here."""
            return {"mode": watch_mode(athena.db), "modes": list(WATCH_MODES)}


def _can_edit_tools(p: Principal) -> bool:
    """As /api/n8n-tools: Leads and Admins, or anyone cleared for L4."""
    return p.role in ("admin", "lead") or p.max_level >= 4


def _tool_name(title: str) -> str:
    """A tool name from a workflow's name: lowercase letters, digits and _, starting with a letter."""
    import re

    name = re.sub(r"[^a-z0-9]+", "_", title.lower()).strip("_")
    name = name if name[:1].isalpha() else f"wf_{name}"
    return name[:40] or "workflow"
