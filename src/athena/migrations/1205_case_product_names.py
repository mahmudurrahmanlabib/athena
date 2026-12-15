"""Round 11: a case tagged with a product shows the product's own name.

FreeScout's `mailbox_products` names products by slug, and intake kept that slug on the case (`cases.product`), while
Crisp cases kept the product's name: the same product showed as "flywp" and "FlyWP". Intake now keeps the name; this
sets it once on the cases from before (cut to the column's 100 characters). Safe to run twice: a second run finds nothing that differs.
"""

from sqlalchemy import text
from sqlalchemy.engine import Engine


def upgrade(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(text(
            "UPDATE cases SET product = (SELECT substr(p.name, 1, 100) FROM products p WHERE p.id = cases.product_id) "
            "WHERE product_id IS NOT NULL AND EXISTS (SELECT 1 FROM products p WHERE p.id = cases.product_id "
            "AND p.name IS NOT NULL AND p.name <> '' AND (cases.product IS NULL OR cases.product <> substr(p.name, 1, 100)))"))
