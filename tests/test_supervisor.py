from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from athena.db import Case, Draft, ScheduledJob, now

from conftest import message_event


async def test_resolution_requires_evidence(athena):
    case_id = (await athena.ingest(message_event())).case_id
    with pytest.raises(ValueError, match="evidence"):
        athena.supervisor.resolve(case_id, root_cause="x", resolution="y", evidence=[], actor="t")


async def test_two_followups_then_auto_close(athena, channel):
    case_id = (await athena.ingest(message_event())).case_id
    athena.supervisor.resolve(case_id, root_cause="disk full", resolution="cleaned", evidence=["backup #812 succeeded"], actor="t")
    with athena.db.session() as s:
        jobs = {j.kind: j for j in s.scalars(select(ScheduledJob).where(ScheduledJob.case_id == case_id))}
        resolved_at = s.get(Case, case_id).resolved_at
    assert jobs["followup_1"].due_at == resolved_at + timedelta(hours=24)
    assert jobs["followup_2"].due_at == resolved_at + timedelta(hours=72)

    await athena.supervisor.tick(now() + timedelta(hours=1))
    with athena.db.session() as s:
        assert not s.scalars(select(Draft).where(Draft.kind == "followup")).all()

    await athena.supervisor.tick(now() + timedelta(hours=25))
    with athena.db.session() as s:
        f1 = s.scalars(select(Draft).where(Draft.kind == "followup")).one()
    assert f1.status == "pending" and f1.meta["stage"] == 1  # follow-ups go through approval by default
    await athena.dispatcher.approve(f1.id, "agent", revision=f1.revision)

    await athena.supervisor.tick(now() + timedelta(hours=73))
    with athena.db.session() as s:
        f2 = s.scalars(select(Draft).where(Draft.kind == "followup", Draft.status == "pending")).one()
    await athena.dispatcher.approve(f2.id, "agent", revision=f2.revision)
    assert [d.kind for d in channel.sent] == ["ack", "followup", "followup"]

    await athena.supervisor.tick(now() + timedelta(hours=73 + 49))
    with athena.db.session() as s:
        case = s.get(Case, case_id)
        assert case.status == "closed" and case.meta.get("learning_pending") and case.needs_attention


async def test_no_followup_when_case_reopened(athena):
    case_id = (await athena.ingest(message_event())).case_id
    athena.supervisor.resolve(case_id, root_cause="x", resolution="y", evidence=["checked"], actor="t")
    await athena.ingest(message_event(body="still broken", key="m2"))
    await athena.supervisor.tick(now() + timedelta(hours=100))
    with athena.db.session() as s:
        assert not s.scalars(select(Draft).where(Draft.kind == "followup")).all()


async def test_stalled_case_alerts_once_per_day(athena, channel):
    case_id = (await athena.ingest(message_event())).case_id
    later = now() + timedelta(hours=30)
    first = await athena.supervisor.tick(later)
    second = await athena.supervisor.tick(later + timedelta(minutes=5))
    assert first["stalled"] == 1 and second["stalled"] == 0
    assert sum(case_id in t and "Stalled" in t for t, _ in channel.notices) == 1


async def test_first_response_sla_alert(tmp_path):
    from athena.runtime import Athena

    from conftest import FakeClient, make_config

    cfg = make_config(tmp_path)
    cfg.policy.auto_acknowledge = False
    a = Athena(cfg, client=FakeClient([]))
    await a.ingest(message_event())
    stats = await a.supervisor.tick(now() + timedelta(minutes=45))
    assert stats["sla_alerts"] == 1
