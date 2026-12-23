"""What someone who works only some products may do while looking after them (Settings → Roles & permissions, "Adds and
edits products"). Everyone who sees every product (Admins, Leads and Viewers by default) is left alone here.

- An inbox: one that is free, or works for a product they work on. Never one that works for another product, and never
  one whose connection is set up for another product (a FreeScout mailbox or a repository mapped to it).
- A new product's name: not one another product has, nor one a connection already sends its tickets to. Tickets and
  mailboxes find their product by name, so a borrowed name would bring another inbox's tickets along.
- A source: a public address or a GitHub folder. Not an MCP server (it reads for the whole company, other inboxes
  included) and not a repository another product already uses (its releases would land here instead, or its private docs).
  The tech watch follows the same rule for the repositories it reads.

The refusals never name the other product: the person can't see it.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from .db_connectors import ConnectorRecord
from .db_sources import ProductSource
from .freescout_mailboxes import product_for, product_refs
from .products import slugify
from .scope import scope_for

if TYPE_CHECKING:
    from .db import Product
    from .runtime import Athena

_GITHUB = re.compile(r"https?://(?:www\.)?github\.com/([^/?#]+)/([^/?#]+)", re.I)

INBOX_TAKEN = "Works for another product. An Admin or a Lead can move it."
INBOX_NOT_YOURS = "Not one of the inboxes you work."
INBOX_REFUSED = "You can only add an inbox that is free or works for one of your products, so nothing was saved. Ask an Admin or a Lead."
INBOX_KEPT = "You can only change the inboxes you work yourself, so nothing was saved. Ask an Admin or a Lead."
NAME_REFUSED = "That name can't be used for a new product. Pick another one, or ask an Admin or a Lead."
MODEL_REFUSED = "Start from a product you work on."
MCP_REFUSED = "An MCP server reads for every product, so only someone who sees every product adds one as a source."
PAGE_NEEDS_PRODUCT = "Pick the product this page belongs to: one you work on."
PAGE_FOR_ALL = "This page isn't in a product, so only someone who sees every product changes it."
REPO_REFUSED = "That repository can't be added here. Ask an Admin or a Lead."


def limited(principal: Any) -> bool:
    """Whether this person sees only some products."""
    return not scope_for(principal).everything


def _named(settings: dict[str, Any]) -> list[str]:
    """The products a connection's settings name, as written: a Crisp or email inbox's `product`, FreeScout's
    `mailbox_products`, a GitHub connection's `products`."""
    refs: list[Any] = [settings.get("product")]
    for key in ("mailbox_products", "products"):
        value = settings.get(key)
        refs += value.values() if isinstance(value, dict) else value if isinstance(value, list) else []
    return [str(r).strip() for r in refs if isinstance(r, str | int) and str(r).strip()]


def connections_name(athena: Athena) -> dict[str, list[str]]:
    """{connection name: the products its settings name}, from the database, athena.yaml and what is running."""
    out: dict[str, list[str]] = {}
    for conn in athena.connectors.all() if getattr(athena, "connectors", None) is not None else []:
        out.setdefault(conn.name, []).extend(_named(dict(conn.settings or {})))
    for cfg in athena.config.connectors:
        out.setdefault(cfg.name or cfg.type, []).extend(_named(dict(cfg.settings or {})))
    with athena.db.session() as s:
        for name, settings in s.execute(select(ConnectorRecord.name, ConnectorRecord.settings)):
            out.setdefault(name, []).extend(_named(dict(settings or {})))
    return out


def inbox_blocks(athena: Athena, principal: Any, rows: Iterable[dict[str, Any]]) -> dict[str, str]:
    """{inbox name: why this person can't add it to a product}. Empty for someone who sees every product."""
    scope = scope_for(principal)
    if scope.everything:
        return {}
    refs, named = product_refs(athena.products.all()), connections_name(athena)
    narrowed = athena.access.narrowed_inboxes(principal.id) if athena.access is not None else set()
    out: dict[str, str] = {}
    for row in rows:
        name, owner = row["name"], row["product_id"]
        targets = [product_for(ref, refs) for ref in named.get(name, [])]
        if (owner and owner not in scope.products) or any(t is None or t.id not in scope.products for t in targets):
            out[name] = INBOX_TAKEN
        elif narrowed and name not in narrowed:
            out[name] = INBOX_NOT_YOURS
    return out


