"""Round 10: what the helpdesk knows about a case, without its text (helpdesk.py, connectors/freescout.py).

- cases.waiting_since: when the customer started waiting on the team (their oldest message after the team's last
  reply); empty while nobody is waiting. Customer messages set it, a reply made anywhere (Athena or a teammate in
  FreeScout) clears it.
- cases.last_reply_by: who replied last (an Athena account id when the teammate is known, else their helpdesk name,
  or "athena").
- cases.external_number: the number the helpdesk shows people (FreeScout's #12345), next to thread_ref (its id).

Open customer cases whose last message came from the customer start out waiting since that message, so the SLA has
something to go on before the first sync (`athena sync helpdesk --open`) puts in the exact times.
"""

from sqlalchemy import text
from sqlalchemy.engine import Engine

from . import add_column, create_index


def upgrade(engine: Engine) -> None:
    add_column(engine, "cases", "waiting_since", "TIMESTAMP")
    add_column(engine, "cases", "last_reply_by", "VARCHAR(200)")
    add_column(engine, "cases", "external_number", "VARCHAR(40)")
    create_index(engine, "ix_cases_waiting_since", "cases", "waiting_since")
    with engine.begin() as conn:
        conn.execute(text(
            "UPDATE cases SET waiting_since = last_inbound_at WHERE waiting_since IS NULL AND kind = 'customer' "
            "AND status IN ('new', 'triaged', 'investigating', 'escalated') AND last_inbound_at IS NOT NULL "
            "AND (last_outbound_at IS NULL OR last_outbound_at < last_inbound_at)"))
