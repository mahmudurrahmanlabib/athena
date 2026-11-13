"""Phase 2: product sources and pages, onboarding proposals, product fields, and knowledge product_id/visibility."""

from sqlalchemy.engine import Engine

from . import add_column, create_index, create_tables

TABLES = ("product_sources", "source_pages", "product_proposals")


def upgrade(engine: Engine) -> None:
    create_tables(engine, *TABLES)
    for column, ddl in (("description", "TEXT"), ("signature", "TEXT"), ("tone", "TEXT"), ("categories", "JSON"),
                        ("style_profile", "JSON"), ("brief", "TEXT"), ("brief_meta", "JSON"), ("onboarded_at", "TIMESTAMP")):
        add_column(engine, "products", column, ddl)
    add_column(engine, "knowledge", "product_id", "VARCHAR(40)")
    add_column(engine, "knowledge", "visibility", "VARCHAR(16) DEFAULT 'public'")
    add_column(engine, "knowledge", "derived_from", "JSON")
    create_index(engine, "ix_knowledge_product_id", "knowledge", "product_id")
