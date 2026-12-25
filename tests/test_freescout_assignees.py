"""Issue #57: setting `assignees` brings in only the conversations of the listed FreeScout users (-1: unassigned), on the
API connector and through freescout-mcp. Both FreeScouts are fakes."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from sqlalchemy import select

from athena.config import ConnectorConfig
from athena.connectors.base import ConnectorSet
from athena.connectors.freescout import included_assignees
from athena.db import Case
from athena.runtime import Athena
from test_connections import build as console
from test_connections import csrf, signed_in
from test_freescout_mcp import arrived, helpdesk_config
from test_freescout_scope_r6 import fake  # noqa: F401  (a fixture)
from test_helpdesk_truth_r10 import build, case_for, conversation, poll, set_status, thread

from conftest import FakeClient, make_config

SAM = {"id": 7, "firstName": "Sam", "email": "sam@example.com"}
TOM = {"id": 9, "firstName": "Tom", "email": "tom@example.com"}


def refs(athena: Athena) -> set[str]:
    with athena.db.session() as s:
        return set(s.scalars(select(Case.thread_ref).where(Case.kind == "customer")))


def bodies(events: list[Any]) -> list[str]:
    return [e.payload["body"] for e in events if e.event_type == "case.message.received"]


@pytest.mark.parametrize("given, want", [({}, None), ({"assignees": []}, None), ({"assignees": [-1, "12"]}, {-1, 12}),
                                         ({"assignees": 12}, {12}), ({"assignees": "-1, 12"}, {-1, 12})])
def test_what_the_setting_may_say(given, want):
    assert included_assignees(given) == want


def test_a_name_in_the_list_is_refused_at_the_start(athena):
    for kind, more in (("freescout", {"url": "https://help.example.com", "api_key": "k"}), ("freescout_mcp", {"command": "x"})):
        with pytest.raises(ValueError, match="user ids"):
            ConnectorSet([ConnectorConfig(type=kind, name="helpdesk", assignees=["Theo"], **more)], athena.ctx)


# ----- the API connector ----------------------------------------------------------------------------------------------


def three(fake) -> None:  # noqa: F811
    for cid, owner in ((11, None), (12, SAM), (13, TOM)):
        conversation(fake, cid)
        fake.convs[cid]["assignee"] = owner


def test_only_unassigned_and_listed_conversations_become_cases(tmp_path, monkeypatch, fake):  # noqa: F811
    three(fake)
    athena = build(tmp_path, monkeypatch, assignees=[-1, 7])
    poll(athena)
    assert refs(athena) == {"11", "12"}
    assert "13" not in fake.reads()  # someone else's isn't even opened
    fake.reply(13)
    poll(athena)
    assert refs(athena) == {"11", "12"} and "13" not in fake.reads()


def test_without_the_setting_everyones_come_in(tmp_path, monkeypatch, fake):  # noqa: F811
    three(fake)
    athena = build(tmp_path, monkeypatch)
    poll(athena)
    assert refs(athena) == {"11", "12", "13"}


def test_a_tracked_ticket_that_goes_to_someone_else_reports_it_once_and_rests(tmp_path, monkeypatch, fake):  # noqa: F811
    three(fake)
    athena = build(tmp_path, monkeypatch, assignees=[-1, 7])
    poll(athena)
    conn = athena.connectors.get("freescout")
    set_status(fake, 12, "active", assignee=TOM)
    [event] = asyncio.run(conn.poll())
    assert event.event_type == "case.status.changed" and event.payload["assignee"]["external_user_id"] == "9"
    asyncio.run(athena.ingest(event))
    case = case_for(athena, "12")
    assert case.status != "closed" and case.assignee == "tom"  # still there, with its new owner
    fake.calls.clear()
    thread(fake, 12, "customer", minutes_ago=1)
    assert asyncio.run(conn.poll()) == [] and fake.reads() == []
    # Back with Sam: what the customer wrote meanwhile comes in.
    set_status(fake, 12, "active", assignee=SAM)
    assert len(bodies(asyncio.run(conn.poll()))) == 1


def test_someone_added_to_the_list_brings_in_their_open_tickets(tmp_path, monkeypatch, fake):  # noqa: F811
    three(fake)
    conversation(fake, 14)
    fake.convs[14]["assignee"] = TOM
    athena = build(tmp_path, monkeypatch, assignees=[-1])
    poll(athena)
    assert refs(athena) == {"11"}
    fake.convs[14]["status"] = "closed"
    athena.connectors.get("freescout").settings["assignees"] = [-1, 9]  # nothing changed in FreeScout
    poll(athena)
    assert refs(athena) == {"11", "13"}


def test_the_webhook_follows_the_list_too(tmp_path, monkeypatch, fake):  # noqa: F811
    three(fake)
    athena = build(tmp_path, monkeypatch, assignees=[7], webhook_secret="hook-secret")
    conn = athena.connectors.get("freescout")

    def hook(cid: int) -> list[Any]:
        return asyncio.run(conn.handle_webhook(json.dumps({"id": cid}).encode(), {"x-athena-secret": "hook-secret"}))

    assert hook(11) == [] and hook(13) == [] and len(bodies(hook(12))) == 1


# ----- freescout-mcp --------------------------------------------------------------------------------------------------


@pytest.fixture
async def mcp(tmp_path):
    """#7 unassigned, #9 mine (user 11), #20 Theo Park (12), #21 Ana Ruiz (13, whom list_assignees leaves out)."""
    athena = Athena(make_config(tmp_path, connectors=[helpdesk_config(assignees=[-1, 12])]), client=FakeClient([]))
    conn = athena.connectors.get("helpdesk")
    await conn.start()
    await conn.call("fill", {"first": 20, "count": 2, "folder": "assigned"})
    await conn.call("change", {"conversation_id": 20, "fields": '{"assignee_id": 12}'})
    await conn.call("change", {"conversation_id": 21, "fields": '{"assignee_id": 13}'})
    yield athena, conn
    await athena.stop()


