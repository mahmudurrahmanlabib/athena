"""Phase 4, hybrid search: knowledge.embedding (pgvector), embedding_model, embedded_at, and a full-text GIN index.

PostgreSQL only, and only where the pgvector extension is installed. Elsewhere this does nothing, and search stays
full-text. If pgvector is installed later, turning on `hybrid_search` adds the columns then.
"""

from sqlalchemy.engine import Engine

TABLES: tuple[str, ...] = ()


def upgrade(engine: Engine) -> None:
    from ..hybrid import ensure_pgvector

    ensure_pgvector(engine)
