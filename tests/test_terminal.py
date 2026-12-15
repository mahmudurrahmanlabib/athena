from __future__ import annotations

import io
import json
from typing import Any

from athena.brain import BrainUnavailable
from athena.terminal import Session, run
from athena.tooling import Tool, schema

from conftest import FakeClient, message_event, response, text_block, tool_block


def scripted(*lines: Any):
    """Stands in for input(): returns each line in turn, raises the exceptions given, then Ctrl-D."""
    queue = list(lines)

    def read(prompt: str) -> str:
        if not queue:
            raise EOFError
        item = queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    return read


async def test_one_conversation_until_cleared(athena):
    client = FakeClient([response(text_block("Two cases need you.")), response(text_block("The backup one.")),
                         response(text_block("Fresh start."))])
    athena.brain.provider._client = client
    out = io.StringIO()
    session = Session(athena, out=out)
    assert await session.handle("what's open?") and await session.handle("which first?")
    assert "Two cases need you." in out.getvalue() and "The backup one." in out.getvalue()
    assert "what's open?" in json.dumps(client.requests[1]["messages"], default=str)

    await session.handle("/clear")
    await session.handle("hello again")
    assert "what's open?" not in json.dumps(client.requests[2]["messages"], default=str)


async def test_l3_tool_asks_the_operator_at_the_terminal(athena):
    calls: list[dict[str, Any]] = []

    async def refund(i: dict[str, Any], ctx: Any) -> str:
        calls.append(i)
        return "refunded"

    athena.toolbox.register(Tool("refund", "Refund an order.", schema({"order": {"type": "string"}}, ["order"]), refund, level=3))
    athena.brain.provider._client = FakeClient([response(tool_block("refund", {"order": "A1"})), response(text_block("Done.")),
                                                response(tool_block("refund", {"order": "B2"}, id="tu_2")),
                                                response(text_block("Left it."))])
    asked: list[str] = []
    answers = iter(["y", "n"])

    def read(prompt: str) -> str:
        asked.append(prompt)
        return next(answers)

    session = Session(athena, read=read, out=io.StringIO())
    await session.handle("refund A1")
    await session.handle("refund B2")
    assert calls == [{"order": "A1"}]
    assert "refund (L3)" in asked[0] and len(asked) == 2


async def test_slash_commands_approve_without_the_model(athena, channel):
    case_id = (await athena.ingest(message_event())).case_id
    d = athena.dispatcher.create_draft(kind="reply", body="Try clearing the cache", case_id=case_id)
    out = io.StringIO()
    session = Session(athena, out=out)
    await session.handle("/approvals")
    assert d.id in out.getvalue()
    await session.handle(f"/approve {d.id}")  # without the revision and hash /approvals showed, nothing is approved
    assert "usage: /approve" in out.getvalue() and athena.dispatcher.get(d.id).status == "pending"
    assert f"/approve {d.id} {d.revision} {d.content_hash[:16]}" in out.getvalue()
    await session.handle(f"/approve {d.id} {d.revision} {d.content_hash[:16]}")
    assert "Approved" in out.getvalue() and channel.sent[-1].body == "Try clearing the cache"
    assert await session.handle("/exit") is False


async def test_unreachable_model_leaves_commands_working(athena, monkeypatch):
    async def down(*args: Any, **kwargs: Any) -> Any:
        raise BrainUnavailable("`claude` is not signed in")

    monkeypatch.setattr(athena, "ask", down)
    out = io.StringIO()
    assert await Session(athena, out=out).handle("hi")
    assert "can't reach its model" in out.getvalue() and "/inbox" in out.getvalue()


def test_the_loop_greets_answers_and_survives_ctrl_c(athena):
    athena.brain.provider._client = FakeClient([response(text_block("All quiet."))])
    out = io.StringIO()
    run(athena, read=scripted("/help", KeyboardInterrupt(), "anything urgent?", "/exit", "never read"), out=out)
    text = out.getvalue()
    assert "need attention" in text and "/approvals" in text and "All quiet." in text
