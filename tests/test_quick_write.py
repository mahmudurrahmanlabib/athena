"""One call to a model with no tools, for a person who asked (quick_write.py). The CLIs are faked, as in
test_draft_on_demand.py: no network, no real sign-in."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from sqlalchemy import select

from athena import ai_connections as ai
from athena import quick_write
from athena.db import AgentRun, Draft
from athena.db_ledger import ModelCall
from athena.quick_write import CannotWrite
from athena.runtime import Athena
from test_draft_on_demand import SAM_TOKEN, build, clis  # noqa: F401 - clis is a fixture

from conftest import FakeClient, make_config, message_event, response, text_block, tool_block


async def new_case(athena: Athena) -> str:
    return (await athena.ingest(message_event())).case_id


def rows(athena: Athena, model: Any) -> list[Any]:
    with athena.db.session() as s:
        return list(s.scalars(select(model)))


async def ask(athena: Athena, case_id: str | None, person: str = "sam", **kw: Any) -> str:
    return await quick_write.write(athena, case_id=case_id, person=person, system="Make it shorter.",
                                   task=kw.pop("task", "Hello there"), purpose="rewrite", **kw)


def with_ledger(tmp_path: Any, *script: Any, **overrides: Any) -> Athena:
    return Athena(make_config(tmp_path, features={"model_ledger": True}, **overrides), client=FakeClient(list(script)))


async def test_the_teams_ai_is_asked_once_with_no_tools_and_the_run_is_kept(tmp_path):
    athena = with_ledger(tmp_path, response(text_block("  Short text.  ")))
    case_id = await new_case(athena)
    assert await ask(athena, case_id, "lead", task="The key is sk-ant-api03-" + "x" * 60) == "Short text."
    [request] = athena.brain._client.requests
    assert not request.get("tools") and "Make it shorter." in str(request["system"])
    assert "x" * 60 not in str(request["messages"])  # secrets are taken out before a model reads it
    [run] = rows(athena, AgentRun)
    assert (run.case_id, run.origin, run.stop_reason, run.error, run.tool_calls) == (case_id, "draft", "end_turn", "", 0)
    assert (run.input_tokens, run.output_tokens) == (100, 20) and run.finished_at and "x" * 60 not in run.task
    [call] = rows(athena, ModelCall)
    assert (call.purpose, call.case_id, call.run_id, call.outcome) == ("rewrite", case_id, run.id, "ok")
    assert rows(athena, Draft) == []  # it writes text, nothing else


async def test_it_works_without_a_case(tmp_path):
    athena = with_ledger(tmp_path, response(text_block("A question?")))
    assert await ask(athena, None, "lead") == "A question?"


async def test_the_model_router_is_asked_as_for_a_reworded_answer(tmp_path):
    athena = with_ledger(tmp_path, response(text_block("ok")))
    asked = []
    athena._route = lambda ctx, task, case_id=None, **kw: asked.append((task, case_id)) or None  # type: ignore[method-assign]
    assert await ask(athena, None, "lead") == "ok"
    assert asked == [("adapt", None)]


async def test_with_no_team_ai_it_runs_on_the_persons_own_with_their_sign_in_and_no_tools(tmp_path, clis):  # noqa: F811
    athena = build(tmp_path, team_ai=False)
    athena.config.features["model_ledger"] = True
    await ai.connect_claude(athena, "sam", SAM_TOKEN)
    case_id = await new_case(athena)
    before = len(clis.calls("claude"))
    assert await ask(athena, case_id) == "Hello from Claude Code, token ending sam-good"
    [call] = clis.calls("claude")[before:]
    assert call["env"] == {"CLAUDE_CODE_OAUTH_TOKEN": SAM_TOKEN, "CLAUDE_CONFIG_DIR": str(tmp_path / "ai" / "sam" / "claude")}
    assert "--mcp-config" not in call["argv"] and "--strict-mcp-config" in call["argv"]
    [run] = rows(athena, AgentRun)
    assert (run.model, run.origin, run.error) == ("personal:claude-code", "draft", "")  # Sam's plan, not the team's budget
    [spent] = rows(athena, ModelCall)
    assert (spent.purpose, spent.cost_usd) == ("rewrite", 0.0)


async def test_nobody_elses_ai_is_used_and_the_error_is_plain(tmp_path, clis):  # noqa: F811
    athena = build(tmp_path, team_ai=False)
    await ai.connect_claude(athena, "sam", SAM_TOKEN)
    before = len(clis.calls())
    with pytest.raises(CannotWrite, match="no model access right now.*then try again"):
        await ask(athena, None, "alex")
    assert len(clis.calls()) == before and rows(athena, AgentRun) == []


async def test_a_failing_own_ai_is_told_to_its_owner(tmp_path, clis):  # noqa: F811
    athena = build(tmp_path, team_ai=False)
    await ai.connect_claude(athena, "sam", SAM_TOKEN)
    good = athena.draft_ai("sam")
    athena.draft_ai = lambda person: (good[0], {**good[1], "CLAUDE_CODE_OAUTH_TOKEN": "revoked"}, good[2])  # type: ignore
    with pytest.raises(CannotWrite, match="Your Claude Code didn't work"):
        await ask(athena, None)
    assert rows(athena, AgentRun)[0].stop_reason == "error"
    assert ai.get(athena.db, "sam", "claude-code").status != "connected"


@pytest.mark.parametrize("answer", [response(text_block("   ")), response(text_block("Half a sent"), stop_reason="max_tokens"),
                                    response(tool_block("draft_reply", {"body": "x"}))])
async def test_an_empty_or_unfinished_answer_is_not_text(tmp_path, answer):
    athena = with_ledger(tmp_path, answer)
    with pytest.raises(CannotWrite, match="nothing was written"):
        await ask(athena, None, "lead")
    assert len(athena.brain._client.requests) == 1 and rows(athena, Draft) == []


async def test_a_failed_or_slow_call_says_so_without_the_errors_own_text(tmp_path):
    athena = with_ledger(tmp_path)

    async def broken(**_: Any) -> Any:
        raise RuntimeError("customer words")

    async def slow(**_: Any) -> Any:
        await asyncio.Event().wait()

    messages = athena.brain._client.beta.messages
    messages.create = broken
    with pytest.raises(CannotWrite) as failed:
        await ask(athena, None, "lead")
    assert "customer words" not in str(failed.value)
    messages.create = slow
    with pytest.raises(CannotWrite, match="too long"):
        await ask(athena, None, "lead", timeout=0.01)
    assert [r.stop_reason for r in rows(athena, AgentRun)] == ["error", "error"]
    assert all(r.finished_at for r in rows(athena, AgentRun))
