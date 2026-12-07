"""Redesign round 8: four roles (Admin, Lead, Engineer, Viewer) instead of six, with access divided by product.

Existing accounts move to their new role (identity.ROLE_ALIASES says the same for athena.yaml and the CLI):
- support_engineer → engineer, keeping their products, inboxes, approval level and per-product levels;
- engineer (who saw only the cases assigned to them) → engineer, now working the products an Admin or Lead gives them.
  They never approved before, so their stored level was L0, the old role's most: it becomes L3, the new role's most,
  like any new Engineer. Their products are unchanged (usually none yet);
- operator → viewer (never approves; sees everything, changes nothing).
Admins, Leads and Viewers stay as they are. It runs once per database (schema_migrations); run twice at the same start
(serve and acp together) it changes nothing more.
"""

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

TABLES: tuple[str, ...] = ()


def upgrade(engine: Engine) -> None:
    if "users" not in set(inspect(engine).get_table_names()):
        return
    with engine.begin() as conn:
        # old Engineers first, so the Support engineers renamed below keep the level they had
        conn.execute(text("UPDATE users SET max_level = 3 WHERE role = 'engineer' AND max_level = 0"))
        conn.execute(text("UPDATE users SET role = 'engineer' WHERE role = 'support_engineer'"))
        conn.execute(text("UPDATE users SET role = 'viewer', max_level = 0 WHERE role = 'operator'"))
