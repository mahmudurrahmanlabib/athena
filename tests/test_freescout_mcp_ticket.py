"""Issue #178 over freescout-mcp: the status, close and tags an approved reply sets, by the same rules as the API module.

A person approves every change; a close is skipped when the reply's writer hadn't read everything; tags are only ones the
helpdesk has, inside `tag_prefixes`, at most ten; a reply saved as a FreeScout draft changes nothing on the ticket.
freescout-mcp is the fake in fixtures/fake_freescout_mcp.py.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from typing import Any

import pytest
from sqlalchemy import select

from athena import ticket_changes
from athena.connectors import freescout as fs_mod
from athena.db import Draft, Message
from athena.dispatch import DispatchError
from test_freescout_mcp_send import World, open_world  # noqa: F401  (open_world is a fixture)

from conftest import hold_case

TICKET_TOOLS = "send_reply,add_note,list_tags,add_tag,remove_tag"
ON = {"allow_close_on_send": True, "allow_tags_on_send": True}
READ = ["70", "71", "72"]  # every thread conversation 7 starts with


async def ticket_world(open_world, tools: str = TICKET_TOOLS, **settings: Any) -> World:
    return await open_world(tools, **{**ON, **settings})


def closing(w: World, seen: list[str] | None = READ, kind: str = "reply", **ticket: Any):
    meta: dict[str, Any] = {"ticket": {"close": True, **ticket}}
    if seen is not None:
        meta[ticket_changes.SEEN] = seen
    return w.draft(kind=kind, meta=meta)


def tagging(w: World, **ticket: Any):
    return w.draft(meta={"ticket": ticket, ticket_changes.SEEN: READ})


async def record(w: World) -> dict[str, Any]:
    return await w.conn.call("ticket_record", {})


def timeline(w: World) -> list[str]:
    with w.athena.db.session() as s:
        return [m.body for m in s.scalars(select(Message).where(Message.case_id == w.case_id))]


# ----- the status and the close ---------------------------------------------------------------------------------------


async def test_an_approved_close_is_sent_with_the_reply_in_one_call(open_world):
    w = await ticket_world(open_world)
    d = closing(w)
    assert (await w.approve(d)).status == "sent"
    rec = await record(w)
    assert [s.get("status") for s in rec["sent"]] == ["closed"] and rec["status"]["7"] == "closed"
    assert await w.calls("send_reply") == 1 and w.audits("dispatch.close_skipped") == []
    [sent] = w.audits("dispatch.sent")
    assert sent.detail["ticket_status"] == "closed"


async def test_a_close_is_skipped_when_the_customer_wrote_after_the_writer_read_the_ticket(open_world):
    w = await ticket_world(open_world)
    d = closing(w)
    await w.conn.call("customer_writes", {"conversation_id": 7, "body": "One more thing"})
    assert (await w.approve(d)).status == "sent"
    rec = await record(w)
    assert [s.get("status") for s in rec["sent"]] == [None] and rec["status"]["7"] == "active"
    [skipped] = w.audits("dispatch.close_skipped")
    assert skipped.detail["reason"] == "the customer wrote after this reply's writer read the ticket"


async def test_a_close_is_skipped_when_the_draft_doesnt_say_what_it_was_written_from(open_world):
    w = await ticket_world(open_world)
    await w.approve(closing(w, seen=None))
    assert [s.get("status") for s in (await record(w))["sent"]] == [None]
    [skipped] = w.audits("dispatch.close_skipped")
    assert "doesn't know which messages" in skipped.detail["reason"]


async def test_a_close_is_skipped_when_the_ticket_cant_be_read_before_it(open_world, monkeypatch):
    w = await ticket_world(open_world)
    d = closing(w)
    real = fs_mod.McpConnection.call

    async def call(self, name: str, arguments: dict[str, Any]) -> Any:
        if name == "get_conversation" and arguments.get("max_threads") == fs_mod.MCP_MAX_THREADS:
            raise RuntimeError("Error: fetch failed")
        return await real(self, name, arguments)

    monkeypatch.setattr(fs_mod.McpConnection, "call", call)
    await w.approve(d)
    assert [s.get("status") for s in (await record(w))["sent"]] == [None]
    [skipped] = w.audits("dispatch.close_skipped")
    assert "couldn't read the ticket" in skipped.detail["reason"]


async def test_closing_turned_off_after_approval_sends_the_reply_and_leaves_the_ticket_open(open_world, monkeypatch):
    w = await ticket_world(open_world, status_after_reply="pending")
    d = closing(w)
    real = w.conn.setting
    monkeypatch.setattr(w.conn, "setting", lambda name, *a: False if name == "allow_close_on_send" else real(name, *a))
    await w.approve(d)
    assert [s.get("status") for s in (await record(w))["sent"]] == ["pending"]
    [skipped] = w.audits("dispatch.close_skipped")
    assert "turned off" in skipped.detail["reason"]


@pytest.mark.parametrize("setting, kind, status", [(None, "reply", None), ("pending", "reply", "pending"),
                                                   (None, "info_request", "pending"), ("active", "followup", "active")])
async def test_the_status_a_send_leaves_the_conversation_in(open_world, setting, kind, status):
    w = await ticket_world(open_world, **({"status_after_reply": setting} if setting else {}))
    await w.approve(w.draft(kind=kind))
    assert [s.get("status") for s in (await record(w))["sent"]] == [status]


# ----- a reply saved as a FreeScout draft -----------------------------------------------------------------------------


@pytest.mark.parametrize("tools, send_replies, words", [(TICKET_TOOLS, False, "saves replies as FreeScout drafts"),
                                                         ("add_note,list_tags,add_tag,remove_tag", True, "no send_reply tool")])
async def test_a_connection_that_saves_drafts_writes_the_draft_without_the_ticket_change(open_world, tools, send_replies, words):
    w = await ticket_world(open_world, tools, send_replies=send_replies)
    ticket, notes = await ticket_changes.check(w.conn, "reply", {"close": True, "tags_add": ["billing"]})
    assert ticket == {} and len(notes) == 1 and words in notes[0]
    assert await w.calls("list_tags") == 0


async def test_an_approved_change_on_a_reply_saved_as_a_draft_is_skipped_in_words(open_world):
    w = await ticket_world(open_world, send_replies=False)
    d = closing(w, tags_add=["billing"])
    assert (await w.approve(d)).status == "sent"
    assert len(await w.threads("draft")) == 1 and await w.calls("add_tag") == 0 and await w.calls("send_reply") == 0
    [skipped] = w.audits("dispatch.close_skipped")
    assert "saved as a FreeScout draft" in skipped.detail["reason"]
    assert any("saved as a FreeScout draft" in line for line in timeline(w))
    assert w.audits("dispatch.tags_set") == [] and w.audits("dispatch.tags_failed") == []


# ----- tags -----------------------------------------------------------------------------------------------------------


async def test_tags_are_added_and_removed_after_the_send_without_creating_any(open_world):
    w = await ticket_world(open_world)
    await w.conn.call("add_tag", {"conversation_id": 7, "tags": ["vip"]})
    ticket, notes = await ticket_changes.check(w.conn, "reply", {"tags_add": ["BILLING", "athena-done"], "tags_remove": ["vip"]})
    assert ticket == {"tags_add": ["billing", "athena-done"], "tags_remove": ["vip"]} and notes == []
    await w.approve(tagging(w, **ticket))
    rec = await record(w)
    assert rec["tags"]["7"] == ["billing", "athena-done"] and rec["created"] == []
    [done] = w.audits("dispatch.tags_set")
    assert done.detail["tags_added"] == ["billing", "athena-done"] and done.detail["tags_removed"] == ["vip"]


@pytest.mark.parametrize("asked, words", [(["bilxing"], "isn't a tag in the helpdesk"),
                                          (["vip"], "is outside tag_prefixes")])
async def test_an_unknown_tag_or_one_outside_tag_prefixes_is_refused(open_world, asked, words):
    w = await ticket_world(open_world, tag_prefixes="billing athena-")
    with pytest.raises(ValueError, match=words):
        await ticket_changes.check(w.conn, "reply", {"tags_add": asked})
    assert (await record(w))["created"] == []


def test_more_than_ten_tags_is_refused():
    with pytest.raises(ValueError):
        ticket_changes.clean(tags_add=[f"t{i}" for i in range(ticket_changes.MAX_TAGS + 1)])


@pytest.mark.parametrize("mode, words", [("missing", "Tags module"), ("page", "only see the tags on one page")])
async def test_a_tag_list_freescout_mcp_cant_search_is_never_taken_as_whole(open_world, mode, words):
    w = await ticket_world(open_world)
    await w.behave(tags=mode)
    ticket, notes = await ticket_changes.check(w.conn, "reply", {"close": True, "tags_add": ["billing-refund"]})
    assert ticket == {"close": True} and len(notes) == 1 and notes[0].endswith("so the tag change was left out")
    assert words in notes[0]  # this reason, not any error from inside the tag search
    with pytest.raises(ValueError, match="so the tag change wasn't saved") as refused:
        await ticket_changes.check(w.conn, "reply", {"tags_add": ["billing-refund"]}, strict=True)
    assert words in str(refused.value)


async def test_a_server_without_the_tag_tools_keeps_the_close_and_leaves_the_tags_out(open_world):
    w = await ticket_world(open_world, "send_reply,add_note,list_tags")
    ticket, notes = await ticket_changes.check(w.conn, "reply", {"close": True, "tags_add": ["billing"]})
    assert ticket == {"close": True} and "add_tag" in notes[0] and "remove_tag" in notes[0]


async def test_tags_are_checked_again_right_before_they_are_set(open_world):
    w = await ticket_world(open_world, tag_prefixes="billing")
    d = tagging(w, tags_add=["athena-done"])  # as if checked while the prefixes allowed it
    await w.approve(d)
    assert await w.calls("add_tag") == 0 and (await record(w))["created"] == []
    [failed] = w.audits("dispatch.tags_failed")
    assert "outside tag_prefixes" in failed.detail["error"] and not failed.detail.get("unsure")


@pytest.mark.parametrize("mode, unsure", [("refused", False), ("lost", True)])
async def test_a_tag_call_that_fails_leaves_the_reply_sent_once_and_says_whether_it_may_have_landed(open_world, mode, unsure):
    w = await ticket_world(open_world)
    d = tagging(w, tags_add=["billing"])
    await w.behave(tag_write=mode)
    assert (await w.approve(d)).status == "sent" and w.outbound(d).status == "sent"
    [failed] = w.audits("dispatch.tags_failed")
    assert bool(failed.detail.get("unsure")) is unsure
    assert await w.calls("send_reply") == 1 and await w.calls("add_tag") == 1


def unreadable_list(out: dict[str, Any]) -> Any:
    return [out]


def unlistable_before(out: dict[str, Any]) -> Any:
    return {**out, "tags_before": 5}


def added_as_text(out: dict[str, Any]) -> Any:
    return {**out, "added": "billing"}


def no_added(out: dict[str, Any]) -> Any:
    """freescout-mcp always says what it added, even when nothing was ("added": []); an answer without it is unreadable."""
    return {k: v for k, v in out.items() if k != "added"}


def empty(out: dict[str, Any]) -> Any:
    return {}


@pytest.mark.parametrize("answer", [unreadable_list, unlistable_before, added_as_text, no_added, empty])
async def test_an_answer_athena_cant_read_after_a_tag_write_is_recorded_as_unsure(open_world, monkeypatch, answer):
    """add_tag ran (the tag is on the ticket), but its answer can't be read: the ticket may have changed, so the record
    says so, as for a lost answer."""
    w = await ticket_world(open_world)
    d = tagging(w, tags_add=["billing"])
    real = fs_mod.McpConnection.call

    async def call(self, name: str, arguments: dict[str, Any]) -> Any:
        text = await real(self, name, arguments)
        return json.dumps(answer(json.loads(text))) if name == "add_tag" else text

    monkeypatch.setattr(fs_mod.McpConnection, "call", call)
    assert (await w.approve(d)).status == "sent" and await w.calls("add_tag") == 1
    [failed] = w.audits("dispatch.tags_failed")
    assert failed.detail.get("unsure") is True
    assert "freescout-mcp's answer to add_tag" in failed.detail["error"] and w.audits("dispatch.tags_set") == []


async def test_a_remove_tag_answer_without_its_removed_list_is_recorded_as_unsure(open_world, monkeypatch):
    w = await ticket_world(open_world)
    await w.conn.call("add_tag", {"conversation_id": 7, "tags": ["vip"]})
    d = tagging(w, tags_remove=["vip"])
    real = fs_mod.McpConnection.call

    async def call(self, name: str, arguments: dict[str, Any]) -> Any:
        text = await real(self, name, arguments)
        return json.dumps({k: v for k, v in json.loads(text).items() if k != "removed"}) if name == "remove_tag" else text

    monkeypatch.setattr(fs_mod.McpConnection, "call", call)
    assert (await w.approve(d)).status == "sent" and await w.calls("remove_tag") == 1
    [failed] = w.audits("dispatch.tags_failed")
    assert failed.detail.get("unsure") is True and "freescout-mcp's answer to remove_tag" in failed.detail["error"]
    assert w.audits("dispatch.tags_set") == []


async def test_a_send_that_cannot_be_confirmed_changes_no_tags(open_world):
    w = await ticket_world(open_world)
    d = tagging(w, tags_add=["billing"])
    await w.behave(reply="possibly_sent")
    with pytest.raises(DispatchError, match="not confirmed"):
        await w.approve(d)
    assert await w.calls("add_tag") == 0 and await w.calls("list_tags") == 0
    assert w.audits("dispatch.tags_set") == [] and w.audits("dispatch.tags_failed") == []


async def test_no_call_changes_the_assignee(open_world):
    w = await ticket_world(open_world)
    await w.approve(closing(w, tags_add=["billing"]))
    assert all("assignee_id" not in s and "user_id" not in s for s in (await record(w))["sent"])
    assert await w.calls("assign_conversation") == 0


# ----- review 8: the close-read answers that never close, on a session that may have dropped ----------------------------


def close_read(arguments: dict[str, Any]) -> bool:
    return arguments.get("max_threads") == fs_mod.MCP_MAX_THREADS


def answering(monkeypatch, change: Any) -> None:
    """freescout-mcp's answer to the read right before a close, as `change` makes it (None: no answer at all)."""
    real = fs_mod.McpConnection.call

    async def call(self, name: str, arguments: dict[str, Any]) -> Any:
        if name == "get_conversation" and close_read(arguments):
            if change is None:
                await asyncio.sleep(3600)
            conv = json.loads(await real(self, name, arguments))
            change(conv)
            return json.dumps(conv)
        return await real(self, name, arguments)

    monkeypatch.setattr(fs_mod.McpConnection, "call", call)


