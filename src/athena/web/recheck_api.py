"""Check again and Dismiss on the Approvals page (recheck.py): for one row, a selection, or everything a filter shows.

Both are for people who may already reject drafts. A draft outside the person's scope is counted as "not found",
exactly like a draft that doesn't exist, and is never touched. Dismissing a whole filter needs the count the person
was shown (`expect`): when the list changed in between, nothing is dismissed and they are asked to look again.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select

from .. import permissions
from ..db import Case, Draft
from ..dispatch import WITHDRAWN
from ..identity import Principal, read_only, read_only_words
from ..recheck import RecheckError, Result
from ..scope import scope_for

if TYPE_CHECKING:
    from ..runtime import Athena

MOST = 500  # drafts in one request, the most the Approvals page lists


def words(result: Result, *, dismissed: bool = False) -> str:
    """The outcome in one or two plain sentences."""
    if dismissed:
        parts = [f"Dismissed {result.withdrawn} draft{'s' if result.withdrawn != 1 else ''}."]
    else:
        parts = [f"Checked {result.checked}: withdrew {result.withdrawn}, kept {result.kept}."]
        if result.unread:
            parts.append(f"{result.unread} kept because the helpdesk couldn't be read.")
        if result.no_case:
            parts.append(f"{result.no_case} kept because they belong to no case.")
    if result.not_waiting or result.changed:
        parts.append(f"{result.not_waiting + result.changed} had already been decided or changed, and were left as they are.")
    if result.not_found:
        parts.append(f"{result.not_found} not found.")
    rd = result.redraft
    if rd is not None:
        parts.append(f"New drafts started on {rd['started']} case{'s' if rd['started'] != 1 else ''}.")
        if rd["already_running"]:
            parts.append(f"{rd['already_running']} already being worked.")
        left = rd["over_budget"] + rd["refused"]
        if left:
            parts.append(f"{left} case{'s' if left != 1 else ''} got no new draft" + (f": {rd['reasons'][0]}." if rd["reasons"] else "."))
    return " ".join(parts)


def recheck_router(athena: Athena, reviewer: Callable[..., Principal]) -> APIRouter:
    router = APIRouter(tags=["approvals"])

    def person(r: Principal) -> Principal:
        return athena.identity.get(r.id) or r

    def may_decide(p: Principal) -> None:
        if read_only(p):
            raise HTTPException(403, read_only_words(p))
        if not athena.policy.is_reviewer(p):
            raise HTTPException(403, "your role reads drafts but doesn't decide on them")

    def chosen(p: Principal, payload: dict[str, Any]) -> list[str]:
        """The drafts asked for: `draft_ids`, or `filter` ({project, kind}) as the Approvals page shows it."""
        ids = payload.get("draft_ids")
        if ids is not None:
            if not isinstance(ids, list) or not all(isinstance(x, str) for x in ids):
                raise HTTPException(422, "draft_ids is a list of draft ids")
            if len(ids) > MOST:
                raise HTTPException(422, f"at most {MOST} drafts at a time")
            return ids
        f = payload.get("filter")
        if not isinstance(f, dict):
            raise HTTPException(422, "send draft_ids, or a filter with project and kind")
        return filtered(p, str(f.get("project") or ""), str(f.get("kind") or ""))

    def filtered(p: Principal, project: str, kind: str) -> list[str]:
        """The same rows GET /api/approvals shows for this project and kind, in this person's scope."""
        product_id = None
        if project:
            from ..access import projects_for

            found = next((x for x in projects_for(athena.db, p, team_scope=athena.access is not None) if project in (x.id, x.slug)), None)
            if found is None:
                raise HTTPException(404, "no such product")
            product_id = found.id
        drafts = athena.dispatcher.pending(limit=MOST, scope=scope_for(p))
        case_ids = {d.case_id for d in drafts if d.case_id}
        with athena.db.session() as s:
            products = {cid: pid for cid, pid in s.execute(select(Case.id, Case.product_id).where(Case.id.in_(case_ids)))} if case_ids else {}
        return [d.id for d in drafts if (not kind or d.kind == kind)
                and (product_id is None or products.get(d.case_id or "") in (None, product_id))]

    @router.post("/api/approvals/check")
    async def api_check(payload: dict[str, Any], r: Principal = Depends(reviewer)) -> dict[str, Any]:
        """Check again: withdraw the drafts that no longer apply, keep the rest. `mode` "redraft" also asks for a fresh
        draft where one was withdrawn and the customer still waits (budgets apply). Nothing is sent or approved."""
        p = person(r)
        may_decide(p)
        mode = payload.get("mode") or "check"
        if mode not in ("check", "redraft"):
            raise HTTPException(422, "mode is check or redraft")
        if mode == "redraft" and permissions.lacks(p, "work_cases"):
            raise HTTPException(403, permissions.only_words("work_cases"))
        ids = chosen(p, payload)
        result = await athena.recheck.check(ids, actor=p.id, via="api", scope=scope_for(p), redraft=mode == "redraft")
        return {**result.as_dict(), "words": words(result)}

    @router.post("/api/approvals/dismiss")
    async def api_dismiss(payload: dict[str, Any], r: Principal = Depends(reviewer)) -> dict[str, Any]:
        """Dismiss a selection or a whole filter with one reason. A filter needs `expect`, the count the person saw."""
        p = person(r)
        may_decide(p)
        ids = chosen(p, payload)
        if payload.get("draft_ids") is None:
            expect = payload.get("expect")
            if isinstance(expect, bool) or not isinstance(expect, int) or expect != len(ids):  # JSON true is not a count
                raise HTTPException(409, f"{len(ids)} drafts match this filter now. Look at the list again before dismissing.")
        try:
            result = athena.recheck.dismiss(ids, actor=p.id, reason=str(payload.get("reason") or ""), via="api")
        except RecheckError as e:
            raise HTTPException(422 if "why" in str(e) else 403, str(e)) from e
        return {**result.as_dict(), "words": words(result, dismissed=True)}

    return router


def withdrawn_on_case(athena: Athena, case_id: str, limit: int = 30) -> list[dict[str, Any]]:
    """The drafts withdrawn or dismissed on a case, newest first: what they were, who or what withdrew them, when, why."""
    with athena.db.session() as s:
        rows = s.scalars(select(Draft).where(Draft.case_id == case_id, Draft.status == "superseded")
                         .order_by(Draft.created_at.desc()).limit(200))
        out = []
        for d in rows:
            record = (d.meta or {}).get(WITHDRAWN)
            if not isinstance(record, dict):
                continue
            out.append({"id": d.id, "kind": d.kind, "revision": d.revision, "subject": d.subject, "body": (d.body or "")[:2000],
                        "action": d.action, "created_at": d.created_at.isoformat(timespec="seconds") + "Z" if d.created_at else None,
                        "withdrawn": record})
            if len(out) >= limit:
                break
        return out
