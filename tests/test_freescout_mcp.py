from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from athena.config import ConnectorConfig
from athena.connectors.base import ConnectorSet, Delivery
from athena.connectors.freescout import FreeScoutMcp
from athena.db import Case
from athena.runtime import Athena
from athena.tooling import ToolContext

from conftest import FakeClient, hold_case, make_config

FAKE = str(Path(__file__).parent / "fixtures" / "fake_freescout_mcp.py")


def helpdesk_config(**settings: Any) -> ConnectorConfig:
    return ConnectorConfig(type="freescout_mcp", name="helpdesk", command=sys.executable, args=[FAKE],
                           **{"mailbox_id": 1, **settings})


@pytest.fixture
async def helpdesk(athena: Athena):
    conn = ConnectorSet([helpdesk_config()], athena.ctx).get("helpdesk")
    await conn.start()
    yield conn
    await conn.stop()


async def test_poll_turns_new_customer_threads_into_events(helpdesk):
    everything = await helpdesk.poll()
    events = [e for e in everything if e.event_type == "case.message.received"]
    assert [e.idempotency_key for e in events] == ["thread:70", "thread:72", "thread:90"]  # pending #8 and notes skipped
    # Round 10: the team's reply (71) comes in its place in the conversation, without its text, and each conversation
    # read reports its status once.
    assert [e.idempotency_key for e in everything if e.payload.get("thread_ref") == "7"][:3] == ["thread:70", "reply:71", "thread:72"]
    reply = next(e for e in everything if e.event_type == "case.reply.sent")
    assert reply.payload["external_message_id"] == "71" and "body" not in reply.payload
    status = {e.payload["thread_ref"]: e.payload for e in everything if e.event_type == "case.status.changed"}
    assert set(status) == {"7", "9"} and status["7"]["number"] == 107 and status["7"]["status"] == "active"
    first = events[0]
    assert first.source == "helpdesk" and first.event_type == "case.message.received"
    assert first.payload["thread_ref"] == "7" and first.payload["body"] == "My site is down"
    assert first.payload["customer"] == {"name": "Priya Raman", "email": "priya@example.com", "external_id": 3}
    assert events[2].payload["customer"]["name"] == ""


async def test_a_ticket_of_the_signed_in_agent_is_marked_as_athenas_own(helpdesk):
    status = {e.payload["thread_ref"]: e.payload for e in await helpdesk.poll() if e.event_type == "case.status.changed"}
    assert status["9"]["assignee"] == {"external_user_id": "11", "name": "Mina Cole", "email": None, "own": True}
    synced = helpdesk.sync_events(await helpdesk.read_conversation("9"))[-1]
    assert synced.payload["assignee"]["own"] is True


async def test_poll_only_opens_conversations_whose_thread_count_moved(helpdesk):
    await helpdesk.poll()
    opened = (await helpdesk.call("call_counts", {}))["get_conversation"]
    assert await helpdesk.poll() == []
    assert (await helpdesk.call("call_counts", {}))["get_conversation"] == opened

    await helpdesk.call("customer_writes", {"conversation_id": 9, "body": "Any news?"})
    events = await helpdesk.poll()
    assert [e.payload["body"] for e in events] == ["Any news?"]
    assert (await helpdesk.call("call_counts", {}))["get_conversation"] == opened + 1


async def pages(conn: FreeScoutMcp, folder: str = "unassigned") -> list[int]:
    return [p for f, p in (await conn.call("pages_read", {}))["pages"] if f == folder]


def arrived(events: list[Any]) -> set[str]:
    return {e.payload["thread_ref"] for e in events if e.event_type == "case.message.received"}


async def test_a_folder_with_120_active_conversations_yields_all_of_them(helpdesk):
    await helpdesk.call("fill", {"first": 100, "count": 119})  # and #7
    assert arrived(await helpdesk.poll()) == {"7", "9", *map(str, range(100, 219))}
    assert await pages(helpdesk) == [1, 2, 3]
    # Nothing new on the first page: the next poll stops there, and opens nothing.
    opened = (await helpdesk.call("call_counts", {}))["get_conversation"]
    assert await helpdesk.poll() == []
    assert await pages(helpdesk) == [1] and (await helpdesk.call("call_counts", {}))["get_conversation"] == opened


