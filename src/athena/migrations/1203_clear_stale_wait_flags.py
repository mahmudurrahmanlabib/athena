"""Round 11: take down the long-wait flags the old rule left up (riskflags.py).

The old rule only counted a reply Athena sent, so nearly every ticket the team answered in the helpdesk carried "The
customer has waited ...h for our reply." This clears every such rule-made flag once. The rule now follows the waiting
clock (cases.waiting_since) and raises again, on the next tick, the ones that are still true. Safe to run twice: a
second run finds nothing left to clear.
"""

from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.engine import Engine


def upgrade(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(text(
            "UPDATE case_flags SET cleared_at = :at, cleared_by = 'migration:1203' "
            "WHERE type = 'at_risk' AND source = 'rule' AND cleared_at IS NULL AND reason LIKE 'The customer has waited%'"),
            {"at": datetime.now(UTC).replace(tzinfo=None)})  # naive UTC like every other time; CURRENT_TIMESTAMP follows the
            # database session's time zone on PostgreSQL
