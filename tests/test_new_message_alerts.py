"""Told at once when a customer writes (proactive.new_message_alerts), in a DM that notifies every time."""

from __future__ import annotations

from datetime import timedelta

from athena.db import AuditEvent, Case, now
from athena.events import InboundEvent
from athena.retention import Retention
from test_slack import build

from conftest import message_event

ME = "U0ME"
ROUTES = [{"notice": ["new_message", "approval"], "channel": ME}]


def alerts(fake) -> list[str]:
    return [p["text"] for p in fake.of("chat.postMessage") if "\U0001f4e9" in p["text"]]


def desk(tmp_path, *, on: bool = True, **settings):
    athena, bot, fake = build(tmp_path, routes=ROUTES, routes_only=True, threads=False, **settings)
    athena.config.features = {"slack_bot": True, "chat_routing": True}
    athena.config.proactive.new_message_alerts = on
    return athena, bot, fake


async def test_new_then_quiet_then_replied(tmp_path):
    athena, bot, fake = desk(tmp_path)
    case = (await athena.ingest(message_event("My site is down", key="m1"))).case_id
    assert len(alerts(fake)) == 1 and "New" in alerts(fake)[0] and "My site is down" in alerts(fake)[0]
    await athena.ingest(message_event("My site is down", key="m1"))  # polled again
    await athena.ingest(message_event("Hello?", key="m2"))  # still the same wait
    assert len(alerts(fake)) == 1

    with athena.db.session() as s:
        source, thread = s.get(Case, case).source, s.get(Case, case).thread_ref
    await athena.ingest(InboundEvent(event_type="case.reply.sent", source=source, idempotency_key="r1", payload={
        "thread_ref": thread, "external_message_id": "r1", "at": now().isoformat(), "by": {"name": "Tyler"}}))
    await athena.ingest(message_event("It broke again", key="m3"))
    assert len(alerts(fake)) == 2 and "Customer replied" in alerts(fake)[1]
    with athena.db.session() as s:
        s.get(Case, case).status = "resolved"
    await athena.ingest(message_event("Me again", key="m4"))
    assert "Customer came back" in alerts(fake)[2]
    # A DM: each one is a message of its own, never a reply in a thread Slack would keep quiet about.
    assert all(p["channel"] == ME and "thread_ts" not in p for p in fake.of("chat.postMessage"))


async def test_off_by_default_and_silent_about_old_messages(tmp_path):
    athena, bot, fake = desk(tmp_path, on=False)
    await athena.ingest(message_event(key="m1"))
    assert alerts(fake) == []
    athena.config.proactive.new_message_alerts = True
    await athena.ingest(message_event(key="m2", thread="t2", at=(now() - timedelta(days=3)).isoformat()))
    assert alerts(fake) == []


async def test_risk_rules_survive_a_deleted_case_that_was_reopened(tmp_path):
    athena, bot, fake = desk(tmp_path)
    athena.config.features = {**athena.config.features, "risk_flags": True}
    case = (await athena.ingest(message_event(key="m1"))).case_id
    for _ in range(athena.config.risk_flags.reopen_threshold):
        athena.db.audit(athena.config.organization_id, "chat", "case.reopened", case)
    Retention(athena).delete_cases([case])
    with athena.db.session() as s:
        assert s.query(AuditEvent).filter_by(case_id=case, action="case.reopened").count()  # the history stays
    assert await athena.riskflags._reopens() == 0


async def test_a_ticket_brought_in_from_before_sends_no_new_message_alert(tmp_path):
    from athena.helpdesk import BROUGHT_IN

    athena, bot, fake = desk(tmp_path)
    # Issue #180: an open ticket read in from the helpdesk, its message with no time (so stored at Athena's now).
    await athena.ingest(message_event("Backups fail", key="m1", bring_in=True, case_meta={BROUGHT_IN: {"at": now().isoformat()}}))
    await athena.ingest(message_event("Any news?", key="m2", bring_in=True))  # its second message, read in by the same pass
    assert alerts(fake) == []
    await athena.ingest(message_event("Hello?", key="m3"))  # the poll: the customer writing after the bring-in
    assert len(alerts(fake)) == 1 and "Customer replied" in alerts(fake)[0]  # the team hears of the ticket now
    await athena.ingest(message_event("Hello again?", key="m4"))  # the same wait, as for any ticket
    assert len(alerts(fake)) == 1
