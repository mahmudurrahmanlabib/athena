"""Issue #178, review 15. A customer message another connection brought in (a call transcript, a voice callback request)
carries that system's id, not a FreeScout thread: it is checked in Athena before a close, as one without an id is, and
its id never counts as a thread the writer read. A chat through the run bridge keeps what its get_case showed of those.
With closing off, a draft stores no record of what it was read from. A survey answer or a review opt-out emailed in
FreeScout is kept without its thread, as on main, so Athena leaves that ticket for a person to close (review 16)."""

from __future__ import annotations

import asyncio
import dataclasses
import secrets
from typing import Any

import pytest
from sqlalchemy import select

from athena import ticket_changes
from athena.db import Case, Draft, Message, now
from athena.db_feedback import ReviewInvite
from athena.dispatch import DispatchError
from athena.events import InboundEvent
from athena.web.app import _voice
from test_freescout_mcp_send import open_world  # noqa: F401  (a fixture)
from test_freescout_mcp_ticket import record, ticket_world
from test_freescout_scope_r6 import poll
from test_freescout_send_guard import approve, posts
from test_freescout_status_tags import (  # noqa: F401  (fake is a fixture)
    ASK,
    CLOSING,
    UNSEEN,
    closes,
    draft_reply,
    fake,
    last_draft,
    model_that_drafts,
    never_closes,
    read_marker,
    stays_open,
    worked,
)
from test_freescout_ticket_review9 import get_case, notes, rows
from test_freescout_ticket_review14 import (
    SKIPPED,
    STILL_BROKEN,
    comment,
    email_of,
    left_open_on_the_timeline,
    rest,
    survey,
    voice_on,
)
from test_helpdesk_truth_r10 import thread


def transcript_event(case_id: str, conv: str = "conv_1") -> InboundEvent:
    """A post-call transcript for the case, as the ElevenLabs webhook makes it (the call was started on the case)."""
    return InboundEvent(event_type="voice.call.completed", source="voice", idempotency_key=f"call:{conv}",
                        payload={"conversation_id": conv, "transcript": f"Caller: {STILL_BROKEN}", "case_id": case_id,
                                 "summary": "Caller says it is still broken."})


def transcript(athena, case_id: str) -> str:
    asyncio.run(athena.ingest(transcript_event(case_id)))
    return voice_row(athena, case_id)


def callback(athena, case_id: str) -> str:
    """A verified caller asks for a callback on the case (`caller_check: email`), through the real voice tool."""
    with voice_on(athena):
        got = asyncio.run(_voice(athena, "request_callback", {"case_id": case_id, "email": email_of(athena, case_id),
                                                              "summary": STILL_BROKEN, "conversation_id": "v1"}))
    assert got["case_id"] == case_id
    return voice_row(athena, case_id)


def voice_row(athena, case_id: str) -> str:
    with athena.db.session() as s:
        return s.scalars(select(Message.id).where(Message.case_id == case_id, Message.direction == "inbound",
                                                  Message.connector == "voice")).one()


def external_id(athena, row: str) -> str:
    with athena.db.session() as s:
        return s.get(Message, row).external_id


# ----- a message another connection brought in --------------------------------------------------------------------------


@pytest.mark.parametrize("store", ["transcript", "callback"])
def test_a_voice_message_stored_after_the_read_skips_the_close(tmp_path, monkeypatch, fake, store):
    athena, case_id = rest(tmp_path, monkeypatch, fake)
    marker = read_marker(athena, case_id)
    row = transcript(athena, case_id) if store == "transcript" else callback(athena, case_id)
    assert external_id(athena, row)  # another system's id, not a FreeScout thread
    out = draft_reply(athena, close_ticket=True, read_marker=marker)
    assert not out.is_error, out.content
    stays_open(athena, fake, last_draft(athena), SKIPPED)
    assert left_open_on_the_timeline(athena, case_id)


