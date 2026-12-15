"""Watched pages managed from the console (PRD R4): extend the built-in webwatch rather than bundle a change detector.

Behind `features: {watched_pages: true}`. Pages live in `watched_pages`; the webwatch connector named in each row
checks it on its own schedule. A page added here is fetched with the SSRF guard (public addresses only, unless
`diagnostics_allow_private_targets`), because Leads add them, not the operator who writes athena.yaml.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .accounts import AccountError
from .db import Database, Product
from .db_sources import ProductSource
from .db_watch import WatchedPage
from .htmlselect import SelectorError, compile_selector

EDITABLE = ("url", "label", "product_id", "connector", "every_minutes", "css", "region_regex", "ignore_regex",
            "min_changed_chars", "render_js", "enabled")
# Which product sources are worth watching by default, and how often (minutes). Website and docs roots change rarely
# but matter; changelogs, status and pricing pages are the ones support needs to hear about fast.
DEFAULT_WATCH = {"changelog": 60, "status": 15, "pricing": 360, "docs": 360, "website": 720}


def page_row(p: WatchedPage) -> dict[str, Any]:
    def iso(v: Any) -> str | None:
        return v.isoformat() + "Z" if v else None

    return {"id": p.id, "url": p.url, "label": p.label, "product_id": p.product_id, "connector": p.connector,
            "every_minutes": p.every_minutes, "css": p.css, "region_regex": p.region_regex, "ignore_regex": p.ignore_regex,
            "min_changed_chars": p.min_changed_chars, "render_js": p.render_js, "enabled": p.enabled, "source": p.source,
            "created_by": p.created_by, "last_checked_at": iso(p.last_checked_at), "last_changed_at": iso(p.last_changed_at),
            "last_error": p.last_error}


def validate(fields: dict[str, Any]) -> dict[str, Any]:
    """Clean and check the editable fields of a watch. Raises AccountError with a message people can act on."""
    out: dict[str, Any] = {}
    for k, v in fields.items():
        if k not in EDITABLE:
            raise AccountError(f"unknown field {k}")
        out[k] = v.strip() if isinstance(v, str) else v
    if "url" in out:
        u = urlparse(str(out["url"]))
        if u.scheme not in ("http", "https") or not u.hostname:
            raise AccountError("watch an http(s) URL")
    for key in ("every_minutes", "min_changed_chars"):
        if key in out:
            try:
                out[key] = int(out[key])
            except (TypeError, ValueError):
                raise AccountError(f"{key} is a number") from None
    if "every_minutes" in out and not 5 <= out["every_minutes"] <= 7 * 24 * 60:
        raise AccountError("check a page every 5 minutes to every 7 days")
    if "min_changed_chars" in out and not 0 <= out["min_changed_chars"] <= 100000:
        raise AccountError("min_changed_chars is between 0 and 100000")
    for key in ("region_regex", "ignore_regex"):
        if out.get(key):
            try:
                re.compile(out[key])
            except re.error as e:
                raise AccountError(f"{key}: {e}") from None
    if out.get("css"):
        try:
            compile_selector(out["css"])
        except SelectorError as e:
            raise AccountError(f"css: {e}") from None
    for key in ("render_js", "enabled"):
        if key in out:
            out[key] = out[key] in (True, "true", "on", "1", 1)
    return out


class WatchStore:
    def __init__(self, db: Database, org_id: str):
        self.db = db
        self.org_id = org_id

    def all(self, *, connector: str | None = None, product_ids: set[str] | None = None) -> list[WatchedPage]:
        with self.db.session() as s:
            stmt = select(WatchedPage).order_by(WatchedPage.label, WatchedPage.url)
            if connector:
                stmt = stmt.where(WatchedPage.connector == connector)
            rows = list(s.scalars(stmt))
        if product_ids is not None:
            rows = [r for r in rows if r.product_id is None or r.product_id in product_ids]
        return rows

    def get(self, page_id: str) -> WatchedPage | None:
        with self.db.session() as s:
            return s.get(WatchedPage, page_id)

    def add(self, *, by: str, source: str = "manual", **fields: Any) -> WatchedPage:
        clean = validate(fields)
        if not clean.get("url"):
            raise AccountError("give the page's URL")
        try:
            with self.db.session() as s:
                page = WatchedPage(created_by=by, source=source, **clean)
                s.add(page)
        except IntegrityError:
            raise AccountError("that page is already watched") from None
        self.db.audit(self.org_id, by, "watch.added", url=page.url, product_id=page.product_id)
        return page

    def update(self, page_id: str, *, by: str, **fields: Any) -> WatchedPage:
        clean = validate(fields)
        try:
            with self.db.session() as s:
                page = s.get(WatchedPage, page_id)
                if page is None:
                    raise AccountError("no such watched page")
                for k, v in clean.items():
                    setattr(page, k, v)
        except IntegrityError:
            raise AccountError("that page is already watched") from None
        self.db.audit(self.org_id, by, "watch.updated", page_id=page_id, changed=sorted(clean))
        return page

    def remove(self, page_id: str, *, by: str) -> None:
        with self.db.session() as s:
            page = s.get(WatchedPage, page_id)
            if page is None:
                raise AccountError("no such watched page")
            s.delete(page)
        self.db.audit(self.org_id, by, "watch.removed", page_id=page_id)

    def mark(self, page_id: str, **fields: Any) -> None:
        """The connector records each check: last_checked_at, last_changed_at, last_error."""
        with self.db.session() as s:
            page = s.get(WatchedPage, page_id)
            if page is not None:
                for k, v in fields.items():
                    setattr(page, k, v)

    def proposals(self, product_id: str) -> list[dict[str, Any]]:
        """The pages worth watching for a product that aren't watched yet: its changelog, status, pricing, docs and
        website addresses from its sources, each with a label and how often to check it."""
        with self.db.session() as s:
            product = s.get(Product, product_id)
        if product is None:
            raise AccountError("no such product")
        have = {p.url for p in self.all()}
        out: list[dict[str, Any]] = []
        for kind, url in product_urls(self.db, product):
            if kind not in DEFAULT_WATCH or url in have:
                continue
            out.append({"kind": kind, "url": url, "label": f"{product.name or product.slug} {kind}",
                        "every_minutes": DEFAULT_WATCH[kind]})
            have.add(url)
        return out

    def add_product_defaults(self, product_id: str, *, by: str, only: set[str] | None = None) -> list[WatchedPage]:
        """Watch a product's changelog, status, pricing, docs and website pages, from its sources (`only`: just these
        of the proposed URLs)."""
        return [self.add(by=by, source="product", url=x["url"], label=x["label"], product_id=product_id,
                         every_minutes=x["every_minutes"])
                for x in self.proposals(product_id) if only is None or x["url"] in only]


def product_urls(db: Database, product: Product) -> list[tuple[str, str]]:
    """(kind, url) for a product: its Phase 2 sources (product_sources), then the URLs in products.settings
    (`sources: [{kind, url}]`, or `website`, `docs`, `app`, `status`, `changelog`, `pricing` keys)."""
    out: list[tuple[str, str]] = []
    with db.session() as s:
        for kind, url in s.execute(select(ProductSource.kind, ProductSource.url)
                                   .where(ProductSource.product_id == product.id, ProductSource.url.is_not(None))):
            out.append((str(kind), str(url)))
    settings = product.settings or {}
    for src in settings.get("sources") or []:
        if isinstance(src, dict) and src.get("url"):
            out.append((str(src.get("kind") or "website"), str(src["url"])))
    for kind in ("website", "docs", "app", "status", "changelog", "pricing"):
        for key in (kind, f"{kind}_url"):
            if isinstance(settings.get(key), str) and settings[key].startswith(("http://", "https://")):
                out.append((kind, settings[key]))
    seen: set[tuple[str, str]] = set()
    return [x for x in out if not (x in seen or seen.add(x))]
