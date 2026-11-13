"""Who owns a product's work right now: its lead, and whoever covers outside hours.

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


def on_call(athena: Athena, product_id: str | None) -> Principal | None:
    """Who covers this product outside working hours.

    TODO(phase4 F): read the per-product on-call rotation (oncall_schedules) once it exists. Until then the product
    lead covers, so nothing that needs a person is dropped.
    """
    return product_lead(athena, product_id)


def in_working_hours(athena: Athena, principal: Principal | None) -> bool:
    """Whether the person is on shift now.

    TODO(phase1): use their hours from team_members (Hello Athena setup). Until those exist everyone counts as on
    shift, so routing goes to the lead rather than to on-call.
    """
    return principal is not None


def owner_now(athena: Athena, product_id: str | None) -> tuple[Principal | None, bool]:
    """(who should hear about this product's urgent work now, whether that's the on-call person)."""
    lead = product_lead(athena, product_id)
    if in_working_hours(athena, lead):
        return lead, False
    return on_call(athena, product_id), True
