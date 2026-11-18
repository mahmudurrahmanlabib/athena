"""Settings → Data & retention (Admins): keep periods per source, apply them now, and delete one customer's data.

The service is athena/retention.py. Pages post forms with the CSRF token; the JSON API mirrors them for scripts.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from .. import permissions
from ..accounts import AccountError
from ..identity import Principal
from ..retention import CHOICES, SOURCES, Retention, choice_label
from .ui import SettingsLink, add_settings_link

if TYPE_CHECKING:
    from ..runtime import Athena

add_settings_link(SettingsLink("retention", "Data & retention", "/settings/retention", icon="database", order=82,
                               section="system", desc="How long Athena keeps customer data, and deleting it."))


def install(app: FastAPI, athena: Athena, *, page: Callable[..., HTMLResponse], require: Callable[..., Principal],
            check_csrf: Callable[[Any, str], None]) -> None:
    retention = Retention(athena)
    athena.retention = retention  # type: ignore[attr-defined]

    def admin(request: Request) -> Principal:
        p = require(request)  # Admins and Leads manage it; Viewers look (auth.WebAuth.require refuses their writes)
        if not permissions.opens(p, "/settings/retention"):  # who sees every product, or changes Settings
            raise HTTPException(403, f"only {permissions.holders_words('settings')} manage data and retention")
        return p

    async def form_of(request: Request, p: Principal) -> dict[str, str]:
        form = {k: v for k, v in (await request.form()).items() if isinstance(v, str)}
        check_csrf(p, form.pop("token", ""))
        return form

    def back(error: str | None = None, done: str | None = None, q: str = "") -> RedirectResponse:
        params = [f"error={quote(error)}"] if error else []
        params += [f"done={quote(done)}"] if done else []
        params += [f"q={quote(q)}"] if q else []
        return RedirectResponse("/settings/retention" + ("?" + "&".join(params) if params else "") + ("#customer" if q else ""),
                                status_code=303)

    @app.get("/settings/retention", response_class=HTMLResponse, include_in_schema=False)
    async def retention_page(request: Request, q: str = "", p: Principal = Depends(admin)) -> HTMLResponse:
        found = retention.find_customers(q) if q else []
        return page(request, "settings_retention.html", p, tab="retention", sources=SOURCES, periods=retention.periods(),
                    choices=[(c, choice_label(c)) for c in CHOICES], preview=retention.preview(), last=retention.last_run(),
                    q=q, found=found)

    @app.post("/settings/retention/periods", include_in_schema=False)
    async def retention_periods(request: Request, p: Principal = Depends(admin)) -> Response:
        form = await form_of(request, p)
        try:
            retention.set_periods({k: form.get(k, "") for k in SOURCES}, by=p.id)
        except AccountError as e:
            return back(error=str(e))
        return back(done="saved")

    @app.post("/settings/retention/apply", include_in_schema=False)
    async def retention_apply(request: Request, p: Principal = Depends(admin)) -> Response:
        await form_of(request, p)
        got = retention.apply(by=p.id)
        return back(done=f"removed {got['cases']} cases, {got['events']} events, {got['agent_runs']} runs")

    @app.post("/settings/retention/customers/{customer_id}/delete", include_in_schema=False)
    async def retention_delete(customer_id: str, request: Request, p: Principal = Depends(admin)) -> Response:
        form = await form_of(request, p)
        try:
            got = retention.delete_customer(customer_id, by=p.id, confirm=form.get("confirm", ""))
        except AccountError as e:
            return back(error=str(e), q=form.get("q", ""))
        return back(done=f"deleted {got['cases']} cases and {got['messages']} messages")

    # ----- JSON ---------------------------------------------------------------------------------------------------

    @app.get("/api/retention", tags=["retention"])
    async def api_retention(p: Principal = Depends(admin)) -> dict[str, Any]:
        """Keep periods per source (days, null = keep), what they would remove now, and the last run."""
        return {"periods": retention.periods(), "preview": retention.preview(), "last_run": retention.last_run(),
                "choices": list(CHOICES)}

    @app.put("/api/retention", tags=["retention"])
    async def api_set_retention(payload: dict[str, Any], p: Principal = Depends(admin)) -> dict[str, Any]:
        try:
            return {"periods": retention.set_periods(payload.get("periods") or {}, by=p.id)}
        except AccountError as e:
            raise HTTPException(422, str(e)) from None

    @app.get("/api/retention/customers", tags=["retention"])
    async def api_find_customer(q: str, p: Principal = Depends(admin)) -> list[dict[str, Any]]:
        """Customers whose email is exactly q, with what Athena holds about them."""
        return retention.find_customers(q)

    @app.post("/api/retention/customers/{customer_id}/delete", tags=["retention"])
    async def api_delete_customer(customer_id: str, payload: dict[str, Any], p: Principal = Depends(admin)) -> dict[str, Any]:
        """{confirm: <the customer's email>}. Deletes their cases and everything attached. Can't be undone."""
        try:
            return retention.delete_customer(customer_id, by=p.id, confirm=str(payload.get("confirm", "")))
        except AccountError as e:
            raise HTTPException(404 if "no such" in str(e) else 422, str(e)) from None
