"""The first-run wizard (/setup), the Health page (/settings/health) and Test connection (PRD R1).

Installed by web/auth.py when `features: {setup_ui: true}` is on (with `accounts`).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from .. import health
from ..accounts import ROLE_LABELS, AccountError
from ..connector_forms import CUSTOMER_TYPES, TEAM_TYPES, parse
from ..identity import ROLES, Principal
from ..secretbox import SecretBoxError
from ..setup import PROVIDERS, STEPS, announce_token

if TYPE_CHECKING:
    from ..runtime import Athena
    from .auth import WebAuth

HEALTH_ROLES = ("admin", "operator")


def install(app: FastAPI, athena: Athena, auth: WebAuth, *, page: Callable[..., HTMLResponse],
            check_csrf: Callable[[Any, str], None]) -> None:
    setup, accounts = athena.setup, athena.accounts
    assert setup is not None and accounts is not None
    announce_token(athena)

    def admin(request: Request) -> Principal:
        return auth.require_admin(request)

    def operator(request: Request) -> Principal:
        p = auth.require(request)
        if p.role not in HEALTH_ROLES:
            raise HTTPException(403, "only Admins and Operators see Health")
        return p

    def first_run() -> bool:
        return not accounts.admins_with_password()

    def wizard(request: Request, p: Principal | None, step: str | None = None, **ctx: Any) -> HTMLResponse:
        status = ctx.pop("status", 200)
        state = setup.state()
        step = step or request.query_params.get("step") or setup.next_step() or "done"
        common = {"steps": STEPS, "state": state, "step": step, "providers": PROVIDERS, "roles": ROLES, "labels": ROLE_LABELS,
                  "team_types": TEAM_TYPES, "customer_types": CUSTOMER_TYPES, "store_on": athena.connector_store is not None,
                  "model": setup.model_row(), "yaml_model": setup.yaml_sets_model(), "yaml_org": setup.yaml_sets_org(),
                  "config": athena.config, "brain": athena.brain, "products": athena.products.all(),
                  "connectors": athena.connectors.all(), **ctx}
        if p is None:  # before the first Admin: a page without the console's navigation
            return auth.templates.TemplateResponse(request, "setup.html", {"me": None, "csrf": "", "org": "", "first_run": True,
                                                                           "token": request.query_params.get("token", ""), **common},
                                                   status_code=status)
        response = page(request, "setup.html", p, first_run=False, **common)
        response.status_code = status
        return response

    def go(step: str | None = None, error: str | None = None) -> RedirectResponse:
        url = "/setup" + (f"?step={step}" if step else "")
        if error:
            url += ("&" if "?" in url else "?") + f"error={quote(error)}"
        return RedirectResponse(url, status_code=303)

    async def form(request: Request, p: Principal) -> dict[str, str]:
        data = {k: v for k, v in (await request.form()).items() if isinstance(v, str)}
        check_csrf(p, data.pop("token", ""))
        return data

    # ----- the wizard -------------------------------------------------------------------

    @app.get("/setup", response_class=HTMLResponse, include_in_schema=False)
    async def setup_page(request: Request) -> HTMLResponse:
        if first_run():
            return wizard(request, None, step="admin")
        p = admin(request)
        if "admin" not in setup.state():
            setup.mark("admin")  # made with `athena users add`, or copied from athena.yaml
        return wizard(request, p)

    @app.post("/setup/admin", include_in_schema=False)
    async def setup_admin(request: Request) -> Response:
        """The first Admin, with the one-time setup token. Afterwards this route refuses."""
        auth.check_origin(request)
        data = {k: v for k, v in (await request.form()).items() if isinstance(v, str)}
        if not first_run():
            return go(error="there is already an Admin: sign in")
        if not setup.token_ok(data.get("setup_token")):
            return wizard(request, None, step="admin", error="That setup link has expired or was already used. Run "
                          "`athena setup-token` on the server for a new one.", status=403)
        try:
            if data.get("password") != data.get("confirm"):
                raise AccountError("the two passwords don't match")
            problem = accounts.password_problem(data.get("password", ""), email=data.get("email"))
            if problem:
                raise AccountError(problem)
            user, _ = accounts.create(email=data.get("email", ""), name=data.get("name", ""), role="admin", by="setup",
                                      password=data.get("password"), source="setup", must_change=False)
        except AccountError as e:
            return wizard(request, None, step="admin", error=str(e), values=data, status=422)
        setup.burn_token()
        setup.mark("admin")
        token, _ = accounts.start_session(user.id, ip=auth.client_ip(request), user_agent=request.headers.get("user-agent", ""))
        response = go()
        auth.set_cookie(response, request, token)
        return response

    @app.post("/setup/model", include_in_schema=False)
    async def setup_model(request: Request, p: Principal = Depends(admin)) -> Response:
        data = await form(request, p)
        try:
            setup.save_model(provider=data.get("provider", ""), name=data.get("name", ""), base_url=data.get("base_url", ""),
                             api_key=data.get("api_key", ""), by=p.id)
            athena.apply_setup()
        except (ValueError, SecretBoxError) as e:
            return go("model", str(e))
        setup.mark("model")
        return go()

    @app.post("/setup/organization", include_in_schema=False)
    async def setup_org(request: Request, p: Principal = Depends(admin)) -> Response:
        data = await form(request, p)
        try:
            setup.save_org(organization_name=data.get("organization_name", ""), team_name=data.get("team_name", ""), by=p.id)
            athena.apply_setup()
        except ValueError as e:
            return go("organization", str(e))
        setup.mark("organization")
        return go()

    @app.post("/setup/users", include_in_schema=False)
    async def setup_users(request: Request, p: Principal = Depends(admin)) -> Response:
        data = await form(request, p)
        try:
            user, temp = accounts.create(email=data.get("email", ""), name=data.get("name", ""),
                                         role=data.get("role", "support_engineer"), by=p.id, source="setup")
        except AccountError as e:
            return wizard(request, p, step="users", error=str(e), values=data)
        return wizard(request, p, step="users", created={"email": user.email, "name": user.name, "password": temp})

    @app.post("/setup/channel/{which}", include_in_schema=False)
    async def setup_channel(which: str, request: Request, p: Principal = Depends(admin)) -> Response:
        if which not in ("team", "customer"):
            raise HTTPException(404)
        step = f"{which}_channel"
        data = await form(request, p)
        types = TEAM_TYPES if which == "team" else CUSTOMER_TYPES
        kind = data.get("type", "")
        if kind not in types:
            return go(step, "choose a connector type")
        if athena.connector_store is None:
            return go(step, "turn on `features: {connector_store: true}` in athena.yaml to add connectors here")
        name = (data.get("name") or kind).strip().lower()
        try:
            settings = parse(kind, data)
            athena.connector_store.create(type=kind, name=name, settings=settings, by=p.id)
            await athena.reload_connector(name)
        except (ValueError, AccountError, SecretBoxError) as e:
            return wizard(request, p, step=step, error=str(e), values=data, chosen=kind)
        result = await health.test_connector(athena, name) if athena.connectors.get(name) else None
        if result is None or result["ok"] is not False:
            setup.mark(step)
        return wizard(request, p, step=step, tested={"name": name, **(result or {"ok": None, "summary": "saved"})}, chosen=kind)

    @app.post("/setup/product", include_in_schema=False)
    async def setup_product(request: Request, p: Principal = Depends(admin)) -> Response:
        data = await form(request, p)
        name = data.get("name", "").strip()
        if not name:
            return go("product", "give the product a name")
        athena.products.sync([name])
        product = athena.products.resolve(name)
        sources = {k: data[k].strip() for k in ("website", "docs", "app") if data.get(k, "").strip()}
        bad = [v for v in sources.values() if not v.startswith(("https://", "http://"))]
        if bad:
            return go("product", f"{bad[0]} isn't a web address")
        if product is not None and sources:
            from ..db import Product

            with athena.db.session() as s:
                row = s.get(Product, product.id)
                row.settings = {**(row.settings or {}), "sources": {**(row.settings or {}).get("sources", {}), **sources}}
        athena.db.audit(athena.config.organization_id, p.id, "setup.product_added", product=name, sources=sorted(sources))
        setup.mark("product")
        return go()

    @app.post("/setup/skip/{step}", include_in_schema=False)
    async def setup_skip(step: str, request: Request, p: Principal = Depends(admin)) -> Response:
        await form(request, p)
        if step not in dict(STEPS) or step == "admin":
            raise HTTPException(404)
        managed = (step == "model" and setup.yaml_sets_model()) or (step == "organization" and setup.yaml_sets_org())
        setup.mark(step, "done" if managed else "skipped")  # set in athena.yaml: nothing left to do here
        return go()

    @app.get("/api/setup", tags=["setup"])
    async def api_setup(p: Principal = Depends(admin)) -> dict[str, Any]:
        return {"steps": [{"id": s, "label": label, "state": setup.state().get(s)} for s, label in STEPS],
                "complete": setup.complete(), "next": setup.next_step()}

    # ----- Health and Test connection ----------------------------------------------------

    @app.get("/settings/health", response_class=HTMLResponse, include_in_schema=False)
    async def health_page(request: Request, p: Principal = Depends(operator)) -> HTMLResponse:
        return page(request, "settings_health.html", p, health=health.collect(athena))

    @app.post("/settings/health/test/{name}", include_in_schema=False)
    async def health_test(name: str, request: Request, p: Principal = Depends(operator)) -> Response:
        data = await form(request, p)
        try:
            await health.test_connector(athena, name, send=data.get("send") == "1")
        except KeyError:
            raise HTTPException(404, "no such connector") from None
        return RedirectResponse("/settings/health#connectors", status_code=303)

    @app.post("/settings/health/check-all", include_in_schema=False)
    async def health_all(request: Request, p: Principal = Depends(operator)) -> Response:
        await form(request, p)
        for c in athena.connectors.all():
            await health.test_connector(athena, c.name)
        await health.check_webhooks(athena)
        return RedirectResponse("/settings/health", status_code=303)

    @app.get("/api/health/details", tags=["health"])
    async def api_health_details(p: Principal = Depends(operator)) -> dict[str, Any]:
        """The Health page as JSON: doctor's checks, every connector's last poll and last test, model and MCP access."""
        return health.collect(athena)

    @app.post("/api/connectors/{name}/test", tags=["health"])
    async def api_test_connector(name: str, payload: dict[str, Any] | None = None, p: Principal = Depends(operator)) -> dict[str, Any]:
        """Test connection: a read-only call that proves the settings work. `{"send": true}` also posts a test message
        where that's the only way to check (incoming webhooks)."""
        try:
            return await health.test_connector(athena, name, send=bool((payload or {}).get("send")))
        except KeyError:
            raise HTTPException(404, "no such connector") from None

    @app.post("/api/health/webhooks", tags=["health"])
    async def api_check_webhooks(p: Principal = Depends(operator)) -> dict[str, Any]:
        return await health.check_webhooks(athena)
