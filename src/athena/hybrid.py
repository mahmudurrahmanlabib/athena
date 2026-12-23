"""Hybrid knowledge search: full-text plus vector similarity, merged by reciprocal-rank fusion (PRD Phase 4).

On PostgreSQL with pgvector, each knowledge entry gets an `embedding` from a configurable OpenAI-compatible embeddings
endpoint (OpenAI, Ollama, vLLM, LiteLLM, Voyage…) and is re-embedded when it changes. The model's `search_knowledge`
tool then ranks entries by full-text and by vector similarity and merges the two lists with RRF. SQLite installs keep
full-text search only.

Vector hits pass through exactly the same filters as full-text hits (organization, status, product, and never another
customer's entries) before they can be returned.

Behind `features: {hybrid_search: true}`.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
from collections.abc import Collection, Sequence
from typing import TYPE_CHECKING, Any, Protocol

import httpx
from sqlalchemy import or_, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError

from .db import Knowledge, now
from .knowledge import _as_citation, product_clause, product_names

if TYPE_CHECKING:
    from .config import EmbeddingsConfig
    from .runtime import Athena

log = logging.getLogger("athena.hybrid")

RRF_K = 60


def rrf(rankings: Sequence[Sequence[str]], *, k: int = RRF_K) -> list[str]:
    """Reciprocal-rank fusion: score(d) = Σ 1 / (k + rank of d in each list, from 1). Ties keep first-seen order."""
    scores: dict[str, float] = {}
    for ranking in rankings:
        for rank, item in enumerate(dict.fromkeys(ranking), start=1):
            scores[item] = scores.get(item, 0.0) + 1.0 / (k + rank)
    order = {item: i for i, item in enumerate(dict.fromkeys(x for r in rankings for x in r))}
    return sorted(scores, key=lambda item: (-scores[item], order[item]))


# ----- embeddings -----------------------------------------------------------------------

class Embedder(Protocol):
    model: str

    async def embed(self, texts: list[str]) -> list[list[float]]: ...


class EmbeddingsError(RuntimeError):
    """The embeddings endpoint refused. Its answer can repeat the text it was sent, so search logs only the status."""

    def __init__(self, status: int, answer: str):
        super().__init__(f"embeddings endpoint answered HTTP {status}: {answer}")
        self.status = status


class OpenAICompatibleEmbedder:
    """POST {base_url}/embeddings with {model, input}. Works with OpenAI, Ollama's /v1, vLLM, LiteLLM and Voyage."""

    def __init__(self, cfg: EmbeddingsConfig, transport: httpx.AsyncBaseTransport | None = None):
        self.cfg = cfg
        self.model = cfg.model
        self.transport = transport

    async def embed(self, texts: list[str]) -> list[list[float]]:
        headers = {"Content-Type": "application/json"}
        key = os.environ.get(self.cfg.api_key_env) if self.cfg.api_key_env else None
        if key:
            headers["Authorization"] = f"Bearer {key}"
        body: dict[str, Any] = {"model": self.cfg.model, "input": [t[:8000] for t in texts]}
        if self.cfg.dimensions:
            body["dimensions"] = self.cfg.dimensions
        async with httpx.AsyncClient(timeout=self.cfg.timeout_seconds, transport=self.transport) as http:
            r = await http.post(f"{self.cfg.base_url.rstrip('/')}/embeddings", json=body, headers=headers)
        if r.status_code >= 400:
            raise EmbeddingsError(r.status_code, r.text[:200])
        data = sorted(r.json()["data"], key=lambda d: d.get("index", 0))
        return [[float(x) for x in d["embedding"]] for d in data]


# ----- where vectors live --------------------------------------------------------------------

class VectorIndex(Protocol):
    def pending(self, org_id: str, model: str, limit: int) -> list[tuple[str, str]]: ...

    def store(self, entry_id: str, vector: list[float], model: str) -> None: ...

    def nearest(self, org_id: str, vector: list[float], model: str, n: int, among: Collection[str] | None = None) -> list[str]:
        """`among`: only these ids are compared (None: every entry)."""
        ...


def ensure_pgvector(engine: Engine) -> bool:
    """Add knowledge.embedding (pgvector) and its bookkeeping columns. False when pgvector isn't installed."""
    if engine.dialect.name != "postgresql":
        return False
    try:
        with engine.begin() as conn:
            if conn.execute(text("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'")).first() is None:
                return False
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE knowledge ADD COLUMN IF NOT EXISTS embedding vector"))
            conn.execute(text("ALTER TABLE knowledge ADD COLUMN IF NOT EXISTS embedding_model VARCHAR(200)"))
            conn.execute(text("ALTER TABLE knowledge ADD COLUMN IF NOT EXISTS embedded_at TIMESTAMP"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_knowledge_fts ON knowledge "
                              "USING GIN (to_tsvector('english', coalesce(title, '') || ' ' || coalesce(body, '')))"))
        return True
    except DBAPIError as e:  # no permission to create the extension, an old server, …
        log.warning("pgvector unavailable, knowledge search stays full-text: %s", e)
        return False


