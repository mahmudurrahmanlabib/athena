"""Per-product action levels: a lead raises or lowers the level of a tool or a kind of draft for one product.

The floor is enforced here, not in the UI:
- An action that needs a person by default (level >= policy.human_approval_from) always needs one. Individual customer
  messages (L3) can't be made automatic for a product.
- Privileged and restricted actions (L4, L5) can only be raised. A lead can't turn a refund into a one-reviewer L3, or an
  L5 deletion into anything less. L5 means Athena calls a person (connectors/pager.py); that person approves it
  (policy.restricted_reviewers; unset: 1 with features.pager, 2 without it).
- Two exceptions, only while alone mode is on and nobody is on shift (features.off_hours): a `holding` reply goes out at L2
  once Jev checked it makes no promise and gives no time (holding.py, one per case), and an engineering issue is filed at
  L2 (offhours.py). A level a lead set for the product still wins over both.
- A destructive tool's level is lowered by Admins and Leads only (tool_levels.py), down to its floor.
- Routine internal work below the approval line can move freely between L0 and L5.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from ..db import Case, now
from ..db_automation import ProductActionLevel
from ..dispatch import AFTER_CLOSE_KINDS, CUSTOMER_KINDS
from ..identity import actor_role
from ..policy import Level
from ..tool_levels import LOWER_WORDS, may_lower

if TYPE_CHECKING:
    from ..runtime import Athena
    from ..tooling import Tool

# Draft kinds and the level they're created at by default (dispatch, supervisor, tools).
DRAFT_DEFAULTS = {
    "ack": Level.TEMPLATED, "survey": Level.TEMPLATED, "dev_issue": Level.CUSTOMER, "notice": Level.TEMPLATED,
    "reply": Level.CUSTOMER, "info_request": Level.CUSTOMER, "resolution": Level.CUSTOMER, "followup": Level.CUSTOMER,
    "community_reply": Level.CUSTOMER, "review_invite": Level.CUSTOMER, "no_reply": Level.CUSTOMER,
    "holding": Level.TEMPLATED,
}


class LevelError(ValueError):
    pass


class LevelNotAllowed(LevelError):
    """A level this person may not set (tool_levels.py)."""


class ActionLevels:
    def __init__(self, athena: Athena):
        self.athena = athena
        self.db = athena.db
        self.config = athena.config

    @property
    def enabled(self) -> bool:
        return self.config.feature("product_levels")

    def floor(self, default: int) -> int:
        approval = self.config.policy.human_approval_from
        if default >= Level.PRIVILEGED:
            return default
        if default >= approval:
            return approval
        return Level.READ

    # ----- what the gate asks -------------------------------------------------------

    def for_tool(self, tool: Tool, case_id: str | None) -> int:
        """The level a tool call runs at: the product's override if there is one, never below the floor."""
        return self._effective(tool.name, tool.level, self._product_of(case_id))

    def for_draft(self, kind: str, product_id: str | None, default: int) -> int:
        """The level a new draft is created at. Action drafts carry their tool's level already."""
        if kind == "action":
            return default
        return self._effective(f"draft:{kind}", default, product_id)

    def _effective(self, action: str, default: int, product_id: str | None) -> int:
        if not self.enabled or not product_id:
            return default
        with self.db.session() as s:
            row = s.scalars(select(ProductActionLevel).where(ProductActionLevel.product_id == product_id,
                                                             ProductActionLevel.action == action)).first()
        if row is None:
            return default
        return max(int(row.level), self.floor(default))  # a floor raised since the override was saved still holds

    def _product_of(self, case_id: str | None) -> str | None:
        if not case_id:
            return None
        with self.db.session() as s:
            case = s.get(Case, case_id)
            return case.product_id if case else None

    # ----- what a lead edits --------------------------------------------------------

    def catalog(self) -> dict[str, int]:
        """Every action a product can override, with its default level."""
        # A person's own setup changes from chat (chatsetup.py) aren't about a product's cases, so a level can't apply.
        actions = {name: int(t.level) for name, t in self.athena.toolbox.tools.items() if t.source != "setup"}
        actions.update({f"draft:{k}": int(v) for k, v in DRAFT_DEFAULTS.items()})
        return dict(sorted(actions.items()))

    def table(self, product_id: str) -> list[dict[str, Any]]:
        with self.db.session() as s:
            overrides = {r.action: r for r in s.scalars(select(ProductActionLevel).where(ProductActionLevel.product_id == product_id))}
        rows = []
        for action, default in self.catalog().items():
            o = overrides.get(action)
            rows.append({"action": action, "default": default, "floor": self.floor(default),
                         "override": o.level if o else None, "effective": max(o.level, self.floor(default)) if o else default,
                         "customer_message": action.removeprefix("draft:") in CUSTOMER_KINDS + AFTER_CLOSE_KINDS
                         and action.startswith("draft:"), "note": o.note if o else "",
                         "updated_by": o.updated_by if o else None})
        return rows

    def set(self, product_id: str, action: str, level: int | None, *, actor: str, note: str = "") -> dict[str, Any]:
        """Override (or, with None, reset) one action's level for a product. Refuses anything below the floor."""
        catalog = self.catalog()
        if action not in catalog:
            raise LevelError(f"unknown action '{action}'")
        if level is not None:
            if isinstance(level, bool) or not isinstance(level, int | str) or not str(level).isdigit():
                raise LevelError("a level is a whole number from 0 to 5, or null to reset")
            level = int(level)
            if not Level.READ <= level <= Level.RESTRICTED:
                raise LevelError("a level is 0 to 5")
            floor = self.floor(catalog[action])
            if int(level) < floor:
                raise LevelError(f"{action} can't go below L{floor} (its default is L{catalog[action]}; actions that need a "
                                 f"person by default always do, and L4+ actions can only be raised)")
        tool = self.athena.toolbox.tools.get(action)
        if tool is not None and tool.kind == "delete" and not may_lower(actor_role(self.athena.identity, actor)):
            if (catalog[action] if level is None else level) < self._effective(action, catalog[action], product_id):
                raise LevelNotAllowed(f"{LOWER_WORDS} ({action})")
        with self.db.session() as s:
            row = s.scalars(select(ProductActionLevel).where(ProductActionLevel.product_id == product_id,
                                                             ProductActionLevel.action == action)).first()
            if level is None:
                if row is not None:
                    s.delete(row)
            elif row is None:
                s.add(ProductActionLevel(product_id=product_id, action=action, level=int(level), note=note[:500], updated_by=actor))
            else:
                row.level, row.note, row.updated_by, row.updated_at = int(level), note[:500], actor, now()
        self.db.audit(self.config.organization_id, actor, "level.override" if level is not None else "level.reset",
                      product_id=product_id, override_for=action, level=level, default=catalog[action], note=note[:300])
        return next(r for r in self.table(product_id) if r["action"] == action)
