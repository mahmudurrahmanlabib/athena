"""FreeScout mailboxes on cases, and who sees them (redesign round 6).

The Admin's FreeScout connector used to pull every conversation of every mailbox, and a case with no project was
visible to everyone who triages unassigned cases, so support agents saw conversations from mailboxes they can't open
in FreeScout. Now:

- Intake records each conversation's mailbox on its case (`cases.mailbox_id` and `cases.mailbox`, migrations/1001),
  for new and updated conversations. Cases from before are filled in by the connector's next polls, a few at a time
  (connectors/freescout.py), and a case with no project gets its mailbox's project.
- Who sees a FreeScout case: one rule in scope.Scope (`mailboxes`), built here for access.Access.scope (`scope_part`):
  - Admins: every case (their scope is "everything").
  - someone whose own FreeScout is connected and checked (freescout_people.py): the mailboxes FreeScout lists for
    them. FreeScout is the source of truth for who may open what.
  - anyone else: the mailboxes mapped to projects they're on (`mailbox_products` × their projects and teams).
  - a mailbox mapped to no project and not in someone's own FreeScout list: Admins only, never everyone.
  - a FreeScout case whose mailbox isn't known yet (not filled in yet): its project's people, never everyone.
  Other cases keep their rules. The rule narrows what people see once per-team access is on (`team_scope`).
- What the connector pulls (Settings → Connections → FreeScout, `bring_in` on the connector): the mailboxes an Admin
  ticked; without that list, the mapped mailboxes once any is mapped; with nothing mapped, every mailbox. Mapping a
  mailbox to a project later moves its cases that have no project (or the old one) to it (`retag`).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select

from .db import Case, Database, Product
from .db_inbound import WEBHOOK_REF
from .products import slugify

if TYPE_CHECKING:
    from .identity import Principal
    from .runtime import Athena

TYPES = ("freescout", "freescout_mcp")


def sources(athena: Athena) -> dict[str, dict[str, Any]]:
    """{connector name: plain settings} of every FreeScout connector: running, in athena.yaml or in the connector store
    (read without decrypting anything: this runs on every scope)."""
    from .db_connectors import ConnectorRecord

    out: dict[str, dict[str, Any]] = {}
    for conn in athena.connectors.all() if getattr(athena, "connectors", None) is not None else []:
        if conn.type in TYPES:
            out[conn.name] = dict(conn.settings or {})
    for cfg in athena.config.connectors:
        if cfg.type in TYPES:
            out.setdefault(cfg.name or cfg.type, dict(cfg.settings or {}))
    if getattr(athena, "connector_store", None) is not None:
        with athena.db.session() as s:
            for name, settings in s.execute(select(ConnectorRecord.name, ConnectorRecord.settings)
                                            .where(ConnectorRecord.type.in_(TYPES))):
                out.setdefault(name, dict(settings or {}))
    return out


def product_refs(products: list[Product]) -> dict[str, Product]:
    """How `mailbox_products` may name a project: its id, slug or name (any case)."""
    out: dict[str, Product] = {}
    for p in products:
        for ref in (p.id, p.slug, p.name):
            if ref:
                out.setdefault(str(ref).strip().lower(), p)
    return out


def product_for(ref: Any, refs: dict[str, Product]) -> Product | None:
    text = str(ref or "").strip()
    return (refs.get(text.lower()) or refs.get(slugify(text))) if text else None


def mapped(athena: Athena) -> dict[str, set[str]]:
    """{mailbox id: product ids} from every FreeScout connector's `mailbox_products`."""
    refs = product_refs(athena.products.all())
    out: dict[str, set[str]] = {}
    for settings in sources(athena).values():
        for mailbox, ref in (settings.get("mailbox_products") or {}).items():
            product = product_for(ref, refs)
            if product is not None:
                out.setdefault(str(mailbox), set()).add(product.id)
    return out