def test_a_transcript_after_the_draft_supersedes_it_so_nothing_is_sent(tmp_path, monkeypatch, fake):
    """A call comes in as a new customer message, which sets the waiting draft aside, as an email would."""
    athena, case_id = rest(tmp_path, monkeypatch, fake)
    assert not draft_reply(athena, close_ticket=True).is_error
    d = last_draft(athena)
    transcript(athena, case_id)
    with athena.db.session() as s:
        assert s.get(Draft, d.id).status == "superseded"
    with pytest.raises(DispatchError):
        approve(athena, d)
    assert posts(fake) == []


async def test_over_freescout_mcp_a_transcript_after_the_read_skips_the_close(open_world):
    w = await ticket_world(open_world)
    rows(w.athena, w.case_id, ("inbound", "70"), ("outbound", "71"), ("inbound", "72"))
    marker = (await get_case(w))["read_marker"]
    await w.athena.ingest(transcript_event(w.case_id))
    out = await w.athena.toolbox.call("draft_reply", {"case_id": w.case_id, "body": "Fixed in 2.4.1.", "close_ticket": True,
                                                      "read_marker": marker}, ASK)
    assert not out.is_error, out.content
    assert (await w.approve(w.athena.dispatcher.pending()[-1])).status == "sent"
    rec = await record(w)
    assert [s.get("status") for s in rec["sent"]] == [None] and rec["status"]["7"] != "closed"
    assert [a.detail["reason"] for a in w.audits("dispatch.close_skipped")] == [SKIPPED]


def test_a_transcript_cut_off_the_get_case_answer_gives_no_read_marker_and_never_closes(tmp_path, monkeypatch, fake):
    athena, case_id = rest(tmp_path, monkeypatch, fake)
    transcript(athena, case_id)
    notes(athena, case_id, n=12, size=3000)  # newer than the transcript, and more than one answer holds
    got = asyncio.run(athena.toolbox.call("get_case", {"case_id": case_id}, ASK)).content
    assert "[truncated" in got and STILL_BROKEN not in got and '"read_marker"' not in got
    out = draft_reply(athena, close_ticket=True, read_marker=None)
    assert not out.is_error and "Will not close the ticket" in out.content
    never_closes(athena, fake, last_draft(athena))


def test_a_transcript_shown_whole_closes_and_its_id_is_not_counted_as_a_freescout_thread(tmp_path, monkeypatch, fake):
    athena, case_id = rest(tmp_path, monkeypatch, fake)
    row = transcript(athena, case_id)
    assert not draft_reply(athena, close_ticket=True).is_error
    d = last_draft(athena)
    assert d.meta[ticket_changes.SEEN_ROWS] == [row] and "conv_1" not in d.meta[ticket_changes.SEEN]
    closes(athena, fake, d)


def test_a_message_kept_under_a_connections_old_name_never_lets_a_close_through(tmp_path, monkeypatch, fake):
    """A FreeScout message whose connection name no longer matches the case's counts as from outside FreeScout: the
    close can't match it to a thread the writer read, so the ticket stays open."""
    athena, case_id = rest(tmp_path, monkeypatch, fake)
    with athena.db.session() as s:
        for m in s.scalars(select(Message).where(Message.case_id == case_id, Message.direction == "inbound")):
            m.connector = "helpdesk-before-rename"
    assert not draft_reply(athena, close_ticket=True).is_error
    d = last_draft(athena)
    assert d.meta["ticket"] == {"close": True}
    stays_open(athena, fake, d, UNSEEN)  # its thread was never recorded as read


# ----- the run bridge, and a chat turn -----------------------------------------------------------------------------------


def test_a_run_through_the_bridge_keeps_the_messages_from_outside_freescout_its_get_case_showed(tmp_path, monkeypatch, fake):
    from athena.run_bridge import bridge

    athena, case_id = rest(tmp_path, monkeypatch, fake)
    row = comment(athena, case_id)

    async def run() -> None:
        b = bridge()
        _, _, token = await b.open(athena.toolbox, dataclasses.replace(ASK, extra={}), None, None)
        got: list[dict[str, Any]] = []

        async def reply(message: dict[str, Any]) -> None:
            got.append(message)

        try:
            for name, arguments in (("get_case", {"case_id": case_id}), ("draft_reply", {"case_id": case_id, **CLOSING})):
                await b._answer(b._runs[token], {"id": 1, "op": "call", "name": name, "arguments": arguments}, reply)
                assert not got[-1]["is_error"], got[-1]["content"]
        finally:
            await b.close(token)

    asyncio.run(run())
    d = last_draft(athena)
    assert d.meta[ticket_changes.SEEN_ROWS] == [row]
    closes(athena, fake, d)


