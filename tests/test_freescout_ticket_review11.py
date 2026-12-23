"""Issue #178, twelfth review: a reply Athena sent counts as an answer only when Athena knows its own FreeScout thread,
and while something Athena sent sits in FreeScout under a thread it doesn't know, no empty reply counts as a teammate's
answer: a poll can't tell the two apart."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import event, select

import athena.connectors.freescout as fs_mod
from athena.db import Draft, Message, Outbound
from athena.tools import UNANSWERED_NOTE, case_read
from test_freescout_send_guard import approve, world
from test_freescout_status_tags import fake  # noqa: F401  (a fixture)
from test_freescout_ticket_review9 import notes
from test_freescout_ticket_review10 import customer, teammate
from test_helpdesk_truth_r10 import build, case_for, conversation, poll, thread

from conftest import hold_case

T = datetime(2026, 12, 1, 10, 0, 0)


def unanswered(athena, case_id: str) -> bool:
    notes(athena, case_id)  # thirty newer notes: every message above is older than the record
    return case_read(athena, case_id)[3] == UNANSWERED_NOTE


def send(athena, case_id: str, kind: str = "reply", body: str = "We fixed it in 2.4.1.") -> Draft:
    d = athena.dispatcher.create_draft(kind=kind, body=body, case_id=case_id, thread_key=f"{kind}-{body}")
    approve(athena, d)
    with athena.db.session() as s:
        return s.get(Draft, d.id)


def outbound(athena, d: Draft) -> Outbound:
    with athena.db.session() as s:
        return s.scalars(select(Outbound).where(Outbound.draft_id == d.id)).one()


def landed(fake) -> int:
    """The id of the last reply posted on conversation 11."""
    return max(t["id"] for t in fake.convs[11]["threads"] if t["type"] == "message")


def small(tmp_path, monkeypatch, fake, **settings):
    """world(), on an install whose thread ids are still small: the customer's first message is thread 10, so a status
    code taken for a thread id ("201") comes after every thread there is."""
    conversation(fake, 11, minutes_ago=90)
    fake.convs[11]["threads"][0]["id"] = 10
    athena = build(tmp_path, monkeypatch, bring_in=["1", "2"], **settings)
    athena.config.features["helpdesk_send_guard"] = False
    poll(athena)
    fake.calls.clear()
    return athena


def unfindable(monkeypatch) -> None:
    """The reply landed, but Athena can't find it in the conversation afterwards either."""
    monkeypatch.setattr(fs_mod.FreeScout, "posted_since", staticmethod(lambda conv, html, since: None))


# ----- must-fix 1: a send FreeScout didn't name ---------------------------------------------------------------------


