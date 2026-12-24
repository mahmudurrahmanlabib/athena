"""Issue #178, review 14: a customer message Athena holds without a FreeScout thread (a survey rating or comment, a review
opt-out, a voice caller's note) is checked before a close. FreeScout can't show those, so a close skips when the case
holds one the reply's writer wasn't shown whole: cut off a get_case answer, stored after the read, or after the draft."""

from __future__ import annotations

import asyncio
import json
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import func, select

from athena import ticket_changes
from athena.connectors import freescout as fs_mod
from athena.db import KV, Case, Customer, Message, now
from athena.db_feedback import CsatResponse, ReviewInvite
from athena.events import InboundEvent
from athena.tools import UNSHOWN_NOTE
from athena.web.app import _voice
from test_freescout_mcp_send import open_world  # noqa: F401  (a fixture)
from test_freescout_mcp_ticket import record, ticket_world
from test_freescout_send_guard import approve, audits, posts, world
from test_freescout_status_tags import (  # noqa: F401  (fake is a fixture)
    ASK,
    closes,
    draft_reply,
    fake,
    last_draft,
    model_that_drafts,
    never_closes,
    read_marker,
    stays_open,
    timeline,
    worked,
)
from test_freescout_ticket_review9 import get_case, notes, rows
from test_helpdesk_truth_r10 import case_for

SKIPPED = ("the customer sent something outside FreeScout (a rating, a review answer, a call or a caller's note) this reply's writer "
           "hadn't read")
STILL_BROKEN = "STILL BROKEN, do not close"


def survey(athena, case_id: str) -> str:
    """A survey sent on the case; the token its rating links carry."""
    token = secrets.token_urlsafe(12)
    with athena.db.session() as s:
        s.add(CsatResponse(org_id=athena.config.organization_id, case_id=case_id, token=token))
    return token


def comment(athena, case_id: str) -> str:
    """The customer rates and comments through the survey link, stored by the real record_answer: no FreeScout thread."""
    asyncio.run(athena.feedback.record_answer(survey(athena, case_id), 4, STILL_BROKEN, via="link"))
    return only_row(athena, case_id)


def opt_out(athena, case_id: str) -> str:
    """A "stop" answer to the review invite on the resolved case, claimed by the real Feedback.intercept. It came in on
    a channel with no message id (one emailed in FreeScout is kept without its thread too: review 16)."""
    athena.config.features["review_prompts"] = True
    with athena.db.session() as s:
        case = s.get(Case, case_id)
        case.status = "resolved"
        s.add(ReviewInvite(org_id=athena.config.organization_id, case_id=case_id, customer_id=case.customer_id, status="sent",
                           token=secrets.token_urlsafe(12), sent_at=now()))
    got = asyncio.run(athena.ingest(InboundEvent(event_type="case.message.received", source="mail", case_id=case_id,
                                                 idempotency_key=secrets.token_hex(6), payload={"body": "stop"})))
    assert got.case_id == case_id
    return only_row(athena, case_id)


class Voice:
    """The voice connection, set to check the caller's email (`caller_check: email`)."""

    type, name = "elevenlabs", "voice"

    def setting(self, key: str, default: Any = None) -> Any:
        return {"caller_check": "email"}.get(key, default)


@contextmanager
def voice_on(athena) -> Iterator[None]:
    real = athena.connectors.all
    with patch.object(athena.connectors, "all", lambda: [*real(), Voice()]):
        yield


def email_of(athena, case_id: str) -> str:
    with athena.db.session() as s:
        return s.get(Customer, s.get(Case, case_id).customer_id).email


def caller(athena, case_id: str) -> str:
    """A verified voice caller's note (`caller_check: email`), through the real voice tool."""
    with voice_on(athena):
        got = asyncio.run(_voice(athena, "append_case_note", {"case_id": case_id, "email": email_of(athena, case_id),
                                                              "note": STILL_BROKEN}))
    assert got["result"] == "I've added that to your case."
    return only_row(athena, case_id)


