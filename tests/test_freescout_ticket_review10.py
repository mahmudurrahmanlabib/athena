"""Issue #178, eleventh review: whether a customer message older than the case record was answered goes by FreeScout's
own thread ids, never by the times Athena stored, and only a real answer counts: a teammate's reply read from the
helpdesk, or an answer Athena emailed to the customer."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import event

from athena.db import Draft, Message, Outbound
from athena.tools import UNANSWERED_NOTE, case_read
from test_freescout_mcp_send import open_world  # noqa: F401  (a fixture)
from test_freescout_mcp_ticket import record, ticket_world
from test_freescout_send_guard import world
from test_freescout_status_tags import ASK, fake  # noqa: F401  (fake is a fixture)
from test_freescout_ticket_review9 import get_case, notes
from test_helpdesk_truth_r10 import case_for

from conftest import hold_case

T = datetime(2026, 12, 1, 10, 0, 0)


def customer(athena, case_id: str, ref: str | None, at: datetime) -> None:
    with athena.db.session() as s:
        s.add(Message(case_id=case_id, direction="inbound", author="Sam", body=f"customer {ref}", connector="helpdesk",
                      external_id=ref, created_at=at))


def teammate(athena, case_id: str, ref: str, at: datetime) -> None:
    """A teammate's reply as a poll records it: outbound, no text, FreeScout's thread id."""
    with athena.db.session() as s:
        s.add(Message(case_id=case_id, direction="outbound", author="Dana", body="", connector="helpdesk", external_id=ref,
                      created_at=at))


def sent(athena, case_id: str, ref: str | None, at: datetime, kind: str = "reply", emailed: bool = True) -> None:
    """A draft Athena delivered, as dispatch records it: the draft, its outbound row and the message share the ref."""
    with athena.db.session() as s:
        d = Draft(case_id=case_id, thread_key=f"{kind}-{ref}-{at.timestamp()}", kind=kind, body="We fixed it.", content_hash="x",
                  connector="helpdesk", status="sent", meta={"thread_known": True, **({"emailed": True} if emailed else {})})
        s.add(d)
        s.flush()
        s.add(Outbound(draft_id=d.id, idempotency_key=f"{d.id}:r1", connector="helpdesk", status="sent", provider_ref=ref))
        s.add(Message(case_id=case_id, direction="outbound", author="athena (agent)", body=d.body, connector="helpdesk",
                      external_id=ref, created_at=at))


def unanswered(athena, case_id: str) -> bool:
    notes(athena, case_id)  # thirty newer notes: every message above is older than the record
    return case_read(athena, case_id)[3] == UNANSWERED_NOTE


# ----- item 1: "after" is FreeScout's thread order, not Athena's clock -------------------------------------------------


def test_a_customer_message_stored_a_moment_before_athenas_reply_but_written_after_it_is_unanswered(athena):
    """Athena's reply (thread 100) is stored with microseconds, the customer's next message (101) with FreeScout's whole
    second: 101 looks older, but FreeScout says it came after."""
    case_id = hold_case(athena, "helpdesk", "11")
    customer(athena, case_id, "99", T - timedelta(minutes=5))
    sent(athena, case_id, "100", T + timedelta(milliseconds=200))
    customer(athena, case_id, "101", T)
    assert unanswered(athena, case_id)


def test_a_customer_message_after_a_teammate_reply_from_a_fast_freescout_clock_is_unanswered(athena):
    """FreeScout's clock runs 30 s ahead: the teammate's reply (100) keeps FreeScout's time, the customer's later
    message (101) is clamped to Athena's."""
    case_id = hold_case(athena, "helpdesk", "11")
    teammate(athena, case_id, "100", T + timedelta(seconds=30))
    customer(athena, case_id, "101", T + timedelta(seconds=10))
    assert unanswered(athena, case_id)


def test_a_teammate_reply_read_late_doesnt_answer_the_customer_message_after_it(athena):
    """freescout-mcp: teammate thread 71 is picked up an hour late, so it is stored after customer thread 72."""
    case_id = hold_case(athena, "helpdesk", "7")
    customer(athena, case_id, "70", T)
    customer(athena, case_id, "72", T + timedelta(minutes=10))
    teammate(athena, case_id, "71", T + timedelta(hours=1))
    assert unanswered(athena, case_id)


def test_a_teammate_reply_with_a_later_thread_id_answers_even_when_stored_earlier(athena):
    case_id = hold_case(athena, "helpdesk", "11")
    customer(athena, case_id, "101", T)
    teammate(athena, case_id, "102", T - timedelta(seconds=30))
    assert not unanswered(athena, case_id)


def test_a_customer_message_without_a_thread_id_counts_as_unanswered(athena):
    case_id = hold_case(athena, "helpdesk", "11")
    customer(athena, case_id, None, T)
    teammate(athena, case_id, "500", T + timedelta(hours=1))
    assert unanswered(athena, case_id)


@pytest.mark.parametrize("ref", [None, "", "sent-1"])
def test_a_reply_without_a_thread_id_never_answers(athena, ref):
    case_id = hold_case(athena, "helpdesk", "11")
    customer(athena, case_id, "101", T)
    sent(athena, case_id, ref, T + timedelta(hours=1))
    assert unanswered(athena, case_id)


