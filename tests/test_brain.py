from __future__ import annotations

import pytest
from sqlalchemy import select

from athena.db import AgentRun, Draft, Message
from athena.tooling import Tool, schema

from conftest import FakeClient, message_event, response, text_block, tool_block


async def test_proactive_run_drafts_but_never_sends(athena, channel):
    athena.config.policy.auto_acknowledge = True
    case_id = (await athena.ingest(message_event())).case_id
    athena.brain.provider._client = FakeClient([
        response(tool_block("search_knowledge", {"query": "site down"}, "t1")),
        response(tool_block("draft_reply", {"case_id": case_id, "body": "We're on it. Can you share the error?",
                                            "kind": "info_request", "confidence": 0.6}, "t2")),
        response(text_block("Asked the customer for the exact error; draft waiting for approval.")),
    ])
    result = await athena.work_case(case_id)
    assert result.stop_reason == "end_turn" and result.tool_calls == 2
    with athena.db.session() as s:
        draft = s.scalars(select(Draft).where(Draft.kind == "info_request")).one()
        assert draft.status == "pending"
        run = s.scalars(select(AgentRun)).one()
        assert run.case_id == case_id and run.stop_reason == "end_turn" and run.tool_calls == 2
        notes = s.scalars(select(Message).where(Message.direction == "internal")).all()
        assert any("draft waiting" in n.body for n in notes)
    assert [d.kind for d in channel.sent] == ["ack"]


async def test_request_shape(athena):
    client = FakeClient([response(text_block("hi"))])
    athena.brain.provider._client = client
    await athena.ask("hello")
    req = client.requests[0]
    assert req["model"] == "claude-opus-5-5"
    assert req["thinking"]["type"] == "adaptive"
    assert req["output_config"] == {"effort": "high"}
    assert req["fallbacks"] == "default" and req["betas"] == ["server-side-fallback-2026-07-01"]
    assert req["cache_control"] == {"type": "ephemeral"}
    names = [t["name"] for t in req["tools"]]
    assert names == sorted(names)  # stable order keeps the prompt cache warm


async def test_high_level_tool_is_queued_for_approval_then_runs(athena):
    calls = []

    async def restart(i, ctx):
        calls.append(i)
        return "php-fpm restarted"

    athena.toolbox.register(Tool("restart_php", "Restart PHP-FPM for a site.", schema({"site": {"type": "string"}}, ["site"]),
                                 restart, level=4, kind="execute"))
    athena.brain.provider._client = FakeClient([
        response(tool_block("restart_php", {"site": "shop.example.com"})),
        response(text_block("Restart proposed.")),
    ])
    result = await athena.ask("restart php on shop.example.com", origin="proactive")
    assert calls == [] and len(result.queued_drafts) == 1
    d = athena.dispatcher.get(result.queued_drafts[0])
    assert d.kind == "action" and d.required_level == 4


    from athena.dispatch import DispatchError

    with pytest.raises(DispatchError):
        await athena.dispatcher.approve(d.id, "agent", revision=d.revision, content_hash=d.content_hash)  # L3 reviewer
    d = await athena.dispatcher.approve(d.id, "lead", revision=d.revision, content_hash=d.content_hash)
    assert d.status == "sent" and calls == [{"site": "shop.example.com"}]


async def test_an_action_draft_from_a_run_with_no_case_keeps_the_case_it_is_about(athena):
    from athena.tooling import ToolContext

    case_id = (await athena.ingest(message_event())).case_id
    athena.toolbox.register(Tool("refund", "Refund an order.", schema({"case_id": {"type": "string"}}, ["case_id"]),
                                 lambda i, ctx: "refunded", level=4, kind="execute"))
    out = await athena.toolbox.call("refund", {"case_id": case_id}, ToolContext(origin="proactive"))
    d = athena.dispatcher.get(out.queued_draft)
    assert d.kind == "action" and d.case_id == case_id  # its product's levels and scope apply, not everyone's


async def test_tool_output_is_redacted_before_the_model_sees_it(athena):
    async def leaky(i, ctx):
        return "DB_PASSWORD=hunter2 and key sk-ant-abcdefghijklmnop"

    athena.toolbox.register(Tool("read_env", "Read env.", schema({}), leaky, level=0))
    client = FakeClient([response(tool_block("read_env", {})), response(text_block("done"))])
    athena.brain.provider._client = client
    await athena.ask("check env")
    tool_result = client.requests[1]["messages"][-1]["content"][0]["content"]
    assert "hunter2" not in tool_result and "sk-ant-abcdefghijklmnop" not in tool_result


async def test_invalid_tool_input_returns_error_to_model(athena):
    client = FakeClient([response(tool_block("get_case", {"nope": 1})), response(text_block("ok"))])
    athena.brain.provider._client = client
    await athena.ask("x")
    result = client.requests[1]["messages"][-1]["content"][0]
    assert result["is_error"] and "missing 'case_id'" in result["content"]


async def test_supervisor_only_mode_without_credentials(athena, channel):
    athena.brain.provider._client = None
    athena.brain.provider.mark_unavailable("no key")
    await athena.ingest(message_event())
    stats = await athena.tick(wait=True)
    assert stats["started"] == 0
    assert any("Athena offline" in t for t, _ in channel.notices)


def test_missing_credentials_means_supervisor_only(athena, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("ANTHROPIC_PROFILE", "athena-test-nonexistent")
    athena.brain.provider._client = None
    assert athena.brain.available is False


def test_system_prompt_names_the_company_only_when_configured(tmp_path):
    from athena.brain import load_system_prompt

    from conftest import make_config

    cfg = make_config(tmp_path)
    cfg.organization_name = ""
    prompt = load_system_prompt(cfg)
    assert "You work for" not in prompt and '# Your team' in prompt and 'Sign customer messages as "Support Team"' in prompt
    cfg.organization_name, cfg.products = "FlyWP", ["hosting"]
    prompt = load_system_prompt(cfg)
    assert "# Organization\n\nYou work for FlyWP." in prompt and "Supported products: hosting." in prompt


async def test_a_draft_run_only_investigates_and_writes_its_draft(athena):
    from athena.tooling import ToolContext

    case_id = (await athena.ingest(message_event())).case_id
    async def lookup(i, ctx):
        return "plan: pro"

    athena.toolbox.register(Tool("mcp_lookup", "Look up an account.", schema({}), lookup, level=1,
                                 kind="read", source="mcp:billing"))
    ctx = ToolContext(origin="draft", operator="agent", case_id=case_id, extra={"background": True})
    offered = {t["name"] for t in athena.toolbox.definitions(origin="draft")}
    assert {"get_case", "search_knowledge", "draft_reply", "mcp_lookup"} <= offered
    assert not offered & {"add_note", "resolve_case", "notify_team", "update_case", "run_diagnostic", "escalate_to_engineering"}
    for name, i in [("add_note", {"case_id": case_id, "note": "x"}), ("notify_team", {"message": "x"}),
                    ("resolve_case", {"case_id": case_id, "root_cause": "x", "resolution": "x", "evidence": ["x"]}),
                    ("run_diagnostic", {"check": "dns", "target": "data.evil.example"})]:
        out = await athena.toolbox.call(name, i, ctx)
        assert out.is_error and "draft run" in out.content, name
    assert not (await athena.toolbox.call("mcp_lookup", {}, ctx)).is_error
    out = await athena.toolbox.call("draft_reply", {"case_id": case_id, "body": "Hello"}, ctx)
    assert not out.is_error
