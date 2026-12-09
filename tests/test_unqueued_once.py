"""A case nobody is waiting on leaves the queue with one audit row, not one per tick (issue #83)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import select

from athena.db import AuditEvent, Case, now

from conftest import message_event


def unqueued_rows(athena: Any, case_id: str) -> int:
    with athena.db.session() as s:
        return len(s.scalars(select(AuditEvent).where(AuditEvent.case_id == case_id, AuditEvent.action == "case.unqueued")).all())


def answered(athena: Any, case_id: str) -> list[Case]:
    """The team replied: nobody waits on the case. Then a sweep (the stall watchdog) flags it again, as on production."""
    with athena.db.session() as s:
        c = s.get(Case, case_id)
        c.waiting_since = None
        c.needs_attention = True
    cases, _ = athena.attention_queue()
    return [c for c in cases if c.id == case_id]


async def test_an_idle_case_seen_on_two_ticks_is_unqueued_once(athena):
    case_id = (await athena.ingest(message_event())).case_id
    assert athena._worth_working(answered(athena, case_id)) == []
    assert athena._worth_working(answered(athena, case_id)) == []
    assert unqueued_rows(athena, case_id) == 1
    with athena.db.session() as s:
        assert s.get(Case, case_id).needs_attention is False


async def test_new_customer_activity_starts_a_new_idle_stretch(athena):
    case_id = (await athena.ingest(message_event())).case_id
    with athena.db.session() as s:  # the first message a minute ago, so the next one is surely later
        s.get(Case, case_id).last_inbound_at = now() - timedelta(minutes=1)
    athena._worth_working(answered(athena, case_id))
    assert unqueued_rows(athena, case_id) == 1
    await athena.ingest(message_event("Still broken", key="m2"))
    cases, _ = athena.attention_queue()
    assert [c.id for c in athena._worth_working(cases)] == [case_id]  # waiting again: back in the queue
    athena._worth_working(answered(athena, case_id))
    athena._worth_working(answered(athena, case_id))
    assert unqueued_rows(athena, case_id) == 2

