"""Issue #55: an approved reply emailed through freescout-mcp's send_reply, once, with Athena's assessment as a note.

freescout-mcp is the fake in fixtures/fake_freescout_mcp.py: nothing here reaches a real FreeScout.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy import select

from athena import connector_tests
from athena.connectors import freescout as fs_mod
from athena.connectors.freescout import FreeScoutMcp, assessment_note
from athena.db import Approval, AuditEvent, Case, Draft, Message, Outbound, now
from athena.dispatch import DispatchError
from athena.runtime import Athena
from athena.tooling import ToolContext
from test_connections import build, csrf, signed_in
from test_freescout_mcp import helpdesk_config

from conftest import FakeClient, hold_case, make_config

SEND_TOOLS = "send_reply,add_note"
REPLY = "Clear the export cache, then try again."


class World:
    """An Athena whose helpdesk is the fake freescout-mcp, with one case on its conversation 7."""

    def __init__(self, athena: Athena):
        self.athena, self.case_id = athena, hold_case(athena, "helpdesk", "7")
        self.conn: FreeScoutMcp = athena.connectors.get("helpdesk")  # type: ignore[assignment]
        self.told: list[tuple[str | None, str]] = []
        notify = athena.dispatcher.notify_team

        async def notify_team(text: str, **more: Any) -> None:
            self.told.append((more.get("kind"), text))
            await notify(text, **more)

        athena.dispatcher.notify_team = notify_team  # type: ignore[method-assign]

    def draft(self, body: str = REPLY, kind: str = "reply", **fields: Any) -> Draft:
        return self.athena.dispatcher.create_draft(kind=kind, body=body, case_id=self.case_id, **fields)

    async def approve(self, d: Draft) -> Draft:
        d = self.get(d)
        return await self.athena.dispatcher.approve(d.id, "agent", revision=d.revision, content_hash=d.content_hash)

    def get(self, d: Draft) -> Draft:
        return self.athena.dispatcher.get(d.id)  # type: ignore[return-value]

    def outbound(self, d: Draft) -> Outbound | None:
        with self.athena.db.session() as s:
            return s.scalars(select(Outbound).where(Outbound.draft_id == d.id)).one_or_none()

    def audits(self, action: str) -> list[AuditEvent]:
        with self.athena.db.session() as s:
            return list(s.scalars(select(AuditEvent).where(AuditEvent.action == action)))

    async def behave(self, **settings: Any) -> None:
        await self.conn.call("behave", {"settings": json.dumps(settings)})

    async def calls(self, tool: str) -> int:
        return (await self.conn.call("call_counts", {})).get(tool, 0)

    async def threads(self, type: str | None = None) -> list[dict[str, Any]]:
        found = (await self.conn.call("get_conversation", {"id": 7}))["threads"]
        return [t for t in found if t["thread_id"] > 72 and type in (None, t["type"])]


@pytest.fixture
async def open_world(tmp_path) -> AsyncIterator[Any]:
    made: list[World] = []

    async def make(tools: str = SEND_TOOLS, policy: dict[str, Any] | None = None, **settings: Any) -> World:
        config = make_config(tmp_path, connectors=[helpdesk_config(**{"send_replies": True, "env": {"FAKE_TOOLS": tools}, **settings})])
        for key, value in (policy or {}).items():
            setattr(config.policy, key, value)
        world = World(Athena(config, client=FakeClient([])))
        await world.conn.start()
        made.append(world)
        return world

    yield make
    for world in made:
        await world.conn.stop()


# ----- what an approval does ------------------------------------------------------------------------------------------


async def test_an_approved_reply_is_emailed_once_with_the_assessment_as_a_note(open_world):
    w = await open_world()
    d = w.draft(internal_summary="The export job reads a stale cache.", confidence=0.82, evidence=["docs: Exports > Cache"])
    assert await w.calls("send_reply") == 0  # nothing before the approval
    assert (await w.approve(d)).status == "sent"
    [sent] = await w.threads("message")
    assert sent["body"] == f"<div>{fs_mod.as_html(REPLY)}</div>" and await w.threads("draft") == []
    assert w.outbound(d).status == "sent" and w.outbound(d).provider_ref == str(sent["thread_id"])
    [note] = await w.threads("note")
    for words in ("stale cache", "Confidence: 82%", "docs: Exports"):
        assert words in note["body"]
    assert [a.detail["draft_id"] for a in w.audits("helpdesk.note_added")] == [d.id]
    # Nothing sends it a second time.
    await w.athena.dispatcher.execute(d.id, actor="agent")
    with pytest.raises(DispatchError):
        await w.approve(d)
    assert await w.calls("send_reply") == 1 and await w.calls("add_note") == 1


async def test_a_draft_nobody_approved_is_not_sent(open_world):
    w = await open_world()
    d = await w.athena.dispatcher.submit(w.draft())
    with pytest.raises(DispatchError, match="lacks a valid approval"):
        await w.athena.dispatcher.execute(d.id)
    assert await w.calls("send_reply") == 0 and w.get(d).status == "pending"


@pytest.mark.parametrize("tools, send_replies", [(SEND_TOOLS, False), (SEND_TOOLS, None), ("add_note", True)])
async def test_a_reply_is_saved_as_a_draft_when_sending_is_off_or_the_server_cannot_send(open_world, tools, send_replies):
    w = await open_world(tools, send_replies=send_replies)
    assert not w.conn.reaches_customer
    assert (await w.approve(w.draft(internal_summary="Why"))).status == "sent"
    assert len(await w.threads("draft")) == 1 and await w.threads("message") == [] and await w.threads("note") == []
    assert await w.calls("send_reply") == 0


async def test_markup_in_a_reply_is_text_to_the_customer(open_world):
    w = await open_world()
    await w.approve(w.draft('Use <script>alert(1)</script> & "quotes"'))
    [sent] = await w.threads("message")
    assert "<script>" not in sent["body"] and "&lt;script&gt;" in sent["body"]


async def test_an_info_request_sets_the_conversation_to_pending_and_a_reply_leaves_it(open_world, monkeypatch):
    w = await open_world()
    seen: list[dict[str, Any]] = []
    real = fs_mod.McpConnection.call

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        if name == "send_reply":
            seen.append(arguments)
        return await real(self, name, arguments)

    monkeypatch.setattr(fs_mod.McpConnection, "call", call)
    await w.approve(w.draft())
    await w.approve(w.draft("Which version do you run?", kind="info_request"))
    assert [a.get("status") for a in seen] == [None, "pending"]


# ----- a send that can't be confirmed ---------------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["possibly_sent", "danger", "crash", "garbled", "error"])
async def test_a_send_that_cannot_be_confirmed_is_unknown_and_never_repeated(open_world, mode):
    w = await open_world()
    d = w.draft()
    await w.behave(reply=mode)
    with pytest.raises(DispatchError, match="not confirmed"):
        await w.approve(d)
    assert w.outbound(d).status == "unknown" and w.get(d).status == "failed"
    assert [k for k, _ in w.told if k == "delivery_unknown"] == ["delivery_unknown"]
    before = await w.calls("send_reply")  # a crash loses the fake's memory, so count from here
    if mode != "crash":
        await w.behave(reply="ok")
    with pytest.raises(DispatchError, match="answered|not sent again"):
        await w.athena.dispatcher.execute(d.id, actor="agent")
    with pytest.raises(DispatchError):
        await w.approve(d)
    await w.athena.supervisor.tick()
    assert await w.calls("send_reply") == before and w.outbound(d).attempts == 1


async def test_a_send_with_no_answer_in_time_is_unknown(open_world, monkeypatch):
    w = await open_world()
    real = fs_mod.McpConnection.call

    async def slow(self, name: str, arguments: dict[str, Any]) -> str:
        if name == "send_reply":
            await fs_mod.asyncio.sleep(30)
        return await real(self, name, arguments)

    monkeypatch.setattr(fs_mod.McpConnection, "call", slow)
    monkeypatch.setattr(fs_mod, "MCP_SEND_TIMEOUT", 0.05)
    d = w.draft()
    with pytest.raises(DispatchError, match="not confirmed"):
        await w.approve(d)
    assert w.outbound(d).status == "unknown"


async def test_the_words_of_an_unknown_send_are_not_resent_even_when_freescout_shows_no_reply(open_world):
    w = await open_world()
    d = w.draft()
    with w.athena.db.session() as s:  # as the supervisor leaves a send that a restart cut short
        s.add(Outbound(draft_id=d.id, idempotency_key=f"{d.id}:r{d.revision}", connector="helpdesk", status="unknown", attempts=1))
    with pytest.raises(DispatchError, match="not sent again"):
        await w.approve(d)
    assert await w.calls("send_reply") == 0


async def test_after_an_unknown_send_nothing_goes_out_without_a_person(open_world):
    w = await open_world()
    first, auto = w.draft(), w.draft("Did that help?", kind="followup", required_level=2)
    with w.athena.db.session() as s:
        s.add(Outbound(draft_id=first.id, idempotency_key=f"{first.id}:r1", connector="helpdesk", status="unknown", attempts=1))
    with pytest.raises(DispatchError, match="needs a person"):
        await w.athena.dispatcher.execute(auto.id, actor="policy")
    assert await w.calls("send_reply") == 0
    await w.approve(w.draft("A new answer, written after a look in FreeScout."))
    assert await w.calls("send_reply") == 1
    await w.athena.dispatcher.execute(auto.id, actor="policy")  # a later message was confirmed
    assert await w.calls("send_reply") == 2


async def test_after_an_unknown_send_auto_send_does_not_count_as_a_person(open_world):
    w = await open_world()
    first = w.draft()
    with w.athena.db.session() as s:
        s.add(Outbound(draft_id=first.id, idempotency_key=f"{first.id}:r1", connector="helpdesk", status="unknown", attempts=1))
    d = await w.athena.dispatcher.submit(w.draft("Another answer."))
    with pytest.raises(DispatchError, match="needs a person"):
        await w.athena.dispatcher.approve(d.id, "agent", revision=d.revision, content_hash=d.content_hash, via="auto_send",
                                          strict_helpdesk_check=True)
    assert await w.calls("send_reply") == 0 and w.get(d).status == "pending"
    with w.athena.db.session() as s:
        assert s.scalars(select(Approval).where(Approval.draft_id == d.id)).all() == []
    assert (await w.approve(d)).status == "sent" and await w.calls("send_reply") == 1  # a person may


# ----- a send that didn't happen --------------------------------------------------------------------------------------


@pytest.mark.parametrize("mode, reason", [("refused", "mailbox is not allowed"), ("signed_out", "session expired")])
async def test_a_refused_send_goes_back_to_review_and_can_be_approved_again(open_world, mode, reason):
    w = await open_world()
    d = w.draft()
    await w.behave(reply=mode)
    with pytest.raises(DispatchError, match=reason):
        await w.approve(d)
    assert w.get(d).status == "pending" and w.outbound(d).status == "refused" and await w.threads() == []
    await w.behave(reply="ok")
    assert (await w.approve(d)).status == "sent" and len(await w.threads("message")) == 1


async def test_a_newer_answer_from_a_teammate_stops_the_send(open_world):
    w = await open_world()
    d = w.draft()
    await w.conn.call("teammate_replies", {"conversation_id": 7, "body": "Fixed it for you"})
    with pytest.raises(DispatchError):
        await w.approve(d)
    assert await w.calls("send_reply") == 0 and w.outbound(d) is None


async def test_a_reply_waits_when_freescout_cannot_be_read_before_the_send(open_world):
    w = await open_world()
    d = w.draft()
    await w.behave(broken=[7])
    with pytest.raises(DispatchError, match="couldn't confirm"):
        await w.approve(d)
    assert await w.calls("send_reply") == 0 and w.get(d).status == "pending" and w.outbound(d) is None
    with w.athena.db.session() as s:
        assert s.scalars(select(Approval).where(Approval.draft_id == d.id)).all() == []
        assert any("waiting for review again" in m.body for m in s.scalars(select(Message).where(Message.case_id == w.case_id)))
    await w.behave(broken=[])
    assert (await w.approve(d)).status == "sent"


async def test_a_session_that_died_before_the_send_is_opened_again(open_world):
    w = await open_world()
    d = w.draft()
    with pytest.raises(Exception):  # noqa: B017, PT011 - whatever the transport says
        await w.conn._conn.call("crash", {})  # type: ignore[union-attr]
    assert (await w.approve(d)).status == "sent" and len(await w.threads("message")) == 1


async def test_a_reply_too_long_for_freescout_mcp_goes_back_to_review(open_world):
    w = await open_world()
    d = w.draft("x" * fs_mod.MCP_MAX_BODY)
    with pytest.raises(DispatchError, match="too long"):
        await w.approve(d)
    assert w.get(d).status == "pending" and await w.calls("send_reply") == 0


# ----- the note -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("tools, note", [("send_reply", "ok"), (SEND_TOOLS, "refused")])
async def test_a_note_that_fails_is_audited_and_the_reply_still_counts_as_sent(open_world, tools, note):
    w = await open_world(tools)
    await w.behave(note=note)
    d = w.draft(internal_summary="Why")
    assert (await w.approve(d)).status == "sent" and w.outbound(d).status == "sent"
    [failed] = w.audits("helpdesk.note_failed")
    assert failed.detail["draft_id"] == d.id and "add" in failed.detail["error"]
    assert not any(k == "delivery_failed" for k, _ in w.told)


def test_the_note_is_short_and_says_nothing_when_there_is_nothing_to_say():
    assert assessment_note({"summary": "", "confidence": 0.9, "evidence": []}) == ""
    note = assessment_note({"summary": "s" * 9000, "confidence": None, "evidence": ["e"] * 40})
    assert len(note) <= fs_mod.NOTE_MAX and "Confidence" not in note
    assert assessment_note({"summary": "x", "evidence": ["e"] * 40}).count("- e") == fs_mod.NOTE_EVIDENCE


# ----- acknowledgments ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("auto, sent", [(False, 0), (True, 1)])
async def test_an_acknowledgment_reaches_the_customer_only_with_auto_acknowledge(open_world, auto, sent):
    w = await open_world(policy={"auto_acknowledge": auto})
    d = w.draft("We got your message.", kind="ack", required_level=2)
    await w.athena.dispatcher.submit(d)
    assert await w.calls("send_reply") == sent
    assert await w.threads("note") == []


async def test_the_fixed_text_sent_when_nobody_is_on_shift_follows_the_off_hours_switch(open_world, monkeypatch):
    w = await open_world(policy={"auto_acknowledge": False})
    monkeypatch.setattr(w.athena.offhours, "alone_on", lambda case_id: True)
    with w.athena.db.session() as s:
        s.get(Case, w.case_id).waiting_since = now()
    d = await w.athena.dispatcher.acknowledge(w.case_id, stage="held")
    assert d.status == "sent" and await w.calls("send_reply") == 1
    monkeypatch.setattr(w.athena.offhours, "alone_on", lambda case_id: False)
    assert (await w.athena.dispatcher.acknowledge(w.case_id, stage="held")).status != "sent"  # someone is on shift now
    assert await w.calls("send_reply") == 1


# ----- ticket actions -------------------------------------------------------------------------------------------------


async def test_ticket_actions_are_off_by_default_and_need_a_persons_approval(open_world):
    w = await open_world()
    assert [t.name for t in w.conn.tools()] == ["helpdesk_get_conversation"]


async def test_ticket_actions_wait_for_an_approval_and_then_run(open_world):
    w = await open_world("add_tag,set_status,close_conversation", ticket_actions=True, send_replies=False)
    tools = {t.name: t for t in w.conn.tools()}
    assert {n: t.level for n, t in tools.items() if t.level} == {
        "helpdesk_add_tag": 3, "helpdesk_set_status": 3, "helpdesk_close_conversation": 3}
    for t in tools.values():
        w.athena.toolbox.register(t)  # as Athena does when it starts
    ctx = ToolContext(case_id=w.case_id)
    for name, extra in (("add_tag", {"tags": ["billing"]}), ("set_status", {"status": "pending"}), ("close_conversation", {})):
        await w.athena.toolbox.call(f"helpdesk_{name}", {"conversation_id": "7", **extra}, ctx)
        assert await w.calls(name) == 0
        with w.athena.db.session() as s:
            d = s.scalars(select(Draft).where(Draft.kind == "action", Draft.status == "pending")).one()
        await w.approve(d)
        assert await w.calls(name) == 1


async def test_a_ticket_action_refuses_other_conversations_and_missing_tools(open_world):
    w = await open_world("add_tag", ticket_actions=True)
    tools = {t.name: t for t in w.conn.tools()}
    with pytest.raises(ValueError, match="isn't one of your cases"):
        await tools["helpdesk_add_tag"].handler({"conversation_id": "9", "tags": ["x"]}, ToolContext())
    with pytest.raises(ValueError, match="no set_status tool"):
        await tools["helpdesk_set_status"].handler({"conversation_id": "7", "status": "pending"}, ToolContext())
    assert await w.calls("add_tag") == 0


# ----- the setup page and Test connection -----------------------------------------------------------------------------


@pytest.mark.parametrize("tools, on, words", [(SEND_TOOLS, True, "sent to the customer"), ("", True, "has no send_reply tool"),
                                              (SEND_TOOLS, False, "saved as FreeScout drafts")])
async def test_the_connection_test_says_which_mode_is_active(open_world, tools, on, words):
    w = await open_world(tools, send_replies=on)
    result = await connector_tests._freescout_mcp(w.conn, False)
    assert result.ok and words in result.summary


def test_the_form_saves_the_two_switches(tmp_path, monkeypatch):
    async def no_server(self) -> None:
        return None

    monkeypatch.setattr(FreeScoutMcp, "start", no_server)
    athena = build(tmp_path, monkeypatch)
    page = "/settings/connections/freescout?mode=mcp"
    with signed_in(athena) as c:
        form = {"token": csrf(c, page), "mode": "mcp", "url": "http://127.0.0.1:9/mcp", "mailbox_id": "3", "switches": "1"}

        def saved(**more: str) -> dict[str, Any]:
            c.post("/settings/connections/freescout", data={**form, **more})
            return athena.connector_store.get("freescout-mcp").record.settings

        assert "send_replies" not in saved()  # off until someone turns it on
        assert saved(send_replies="on") == {"url": "http://127.0.0.1:9/mcp", "mailbox_id": 3, "send_replies": True, "ticket_actions": False}
        html = c.get(page).text
        assert "Sending is on, but this freescout-mcp has no send_reply tool" in html
        assert 'name="send_replies" value="on" checked' in html and 'name="ticket_actions" value="on" checked' not in html
        assert saved()["send_replies"] is False
        form.pop("switches")  # an older form, or a script, that doesn't know the switches leaves them alone
        assert saved(send_replies="on")["send_replies"] is False




def test_a_freescout_mcp_connection_is_not_brought_in_and_says_so_where_people_look(tmp_path, monkeypatch, capsys):
    import asyncio

    from markupsafe import escape

    from athena import cli, health
    from athena.db import KV
    from athena.helpdesk_sync import NOT_BROUGHT_IN, NS, bring_in

    async def no_server(self) -> None:
        return None

    monkeypatch.setattr(FreeScoutMcp, "start", no_server)
    athena = build(tmp_path, monkeypatch)
    page = "/settings/connections/freescout?mode=mcp"

    def open_rows() -> list[dict[str, Any]]:
        return [r for g in health.collect(athena)["groups"] for r in g["rows"] if r["title"].startswith("Open tickets")]

    with signed_in(athena) as c:
        c.post("/settings/connections/freescout", data={"token": csrf(c, page), "mode": "mcp", "url": "http://127.0.0.1:9/mcp"})
        assert athena.connectors.get("freescout-mcp") is not None
        assert "Open tickets:" not in c.get(page).text and open_rows() == []  # the flag is off: nothing to say
        athena.config.features["helpdesk_open_tickets"] = True
        assert str(escape(NOT_BROUGHT_IN)) in c.get(page).text

    called: list[str] = []
    for name in ("read_conversation", "read_strictly", "list_mailboxes", "call"):
        if hasattr(FreeScoutMcp, name):
            monkeypatch.setattr(FreeScoutMcp, name, lambda *a, _n=name, **kw: called.append(_n))
    result = asyncio.run(bring_in(athena, pace=0))
    assert (result.brought, result.errors, result.mailboxes) == ([], 0, {}) and called == []  # nothing read, nothing half done
    with athena.db.session() as s:
        assert [k.key for k in s.scalars(select(KV).where(KV.namespace == NS)) if "freescout-mcp" in k.key] == []

    [row] = open_rows()
    assert row["title"] == "Open tickets · freescout-mcp" and row["value"] == "Not brought in" and row["poll"] == NOT_BROUGHT_IN

    monkeypatch.setattr(cli, "_athena", lambda args: athena)
    cli.main(["sync", "helpdesk", "--missing", "--dry-run"])
    assert f"freescout-mcp: {NOT_BROUGHT_IN}" in capsys.readouterr().out
