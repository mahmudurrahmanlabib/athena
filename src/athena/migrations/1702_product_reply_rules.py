"""Issue #177: a product's reply rules, the team's standing instructions for every reply drafted on it.

- products.reply_rules: the rules as the team wrote them (markdown, up to product_voice.RULES_CHARS).
- products.reply_rules_meta: who saved them and when, and the texts they replaced, so a Lead can read an earlier
  version and put it back.

Both start empty, so nothing changes for a product until its team writes some.
"""

from sqlalchemy.engine import Engine

from . import add_column


def upgrade(engine: Engine) -> None:
    add_column(engine, "products", "reply_rules", "TEXT")
    add_column(engine, "products", "reply_rules_meta", "JSON")
