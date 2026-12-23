from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from athena.closing import close as close_case
from athena.db import Approval, Case, Draft, Message, Outbound, now
from athena.dispatch import DispatchError

from conftest import message_event


async def _case(athena):
    return (await athena.ingest(message_event())).case_id


async def test_customer_reply_needs_approval(athena, channel):
    athena.config.policy.auto_acknowledge = True
    case_id = await _case(athena)
    d = await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="reply", body="Hello", case_id=case_id))
    assert d.status == "pending"
    with pytest.raises(DispatchError, match="lacks a valid approval"):
        await athena.dispatcher.execute(d.id)
    assert [x.kind for x in channel.sent] == ["ack"]
    assert any(n[1] and n[1]["id"] == d.id for n in channel.notices)  # reviewers were asked


async def test_unauthorized_reviewer_cannot_approve(athena):
    case_id = await _case(athena)
    d = athena.dispatcher.create_draft(kind="reply", body="Hello", case_id=case_id)
    with pytest.raises(DispatchError, match="may not approve L3"):
        await athena.dispatcher.approve(d.id, "junior", revision=d.revision, content_hash=d.content_hash)
    with pytest.raises(DispatchError):
        await athena.dispatcher.approve(d.id, "stranger", revision=d.revision, content_hash=d.content_hash)


async def test_stale_revision_is_rejected(athena):
    case_id = await _case(athena)
    d1 = athena.dispatcher.create_draft(kind="reply", body="v1", case_id=case_id)
    d2 = athena.dispatcher.edit(d1.id, body="v2", editor="agent")
    assert d2.revision == d1.revision + 1
    with pytest.raises(DispatchError, match="superseded"):
        await athena.dispatcher.approve(d1.id, "agent", revision=d1.revision, content_hash=d1.content_hash)
    with pytest.raises(DispatchError, match="stale"):
        await athena.dispatcher.approve(d2.id, "agent", revision=d1.revision, content_hash=d1.content_hash)
    with pytest.raises(DispatchError, match="stale"):
        await athena.dispatcher.approve(d2.id, "agent", revision=d2.revision, content_hash="0" * 64)


async def test_an_approval_must_name_the_hash_the_reviewer_saw(athena, channel):
    athena.config.policy.auto_acknowledge = True
    case_id = await _case(athena)
    d = athena.dispatcher.create_draft(kind="reply", body="Hello", case_id=case_id)
    for shown in ("", d.content_hash[:15], "0" * 16):  # none, too short to mean anything, or another text's
        with pytest.raises(DispatchError, match="stale"):
            await athena.dispatcher.approve(d.id, "agent", revision=d.revision, content_hash=shown)
    assert athena.dispatcher.get(d.id).status == "pending" and [x.kind for x in channel.sent] == ["ack"]
    # Chat buttons and typed commands carry the first 16 characters, which is enough.
    sent = await athena.dispatcher.approve(d.id, "agent", revision=d.revision, content_hash=d.content_hash[:16])
    assert sent.status == "sent"


async def test_approved_message_is_sent_exactly_once(athena, channel):
    case_id = await _case(athena)
    d = athena.dispatcher.create_draft(kind="info_request", body="Which PHP version?", case_id=case_id)
    d = await athena.dispatcher.approve(d.id, "agent", revision=d.revision, content_hash=d.content_hash)
    assert d.status == "sent"
    again = await athena.dispatcher.execute(d.id)  # e.g. a retried webhook or a double click
    assert again.status == "sent"
    assert [x.body for x in channel.sent].count("Which PHP version?") == 1
    with athena.db.session() as s:
        assert s.get(Case, case_id).status == "awaiting_customer"
        assert len(s.scalars(select(Outbound).where(Outbound.draft_id == d.id)).all()) == 1
        assert s.scalars(select(Message).where(Message.direction == "outbound", Message.body == "Which PHP version?")).one()


async def test_failed_delivery_can_retry_but_not_after_approval_expires(athena, channel):
    case_id = await _case(athena)
    d = athena.dispatcher.create_draft(kind="reply", body="Fixed!", case_id=case_id)
    channel.fail_next = True
    with pytest.raises(DispatchError, match="provider timeout"):
        await athena.dispatcher.approve(d.id, "agent", revision=d.revision, content_hash=d.content_hash)
    assert athena.dispatcher.get(d.id).status == "failed"
    with athena.db.session() as s:
        s.scalars(select(Approval).where(Approval.draft_id == d.id)).one().expires_at = now() - timedelta(minutes=1)
    with pytest.raises(DispatchError, match="lacks a valid approval"):
        await athena.dispatcher.execute(d.id)
    with athena.db.session() as s:
        s.scalars(select(Approval).where(Approval.draft_id == d.id)).one().expires_at = now() + timedelta(hours=1)
    out = await athena.dispatcher.execute(d.id)
    assert out.status == "sent" and out.attempts == 2