def test_a_reply_freescout_didnt_name_is_found_so_a_later_customer_message_stays_unanswered(tmp_path, monkeypatch, fake):
    athena = small(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    case_id = case_for(athena, "11").id
    fake.mode = "no_id"
    d = send(athena, case_id)
    assert outbound(athena, d).provider_ref == str(landed(fake)) and d.meta.get("thread_known") and d.meta.get("emailed")
    fake.mode = None
    thread(fake, 11, "customer", minutes_ago=0)  # the customer writes again, after the reply: nobody answered that
    poll(athena)
    assert unanswered(athena, case_id)


def test_a_reply_freescout_didnt_name_and_athena_cant_find_answers_nothing(tmp_path, monkeypatch, fake):
    athena = small(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    case_id = case_for(athena, "11").id
    unfindable(monkeypatch)
    fake.mode = "no_id"
    d = send(athena, case_id)
    assert outbound(athena, d).provider_ref == "201" and not d.meta.get("thread_known")  # as before: the answer's status
    fake.mode = None
    thread(fake, 11, "customer", minutes_ago=0)
    poll(athena)
    assert unanswered(athena, case_id)


@pytest.mark.parametrize("kind", ["ack", "followup", "survey"])
def test_a_send_that_isnt_an_answer_freescout_didnt_name_is_found_and_never_read_as_a_teammates(tmp_path, monkeypatch, fake, kind):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    case_id = case_for(athena, "11").id
    fake.mode = "no_id"
    d = send(athena, case_id, kind=kind, body="We're looking into it.")
    assert outbound(athena, d).provider_ref == str(landed(fake))
    fake.mode = None
    poll(athena)
    assert unanswered(athena, case_id)


@pytest.mark.parametrize("kind", ["ack", "followup", "survey"])
def test_a_send_that_isnt_an_answer_athena_cant_place_makes_no_empty_reply_an_answer(tmp_path, monkeypatch, fake, kind):
    """FreeScout didn't name it and Athena can't find it: the next poll records it like a teammate's reply."""
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    case_id = case_for(athena, "11").id
    unfindable(monkeypatch)
    fake.mode = "no_id"
    send(athena, case_id, kind=kind, body="We're looking into it.")
    fake.mode = None
    poll(athena)
    with athena.db.session() as s:
        assert s.scalars(select(Message).where(Message.case_id == case_id, Message.external_id == str(landed(fake)))).first()
    assert unanswered(athena, case_id)


def test_with_closing_and_tags_off_a_send_freescout_didnt_name_is_stored_as_before(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake)
    case_id = case_for(athena, "11").id

    def reads() -> int:
        return len([r for r in fake.calls if r.method == "GET" and r.url.path.endswith("/conversations/11")])

    send(athena, case_id, body="First.")
    named = reads()
    fake.calls.clear()
    fake.mode = "no_id"
    d = send(athena, case_id)
    assert outbound(athena, d).provider_ref == "201" and not d.meta.get("thread_known")
    assert reads() == named  # no extra read to look for it


def test_a_reply_found_after_its_answer_was_lost_records_its_thread(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, guard=True, allow_close_on_send=True)
    case_id = case_for(athena, "11").id
    fake.mode = "late"
    d = send(athena, case_id)
    assert outbound(athena, d).provider_ref == str(landed(fake))
    assert d.meta.get("emailed") and d.meta.get("thread_known")


def test_an_acknowledgment_never_confirmed_that_landed_makes_no_empty_reply_an_answer(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, guard=True, allow_close_on_send=True)
    case_id = case_for(athena, "11").id
    unfindable(monkeypatch)
    fake.mode = "late"
    d = athena.dispatcher.create_draft(kind="ack", body="We're looking into it.", case_id=case_id, thread_key="h")
    with pytest.raises(Exception, match="not confirmed"):
        approve(athena, d)
    assert outbound(athena, d).status == "unknown"
    fake.mode = None
    poll(athena)  # the acknowledgment is in FreeScout: a poll records it as a reply with no text
    assert unanswered(athena, case_id)


# ----- should-fix 2: odd ids and equal ids -------------------------------------------------------------------------


@pytest.mark.parametrize("ref", ["²", "١٢", "1.5", " 12"])
def test_a_thread_id_that_isnt_plain_digits_cant_be_placed_and_reading_never_fails(athena, ref):
    case_id = hold_case(athena, "helpdesk", "11")
    customer(athena, case_id, ref, T)
    teammate(athena, case_id, "500", T + timedelta(hours=1))
    assert unanswered(athena, case_id)


@pytest.mark.parametrize("ref", ["²", "١٢"])
def test_an_answer_whose_id_isnt_plain_digits_counts_for_nothing(athena, ref):
    case_id = hold_case(athena, "helpdesk", "11")
    customer(athena, case_id, "101", T)
    teammate(athena, case_id, ref, T + timedelta(hours=1))
    assert unanswered(athena, case_id)


def test_a_customer_message_with_the_answers_own_id_counts_as_unanswered(athena):
    case_id = hold_case(athena, "helpdesk", "11")
    customer(athena, case_id, "101", T)
    teammate(athena, case_id, "101", T + timedelta(minutes=1))
    assert unanswered(athena, case_id)


# ----- no query when nothing lies outside the record ------------------------------------------------------------------


def test_with_more_than_thirty_rows_and_no_older_customer_message_neither_query_runs(athena):
    case_id = hold_case(athena, "helpdesk", "11")
    for k in range(5):
        teammate(athena, case_id, str(100 + k), T + timedelta(minutes=k))
    notes(athena, case_id, n=29)
    customer(athena, case_id, "200", datetime.now() + timedelta(hours=1))  # the newest row
    said: list[str] = []
    event.listen(athena.db.engine, "before_cursor_execute", lambda *a: said.append(a[2].lower()))
    assert case_read(athena, case_id)[3] is None
    assert not [q for q in said if "from outbound" in q or "coalesce" in q]


# ----- noted: the feedback flow's own rows ----------------------------------------------------------------------------


@pytest.mark.parametrize("author, body", [("customer (survey)", "Rated 5/5"), ("customer", "STOP")])
def test_a_rating_or_a_review_opt_out_needs_no_answer(athena, author, body):
    case_id = hold_case(athena, "helpdesk", "11")
    customer(athena, case_id, "101", T)
    teammate(athena, case_id, "102", T + timedelta(minutes=1))
    with athena.db.session() as s:  # as feedback/service.py writes them: no connector, no thread id
        s.add(Message(case_id=case_id, direction="inbound", author=author, body=body, created_at=T + timedelta(minutes=2)))
    assert not unanswered(athena, case_id)


def test_a_customer_message_from_outside_the_helpdesk_still_needs_an_answer(athena):
    case_id = hold_case(athena, "helpdesk", "11")
    customer(athena, case_id, "101", T)
    teammate(athena, case_id, "102", T + timedelta(minutes=1))
    with athena.db.session() as s:
        s.add(Message(case_id=case_id, direction="inbound", author="voice caller", body="Call me back",
                      created_at=T + timedelta(minutes=2)))
    assert unanswered(athena, case_id)