# ----- item 2: only a real answer counts ----------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["reply", "info_request", "resolution", "community_reply"])
def test_an_answer_athena_emailed_after_the_customer_message_answers_it(athena, kind):
    case_id = hold_case(athena, "helpdesk", "11")
    customer(athena, case_id, "101", T)
    sent(athena, case_id, "102", T + timedelta(minutes=1), kind=kind)
    assert not unanswered(athena, case_id)


@pytest.mark.parametrize("kind", ["survey", "review_invite", "followup", "ack", "holding"])
def test_what_athena_sends_that_isnt_an_answer_doesnt_answer(athena, kind):
    case_id = hold_case(athena, "helpdesk", "11")
    customer(athena, case_id, "101", T)
    sent(athena, case_id, "102", T + timedelta(minutes=1), kind=kind)
    assert unanswered(athena, case_id)


@pytest.mark.parametrize("ref", [None, ""])
@pytest.mark.parametrize("kind", ["ack", "holding"])
def test_an_acknowledgment_recorded_without_a_thread_id_doesnt_answer(athena, kind, ref):
    case_id = hold_case(athena, "helpdesk", "11")
    customer(athena, case_id, "101", T)
    sent(athena, case_id, ref, T + timedelta(minutes=1), kind=kind)
    assert unanswered(athena, case_id)


def test_a_reply_athena_handed_over_but_never_emailed_doesnt_answer(athena):
    case_id = hold_case(athena, "helpdesk", "11")
    customer(athena, case_id, "101", T)
    sent(athena, case_id, "102", T + timedelta(minutes=1), emailed=False)
    assert unanswered(athena, case_id)


async def test_over_freescout_mcp_a_reply_saved_as_a_freescout_draft_doesnt_answer(open_world):
    """send_replies is off: the approved reply is saved as FreeScout draft thread for an agent to send. It is recorded as
    delivered, but the customer has it only once someone sends it."""
    w = await ticket_world(open_world, tools="save_draft,add_note", send_replies=False)
    customer(w.athena, w.case_id, "70", T)
    teammate(w.athena, w.case_id, "71", T + timedelta(minutes=10))
    customer(w.athena, w.case_id, "72", T + timedelta(minutes=20))
    d = w.draft("We fixed it in 2.4.1.")
    assert (await w.approve(d)).status == "sent" and int(w.outbound(d).provider_ref) > 72
    assert await w.threads("draft") and await w.calls("send_reply") == 0
    notes(w.athena, w.case_id)
    assert case_read(w.athena, w.case_id)[3] == UNANSWERED_NOTE


async def test_over_freescout_mcp_a_reply_athena_emailed_answers_and_the_ticket_closes(open_world):
    w = await ticket_world(open_world)
    customer(w.athena, w.case_id, "70", T)
    teammate(w.athena, w.case_id, "71", T + timedelta(minutes=10))
    customer(w.athena, w.case_id, "72", T + timedelta(minutes=20))
    assert (await w.approve(w.draft("Looking into it now."))).status == "sent"
    notes(w.athena, w.case_id)
    got = await get_case(w)
    assert got["read_marker"] and "ticket_note" not in got
    out = await w.athena.toolbox.call("draft_reply", {"case_id": w.case_id, "body": "Fixed in 2.4.1.", "close_ticket": True,
                                                      "read_marker": got["read_marker"]}, ASK)
    assert not out.is_error, out.content
    await w.approve(w.athena.dispatcher.pending()[-1])
    assert (await record(w))["status"]["7"] == "closed"


def test_dispatch_records_that_a_freescout_reply_was_emailed(tmp_path, monkeypatch, fake):
    from test_freescout_send_guard import approve

    athena = world(tmp_path, monkeypatch, fake)
    case_id = case_for(athena, "11").id
    d = athena.dispatcher.create_draft(kind="reply", body="Fixed in 2.4.1.", case_id=case_id, thread_key="r")
    approve(athena, d)
    with athena.db.session() as s:
        assert s.get(Draft, d.id).status == "sent" and s.get(Draft, d.id).meta.get("emailed") is True


# ----- item 3: no extra query when nothing lies outside the record ----------------------------------------------------


def statements(athena) -> list[str]:
    said: list[str] = []
    event.listen(athena.db.engine, "before_cursor_execute", lambda *a: said.append(a[2]))
    return said


def test_reading_a_case_with_no_customer_message_outside_the_record_asks_nothing_more(athena):
    case_id = hold_case(athena, "helpdesk", "11")
    customer(athena, case_id, "101", T)
    teammate(athena, case_id, "102", T + timedelta(minutes=1))
    said = statements(athena)
    assert case_read(athena, case_id)[3] is None
    assert not [q for q in said if "outbound" in q.lower().split("from", 1)[-1]]


def test_with_closing_off_an_unanswered_older_message_leaves_get_case_as_before(tmp_path, monkeypatch, fake):
    from athena import product_voice
    from athena.tools import case_snapshot

    athena = world(tmp_path, monkeypatch, fake)
    case_id = case_for(athena, "11").id
    notes(athena, case_id)
    assert case_read(athena, case_id)[3] == UNANSWERED_NOTE
    got: dict[str, Any] = json.loads(asyncio.run(athena.toolbox.call("get_case", {"case_id": case_id}, ASK)).content)
    record_ = case_snapshot(athena, case_id)
    voice = product_voice.for_case(athena, record_["case"])
    assert "ticket_note" not in got and "read_marker" not in got
    assert got == json.loads(json.dumps({**record_, "product_voice": voice} if voice else record_, default=str))
