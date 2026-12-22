from __future__ import annotations

import sys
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


async def test_poll_only_opens_conversations_whose_thread_count_moved(helpdesk):
    await helpdesk.poll()
    opened = (await helpdesk.call("call_counts", {}))["get_conversation"]
    assert await helpdesk.poll() == []
    assert (await helpdesk.call("call_counts", {}))["get_conversation"] == opened

    await helpdesk.call("customer_writes", {"conversation_id": 9, "body": "Any news?"})
    events = await helpdesk.poll()
    assert [e.payload["body"] for e in events] == ["Any news?"]
    assert (await helpdesk.call("call_counts", {}))["get_conversation"] == opened + 1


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
