"""Redesign round 6: the FreeScout mailbox each case came from (cases.mailbox_id and cases.mailbox), so who sees a
FreeScout case follows who may open its mailbox (freescout_mailboxes.py). Older FreeScout cases are filled in by the
connector's next polls."""

from sqlalchemy.engine import Engine

from . import add_column, create_index


def upgrade(engine: Engine) -> None:
    add_column(engine, "cases", "mailbox_id", "VARCHAR(40)")
    add_column(engine, "cases", "mailbox", "VARCHAR(200)")
    create_index(engine, "ix_cases_mailbox_id", "cases", "mailbox_id")