def test_a_chat_turn_keeps_what_its_get_case_showed_when_each_call_gets_its_own_copy(tmp_path, monkeypatch, fake):
    from athena.brain import RunResult

    athena, case_id = rest(tmp_path, monkeypatch, fake)
    row = comment(athena, case_id)

    async def run(prompt: str, *, ctx: Any, **_: Any) -> RunResult:
        for name, arguments in (("get_case", {"case_id": case_id}), ("draft_reply", {"case_id": case_id, **CLOSING})):
            out = await athena.toolbox.call(name, arguments, dataclasses.replace(ctx, extra=dict(ctx.extra)))
            assert not out.is_error, out.content
        return RunResult(text="", stop_reason="end_turn")

    monkeypatch.setattr(athena.brain, "run", run)
    asyncio.run(athena.ask("Close this one out", origin="cli"))
    d = last_draft(athena)
    assert d.meta[ticket_changes.SEEN_ROWS] == [row]
    closes(athena, fake, d)


# ----- closing off --------------------------------------------------------------------------------------------------------


def test_with_closing_off_a_draft_from_a_chat_stores_no_record_of_what_it_read(tmp_path, monkeypatch, fake):
    athena, case_id = rest(tmp_path, monkeypatch, fake, allow_close_on_send=False)
    comment(athena, case_id)
    ctx = dataclasses.replace(ASK, extra={})
    for name, arguments in (("get_case", {"case_id": case_id}),
                            ("draft_resolution", {"case_id": case_id, "body": "Fixed in 2.4.1.", "root_cause": "a bug",
                                                  "evidence": ["checked on staging"]})):
        assert not asyncio.run(athena.toolbox.call(name, arguments, ctx)).is_error
    d = last_draft(athena)
    assert ticket_changes.SEEN not in d.meta and ticket_changes.SEEN_ROWS not in d.meta


@pytest.mark.parametrize("how", ["work_case", "draft_for"])
def test_with_closing_off_a_run_records_nothing_of_what_its_task_showed(tmp_path, monkeypatch, fake, how):
    athena, case_id = rest(tmp_path, monkeypatch, fake, allow_close_on_send=False)
    contexts = model_that_drafts(athena, fake, monkeypatch, tool="draft_resolution")
    d = worked(athena, how)
    assert ticket_changes.SEEN not in d.meta and ticket_changes.SEEN_ROWS not in d.meta
    assert all(ticket_changes.run_read(c.extra, case_id) == (None, []) for c in contexts)


# ----- an answer emailed in FreeScout ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("answer", ["survey", "opt-out"])
def test_an_answer_emailed_in_freescout_is_kept_without_its_thread_so_a_reply_leaves_the_ticket_open(tmp_path, monkeypatch,
                                                                                                     fake, answer):
    athena, case_id = rest(tmp_path, monkeypatch, fake)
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
    tid = thread(fake, 11, "customer", minutes_ago=1)
    fake.convs[11]["threads"][-1]["body"] = "4" if answer == "survey" else "stop"
    poll(athena)
    with athena.db.session() as s:
        got = s.scalars(select(Message).where(Message.case_id == case_id, Message.direction == "inbound",
                                              Message.author == ("customer (survey)" if answer == "survey" else "customer"),
                                              Message.external_id.is_(None))).one()
        assert got.connector is None
        assert s.scalars(select(Message).where(Message.external_id == str(tid))).first() is None
        assert s.get(Case, case_id).status == "resolved"  # claimed: it didn't reopen the case
    assert not draft_reply(athena, close_ticket=True).is_error
    d = last_draft(athena)
    assert str(tid) not in d.meta[ticket_changes.SEEN] and d.meta[ticket_changes.SEEN_ROWS] == [got.id]
    stays_open(athena, fake, d, UNSEEN)  # FreeScout has a thread the writer's record doesn't
