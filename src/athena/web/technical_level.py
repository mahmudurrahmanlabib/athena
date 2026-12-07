"""A customer's technical level (features.customer_technical_level, technical_level.py): the JSON API and the case
page's buttons. Reading takes a case of the customer's this person may see; changing it also takes `work_cases`
(Admins, Leads and Engineers by default, never a Viewer)."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from fastapi import Depends, FastAPI, Form, HTTPException
from fastapi.responses import RedirectResponse
from sqlalchemy import select

from .. import permissions
from .. import technical_level as tl
from ..config import Reviewer
from ..db import Case, Customer
from ..scope import scope_for

if TYPE_CHECKING:
    from ..runtime import Athena


def may_change(athena: Athena, r: Reviewer) -> bool:
    return permissions.allows(athena.identity.get(r.id) or r, "work_cases")


def case_view(athena: Athena, r: Reviewer, customer_id: str | None) -> dict[str, Any] | None:
    """For the case page: the level, the pending suggestion and whether this person may change them; None when off."""
    if not tl.enabled(athena) or not customer_id:
        return None
    with athena.db.session() as s:
        shown = tl.view(s.get(Customer, customer_id))
    return {**shown, "may_change": may_change(athena, r)}


def install(app: FastAPI, athena: Athena, *, require: Callable[..., Reviewer], check_csrf: Callable[[Any, str], None]) -> None:

    def on() -> None:
        if not tl.enabled(athena):
            raise HTTPException(404, "Customer technical levels are off (features: customer_technical_level)")

    def visible_customer(customer_id: str, r: Reviewer) -> None:
        # The same rule as marking a customer VIP: another team's customer is "unknown", as their cases are.
        with athena.db.session() as s:
            known = s.get(Customer, customer_id) is not None and s.scalars(scope_for(athena.identity.get(r.id)).filter_cases(
                select(Case.id).where(Case.customer_id == customer_id, Case.org_id == athena.config.organization_id)).limit(1)).first()
        if not known:
            raise HTTPException(404, "unknown customer")

    def changing(customer_id: str, r: Reviewer) -> None:
        visible_customer(customer_id, r)
        if not may_change(athena, r):
            raise HTTPException(403, permissions.only_words("work_cases"))

    def run(fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        try:
            return fn()
        except tl.LevelError as e:
            raise HTTPException(e.status, str(e)) from e

    base = "/api/customers/{customer_id}/technical-level"

    @app.get(base, dependencies=[Depends(on)])
    async def get_level(customer_id: str, r: Reviewer = Depends(require)) -> dict[str, Any]:
        visible_customer(customer_id, r)
        with athena.db.session() as s:
            return tl.view(s.get(Customer, customer_id))

    @app.post(base, dependencies=[Depends(on)])
    async def set_level(customer_id: str, payload: dict[str, Any], r: Reviewer = Depends(require)) -> dict[str, Any]:
        """{level: beginner|intermediate|expert} sets it; {level: null} clears it."""
        changing(customer_id, r)
        if "level" not in payload:  # only an explicit null or "" clears it; a body without the key changes nothing
            raise HTTPException(400, "send {level: beginner|intermediate|expert}, or {level: null} to clear it")
        level = None if payload["level"] in (None, "") else payload["level"]
        return run(lambda: tl.set_level(athena, customer_id, level, actor=r.id))

    @app.post(base + "/confirm", dependencies=[Depends(on)])
    async def confirm(customer_id: str, payload: dict[str, Any] | None = None, r: Reviewer = Depends(require)) -> dict[str, Any]:
        """Apply the model's pending suggestion. {level?}: the level the person saw; refused if it changed since."""
        changing(customer_id, r)
        expected = (payload or {}).get("level")  # None: not named. Anything else must be the waiting suggestion's level
        return run(lambda: tl.settle(athena, customer_id, confirm=True, actor=r.id, expected=expected))

    @app.post(base + "/dismiss", dependencies=[Depends(on)])
    async def dismiss(customer_id: str, r: Reviewer = Depends(require)) -> dict[str, Any]:
        changing(customer_id, r)
        return run(lambda: tl.settle(athena, customer_id, confirm=False, actor=r.id))

    @app.post("/ui/cases/{case_id}/technical-level", dependencies=[Depends(on)])
    async def ui_level(case_id: str, token: str = Form(""), do: str = Form(""), level: str = Form(""),
                       r: Reviewer = Depends(require)) -> RedirectResponse:
        """The case page's form: do = set (an empty level clears it) | confirm | dismiss, for the case's customer."""
        check_csrf(r, token)
        with athena.db.session() as s:
            case = s.get(Case, case_id)
        if case is None or case.org_id != athena.config.organization_id or not scope_for(athena.identity.get(r.id)).allows_case(case):
            raise HTTPException(404, f"unknown case {case_id}")
        try:
            if not case.customer_id:
                raise HTTPException(404, "this case has no customer")
            changing(case.customer_id, r)
            if do == "set":
                tl.set_level(athena, case.customer_id, level or None, actor=r.id, case_id=case_id)
                said = f"Technical level set to {level}." if level else "Technical level cleared."
            elif do in ("confirm", "dismiss"):
                tl.settle(athena, case.customer_id, confirm=do == "confirm", actor=r.id, expected=level or None, case_id=case_id)
                said = "Suggestion confirmed." if do == "confirm" else "Suggestion dismissed."
            else:
                raise HTTPException(400, "unknown action")
        except HTTPException as e:
            said = str(e.detail)
        except tl.LevelError as e:
            said = str(e)
        return RedirectResponse(f"/cases/{case_id}?{urlencode({'msg': said})}", status_code=303)
