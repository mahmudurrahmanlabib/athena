"""Crisp: Hugo answers first, Athena takes the handoff (sprint task S, issue #111). Crisp is faked with httpx.MockTransport."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any

import httpx
from sqlalchemy import select

from athena.config import ConnectorConfig
from athena.db import Case
from athena.runtime import Athena
from athena.tooling import ToolContext

from conftest import FakeClient, make_config

SECRET = "crisp-secret"
NOW_MS = int(time.time() * 1000)
HUGO = "op_hugo"


def visitor(fp: int, text: str, *, ago_s: int = 60, session: str = "session_1") -> dict[str, Any]:
    return {"session_id": session, "type": "text", "from": "user", "origin": "chat", "content": text, "fingerprint": fp,
            "timestamp": NOW_MS - ago_s * 1000, "user": {"nickname": "Priya", "user_id": "u_1"}}


def operator(fp: int, text: str, *, ago_s: int = 30, session: str = "session_1", hugo: bool = False, note: bool = False,
             automated: bool = False) -> dict[str, Any]:
    return {"session_id": session, "type": "note" if note else "text", "from": "operator", "origin": "chat", "content": text,
            "fingerprint": fp, "timestamp": NOW_MS - ago_s * 1000, "automated": automated,
            "user": {"nickname": "Hugo" if hugo else "Sam", "user_id": HUGO if hugo else "op_sam"}}


class FakeCrisp:
    def __init__(self) -> None:
        self.assigned: dict[str, str | None] = {}
        self.unread: list[dict[str, Any]] = []
        self.messages: dict[str, list[dict[str, Any]]] = {"session_1": [
            visitor(1, "My course page is blank", ago_s=600),
            operator(2, "Have you tried clearing the cache?", ago_s=500, hugo=True),
            visitor(3, "Yes, still blank. I need a human please", ago_s=400),
            operator(4, "Handoff: blank course page after cache clear, Chrome, LMS 4.2. Wants a person.", ago_s=390,
                     hugo=True, note=True),
        ]}

    def __call__(self, r: httpx.Request) -> httpx.Response:
        path = r.url.path.removeprefix("/v1/website/web_1")
        if r.method == "GET" and path.endswith("/routing"):
            who = self.assigned.get(path.split("/")[2])
            return httpx.Response(200, json={"error": False, "data": {"assigned": {"user_id": who} if who else {}}})
        if r.method == "GET" and path.endswith("/messages"):
            return httpx.Response(200, json={"error": False, "data": self.messages.get(path.split("/")[2], [])})
        if r.method == "GET" and path == "/conversations/1":
            return httpx.Response(200, json={"error": False, "data": self.unread})
        return httpx.Response(404, json={"error": True, "reason": "not_found"})


def build(tmp_path, *, hugo: str | None = "escalations_only", history: bool = False) -> tuple[Athena, Any, FakeCrisp]:
    settings: dict[str, Any] = {"website_id": "web_1", "identifier": "id", "key": "k", "webhook_secret": SECRET,
                                "hugo_user_ids": [HUGO]}
    if hugo:
        settings["hugo"] = hugo
    cfg = make_config(tmp_path, features={"crisp_history": history},
                      connectors=[ConnectorConfig(type="crisp", name="chat", **settings)])
    athena = Athena(cfg, client=FakeClient([]))
    fake = FakeCrisp()
    athena.connectors.get("chat")._http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    return athena, athena.connectors.get("chat"), fake


def hook(event: str, data: dict[str, Any]) -> tuple[bytes, dict[str, str]]:
    body = json.dumps({"event": event, "website_id": "web_1", "data": data}).encode()
    ts = str(int(time.time()))
    sig = hmac.new(SECRET.encode(), f"[{ts};{body.decode()}]".encode(), hashlib.sha256).hexdigest()
    return body, {"x-crisp-request-timestamp": ts, "x-crisp-signature": sig}


async def deliver(athena, crisp, event: str, data: dict[str, Any]) -> list[Any]:
    events = await crisp.handle_webhook(*hook(event, data))
    for ev in events:
        await athena.ingest(ev)
    return events


def cases(athena) -> list[Case]:
    with athena.db.session() as s:
        return list(s.scalars(select(Case).where(Case.source == "chat")))


async def test_a_chat_hugo_is_handling_is_left_to_hugo(tmp_path):
    athena, crisp, fake = build(tmp_path)
    assert await deliver(athena, crisp, "message:send", visitor(1, "My course page is blank")) == []
    assert await deliver(athena, crisp, "message:received", operator(2, "Try clearing the cache", hugo=True)) == []
    assert await deliver(athena, crisp, "message:received", operator(5, "Auto reply", automated=True)) == []
    assert cases(athena) == [] and crisp.cursor("hugo:skipped") == 1


async def test_an_escalated_chat_becomes_one_case_with_hugos_handoff_on_it(tmp_path):
    athena, crisp, fake = build(tmp_path)
    await deliver(athena, crisp, "message:send", visitor(1, "My course page is blank"))
    fake.assigned["session_1"] = "op_sam"  # Hugo hands the chat to a person
    events = await deliver(athena, crisp, "session:set_routing", {"session_id": "session_1", "routing_id": "r1"})
    assert len(events) == 1
    # The same handoff noticed again (the routing hook twice, the visitor's next message, the poll): still one case.
    await deliver(athena, crisp, "session:set_routing", {"session_id": "session_1", "routing_id": "r1"})
    await deliver(athena, crisp, "message:send", visitor(3, "Yes, still blank. I need a human please", ago_s=400))
    [case] = cases(athena)
    hugo = case.meta["hugo"]
    assert hugo["handoff_note"].startswith("Handoff: blank course page")
    assert hugo["hugo_said"] == ["Have you tried clearing the cache?"]
    assert [t["from"] for t in hugo["transcript"]] == ["visitor", "hugo", "visitor", "hugo"]
    assert "Don't repeat" in hugo["instruction"] and hugo["why"] == "assigned to operator op_sam"


async def test_after_the_handoff_the_visitors_next_messages_join_the_case(tmp_path):
    athena, crisp, fake = build(tmp_path)
    fake.assigned["session_1"] = "op_sam"
    await deliver(athena, crisp, "message:send", visitor(3, "Yes, still blank. I need a human please", ago_s=400))
    await deliver(athena, crisp, "message:send", visitor(9, "Hello? Anyone there?", ago_s=5))
    [case] = cases(athena)
    from athena.db import Message

    with athena.db.session() as s:
        bodies = [m.body for m in s.scalars(select(Message).where(Message.case_id == case.id, Message.direction == "inbound"))]
    assert "Hello? Anyone there?" in bodies


async def test_routing_to_hugo_itself_is_not_an_escalation(tmp_path):
    athena, crisp, fake = build(tmp_path)
    fake.assigned["session_1"] = HUGO
    assert await deliver(athena, crisp, "session:set_routing", {"session_id": "session_1"}) == []
    assert cases(athena) == []


async def test_a_person_replying_in_crisp_is_an_escalation(tmp_path):
    athena, crisp, fake = build(tmp_path)
    events = await deliver(athena, crisp, "message:received", operator(6, "Hi Priya, Sam here, looking now"))
    assert len(events) == 1 and len(cases(athena)) == 1
    assert crisp.cursor("hugo:escalated:session_1")["why"] == "a person replied in Crisp"


async def test_a_person_can_take_a_chat_from_hugo(tmp_path):
    athena, crisp, fake = build(tmp_path)
    await athena.start(listen=False)
    out = await athena.toolbox.call("chat_take_from_hugo", {"session_id": "session_1"}, ToolContext(actor="lead"))
    assert not out.is_error and "is a case now" in out.content
    [case] = cases(athena)
    assert case.meta["hugo"]["why"] == "taken by lead"
    await athena.stop()


async def test_the_poll_skips_hugos_chats_and_picks_up_escalated_ones(tmp_path):
    athena, crisp, fake = build(tmp_path, history=True)
    fake.unread = [{"session_id": "session_1", "unread": {"operator": 2}}, {"session_id": "session_2", "unread": {"operator": 1}}]
    fake.messages["session_2"] = [visitor(7, "Where is my invoice?", session="session_2")]
    fake.assigned["session_1"] = "op_sam"
    events = await crisp.poll()
    assert [e.payload["thread_ref"] for e in events] == ["session_1"]
    assert "hugo" in events[0].payload["case_meta"]


async def test_without_the_setting_every_chat_is_taken_as_before(tmp_path):
    athena, crisp, fake = build(tmp_path, hugo=None)
    assert len(await deliver(athena, crisp, "message:send", visitor(1, "My course page is blank"))) == 1
    assert await crisp.handle_webhook(*hook("message:received", operator(6, "Sam here"))) == []
    await athena.start(listen=False)
    assert "chat_take_from_hugo" not in athena.toolbox.tools
    await athena.stop()


async def test_a_product_can_turn_it_on_for_its_inbox(tmp_path):
    athena, crisp, fake = build(tmp_path, hugo=None)
    athena.products.sync(["Klasio"])
    product = athena.products.resolve("Klasio")
    with athena.db.session() as s:
        from athena.db import Product

        s.get(Product, product.id).settings = {"crisp": {"hugo": "escalations_only"}}
    crisp.settings["product"] = "Klasio"
    assert await deliver(athena, crisp, "message:send", visitor(1, "My course page is blank")) == []
