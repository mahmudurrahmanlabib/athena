"""What someone who works only some products may do while looking after them (Settings → Roles & permissions, "Adds and
edits products"). Everyone who sees every product (Admins, Leads and Viewers by default) is left alone here.

- An inbox: one that is free, or works for a product they work on. Never one that works for another product, and never
  one whose connection is set up for another product (a FreeScout mailbox, a repository or a marketplace listing mapped to
  it). One that can't be added can't be taken off either.
- A new product's name: not one another product has, nor one a connection already sends its tickets to. Tickets and
  mailboxes find their product by name, so a borrowed name would bring another inbox's tickets along.
- A source: a public address, or a GitHub repository one of their products already uses. A repository no product uses yet
  waits until someone who sees every product approves it, because Athena reads it with the company's GitHub access. Not one
  only other products use (its releases would land here instead, or its private docs), and not an MCP server (it reads for
  the whole company, other inboxes included). The tech watch has nowhere to wait, so there only the first kind is saved.

The refusals never name the other product: the person can't see it.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from .db_connectors import ConnectorRecord
from .db_sources import ProductSource, approved
from .freescout_mailboxes import product_for, product_refs
from .issues import _repo_from_url
from .products import slugify
from .scope import scope_for

if TYPE_CHECKING:
    from .db import Product
    from .runtime import Athena

REPO_KINDS = ("github_repo", "internal_kb")  # the sources Athena opens with the company's GitHub access

INBOX_TAKEN = "Works for another product. An Admin or a Lead can move it."
INBOX_NOT_YOURS = "Not one of the inboxes you work."
INBOX_REFUSED = "You can only add an inbox that is free or works for one of your products, so nothing was saved. Ask an Admin or a Lead."
INBOX_SHARED = "Works for another product too, so an Admin or a Lead changes where it goes."
INBOX_KEPT = "You can't take off an inbox that you couldn't add back, so nothing was saved. Ask an Admin or a Lead."
NAME_REFUSED = "That name can't be used for a new product. Pick another one, or ask an Admin or a Lead."
MODEL_REFUSED = "Start from a product you work on."
MCP_REFUSED = "An MCP server reads for every product, so only someone who sees every product adds one as a source."
PAGE_NEEDS_PRODUCT = "Pick the product this page belongs to: one you work on."
PAGE_FOR_ALL = "This page isn't in a product, so only someone who sees every product changes it."
REPO_REFUSED = "That repository can't be added here. Ask an Admin or a Lead."
REPO_WAITS = "Athena reads it once someone who sees every product approves it, in Knowledge → Sources."
REPO_UNUSED = ("None of your products uses that repository yet. Add it as a source first; once someone who sees every product "
               "approves it, you can watch it here.")


def limited(principal: Any) -> bool:
    """Whether this person sees only some products."""
    return not scope_for(principal).everything


def _named(settings: dict[str, Any]) -> list[str]:
    """The products a connection's settings name, as written: a Crisp or email inbox's `product`, FreeScout's
    `mailbox_products`, a GitHub connection's `products`, a marketplace's `listings`."""
    refs: list[Any] = [settings.get("product")]
    for key in ("mailbox_products", "products"):
        value = settings.get(key)
        refs += value.values() if isinstance(value, dict) else value if isinstance(value, list) else []
    listings = settings.get("listings")
    refs += [x.get("product") for x in listings if isinstance(x, dict)] if isinstance(listings, list) else []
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
    """{inbox name: why this person can't add it to a product, or take it off one}. Empty for someone who sees every product."""
    scope = scope_for(principal)
    if scope.everything:
        return {}
    refs, named = product_refs(athena.products.all()), connections_name(athena)
    narrowed = athena.access.narrowed_inboxes(principal.id) if athena.access is not None else set()
    out: dict[str, str] = {}
    for row in rows:
        name, owner = row["name"], row["product_id"]
        targets = [product_for(ref, refs) for ref in named.get(name, [])]
        if owner and owner not in scope.products:
            out[name] = INBOX_TAKEN
        elif any(t is None or t.id not in scope.products for t in targets):
            out[name] = INBOX_SHARED if owner else INBOX_TAKEN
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
    repo = _repo_of(kind, url)
    return REPO_REFUSED if repo and _standing(repo, set(scope.products), repo_products(athena)) == "taken" else None


def source_waits(athena: Athena, principal: Any, *, kind: str, url: str | None = None) -> bool:
    """Whether this source waits for someone who sees every product before Athena reads it: a repository that none of this
    person's products uses yet. An address on GitHub that names no repository waits too."""
    scope = scope_for(principal)
    if scope.everything or kind not in REPO_KINDS or not url:
        return False
    repo = _repo_of(kind, url)
    return repo is None or _standing(repo, set(scope.products), repo_products(athena)) != "yours"


def source_terms(athena: Athena, principal: Any, *, kind: str, url: str | None = None, schedule: str = "nightly",
                 settings: dict[str, Any] | None = None) -> dict[str, Any]:
    """The schedule and settings to add this source with: as asked, or waiting for approval (Knowledge → Sources)."""
    if not source_waits(athena, principal, kind=kind, url=url):
        return {"schedule": schedule, "settings": dict(settings or {})}
    return {"schedule": "manual", "settings": {**(settings or {}), **proposed(principal.id, schedule)}}


def proposed(by: str, schedule: str) -> dict[str, Any]:
    """The settings of a source nobody has approved yet: Athena reads nothing from it (sources.sync)."""
    return {"pending_approval": True, "requested_schedule": schedule, "proposed_by": by}


def _repo_of(kind: str, url: str | None) -> str | None:
    return _repo_from_url(url) if kind in REPO_KINDS and url else None


def _repo_key(repo: str) -> str:
    return repo.strip().strip("/").lower().removesuffix(".git")


@dataclass
class RepoUse:
    reads: set[str | None] = field(default_factory=set)  # products Athena already opens it for (None: one she can't find)
    names: set[str | None] = field(default_factory=set)  # products with any source at that address, a public page included


def repo_products(athena: Athena) -> dict[str, RepoUse]:
    """{owner/name: the products that use this repository}: as a source, in their tech watch, as their docs repository, or in
    a GitHub connection's settings. A source that still waits for approval counts for nobody, and a plain web page on GitHub isn't access to the
    repository, or anyone could give themselves that access by adding one first."""
    products = athena.products.all()
    out: dict[str, RepoUse] = {}
    for p in products:
        for repo in ((p.settings or {}).get("techwatch") or {}).get("repos") or []:
            out.setdefault(_repo_key(str(repo)), RepoUse()).reads.add(p.id)
        if docs := (p.settings or {}).get("docs_repo"):
            out.setdefault(_repo_key(str(docs)), RepoUse()).reads.add(p.id)
    with athena.db.session() as s:
        for src in s.scalars(select(ProductSource).where(ProductSource.url.is_not(None))):
            if approved(src) and (repo := _repo_from_url(src.url or "")):
                use = out.setdefault(_repo_key(repo), RepoUse())
                (use.reads if src.kind in REPO_KINDS else use.names).add(src.product_id)
        connections = [(owner, dict(v or {})) for owner, v in s.execute(select(ConnectorRecord.product_id, ConnectorRecord.settings))]
    refs = product_refs(products)
    for owner, st in [*connections, *((None, dict(c.settings or {})) for c in athena.config.connectors)]:
        mapping = st.get("products")
        for repo, ref in mapping.items() if isinstance(mapping, dict) else ():
            target = product_for(str(ref), refs)
            out.setdefault(_repo_key(str(repo)), RepoUse()).reads.add(target.id if target else None)
        if owner:  # a GitHub connection that belongs to one product: its own repository, and those whose releases it reads
            more = st.get("release_repos")
            for repo in [st.get("repo"), *(more if isinstance(more, list) else [])]:
                if repo:
                    out.setdefault(_repo_key(str(repo)), RepoUse()).reads.add(owner)
    return out


def _standing(repo: str, mine: set[str], used: dict[str, RepoUse]) -> str:
    """A repository for someone who works the products `mine`: "yours", "taken" (only other products use it) or "free"."""
    use = used.get(_repo_key(repo)) or RepoUse()
    if use.reads & mine:
        return "yours"
    return "taken" if (use.reads | use.names) - mine else "free"


def repos_refusal(athena: Athena, principal: Any, repos: Iterable[str]) -> str | None:
    """Why this person can't have the tech watch read these repositories (owner/name) for a product of theirs, or None."""
    scope = scope_for(principal)
    if scope.everything:
        return None
    used = repo_products(athena)
    standings = {_standing(r, set(scope.products), used) for r in repos}
    return REPO_REFUSED if "taken" in standings else REPO_UNUSED if "free" in standings else None
