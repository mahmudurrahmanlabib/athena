"""Customer feedback over HTTP: the public rating and opt-out pages, and the reviewer API.

The links in survey and invite emails only show a page. Recording a rating or an opt-out takes a button press (POST),
because mail scanners open every link in a message and would otherwise answer for the customer.
"""

from __future__ import annotations

import html
from collections.abc import Callable
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, Form, HTTPException
from fastapi.responses import HTMLResponse
from sqlalchemy import select

from ..config import Reviewer
from ..db import Draft, now
from ..db_feedback import CsatResponse, ReviewInvite
from ..feedback.voc import voice_of_customer
from ..scope import scope_for

if TYPE_CHECKING:
    from ..runtime import Athena

_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>{title}</title><style>
body{{font:16px/1.5 system-ui,sans-serif;max-width:32rem;margin:3rem auto;padding:0 1rem;color:#1d1d1f;background:#fff}}
button{{font:inherit;padding:.6rem 1.2rem;border-radius:.5rem;border:1px solid #1d1d1f;background:#1d1d1f;color:#fff;cursor:pointer}}
textarea{{width:100%;min-height:6rem;font:inherit;margin:.5rem 0 1rem;box-sizing:border-box}}
.scores button{{background:#fff;color:#1d1d1f;margin-right:.4rem}} .scores button[aria-pressed=true]{{background:#1d1d1f;color:#fff}}
</style></head><body>{body}</body></html>"""


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(_PAGE.format(title=html.escape(title), body=body), status_code=status,
                        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


def feedback_public_router(athena: Athena) -> APIRouter:
    router = APIRouter(prefix="/feedback", include_in_schema=False)

    def survey(token: str) -> CsatResponse:
        if not athena.config.feature("csat_survey"):
            raise HTTPException(404)
        with athena.db.session() as s:
            row = s.scalars(select(CsatResponse).where(CsatResponse.token == token)).first()
        if row is None:
            raise HTTPException(404)
        return row

    @router.get("/csat/{token}/{score}", response_class=HTMLResponse)
    async def rating_page(token: str, score: int) -> HTMLResponse:
        row = survey(token)
        if row.score is not None:
            return _page("Thank you", f"<h1>Thank you</h1><p>We already have your rating ({row.score}/5).</p>"
                                      f"{_comment_form(token, row.score, 'Anything to add?')}")
        if not 1 <= score <= 5:
            raise HTTPException(404)
        buttons = "".join(f'<button name="score" value="{n}" aria-pressed="{str(n == score).lower()}">{n}</button>' for n in range(1, 6))
        return _page("How did we do?", f"<h1>How did we do?</h1><p>1 is poor, 5 is excellent.</p>"
                                       f'<form method="post" action="/feedback/csat/{html.escape(token)}">'
                                       f'<label for="c">A comment (optional)</label><textarea id="c" name="comment"></textarea>'
                                       f'<div class="scores">{buttons}</div></form>')

    @router.post("/csat/{token}", response_class=HTMLResponse)
    async def rate(token: str, score: int = Form(0), comment: str = Form("")) -> HTMLResponse:
        row = survey(token)
        score = row.score or score
        if not 1 <= score <= 5:
            raise HTTPException(400, "pick a rating from 1 to 5")
        await athena.feedback.record_answer(token, score, comment[:4000], via="link")
        return _page("Thank you", "<h1>Thank you</h1><p>Your feedback reached the team.</p>")

    @router.get("/opt-out/{token}", response_class=HTMLResponse)
    async def opt_out_page(token: str) -> HTMLResponse:
        invite(token)
        return _page("Review requests", "<h1>Stop review requests?</h1><p>We won't ask you for reviews again.</p>"
                                        f'<form method="post" action="/feedback/opt-out/{html.escape(token)}"><button>Stop review requests</button></form>')

    @router.post("/opt-out/{token}", response_class=HTMLResponse)
    async def opt_out(token: str) -> HTMLResponse:
        invite(token)
        athena.feedback.opt_out(token)
        return _page("Done", "<h1>Done</h1><p>You won't get review requests from us.</p>")

    def invite(token: str) -> ReviewInvite:
        # Opting out keeps working even if review prompts are switched off later.
        with athena.db.session() as s:
            row = s.scalars(select(ReviewInvite).where(ReviewInvite.token == token)).first()
        if row is None:
            raise HTTPException(404)
        return row

    return router


def _comment_form(token: str, score: int, label: str) -> str:
    return (f'<form method="post" action="/feedback/csat/{html.escape(token)}"><input type="hidden" name="score" value="{score}">'
            f'<label for="c">{html.escape(label)}</label><textarea id="c" name="comment"></textarea><button>Send</button></form>')


def feedback_router(athena: Athena, reviewer: Callable[..., Reviewer]) -> APIRouter:
    router = APIRouter(prefix="/api/feedback", tags=["feedback"])

    def product_for(slug: str, r: Reviewer) -> Any:
        product = athena.products.resolve(slug) or athena.products.get(slug)
        if product is None or not scope_for(athena.identity.get(r.id)).allows(product.id):
            raise HTTPException(404, f"unknown product {slug}")
        return product

    @router.get("/csat")
    async def csat_summary(days: int = 30, product: str | None = None, r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        if not athena.config.feature("csat_survey"):
            raise HTTPException(404, "the satisfaction survey is off (features: csat_survey)")
        scope = scope_for(athena.identity.get(r.id))
        target = product_for(product, r) if product else None
        since = now() - timedelta(days=max(1, min(days, 365)))
        with athena.db.session() as s:
            stmt = select(CsatResponse).where(CsatResponse.sent_at >= since)
            if target is not None:
                stmt = stmt.where(CsatResponse.product_id == target.id)
            rows = [x for x in s.scalars(stmt) if scope.allows(x.product_id)]
        answered = [x for x in rows if x.score is not None]
        low = athena.config.feedback.csat.low_score
        return {"window_days": days, "sent": len(rows), "answered": len(answered),
                "response_rate": round(len(answered) / len(rows), 3) if rows else None,
                "average": round(sum(x.score for x in answered) / len(answered), 2) if answered else None,
                "distribution": {str(n): sum(1 for x in answered if x.score == n) for n in range(1, 6)},
                "low": [{"case_id": x.case_id, "score": x.score, "comment": x.comment, "answered_at": x.answered_at.isoformat()}
                        for x in answered if x.score <= low]}

    @router.get("/products/{slug}/voc")
    async def voc(slug: str, fresh: bool = False, r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        if not athena.config.feature("voice_of_customer"):
            raise HTTPException(404, "the voice-of-the-customer report is off (features: voice_of_customer)")
        product = product_for(slug, r)
        stored = None if fresh else athena.db.kv_get("voc_report", product.id)
        return stored or voice_of_customer(athena, product)

    @router.get("/review-invites")
    async def review_invites(status: str | None = None, r: Reviewer = Depends(reviewer)) -> list[dict[str, Any]]:
        if not athena.config.feature("review_prompts"):
            raise HTTPException(404, "review prompts are off (features: review_prompts)")
        scope = scope_for(athena.identity.get(r.id))
        with athena.db.session() as s:
            stmt = select(ReviewInvite).order_by(ReviewInvite.created_at.desc()).limit(200)
            if status:
                stmt = stmt.where(ReviewInvite.status == status)
            rows = [x for x in s.scalars(stmt) if scope.allows(x.product_id)]
            drafts = {d.id: d.status for d in s.scalars(select(Draft).where(Draft.id.in_([x.draft_id for x in rows if x.draft_id])))}
        return [{"case_id": x.case_id, "status": x.status, "reason": x.reason, "draft_id": x.draft_id,
                 "draft_status": drafts.get(x.draft_id or ""), "created_at": x.created_at.isoformat(),
                 "sent_at": x.sent_at.isoformat() if x.sent_at else None} for x in rows]

    return router