def new_customer_thread_without_id(conv: dict[str, Any]) -> None:
    conv["threads"].append({"type": "customer", "date": "Oct 29, 2026 09:00", "body": "PLEASE DO NOT CLOSE, still broken"})


CANT = "Athena couldn't read the ticket in FreeScout before closing it"
NO_ID = f"{CANT} (freescout-mcp's answer had a message without its id, or none at all)"
MERGED = "the conversation was merged into another in FreeScout"


@pytest.mark.parametrize("change, reason", [
    pytest.param(lambda c: c.update(id=8), f"{CANT} (freescout-mcp's answer wasn't this conversation)", id="another-conversation"),
    pytest.param(lambda c: c.update(threads=[]), NO_ID, id="no-threads"),
    pytest.param(new_customer_thread_without_id, NO_ID, id="a-thread-without-its-id"),
    pytest.param(None, f"{CANT} (no answer in time)", id="no-answer"),
    pytest.param(lambda c: c.update(merged_into=9), MERGED, id="merged"),
    pytest.param(lambda c: c.update(mergedIntoId=9), MERGED, id="merged-id"),
    pytest.param(lambda c: c.update(state="merged"), MERGED, id="merged-state"),
    pytest.param(lambda c: c.update(state="deleted"), "the conversation was deleted in FreeScout", id="deleted"),
    pytest.param(lambda c: c.update(threads=[t for t in c["threads"] if t["thread_id"] != 71]),
                 "a message this reply's writer read is no longer in the ticket in FreeScout", id="a-read-thread-is-gone"),
])
async def test_a_close_read_that_cant_stand_behind_the_close_sends_the_reply_and_leaves_the_ticket_open(open_world, monkeypatch,
                                                                                                         change, reason):
    monkeypatch.setattr(fs_mod, "CLOSE_READ_SECONDS", 0.5, raising=False)
    w = await ticket_world(open_world)
    d = closing(w)
    answering(monkeypatch, change)
    assert (await asyncio.wait_for(w.approve(d), 15)).status == "sent"
    assert [s.get("status") for s in (await record(w))["sent"]] == [None]
    [skipped] = w.audits("dispatch.close_skipped")
    assert skipped.detail["reason"] == reason


