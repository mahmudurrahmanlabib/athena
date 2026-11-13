"""Reviewer API for VIP and risk flags: list, raise, clear, and mark customers VIP."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select

from ..config import Reviewer
from ..db import Case
from ..db_flags import CaseFlag
from ..riskflags import FLAG_TYPES, as_dict
from ..scope import scope_for

if TYPE_CHECKING:
    from ..runtime import Athena


def flags_router(athena: Athena, reviewer: Callable[..., Reviewer]) -> APIRouter:
    router = APIRouter(prefix="/api/flags", tags=["flags"])

    def flags_on() -> None:
        if not athena.config.feature("risk_flags"):
            raise HTTPException(404, "VIP and risk flags are off (features: risk_flags)")

    def visible_case(case_id: str, r: Reviewer) -> Case:
        with athena.db.session() as s:
            case = s.get(Case, case_id)
        if case is None or case.org_id != athena.config.organization_id or not scope_for(athena.identity.get(r.id)).allows(case.product_id):
            raise HTTPException(404, f"unknown case {case_id}")
        return case

    @router.get("", dependencies=[Depends(flags_on)])
    async def list_flags(type: str | None = None, include_cleared: bool = False, r: Reviewer = Depends(reviewer)) -> list[dict[str, Any]]:
        scope = scope_for(athena.identity.get(r.id))
        with athena.db.session() as s:
            stmt = select(CaseFlag, Case.product_id).join(Case, Case.id == CaseFlag.case_id).where(CaseFlag.org_id == athena.config.organization_id)
            if type:
                stmt = stmt.where(CaseFlag.type == type)
            if not include_cleared:
                stmt = stmt.where(CaseFlag.cleared_at.is_(None))
            rows = s.execute(stmt.order_by(CaseFlag.created_at.desc()).limit(500)).all()
        return [as_dict(f) for f, product_id in rows if scope.allows(product_id)]

    @router.post("/cases/{case_id}", dependencies=[Depends(flags_on)])
    async def raise_flag(case_id: str, payload: dict[str, Any], r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        """A person flags a case: {type, reason, evidence?: [...]}."""
        visible_case(case_id, r)
        if payload.get("type") not in FLAG_TYPES:
            raise HTTPException(400, f"type must be one of {', '.join(FLAG_TYPES)}")
        reason = str(payload.get("reason") or "").strip()
        if not reason:
            raise HTTPException(400, "say why")
        flag, created = await athena.riskflags.raise_flag(case_id, payload["type"], reason=reason,
                                                          evidence=payload.get("evidence") or [f"raised by {r.id}: {reason}"],
                                                          source="person", actor=r.id)
        return {**as_dict(flag), "created": created}

    @router.post("/{flag_id}/clear", dependencies=[Depends(flags_on)])
    async def clear(flag_id: str, payload: dict[str, Any] | None = None, r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        with athena.db.session() as s:
            flag = s.get(CaseFlag, flag_id)
        if flag is None:
            raise HTTPException(404, "unknown flag")
        visible_case(flag.case_id, r)
        return as_dict(athena.riskflags.clear(flag_id, actor=r.id, note=str((payload or {}).get("note") or "")))

    @router.get("/customers/{customer_id}", dependencies=[Depends(flags_on)])
    async def customer(customer_id: str, r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        try:
            badges = athena.riskflags.for_customer(customer_id)
        except ValueError as e:
            raise HTTPException(404, str(e)) from e
        scope = scope_for(athena.identity.get(r.id))
        with athena.db.session() as s:
            products = dict(s.execute(select(Case.id, Case.product_id).where(Case.id.in_([f["case_id"] for f in badges["flags"]]))).all())
        badges["flags"] = [f for f in badges["flags"] if scope.allows(products.get(f["case_id"]))]
        return badges

    @router.post("/customers/{customer_id}/vip", dependencies=[Depends(flags_on)])
    async def set_vip(customer_id: str, payload: dict[str, Any], r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        """{vip: true|false, note?}. A new VIP's open cases are flagged at once."""
        vip = bool(payload.get("vip", True))
        try:
            athena.riskflags.set_vip(customer_id, vip, actor=r.id, note=str(payload.get("note") or ""))
        except ValueError as e:
            raise HTTPException(404, str(e)) from e
        if vip:
            await athena.riskflags.flag_open_cases_vip(customer_id)
        return athena.riskflags.for_customer(customer_id)

    return router
