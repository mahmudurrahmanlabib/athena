"""Sprint task C (issue #96): AI only marks a ticket; a person closes it (closing.py).

The supervisor used to schedule an `auto_close` job 48 h after the last follow-up and close the case itself. Pending
ones become `mark_ready` jobs, which mark the case "Ready to close" for a person instead, so those cases still reach
someone. Safe to run twice: a second run finds no pending auto_close job left.
"""

from sqlalchemy import text
from sqlalchemy.engine import Engine


def upgrade(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(text("UPDATE scheduled_jobs SET kind = 'mark_ready' WHERE kind = 'auto_close' AND status = 'pending'"))
