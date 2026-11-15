"""Redesign, admin setup: the wizard gained a Tools & MCP step. An install that finished setup before it existed
counts it as skipped, so its admins aren't sent back to the wizard (they find the step under Settings → Setup)."""

from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

TABLES: tuple[str, ...] = ()
BEFORE = ("admin", "model", "organization", "users", "team_channel", "customer_channel", "product")


def upgrade(engine: Engine) -> None:
    from ..db import KV

    with Session(engine) as s, s.begin():
        row = s.get(KV, ("setup", "state"))
        state = dict(row.value or {}) if row is not None else {}
        if row is None or "tools" in state or not all(k in state for k in BEFORE):
            return
        row.value = {**state, "tools": "skipped"}
