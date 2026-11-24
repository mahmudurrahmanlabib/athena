"""Reviewer API for VIP and risk flags: list, raise, clear, and mark customers VIP."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select

from .. import permissions
from ..config import Reviewer
from ..db import Case, Customer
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
        if case is None or case.org_id != athena.config.organization_id or not scope_for(athena.identity.get(r.id)).allows_case(case):
            raise HTTPException(404, f"unknown case {case_id}")
        return case

    @router.get("", dependencies=[Depends(flags_on)])
    async def list_flags(type: str | None = None, include_cleared: bool = False, r: Reviewer = Depends(reviewer)) -> list[dict[str, Any]]:
        scope = scope_for(athena.identity.get(r.id))
        with athena.db.session() as s:
            stmt = select(CaseFlag).join(Case, Case.id == CaseFlag.case_id).where(CaseFlag.org_id == athena.config.organization_id)
            if type:
                stmt = stmt.where(CaseFlag.type == type)
            if not include_cleared:
                stmt = stmt.where(CaseFlag.cleared_at.is_(None))
            rows = s.scalars(scope.filter_cases(stmt).order_by(CaseFlag.created_at.desc()).limit(500)).all()
        return [as_dict(f) for f in rows]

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

    def visible_flags(badges: dict[str, Any], r: Reviewer) -> dict[str, Any]:
        """Only the flags on cases this person may see: another team's cases stay "not found"."""
        scope = scope_for(athena.identity.get(r.id))
        with athena.db.session() as s:
            visible = set(s.scalars(scope.filter_cases(select(Case.id).where(Case.id.in_([f["case_id"] for f in badges["flags"]])))))
        badges["flags"] = [f for f in badges["flags"] if f["case_id"] in visible]
        return badges

    @router.get("/customers/{customer_id}", dependencies=[Depends(flags_on)])
    async def customer(customer_id: str, r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        try:
            badges = athena.riskflags.for_customer(customer_id)
        except ValueError as e:
            raise HTTPException(404, str(e)) from e
        return visible_flags(badges, r)

    @router.post("/customers/{customer_id}/vip", dependencies=[Depends(flags_on)])
    async def set_vip(customer_id: str, payload: dict[str, Any], r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        """{vip: true|false, note?}. A new VIP's open cases are flagged at once."""
        # Marking someone VIP flags all their open cases, so it takes a case of theirs this person may see (else the
        # customer is "unknown", as another team's case is) and the right to work cases.
        principal = athena.identity.get(r.id)
        with athena.db.session() as s:
            known = s.get(Customer, customer_id) is not None and s.scalars(scope_for(principal).filter_cases(
                select(Case.id).where(Case.customer_id == customer_id, Case.org_id == athena.config.organization_id)).limit(1)).first()
        if not known:
            raise HTTPException(404, "unknown customer")
        if not permissions.allows(principal or r, "work_cases"):
            raise HTTPException(403, permissions.only_words("work_cases"))
        vip = bool(payload.get("vip", True))
        try:
            athena.riskflags.set_vip(customer_id, vip, actor=r.id, note=str(payload.get("note") or ""))
        except ValueError as e:
            raise HTTPException(404, str(e)) from e
        if vip:
            await athena.riskflags.flag_open_cases_vip(customer_id)
        return visible_flags(athena.riskflags.for_customer(customer_id), r)

    return router
