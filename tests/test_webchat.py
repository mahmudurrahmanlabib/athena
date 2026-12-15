"""The browser chat: Agent WebUI / Pydantic AI chat UI over the Vercel AI SDK stream, and AG-UI."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena.db import AuditEvent, Draft
from athena.runtime import Athena
from athena.tooling import Tool, schema
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event, response, text_block, tool_block

AGENT = ("agent", "agent-token")  # may approve up to L3


@pytest.fixture
def setup(tmp_path):
    cfg = make_config(tmp_path)
    athena = Athena(cfg, client=FakeClient([]))
    with TestClient(create_app(athena, run_loop=False)) as client:
        yield athena, client


def script(athena: Athena, *responses: Any) -> FakeClient:
    athena.brain.provider._client = FakeClient(list(responses))
    return athena.brain.provider._client


def refund_tool(athena: Athena) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def refund(i: dict[str, Any], ctx: Any) -> str:
        calls.append(i)
        return f"refunded {i['order']}"

    athena.toolbox.register(Tool("refund", "Refund an order.", schema({"order": {"type": "string"}}, ["order"]), refund, level=3))
    return calls


def chunks(r: Any) -> list[Any]:
    assert r.status_code == 200, r.text
    out = []
    for block in r.text.split("\n\n"):
        if block.startswith("data: "):
            data = block[len("data: "):]
            out.append(data if data == "[DONE]" else json.loads(data))
    return out


def texts(cs: list[Any]) -> str:
    return "".join(c["delta"] for c in cs if isinstance(c, dict) and c.get("type") == "text-delta")


def user(text: str, id: str = "u1") -> dict[str, Any]:
    return {"id": id, "role": "user", "parts": [{"type": "text", "text": text}]}


def chat(client: TestClient, messages: list[dict[str, Any]], *, id: str = "chat1", auth: Any = AGENT, **extra: Any) -> Any:
    return client.post("/api/chat", json={"id": id, "messages": messages, "trigger": "submit-message", "model": "athena", **extra},
                       auth=auth)


def test_configure_health_and_the_guards(setup):
    athena, client = setup
    assert client.get("/api/health").json() == {"ok": True}
    assert client.get("/api/configure").status_code == 401
    models = client.get("/api/configure", auth=AGENT).json()["models"]
    assert [m["id"] for m in models] == ["athena"] and models[0]["builtinTools"] == []
    assert client.post("/api/chat", json={"id": "x", "messages": [user("hi")]}).status_code == 401
    # a cross-site form or text/plain post can't start a run
    r = client.post("/api/chat", content=json.dumps({"id": "x", "messages": [user("hi")]}),
                    headers={"content-type": "text/plain"}, auth=AGENT)
    assert r.status_code == 415
    assert client.post("/api/chat", json={"messages": []}, auth=AGENT).status_code == 400


def test_streams_the_vercel_protocol_and_keeps_the_conversation(setup):
    athena, client = setup
    fake = script(athena, response(text_block("Two cases need you.")), response(text_block("The backup one.")))
    r = chat(client, [user("what's open?")])
    assert r.headers["x-vercel-ai-ui-message-stream"] == "v1" and r.headers["content-type"].startswith("text/event-stream")
    cs = chunks(r)
    assert cs[0]["type"] == "start" and cs[1]["type"] == "start-step"
    assert [c["type"] for c in cs[-3:-1]] == ["finish-step", "finish"] and cs[-1] == "[DONE]"
    assert texts(cs) == "Two cases need you."

    # the browser sends the whole conversation; Athena continues from its own history, not a transcript
    r = client.post("/api/chats/messages", auth=AGENT, json={"id": "chat1", "messages": [
        user("what's open?"), {"id": "a1", "role": "assistant", "parts": [{"type": "text", "text": "Two cases need you."}]},
        user("which first?", id="u2")]})
    assert texts(chunks(r)) == "The backup one."
    sent = json.dumps(fake.requests[1]["messages"], default=str)
    assert "what's open?" in sent and "earlier_conversation" not in sent


def test_a_conversation_athena_never_saw_comes_along_as_context(setup):
    athena, client = setup
    fake = script(athena, response(text_block("Yes.")))
    chat(client, [user("is shop.example.com down?"),
                  {"id": "a1", "role": "assistant", "parts": [{"type": "text", "text": "It returns 502."}]},
                  user("still?", id="u2")], id="restored")
    prompt = fake.requests[0]["messages"][0]["content"]
    assert "<earlier_conversation>" in prompt and "Athena: It returns 502." in prompt and prompt.endswith("still?")


def test_l3_tool_pauses_for_an_approval_card_and_resumes_the_same_run(setup):
    athena, client = setup
    calls = refund_tool(athena)
    script(athena, response(tool_block("refund", {"order": "A1"})), response(text_block("Refunded A1.")))
    cs = chunks(chat(client, [user("refund A1")]))
    kinds = [c["type"] for c in cs if isinstance(c, dict)]
    assert "tool-input-available" in kinds and kinds[-3:] == ["tool-approval-request", "finish-step", "finish"]
    request = next(c for c in cs if isinstance(c, dict) and c["type"] == "tool-approval-request")
    assert request == {"type": "tool-approval-request", "approvalId": "tu_1", "toolCallId": "tu_1"} and calls == []

    assistant = {"id": "a1", "role": "assistant", "parts": [
        {"type": "step-start"},
        {"type": "tool-refund", "toolCallId": "tu_1", "state": "approval-responded", "input": {"order": "A1"},
         "approval": {"id": "tu_1", "approved": True}}]}
    cs = chunks(chat(client, [user("refund A1"), assistant]))
    assert cs[0] == {"type": "start", "messageId": "a1"}  # continues the same assistant message
    assert {"type": "tool-output-available", "toolCallId": "tu_1", "output": "refunded A1"} in cs
    assert texts(cs) == "Refunded A1." and calls == [{"order": "A1"}]
    with athena.db.session() as s:
        decision = s.scalars(select(AuditEvent).where(AuditEvent.action == "permission.allow")).one()
        assert decision.actor == "agent"  # the signed-in reviewer, not the ACP operator


def test_a_denied_card_never_runs_the_tool(setup):
    athena, client = setup
    calls = refund_tool(athena)
    script(athena, response(tool_block("refund", {"order": "B2"})), response(text_block("Left it.")))
    chunks(chat(client, [user("refund B2")]))
    assistant = {"id": "a1", "role": "assistant", "parts": [
        {"type": "tool-refund", "toolCallId": "tu_1", "state": "approval-responded", "input": {"order": "B2"},
         "approval": {"id": "tu_1", "approved": False, "reason": "not eligible"}}]}
    cs = chunks(chat(client, [user("refund B2"), assistant]))
    assert {"type": "tool-output-denied", "toolCallId": "tu_1"} in cs and calls == []
    # a truthy non-boolean is not an approval
    script(athena, response(tool_block("refund", {"order": "C3"}, id="tu_2")), response(text_block("ok")))
    chunks(chat(client, [user("refund C3")], id="chat2"))
    fake_yes = {"id": "a2", "role": "assistant", "parts": [
        {"type": "tool-refund", "toolCallId": "tu_2", "state": "approval-responded", "approval": {"id": "tu_2", "approved": "true"}}]}
    chunks(chat(client, [user("refund C3"), fake_yes], id="chat2"))
    assert calls == []


def test_a_reviewer_below_the_tools_level_gets_a_draft_not_a_card(setup):
    athena, client = setup
    calls = refund_tool(athena)
    script(athena, response(tool_block("refund", {"order": "A1"})), response(text_block("Queued it.")))
    cs = chunks(chat(client, [user("refund A1")], auth=("junior", "junior-token")))
    assert not any(isinstance(c, dict) and c["type"] == "tool-approval-request" for c in cs)
    assert "Waiting for approval: " in texts(cs) and calls == []
    with athena.db.session() as s:
        d = s.scalars(select(Draft).where(Draft.kind == "action")).one()
        assert d.status == "pending"
    assert f"/approve {d.id} {d.revision} {d.content_hash[:16]}" in texts(cs)  # the command that binds to this revision


def test_slash_commands_approve_as_the_signed_in_reviewer(setup):
    athena, client = setup
    import asyncio

    channel = athena.connectors.get("desk")
    case_id = asyncio.run(athena.ingest(message_event())).case_id
    d = athena.dispatcher.create_draft(kind="reply", body="Try clearing the cache", case_id=case_id)
    assert d.id in texts(chunks(chat(client, [user("/approvals")])))
    assert "Approved" in texts(chunks(chat(client, [user(f"/approve {d.id} {d.revision} {d.content_hash[:16]}", id="u2")], id="chat-b")))
    assert channel.sent[-1].body == "Try clearing the cache"
    with athena.db.session() as s:
        assert s.scalars(select(AuditEvent).where(AuditEvent.action.like("%approv%"))).first().actor == "agent"


def test_ag_ui_run(setup):
    athena, client = setup
    script(athena, response(tool_block("list_incidents", {})), response(text_block("No incidents.")))
    r = client.post("/api/ag-ui", auth=AGENT, json={"threadId": "t1", "runId": "r1", "state": {}, "tools": [], "context": [],
                                                    "messages": [{"id": "m1", "role": "user", "content": "any incidents?"}]})
    events = chunks(r)
    kinds = [e["type"] for e in events]
    assert kinds[0] == "RUN_STARTED" and kinds[-1] == "RUN_FINISHED"
    assert ["TOOL_CALL_START", "TOOL_CALL_ARGS", "TOOL_CALL_END", "TOOL_CALL_RESULT"] == [k for k in kinds if k.startswith("TOOL")]
    content = next(e for e in events if e["type"] == "TEXT_MESSAGE_CONTENT")
    assert content["delta"] == "No incidents." and events[0] == {"type": "RUN_STARTED", "threadId": "t1", "runId": "r1"}


def test_chat_page_shows_the_chat_app_inside_the_console(setup, monkeypatch):
    athena, client = setup
    assert client.get("/chat").status_code == 401
    monkeypatch.delenv("ATHENA_CHAT_URL", raising=False)
    page = client.get("/chat", auth=AGENT)  # not connected yet: says how, never the old Pydantic AI page
    assert page.status_code == 200 and "isn’t connected yet" in page.text and "<iframe" not in page.text
    assert 'href="/chat"' in client.get("/", auth=AGENT, follow_redirects=True).text
    athena.config.web.chat_url = "http://localhost:3000"
    page = client.get("/chat", auth=AGENT)
    assert '<iframe src="http://localhost:3000/"' in page.text
    asked = client.get("/chat", params={"ask": "Why did Klasio's import fail? & more"}, auth=AGENT)
    assert 'src="http://localhost:3000/#/?ask=Why%20did%20Klasio%27s%20import%20fail%3F%20%26%20more"' in asked.text
    athena.config.web.chat_url = ""
    monkeypatch.setenv("ATHENA_CHAT_URL", "https://athena.example.com/chat/")
    assert '<iframe src="https://athena.example.com/chat/"' in client.get("/chat", auth=AGENT).text
    assert client.get("/aaaaaaaaaaaaaaaaaaaaa", auth=AGENT).status_code == 404  # no more chat ids at the root
