"""POST /api/search: the console's search box, and GET /incidents/{id}, where an incident result opens.

The words travel in the body, never in an address, and are neither logged nor audited: people search for customers'
names and email addresses. That includes failures, because a database error's text repeats the query's values.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from .. import search
from ..db import Incident
from ..identity import Principal
from ..scope import scope_for
from ..tools import incident_snapshot

if TYPE_CHECKING:
    from ..runtime import Athena

log = logging.getLogger("athena.search")


def search_router(athena: Athena, reviewer: Callable[..., Principal], page: Callable[..., HTMLResponse]) -> APIRouter:
    router = APIRouter(tags=["search"])

    def person(r: Principal) -> Principal:
        return athena.identity.get(r.id) or r

    @router.post("/api/search")
    async def global_search(request: Request, r: Principal = Depends(reviewer)) -> JSONResponse:
        """Search what you may open: {"q": "refund priya", "type"?: "case", "offset"?: 5, "limit"?: 5}. Without `type`,
        the first few of each type; `more` says whether a type has further results."""
        try:
            body: Any = await request.json()
        except ValueError:
            raise HTTPException(400, "send a JSON object") from None
        if not isinstance(body, dict) or not isinstance(body.get("q"), str):
            raise HTTPException(400, 'send a JSON object with "q", the words to search for')
        kind, limit, offset = body.get("type"), body.get("limit", search.PAGE), body.get("offset", 0)
        if type(limit) is not int or type(offset) is not int:
            raise HTTPException(400, "limit and offset are whole numbers")
        if kind is not None and not isinstance(kind, str):
            raise HTTPException(400, "type is a word")
        try:
            found = await search.search(athena, person(r), body["q"], type=kind, limit=limit, offset=offset)
        except search.BadSearch as e:
            raise HTTPException(400, str(e)) from None
        except Exception as e:  # only the kind of error: its text and traceback can hold the words
            log.error("search failed: %s", type(e).__name__)
            raise HTTPException(500, "search didn't work just now; try again") from None
        return JSONResponse(found, headers={"Cache-Control": "no-store"})

    @router.get("/incidents/{incident_id}", response_class=HTMLResponse, include_in_schema=False)
    async def incident_page(incident_id: str, request: Request, r: Principal = Depends(reviewer)) -> HTMLResponse:
        """One incident: what's affected and its cases. The same people as find it in search."""
        scope = scope_for(person(r))
        with athena.db.session() as s:
            inc = s.get(Incident, incident_id)
        if inc is None or inc.org_id != athena.config.organization_id or not scope.everything:
            raise HTTPException(404, "no such incident")
        return page(request, "incident.html", r, inc=incident_snapshot(athena, incident_id, scope))

    return router
