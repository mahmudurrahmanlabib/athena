"""Round 10 (helpdesk.py): Athena keeps the state of a FreeScout conversation, not its text.

Replies the team makes in FreeScout, and status and owner changes there, come into Athena as events without text. The
customer is never answered twice: a draft for something a teammate already answered is set aside, refused at send time
(also when the poll hasn't seen the reply yet), and auto-send leaves it alone. `athena sync helpdesk` records what
Athena missed, and its dry run changes nothing.

FreeScout is faked at the HTTP level by test_freescout_scope_r6.FakeFreeScout, with threads shaped like the live API's
(type, state, createdBy, createdAt).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select

from athena import autosend
from athena.db import Case, Draft, Event, Message, now
from athena.dispatch import DispatchError
from athena.events import InboundEvent
from athena.helpdesk import ATHENA, parse_time, status_after
from athena.helpdesk_sync import sync
from test_approvals_e2e_r9 import posted_replies, signed_in
from test_freescout_scope_r6 import build as build_r6
from test_freescout_scope_r6 import cases_by_ref, connect_own_freescout, fake, poll  # noqa: F401  (fake is a fixture)


def build(tmp_path, monkeypatch, **settings: Any):
    """Round 6's world, with the automatic acknowledgment off as on the live site (it would count as a first response)."""
    athena = build_r6(tmp_path, monkeypatch, **settings)
    athena.config.policy.auto_acknowledge = False
    return athena