async def test_a_page_of_closed_conversations_does_not_hide_the_next_page(helpdesk):
    await helpdesk.call("fill", {"first": 1000, "count": 60, "status": "pending"})
    await helpdesk.poll()
    await helpdesk.call("fill", {"first": 100, "count": 70})
    assert arrived(await helpdesk.poll()) == set(map(str, range(100, 170)))


@pytest.fixture
async def short_polls(athena):
    """A connector that reads four list pages per folder and poll, over the unassigned folder only."""
    conn = ConnectorSet([helpdesk_config(max_pages=4, folders=["unassigned"])], athena.ctx).get("helpdesk")
    yield conn
    await conn.stop()


async def test_a_poll_that_runs_out_of_pages_says_so_and_the_next_one_goes_on(short_polls, caplog):
    await short_polls.call("fill", {"first": 100, "count": 349})
    first = arrived(await short_polls.poll())
    assert len(first) == 200 and await pages(short_polls) == [1, 2, 3, 4]
    assert "max_pages" in caplog.text and "page 5" in caplog.text
    second = arrived(await short_polls.poll())
    assert await pages(short_polls) == [1, 4, 5, 6] and len(second) == 100  # page 4 again: tickets that left moved the rest up
    third = arrived(await short_polls.poll())
    assert await pages(short_polls) == [1, 6, 7, 8]
    assert first | second | third == {"7", *map(str, range(100, 449))}


async def test_news_at_the_top_of_a_long_folder_does_not_hold_up_the_rest_of_it(short_polls):
    await short_polls.call("fill", {"first": 100, "count": 449})
    busy = (540, 490, 440, 390)  # one on each of the first four pages, kept in its place
    for cid in busy:
        await short_polls.call("change", {"conversation_id": cid, "fields": f'{{"moved": {cid * 10}}}'})
    found = arrived(await short_polls.poll())
    for _ in range(6):  # each has news before every poll
        for cid in busy:
            await short_polls.call("customer_writes", {"conversation_id": cid, "body": "Any news?"})
        found |= arrived(await short_polls.poll())
    assert found == {"7", *map(str, range(100, 549))}


async def test_a_rush_of_new_tickets_while_a_long_folder_is_read_hides_none(short_polls):
    await short_polls.call("fill", {"first": 100, "count": 299})
    found = arrived(await short_polls.poll())
    await short_polls.call("fill", {"first": 1000, "count": 170})  # more than the pages left for the top of the list
    for _ in range(12):
        found |= arrived(await short_polls.poll())
    assert found == {"7", *map(str, range(100, 399)), *map(str, range(1000, 1170))}


async def test_one_reply_at_the_top_of_a_long_folder_does_not_start_its_reading_over(athena):
    conn = ConnectorSet([helpdesk_config(max_pages=1, folders=["unassigned"])], athena.ctx).get("helpdesk")  # the least
    try:
        await conn.call("fill", {"first": 100, "count": 249})
        for _ in range(6):
            await conn.call("customer_writes", {"conversation_id": 340, "body": "Any news?"})
            await conn.poll()
        await pages(conn)
        assert await conn.poll() == [] and await pages(conn) == [1]
    finally:
        await conn.stop()


@pytest.mark.parametrize("max_pages", [0, 1, 3])
async def test_too_low_a_max_pages_still_reaches_the_end_of_a_long_folder(athena, max_pages):
    conn = ConnectorSet([helpdesk_config(max_pages=max_pages, folders=["unassigned"])], athena.ctx).get("helpdesk")
    try:
        await conn.call("fill", {"first": 100, "count": 249})
        found = set().union(*[arrived(await conn.poll()) for _ in range(5)])
        assert found == {"7", *map(str, range(100, 349))}
    finally:
        await conn.stop()


async def test_a_page_already_read_in_another_folder_does_not_hide_the_next_one(helpdesk):
    await helpdesk.poll()
    await helpdesk.call("fill", {"first": 1000, "count": 50, "folder": "mine"})
    for i in range(1000, 1050):
        await helpdesk.call("change", {"conversation_id": i, "fields": '{"also": "assigned"}'})
    await helpdesk.call("fill", {"first": 100, "count": 30, "folder": "assigned"})
    assert arrived(await helpdesk.poll()) == {*map(str, range(100, 130)), *map(str, range(1000, 1050))}


