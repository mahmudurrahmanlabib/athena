"""Plan 013: no customer message is lost at intake. An event is done only once its handler finished; one that failed
is retried, and after five attempts Health says so. A message from another address doesn't move where replies go."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import select, update

from athena import health
from athena.config import ConnectorConfig
from athena.connectors.base import Connector, register
from athena.db import AuditEvent, Case, Draft, Event, Message, ScheduledJob, now
from athena.events import MAX_ATTEMPTS, InboundEvent
from athena.runtime import Athena

from conftest import FakeClient, make_config, message_event


@register
class BatchFeed(Connector):
    """Hands out one batch of events on its next poll."""

    type = "intake_retry_feed"
    capabilities = frozenset({"intake"})
    batch: list[InboundEvent] = []

    async def poll(self) -> list[InboundEvent]:
        out, BatchFeed.batch = list(BatchFeed.batch), []
        return out


def failing(times: int, error: Exception | None = None) -> Any:
    """An interceptor that fails the first `times` events it sees, then lets everything through."""
    calls = {"n": 0}

    async def intercept(ev: InboundEvent) -> None:
        calls["n"] += 1
        if calls["n"] <= times:
            raise error or RuntimeError("database is locked")
        return None

    return intercept


def event_row(athena: Athena, key: str, source: str = "desk") -> Event:
    with athena.db.session() as s:
        row = s.scalars(select(Event).where(Event.idempotency_key == f"{source}:{key}")).one()
        s.expunge(row)
        return row


def age_events(athena: Athena, minutes: int = 2) -> None:
    """Make every event old enough to be retried (a retry waits a minute, so it never races the first attempt)."""
    with athena.db.session() as s:
        s.execute(update(Event).values(created_at=now() - timedelta(minutes=minutes)))


def inbound(athena: Athena) -> list[Message]:
    with athena.db.session() as s:
        return list(s.scalars(select(Message).where(Message.direction == "inbound")))


async def test_a_failed_event_is_not_a_duplicate_next_time(athena, channel):
    athena.config.policy.auto_acknowledge = True
    athena.intake.interceptors.append(failing(1))
    first = await athena.ingest(message_event(key="m1"))
    assert first.failed and not first.deduped and first.case_id is None
    row = event_row(athena, "m1")
    assert row.processed_at is None and row.attempts == 1 and row.last_error == "RuntimeError: database is locked"

    again = await athena.ingest(message_event(key="m1"))  # the connector or the webhook delivers it again
    assert not again.deduped and not again.failed and again.created and again.case_id
    assert again.event_id == row.id  # the stored event is the one handled
    row = event_row(athena, "m1")
    assert row.processed_at is not None and row.case_id == again.case_id
    assert len(inbound(athena)) == 1 and len(channel.sent) == 1  # one message, one acknowledgment

    third = await athena.ingest(message_event(key="m1"))
    assert third.deduped  # handled now, so a duplicate from here on


async def test_handling_the_same_event_twice_adds_one_message(athena, channel, monkeypatch):
    # The case and the message are saved, then the next write fails: a retry must not add them a second time.
    real_audit, calls = athena.db.audit, {"n": 0}

    def audit_once_broken(*args: Any, **kwargs: Any) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("disk I/O error")
        real_audit(*args, **kwargs)

    monkeypatch.setattr(athena.db, "audit", audit_once_broken)
    first = await athena.ingest(message_event(key="m1"))
    assert first.failed
    assert len(inbound(athena)) == 1  # the message landed before the failure

    again = await athena.ingest(message_event(key="m1"))
    assert not again.failed and again.case_id
    with athena.db.session() as s:
        assert len(s.scalars(select(Case)).all()) == 1
    assert len(inbound(athena)) == 1
    assert event_row(athena, "m1").processed_at is not None

    # A message on an existing case, handled twice in a row (the provider's own message id): one message, one reopen.
    athena.supervisor.resolve(again.case_id, root_cause="cache", resolution="cleared", evidence=["ok"], actor="t")
    ev = message_event(body="Broken again", key="m2", external_message_id="fs-thread-9")
    await athena.ingest(ev)
    stored = event_row(athena, "m2")
    replay = ev.model_copy(update={"event_id": stored.id})
    result = await athena.intake._handle(replay)
    assert result.case_id == again.case_id and not result.failed
    with athena.db.session() as s:
        msgs = s.scalars(select(Message).where(Message.case_id == again.case_id, Message.direction == "inbound")).all()
        assert [m.body for m in msgs].count("Broken again") == 1
        assert s.get(Case, again.case_id).status == "investigating"
    assert len([a for a in audits(athena) if a.action == "case.reopened"]) == 1


async def test_a_transient_failure_is_retried_and_lands(athena, channel):
    athena.config.policy.auto_acknowledge = True
    athena.intake.interceptors.append(failing(1))
    assert (await athena.ingest(message_event(key="m1"))).failed

    assert await athena.retry_unprocessed() == 0  # not yet: a retry waits a minute after the first attempt
    age_events(athena)
    stats = await athena.tick()
    assert stats["retried"] == 1
    row = event_row(athena, "m1")
    assert row.processed_at is not None and row.attempts == 1 and row.case_id
    with athena.db.session() as s:
        case = s.get(Case, row.case_id)
        assert case.title == "Help" and case.needs_attention
    assert len(inbound(athena)) == 1 and len(channel.sent) == 1  # the acknowledgment went once, after it landed
    assert await athena.retry_unprocessed() == 0  # nothing left


async def test_after_five_attempts_health_reports_it(athena, channel):
    assert any(c["area"] == "intake" and c["level"] == "ok" for c in health.collect(athena)["checks"])
    athena.intake.interceptors.append(failing(100, ValueError("payload has no body field")))
    assert (await athena.ingest(message_event(key="m1"))).failed
    warn = [c for c in health.collect(athena)["checks"] if c["area"] == "intake"]
    assert warn[0]["level"] == "warn"  # failed once, will be tried again

    for _ in range(MAX_ATTEMPTS + 2):  # more ticks than attempts: it stops at five
        age_events(athena)
        await athena.retry_unprocessed()
    row = event_row(athena, "m1")
    assert row.attempts == MAX_ATTEMPTS and row.processed_at is None
    gave_up = [a for a in audits(athena) if a.action == "intake.gave_up"]
    assert len(gave_up) == 1 and gave_up[0].detail["source"] == "desk" and gave_up[0].detail["event_id"] == row.id

    checks = [c for c in health.collect(athena)["checks"] if c["area"] == "intake"]
    assert len(checks) == 1 and checks[0]["level"] == "bad"
    assert "1 incoming event(s) could not be processed" in checks[0]["text"]
    assert "desk case.message.received: ValueError: payload has no body field" in checks[0]["text"]


async def test_one_bad_event_does_not_stop_the_batch(tmp_path):
    cfg = make_config(tmp_path, connectors=[ConnectorConfig(type="fake", name="desk"),
                                            ConnectorConfig(type="intake_retry_feed", name="feed")])
    athena = Athena(cfg, client=FakeClient([]))

    def ev(key: str, customer: Any) -> InboundEvent:
        return InboundEvent(event_type="case.message.received", source="feed", idempotency_key=key,
                            payload={"thread_ref": key, "subject": key, "body": f"message {key}", "customer": customer})

    # The middle one is malformed: its customer is a string, not a record.
    BatchFeed.batch = [ev("a", {"email": "a@example.com"}), ev("b", "not a customer"), ev("c", {"email": "c@example.com"})]
    stats = await athena.tick(force_poll=True)
    assert stats["ingested"] == 2
    assert "polling" not in (athena.db.kv_get("health", "tick_errors") or {})
    with athena.db.session() as s:
        assert sorted(c.title for c in s.scalars(select(Case))) == ["a", "c"]
    bad = event_row(athena, "b", source="feed")
    assert bad.processed_at is None and bad.attempts == 1 and bad.last_error.startswith("AttributeError")


async def test_a_reply_from_another_address_does_not_redirect_the_case(athena, channel):
    first = await athena.ingest(message_event(key="m1", reply_to="priya@example.com"))
    draft = athena.dispatcher.create_draft(kind="reply", body="Try clearing the cache", case_id=first.case_id)
    athena.supervisor.schedule(kind="followup_1", case_id=first.case_id, due_at=draft.created_at, dedupe_key="x")
    with athena.db.session() as s:
        s.get(Case, first.case_id).needs_attention = False

    other = message_event(body="Send the invoice to me instead", key="m2", reply_to="someone@elsewhere.example",
                          customer={"name": "Someone", "email": "someone@elsewhere.example"})
    second = await athena.ingest(other)
    assert second.case_id == first.case_id
    with athena.db.session() as s:
        case = s.get(Case, first.case_id)
        assert case.meta["destination"] == "priya@example.com"  # replies still go to the customer
        assert case.meta["destination_requested"] == "someone@elsewhere.example"
        assert case.needs_attention
        notes = [m.body for m in s.scalars(select(Message).where(Message.case_id == case.id, Message.direction == "internal"))]
        assert notes == ["The customer wrote from a different address: someone@elsewhere.example. Replies still go to "
                         "priya@example.com. Change it on the case if this is really them."]
        assert s.get(Draft, draft.id).status == "pending"  # the customer's own conversation isn't set aside
        assert s.scalars(select(ScheduledJob).where(ScheduledJob.case_id == case.id)).one().status == "pending"
    assert [a.detail for a in audits(athena) if a.action == "case.reply_address_held"] == [
        {"event_id": second.event_id, "requested": "someone@elsewhere.example", "kept": "priya@example.com"}]

    # The customer's own address (in any case) still moves it, as before.
    await athena.ingest(message_event(body="Me again", key="m3", reply_to="Priya@Example.com"))
    with athena.db.session() as s:
        assert s.get(Case, first.case_id).meta["destination"] == "Priya@Example.com"
        assert s.get(Draft, draft.id).status == "superseded"


async def test_a_case_without_an_address_takes_the_first_one_it_gets(athena):
    first = await athena.ingest(message_event(key="m1"))  # no reply_to: no destination yet
    await athena.ingest(message_event(key="m2", reply_to="other@example.net"))
    with athena.db.session() as s:
        case = s.get(Case, first.case_id)
        assert case.meta["destination"] == "other@example.net" and "destination_requested" not in case.meta


async def test_an_incident_notice_goes_out_once_after_the_alert_is_recorded(athena, channel):
    athena.intake.interceptors.append(failing(1))
    alert = InboundEvent(event_type="monitor.alert", source="mon", idempotency_key="a1",
                         payload={"resource": "site.example.com", "status": "down", "message": "HTTP 502"})
    assert (await athena.ingest(alert)).failed
    assert channel.notices == []
    age_events(athena)
    assert await athena.retry_unprocessed() == 1
    again = await athena.ingest(alert)
    assert again.deduped
    assert len([n for n, _ in channel.notices if "Incident" in n]) == 1


def audits(athena: Athena) -> list[AuditEvent]:
    with athena.db.session() as s:
        rows = list(s.scalars(select(AuditEvent).order_by(AuditEvent.id)))
        for r in rows:
            s.expunge(r)
        return rows


def test_the_processing_migration_leaves_events_taken_in_after_it_started_to_be_handled(athena):
    import importlib

    with athena.db.session() as s:
        s.add_all([Event(id="old", event_type="message.received", org_id="test", source="desk", idempotency_key="desk:old",
                         created_at=now() - timedelta(days=1)),
                   Event(id="new", event_type="message.received", org_id="test", source="desk", idempotency_key="desk:new",
                         created_at=now() + timedelta(minutes=1))])  # recorded by a process that finished migrating first
    importlib.import_module("athena.migrations.1201_event_processing").upgrade(athena.db.engine)
    with athena.db.session() as s:
        done = {e.id: e.processed_at is not None for e in s.scalars(select(Event).where(Event.id.in_(["old", "new"])))}
    assert done == {"old": True, "new": False}
