"""Settings → Services (n8n, Uptime Kuma, the browser), Watched pages, and Uptime Kuma monitor proposals (Phase 3 §4, PRD R4).
Designs: ConnectN8n (04f), ConnectKuma (04g), ConnectWatch (04h).

Installed from web/app.py. Each part exists only when its flag is on (companion_services, watched_pages):
- Services (Admins, Leads; Viewers look): /settings/services lists them; /settings/services/n8n and /settings/services/kuma set
  each one up (bundled, yours, or off), test the connection, and show how events and alerts reach Athena. Secrets are
  masked. n8n's webhook workflows become Athena tools (features.n8n_tools) with a level each; Leads and Admins change
  those, as in /api/n8n-tools.
- Watched pages (Admins, Leads; Viewers look): pages the built-in webwatch checks, check all now, pages proposed from a
  project's addresses. Someone who works only some products manages those products' pages; a page in no product, and the
  watcher's mode (built-in, your own detector, off), belong to whoever sees every product. /watched-pages is a console page (base.html) that
  follows the top bar's project; inside the setup flow (?flow=setup, linked from Uptime Kuma's "Save and continue") the
  same template wears the wizard (Back to connections / Skip / Save and continue to tools). Form errors show in place.
- Monitors (Admins, Leads; Viewers look): propose Uptime Kuma monitors for a product, and ask for the chosen ones, which
  becomes an L2 action draft through the dispatcher.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from datetime import timedelta
from functools import partial
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select

from .. import permissions, product_reach
from ..accounts import AccountError
from ..browser import PRODUCT_DOMAINS, TOKEN_ENV, parse_domains
from ..companions import SPECS, WATCH_MODES, check_service, last_test, proposed_monitors, service_name, set_watch_mode, watch_mode
from ..connector_store import masked
from ..db import Case, Event, Incident, Message, Product, now
from ..identity import Principal, sees_all
from ..overview import ago_iso
from ..permissions import RolesWith
from ..scope import scope_for
from ..secretbox import SecretBoxError
from ..watch import EDITABLE, page_row
from . import forms
from .ui import current_project_id, route_exists

if TYPE_CHECKING:
    from ..runtime import Athena

# Round 8: Admins and Leads change services and watched pages; Viewers see them (auth.WebAuth.require refuses their writes).
# Round 9: who reads them sees every product or may change them; who changes them holds the permission (Settings →
# Roles & permissions): services "Manages connections, services and Health", watched pages "Sets goals, routines and
# watched pages". Live views, so `role in WATCH_ROLES` follows the configuration.
SERVICE_PERM, WATCH_PERM = "connections", "goals"

SERVICE_ROLES = RolesWith(SERVICE_PERM, readers=True)
WATCH_ROLES = RolesWith(WATCH_PERM, readers=True)
# Where "Save and continue" goes: the setup flow's order (design: n8n → monitoring → watched pages → tools).
NEXT = {"n8n": "/settings/services/n8n", "kuma": "/settings/services/kuma", "watch": "/watched-pages?flow=setup",
        "services": "/settings/services", "browser": "/settings/services/browser"}
LEVELS = [(0, "Reads", "Runs on its own"), (1, "Notes and drafts", "Automatic, logged on the case"),
          (2, "Templated, internal", "By your team's policy"), (3, "Reaches a customer", "One reviewer approves the exact input"),
          (4, "Changes customer data", "A reviewer cleared for L4"), (5, "Deletes or rotates credentials", "Two different reviewers")]


def install(app: FastAPI, athena: Athena, *, page: Callable[..., HTMLResponse], require: Callable[..., Principal],
            check_csrf: Callable[[Any, str], None]) -> None:
    services, kuma, watches = getattr(athena, "services", None), getattr(athena, "kuma", None), getattr(athena, "watches", None)
    app.state.companions = {"services": services is not None, "watched": watches is not None}
    if services is None and watches is None:
        return

    def role_in(perm: str) -> Callable[[Request], Principal]:
        """Reads: those who see every product or hold `perm`; changes: those who hold it."""
        def dep(request: Request) -> Principal:
            p = require(request)
            change = request.method not in ("GET", "HEAD", "OPTIONS")
            if not (permissions.allows(p, perm) or (not change and sees_all(p))):
                raise HTTPException(403, permissions.only_words(perm))
            return p
        return dep

    service_admin, watcher = role_in(SERVICE_PERM), role_in(WATCH_PERM)

    def products_for(p: Principal) -> list[Product]:
        scope = scope_for(p)
        return [x for x in athena.products.all() if scope.everything or sees_all(p) or x.id in scope.products]

    def product_ids(p: Principal) -> set[str] | None:
        scope = scope_for(p)
        return None if scope.everything or sees_all(p) else set(scope.products)

    def own_product(p: Principal, product_id: str | None) -> None:
        ids = product_ids(p)
        if product_id and ids is not None and product_id not in ids:
            raise HTTPException(404, "no such product")

    def runs_watcher(p: Principal) -> bool:
        """How pages are watched is one setting for every product, so it isn't for someone who works only some."""
        return permissions.allows(p, WATCH_PERM) and product_ids(p) is None

    form_of = partial(forms.strings_without_token, check_csrf=check_csrf)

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

        def admins_only(p: Principal, name: str) -> None:
            if name in SPECS and SPECS[name].admin_only and p.role != "admin":
                raise HTTPException(403, f"only Admins change {SPECS[name].label}'s settings")

        @app.post("/settings/services/{name}", include_in_schema=False)
        async def service_form(name: str, request: Request, p: Principal = Depends(service_admin)) -> Response:
            form = await form_of(request, p)
            name = service_name(name)
            admins_only(p, name)
            values = {k[4:]: v for k, v in form.items() if k.startswith("set_")}
            back = NEXT["kuma" if name == "uptime_kuma" else name] if name in SPECS else "/settings/services"
            if form.get("from") == "services":
                back = "/settings/services"
            mode = form.get("mode", "off")
            try:
                services.save(name, by=p.id, mode=mode, url=form.get("url") if mode == "existing" else None, values=values,
                              clear=[k[6:] for k in form if k.startswith("clear_")], admin=p.role == "admin")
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
                try:
                    athena.n8n.delete(row, actor=p.id)
                except N8nError as e:
                    return go("/settings/services/n8n", error=str(e), anchor="#tools")
                return go("/settings/services/n8n", done="removed", anchor="#tools")
            changes: dict[str, Any] = {"enabled": form.get("enabled") == "on"}
            if form.get("level", "") != "":
                changes["level"] = form["level"]
            if form.get("secret_env", "").strip():  # renaming a variable saved under the old N8N_ names
                changes["secret_env"] = form["secret_env"].strip()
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

        @app.get("/settings/services/browser", response_class=HTMLResponse, include_in_schema=False)
        async def browser_page(request: Request, p: Principal = Depends(service_admin)) -> HTMLResponse:
            mine = products_for(p)
            return page(request, "service_browser.html", p, svc=services.row("browser"), test=last_test(athena, "browser"),
                        may_change=p.role == "admin", tools_on=getattr(athena, "browser", None) is not None,
                        token_from_env=bool(os.environ.get(TOKEN_ENV, "").strip()),
                        private_on=athena.config.diagnostics_allow_private_targets is True,
                        products=[{"id": x.id, "name": x.name or x.slug, "domains": (x.settings or {}).get(PRODUCT_DOMAINS) or []} for x in mine],
                        **shared(request))

        @app.post("/settings/services/browser/products", include_in_schema=False)
        async def browser_product(request: Request, p: Principal = Depends(service_admin)) -> Response:
            """The sites one product's cases may use, inside the install's list."""
            form = await form_of(request, p)
            admins_only(p, "browser")
            try:
                domains = parse_domains(form.get("domains", ""))
            except ValueError as e:
                return go(NEXT["browser"], error=str(e), anchor="#products")
            with athena.db.session() as s:
                product = s.get(Product, form.get("product_id", ""))
                if product is None:
                    raise HTTPException(404, "no such product")
                product.settings = {**{k: v for k, v in (product.settings or {}).items() if k != PRODUCT_DOMAINS},
                                    **({PRODUCT_DOMAINS: domains} if domains else {})}
                product_id = product.id
            athena.db.audit(athena.config.organization_id, p.id, "product.settings_changed", product_id=product_id, changed=[PRODUCT_DOMAINS])
            return go(NEXT["browser"], done="saved", anchor="#products")

        @app.get("/api/services", tags=["services"])
        async def api_services(p: Principal = Depends(service_admin)) -> list[dict[str, Any]]:
            """n8n, Uptime Kuma and the browser: off, bundled (a compose profile) or an existing instance. Secrets are masked."""
            return services.rows()

        @app.put("/api/services/{name}", tags=["services"])
        async def api_save_service(name: str, payload: dict[str, Any], p: Principal = Depends(service_admin)) -> dict[str, Any]:
            """{mode: off|bundled|existing, url?, settings: {...}}. A secret sent back masked, or left out, is kept.
            The browser's settings are the Admins'."""
            admins_only(p, service_name(name))
            values = payload.get("settings") or {}
            if not isinstance(values, dict):
                raise HTTPException(422, "settings must be an object")
            try:
                return services.save(service_name(name), by=p.id, mode=str(payload.get("mode", "off")), url=payload.get("url"),
                                     values=values, admin=p.role == "admin")
            except (AccountError, SecretBoxError) as e:
                raise HTTPException(404 if str(e).startswith("unknown service") else 422, str(e)) from None

        @app.post("/api/services/{name}/test", tags=["services"])
        async def api_test_service(name: str, p: Principal = Depends(service_admin)) -> dict[str, Any]:
            """Read-only checks: it answers; n8n's API key lists workflows (webhook ones kept); Athena can sign in to Kuma; the browser starts."""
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
        async def api_proposed_monitors(product_id: str, p: Principal = Depends(service_admin)) -> dict[str, Any]:
            """Monitors Athena proposes for the product's website, docs, app and status URLs."""
            product = product_or_404(p, product_id)
            return {"connected": kuma.connected(), "monitors": proposed_monitors(athena.db, product)}

        @app.post("/api/products/{product_id}/monitors", tags=["services"], status_code=202)
        async def api_request_monitors(product_id: str, payload: dict[str, Any],
                                       p: Principal = Depends(service_admin)) -> dict[str, Any]:
            """Whoever manages services, as in Settings → Services: Uptime Kuma asks from inside the network. {urls: [...]} from the proposal. Queued as an L2 action draft: policy or a reviewer decides, then Kuma."""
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
            if ids is not None and not row.product_id:
                raise HTTPException(403, product_reach.PAGE_FOR_ALL)
            return row

        def page_product(p: Principal, product_id: str | None) -> None:
            """The product a page is filed under: one of theirs. Only someone who sees every product leaves it empty."""
            own_product(p, product_id)
            if not product_id and product_ids(p) is not None:
                raise AccountError(product_reach.PAGE_NEEDS_PRODUCT)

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

        def watch_home(flow_on: bool) -> str:
            return "/watched-pages" + ("?flow=setup" if flow_on else "")

        def render(request: Request, p: Principal, *, flow_on: bool, status: int = 200, **extra: Any) -> HTMLResponse:
            """The Watched pages page. In the console it follows the top bar's project; in the setup flow it shows all."""
            rows = [page_row(x) for x in watches.all(product_ids=product_ids(p))]
            products = products_for(p)
            names = {x.id: x.name or x.slug for x in products}
            current = current_project_id(request)
            focus = next((x for x in products if x.id == current), None) if not flow_on else None
            shown = [r for r in rows if r["product_id"] == focus.id] if focus else rows
            for r in shown:
                r["project"] = names.get(r["product_id"] or "", "")
                r["checked_ago"] = ago_iso(r["last_checked_at"]) if r["last_checked_at"] else ""
                r["changed_ago"] = ago_iso(r["last_changed_at"]) if r["last_changed_at"] else ""
                r["state"] = ("paused" if not r["enabled"] else "bad" if r["last_error"] else "ok" if r["last_checked_at"] else "new")
            checked = [r for r in shown if r["enabled"] and r["last_checked_at"]]
            propose_id = str(request.query_params.get("propose") or extra.pop("propose_id", "") or "")
            proposal = None
            if propose_id and propose_id in {x.id for x in products}:
                proposal = {"product": next(x for x in products if x.id == propose_id), "pages": watches.proposals(propose_id)}
            week_ago = (now() - timedelta(days=7)).isoformat()
            mode = watch_mode(athena.db)
            resp = page(request, "watched_pages.html", p, pages=shown, all_count=len(rows), focus=focus,
                        products=products, js_on=athena.config.feature("webwatch_js"), names=names, mode=mode,
                        modes=WATCH_MODES, change=latest_change(p), proposal=proposal,
                        stats={"enabled": sum(1 for r in shown if r["enabled"]), "checked": len(checked),
                               "failing": [r for r in shown if r["enabled"] and r["last_error"]],
                               "changed": sum(1 for r in shown if r["last_changed_at"] and r["last_changed_at"] >= week_ago),
                               "js": [r for r in shown if r["enabled"] and r["render_js"]]},
                        can_mode=runs_watcher(p), limited=product_ids(p) is not None, in_flow=flow_on,
                        layout="wizard.html" if flow_on else "base.html",
                        **{"add_error": None, "add_values": {}, "edit_errors": {}, "mode_error": None, **shared(request), **extra})
            resp.status_code = status
            return resp

        def field_of(message: str) -> str:
            """Which form field a refusal from watch.validate is about, to show it there."""
            low = message.lower()
            for key in ("region_regex", "ignore_regex", "min_changed_chars", "every_minutes"):
                if key in low:
                    return key
            if low.startswith("css"):
                return "css"
            if "every 5 minutes" in low:
                return "every_minutes"
            if "url" in low or "already watched" in low:
                return "url"
            return ""

        def placed(message: str) -> dict[str, Any]:
            """A refusal, shown at its field when there is one ({"fields": {name: message}}), else above the form."""
            message = message[:1].upper() + message[1:]
            name = field_of(message)
            return {"fields": {name: message}, "message": ""} if name else {"fields": {}, "message": message}

        @app.get("/watched-pages", response_class=HTMLResponse, include_in_schema=False)
        async def watched_page(request: Request, p: Principal = Depends(watcher)) -> HTMLResponse:
            return render(request, p, flow_on=request.query_params.get("flow") == "setup" and p.role == "admin")

        @app.post("/watched-pages", include_in_schema=False, response_model=None)
        async def watched_form(request: Request, p: Principal = Depends(watcher)) -> Response:
            raw = await request.form()
            check_csrf(p, str(raw.get("token", "")))
            form = {k: v for k, v in raw.items() if isinstance(v, str)}
            flow_on = form.get("flow") == "setup" and p.role == "admin"
            home = watch_home(flow_on)
            if form.get("from_product"):  # pages proposed from a project's addresses
                own_product(p, form["from_product"])
                picked = {str(x) for x in raw.getlist("pick")} if form.get("proposed") else None
                if picked is not None and not picked:
                    return render(request, p, flow_on=flow_on, status=400, propose_id=form["from_product"],
                                  propose_error="Pick at least one page to watch.")
                try:
                    added = watches.add_product_defaults(form["from_product"], by=p.id, only=picked)
                except AccountError as e:
                    return go(home, error=str(e))
                n = len(added)
                return go(home, done=f"Watching {n} more page{'s' if n != 1 else ''}", anchor="#pages")
            fields = {k: v for k, v in form.items() if k in ("url", "label", "product_id", "every_minutes", "css", "region_regex",
                                                           "ignore_regex", "min_changed_chars") and v != ""}
            fields["render_js"] = form.get("render_js") == "on"
            try:
                page_product(p, fields.get("product_id"))
                watches.add(by=p.id, **fields)
            except AccountError as e:
                return render(request, p, flow_on=flow_on, status=400, add_error=placed(str(e)), add_values=form)
            return go(home, done=f"Watching {fields.get('label') or fields.get('url')}", anchor="#pages")

        @app.post("/watched-pages/mode", include_in_schema=False, response_model=None)
        async def watched_mode(request: Request, p: Principal = Depends(watcher)) -> Response:
            """Built-in watcher, your own detector, or off: it changes what Athena fetches, for every product."""
            form = await form_of(request, p)
            if not runs_watcher(p):
                raise HTTPException(403, "only someone who sees every product changes how pages are watched"
                                    if permissions.allows(p, WATCH_PERM) else
                                    f"only {permissions.holders_words(WATCH_PERM)} change how pages are watched")
            flow_on = form.get("flow") == "setup" or form.get("next") == "tools"
            try:
                set_watch_mode(athena.db, athena.config.organization_id, form.get("mode", ""), by=p.id)
            except AccountError as e:
                return render(request, p, flow_on=flow_on, status=400, mode_error=str(e))
            if form.get("next", "") == "tools":
                return go("/setup/tools" if route_exists(app, "/setup/tools") else watch_home(flow_on), done="saved")
            words = {"builtin": "Athena fetches and compares each page", "own": "Your own detector sends the changes",
                     "off": "Athena won't fetch any pages"}
            return go(watch_home(flow_on), done=f"Saved. {words.get(watch_mode(athena.db), '')}".strip(), anchor="#how")

        @app.post("/watched-pages/check", include_in_schema=False)
        async def watched_check(request: Request, p: Principal = Depends(watcher)) -> Response:
            """Check all pages now: each page this person manages is fetched at once, and a real change opens its case."""
            form = await form_of(request, p)
            home = watch_home(form.get("flow") == "setup")
            if watch_mode(athena.db) != "builtin":
                return go(home, error="the built-in watcher is off, so Athena doesn't fetch pages")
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
                    changed += 0 if result.deduped or ev.payload.get("url") not in mine else 1
            athena.db.audit(athena.config.organization_id, p.id, "watch.checked_now", pages=len(mine), changed=changed)
            return go(home, done=f"checked {len(mine)} page{'s' if len(mine) != 1 else ''}, {changed} changed",
                      anchor="#pages")

        @app.post("/watched-pages/{page_id}/{verb}", include_in_schema=False, response_model=None)
        async def watched_action(page_id: str, verb: str, request: Request, p: Principal = Depends(watcher)) -> Response:
            form = await form_of(request, p)
            row = page_or_404(p, page_id)
            flow_on = form.get("flow") == "setup" and p.role == "admin"
            home = watch_home(flow_on)
            name = row.label or row.url
            if verb == "remove":
                watches.remove(page_id, by=p.id)
                return go(home, done=f"Stopped watching {name}", anchor="#pages")
            if verb in ("pause", "resume"):
                watches.update(page_id, by=p.id, enabled=verb == "resume")
                return go(home, done=f"{'Resumed' if verb == 'resume' else 'Paused'} {name}", anchor=f"#wp-{page_id}")
            if verb != "edit":
                raise HTTPException(404)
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
                return render(request, p, flow_on=flow_on, status=400, edit_errors={page_id: {**placed(str(e)), "values": form}})
            return go(home, done=f"Saved {fields.get('label') or name}", anchor=f"#wp-{page_id}")

        @app.get("/api/watched-pages", tags=["watch"])
        async def api_watched(p: Principal = Depends(watcher)) -> list[dict[str, Any]]:
            return [page_row(x) for x in watches.all(product_ids=product_ids(p))]

        @app.post("/api/watched-pages", tags=["watch"], status_code=201)
        async def api_add_watch(payload: dict[str, Any], p: Principal = Depends(watcher)) -> dict[str, Any]:
            """{url, label?, product_id?, every_minutes?, css? | region_regex?, ignore_regex?, min_changed_chars?, render_js?}"""
            if set(payload) - set(EDITABLE):
                raise HTTPException(422, f"unknown field: {', '.join(sorted(set(payload) - set(EDITABLE)))}")
            try:
                page_product(p, payload.get("product_id"))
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
            try:
                if "product_id" in payload:
                    page_product(p, payload["product_id"])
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
    """As /api/n8n-tools: "Manages connections, services and Health" (Leads and Admins by default)."""
    return permissions.allows(p, SERVICE_PERM)


def _tool_name(title: str) -> str:
    """A tool name from a workflow's name: lowercase letters, digits and _, starting with a letter."""
    import re

    name = re.sub(r"[^a-z0-9]+", "_", title.lower()).strip("_")
    name = name if name[:1].isalpha() else f"wf_{name}"
    return name[:40] or "workflow"