def own_mailboxes(athena: Athena, user_id: str) -> frozenset[str] | None:
    """The mailbox ids a person's own FreeScout listed at its last good check, or None when they haven't connected it
    or it isn't connected and checked (freescout_people.py)."""
    from .freescout_people import get

    row = get(athena, user_id)
    if row is None or row.status != "connected" or row.checked_at is None:
        return None
    return frozenset(str(m["id"]) for m in row.mailboxes or [] if isinstance(m, dict) and m.get("id") is not None)


def scope_part(athena: Athena, principal: Principal, product_ids: set[str]) -> tuple[frozenset[str], frozenset[str]]:
    """For access.Access.scope (not Admins): (the mailbox ids whose cases this person sees, the FreeScout connectors)."""
    names = frozenset(sources(athena))
    own = own_mailboxes(athena, principal.id)
    if own is not None:
        return own, names
    return frozenset(m for m, pids in mapped(athena).items() if pids & product_ids), names


# ----- recording mailboxes on cases ---------------------------------------------------------------------------------


def record(db: Database, connector: str, found: dict[str, tuple[str, str]],
           mailbox_products: dict[str, Any] | None = None) -> int:
    """Put each conversation's mailbox on its cases ({thread_ref: (mailbox id, name)}), and its mailbox's project on
    the ones without a project. Returns how many cases changed."""
    if not found:
        return 0
    refs = product_refs(list(db_products(db))) if mailbox_products else {}
    changed = 0
    with db.session() as s:
        for case in s.scalars(select(Case).where(Case.source == connector, Case.thread_ref.in_(sorted(found)))):
            mailbox_id, name = found[case.thread_ref or ""]
            touched = False
            if case.mailbox_id != mailbox_id or (name and case.mailbox != name):
                case.mailbox_id, case.mailbox = mailbox_id, name or case.mailbox or f"Mailbox {mailbox_id}"
                touched = True
            product = product_for((mailbox_products or {}).get(mailbox_id), refs)
            if product is not None and not case.product_id:
                case.product_id, case.product = product.id, case.product or product.name
                touched = True
            changed += touched
    return changed


def db_products(db: Database) -> list[Product]:
    with db.session() as s:
        return list(s.scalars(select(Product)))


def unknown(db: Database, connector: str, *, skip: set[str] | frozenset[str] = frozenset(), limit: int = 20) -> list[str]:
    """Conversation ids (thread_ref) of this connector's cases whose mailbox isn't known yet, newest activity first."""
    with db.session() as s:
        stmt = select(Case.thread_ref).where(Case.source == connector, Case.mailbox_id.is_(None), Case.thread_ref.is_not(None),
                                      ~Case.thread_ref.startswith(WEBHOOK_REF))
        if skip:
            stmt = stmt.where(Case.thread_ref.not_in(sorted(skip)))
        return [r for r in s.scalars(stmt.order_by(Case.last_activity_at.desc()).limit(limit)) if r]


def retag(athena: Athena, connector: str, before: dict[str, Any], after: dict[str, Any], *, by: str) -> int:
    """A mailbox mapped to a project (or to another one): its cases with no project, or with the old one, move to it."""
    refs = product_refs(athena.products.all())
    moved = 0
    for mailbox_id, ref in (after or {}).items():
        product = product_for(ref, refs)
        old = product_for((before or {}).get(mailbox_id), refs)
        if product is None or (old is not None and old.id == product.id):
            continue
        with athena.db.session() as s:
            stmt = select(Case).where(Case.source == connector, Case.mailbox_id == str(mailbox_id))
            for case in s.scalars(stmt):
                if case.product_id is None or (old is not None and case.product_id == old.id):
                    case.product_id, case.product = product.id, product.name
                    moved += 1
    if moved:
        athena.db.audit(athena.config.organization_id, by, "freescout.cases_retagged", connector=connector, cases=moved)
    return moved


def counts(athena: Athena, connector: str) -> tuple[dict[str, int], int]:
    """({mailbox id: cases brought in from it}, cases whose mailbox isn't known yet) for one connector."""
    with athena.db.session() as s:
        rows = s.execute(select(Case.mailbox_id, func.count()).where(Case.source == connector).group_by(Case.mailbox_id)).all()
    per = {str(m): n for m, n in rows if m}
    return per, sum(n for m, n in rows if not m)