async def test_a_close_read_that_drops_the_session_still_sends_the_reply_once_without_the_close(open_world, monkeypatch):
    w = await ticket_world(open_world)
    d = closing(w)
    real = fs_mod.McpConnection.call

    async def call(self, name: str, arguments: dict[str, Any]) -> Any:
        if name == "get_conversation" and close_read(arguments):
            raise ConnectionError("the server process went away")  # call() drops this session
        return await real(self, name, arguments)

    monkeypatch.setattr(fs_mod.McpConnection, "call", call)
    assert (await w.approve(d)).status == "sent"
    assert [s.get("status") for s in (await record(w))["sent"]] == [None]
    [skipped] = w.audits("dispatch.close_skipped")
    assert "couldn't read the ticket" in skipped.detail["reason"]


# ----- round 8 C, D, E: a dropped or slow session never turns "nothing sent" into "may have been sent" ------------------


async def test_a_fresh_session_without_send_reply_refuses_the_send_instead_of_leaving_it_unknown(open_world, monkeypatch):
    w = await ticket_world(open_world)
    d = closing(w)
    real_call, real_open = fs_mod.McpConnection.call, fs_mod.McpConnection.open

    async def call(self, name: str, arguments: dict[str, Any]) -> Any:
        if name == "get_conversation" and close_read(arguments):
            raise ConnectionError("the server process went away")  # call() drops this session
        return await real_call(self, name, arguments)

    async def open_(self, timeout: float = 30.0) -> None:  # the server came back without FREESCOUT_REPLY_ENABLED
        await real_open(self, timeout)
        self.tools = [t for t in self.tools if t.name != "send_reply"]

    monkeypatch.setattr(fs_mod.McpConnection, "call", call)
    monkeypatch.setattr(fs_mod.McpConnection, "open", open_)
    with pytest.raises(DispatchError, match="send_reply"):
        await w.approve(d)
    assert w.outbound(d).status == "refused" and w.audits("dispatch.unknown") == []
    assert w.get(d).status == "pending"  # back in review: nothing was handed over
    [refused] = w.audits("dispatch.refused")
    assert "send_reply" in refused.detail["reason"]


