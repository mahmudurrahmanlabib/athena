"""GET /metrics: Prometheus text (features.observability, observability.py). Never open to the public.

Two ways in, both read-only:
- a scraper sends `Authorization: Bearer <observability.metrics_token>`. The token opens this page and nothing else, unlike
  the intake token, which can create cases. With no token set, no bearer token is accepted;
- a signed-in person (HTTP Basic or a session) who sees every product or changes Settings, because the numbers cover the
  whole install. Everyone else has /api/metrics, within their own products.
"""

from __future__ import annotations

import hmac
from typing import TYPE_CHECKING

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse

from .. import observability
from ..adoption import shows_adoption

if TYPE_CHECKING:
    from ..runtime import Athena
    from .auth import WebAuth

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


def metrics_router(athena: Athena, auth: WebAuth) -> APIRouter:
    router = APIRouter()

    def scraper(request: Request) -> bool:
        token = athena.config.observability.metrics_token
        given = request.headers.get("authorization", "")
        return bool(token) and hmac.compare_digest(given.encode(), f"Bearer {token}".encode())

    @router.get("/metrics", include_in_schema=False)
    def prometheus_metrics(request: Request) -> PlainTextResponse:  # not async: the queries run in a worker thread
        if not observability.enabled(athena):
            raise HTTPException(404, "metrics are off (features.observability)")
        if not scraper(request):
            who = auth.identify(request)
            if who is None:
                raise HTTPException(401, "metrics need the metrics token", headers={"WWW-Authenticate": 'Bearer realm="Athena metrics"'})
            if who.must_change or not shows_adoption(who.principal):
                raise HTTPException(403, "your role can't read the whole install's metrics; /api/metrics has your products'")
        return PlainTextResponse(observability.prometheus(athena), media_type=CONTENT_TYPE, headers={"Cache-Control": "no-store"})

    return router
