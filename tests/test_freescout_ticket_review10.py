"""Issue #178: when a customer message lies outside the newest 30 rows of the case record, nothing read from that record
may close the ticket, whatever came after it. Older rows that aren't the customer's (notes, run logs, timeline lines,
replies) don't block."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import event

from athena.db import Draft, Message, Outbound
from athena.tools import case_read
from test_freescout_mcp_send import open_world  # noqa: F401  (a fixture)
from test_freescout_mcp_ticket import record, ticket_world
from test_freescout_send_guard import world
from test_freescout_status_tags import ASK, fake  # noqa: F401  (fake is a fixture)
from test_freescout_ticket_review9 import get_case, notes
from test_helpdesk_truth_r10 import case_for

from conftest import hold_case

T = datetime(2026, 12, 1, 10, 0, 0)  # before every row notes() writes (those are stamped with Athena's own clock, now())


def customer(athena, case_id: str, ref: str | None, at: datetime, *, author: str = "Sam", connector: str | None = "helpdesk") -> None:
    with athena.db.session() as s:
        s.add(Message(case_id=case_id, direction="inbound", author=author, body=f"customer {ref}", connector=connector,
                      external_id=ref, created_at=at))


def teammate(athena, case_id: str, ref: str, at: datetime) -> None:
    """A teammate's reply as a poll records it: outbound, no text, FreeScout's thread id."""
    with athena.db.session() as s:
        s.add(Message(case_id=case_id, direction="outbound", author="Dana", body="", connector="helpdesk", external_id=ref,
                      created_at=at))


def sent(athena, case_id: str, ref: str, at: datetime, kind: str = "reply") -> None:
    """A draft Athena delivered, as dispatch records it: the draft, its outbound row and the message share the ref."""
    with athena.db.session() as s:
        d = Draft(case_id=case_id, thread_key=f"{kind}-{ref}", kind=kind, body="We fixed it.", content_hash="x",
                  connector="helpdesk", status="sent", meta={"emailed": True})
        s.add(d)
        s.flush()
        s.add(Outbound(draft_id=d.id, idempotency_key=f"{d.id}:r1", connector="helpdesk", status="sent", provider_ref=ref))
        s.add(Message(case_id=case_id, direction="outbound", author="athena (agent)", body=d.body, connector="helpdesk",
                      external_id=ref, created_at=at))


def blocked(athena, case_id: str) -> bool:
    """Nothing read from the case record may close the ticket: no shown threads, and a reason."""
    _, _, shown, why = case_read(athena, case_id)
    return shown is None and why is not None


# ----- an older customer message blocks, whatever came after it -------------------------------------------------------


def test_an_older_customer_message_blocks_the_close_even_after_a_teammates_reply(athena):
    case_id = hold_case(athena, "helpdesk", "11")
    customer(athena, case_id, "101", T)
    teammate(athena, case_id, "102", T + timedelta(minutes=1))
    notes(athena, case_id)
    assert blocked(athena, case_id)


@pytest.mark.parametrize("kind", ["reply", "info_request", "resolution", "community_reply"])
def test_an_older_customer_message_blocks_the_close_even_after_an_answer_athena_emailed(athena, kind):
    case_id = hold_case(athena, "helpdesk", "11")
    customer(athena, case_id, "101", T)
    sent(athena, case_id, "102", T + timedelta(minutes=1), kind=kind)
    notes(athena, case_id)
    assert blocked(athena, case_id)


@pytest.mark.parametrize("author, connector", [("customer (survey)", None), ("customer", None), ("voice caller", None),
                                               ("Sam", "helpdesk")])
def test_an_older_customer_row_without_a_thread_id_blocks_the_close(athena, author, connector):
    """A survey rating, a review opt-out, a voice caller's note, a helpdesk message stored without its id: all count."""
    case_id = hold_case(athena, "helpdesk", "11")
    customer(athena, case_id, None, T, author=author, connector=connector)
    teammate(athena, case_id, "102", T + timedelta(minutes=1))
    notes(athena, case_id)
    assert blocked(athena, case_id)


