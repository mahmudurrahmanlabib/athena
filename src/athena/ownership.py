"""Who owns a product's work: its lead (and, later, whoever covers outside hours).

Phase 4 sections that route work to a person ask here, so later phases (Phase 1 hours in `team_members`, Phase 3 teams,
Phase 4 on-call rotations) change one place.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .identity import Principal
    from .runtime import Athena

LEAD_ROLES = ("lead", "admin")


def product_lead(athena: Athena, product_id: str | None) -> Principal | None:
    """The product's lead (`feedback.lead` or `lead` in its settings), else the first person with the lead role."""
    product = athena.products.get(product_id) if product_id else None
    settings = (product.settings or {}) if product else {}
    for pid in ((settings.get("feedback") or {}).get("lead"), settings.get("lead")):
        person = athena.identity.get(pid) if pid else None
        if person is not None:
            return person
    people = athena.identity.all()
    return next((p for p in people if p.role == "lead"), None) or next((p for p in people if p.role in LEAD_ROLES), None)