async def test_an_old_conversation_moved_into_a_long_folder_is_found_within_the_hour(helpdesk, monkeypatch):
    await helpdesk.call("fill", {"first": 100, "count": 119})
    await helpdesk.poll()
    await helpdesk.call("fill", {"first": 50, "count": 1})  # older than everything on the first two pages
    assert arrived(await helpdesk.poll()) == set()
    later = time.time() + 3700
    monkeypatch.setattr("athena.connectors.freescout.time.time", lambda: later)
    assert arrived(await helpdesk.poll()) == {"50"}


async def test_one_conversation_that_cannot_be_read_does_not_hold_up_the_others(helpdesk):
    await helpdesk.call("behave", {"settings": '{"broken": [7]}'})
    assert arrived(await helpdesk.poll()) == {"9"}
    await helpdesk.call("behave", {"settings": '{"broken": []}'})
    assert arrived(await helpdesk.poll()) == {"7"}
    await helpdesk.call("customer_writes", {"conversation_id": 7, "body": "Hello?"})
    await helpdesk.call("behave", {"settings": '{"broken": [7]}'})
    with pytest.raises(RuntimeError, match="unexpected page"):  # nothing could be read: Health shows the failed poll
        await helpdesk.poll()


async def test_poll_reads_every_mailbox_when_none_is_set(athena):
    conn = ConnectorSet([helpdesk_config(mailbox_id=None)], athena.ctx).get("helpdesk")
    try:
        assert len([e for e in await conn.poll() if e.event_type == "case.message.received"]) == 3
        assert (await conn.call("call_counts", {}))["list_mailboxes"] == 1
    finally:
        await conn.stop()


async def test_deliver_saves_a_reply_draft_and_never_sends(helpdesk):
    ref = await helpdesk.deliver(Delivery(draft_id="d1", kind="reply", body="Fixed, please retry.", idempotency_key="d1:r1",
                                          thread_ref="7"))
    conv = await helpdesk.call("get_conversation", {"id": 7})
    assert conv["threads"][-1] == {"thread_id": int(ref), "type": "draft", "date": None, "body": "Fixed, please retry."}
    with pytest.raises(ValueError):
        await helpdesk.deliver(Delivery(draft_id="d2", kind="reply", body="x", idempotency_key="d2:r1"))


async def test_get_conversation_tool(helpdesk):
    [tool] = helpdesk.tools()
    assert tool.name == "helpdesk_get_conversation" and tool.level == 0
    with pytest.raises(ValueError, match="isn't one of your cases"):  # a conversation Athena doesn't hold
        await tool.handler({"conversation_id": "9"}, ToolContext())
    hold_case(helpdesk.ctx.runtime, "helpdesk", "9")
    out = await tool.handler({"conversation_id": "9"}, ToolContext())
    assert out["untrusted"] is True and out["threads"][0]["untrusted"] is True
    assert out["subject"] == "Slow admin" and [t["type"] for t in out["threads"]] == ["customer", "note"]


async def test_a_conversation_is_read_for_a_sync_within_the_servers_limits(helpdesk):
    assert (await helpdesk.read_conversation("7"))["id"] == "7"
    assert (await helpdesk.live_state("7"))["status"] == "active"


async def test_reconnects_after_the_server_dies(helpdesk):
    with pytest.raises(Exception) as e:
        await helpdesk.call("crash", {})
    assert not isinstance(e.value, RuntimeError)
    assert (await helpdesk.call("list_mailboxes", {}))["mailboxes"][0]["id"] == 1


def test_needs_a_command_or_url(athena):
    with pytest.raises(ValueError, match="'command'"):
        ConnectorSet([ConnectorConfig(type="freescout_mcp", name="helpdesk")], athena.ctx)


def test_has_no_webhook():
    assert "webhook" not in FreeScoutMcp.capabilities


async def test_polled_cases_get_their_ack_as_a_freescout_draft(tmp_path):
    athena = Athena(make_config(tmp_path, connectors=[helpdesk_config()]), client=FakeClient([]))
    athena.config.policy.auto_acknowledge = True
    await athena.start()
    try:
        assert await athena.poll_connectors(force=True) == 4  # three customer messages and the team's reply on #107
        with athena.db.session() as s:
            cases = {c.thread_ref: c.id for c in s.scalars(select(Case))}
        assert set(cases) == {"7", "9"}
        helpdesk = athena.connectors.get("helpdesk")
        drafts = [t for t in (await helpdesk.call("get_conversation", {"id": 7}))["threads"] if t["type"] == "draft"]
        assert len(drafts) == 1 and "(reference #107)" in drafts[0]["body"]  # round 10: the number the customer sees
    finally:
        await athena.stop()
