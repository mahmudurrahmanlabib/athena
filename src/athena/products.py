"""Products as records. `products:` in athena.yaml seeds them; cases point at them through cases.product_id."""

from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .db import Database, Product


def slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.strip().lower()).strip("-")


class ProductStore:
    def __init__(self, db: Database):
        self.db = db

    def sync(self, names: list[str]) -> None:
        """Add a product for each name in config.products that has none yet. Existing products are left alone."""
        have = {p.slug for p in self.all()}
        for name in names:
            slug = slugify(name)
            if not slug or slug in have:
                continue
            try:
                with self.db.session() as s:
                    s.add(Product(slug=slug, name=name.strip()))
            except IntegrityError:
                pass  # another process seeded it at the same moment
            have.add(slug)

    def all(self) -> list[Product]:
        with self.db.session() as s:
            return list(s.scalars(select(Product).order_by(Product.slug)))

    def get(self, product_id: str | None) -> Product | None:
        if not product_id:
            return None
        with self.db.session() as s:
            return s.get(Product, product_id)

    def resolve(self, value: str | None) -> Product | None:
        """The product a free-text name refers to (triage writes names like "Klasio" or "klasio"), or None."""
        if not value:
            return None
        slug = slugify(value)
        with self.db.session() as s:
            return s.scalars(select(Product).where(Product.slug == slug)).first()

    def find(self, value: str | None) -> Product | None:
        """The product an id, slug or name refers to (knowledge takes any of them), or None."""
        if not value or not str(value).strip():
            return None
        value = str(value).strip()
        with self.db.session() as s:
            found = s.get(Product, value)
            if found is not None:
                return found
            rows = list(s.scalars(select(Product)))
        return product_named(rows, value)


def product_for_repo(db: Database, repo: str) -> Product | None:
    """The product whose github_repo source is `repo` (owner/name), or None."""
    from .db_sources import ProductSource, approved
    from .issues import _repo_from_url

    if not repo:
        return None
    with db.session() as s:
        for src in s.scalars(select(ProductSource).where(ProductSource.kind == "github_repo")):
            if approved(src) and (_repo_from_url(src.url or "") or "").lower() == repo.lower():
                return s.get(Product, src.product_id)
    return None


def product_named(products: list[Product], value: str) -> Product | None:
    """The product among `products` whose id, slug or name is `value` (names match ignoring case), or None."""
    value = value.strip()
    slug, lower = slugify(value), value.lower()
    for match in (lambda p: p.id == value, lambda p: p.slug == value, lambda p: p.slug == slug,
                  lambda p: (p.name or "").strip().lower() == lower):
        found = next((p for p in products if match(p)), None)
        if found is not None:
            return found
    return None


AUTO_SEND_MODES = ("off", "routine", "all")


def auto_send_mode(settings: dict | None) -> str:
    """The most Athena may send on her own for this project (Settings → Projects): off (default), routine (verified,
    cited answers only, no refunds or promises) or all. A person's own choice can only narrow it (profile.py)."""
    mode = (settings or {}).get("auto_send", "off")
    return mode if mode in AUTO_SEND_MODES else "off"
