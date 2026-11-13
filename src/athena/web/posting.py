"""The "to post" queue (PRD R4): approved marketplace answers a person pastes by hand, then marks posted."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..config import Reviewer
from ..connectors.marketplace import PostQueue
from ..db import Case
from ..scope import scope_for

if TYPE_CHECKING:
    from ..runtime import Athena

FEATURE = "marketplace"


def register(app: FastAPI, athena: Athena, *, reviewer: Callable[..., Reviewer], page: Callable[..., HTMLResponse],
             check_csrf: Callable[[Reviewer, str], None]) -> None:
    queue = PostQueue(athena.db, athena.config.organization_id)

    def enabled() -> None:
        if not athena.config.feature(FEATURE):
            raise HTTPException(404, "the to-post queue is off (features: {marketplace: true})")

    def rows(r: Reviewer) -> list[dict[str, Any]]:
        scope = scope_for(athena.identity.get(r.id))
        out = []
        with athena.db.session() as s:
            for item in queue.queued():
                case = s.get(Case, item.case_id) if item.case_id else None
                if case is not None and not scope.allows(case.product_id):
                    continue
                out.append({"id": item.id, "draft_id": item.draft_id, "case_id": item.case_id, "case_title": case.title if case else "",
                            "site": item.site, "where": item.where, "body": item.body,
                            "queued_at": item.created_at.isoformat(timespec="minutes")})
        return out

    def posted(item_id: str, r: Reviewer) -> dict[str, Any]:
        if not any(x["id"] == item_id for x in rows(r)):
            raise HTTPException(404, "nothing queued with that id")
        item = queue.mark_posted(item_id, by=r.id)
        return {"id": item.id, "status": item.status, "posted_by": item.posted_by}

    @app.get("/api/to-post", dependencies=[Depends(enabled)])
    async def api_to_post(r: Reviewer = Depends(reviewer)) -> list[dict[str, Any]]:
        return rows(r)

    @app.post("/api/to-post/{item_id}/posted", dependencies=[Depends(enabled)])
    async def api_posted(item_id: str, r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        return posted(item_id, r)

    @app.get("/to-post", response_class=HTMLResponse, dependencies=[Depends(enabled)])
    async def to_post_page(request: Request, r: Reviewer = Depends(reviewer)) -> HTMLResponse:
        return page(request, "to_post.html", r, items=rows(r))

    @app.post("/ui/to-post/{item_id}/posted", dependencies=[Depends(enabled)])
    async def ui_posted(item_id: str, token: str = Form(""), r: Reviewer = Depends(reviewer)) -> RedirectResponse:
        check_csrf(r, token)
        posted(item_id, r)
        return RedirectResponse("/to-post", status_code=303)
