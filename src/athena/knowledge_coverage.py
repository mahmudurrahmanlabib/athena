"""How much each product has taught Athena: its sources, the pages read from them, and its verified knowledge.

Read-only. The "Teach Athena your products" page (`/products/teach`) and the home's "Make Athena better" checklist use
it to say which products Athena knows nothing about yet, busiest first.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select

from .db import Case, Knowledge, now
from .db_sources import ProductSource, SourcePage

if TYPE_CHECKING:
    from .runtime import Athena
    from .scope import Scope

# Sources that hold no pages: a repo routes issues and a marketplace listing is polled by its connector.
NOT_KNOWLEDGE = ("github_repo", "marketplace")
# none: nothing to read; failed: every source failed; reading: a first read is under way or due; ok: Athena has read it.
STATE_ORDER = {"none": 0, "failed": 1, "reading": 2, "ok": 3}
CASE_DAYS = 30


def coverage(athena: Athena, scope: Scope, *, at: datetime | None = None) -> list[dict[str, Any]]:
    """One row per product the person may see: cases in the last 30 days, sources, pages read, verified entries, and a
    state (none | reading | failed | ok). Products Athena knows nothing about come first, then the busiest."""
    products = [p for p in athena.products.all() if scope.allows(p.id)]
    if not products:
        return []
    ids = [p.id for p in products]
    since = (at or now()) - timedelta(days=CASE_DAYS)
    with athena.db.session() as s:
        cases = dict(s.execute(scope.filter_cases(
            select(Case.product_id, func.count()).where(Case.product_id.in_(ids), Case.created_at >= since).group_by(Case.product_id))).all())
        sources = list(s.scalars(select(ProductSource).where(ProductSource.product_id.in_(ids), ProductSource.kind.not_in(NOT_KNOWLEDGE))
                                 .order_by(ProductSource.created_at)))
        pages = dict(s.execute(select(SourcePage.source_id, func.count()).where(
            SourcePage.source_id.in_([x.id for x in sources]), SourcePage.status == "live").group_by(SourcePage.source_id)).all()) \
            if sources else {}
        verified = dict(s.execute(select(Knowledge.product_id, func.count()).where(
            Knowledge.product_id.in_(ids), Knowledge.status == "verified").group_by(Knowledge.product_id)).all())
    by_product: dict[str, list[ProductSource]] = {}
    for src in sources:
        by_product.setdefault(src.product_id, []).append(src)
    rows = []
    for p in products:
        own = by_product.get(p.id, [])
        failed = [x for x in own if x.status == "failed"]
        synced = [x.last_synced_at for x in own if x.last_synced_at]
        urls: dict[str, list[str]] = {}
        for x in own:
            if x.url:
                urls.setdefault(x.kind, []).append(x.url)
        rows.append({
            "id": p.id, "name": p.name, "cases_30d": int(cases.get(p.id, 0)), "sources": len(own), "sources_failed": len(failed),
            "pages": sum(int(pages.get(x.id, 0)) for x in own), "verified_entries": int(verified.get(p.id, 0)),
            "last_synced_at": max(synced) if synced else None, "state": _state(own),
            "last_error": next((x.last_error for x in failed if x.last_error), ""), "urls": urls,
        })
    rows.sort(key=lambda r: (STATE_ORDER[r["state"]], -r["cases_30d"], r["name"].lower()))
    return rows


def _state(sources: list[ProductSource]) -> str:
    if not sources:
        return "none"
    # Uploaded files are stored as they arrive, and a manual source waits for a person, so neither is due a read.
    if any(x.status == "syncing" or (x.last_synced_at is None and x.status != "failed" and x.schedule != "manual"
                                     and not (x.settings or {}).get("uploads")) for x in sources):
        return "reading"
    if all(x.status == "failed" for x in sources):
        return "failed"
    return "ok"