def only_row(athena, case_id: str) -> str:
    with athena.db.session() as s:
        return s.scalars(select(Message.id).where(Message.case_id == case_id, Message.direction == "inbound",
                                                  Message.external_id.is_(None))).one()


def rest(tmp_path, monkeypatch, fake, **settings: Any):
    athena = world(tmp_path, monkeypatch, fake, **{"allow_close_on_send": True, **settings})
    return athena, case_for(athena, "11").id


def left_open_on_the_timeline(athena, case_id: str) -> bool:
    return any(SKIPPED in line for line in timeline(athena, case_id))


# ----- (a) cut off the get_case answer ---------------------------------------------------------------------------------


def test_a_survey_comment_cut_off_the_get_case_answer_gives_no_read_marker_and_never_closes(tmp_path, monkeypatch, fake):
    athena, case_id = rest(tmp_path, monkeypatch, fake)
    comment(athena, case_id)
    notes(athena, case_id, n=12, size=3000)  # newer than the comment, and more than one answer holds
    got = asyncio.run(athena.toolbox.call("get_case", {"case_id": case_id}, ASK)).content
    assert "[truncated" in got and STILL_BROKEN not in got  # the model never saw the comment
    assert '"read_marker"' not in got and got.startswith(json.dumps({"ticket_note": UNSHOWN_NOTE}, indent=1)[:-2])
    out = draft_reply(athena, close_ticket=True, read_marker=None)  # there is none to pass
    assert not out.is_error and "Will not close the ticket" in out.content
    never_closes(athena, fake, last_draft(athena))


# ----- (b) after the read, (c) after the draft -------------------------------------------------------------------------


@pytest.mark.parametrize("store", [comment, opt_out, caller], ids=["survey comment", "review opt-out", "voice caller"])
@pytest.mark.parametrize("when", ["after get_case", "after the draft"])
def test_a_customer_message_without_a_thread_stored_after_the_read_skips_the_close(tmp_path, monkeypatch, fake, store, when):
    athena, case_id = rest(tmp_path, monkeypatch, fake)
    marker = read_marker(athena, case_id)
    assert marker
    if when == "after get_case":
        store(athena, case_id)
    out = draft_reply(athena, close_ticket=True, read_marker=marker)
    assert not out.is_error, out.content
    d = last_draft(athena)
    assert d.meta["ticket"] == {"close": True}
    if when == "after the draft":
        store(athena, case_id)
    stays_open(athena, fake, d, SKIPPED)
    assert left_open_on_the_timeline(athena, case_id)


async def test_over_freescout_mcp_a_survey_comment_after_the_draft_skips_the_close(open_world):
    w = await ticket_world(open_world)
    rows(w.athena, w.case_id, ("inbound", "70"), ("outbound", "71"), ("inbound", "72"))
    marker = (await get_case(w))["read_marker"]
    out = await w.athena.toolbox.call("draft_reply", {"case_id": w.case_id, "body": "Fixed in 2.4.1.", "close_ticket": True,
                                                      "read_marker": marker}, ASK)
    assert not out.is_error, out.content
    await w.athena.feedback.record_answer(survey(w.athena, w.case_id), 4, STILL_BROKEN, via="link")
    assert (await w.approve(w.athena.dispatcher.pending()[-1])).status == "sent"
    rec = await record(w)
    assert [s.get("status") for s in rec["sent"]] == [None] and rec["status"]["7"] != "closed"
    assert [a.detail["reason"] for a in w.audits("dispatch.close_skipped")] == [SKIPPED]


# ----- what was shown doesn't block --------------------------------------------------------------------------------------


def test_a_survey_comment_the_get_case_answer_showed_whole_doesnt_block_the_close(tmp_path, monkeypatch, fake):
    athena, case_id = rest(tmp_path, monkeypatch, fake)
    row = comment(athena, case_id)
    out = draft_reply(athena, close_ticket=True)
    assert not out.is_error, out.content
    d = last_draft(athena)
    assert d.meta[ticket_changes.SEEN_ROWS] == [row]
    closes(athena, fake, d)


