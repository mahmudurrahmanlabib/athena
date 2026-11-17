"""Settings → Background and /api/background (Admins): what runs Athena's proactive work (PRD R17).

Installed by web/app.py when `features: {background_work: true}` is on (with `accounts`).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ..background import MODE_CHOICES, BackgroundError, form_changes
from ..db import now
from ..identity import Principal

if TYPE_CHECKING:
    from ..runtime import Athena
    from .auth import WebAuth


def install(app: FastAPI, athena: Athena, *, auth: WebAuth, page: Callable[..., HTMLResponse],
            check_csrf: Callable[[Any, str], None]) -> None:
    background = athena.background
    assert background is not None

    @app.get("/settings/background", response_class=HTMLResponse, include_in_schema=False)
    async def background_page(request: Request, p: Principal = Depends(auth.require_admin)) -> HTMLResponse:
        status = background.status()
        days = background.daily_usage()
        peak = max((d["tokens"] for d in days), default=0)
        labels = dict((m[0], m[1]) for m in MODE_CHOICES)
        team_ai = getattr(request.app.state, "team_ai", None)  # the team's AI card (web/setup_routes.py), with setup_ui
        return page(request, "settings_background.html", p, **status, **(team_ai(request) if team_ai else {}),
                    choices=MODE_CHOICES, days=days, peak=peak,
                    mode_label=labels.get(status["settings"]["mode"], status["settings"]["mode"]),
                    bg_settings=background.settings(), month_name=now().strftime("%B %Y"),
                    local_models=[(m, athena.brain.label(m)) for m in athena.brain.choices if m != athena.brain.default_id])

    @app.post("/settings/background", include_in_schema=False)
    async def background_form(request: Request, p: Principal = Depends(auth.require_admin)) -> Response:
        form = {k: v for k, v in (await request.form()).items() if isinstance(v, str)}
        check_csrf(p, form.pop("token", ""))
        try:
            background.update(form_changes(form, full=True), by=p.id)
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
