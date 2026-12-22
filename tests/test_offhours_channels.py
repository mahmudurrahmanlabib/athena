"""The night on real channels (sprint tasks H #102, K #106, T #113): a held customer writes again through FreeScout and
through Crisp, and one case walks the ladder while nobody is on shift. Both services are faked; nothing is sent."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from sqlalchemy import select

from athena import queue
from athena.config import ConnectorConfig
from athena.db import AuditEvent, Case, DevIssue, Draft
from athena.policy import Level
from athena.tooling import Tool, ToolContext, schema
from test_crisp_hugo import SECRET, FakeCrisp, hook, visitor
from test_offhours import CHASING, CLEAN, GOOD, NEWS, RISK, build, cards, drafted, kinds, night, says  # noqa: F401

from conftest import message_event

DESKS = {
    "freescout": ConnectorConfig(type="freescout", name="chan", url="https://help.example", api_key="k", user_id=1,
                                 webhook_secret="s", mailbox_products={"15": "FlyWP"}),
    "crisp": ConnectorConfig(type="crisp", name="chan", website_id="web_1", identifier="id", key="k", webhook_secret=SECRET),
}


def helpdesk(r: httpx.Request) -> httpx.Response:
    """FreeScout with the conversation open and no reply from the team."""
    return httpx.Response(200, json={"id": 501, "number": 12, "status": "active", "_embedded": {"threads": []}})


async def write(athena: Any, channel: str, n: int, text: str) -> str:
    """The customer's nth message, through the connector's own reading of it."""
    conn = athena.connectors.get("chan")
    if channel == "crisp":
        events = await conn.handle_webhook(*hook("message:send", visitor(100 + n, text)))
    else:
        events = conn._customer_threads({"id": 501, "number": 12, "subject": "Checkout", "mailboxId": 15,
                                         "customer": {"id": 7, "firstName": "Priya", "lastName": "R", "email": "p@example.com"},
                                         "_embedded": {"threads": [{"id": 900 + n, "type": "customer", "body": f"<p>{text}</p>"}]}}, 899 + n)
    assert len(events) == 1
    return (await athena.ingest(events[0])).case_id


@pytest.mark.parametrize("channel", list(DESKS))
@pytest.mark.parametrize("answer,kept", [(CHASING, True), (NEWS, False), (RISK, False)])
async def test_a_held_customer_writes_again(tmp_path, monkeypatch, night, channel, answer, kept):  # noqa: F811
    athena, jev = build(tmp_path, monkeypatch, script=says(GOOD), connectors=[DESKS[channel], ConnectorConfig(type="fake", name="desk")])
    conn, sent = athena.connectors.get("chan"), []
    conn._http = httpx.AsyncClient(transport=httpx.MockTransport(FakeCrisp() if channel == "crisp" else helpdesk))

    async def deliver(d: Draft) -> str:
        sent.append((d.kind, d.body))
        return f"x{len(sent)}"

    monkeypatch.setattr(conn, "deliver", deliver)
    jev.holding, jev.callback = [CLEAN], [answer]
    case_id = await write(athena, channel, 1, "Checkout fails on every order")
    draft = await drafted(athena, case_id)
    assert sent == [("holding", GOOD)]
    assert await write(athena, channel, 2, "Hello, are you there?") == case_id
    assert athena.dispatcher.get(draft.id).status == ("pending" if kept else "superseded")
    assert len(queue.pending(athena)) == (1 if kept else 0) and len(sent) == 1  # never a second holding reply


async def test_no_holding_reply_goes_out_when_the_helpdesk_cant_say_whether_someone_answered(tmp_path, monkeypatch, night):  # noqa: F811
    athena, jev = build(tmp_path, monkeypatch, script=says(GOOD), connectors=[DESKS["freescout"]])
    conn, sent = athena.connectors.get("chan"), []
    conn._http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500)))

    async def deliver(d: Draft) -> str:
        sent.append(d.kind)
        return "x"

    monkeypatch.setattr(conn, "deliver", deliver)
    jev.holding = [CLEAN]
    case_id = await write(athena, "freescout", 1, "Checkout fails on every order")
    draft = await drafted(athena, case_id)
    assert sent == [] and kinds(athena, case_id, "pending") == ["reply"]  # the reply still waits for a person
    assert [r.draft_id for r in queue.pending(athena)] == [draft.id]


async def test_a_channel_that_only_saves_drafts_gets_no_holding_reply(tmp_path, monkeypatch, night):  # noqa: F811
    athena, jev = build(tmp_path, monkeypatch, script=says(GOOD))
    monkeypatch.setattr(type(athena.connectors.get("desk")), "reaches_customer", False)
    case_id = (await athena.ingest(message_event("Checkout is broken", product="FlyWP"))).case_id
    draft = await drafted(athena, case_id)
    assert athena.connectors.get("desk").sent == [] and jev.asked == []
    assert [r.draft_id for r in queue.pending(athena)] == [draft.id]  # it still waits for the next shift


async def test_the_ladder_overnight(tmp_path, monkeypatch, night):  # noqa: F811
    """L1 note, L2 issue, L3 reply held, chasing, L4 refund and L5 rotation queued, then a person comes on shift."""
    athena, jev = build(tmp_path, monkeypatch, script=says(GOOD), features={"pager": True, "mark_only_close": True},
                        connectors=[ConnectorConfig(type="fake", name="desk"),
                                    ConnectorConfig(type="github", name="github", token="fake", repo="wedevs/flywp")])
    jev.holding, jev.callback = [CLEAN], [CHASING]
    done: list[str] = []
    paged: list[tuple[str, dict[str, Any]]] = []

    def tool(name: str, level: Level) -> Tool:
        async def go(i: dict[str, Any], ctx: ToolContext) -> str:
            done.append(name)
            return "done"
        return Tool(name, "Test.", schema({"what": {"type": "string"}}, ["what"]), go, level, "other")

    async def filed(d: Draft) -> str:
        return "https://github.com/wedevs/flywp/issues/1"

    async def page(case_id: str, reason: str, **kw: Any) -> None:
        paged.append((case_id, kw))

    monkeypatch.setattr(athena.connectors.get("github"), "deliver", filed)
    monkeypatch.setattr(athena.pager, "page", page)
    athena.toolbox.register(tool("refund_order", Level.PRIVILEGED))
    athena.toolbox.register(tool("rotate_credentials", Level.RESTRICTED))

    case_id = (await athena.ingest(message_event("Checkout is broken, order A-1001", product="FlyWP"))).case_id
    ctx = ToolContext(origin="proactive", case_id=case_id)
    await athena.toolbox.call("add_note", {"case_id": case_id, "note": "500s since 06:00"}, ctx)                          # L1
    await athena.toolbox.call("escalate_to_engineering", {"case_id": case_id, "title": "Checkout 500", "body": "Since 06:00."}, ctx)  # L2
    reply = await drafted(athena, case_id)                                                                               # L3
    await athena.ingest(message_event("Any update?", key="m2", product="FlyWP"))                                          # chasing
    refund = await athena.toolbox.call("refund_order", {"what": "A-1001"}, ctx)                                           # L4
    rotate = await athena.toolbox.call("rotate_credentials", {"what": "stripe"}, ctx)                                     # L5
    with athena.db.session() as s:
        assert s.scalars(select(DevIssue.url).where(DevIssue.case_id == case_id)).all() == ["https://github.com/wedevs/flywp/issues/1"]
    assert done == [] and kinds(athena, case_id) == ["dev_issue", "holding"] and paged and paged[0][0] == case_id
    assert [r.level for r in queue.pending(athena)] == [5, 4, 3]

    night.alone = False
    await athena.offhours.tick()
    [card] = cards(athena)
    assert "(L5)" in card and "Any update?" in card and GOOD in card
    for draft_id, who in ((reply.id, "agent"), (refund.queued_draft, "lead"), (rotate.queued_draft, "cto"), (rotate.queued_draft, "sec")):
        d = athena.dispatcher.get(draft_id)
        if d.status == "pending":
            await athena.dispatcher.approve(d.id, who, revision=d.revision, content_hash=d.content_hash)
    assert done == ["refund_order", "rotate_credentials"]
    await athena.offhours.tick()
    assert queue.pending(athena) == [] and len(cards(athena)) == 1
    with athena.db.session() as s:
        assert s.get(Case, case_id).status != "closed"
        assert not s.scalars(select(AuditEvent.id).where(AuditEvent.case_id == case_id, AuditEvent.action == "case.closed")).all()