class PgVectorIndex:
    """Vectors in knowledge.embedding, compared by cosine distance (pgvector's <=>)."""

    def __init__(self, engine: Engine):
        self.engine = engine

    def pending(self, org_id: str, model: str, limit: int) -> list[tuple[str, str]]:
        with self.engine.begin() as conn:
            rows = conn.execute(text(
                "SELECT id, title, body FROM knowledge WHERE org_id = :org AND status IN ('verified', 'proposed') "
                "AND (embedded_at IS NULL OR embedded_at < updated_at OR embedding_model IS DISTINCT FROM :model) "
                "ORDER BY updated_at LIMIT :n"), {"org": org_id, "model": model, "n": limit}).all()
        return [(r[0], f"{r[1]}\n\n{r[2]}") for r in rows]

    def store(self, entry_id: str, vector: list[float], model: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(text("UPDATE knowledge SET embedding = CAST(:v AS vector), embedding_model = :m, embedded_at = :t "
                              "WHERE id = :id"), {"v": _literal(vector), "m": model, "t": now(), "id": entry_id})

    def nearest(self, org_id: str, vector: list[float], model: str, n: int, among: Collection[str] | None = None) -> list[str]:
        with self.engine.begin() as conn:
            rows = conn.execute(text(
                "SELECT id FROM knowledge WHERE org_id = :org AND embedding IS NOT NULL AND embedding_model = :model "
                "AND vector_dims(embedding) = :dims AND (CAST(:among AS text[]) IS NULL OR id = ANY(CAST(:among AS text[]))) "
                "ORDER BY embedding <=> CAST(:v AS vector) LIMIT :n"),
                {"org": org_id, "model": model, "dims": len(vector), "v": _literal(vector), "n": n,
                 "among": None if among is None else list(among)}).all()
        return [r[0] for r in rows]

    def lexical(self, org_id: str, query: str, n: int) -> list[str]:
        """PostgreSQL full-text ranking (the GIN index above), standing in for SQLite's FTS5."""
        with self.engine.begin() as conn:
            rows = conn.execute(text(
                "SELECT id FROM knowledge, websearch_to_tsquery('english', :q) query WHERE org_id = :org "
                "AND to_tsvector('english', coalesce(title, '') || ' ' || coalesce(body, '')) @@ query "
                "ORDER BY ts_rank(to_tsvector('english', coalesce(title, '') || ' ' || coalesce(body, '')), query) DESC LIMIT :n"),
                {"q": query, "org": org_id, "n": n}).all()
        return [r[0] for r in rows]


class MemoryVectorIndex:
    """Vectors in memory, for tests and trying the feature on SQLite. Lost on restart, then re-embedded."""

    def __init__(self, athena: Athena):
        self.db = athena.db
        self.vectors: dict[str, tuple[list[float], str, Any]] = {}  # id -> (vector, model, updated_at it was made from)

    def pending(self, org_id: str, model: str, limit: int) -> list[tuple[str, str]]:
        with self.db.session() as s:
            rows = s.scalars(select(Knowledge).where(Knowledge.org_id == org_id, Knowledge.status.in_(("verified", "proposed")))
                             .order_by(Knowledge.updated_at))
            out = []
            for k in rows:
                have = self.vectors.get(k.id)
                if have is None or have[1] != model or have[2] != k.updated_at:
                    out.append((k.id, f"{k.title}\n\n{k.body}", k.updated_at))
        self._stamps = {kid: stamp for kid, _, stamp in out}
        return [(kid, body) for kid, body, _ in out[:limit]]

    def store(self, entry_id: str, vector: list[float], model: str) -> None:
        self.vectors[entry_id] = (vector, model, getattr(self, "_stamps", {}).get(entry_id))

    def nearest(self, org_id: str, vector: list[float], model: str, n: int, among: Collection[str] | None = None) -> list[str]:
        scored = [(kid, _cosine(vector, v)) for kid, (v, m, _) in self.vectors.items()
                  if m == model and len(v) == len(vector) and (among is None or kid in among)]
        return [kid for kid, _ in sorted(scored, key=lambda x: -x[1])[:n]]


# ----- the search ------------------------------------------------------------------------

class HybridSearch:
    def __init__(self, athena: Athena, *, index: VectorIndex | None = None, embedder: Embedder | None = None):
        self.athena = athena
        self.config = athena.config
        self.org_id = athena.config.organization_id
        self.index = index
        self.embedder = embedder
        self._ready: bool | None = None

    @property
    def enabled(self) -> bool:
        return self.config.feature("hybrid_search") and self.ready()

    def ready(self) -> bool:
        """Set up pgvector the first time the feature is used. SQLite (or no pgvector) means full-text only."""
        if self._ready is None:
            if self.index is None and ensure_pgvector(self.athena.db.engine):
                self.index = PgVectorIndex(self.athena.db.engine)
            if self.embedder is None:
                self.embedder = OpenAICompatibleEmbedder(self.config.embeddings)
            self._ready = self.index is not None
            if not self._ready:
                log.info("hybrid_search is on but there's no vector index (SQLite, or pgvector missing): full-text only")
        return self._ready

    async def tick(self) -> int | None:
        """Embed new and changed entries, a batch per tick."""
        if not self.enabled:
            return None
        assert self.index is not None and self.embedder is not None
        cfg = self.config.embeddings
        done = 0
        for _ in range(cfg.batches_per_tick):
            batch = self.index.pending(self.org_id, self.embedder.model, cfg.batch_size)
            if not batch:
                break
            vectors = await self.embedder.embed([body for _, body in batch])
            for (kid, _), vector in zip(batch, vectors, strict=True):
                self.index.store(kid, vector, self.embedder.model)
            done += len(batch)
        return done

    async def search(self, query: str, *, product_id: str | None = None, products: Collection[str] | None = None,
                     customer_id: str | None = None, include_proposed: bool = False, limit: int = 6) -> list[dict[str, Any]]:
        """Full-text and vector rankings, merged by RRF. Falls back to full-text alone if embedding fails. The same
        products as KnowledgeStore.search: one product's entries, else those of `products` (None: every product)."""
        store = self.athena.knowledge
        where = product_clause(product_id, products)
        lexical = [h["id"] for h in store.search(query, product_id=product_id, products=products, customer_id=customer_id,
                                                 include_proposed=include_proposed, limit=limit * 4)]
        if isinstance(self.index, PgVectorIndex):  # PostgreSQL full-text instead of the ILIKE fallback
            lexical = self._allowed(self.index.lexical(self.org_id, query, limit * 4), where, customer_id, include_proposed) or lexical
        semantic = self._allowed(await self._nearest(query, limit * 4), where, customer_id, include_proposed)
        merged = rrf([lexical, semantic])[:limit]
        with self.athena.db.session() as s:
            rows = {k.id: k for k in s.scalars(select(Knowledge).where(Knowledge.id.in_(merged)))}
            names = product_names(s, list(rows.values()))
        return [{**_as_citation(rows[i], names), "matched_by": _how(i, lexical, semantic)} for i in merged if i in rows]

    async def by_meaning(self, query: str, *, products: Collection[str] | None, limit: int) -> list[str]:
        """The ids of the entries closest in meaning, for global search: full-text also matches what search hides. Only the
        entries of `products` are compared, so the others can't take up the places."""
        def mine() -> set[str]:
            with self.athena.db.session() as s:
                return set(s.scalars(self._entries(product_clause(products=products), None, True)))

        among = await asyncio.to_thread(mine)
        return await self._nearest(query, limit, among) if among else []

    async def _nearest(self, query: str, n: int, among: Collection[str] | None = None) -> list[str]:
        try:
            assert self.index is not None and self.embedder is not None
            [vector] = await self.embedder.embed([query])
            return self.index.nearest(self.org_id, vector, self.embedder.model, n, among)
        except Exception as e:  # the embeddings endpoint is down: still answer, from full-text
            # Never the error's own text: a database error lists the query's values, and people search for names.
            why = f"HTTP {e.status}" if isinstance(e, EmbeddingsError) else type(e).__name__
            log.warning("vector search failed, using full-text only: %s", why)
            return []

    def _allowed(self, ids: list[str], where: Any, customer_id: str | None, include_proposed: bool) -> list[str]:
        """The same filters full-text search applies (`where`: product_clause), in the same order as `ids`. Tenancy and
        products are enforced here."""
        if not ids:
            return []
        with self.athena.db.session() as s:
            ok = set(s.scalars(self._entries(where, customer_id, include_proposed).where(Knowledge.id.in_(ids))))
        return [i for i in ids if i in ok]

    def _entries(self, where: Any, customer_id: str | None, include_proposed: bool) -> Any:
        statuses = ["verified", "proposed"] if include_proposed else ["verified"]
        stmt = select(Knowledge.id).where(Knowledge.org_id == self.org_id, Knowledge.status.in_(statuses), where)
        if customer_id:
            return stmt.where(or_(Knowledge.customer_id.is_(None), Knowledge.customer_id == customer_id))
        return stmt.where(Knowledge.customer_id.is_(None))


def _how(entry_id: str, lexical: list[str], semantic: list[str]) -> str:
    return "both" if entry_id in lexical and entry_id in semantic else ("text" if entry_id in lexical else "meaning")


def _literal(vector: list[float]) -> str:
    return "[" + ",".join(f"{x:.7g}" for x in vector) + "]"


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0