async def opened(conn: Any) -> int:
    return (await conn.call("call_counts", {})).get("get_conversation", 0)


async def test_mcp_brings_in_only_unassigned_and_listed(mcp):
    _, conn = mcp
    assert arrived(await conn.poll()) == {"7", "20"}
    # #9 (Mine shows no owner) and #21 (not in list_assignees) had to be opened once to see whose they are.
    assert await opened(conn) == 4
    assert await conn.poll() == [] and await opened(conn) == 4
    assert (await conn.call("call_counts", {}))["list_assignees"] == 1


async def test_mcp_finds_a_listed_person_that_list_assignees_leaves_out(mcp):
    _, conn = mcp
    conn.settings["assignees"] = [13]
    assert arrived(await conn.poll()) == {"21"}
    conn.settings["assignees"] = [12, 13]  # the list changed, nothing in FreeScout did
    assert arrived(await conn.poll()) == {"20"}


async def test_mcp_reports_a_reassigned_ticket_once_and_leaves_it(mcp):
    athena, conn = mcp
    await athena.poll_connectors(force=True)
    await conn.call("change", {"conversation_id": 7, "fields": '{"assignee_id": 11, "folder": "assigned"}'})
    [event] = await conn.poll()
    assert event.event_type == "case.status.changed"
    assert event.payload["assignee"] == {"external_user_id": "11", "name": "Mina Cole", "email": None, "own": True}
    await conn.call("customer_writes", {"conversation_id": 7, "body": "Hello?"})
    before = await opened(conn)
    assert await conn.poll() == [] and await opened(conn) == before
    assert "7" in refs(athena)
    await conn.call("change", {"conversation_id": 7, "fields": '{"assignee_id": 12, "folder": "assigned"}'})
    assert bodies(await conn.poll()) == ["Hello?"]


async def test_mcp_two_people_with_one_name_are_told_apart(mcp, monkeypatch):
    _, conn = mcp
    conn._people = (1e12, {"Theo Park": {12, 40}})
    assert arrived(await conn.poll()) == {"7", "20"}


async def test_mcp_a_listed_person_who_shares_a_name_is_found_when_list_assignees_leaves_them_out(mcp):
    _, conn = mcp
    conn.settings["assignees"] = [40]
    conn._people = (1e12, {"Theo Park": {12}})
    await conn.call("change", {"conversation_id": 20, "fields": '{"assignee_id": 40, "assignee_name": "Theo Park"}'})
    assert arrived(await conn.poll()) == {"20"}