def at(minutes_ago: float) -> str:
    return (now() - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def conversation(fake, cid: int, *, minutes_ago: float = 60, mailbox: int = 1, subject: str = "Export is broken") -> None:
    """A FreeScout conversation whose customer wrote `minutes_ago`."""
    fake.add(cid, mailbox, subject)
    fake.convs[cid]["threads"][0].update(createdAt=at(minutes_ago), state="published",
                                         createdBy={"id": 500 + cid, "type": "customer"})


def thread(fake, cid: int, kind: str, *, minutes_ago: float, user: int = 7, state: str = "published",
           thread_id: int | None = None, first: str = "Sam", email: str = "sam@example.com") -> int:
    """Something happening in FreeScout: a customer message, a teammate's reply, a note, a draft or a status line."""
    conv = fake.convs[cid]
    tid = thread_id or max(t["id"] for t in conv["threads"]) + 1
    who = ({"id": 500 + cid, "type": "customer"} if kind == "customer"
           else {"id": user, "type": "user", "firstName": first, "lastName": "Teammate", "email": email})
    conv["threads"].append({"id": tid, "type": kind, "state": state, "createdBy": who, "createdAt": at(minutes_ago),
                            "body": "(text Athena must not keep)"})
    conv["updatedAt"] = fake.stamp()
    return tid


def set_status(fake, cid: int, status: str, **fields: Any) -> None:
    fake.convs[cid].update(status=status, updatedAt=fake.stamp(), **fields)


def case_for(athena, ref: str) -> Case:
    return cases_by_ref(athena)[ref]


def messages(athena, case_id: str) -> list[Message]:
    with athena.db.session() as s:
        return list(s.scalars(select(Message).where(Message.case_id == case_id).order_by(Message.created_at)))


def internal_cases(athena) -> int:
    with athena.db.session() as s:
        return s.scalar(select(func.count()).select_from(Case).where(Case.kind == "internal")) or 0


# ----- the connector: which threads are replies ----------------------------------------------------------------------


def test_only_published_replies_by_a_user_count_and_never_carry_text(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=90)
    reply = thread(fake, 11, "message", minutes_ago=80)
    note = thread(fake, 11, "note", minutes_ago=70)
    thread(fake, 11, "lineitem", minutes_ago=65)
    thread(fake, 11, "message", minutes_ago=60, state="draft")  # a teammate's unsent draft
    later = thread(fake, 11, "customer", minutes_ago=50)
    athena = build(tmp_path, monkeypatch)
    conn = athena.connectors.get("freescout")
    conv = {**fake.head(fake.convs[11]), "_embedded": {"threads": fake.convs[11]["threads"]}}
    events = conn.conversation_events(conv, {}, {})
    assert [(e.event_type, e.payload.get("external_message_id")) for e in events] == [
        ("case.message.received", "1101"), ("case.reply.sent", str(reply)), ("case.message.received", str(later)),
        ("case.note.added", str(note)), ("case.status.changed", None)]  # notes keep their text and come last (issue #87)
    sent = events[1].payload
    assert "body" not in sent and sent["by"] == {"external_user_id": "7", "name": "Sam Teammate", "email": "sam@example.com"}
    status = events[-1].payload
    assert status["number"] == 11 and status["status"] == "active"
    assert parse_time(status["waiting_since"]) == parse_time(fake.convs[11]["threads"][-1]["createdAt"])  # waits since 50 min


def test_a_poll_records_the_teams_reply_without_its_text(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=90)
    athena = build(tmp_path, monkeypatch)
    assert poll(athena) == 1
    case = case_for(athena, "11")
    assert case.waiting_since is not None and case.first_response_at is None and case.external_number == "11"
    reply = thread(fake, 11, "message", minutes_ago=5, email="sam@elsewhere.example")
    thread(fake, 11, "note", minutes_ago=4)
    poll(athena)
    case = case_for(athena, "11")
    assert case.first_response_at is not None and case.waiting_since is None and case.needs_attention is False
    assert case.last_reply_by == "Sam Teammate"  # FreeScout user 7 isn't anyone in Athena: their FreeScout name
    out = [m for m in messages(athena, case.id) if m.direction == "outbound"]
    assert [(m.author, m.body, m.external_id) for m in out] == [("Sam Teammate", "", str(reply))]
    assert internal_cases(athena) == 0
    assert poll(athena) == 0  # nothing new: recorded once


def test_the_reply_is_put_to_the_athena_person_who_connected_that_freescout_user(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=90)
    athena = build(tmp_path, monkeypatch)
    connect_own_freescout(athena, "sam", [1])  # FreeScout user 7 is Sam
    poll(athena)
    thread(fake, 11, "message", minutes_ago=5, user=7)
    set_status(fake, 11, "pending", assignee={"id": 7, "firstName": "Sam", "email": "sam@example.com"})
    poll(athena)
    case = case_for(athena, "11")
    assert (case.last_reply_by, case.assignee, case.status) == ("sam", "sam", "awaiting_customer")


def test_a_teammate_found_only_by_email_is_matched_too(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=90)
    athena = build(tmp_path, monkeypatch)
    poll(athena)
    thread(fake, 11, "message", minutes_ago=5, user=42, first="Tom", email="tom@example.com")
    poll(athena)
    assert case_for(athena, "11").last_reply_by == "tom"


def test_the_reply_answers_only_what_came_before_it(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=90)
    thread(fake, 11, "message", minutes_ago=80)
    athena = build(tmp_path, monkeypatch)
    poll(athena)
    case = case_for(athena, "11")
    assert case.waiting_since is None and case.first_response_at is not None  # answered before Athena first looked
    thread(fake, 11, "customer", minutes_ago=10)
    poll(athena)
    case = case_for(athena, "11")
    assert case.needs_attention is True and case.waiting_since is not None
    assert abs((case.waiting_since - parse_time(at(10))).total_seconds()) < 5  # waits since their new message


# ----- status and owner -----------------------------------------------------------------------------------------------


def test_closed_in_freescout_closes_the_case_and_the_customer_reopens_it(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=90)
    athena = build(tmp_path, monkeypatch)
    poll(athena)
    d = athena.dispatcher.create_draft(kind="reply", body="Try 2.4.1", case_id=case_for(athena, "11").id)
    thread(fake, 11, "message", minutes_ago=3)
    set_status(fake, 11, "closed", closedAt=at(2))
    poll(athena)  # a closed conversation Athena has a case for is still read
    case = case_for(athena, "11")
    assert case.status == "closed" and case.closed_at is not None and case.waiting_since is None
    assert athena.dispatcher.get(d.id).status == "superseded"
    thread(fake, 11, "customer", minutes_ago=1)
    set_status(fake, 11, "active")
    poll(athena)
    case = case_for(athena, "11")
    assert case.status == "investigating" and case.waiting_since is not None and case.needs_attention is True


def test_closed_history_athena_never_had_is_not_brought_in(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=90)
    athena = build(tmp_path, monkeypatch)
    poll(athena)
    conversation(fake, 12, minutes_ago=30, subject="Old one")
    thread(fake, 12, "message", minutes_ago=20)
    set_status(fake, 12, "closed", closedAt=at(10))
    fake.calls.clear()
    poll(athena)
    assert "12" not in cases_by_ref(athena) and "12" not in fake.reads()
    assert {r.url.params.get("status") for r in fake.listed(1)} == {"active,pending,closed"}  # after the first poll


def test_helpdesk_events_for_a_conversation_athena_doesnt_have_open_nothing(tmp_path, monkeypatch, fake):
    athena = build(tmp_path, monkeypatch)
    for ev in (InboundEvent(event_type="case.reply.sent", source="freescout", idempotency_key="reply:1",
                            payload={"thread_ref": "999", "external_message_id": "1", "at": at(1), "by": {}}),
               InboundEvent(event_type="case.status.changed", source="freescout", idempotency_key="status:999:x",
                            payload={"thread_ref": "999", "status": "closed", "assignee": None, "number": 999})):
        result = asyncio.run(athena.ingest(ev))
        assert result.case_id is None and not result.created
    with athena.db.session() as s:
        assert s.scalar(select(func.count()).select_from(Case)) == 0


def test_status_mapping():
    assert status_after("investigating", "closed") == "closed"
    assert status_after("closed", "closed") is None
    assert status_after("investigating", "pending") == "awaiting_customer"
    assert status_after("awaiting_customer", "pending") is None
    assert status_after("closed", "active") == "investigating"
    assert status_after("investigating", "active") is None
    assert status_after("new", "spam") == "closed"


# ----- never answer twice ----------------------------------------------------------------------------------------------


def test_athenas_own_reply_is_not_counted_as_the_teams(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=90)
    athena = build(tmp_path, monkeypatch)
    poll(athena)
    case = case_for(athena, "11")
    d = athena.dispatcher.create_draft(kind="reply", body="Fixed in 2.4.1.", case_id=case.id)
    asyncio.run(athena.dispatcher.approve(d.id, "lou", revision=1, content_hash=d.content_hash))
    assert athena.dispatcher.get(d.id).status == "sent"
    thread(fake, 11, "message", minutes_ago=0.1, user=4, thread_id=9001)  # FreeScout shows Athena's post (Resource-ID 9001)
    poll(athena)
    case = case_for(athena, "11")
    assert case.last_reply_by == ATHENA and case.waiting_since is None
    out = [m for m in messages(athena, case.id) if m.direction == "outbound"]
    assert [(m.body, m.external_id) for m in out] == [("Fixed in 2.4.1.", "9001")]  # Athena's own, recorded once


def test_a_reply_seen_by_the_poll_sets_athenas_draft_aside(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=90)
    athena = build(tmp_path, monkeypatch)
    poll(athena)
    d = athena.dispatcher.create_draft(kind="reply", body="Try 2.4.1", case_id=case_for(athena, "11").id)
    thread(fake, 11, "message", minutes_ago=1)
    poll(athena)
    assert athena.dispatcher.get(d.id).status == "superseded"
    fake.calls.clear()
    with pytest.raises(DispatchError):
        asyncio.run(athena.dispatcher.approve(d.id, "lou", revision=1, content_hash=d.content_hash))
    assert posted_replies(fake) == []


def test_approving_after_a_reply_the_poll_hasnt_seen_sends_nothing(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=90)
    athena = build(tmp_path, monkeypatch)
    poll(athena)
    fake.calls.clear()
    d = athena.dispatcher.create_draft(kind="reply", body="Try 2.4.1", case_id=case_for(athena, "11").id)
    thread(fake, 11, "message", minutes_ago=0.5)  # a teammate answered a moment ago; no poll since
    sam = signed_in(athena, "sam@example.com")
    try:
        r = sam.post(f"/api/drafts/{d.id}/approve", json={"revision": 1, "content_hash": d.content_hash})
        assert r.status_code in (409, 422), r.text
        assert "already answered" in r.json()["detail"]
    finally:
        sam.__exit__(None, None, None)
    assert posted_replies(fake) == []
    assert athena.dispatcher.get(d.id).status == "superseded"
    with athena.db.session() as s:
        assert s.scalar(select(func.count()).select_from(Event).where(Event.event_type == "case.reply.sent")) == 0


def test_auto_send_leaves_alone_what_a_teammate_answered(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=90)
    athena = build(tmp_path, monkeypatch)
    athena.config.features["auto_send"] = True
    poll(athena)
    case = case_for(athena, "11")
    d = athena.dispatcher.create_draft(kind="reply", body="Try 2.4.1", case_id=case.id)
    with athena.db.session() as s:  # a reply recorded after the draft was written, before it was set aside
        s.add(Message(case_id=case.id, direction="outbound", author="Sam", body="", connector="freescout",
                      external_id="77", created_at=now()))
    with athena.db.session() as s:
        draft = s.get(Draft, d.id)
        verdict = autosend.evaluate(athena.db, draft, s.get(Case, case.id), config=athena.config,
                                    identity=athena.dispatcher.identity)
    assert verdict.reason == "answered_in_helpdesk"


# ----- athena sync helpdesk --------------------------------------------------------------------------------------------


def test_sync_dry_run_changes_nothing_and_the_real_run_records_what_was_missed(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=90)
    conversation(fake, 12, minutes_ago=80, subject="Other")
    athena = build(tmp_path, monkeypatch)
    poll(athena)
    before = {ref: (c.first_response_at, c.status, c.waiting_since) for ref, c in cases_by_ref(athena).items()}
    with athena.db.session() as s:
        events_before = s.scalar(select(func.count()).select_from(Event))
    # Answered and set to pending in FreeScout, without the conversation's update time moving (a missed poll).
    fake.convs[11]["threads"].append({"id": 1150, "type": "message", "state": "published", "createdAt": at(30),
                                      "createdBy": {"id": 7, "type": "user", "firstName": "Sam"}, "body": "x"})
    fake.convs[11]["status"] = "pending"

    dry = asyncio.run(sync(athena, dry_run=True, pace=0))
    assert (dry.checked, dry.changed) == (2, 1)
    [change] = dry.cases
    assert change.replies == 1 and change.first_response and change.status == ("new", "awaiting_customer")
    assert {ref: (c.first_response_at, c.status, c.waiting_since) for ref, c in cases_by_ref(athena).items()} == before
    with athena.db.session() as s:
        assert s.scalar(select(func.count()).select_from(Event)) == events_before

    real = asyncio.run(sync(athena, pace=0))
    assert real.changed == 1
    case = case_for(athena, "11")
    assert case.first_response_at is not None and case.status == "awaiting_customer" and case.waiting_since is None
    assert asyncio.run(sync(athena, pace=0)).changed == 0  # nothing left to correct


def test_sync_reports_a_conversation_freescout_no_longer_has(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=90)
    athena = build(tmp_path, monkeypatch)
    poll(athena)
    del fake.convs[11]
    result = asyncio.run(sync(athena, pace=0))
    assert (result.checked, result.gone, result.changed) == (1, 1, 0)


def test_migration_starts_open_cases_waiting_since_the_customers_last_message(tmp_path, monkeypatch, fake):
    from athena.migrations import discover

    conversation(fake, 11, minutes_ago=90)
    athena = build(tmp_path, monkeypatch)
    poll(athena)
    with athena.db.session() as s:
        c = s.get(Case, case_for(athena, "11").id)
        c.waiting_since, written = None, c.last_inbound_at
    [m] = [m for m in discover() if m.id.startswith("1101_")]
    m.upgrade(athena.db.engine)
    m.upgrade(athena.db.engine)  # safe to run twice
    assert case_for(athena, "11").waiting_since == written


def test_parse_time_reads_helpdesk_timestamps_as_naive_utc():
    assert parse_time("2026-11-18T12:46:26Z") == datetime(2026, 11, 18, 12, 46, 26)
    assert parse_time("2026-11-18T18:46:26+06:00") == datetime(2026, 11, 18, 12, 46, 26)
    assert parse_time("Oct 29, 2026 08:00") is None and parse_time(None) is None


def test_the_case_snapshot_says_a_teammate_replied_without_pretending_to_know_what(tmp_path, monkeypatch, fake):
    from athena.tools import TEAM_REPLY_NOTE, case_snapshot

    conversation(fake, 11, minutes_ago=90)
    athena = build(tmp_path, monkeypatch)
    poll(athena)
    thread(fake, 11, "message", minutes_ago=5)
    poll(athena)
    snap = case_snapshot(athena, case_for(athena, "11").id)
    assert snap["case"]["number"] == "11" and snap["case"]["waiting_since"] is None
    assert TEAM_REPLY_NOTE in [m["body"] for m in snap["messages_newest_first"]]
