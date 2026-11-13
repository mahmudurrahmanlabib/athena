"""Releases (PRD R13): what each one fixed, Mark deployed (which drafts the follow-ups), and the readiness checklist."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..config import Reviewer
from ..releases import FEATURE
from ..scope import scope_for

if TYPE_CHECKING:
    from ..db_releases import Release, ReleaseChecklistItem
    from ..runtime import Athena


def register(app: FastAPI, athena: Athena, *, reviewer: Callable[..., Reviewer], page: Callable[..., HTMLResponse],
             check_csrf: Callable[[Reviewer, str], None]) -> None:

    def enabled() -> None:
        if not athena.config.feature(FEATURE):
            raise HTTPException(404, "releases are off (features: {release_followups: true})")

    def row(rel: Release, items: list[ReleaseChecklistItem]) -> dict[str, Any]:
        return {"id": rel.id, "repo": rel.repo, "tag": rel.tag, "name": rel.name, "url": rel.url, "status": rel.status,
                "product_id": rel.product_id, "case_id": rel.case_id, "matched": rel.matched,
                "created_at": rel.created_at.isoformat(timespec="minutes"),
                "deployed_at": rel.deployed_at.isoformat(timespec="minutes") if rel.deployed_at else None, "deployed_by": rel.deployed_by,
                "checklist": [{"key": i.key, "label": i.label, "done": i.done, "automatic": i.automatic, "done_by": i.done_by}
                              for i in items]}

    def rows(r: Reviewer) -> list[dict[str, Any]]:
        scope = scope_for(athena.identity.get(r.id))
        return [row(rel, items) for rel, items in athena.releases.recent() if scope.allows(rel.product_id)]

    def visible(release_id: str, r: Reviewer) -> None:
        if not any(x["id"] == release_id for x in rows(r)):
            raise HTTPException(404, "unknown release")

    @app.get("/api/releases", dependencies=[Depends(enabled)])
    async def api_releases(r: Reviewer = Depends(reviewer)) -> list[dict[str, Any]]:
        return rows(r)

    @app.post("/api/releases/{release_id}/deployed", dependencies=[Depends(enabled)])
    async def api_deployed(release_id: str, r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        visible(release_id, r)
        drafts = await athena.releases.mark_deployed(release_id, by=r.id)
        return {"release_id": release_id, "followup_drafts": [d.id for d in drafts]}

    @app.post("/api/releases/{release_id}/checklist/{key}", dependencies=[Depends(enabled)])
    async def api_check(release_id: str, key: str, payload: dict[str, Any], r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        visible(release_id, r)
        try:
            item = athena.releases.set_item(release_id, key, done=bool(payload.get("done", True)), by=r.id)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return {"key": item.key, "done": item.done}

    @app.get("/releases", response_class=HTMLResponse, dependencies=[Depends(enabled)])
    async def releases_page(request: Request, r: Reviewer = Depends(reviewer)) -> HTMLResponse:
        return page(request, "releases.html", r, releases=rows(r))

    @app.post("/ui/releases/{release_id}/{verb}", dependencies=[Depends(enabled)])
    async def ui_release(release_id: str, verb: str, key: str = Form(""), token: str = Form(""),
                         r: Reviewer = Depends(reviewer)) -> RedirectResponse:
        check_csrf(r, token)
        visible(release_id, r)
        try:
            if verb == "deployed":
                await athena.releases.mark_deployed(release_id, by=r.id)
            elif verb in ("check", "uncheck"):
                athena.releases.set_item(release_id, key, done=verb == "check", by=r.id)
            else:
                raise HTTPException(404)
        except ValueError as e:
            return RedirectResponse(f"/releases?error={quote(str(e))}", status_code=303)
        return RedirectResponse("/releases", status_code=303)