@pytest.mark.parametrize("folders", [["unassigned", "mine", "assigned"], ["assigned", "mine", "unassigned"]])
async def test_mcp_a_ticket_listed_in_two_folders_is_read_and_reported_once(mcp, folders):
    athena, conn = mcp
    conn.settings["folders"] = folders
    await athena.poll_connectors(force=True)
    await conn.call("change", {"conversation_id": 7, "fields": '{"assignee_id": 11, "folder": "mine", "also": "assigned"}'})
    [event] = await conn.poll()
    assert event.event_type == "case.status.changed" and event.payload["assignee"]["external_user_id"] == "11"
    before = await opened(conn)
    assert await conn.poll() == [] and await conn.poll() == [] and await opened(conn) == before
    await conn.call("customer_writes", {"conversation_id": 7, "body": "Hello?"})
    assert await conn.poll() == [] and await opened(conn) <= before + 1  # Mina isn't on the list: nothing more to report


async def test_mcp_a_ticket_that_goes_and_comes_back_is_reported_both_times(mcp):
    athena, conn = mcp
    await athena.poll_connectors(force=True)
    await conn.call("change", {"conversation_id": 7, "fields": '{"assignee_id": 12, "folder": "assigned"}'})
    assert [e.payload["assignee"]["external_user_id"] for e in await conn.poll()] == ["12"]
    await conn.call("change", {"conversation_id": 7, "fields": '{"assignee_id": null, "folder": "unassigned"}'})
    assert [e.payload["assignee"] for e in await conn.poll()] == [None]


@pytest.mark.parametrize("wanted, first, start", [([11], "unassigned", None), ([], "assigned", 12), ([], "unassigned", None)])
async def test_mcp_a_ticket_that_becomes_ours_while_the_poll_reads_is_reported(mcp, monkeypatch, wanted, first, start):
    athena, conn = mcp
    conn.settings.update(assignees=[], folders=["unassigned", "mine", "assigned"])
    await athena.poll_connectors(force=True)
    conn.settings.update(assignees=wanted, folders=[first, "mine"])
    away = json.dumps({"assignee_id": start, "folder": first})
    await conn.call("change", {"conversation_id": 7, "fields": away})
    await conn.call("teammate_replies", {"conversation_id": 7, "body": "One moment"})
    real, moved = conn.call, []

    async def call(tool: str, arguments: dict[str, Any]) -> Any:
        if tool == "list_conversations" and arguments["folder"] == "mine" and not moved:
            moved.append(await real("change", {"conversation_id": 7, "fields": '{"assignee_id": 11, "folder": "mine"}'}))
        return await real(tool, arguments)

    def owners(events: list[Any]) -> list[Any]:
        return [(e.payload["assignee"] or {}).get("name") for e in events
                if e.event_type == "case.status.changed" and e.payload["thread_ref"] == "7"]

    monkeypatch.setattr(conn, "call", call)
    assert owners(await conn.poll())[-1:] == ["Mina Cole"]
    assert owners(await conn.poll()) == []
    if first == "unassigned":
        await real("change", {"conversation_id": 7, "fields": away})  # and back, without a new message
        assert owners(await conn.poll()) == [None]


# ----- the settings page ----------------------------------------------------------------------------------------------


def test_the_list_is_set_and_emptied_on_the_page(tmp_path, monkeypatch):
    from athena.connectors.freescout import FreeScoutMcp

    async def no_server(self) -> None:
        return None

    monkeypatch.setattr(FreeScoutMcp, "start", no_server)
    athena = console(tmp_path, monkeypatch)
    with signed_in(athena) as c:
        page = "/settings/connections/freescout?mode=mcp"

        def save(assignees: str) -> dict[str, Any]:
            c.post("/settings/connections/freescout", data={"token": csrf(c, page), "mode": "mcp", "url": "http://127.0.0.1:9/mcp",
                                                            "assignees": assignees})
            return athena.connector_store.get("freescout-mcp").record.settings

        assert save("-1, 12")["assignees"] == [-1, 12]
        assert 'value="-1, 12"' in c.get(page).text
        assert save("Theo")["assignees"] == [-1, 12]  # refused, the list stays
        assert "assignees" not in save("")