async def test_a_close_read_that_times_out_doesnt_break_another_tickets_send(open_world, monkeypatch):
    """The fake server really is slow: ticket 7's read is cut off at CLOSE_READ_SECONDS while ticket 8's send_reply is
    still running on the same session. Both replies go out once, the session stays, and a later call gets its own answer."""
    monkeypatch.setattr(fs_mod, "CLOSE_READ_SECONDS", 0.5, raising=False)
    w = await ticket_world(open_world)
    seven = closing(w)
    other = w.athena.dispatcher.create_draft(kind="reply", body="Your invoice is attached.", case_id=hold_case(w.athena, "helpdesk", "8"))
    await w.behave(slow={"close_read:7": 2.0, "send_reply:8": 1.5})
    session = w.conn._conn
    assert session is not None

    async def eight() -> Draft:
        while "close_read:7" not in (await w.conn.call("slow_started", {}))["started"]:
            await asyncio.sleep(0.02)
        return await w.approve(other)  # its send_reply runs 1.5 s, past the moment ticket 7's read is cut off

    started = asyncio.get_running_loop().time()
    done = await asyncio.wait_for(asyncio.gather(w.approve(seven), eight()), 20)
    assert [x.status for x in done] == ["sent", "sent"]
    assert w.outbound(other).status == "sent" and w.audits("dispatch.unknown") == []
    assert (await w.conn.call("slow_started", {}))["started"] == ["close_read:7", "send_reply:8"]
    assert w.conn._conn is session  # the same session throughout
    [skipped] = w.audits("dispatch.close_skipped")
    assert "no answer in time" in skipped.detail["reason"]
    # After the slow read's two seconds have passed, a call on that session gets its own answer, not the late one.
    await asyncio.sleep(max(0.0, started + 2.5 - asyncio.get_running_loop().time()))
    assert (await w.conn.call("get_conversation", {"id": 9}))["id"] == 9
    sent = (await record(w))["sent"]
    assert sorted(x["conversation_id"] for x in sent) == [7, 8] and await w.calls("send_reply") == 2
    assert all("status" not in x for x in sent if x["conversation_id"] == 7)  # the close was left out
    assert w.conn._conn is session


async def test_a_connect_cut_off_by_a_time_limit_leaves_no_server_running(open_world, tmp_path):
    w = await ticket_world(open_world)
    old, w.conn._conn = w.conn._conn, None
    if old is not None:
        await old.close()
    pid_file, script = tmp_path / "server.pid", tmp_path / "silent_server.py"
    script.write_text("import os, sys, time\nopen(sys.argv[1], 'w').write(str(os.getpid()))\ntime.sleep(3600)\n")
    w.conn.server = w.conn.server.model_copy(update={"command": sys.executable, "args": [str(script), str(pid_file)], "url": None})
    before = {t for t in asyncio.all_tasks() if not t.done()}
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(1.5):
            await w.conn._connect()
    pid = int(pid_file.read_text())
    for _ in range(50):  # the stdio client gives the server two seconds to leave, then ends it
        if not alive(pid):
            break
        await asyncio.sleep(0.1)
    assert not alive(pid) and w.conn._conn is None
    await asyncio.sleep(0)
    assert {t for t in asyncio.all_tasks() if not t.done()} - before - {asyncio.current_task()} == set()


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True
