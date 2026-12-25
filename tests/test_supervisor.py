from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from athena.db import AuditEvent, Case, Customer, Draft, ScheduledJob, now

from conftest import message_event, team_replied


async def test_resolution_requires_evidence(athena):
    case_id = (await athena.ingest(message_event())).case_id
    with pytest.raises(ValueError, match="evidence"):
        athena.supervisor.resolve(case_id, root_cause="x", resolution="y", evidence=[], actor="t")


async def test_two_followups_then_ready_to_close_and_a_person_closes(athena, channel):
    athena.config.policy.auto_acknowledge = True
    case_id = (await athena.ingest(message_event())).case_id
    team_replied(athena, case_id)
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
    await athena.dispatcher.approve(f1.id, "agent", revision=f1.revision, content_hash=f1.content_hash)

    await athena.supervisor.tick(now() + timedelta(hours=73))
    with athena.db.session() as s:
        f2 = s.scalars(select(Draft).where(Draft.kind == "followup", Draft.status == "pending")).one()
    await athena.dispatcher.approve(f2.id, "agent", revision=f2.revision, content_hash=f2.content_hash)
    assert [d.kind for d in channel.sent] == ["ack", "followup", "followup"]

    await athena.supervisor.tick(now() + timedelta(hours=73 + 49))
    with athena.db.session() as s:
        case = s.get(Case, case_id)
        assert case.status == "resolved" and case.meta["marks"]["ready_to_close"]["by"] == "supervisor"  # marked, not closed
    assert sum("Ready to close" in t for t, _ in channel.notices) == 1
    await athena.supervisor.tick(now() + timedelta(hours=73 + 60))  # marked once
    assert sum("Ready to close" in t for t, _ in channel.notices) == 1

    from athena.closing import close_by_person

    said = await close_by_person(athena, case_id, "agent", via="test")
    assert "Closed" in said
    with athena.db.session() as s:
        case = s.get(Case, case_id)
        assert case.status == "closed" and case.meta.get("learning_pending") and case.needs_attention and not case.meta["marks"]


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


async def test_a_draft_waiting_for_approval_is_not_redrafted_by_the_stall_check(athena, channel):
    case_id = (await athena.ingest(message_event())).case_id
    draft = athena.dispatcher.create_draft(kind="reply", body="Try a restart.", case_id=case_id)
    with athena.db.session() as s:
        s.get(Case, case_id).needs_attention = False  # as the run that wrote the draft leaves it
        s.get(Case, case_id).last_activity_at = s.get(Draft, draft.id).created_at
    start = now().replace(hour=1, minute=0) + timedelta(days=2)
    for day in range(3):
        for minutes in (0, 5):
            await athena.supervisor.tick(start + timedelta(days=day, minutes=minutes))
            with athena.db.session() as s:
                assert not s.get(Case, case_id).needs_attention  # nothing for a run to pick up
    with athena.db.session() as s:
        assert s.get(Draft, draft.id).status == "pending"
    said = [t for t, _ in channel.notices if case_id in t]
    assert sum("A draft is waiting" in t for t in said) == 3  # one a day, not one a tick
    assert not any("Stalled" in t for t in said)


async def test_a_draft_older_than_the_customers_last_message_does_not_hold_the_stall_check(athena, channel):
    case_id = (await athena.ingest(message_event())).case_id
    athena.dispatcher.create_draft(kind="reply", body="Try a restart.", case_id=case_id)
    with athena.db.session() as s:
        case = s.get(Case, case_id)
        case.needs_attention, case.last_inbound_at = False, now() + timedelta(minutes=5)
    await athena.supervisor.tick(now() + timedelta(hours=30))
    with athena.db.session() as s:
        assert s.get(Case, case_id).needs_attention
    assert any("Stalled" in t and case_id in t for t, _ in channel.notices)


async def test_a_rejected_draft_does_not_hold_the_stall_check(athena):
    case_id = (await athena.ingest(message_event())).case_id
    draft = athena.dispatcher.create_draft(kind="reply", body="Try a restart.", case_id=case_id)
    with athena.db.session() as s:
        s.get(Draft, draft.id).status = "rejected"
        s.get(Case, case_id).needs_attention = False
    await athena.supervisor.tick(now() + timedelta(hours=30))
    with athena.db.session() as s:
        assert s.get(Case, case_id).needs_attention


