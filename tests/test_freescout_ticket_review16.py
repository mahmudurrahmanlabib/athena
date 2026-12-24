"""Issue #178, review 16. A survey answer or a review opt-out the customer emails in FreeScout is stored as Athena reads it
(a rating and a comment cut at 2,000 characters, the opt-out cut likewise, nothing below a quoted message), without its
FreeScout thread, as on main: a reply never closes that ticket over words nobody was shown, and a retried low rating
reopens the case. A customer message whose id isn't a FreeScout thread's (an event posted without a message id) counts
as outside FreeScout, both in the case record and right before a close."""

from __future__ import annotations

import asyncio
import secrets

import pytest
from sqlalchemy import select

from athena import ticket_changes
from athena.db import Case, Message, now
from athena.db_feedback import ReviewInvite
from athena.events import InboundEvent
from test_freescout_mcp_send import open_world  # noqa: F401  (a fixture)
from test_freescout_mcp_ticket import record, ticket_world
from test_freescout_scope_r6 import poll
from test_freescout_send_guard import posts, world
from test_freescout_status_tags import (  # noqa: F401  (fake is a fixture)
    ASK,
    UNSEEN,
    closes,
    draft_reply,
    fake,
    last_draft,
    read_marker,
    stays_open,
)
from test_freescout_ticket_review9 import get_case, rows
from test_freescout_ticket_review14 import SKIPPED, rest, survey
from test_freescout_ticket_review15 import callback, external_id, transcript_event
from test_helpdesk_truth_r10 import case_for, thread

UNSHOWN = "PLEASE DO NOT CLOSE, the export is still broken"
LONG = "x" * 2100

# ----- an answer emailed in FreeScout ------------------------------------------------------------------------------------

EMAILED = {
    "survey, comment over 2,000 characters": ("survey", f"4 - {LONG}\n{UNSHOWN}"),
    "survey, words below a quoted survey": ("survey", f"4\n\nOn Monday, Support wrote:\n> How did we do?\n\n{UNSHOWN}"),
    "opt-out over 2,000 characters": ("opt-out", f"stop\n\n{LONG}\n{UNSHOWN}"),
}


def resolved_with(athena, case_id: str, answer: str) -> None:
    """The case was resolved and asked for a rating (or a review), so the customer's emailed answer is claimed."""
    with athena.db.session() as s:
        case = s.get(Case, case_id)
        case.status = "resolved"
        if answer == "opt-out":
            s.add(ReviewInvite(org_id=athena.config.organization_id, case_id=case_id, customer_id=case.customer_id,
                               status="sent", token=secrets.token_urlsafe(12), sent_at=now()))
    if answer == "survey":
        athena.config.features["csat_survey"] = True
        survey(athena, case_id)
    else:
        athena.config.features["review_prompts"] = True


def emailed(athena, fake, case_id: str, answer: str, body: str) -> int:
    """The answer comes in as a FreeScout customer thread and the poll hands it to the survey or the review invite."""
    resolved_with(athena, case_id, answer)
    tid = thread(fake, 11, "customer", minutes_ago=1)
    fake.convs[11]["threads"][-1]["body"] = body
    poll(athena)
    with athena.db.session() as s:
        assert s.get(Case, case_id).status == "resolved"  # claimed: it didn't reopen the case
    return tid


def held_without_its_thread(athena, case_id: str, tid: int) -> None:
    """Athena holds less than the email says, and not under the FreeScout thread."""
    with athena.db.session() as s:
        kept = list(s.scalars(select(Message).where(Message.case_id == case_id, Message.direction == "inbound",
                                                    Message.external_id.is_(None))))
        assert kept and all(UNSHOWN not in m.body for m in kept)
        assert s.scalars(select(Message).where(Message.external_id == str(tid))).first() is None


@pytest.mark.parametrize("answer,body", EMAILED.values(), ids=EMAILED.keys())
def test_an_emailed_answer_athena_holds_only_part_of_never_lets_a_reply_close_the_ticket(tmp_path, monkeypatch, fake,
                                                                                          answer, body):
    athena, case_id = rest(tmp_path, monkeypatch, fake)
    tid = emailed(athena, fake, case_id, answer, body)
    got = asyncio.run(athena.toolbox.call("get_case", {"case_id": case_id}, ASK)).content
    assert UNSHOWN not in got
    assert not draft_reply(athena, close_ticket=True).is_error
    d = last_draft(athena)
    assert d.meta["ticket"] == {"close": True}
    stays_open(athena, fake, d, UNSEEN)  # FreeScout has a thread the writer's record doesn't: the reply goes, open
    assert "Fixed in 2.4.1" in posts(fake)[-1]["text"]
    held_without_its_thread(athena, case_id, tid)


