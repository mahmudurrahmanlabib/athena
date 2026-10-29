"""Shared memory: sourced, versioned, tenant-scoped knowledge with a review gate."""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import or_, select, text

from .db import Database, Knowledge, now

_FTS_TOKEN = re.compile(r"[A-Za-z0-9_]{2,}")


class KnowledgeStore:
    def __init__(self, db: Database, org_id: str):
        self.db = db
        self.org_id = org_id

    def add(
        self,
        title: str,
        body: str,
        *,
        kind: str = "doc",
        source: str = "",
        product: str | None = None,
        version: str | None = None,
        status: str = "proposed",
        customer_id: str | None = None,
        case_ids: list[str] | None = None,
        created_by: str = "athena",
    ) -> Knowledge:
        with self.db.session() as s:
            entry = Knowledge(
                org_id=self.org_id, title=title, body=body, kind=kind, source=source, product=product,
                version=version, status=status, customer_id=customer_id, case_ids=case_ids or [], created_by=created_by,
            )
            s.add(entry)
            s.flush()
            self._index(s, entry)
        return entry

    def set_status(self, entry_id: str, status: str, actor: str) -> Knowledge | None:
        with self.db.session() as s:
            entry = s.get(Knowledge, entry_id)
            if not entry or entry.org_id != self.org_id:
                return None
            entry.status = status
            entry.updated_at = now()
        self.db.audit(self.org_id, actor, f"knowledge.{status}", knowledge_id=entry_id)
        return entry

    def search(
        self,
        query: str,
        *,
        product: str | None = None,
        customer_id: str | None = None,
        include_proposed: bool = False,
        limit: int = 6,
    ) -> list[dict[str, Any]]:
        """Org-wide entries plus, when given, that one customer's entries. Never another customer's."""
        statuses = ["verified", "proposed"] if include_proposed else ["verified"]
        with self.db.session() as s:
            ids = self._fts_ids(s, query, limit * 4) if self.db.is_sqlite else None
            stmt = select(Knowledge).where(Knowledge.org_id == self.org_id, Knowledge.status.in_(statuses))
            if customer_id:
                stmt = stmt.where(or_(Knowledge.customer_id.is_(None), Knowledge.customer_id == customer_id))
            else:
                stmt = stmt.where(Knowledge.customer_id.is_(None))
            if product:
                stmt = stmt.where(or_(Knowledge.product.is_(None), Knowledge.product == product))
            if ids is not None:
                if not ids:
                    return []
                rows = {k.id: k for k in s.scalars(stmt.where(Knowledge.id.in_(ids)))}
                ordered = [rows[i] for i in ids if i in rows]
            else:
                terms = _FTS_TOKEN.findall(query)[:6]
                if terms:
                    stmt = stmt.where(or_(*[Knowledge.body.ilike(f"%{t}%") | Knowledge.title.ilike(f"%{t}%") for t in terms]))
                ordered = list(s.scalars(stmt.order_by(Knowledge.updated_at.desc()).limit(limit)))
            return [_as_citation(k) for k in ordered[:limit]]

    def _fts_ids(self, s: Any, query: str, limit: int) -> list[str]:
        terms = _FTS_TOKEN.findall(query)
        if not terms:
            return []
        match = " OR ".join(f'"{t}"' for t in terms[:12])
        rows = s.execute(
            text("SELECT kid FROM knowledge_fts WHERE knowledge_fts MATCH :q ORDER BY bm25(knowledge_fts) LIMIT :n"),
            {"q": match, "n": limit},
        )
        return [r[0] for r in rows]

    def _index(self, s: Any, entry: Knowledge) -> None:
        if self.db.is_sqlite:
            s.execute(text("DELETE FROM knowledge_fts WHERE kid = :k"), {"k": entry.id})
            s.execute(
                text("INSERT INTO knowledge_fts (kid, title, body) VALUES (:k, :t, :b)"),
                {"k": entry.id, "t": entry.title, "b": entry.body},
            )


def _as_citation(k: Knowledge) -> dict[str, Any]:
    return {
        "id": k.id,
        "title": k.title,
        "kind": k.kind,
        "status": k.status,
        "product": k.product,
        "version": k.version,
        "source": k.source,
        "updated_at": k.updated_at.isoformat(timespec="minutes"),
        "excerpt": k.body[:1500],
    }
