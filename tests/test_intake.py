from __future__ import annotations

from pathlib import Path

import yaml
from sqlalchemy import select

import athena as athena_package
from athena.config import Config
from athena.db import Case, Customer, Draft, Incident, IncidentResource, Message, ScheduledJob
from athena.events import InboundEvent, normalize_signature

from conftest import message_event


async def test_new_message_creates_case_and_sends_templated_ack(athena, channel):
    athena.config.policy.auto_acknowledge = True
    r = await athena.ingest(message_event())
    assert r.created and r.case_id
    with athena.db.session() as s:
        case = s.get(Case, r.case_id)
        assert case.status == "new" and case.needs_attention
        assert s.get(Customer, case.customer_id).email == "priya@example.com"
    assert len(channel.sent) == 1 and channel.sent[0].kind == "ack"
    assert r.case_id in channel.sent[0].body
    with athena.db.session() as s:
        assert s.get(Case, r.case_id).first_response_at is not None


async def test_a_fresh_install_acknowledges_nobody_until_it_is_turned_on(athena, channel):
    """Issue #51: an acknowledgment is a customer message nobody read, so an install asks for it."""
    assert Config().policy.auto_acknowledge is False
    example = yaml.safe_load((Path(athena_package.__file__).parent / "example_config.yaml").read_text(encoding="utf-8"))
    assert example["policy"]["auto_acknowledge"] is False
    assert Config(policy={"auto_acknowledge": True}).policy.auto_acknowledge is True  # an explicit value is kept

    r = await athena.ingest(message_event(key="quiet"))
    assert r.created and channel.sent == []
    with athena.db.session() as s:
        assert s.scalars(select(Draft).where(Draft.case_id == r.case_id)).all() == []


async def test_duplicate_webhook_is_ignored(athena, channel):
    athena.config.policy.auto_acknowledge = True
    first = await athena.ingest(message_event(key="same"))
    second = await athena.ingest(message_event(key="same"))
    assert not first.deduped and second.deduped
    with athena.db.session() as s:
        assert len(s.scalars(select(Message).where(Message.direction == "inbound")).all()) == 1
    assert len(channel.sent) == 1


async def test_reply_joins_case_and_invalidates_stale_work(athena, channel):
    athena.config.policy.auto_acknowledge = True
    r = await athena.ingest(message_event())
    draft = athena.dispatcher.create_draft(kind="reply", body="Try clearing the cache", case_id=r.case_id)
    athena.supervisor.schedule(kind="followup_1", case_id=r.case_id, due_at=draft.created_at, dedupe_key="x")

    r2 = await athena.ingest(message_event(body="Also, the admin is slow", key="m2"))
    assert r2.case_id == r.case_id and not r2.created
    with athena.db.session() as s:
        assert s.get(Draft, draft.id).status == "superseded"
        assert s.scalars(select(ScheduledJob).where(ScheduledJob.case_id == r.case_id)).one().status == "cancelled"
    assert len(channel.sent) == 1  # no second acknowledgment


async def test_message_on_resolved_case_reopens_it(athena):
    r = await athena.ingest(message_event())
    athena.supervisor.resolve(r.case_id, root_cause="disk full", resolution="cleaned archives", evidence=["backup ok"], actor="t")
    await athena.ingest(message_event(body="It's broken again", key="m2"))
    with athena.db.session() as s:
        case = s.get(Case, r.case_id)
        assert case.status == "investigating" and case.resolved_at is None
        jobs = s.scalars(select(ScheduledJob).where(ScheduledJob.case_id == r.case_id)).all()
        assert {j.status for j in jobs} == {"cancelled"}


async def test_twenty_alerts_one_incident(athena, channel):
    for n in range(20):
        await athena.ingest(InboundEvent(event_type="monitor.alert", source="mon", idempotency_key=f"a{n}",
                                         payload={"resource": f"site{n}.example.com", "status": "down",
                                                  "message": f"HTTP 502 Bad Gateway from site{n}.example.com"}))
    with athena.db.session() as s:
        incidents = s.scalars(select(Incident)).all()
        assert len(incidents) == 1
        assert len(s.scalars(select(IncidentResource)).all()) == 20
    assert sum("Incident" in t for t, _ in channel.notices) == 1

    for n in range(20):
        await athena.ingest(InboundEvent(event_type="monitor.alert", source="mon", idempotency_key=f"u{n}",
                                         payload={"resource": f"site{n}.example.com", "status": "up", "message": "OK"}))
    with athena.db.session() as s:
        inc = s.scalars(select(Incident)).one()
        assert inc.status == "recovering"  # Athena verifies before resolving


def test_signature_ignores_hosts_and_numbers():
    assert normalize_signature("HTTP 502 from a.example.com at 10:31") == normalize_signature("HTTP 503 from b.example.com at 11:02")


async def test_community_items_become_internal_cases_without_ack(athena, channel):
    r = await athena.ingest(InboundEvent(event_type="community.item", source="desk", idempotency_key="p1",
                                         payload={"platform": "reddit", "url": "https://reddit.com/r/x/1", "author": "u",
                                                  "title": "Backups broken?", "body": "Anyone else?"}))
    with athena.db.session() as s:
        assert s.get(Case, r.case_id).kind == "community"
    assert channel.sent == []
