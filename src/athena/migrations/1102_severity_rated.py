"""Round 10 (D9): whether anyone has rated a case's severity.

- cases.severity_set_by: who or what set `severity` (an account id, "athena", "flag" for a risk flag, "helpdesk" or a
  connector's name). Empty means unrated: the `sev3` a case starts with is only a placeholder, and the SLA uses the
  target for unrated tickets (policy.first_response_minutes, 8 h) until someone rates it.

Existing cases stay unrated, except ones whose severity is not the default (someone or something set it).
"""

from sqlalchemy import text
from sqlalchemy.engine import Engine

from . import add_column


def upgrade(engine: Engine) -> None:
    add_column(engine, "cases", "severity_set_by", "VARCHAR(100)")
    with engine.begin() as conn:
        conn.execute(text("UPDATE cases SET severity_set_by = 'before-r10' WHERE severity_set_by IS NULL "
                          "AND severity IS NOT NULL AND severity != 'sev3'"))
