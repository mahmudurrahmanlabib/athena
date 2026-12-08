from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from athena.db import AuditEvent, Case, Draft, ScheduledJob, now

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


# ----- no follow-up for mail that was never a support conversation (issue #86) ---------------------------------------


async def _followups_after_resolving(athena, *events, **case_fields) -> tuple[list[Draft], list[str]]:
    case_id = None
    for ev in events:
        case_id = (await athena.ingest(ev)).case_id
    if case_fields:
        with athena.db.session() as s:
            c = s.get(Case, case_id)
            for k, v in case_fields.items():
                setattr(c, k, v)
    athena.supervisor.resolve(case_id, root_cause="x", resolution="y", evidence=["checked"], actor="t")
    await athena.supervisor.tick(now() + timedelta(hours=100))
    with athena.db.session() as s:
        drafts = list(s.scalars(select(Draft).where(Draft.case_id == case_id, Draft.kind == "followup")))
        skipped = [a.detail["reason"] for a in s.scalars(select(AuditEvent).where(AuditEvent.case_id == case_id,
                                                                                     AuditEvent.action == "followup.skipped"))]
    return drafts, skipped


@pytest.mark.parametrize("headers", [{"Auto-Submitted": "auto-replied"}, {"List-Unsubscribe": "<mailto:unsub@example.com>"},
                                     {"Precedence": "bulk"}])
async def test_a_resolved_case_whose_only_message_was_automated_gets_no_followup(athena, headers):
    drafts, skipped = await _followups_after_resolving(athena, message_event("We received your request [TKT-1]", headers=headers))
    assert drafts == [] and len(skipped) == 2 and all(r.startswith("its messages look automated") for r in skipped)


async def test_a_resolved_case_from_a_noreply_sender_gets_no_followup(athena):
    ev = message_event("Black Friday: 30% off everything", customer={"name": "Shop", "email": "no-reply@shop.example.com"})
    drafts, skipped = await _followups_after_resolving(athena, ev)
    assert drafts == [] and skipped and "no-reply address" in skipped[0]


async def test_a_person_writing_after_an_autoreply_still_gets_followups(athena):
    drafts, skipped = await _followups_after_resolving(
        athena, message_event("Out of office", headers={"Auto-Submitted": "auto-replied"}), message_event("Still broken", key="m2"))
    assert len(drafts) == 2 and skipped == []


async def test_a_resolved_case_marked_spam_or_no_reply_needed_gets_no_followup(athena):
    drafts, skipped = await _followups_after_resolving(athena, message_event(), category="spam")
    assert drafts == [] and skipped and "spam" in skipped[0]
    drafts, skipped = await _followups_after_resolving(athena, message_event(thread="t2", key="m9"),
                                                       meta={"no_reply": {"category": "marketing", "reason": "a newsletter"}})
    assert drafts == [] and skipped and "no reply" in skipped[0]


async def test_a_resolved_case_the_team_never_replied_on_gets_no_followup(athena):
    drafts, skipped = await _followups_after_resolving(athena, message_event(), first_response_at=None)
    assert drafts == [] and skipped == ["the team never replied on it"] * 2


def test_automated_mail_is_told_apart_by_its_headers_and_sender():
    from athena.followups import automated_reason

    assert automated_reason({"auto-submitted": "auto-generated"}, None) == "Auto-Submitted: auto-generated"
    assert automated_reason({"Auto-Submitted": "no"}, "priya@example.com") is None
    assert automated_reason({"Precedence": "list"}, None) == "Precedence: list"
    assert automated_reason({"List-Id": "<news.example.com>"}, None)
    for sender in ("noreply@example.com", "No-Reply@example.com", "do-not-reply@example.com", "noreply+bounce@example.com"):
        assert automated_reason(None, sender), sender
    for sender in ("priya@example.com", "noreplyguy.fan@example.com", "replyhere@example.com"):
        assert automated_reason(None, sender) is None, sender
