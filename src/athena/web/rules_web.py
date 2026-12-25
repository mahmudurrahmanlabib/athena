"""The Rules section of a product's page (`features: {card_actions: true}`): what the team taught Athena there (rules.py),
with Switch off, Switch on and Delete for an Admin or the product's Lead. Rules are added from an approval card."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException
from fastapi.responses import RedirectResponse

from .. import rules
from ..config import Reviewer
from ..scope import scope_for

if TYPE_CHECKING:
    from ..runtime import Athena

KIND_LABELS = {rules.WRITING: "How replies are written", rules.LEAVE_ALONE: "Leave tickets alone"}
DONE = {"on": "Rule switched on.", "off": "Rule switched off.", "delete": "Rule deleted."}


def rows(athena: Athena, product_id: str, person: str) -> list[dict[str, Any]] | None:
    """The rules that count on this product, as the page shows them to this person; None while the feature is off."""
    if not athena.config.feature(rules.FLAG):
        return None
    out = []
    for r in rules.list_for(athena, product_id):
        who = athena.identity.get(r.created_by)
        out.append({"id": r.id, "text": r.text, "kind": KIND_LABELS.get(r.kind, r.kind), "by": who.display_name if who is not None else r.created_by,
                    "at": f"{r.created_at:%Y-%m-%d}", "active": r.active, "every": r.product_id is None,
                    "hits": r.hits if r.kind == rules.LEAVE_ALONE else None,
                    "last": f"{r.last_hit_at:%Y-%m-%d}" if r.last_hit_at else "", "mine": rules.may(athena, person, r.product_id)})
    return out


def rules_router(athena: Athena, reviewer: Callable[..., Reviewer], check_csrf: Callable[[Reviewer, str], None]) -> APIRouter:
    router = APIRouter(include_in_schema=False)

    @router.post("/products/{product_id}/rules/{rule_id}/{verb}")
    async def change(product_id: str, rule_id: str, verb: str, token: str = Form(""), r: Reviewer = Depends(reviewer)) -> RedirectResponse:
        """Switch a rule off or on, or delete it."""
        check_csrf(r, token)
        p = athena.products.get(product_id)
        if not athena.config.feature(rules.FLAG) or verb not in DONE or p is None or not scope_for(athena.identity.get(r.id)).allows(p.id):
            raise HTTPException(404)
        rule = next((x for x in rules.list_for(athena, p.id) if x.id == rule_id), None)
        if rule is None:
            raise HTTPException(404, "no such rule")
        if not rules.may(athena, r.id, rule.product_id):
            raise HTTPException(403, "Only an Admin or the product's Lead can change a rule." if rule.product_id
                                else "Only an Admin can change a rule for every product.")
        said = f"notice={quote(DONE[verb])}"
        try:
            if verb == "delete":
                rules.remove(athena, rule_id, r.id)
            else:
                rules.switch(athena, rule_id, verb == "on", r.id)
        except rules.RuleError as e:
            said = f"error={quote(str(e))}"
        return RedirectResponse(f"/products/{p.id}?{said}#rules", status_code=303)

    return router
