"""Issue #178, ninth review: a customer message older than the case record counts as read only when someone replied to
the customer after it. Notes and run logs push messages out of the newest 30, but they answer nothing."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from typing import Any

from athena.db import Draft, Message, Outbound, now
from athena.tools import UNANSWERED_NOTE, case_read
from test_freescout_mcp_send import open_world  # noqa: F401  (a fixture)
from test_freescout_mcp_ticket import ticket_world
from test_freescout_send_guard import approve, posts
from test_freescout_status_tags import (  # noqa: F401  (fake is a fixture)
    ASK,
    draft_reply,
    fake,
    last_draft,
    read_marker,
)
from test_helpdesk_truth_r10 import build, case_for, conversation, poll, thread


def notes(athena, case_id: str, n: int = 30, size: int = 40) -> None:
    """`n` internal rows on the case, newer than anything on it: run logs, rejected-draft notes, add_note."""
    with athena.db.session() as s:
        for k in range(n):
            s.add(Message(case_id=case_id, direction="internal", author="athena", body=f"note {k} " + "x" * size,
                          created_at=now() + timedelta(seconds=k + 1)))


def rows(athena, case_id: str, *messages: tuple[str, str | None]) -> None:
    """Messages on the case, oldest first, a minute apart and an hour ago."""
    with athena.db.session() as s:
        for k, (direction, ref) in enumerate(messages):
            s.add(Message(case_id=case_id, direction=direction, author="Sam", body=f"{direction} {ref}", connector="helpdesk",
                          external_id=ref, created_at=now() - timedelta(minutes=60 - k)))


def closed(fake) -> bool:
    return posts(fake)[-1].get("status") == "closed" or fake.convs[11]["status"] == "closed"


# ----- the API module --------------------------------------------------------------------------------------------------


def test_thirty_notes_dont_make_an_unanswered_customer_message_read(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=90, mailbox=1)
    athena = build(tmp_path, monkeypatch, bring_in=["1", "2"], allow_close_on_send=True)
    poll(athena)
    case_id = case_for(athena, "11").id
    notes(athena, case_id)
    out = asyncio.run(athena.toolbox.call("get_case", {"case_id": case_id}, ASK))
    got = json.loads(out.content)
    assert "read_marker" not in got and got["ticket_note"] == UNANSWERED_NOTE
    assert case_read(athena, case_id)[2:] == (None, UNANSWERED_NOTE)  # work_case and draft_for record nothing either
    draft_reply(athena, close_ticket=True)
    approve(athena, last_draft(athena))
    assert not closed(fake)


def test_a_long_unanswered_customer_message_pushed_out_by_notes_isnt_read(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=90, mailbox=1)
    fake.convs[11]["threads"][0]["body"] = "word " * 1400 + "PLEASE DO NOT CLOSE, still broken"
    athena = build(tmp_path, monkeypatch, bring_in=["1", "2"], allow_close_on_send=True)
    poll(athena)
    case_id = case_for(athena, "11").id
    notes(athena, case_id)
    assert read_marker(athena, case_id) is None
    draft_reply(athena, close_ticket=True)
    approve(athena, last_draft(athena))
    assert not closed(fake)


def test_notes_too_long_for_one_answer_dont_make_an_unanswered_customer_message_read(tmp_path, monkeypatch, fake):
    """The answer is cut at MAX_RESULT_CHARS, so only some of the newest 30 are shown whole: the older customer message
    still has no reply after it, so there is no marker at all."""
    conversation(fake, 11, minutes_ago=90, mailbox=1)
    athena = build(tmp_path, monkeypatch, bring_in=["1", "2"], allow_close_on_send=True)
    poll(athena)
    case_id = case_for(athena, "11").id
    notes(athena, case_id, size=1500)
    out = asyncio.run(athena.toolbox.call("get_case", {"case_id": case_id}, ASK))  # cut, so not whole JSON
    assert '"read_marker"' not in out.content and UNANSWERED_NOTE in out.content
    draft_reply(athena, close_ticket=True, read_marker=None)
    approve(athena, last_draft(athena))
    assert not closed(fake)


def test_an_older_customer_message_a_teammate_answered_counts_as_read(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=90, mailbox=1)
    thread(fake, 11, "message", minutes_ago=60)
    athena = build(tmp_path, monkeypatch, bring_in=["1", "2"], allow_close_on_send=True)
    poll(athena)
    case_id = case_for(athena, "11").id
    notes(athena, case_id)
    _, older, shown, why = case_read(athena, case_id)
    assert why is None and shown is not None and str(fake.convs[11]["threads"][0]["id"]) in older
    assert read_marker(athena, case_id)  # the close itself, over freescout-mcp below


def test_a_holding_reply_doesnt_answer_an_older_customer_message(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=90, mailbox=1)
    athena = build(tmp_path, monkeypatch, bring_in=["1", "2"], allow_close_on_send=True)
    poll(athena)
    case_id = case_for(athena, "11").id
    d = athena.dispatcher.create_draft(kind="holding", body="We're looking into it.", case_id=case_id, thread_key="hold")
    with athena.db.session() as s:  # sent as dispatch records it: the outbound row and the message share FreeScout's id
        s.get(Draft, d.id).status = "sent"
        s.add(Outbound(draft_id=d.id, idempotency_key="hold-1", connector="helpdesk", status="sent", provider_ref="9001"))
        s.add(Message(case_id=case_id, direction="outbound", author="athena", body=d.body, external_id="9001",
                      created_at=now() - timedelta(minutes=30)))
    notes(athena, case_id)
    assert read_marker(athena, case_id) is None


# ----- freescout-mcp ---------------------------------------------------------------------------------------------------


async def get_case(w) -> dict[str, Any]:
    out = await w.athena.toolbox.call("get_case", {"case_id": w.case_id}, ASK)
    assert not out.is_error, out.content
    return json.loads(out.content)


async def test_over_freescout_mcp_thirty_notes_dont_make_an_unanswered_customer_message_read(open_world):
    w = await ticket_world(open_world)
    rows(w.athena, w.case_id, ("inbound", "70"), ("outbound", "71"), ("inbound", "72"))
    notes(w.athena, w.case_id)
    got = await get_case(w)
    assert "read_marker" not in got and got["ticket_note"] == UNANSWERED_NOTE


async def test_over_freescout_mcp_an_older_customer_message_a_teammate_answered_counts_as_read(open_world):
    w = await ticket_world(open_world)
    rows(w.athena, w.case_id, ("inbound", "70"), ("outbound", "71"), ("inbound", "72"))
    await w.conn.call("teammate_replies", {"conversation_id": 7, "body": "Restarted the server, it's back."})
    [answer] = await w.threads("message")
    with w.athena.db.session() as s:  # as a poll records a teammate's reply: no text, FreeScout's thread id
        s.add(Message(case_id=w.case_id, direction="outbound", author="Dana", body="", connector="helpdesk",
                      external_id=str(answer["thread_id"]), created_at=now() - timedelta(minutes=50)))
    notes(w.athena, w.case_id)
    got = await get_case(w)  # a reply after it is refused ("already answered"); the close is in test_freescout_ticket_review10
    assert got["read_marker"] and "ticket_note" not in got
