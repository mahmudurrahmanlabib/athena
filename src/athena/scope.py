"""What a principal may see. Every path that lists or reads cases asks scope_for() first.

Without per-team access (`features: {team_scope: true}`, PRD R18) one organization's people see everything, so a Scope
allows all. With it, access.py installs a resolver here and a Scope narrows to:
- for an Engineer, the products given to them or their teams, plus cases with no product yet when Settings → Access
  says everyone triages those (Admins, Leads and Viewers: everything);
- never a personal connector's cases unless it is theirs or shared with one of their teams;
- `linked` and `cases` narrow further (only some case ids, or no cases); no role uses them since round 8;
- a case from a helpdesk mailbox (FreeScout, freescout_mailboxes.py) follows its mailbox instead of its product: only the
  mailboxes the person may open (`mailboxes`); one whose mailbox isn't known yet, only its project's people. Never
  "everyone who triages cases with no project".
Scope is enforced in the queries and checks (filter_cases, filter_knowledge, allows_case) and in the approval gate
(level_for), not only hidden in a UI. An id outside scope reads as "not found".
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, false, not_, or_

if TYPE_CHECKING:
    from .identity import Principal


@dataclass(frozen=True)
class Scope:
    principal: Principal | None
    everything: bool = True  # no narrowing at all (Admins, Leads, Viewers, or per-team access off)
    products: frozenset[str] = frozenset()  # products.id
    product_names: frozenset[str] = frozenset()  # their slugs and names (knowledge used them before it kept product ids)
    unassigned: bool = True  # cases with no product yet
    cases: bool = True  # may see cases at all
    linked: frozenset[str] | None = None  # only these case ids (unused by the four roles)
    hidden_connectors: frozenset[str] = frozenset()  # other people's personal connectors
    levels: dict[str, int] = field(default_factory=dict)  # product id -> highest level they may approve there
    inboxes: frozenset[str] | None = None  # connectors they work; None: every inbox of their products
    # Helpdesk mailboxes (freescout_mailboxes.scope_part): the mailbox ids whose cases they see. None: no mailbox rule.
    mailboxes: frozenset[str] | None = None
    mailbox_connectors: frozenset[str] = frozenset()  # connectors whose cases come from mailboxes (FreeScout)

    def allows(self, product_id: str | None) -> bool:
        """Whether this principal may see work on a product (None: work with no product yet)."""
        if self.everything:
            return True
        if not self.cases or self.linked is not None:
            return False  # no cases at all, or linked cases only (allows_case)
        return product_id in self.products if product_id else self.unassigned

    def allows_case(self, case: Any) -> bool:
        """The full check for one case: a Case row, or a case dict (case_snapshot's "case" or a dashboard row)."""
        if case is None:
            return False
        if self.everything:
            return True
        get = case.get if isinstance(case, dict) else lambda k, d=None: getattr(case, k, d)
        connector = get("connector") or get("channel")
        if connector and connector in self.hidden_connectors:
            return False
        if connector and self.inboxes is not None and connector not in self.inboxes:
            return False
        if not self.cases:
            return False
        if self.linked is not None:
            return get("id") in self.linked
        product_id = get("product_id")
        if self.mailboxes is not None and (get("mailbox_id") or connector in self.mailbox_connectors
                                           or get("source") in self.mailbox_connectors):
            mailbox = get("mailbox_id")
            if mailbox:
                return str(mailbox) in self.mailboxes
            return bool(product_id) and product_id in self.products  # mailbox not known yet: its project's people
        return product_id in self.products if product_id else self.unassigned

    def filter_cases(self, query: Any) -> Any:
        """Narrow a SELECT over `cases` to what this principal may see."""
        if self.everything:
            return query
        from .db import Case

        if not self.cases:
            return query.where(false())
        if self.hidden_connectors:
            query = query.where(or_(Case.connector.is_(None), Case.connector.not_in(sorted(self.hidden_connectors))))
        if self.inboxes is not None:
            query = query.where(or_(Case.connector.is_(None), Case.connector.in_(sorted(self.inboxes))))
        if self.linked is not None:
            return query.where(Case.id.in_(sorted(self.linked))) if self.linked else query.where(false())
        allowed = [Case.product_id.in_(sorted(self.products))] if self.products else []
        if self.unassigned:
            allowed.append(Case.product_id.is_(None))
        by_product = or_(*allowed) if allowed else false()
        if self.mailboxes is None:
            return query.where(by_product)
        # The same rule as allows_case: a mailbox case by its mailbox (or, not known yet, its project); others as before.
        names = sorted(self.mailbox_connectors)
        from_mailbox = or_(Case.mailbox_id.is_not(None),
                           *([and_(Case.connector.is_not(None), Case.connector.in_(names)), Case.source.in_(names)] if names else []))
        by_mailbox = or_(Case.mailbox_id.in_(sorted(self.mailboxes)) if self.mailboxes else false(),
                         and_(Case.mailbox_id.is_(None), Case.product_id.in_(sorted(self.products))) if self.products else false())
        return query.where(or_(and_(not_(from_mailbox), by_product), and_(from_mailbox, by_mailbox)))

    def knowledge_products(self) -> frozenset[str] | None:
        """The products whose knowledge this principal reads (products.id; None: every product). Knowledge is per
        product: Engineers and Operators read their products' knowledge too, though they see fewer cases or none."""
        return None if self.everything else self.products

    def filter_knowledge(self, query: Any) -> Any:
        """Narrow a SELECT over `knowledge` to their products' entries. Entries with no product (older ones, until an
        Admin places them) are left out for everyone: only Knowledge → Unassigned lists them, and only to Admins."""
        from .knowledge import product_clause

        return query.where(product_clause(products=self.knowledge_products()))

    def allows_knowledge(self, product_id: str | None) -> bool:
        """Whether they may read an entry of this product (products.id). An entry with no product: nobody but an Admin,
        who checks that separately (Knowledge → Unassigned)."""
        if not product_id:
            return False
        return self.everything or product_id in self.products

    def level_for(self, product_id: str | None) -> int:
        """The highest level this principal may approve on a product: a per-product override, else their own."""
        base = self.principal.max_level if self.principal is not None else 0
        if product_id and product_id in self.levels:
            return self.levels[product_id]
        return base


_resolver: Callable[[Principal | None], Scope] | None = None


def use(resolver: Callable[[Principal | None], Scope] | None) -> None:
    """Install the per-team resolver (access.Access.scope), or None for "everyone sees everything". One Athena per
    process sets it at startup."""
    global _resolver
    _resolver = resolver


def scope_for(principal: Principal | None) -> Scope:
    """The scope of a signed-in person, or of an unmapped chat user (None), who sees nothing once access is per-team."""
    if _resolver is None:
        return Scope(principal)
    return _resolver(principal)