async def test_a_waiting_proposal_to_close_without_a_reply_holds_the_stall_check_like_a_waiting_draft(athena, channel):
    case_id = (await athena.ingest(message_event())).case_id
    proposal = athena.dispatcher.create_draft(kind="no_reply", body="No reply needed: Spam", case_id=case_id,
                                              action={"tool": "close_without_reply", "input": {"case_id": case_id}})
    with athena.db.session() as s:
        s.get(Case, case_id).needs_attention = False  # as the run that proposed it leaves it
        s.get(Case, case_id).last_activity_at = s.get(Draft, proposal.id).created_at
    await athena.supervisor.tick(now() + timedelta(hours=30))
    with athena.db.session() as s:
        assert not s.get(Case, case_id).needs_attention  # it needs the person who decides, not another run
        assert s.get(Draft, proposal.id).status == "pending"
    said = [t for t, _ in channel.notices if case_id in t]
    assert sum("A draft is waiting" in t for t in said) == 1 and not any("Stalled" in t for t in said)
    assert not any("a reply" in t for t in said)  # what waits here is a proposal to send none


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


async def _followups_after_resolving(athena, *events, replied: bool = True, **case_fields) -> tuple[list[Draft], list[str]]:
    case_id = None
    for ev in events:
        case_id = (await athena.ingest(ev)).case_id
    if replied:
        team_replied(athena, case_id, ref=f"fs-{case_id}")
    if case_fields:
        with athena.db.session() as s:
            c = s.get(Case, case_id)
            for k, v in case_fields.items():
                setattr(c, k, v)
    return await _resolve_and_wait(athena, case_id)


async def _resolve_and_wait(athena, case_id: str) -> tuple[list[Draft], list[str]]:
    athena.supervisor.resolve(case_id, root_cause="x", resolution="y", evidence=["checked"], actor="t")
    await athena.supervisor.tick(now() + timedelta(hours=100))
    with athena.db.session() as s:
        drafts = list(s.scalars(select(Draft).where(Draft.case_id == case_id, Draft.kind == "followup")))
        skipped = [a.detail["reason"] for a in s.scalars(select(AuditEvent).where(AuditEvent.case_id == case_id,
                                                                                     AuditEvent.action == "followup.skipped"))]
    return drafts, skipped


@pytest.mark.parametrize("headers", [{"Auto-Submitted": "auto-replied"}, {"List-Unsubscribe": "<mailto:unsub@example.com>"},
                                     {"Precedence": "bulk"}, {"X-Autoreply": "yes"}])
async def test_a_resolved_case_whose_only_message_was_automated_gets_no_followup(athena, headers):
    drafts, skipped = await _followups_after_resolving(athena, message_event("We received your request [TKT-1]", headers=headers))
    assert drafts == [] and len(skipped) == 2 and all(r.startswith("its messages look automated") for r in skipped)


async def test_x_autoreply_no_is_a_person_writing(athena):
    drafts, skipped = await _followups_after_resolving(athena, message_event(headers={"X-Autoreply": "no", "Auto-Submitted": "no"}))
    assert len(drafts) == 2 and skipped == []


async def test_a_resolved_case_from_a_noreply_sender_gets_no_followup(athena):
    ev = message_event("Black Friday: 30% off everything", customer={"name": "Shop", "email": "no-reply@shop.example.com"})
    drafts, skipped = await _followups_after_resolving(athena, ev)
    assert drafts == [] and skipped and "no-reply address" in skipped[0]


async def test_a_person_writing_after_an_autoreply_still_gets_followups(athena):
    drafts, skipped = await _followups_after_resolving(
        athena, message_event("Out of office", headers={"Auto-Submitted": "auto-replied"}), message_event("Still broken", key="m2"))
    assert len(drafts) == 2 and skipped == []


async def test_once_a_person_wrote_a_noreply_customer_address_no_longer_skips_followups(athena):
    case_id = (await athena.ingest(message_event("Hi, my site is down"))).case_id  # a person wrote
    team_replied(athena, case_id)
    with athena.db.session() as s:
        s.get(Customer, s.get(Case, case_id).customer_id).email = "noreply@example.com"
    drafts, skipped = await _resolve_and_wait(athena, case_id)
    assert len(drafts) == 2 and skipped == []


