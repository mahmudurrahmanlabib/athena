"""Settings → Background and /api/background (Admins): what runs Athena's proactive work (PRD R17).

Installed by web/app.py when `features: {background_work: true}` is on (with `accounts`).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ..background import BackgroundError
from ..identity import Principal

if TYPE_CHECKING:
    from ..runtime import Athena
    from .auth import WebAuth

NUMBERS = ("monthly_token_budget", "usd_per_million_input", "usd_per_million_output", "monthly_usd_budget")


def install(app: FastAPI, athena: Athena, *, auth: WebAuth, page: Callable[..., HTMLResponse],
            check_csrf: Callable[[Any, str], None]) -> None:
    background = athena.background
    assert background is not None

    @app.get("/settings/background", response_class=HTMLResponse, include_in_schema=False)
    async def background_page(request: Request, p: Principal = Depends(auth.require_admin)) -> HTMLResponse:
        return page(request, "settings_background.html", p, **background.status())

    @app.post("/settings/background", include_in_schema=False)
    async def background_form(request: Request, p: Principal = Depends(auth.require_admin)) -> Response:
        form = {k: v for k, v in (await request.form()).items() if isinstance(v, str)}
        check_csrf(p, form.pop("token", ""))
        changes: dict[str, Any] = {"mode": form.get("mode", "default"), "model_id": form.get("model_id") or None,
                                   "pause_when_over": form.get("pause_when_over") == "on"}
        for key in NUMBERS:
            raw = (form.get(key) or "").strip().replace(",", "")
            changes[key] = (int(raw) if key == "monthly_token_budget" else float(raw)) if raw else None
        try:
            background.update(changes, by=p.id)
        except (BackgroundError, ValueError) as e:
            return RedirectResponse(f"/settings/background?error={quote(str(e))}", status_code=303)
        return RedirectResponse("/settings/background?done=saved", status_code=303)

    @app.get("/api/background", tags=["background"])
    async def api_background(p: Principal = Depends(auth.require_admin)) -> dict[str, Any]:
        """The mode, this month's usage and budget share, and the cases waiting for a person."""
        return background.status()

    @app.put("/api/background", tags=["background"])
    async def api_set_background(payload: dict[str, Any], p: Principal = Depends(auth.require_admin)) -> dict[str, Any]:
        try:
            background.update(payload, by=p.id)
        except BackgroundError as e:
            raise HTTPException(422, str(e)) from None
        return background.status()
