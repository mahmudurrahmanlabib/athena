"""A case nobody is waiting on leaves the queue with one audit row, not one per tick (issue #83)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import select

from athena.db import AuditEvent, Case, Message, now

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


def test_prune_unqueued_backs_up_then_keeps_the_first_row_of_each_idle_stretch(tmp_path, capsys):
    from pathlib import Path

    from athena import cli
    from athena.runtime import Athena

    home = tmp_path / "home"
    home.mkdir()
    (home / "athena.yaml").write_text(f"organization_id: test\ndata_dir: {home / 'data'}\nconnectors: []\n")
    athena = Athena(cli.load_config(home / "athena.yaml"))
    with athena.db.session() as s:
        c = Case(org_id="test", kind="customer", title="Help")
        s.add(c)
        s.flush()
        case_id = c.id
    start = now() - timedelta(days=1)
    with athena.db.session() as s:
        s.add(Message(case_id=case_id, direction="inbound", body="Still broken", created_at=start + timedelta(minutes=30)))
        for minute in (0, 1, 2, 31, 32):  # two stretches: before and after the customer wrote again
            s.add(AuditEvent(org_id="test", actor="athena", action="case.unqueued", case_id=case_id, created_at=start + timedelta(minutes=minute)))
    cli.main(["-c", str(home / "athena.yaml"), "prune-unqueued", "--dry-run"])
    assert "5 case.unqueued rows; 3 repeat" in capsys.readouterr().out
    assert unqueued_rows(athena, case_id) == 5 and not (home / "backups").exists()
    cli.main(["-c", str(home / "athena.yaml"), "prune-unqueued"])
    assert "Deleted 3 rows" in capsys.readouterr().out
    with athena.db.session() as s:
        kept = s.scalars(select(AuditEvent.created_at).where(AuditEvent.case_id == case_id, AuditEvent.action == "case.unqueued")
                         .order_by(AuditEvent.created_at)).all()
    assert kept == [start, start + timedelta(minutes=31)]
    backups = list((home / "backups").glob("athena-before-prune-unqueued-*.db"))
    assert len(backups) == 1 and Path(backups[0]).stat().st_size > 0


def test_a_reply_polled_after_the_earlier_row_still_starts_a_new_stretch(tmp_path):
    """The helpdesk's time on the message is before the first row (poll lag, clock skew); our ingest row is after it."""
    from athena.retention import repeated_unqueued
    from athena.runtime import Athena

    from conftest import make_config
    athena = Athena(make_config(tmp_path))
    with athena.db.session() as s:
        c = Case(org_id="test", kind="customer", title="Help")
        s.add(c)
        s.flush()
        case_id = c.id
    start = now() - timedelta(days=1)
    with athena.db.session() as s:
        s.add(AuditEvent(org_id="test", actor="athena", action="case.unqueued", case_id=case_id, created_at=start + timedelta(seconds=30)))
    with athena.db.session() as s:
        s.add(Message(case_id=case_id, direction="inbound", body="Still broken", created_at=start + timedelta(seconds=15)))
        s.add(AuditEvent(org_id="test", actor="freescout", action="case.message", case_id=case_id, created_at=start + timedelta(seconds=40)))
    with athena.db.session() as s:
        s.add(AuditEvent(org_id="test", actor="athena", action="case.unqueued", case_id=case_id, created_at=start + timedelta(minutes=5)))
    assert repeated_unqueued(athena.db) == (2, [])