def test_the_note_says_why_and_that_a_person_can_close_it_in_freescout(athena):
    from athena.tools import OLDER_NOTE

    case_id = hold_case(athena, "helpdesk", "11")
    customer(athena, case_id, "101", T)
    notes(athena, case_id)
    assert case_read(athena, case_id)[3] == OLDER_NOTE
    assert "older than the ones shown" in OLDER_NOTE and "close it in FreeScout" in OLDER_NOTE


# ----- what doesn't block --------------------------------------------------------------------------------------------


def test_older_rows_that_arent_the_customers_dont_block(athena):
    case_id = hold_case(athena, "helpdesk", "11")
    teammate(athena, case_id, "100", T)
    sent(athena, case_id, "101", T + timedelta(minutes=1))
    with athena.db.session() as s:  # a FreeScout note and a timeline line
        s.add(Message(case_id=case_id, direction="internal", author="Dana", body="checked the logs", connector="helpdesk",
                      external_id="102", created_at=T + timedelta(minutes=2)))
        s.add(Message(case_id=case_id, direction="internal", author="athena", body="Status: active", created_at=T + timedelta(minutes=3)))
    notes(athena, case_id)
    _, older, shown, why = case_read(athena, case_id)
    assert why is None and shown is not None and set(older) == {"100", "101", "102"}


def test_exactly_thirty_rows_dont_block_and_a_thirty_first_does(athena):
    case_id = hold_case(athena, "helpdesk", "11")
    customer(athena, case_id, "101", T)
    notes(athena, case_id, n=29)
    _, older, shown, why = case_read(athena, case_id)
    assert why is None and older == [] and shown is not None and "101" in shown
    notes(athena, case_id, n=1)
    assert blocked(athena, case_id)


# ----- no extra query ------------------------------------------------------------------------------------------------


def statements(athena) -> list[str]:
    said: list[str] = []
    event.listen(athena.db.engine, "before_cursor_execute", lambda *a: said.append(a[2].lower()))
    return said


def test_the_check_makes_no_query_beyond_the_read_of_the_case(athena):
    """A case with an older customer message is read with the same statements as one without."""
    plain = hold_case(athena, "helpdesk", "11")
    teammate(athena, plain, "100", T)
    notes(athena, plain)
    old = hold_case(athena, "helpdesk", "12")
    customer(athena, old, "200", T)
    notes(athena, old)
    said = statements(athena)
    assert case_read(athena, plain)[3] is None
    quiet = len(said)
    assert blocked(athena, old)
    assert len(said) - quiet == quiet and not [q for q in said if "from outbound" in q]


# ----- freescout-mcp, and closing off --------------------------------------------------------------------------------


async def test_over_freescout_mcp_an_older_customer_message_blocks_the_close_even_after_an_emailed_reply(open_world):
    w = await ticket_world(open_world)
    customer(w.athena, w.case_id, "70", T)
    teammate(w.athena, w.case_id, "71", T + timedelta(minutes=10))
    customer(w.athena, w.case_id, "72", T + timedelta(minutes=20))
    assert (await w.approve(w.draft("Looking into it now."))).status == "sent"
    notes(w.athena, w.case_id)
    got = await get_case(w)
    assert "read_marker" not in got and got["ticket_note"]
    out = await w.athena.toolbox.call("draft_reply", {"case_id": w.case_id, "body": "Fixed in 2.4.1.", "close_ticket": True}, ASK)
    assert not out.is_error, out.content
    await w.approve(w.athena.dispatcher.pending()[-1])
    assert (await record(w))["status"]["7"] != "closed"


def test_with_closing_off_an_older_customer_message_leaves_get_case_as_before(tmp_path, monkeypatch, fake):
    from athena import product_voice
    from athena.tools import case_snapshot

    athena = world(tmp_path, monkeypatch, fake)
    case_id = case_for(athena, "11").id
    notes(athena, case_id)
    assert blocked(athena, case_id)
    got: dict[str, Any] = json.loads(asyncio.run(athena.toolbox.call("get_case", {"case_id": case_id}, ASK)).content)
    record_ = case_snapshot(athena, case_id)
    voice = product_voice.for_case(athena, record_["case"])
    assert "ticket_note" not in got and "read_marker" not in got
    assert got == json.loads(json.dumps({**record_, "product_voice": voice} if voice else record_, default=str))
