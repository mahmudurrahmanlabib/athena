"""Settings → Design kit (/settings/design): a living page of every component, icon and brand tile in the console's UI
kit, so people building or reviewing screens can see the parts. Admins only; listed in the Settings nav under
"For developers" and linked from nowhere else. Installed from web/app.py.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse

from ..identity import Principal
from . import brands
from .ui import AGENT_SETUP_STEPS, ICONS


def install(app: FastAPI, *, page: Callable[..., HTMLResponse], admin: Callable[..., Principal]) -> None:
    @app.get("/settings/design", response_class=HTMLResponse, include_in_schema=False)
    async def design_kit(request: Request, p: Principal = Depends(admin)) -> HTMLResponse:
        by_category: dict[str, list[dict[str, Any]]] = {}
        for slug, b in brands.BRANDS.items():
            by_category.setdefault(b["category"], []).append({"slug": slug, **b})
        steps = [{**s, "done": i == 0, "href": None} for i, s in enumerate(AGENT_SETUP_STEPS)]
        return page(request, "design_kit.html", p, icon_names=sorted(ICONS), brand_groups=by_category, kit_steps=steps)