async def test_restricted_actions_need_two_independent_reviewers(athena):
    ran = []

    async def executor(action, draft):
        ran.append(action)
        return "ok"

    athena.dispatcher.action_executor = executor
    d = athena.dispatcher.create_draft(kind="action", body="Restore backup over production", required_level=5,
                                       action={"tool": "restore", "input": {}}, created_by="athena")
    d = await athena.dispatcher.approve(d.id, "cto", revision=d.revision, content_hash=d.content_hash)
    assert d.status == "pending" and not ran
    with pytest.raises(DispatchError, match="already approved"):
        await athena.dispatcher.approve(d.id, "cto", revision=d.revision, content_hash=d.content_hash)
    d = await athena.dispatcher.approve(d.id, "sec", revision=d.revision, content_hash=d.content_hash)
    assert d.status == "sent" and len(ran) == 1


async def test_rejection_sends_athena_back_with_the_note(athena):
    case_id = await _case(athena)
    with athena.db.session() as s:
        s.get(Case, case_id).needs_attention = False
    d = athena.dispatcher.create_draft(kind="reply", body="Reinstall WordPress", case_id=case_id)
    await athena.dispatcher.reject(d.id, "agent", note="Too drastic; check the plugin first")
    with athena.db.session() as s:
        assert s.get(Case, case_id).needs_attention
        assert s.get(Draft, d.id).status == "rejected"
        assert "Too drastic" in s.scalars(select(Message).where(Message.direction == "internal")).one().body


async def test_no_messages_to_closed_cases(athena):
    case_id = await _case(athena)
    d = athena.dispatcher.create_draft(kind="reply", body="Late reply", case_id=case_id)
    with athena.db.session() as s:
        close_case(s.get(Case, case_id), actor="helpdesk:test", identity=None)
    with pytest.raises(DispatchError, match="closed"):
        await athena.dispatcher.approve(d.id, "agent", revision=d.revision, content_hash=d.content_hash)


async def test_sending_an_answer_withdraws_the_other_waiting_answers(athena, channel):
    """An AI info_request written before a reviewer's reply went out would answer the customer twice, and contradict it."""
    athena.config.policy.auto_acknowledge = True
    case_id = await _case(athena)
    asked = athena.dispatcher.create_draft(kind="info_request", body="Could you send ssh -vvv?", case_id=case_id)
    action = athena.dispatcher.create_draft(kind="action", body="restart", case_id=case_id, action={"tool": "noop"})
    reply = athena.dispatcher.create_draft(kind="reply", body="Add the key under Server > SSH Keys.", case_id=case_id)
    sent = await athena.dispatcher.approve(reply.id, "agent", revision=reply.revision, content_hash=reply.content_hash)
    assert sent.status == "sent"
    assert athena.dispatcher.get(asked.id).status == "superseded"
    assert athena.dispatcher.get(action.id).status == "pending"  # not an answer to the customer: left alone
    with pytest.raises(DispatchError):
        await athena.dispatcher.approve(asked.id, "agent", revision=asked.revision, content_hash=asked.content_hash)
    assert [x.kind for x in channel.sent] == ["ack", "reply"]
    with athena.db.session() as s:
        notes = s.scalars(select(Message.body).where(Message.case_id == case_id, Message.direction == "internal")).all()
    assert any(asked.id in n and "Nothing was sent" in n for n in notes)
    with athena.db.session() as s:
        assert not (s.get(Case, case_id).meta or {}).get("awaiting_approval")  # nothing waits any more


async def test_an_answer_written_while_another_is_on_its_way_stays(athena, channel, monkeypatch):
    """The customer wrote again while the reply was being delivered: the draft for that newer message is not stale."""
    case_id = await _case(athena)
    reply = athena.dispatcher.create_draft(kind="reply", body="First answer.", case_id=case_id)
    newer: list[str] = []
    deliver = channel.deliver

    async def slow(d):
        newer.append(athena.dispatcher.create_draft(kind="info_request", body="About your new message...", case_id=case_id).id)
        return await deliver(d)

    monkeypatch.setattr(channel, "deliver", slow)
    await athena.dispatcher.approve(reply.id, "agent", revision=reply.revision, content_hash=reply.content_hash)
    assert athena.dispatcher.get(newer[0]).status == "pending"
    with athena.db.session() as s:
        assert (s.get(Case, case_id).meta or {}).get("awaiting_approval")  # the newer draft still shows as waiting
