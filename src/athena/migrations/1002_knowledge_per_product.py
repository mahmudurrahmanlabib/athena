"""Redesign round 8: the knowledge base is per product. knowledge.product_id (a products.id) says which product an entry
belongs to; the older knowledge.product held a product's name or slug as text, set by some paths and not others.

This fills product_id for entries that don't have a real one yet, from (in order) the text in `product` (an id, a slug,
or a name in any case), the product an onboarding entry names (source "onboarding:<slug>"), the product of the source
whose page holds the entry, and the product shared by the cases the entry came from. Entries none of that places stay
without a product: Admins see them under Knowledge → Unassigned and pick a product for each; nothing else shows or
searches them. `product` is left as it was (nothing reads it any more), so an Admin can see what an entry was labelled.
"""

from __future__ import annotations

import json
import re
from typing import Any

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from . import add_column, create_index


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.strip().lower()).strip("-")


def _ids(value: Any) -> list[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return [str(v) for v in value or [] if v]


def upgrade(engine: Engine) -> None:
    add_column(engine, "knowledge", "product_id", "VARCHAR(40)")
    create_index(engine, "ix_knowledge_product_id", "knowledge", "product_id")
    tables = set(inspect(engine).get_table_names())
    with engine.begin() as conn:
        products = [(r[0], r[1] or "", r[2] or "") for r in conn.execute(text("SELECT id, slug, name FROM products"))]
        if not products:
            return
        ids = {pid for pid, _, _ in products}
        by_slug = {slug: pid for pid, slug, _ in products if slug}
        by_name = {name.strip().lower(): pid for pid, _, name in products if name.strip()}

        def named(value: str | None) -> str | None:
            value = (value or "").strip()
            if not value:
                return None
            if value in ids:
                return value
            return by_slug.get(value) or by_slug.get(_slug(value)) or by_name.get(value.lower())

        page_product: dict[str, str] = {}
        if {"source_pages", "product_sources"} <= tables:
            for kid, pid in conn.execute(text("SELECT p.knowledge_id, s.product_id FROM source_pages p "
                                              "JOIN product_sources s ON s.id = p.source_id WHERE p.knowledge_id IS NOT NULL")):
                if pid in ids:
                    page_product[kid] = pid
        rows = list(conn.execute(text("SELECT id, product, product_id, source, case_ids FROM knowledge")))
        case_product: dict[str, str | None] = {}
        wanted = sorted({c for r in rows if r[2] not in ids for c in _ids(r[4])})
        for i in range(0, len(wanted), 500):
            chunk = wanted[i:i + 500]
            marks = ", ".join(f":c{n}" for n in range(len(chunk)))
            for cid, pid in conn.execute(text(f"SELECT id, product_id FROM cases WHERE id IN ({marks})"),
                                         {f"c{n}": c for n, c in enumerate(chunk)}):
                case_product[cid] = pid if pid in ids else None
        for kid, label, current, source, case_ids in rows:
            if current in ids:
                continue
            found = named(label)
            if found is None and (source or "").startswith("onboarding:"):
                found = named(source.split(":", 1)[1])
            if found is None:
                found = page_product.get(kid)
            if found is None:
                from_cases = {p for p in (case_product.get(c) for c in _ids(case_ids)) if p}
                if len(from_cases) == 1:
                    found = from_cases.pop()
            if found is not None or current is not None:  # a product_id naming no product is cleared, not kept
                conn.execute(text("UPDATE knowledge SET product_id = :p WHERE id = :k"), {"p": found, "k": kid})
        if "knowledge_reviews" in tables:  # open review tasks follow their entry's product
            conn.execute(text("UPDATE knowledge_reviews SET product_id = (SELECT k.product_id FROM knowledge k "
                              "WHERE k.id = knowledge_reviews.knowledge_id) WHERE product_id IS NULL"))
