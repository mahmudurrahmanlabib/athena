"""The Claude Code-style terminal UI, driven through prompt_toolkit's pipe input."""

from __future__ import annotations

import asyncio
import io
import json
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Any

from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from rich.console import Console

from athena.providers.base import RunResult
from athena.tooling import Tool, schema
from athena.tui import Tui, preview, tool_title

from conftest import FakeClient, message_event, response, text_block, tool_block


async def until(cond: Callable[[], Any], timeout: float = 5) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not cond():
        assert loop.time() < deadline, "timed out"
        await asyncio.sleep(0.02)


@asynccontextmanager
async def running(athena: Any):
    """A live TUI on a pipe; yields (tui, type, transcript)."""
    with create_pipe_input() as pipe:
        out = io.StringIO()
        console = Console(file=out, width=100, color_system=None, force_terminal=False)
        tui = Tui(athena, console=console, input=pipe, output=DummyOutput(), history=InMemoryHistory())
        main = asyncio.ensure_future(tui.main())
        await until(lambda: tui.app.is_running)

        async def type_(text: str) -> None:
            pipe.send_text(text)
            await asyncio.sleep(0.05)

        try:
            yield tui, type_, out
        finally:
            if not main.done():
                tui.app.exit()
            await asyncio.wait_for(main, 5)


def refund_tool(athena: Any) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def refund(i: dict[str, Any], ctx: Any) -> str:
        calls.append(i)
        return "refunded"

    athena.toolbox.register(Tool("refund", "Refund an order.", schema({"order": {"type": "string"}}, ["order"]), refund, level=3))
    return calls


async def test_a_conversation_with_markdown_and_tool_calls(athena):
    client = FakeClient([response(tool_block("list_incidents", {})), response(text_block("**Two** cases need you.")),
                         response(text_block("The backup one."))])
    athena.brain.provider._client = client
    async with running(athena) as (tui, type_, out):
        assert "Athena" in out.getvalue() and "need attention" in out.getvalue()  # the welcome panel
        await type_("what's open?\r")
        await until(lambda: "cases need you" in out.getvalue())
        await type_("which first?\r")
        await until(lambda: "The backup one." in out.getvalue())
        await type_("\x04")  # Ctrl-D on an empty line leaves
    text = out.getvalue()
    assert "› what's open?" in text and "⏺ list_incidents()" in text and "⎿" in text
    assert "Two cases need you." in text  # rendered Markdown, not **asterisks**
    assert "what's open?" in json.dumps(client.requests[2]["messages"], default=str)


async def test_permission_prompt_allows_and_declines_in_place(athena):
    calls = refund_tool(athena)
    athena.brain.provider._client = FakeClient([
        response(tool_block("refund", {"order": "A1"})), response(text_block("Done.")),
        response(tool_block("refund", {"order": "B2"}, id="tu_2")), response(text_block("Left it.")),
    ])
    async with running(athena) as (tui, type_, out):
        await type_("refund A1\r")
        await until(lambda: tui.asking is not None)
        box = "".join(t for _, t, *_ in tui._ask())
        assert "refund (L3)" in box and "order: A1" in box and "❯ 1. Yes" in box
        await type_("\r")
        await until(lambda: "Done." in out.getvalue())
        await type_("refund B2\r")
        await until(lambda: tui.asking is not None)
        await type_("\x1b")  # esc declines
        await until(lambda: "Left it." in out.getvalue())
    assert calls == [{"order": "A1"}] and "Allowed" in out.getvalue() and "Declined" in out.getvalue()


async def test_slash_suggestions_complete_commands_and_draft_ids(athena, channel):
    case_id = (await athena.ingest(message_event())).case_id
    d = athena.dispatcher.create_draft(kind="reply", body="Try clearing the cache", case_id=case_id)
    async with running(athena) as (tui, type_, out):
        tui.refresh_status()
        await type_("/appr")
        await until(lambda: tui.buffer.complete_state is not None and tui.buffer.complete_state.completions)
        menu = tui._menu()
        assert "/approvals" in menu[0][1] and menu[0][0] == "class:menu.current"  # Enter takes the highlighted one
        assert "/approve draft_id revision hash" in "".join(t for _, t, *_ in menu)
        await type_("ove\r")  # the command alone: Enter waits for its argument
        await until(lambda: tui.buffer.text == "/approve ")
        await until(lambda: tui.buffer.complete_state is not None and tui.buffer.complete_state.completions)
        await type_("\r")  # takes the draft id with the revision and hash it binds to
        assert tui.buffer.text == f"/approve {d.id} {d.revision} {d.content_hash[:16]}"
        await type_("\r")
        await until(lambda: "Approved" in out.getvalue())
    assert channel.sent[-1].body == "Try clearing the cache"