@pytest.mark.parametrize("how", ["work_case", "draft_for"])
def test_a_run_athena_starts_records_the_messages_without_a_thread_it_was_shown(tmp_path, monkeypatch, fake, how):
    athena, case_id = rest(tmp_path, monkeypatch, fake)
    row = comment(athena, case_id)
    model_that_drafts(athena, fake, monkeypatch)
    d = worked(athena, how)
    assert d.meta["ticket"] == {"close": True} and d.meta[ticket_changes.SEEN_ROWS] == [row]
    closes(athena, fake, d)


@pytest.mark.parametrize("how", ["work_case", "draft_for"])
def test_a_survey_comment_after_a_run_athena_started_skips_the_close(tmp_path, monkeypatch, fake, how):
    athena, case_id = rest(tmp_path, monkeypatch, fake)
    model_that_drafts(athena, fake, monkeypatch)
    d = worked(athena, how)
    assert ticket_changes.SEEN_ROWS not in d.meta
    comment(athena, case_id)
    stays_open(athena, fake, d, SKIPPED)


def test_a_reviewers_edit_keeps_the_messages_without_a_thread_its_draft_was_written_from(tmp_path, monkeypatch, fake):
    athena, case_id = rest(tmp_path, monkeypatch, fake)
    row = comment(athena, case_id)
    assert not draft_reply(athena, close_ticket=True).is_error
    d = last_draft(athena)
    edited = athena.dispatcher.edit(d.id, body="Fixed in 2.4.2, update and it works.", editor="lou")
    assert edited.revision == d.revision + 1 and edited.meta[ticket_changes.SEEN_ROWS] == [row]
    assert edited.meta[ticket_changes.SEEN] == d.meta[ticket_changes.SEEN]
    closes(athena, fake, edited)


def test_a_draft_saved_before_athena_kept_the_list_skips_the_close_on_any_such_message(tmp_path, monkeypatch, fake):
    athena, case_id = rest(tmp_path, monkeypatch, fake)
    comment(athena, case_id)
    with athena.db.session() as s:
        threads = sorted(str(x) for x in s.scalars(select(Message.external_id).where(Message.case_id == case_id,
                                                                                      Message.external_id.is_not(None))))
    d = athena.dispatcher.create_draft(kind="reply", body="Fixed in 2.4.1.", case_id=case_id,
                                       meta={"ticket": {"close": True}, "needs_person": True, ticket_changes.SEEN: threads})
    stays_open(athena, fake, d, SKIPPED)


# ----- closing off --------------------------------------------------------------------------------------------------------


def kv_rows(athena) -> int:
    with athena.db.session() as s:
        return s.scalar(select(func.count()).select_from(KV))


@pytest.mark.parametrize("how", ["work_case", "draft_for"])
def test_with_closing_off_nothing_new_is_stored_and_the_send_never_looks(tmp_path, monkeypatch, fake, how):
    athena, case_id = rest(tmp_path, monkeypatch, fake, allow_close_on_send=False)
    comment(athena, case_id)
    before = kv_rows(athena)
    got = json.loads(asyncio.run(athena.toolbox.call("get_case", {"case_id": case_id}, ASK)).content)
    assert "read_marker" not in got and "ticket_note" not in got and kv_rows(athena) == before
    model_that_drafts(athena, fake, monkeypatch, tool="draft_resolution")  # with closing off there is no close_ticket
    d = worked(athena, how)
    assert ticket_changes.SEEN not in d.meta and ticket_changes.SEEN_ROWS not in d.meta and not d.meta.get("ticket")

    def never(*_: Any) -> None:
        raise AssertionError("looked at the case's messages with closing off")

    monkeypatch.setattr(fs_mod, "unread_rows", never)
    approve(athena, d)
    assert posts(fake)[-1]["status"] == "active" and audits(athena, "dispatch.close_skipped") == []
