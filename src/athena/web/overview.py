"""The console home by role, the On duty overview, and the Health page's actions (design: OnDuty, Health).

Installed from web/app.py with the inbox page's handler:
- GET /            Admins, Leads and Viewers: the overview (templates/home_overview.html). Engineers: their
                   morning at /morning when that page exists, else the inbox. Everyone else: the inbox.
- GET /inbox       the inbox list (app.py keeps it; templates/inbox.html).
- GET /api/overview  the overview as JSON (overview.py), for the chat app's admin home.
- POST /settings/health/run · /settings/health/webhooks · /settings/health/secret-key-copy  (Admins, Leads)
- Settings → Data & retention (web/retention.py).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from .. import health, model_health, permissions
from ..db import now
from ..health_report import run_all
from ..identity import Principal
from ..overview import OVERVIEW_ROLES, overview
from . import retention as retention_web
from .ui import current_project_id, route_exists, shell_projects

if TYPE_CHECKING:
    from ..runtime import Athena

# Health: those who see every product look (Viewers by default; auth.WebAuth.require refuses their actions), those who
# manage connections, services and Health act (permissions.AREAS). A live view of Settings → Roles & permissions.
HEALTH_ROLES = permissions.RolesWith("connections", readers=True)


def install(app: FastAPI, athena: Athena, *, page: Callable[..., HTMLResponse], require: Callable[..., Principal],
            check_csrf: Callable[[Any, str], None], inbox: Callable[..., Awaitable[HTMLResponse]]) -> None:

    def project_for(request: Request, p: Principal) -> str | None:
        wanted = current_project_id(request)
        return wanted if wanted and wanted in {x["id"] for x in shell_projects(request, p)} else None

    @app.get("/", response_class=HTMLResponse)
    async def home(request: Request, r: Principal = Depends(require)) -> Response:
        """Admins, Leads and Viewers get the overview; Engineers their morning (or the inbox)."""
        if r.role in OVERVIEW_ROLES:
            data = overview(athena, r, product_id=project_for(request, r))
            return page(request, "home_overview.html", r, o=data, model_callout=model_health.callout(athena))
        if permissions.allows(r, "work_cases") and route_exists(app, "/morning"):
            return RedirectResponse("/morning", status_code=303)
        return await inbox(request, r)

    @app.get("/api/overview", tags=["overview"])
    async def api_overview(request: Request, project: str = "", r: Principal = Depends(require)) -> dict[str, Any]:
        """Athena is on duty: today's counts, what waits for you, hats worn, system status. Counted from records."""
        if r.role not in OVERVIEW_ROLES:
            raise HTTPException(403, f"the overview is for {permissions.holders_words('see_all')}")
        wanted = project or project_for(request, r)
        if wanted and wanted not in {x["id"] for x in shell_projects(request, r)}:
            raise HTTPException(404, "no such product")
        return overview(athena, r, product_id=wanted or None)

    # ----- Health page actions (the page itself is web/setup_routes.py's, behind features.setup_ui) -------------------

    def operator(request: Request) -> Principal:
        p = require(request)
        if p.role not in HEALTH_ROLES:
            raise HTTPException(403, f"only {permissions.holders_words('see_all')} see Health")
        return p

    async def form_of(request: Request, p: Principal) -> dict[str, str]:
        form = {k: v for k, v in (await request.form()).items() if isinstance(v, str)}
        check_csrf(p, form.pop("token", ""))
        return form

    @app.post("/settings/health/run", include_in_schema=False)
    async def health_run(request: Request, p: Principal = Depends(operator)) -> Response:
        """Run all checks: every connector's test, the webhook check, each companion service. Read-only."""
        await form_of(request, p)
        await run_all(athena, by=p.id)
        return RedirectResponse("/settings/health?done=ran", status_code=303)

    @app.post("/settings/health/webhooks", include_in_schema=False)
    async def health_webhooks(request: Request, p: Principal = Depends(operator)) -> Response:
        await form_of(request, p)
        await health.check_webhooks(athena)
        return RedirectResponse("/settings/health#webhooks", status_code=303)

    @app.post("/settings/health/secret-key-copy", include_in_schema=False)
    async def health_key_copy(request: Request, p: Principal = Depends(operator)) -> Response:
        """An Admin or Lead says they keep a copy of ATHENA_SECRET_KEY outside this server."""
        await form_of(request, p)
        athena.db.kv_set("health", "secret_key_copy", {"by": p.name or p.id, "at": now().isoformat() + "Z"})
        athena.db.audit(athena.config.organization_id, p.id, "secret_key.copy_confirmed")
        return RedirectResponse("/settings/health#secrets", status_code=303)

    retention_web.install(app, athena, page=page, require=require, check_csrf=check_csrf)