async def test_commands_without_arguments_run_straight_from_the_menu(athena):
    async with running(athena) as (tui, type_, out):
        await type_("/hel")
        await until(lambda: tui.buffer.complete_state is not None and tui.buffer.complete_state.completions)
        await type_("\r")
        await until(lambda: "Commands and shortcuts" in out.getvalue())
        await type_("/status\r")
        await until(lambda: "connectors" in out.getvalue())
    assert "desk (fake)" in out.getvalue()


async def test_typing_ahead_queues_and_esc_interrupts(athena, monkeypatch):
    started: list[str] = []

    async def slow(prompt: str, *, cancel: asyncio.Event, **kwargs: Any) -> RunResult:
        started.append(prompt)
        await cancel.wait()
        return RunResult(text="", stop_reason="cancelled", messages=[])

    monkeypatch.setattr(athena, "ask", slow)
    async with running(athena) as (tui, type_, out):
        await type_("first\r")
        await until(lambda: tui.busy and started)
        await type_("second\r")
        assert tui.queued == ["second"] and "1 message queued" in "".join(t for _, t, *_ in tui._footer_left())
        await type_("\x1b")
        await until(lambda: not tui.busy)
    assert started == ["first"] and "Interrupted" in out.getvalue()


async def test_queued_message_runs_after_the_reply(athena):
    gate = asyncio.Event()
    seen: list[str] = []

    async def ask(prompt: str, **kwargs: Any) -> RunResult:
        seen.append(prompt)
        if prompt == "first":
            await gate.wait()
        await kwargs["listener"].text(f"answer to {prompt}")
        return RunResult(text="", stop_reason="end_turn", messages=[])

    athena.ask = ask  # type: ignore[method-assign]
    async with running(athena) as (tui, type_, out):
        await type_("first\r")
        await until(lambda: tui.busy)
        await type_("second\r")
        gate.set()
        await until(lambda: "answer to second" in out.getvalue())
    assert seen == ["first", "second"]


async def test_ctrl_c_clears_the_line_then_exits_on_a_double_press(athena):
    async with running(athena) as (tui, type_, out):
        await type_("half a thought")
        await type_("\x03")
        assert tui.buffer.text == ""
        await type_("\x03")
        assert "again to exit" in "".join(t for _, t, *_ in tui._footer_left())
        await type_("\x03")
        await until(lambda: not tui.app.is_running)


def test_previews_and_titles():
    assert preview('[{"id": 1}, {"id": 2}]') == "2 results"
    assert preview('{"cases": [1, 2, 3], "total": 3}') == "3 cases"
    assert preview("first line\nsecond\nthird") == "first line … +2 lines"
    assert preview("") == "(no output)"
    assert tool_title("search_knowledge", {"query": "backup quota", "limit": 3}) == 'search_knowledge(query: backup quota, limit: 3)'


async def test_the_approve_suggestions_leave_out_a_reply_that_repeats_internal_knowledge(athena):
    cases = [(await athena.ingest(message_event(thread=f"t{n}", key=f"m{n}"))).case_id for n in range(3)]  # one reply each
    listed = athena.dispatcher.create_draft(kind="reply", body="Set memory limit, upload size", case_id=cases[0],
                                            meta={"internal_list": [{"knowledge_id": "k1", "title": "Ticket note", "labels": ["a"]}]})
    quoted = athena.dispatcher.create_draft(kind="reply", body="Restart the worker", case_id=cases[1],
                                            meta={"internal_quote": {"knowledge_id": "k1", "title": "Ticket note"}})
    plain = athena.dispatcher.create_draft(kind="reply", body="Try clearing the cache", case_id=cases[2])
    async with running(athena) as (tui, _type, _out):
        tui.refresh_status()
        hints = dict(tui.status.drafts)  # /reject and /draft still offer them, marked
        assert "[internal list] Set memory limit" in hints[listed.id]
        assert "[internal note] Restart the worker" in hints[quoted.id]
        assert "[internal" not in hints[plain.id]
        # /approve doesn't: those are approved in the console, where the warning and the whole reply are shown (round 7).
        assert [k.split()[0] for k, _ in tui.status.approvals] == [plain.id]