def test_a_low_rating_retried_after_its_recovery_failed_reopens_the_case_as_on_main(tmp_path, monkeypatch, fake):
    """With every issue 178 setting off: the first try records the rating, then the recovery task fails. The retry
    finds the survey answered, so the email goes through as an ordinary message and reopens the case."""
    athena = world(tmp_path, monkeypatch, fake)
    case_id = case_for(athena, "11").id
    resolved_with(athena, case_id, "survey")
    failed: list[bool] = []
    real = athena.feedback._recovery

    async def recovery(answer):
        if not failed:
            failed.append(True)
            raise RuntimeError("the lead's task list is down")
        await real(answer)

    monkeypatch.setattr(athena.feedback, "_recovery", recovery)
    ev = InboundEvent(event_type="case.message.received", source="freescout", case_id=case_id, idempotency_key="fs:555",
                      payload={"body": "1 - broke again", "external_message_id": "555"})
    assert asyncio.run(athena.ingest(ev)).failed
    with athena.db.session() as s:
        assert s.get(Case, case_id).status == "resolved"
    assert not asyncio.run(athena.ingest(ev)).failed
    with athena.db.session() as s:
        assert s.get(Case, case_id).status != "resolved"
        assert s.scalars(select(Message).where(Message.case_id == case_id, Message.external_id == "555")).one().body \
            == "1 - broke again"


# ----- an event posted without a message id ------------------------------------------------------------------------------


def posted(athena, case_id: str) -> str:
    """A customer message posted to /api/events under the FreeScout connection's name, for the case, with no message id:
    it is stored under Athena's own event id."""
    got = asyncio.run(athena.ingest(InboundEvent(event_type="case.message.received", source="freescout", case_id=case_id,
                                                 idempotency_key=secrets.token_hex(6), payload={"body": UNSHOWN})))
    assert got.case_id == case_id and not got.failed
    with athena.db.session() as s:
        row = s.scalars(select(Message).where(Message.case_id == case_id, Message.body == UNSHOWN)).one()
        assert row.connector == "freescout" and row.external_id.startswith("evt_")
        return row.id


def test_an_event_without_a_message_id_stored_after_the_read_skips_the_close(tmp_path, monkeypatch, fake):
    athena, case_id = rest(tmp_path, monkeypatch, fake)
    marker = read_marker(athena, case_id)
    posted(athena, case_id)
    out = draft_reply(athena, close_ticket=True, read_marker=marker)
    assert not out.is_error, out.content
    stays_open(athena, fake, last_draft(athena), SKIPPED)


def test_an_event_without_a_message_id_shown_whole_closes_and_its_id_is_not_a_freescout_thread(tmp_path, monkeypatch, fake):
    athena, case_id = rest(tmp_path, monkeypatch, fake)
    row = posted(athena, case_id)
    assert not draft_reply(athena, close_ticket=True).is_error
    d = last_draft(athena)
    closes(athena, fake, d)
    assert d.meta[ticket_changes.SEEN_ROWS] == [row]
    assert not any(str(t).startswith("evt_") for t in d.meta[ticket_changes.SEEN])


@pytest.mark.parametrize("ext,connector,home,outside", [
    ("123", "freescout", "freescout", False),
    ("123", "voice", "freescout", True),
    ("123", None, "freescout", True),
    ("123", "", "", True),  # no connection name on either side is no match
    ("evt_1", "freescout", "freescout", True),
    ("", "freescout", "freescout", True),
    ("\u00b2", "freescout", "freescout", True),
])
def test_only_a_whole_number_id_from_the_cases_own_connection_is_a_freescout_thread(ext, connector, home, outside):
    assert ticket_changes.outside_helpdesk("inbound", ext, connector, home) is outside
    assert ticket_changes.outside_helpdesk("outbound", ext, connector, home) is False


# ----- voice messages shown whole ----------------------------------------------------------------------------------------


def test_a_callback_request_shown_whole_lets_the_close_through(tmp_path, monkeypatch, fake):
    athena, case_id = rest(tmp_path, monkeypatch, fake)
    row = callback(athena, case_id)
    stored = external_id(athena, row)
    assert stored
    assert not draft_reply(athena, close_ticket=True).is_error
    d = last_draft(athena)
    assert d.meta[ticket_changes.SEEN_ROWS] == [row] and stored not in d.meta[ticket_changes.SEEN]
    closes(athena, fake, d)


async def test_over_freescout_mcp_a_transcript_shown_whole_lets_the_close_through(open_world):
    w = await ticket_world(open_world)
    rows(w.athena, w.case_id, ("inbound", "70"), ("outbound", "71"), ("inbound", "72"))
    await w.athena.ingest(transcript_event(w.case_id))
    marker = (await get_case(w))["read_marker"]
    assert marker
    out = await w.athena.toolbox.call("draft_reply", {"case_id": w.case_id, "body": "Fixed in 2.4.1.", "close_ticket": True,
                                                      "read_marker": marker}, ASK)
    assert not out.is_error, out.content
    assert (await w.approve(w.athena.dispatcher.pending()[-1])).status == "sent"
    rec = await record(w)
    assert [s.get("status") for s in rec["sent"]] == ["closed"] and rec["status"]["7"] == "closed"
    assert w.audits("dispatch.close_skipped") == []
