"""Products as records (PRD R5), and cases.product_id pointing at them."""

from sqlalchemy.engine import Engine

from . import add_column, create_index, create_tables

TABLES = ("products",)


def upgrade(engine: Engine) -> None:
    create_tables(engine, "products")
    add_column(engine, "cases", "product_id", "VARCHAR(40)")
    create_index(engine, "ix_cases_product_id", "cases", "product_id")