async def test_a_message_from_an_unconfirmed_address_does_not_vouch_for_a_person(athena):
    first = message_event("We received your request", headers={"Auto-Submitted": "auto-replied"},
                          customer={"name": "Desk", "email": "desk@example.com"}, reply_to="desk@example.com")
    other = message_event("hello", key="m2", customer={"name": "Desk", "email": "desk@example.com"}, reply_to="someone@else.example")
    drafts, skipped = await _followups_after_resolving(athena, first, other)
    assert drafts == [] and skipped and skipped[0].startswith("its messages look automated")


@pytest.mark.parametrize("category", ["spam", "bounce", "auto_reply"])
async def test_a_resolved_case_marked_spam_or_a_bounce_gets_no_followup(athena, category):
    drafts, skipped = await _followups_after_resolving(athena, message_event(), category=category)
    assert drafts == [] and skipped and category in skipped[0]


async def test_a_case_closed_without_a_reply_gets_no_followup_until_the_customer_writes_again(athena):
    quiet = {"no_reply": {"category": "marketing", "reason": "a newsletter", "closed_at": (now() + timedelta(minutes=1)).isoformat()}}
    drafts, skipped = await _followups_after_resolving(athena, message_event(), meta=quiet)
    assert drafts == [] and skipped and "needing no reply" in skipped[0]

    # Reopened by the customer, answered and resolved again: a normal case, with its follow-ups.
    old = (now() - timedelta(days=1)).isoformat()
    case_id = (await athena.ingest(message_event(thread="t2", key="m5"))).case_id
    with athena.db.session() as s:
        c = s.get(Case, case_id)
        c.meta = {**(c.meta or {}), "no_reply": {"category": "marketing", "reason": "a newsletter", "closed_at": old}}
    team_replied(athena, case_id, ref="fs-t2")
    drafts, skipped = await _resolve_and_wait(athena, case_id)
    assert len(drafts) == 2 and skipped == []


async def test_a_resolved_case_the_team_never_replied_on_gets_no_followup_even_after_an_acknowledgment(athena, channel):
    athena.config.policy.auto_acknowledge = True
    case_id = (await athena.ingest(message_event())).case_id
    with athena.db.session() as s:
        assert s.get(Case, case_id).first_response_at is not None  # the acknowledgment set it (owner_sla off)
    assert [d.kind for d in channel.sent] == ["ack"]
    drafts, skipped = await _resolve_and_wait(athena, case_id)
    assert drafts == [] and skipped == ["the team never replied on it"] * 2


async def test_a_reply_athena_sent_counts_as_the_team_replying(athena, channel):
    athena.config.policy.auto_acknowledge = True
    case_id = (await athena.ingest(message_event())).case_id
    d = athena.dispatcher.create_draft(kind="reply", body="Cleared the cache; try now.", case_id=case_id)
    await athena.dispatcher.approve(d.id, "agent", revision=d.revision, content_hash=d.content_hash)
    assert [x.kind for x in channel.sent] == ["ack", "reply"]
    drafts, skipped = await _resolve_and_wait(athena, case_id)
    assert len(drafts) == 2 and skipped == []


def test_automated_mail_is_told_apart_by_its_headers_and_sender():
    from athena.followups import automated_reason

    assert automated_reason({"auto-submitted": "auto-generated"}, None) == "Auto-Submitted: auto-generated"
    assert automated_reason({"Auto-Submitted": "no"}, "priya@example.com") is None
    assert automated_reason({"Precedence": "list"}, None) == "Precedence: list"
    assert automated_reason({"List-Id": "<news.example.com>"}, None)
    for sender in ("noreply@example.com", "No-Reply@example.com", "do-not-reply@example.com", "noreply+bounce@example.com"):
        assert automated_reason(None, sender), sender
    for value in ("no", "false", "0", ""):
        assert automated_reason({"X-Autoreply": value, "X-Autorespond": value}, None) is None, value
    for sender in ("priya@example.com", "noreplyguy.fan@example.com", "replyhere@example.com"):
        assert automated_reason(None, sender) is None, sender