def hidden_words(athena: Athena, principal: Any) -> set[str]:
    """The names (as slugs) of the products this person can't see: an inbox called after one isn't shown by name."""
    scope = scope_for(principal)
    return set() if scope.everything else {w for p in athena.products.all() if p.id not in scope.products
                                           for w in (p.slug, slugify(p.name or "")) if w}


def name_refusal(athena: Athena, principal: Any, name: str) -> str | None:
    """Why this person can't call a new product `name`, or None."""
    scope = scope_for(principal)
    if scope.everything:
        return None
    products = athena.products.all()
    taken = {str(ref).strip().lower() for p in products if p.id not in scope.products for ref in (p.id, p.slug, p.name) if ref}
    refs = product_refs(products)
    for named in connections_name(athena).values():
        for ref in named:
            target = product_for(ref, refs)
            if target is None or target.id not in scope.products:
                taken.add(ref.lower())
    wanted, slug = name.strip().lower(), slugify(name)
    return NAME_REFUSED if wanted in taken or slug in taken or slug in {slugify(t) for t in taken} else None


def model_for(athena: Athena, principal: Any, product_id: str) -> tuple[Product | None, str | None]:
    """The product a new one starts from, or why this person can't start from it."""
    if not product_id:
        return None, None
    scope = scope_for(principal)
    if not scope.everything and product_id not in scope.products:
        return None, MODEL_REFUSED
    return athena.products.get(product_id), None


def source_refusal(athena: Athena, principal: Any, *, kind: str, url: str | None = None, mcp_server: str | None = None) -> str | None:
    """Why this person can't add this source to a product they work on, or None."""
    scope = scope_for(principal)
    if scope.everything:
        return None
    if mcp_server:
        return MCP_REFUSED
    repo = _GITHUB.match(url.strip()) if kind in ("github_repo", "internal_kb") and url else None
    return repos_refusal(athena, principal, [f"{repo[1]}/{repo[2]}"]) if repo else None


def _repo_key(repo: str) -> str:
    return repo.strip().strip("/").removesuffix(".git").lower()


def repo_products(athena: Athena) -> dict[str, set[str | None]]:
    """{owner/name: the products that use this repository}: as a source, in their tech watch, or in a GitHub connection's
    settings (None there for a product Athena can't find)."""
    products = athena.products.all()
    out: dict[str, set[str | None]] = {}
    for p in products:
        for repo in ((p.settings or {}).get("techwatch") or {}).get("repos") or []:
            out.setdefault(_repo_key(str(repo)), set()).add(p.id)
    with athena.db.session() as s:
        for product_id, url in s.execute(select(ProductSource.product_id, ProductSource.url)):
            if found := _GITHUB.match((url or "").strip()):
                out.setdefault(_repo_key(f"{found[1]}/{found[2]}"), set()).add(product_id)
        settings = [dict(v or {}) for v in s.scalars(select(ConnectorRecord.settings))]
    refs = product_refs(products)
    for mapping in (d.get("products") for d in [*settings, *(dict(c.settings or {}) for c in athena.config.connectors)]):
        for repo, ref in mapping.items() if isinstance(mapping, dict) else ():
            target = product_for(str(ref), refs)
            out.setdefault(_repo_key(str(repo)), set()).add(target.id if target else None)
    return out


def repos_refusal(athena: Athena, principal: Any, repos: Iterable[str]) -> str | None:
    """Why this person can't have Athena read these repositories (owner/name) for a product of theirs, or None. She reads
    with the company's GitHub access, so one that only other products use stays with them."""
    scope = scope_for(principal)
    if scope.everything:
        return None
    used = repo_products(athena)
    for owners in (used.get(_repo_key(r)) for r in repos):
        if owners and not owners & set(scope.products):
            return REPO_REFUSED
    return None
