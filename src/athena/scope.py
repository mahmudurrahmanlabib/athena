"""What a principal may see. Every path that lists or reads cases asks scope_for() first.

Today one organization's people see everything, so a Scope allows all. Per-product and per-team access (PRD R18)
narrows it here, in the queries and checks, rather than in each caller.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .identity import Principal


@dataclass(frozen=True)
class Scope:
    principal: Principal | None

    def allows(self, product_id: str | None) -> bool:
        """Whether this principal may see work on a product (None: work with no product yet)."""
        return True

    def filter_cases(self, query: Any) -> Any:
        """Narrow a SELECT over `cases` to what this principal may see."""
        return query


def scope_for(principal: Principal | None) -> Scope:
    """The scope of a signed-in person, or of an unmapped chat user (None)."""
    return Scope(principal)
