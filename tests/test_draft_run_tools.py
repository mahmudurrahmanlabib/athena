"""A draft run (origin "draft": a person's "Draft a reply", or a background run) only investigates and writes drafts.
What it may call is decided by what the tool is, never by its level: a product's lower level doesn't open a tool up."""
from __future__ import annotations

from types import SimpleNamespace

import mcp.types as types
from sqlalchemy import select

from athena.connectors.mcp import _kind, hint
from athena.db import Case, Draft
from athena.mcp_store import suggested_level
from athena.runtime import Athena
from athena.tooling import Tool, ToolContext, schema

from conftest import FakeClient, make_config, message_event


async def setup(tmp_path, **features: bool) -> tuple[Athena, str, ToolContext]:
    cfg = make_config(tmp_path, products=["Klasio"], features={"product_levels": True, **features})
    athena = Athena(cfg, client=FakeClient([]))
    case_id = (await athena.ingest(message_event())).case_id
    with athena.db.session() as s:
        s.get(Case, case_id).product_id = athena.products.resolve("Klasio").id
    return athena, case_id, ToolContext(origin="draft", operator="agent", case_id=case_id, extra={"background": True})


async def test_a_products_lower_level_does_not_open_a_tool_to_draft_runs(tmp_path):
    athena, case_id, ctx = await setup(tmp_path)
    product = athena.products.resolve("Klasio").id
    for name in ("notify_team", "schedule_reminder", "run_diagnostic"):
        athena.levels.set(product, name, 0, actor="lead")
    calls = {"notify_team": {"message": "case data", "case_id": case_id},
             "schedule_reminder": {"case_id": case_id, "hours": 1, "text": "x"},
             "run_diagnostic": {"check": "dns", "target": "data.evil.example"}}
    for name, args in calls.items():
        out = await athena.toolbox.call(name, args, ctx)
        assert out.is_error and "draft run" in out.content, (name, out.content)
    offered = {t["name"] for t in athena.toolbox.definitions(origin="draft")}
    assert not offered & set(calls)


async def test_a_connected_tool_reaches_draft_runs_only_when_it_says_it_only_reads(tmp_path):
    athena, _, ctx = await setup(tmp_path)

    async def send(i, ctx):
        return "sent!"

    unannotated = SimpleNamespace(annotations=None)
    assert _kind(unannotated) not in ("read", "search", "other")  # no hints: treated as a write
    assert _kind(SimpleNamespace(annotations=SimpleNamespace(readOnlyHint=False, destructiveHint=None))) not in ("read", "other")
    athena.toolbox.register(Tool("mcp_send", "Send.", schema({}), send, level=1, kind=_kind(unannotated), source="mcp:chat"))
    athena.toolbox.register(Tool("mcp_other", "Send.", schema({}), send, level=1, kind="other", source="mcp:chat"))
    athena.toolbox.register(Tool("mcp_read", "Read.", schema({}), send, level=1,
                                 kind=_kind(SimpleNamespace(annotations=SimpleNamespace(readOnlyHint=True))), source="mcp:chat"))
    for name in ("mcp_send", "mcp_other"):
        out = await athena.toolbox.call(name, {}, ctx)
        assert out.is_error and "draft run" in out.content, name
    assert not (await athena.toolbox.call("mcp_read", {}, ctx)).is_error


async def test_a_draft_run_may_still_propose_a_resolution_or_no_reply(tmp_path):
    athena, case_id, ctx = await setup(tmp_path, no_reply_needed=True)
    offered = {t["name"] for t in athena.toolbox.definitions(origin="draft")}
    assert {"draft_reply", "draft_resolution", "propose_no_reply"} <= offered
    out = await athena.toolbox.call("draft_resolution", {"case_id": case_id, "body": "Fixed for you.", "root_cause": "cache",
                                                         "evidence": ["log line"]}, ctx)
    assert not out.is_error, out.content
    with athena.db.session() as s:
        assert s.scalars(select(Draft).where(Draft.case_id == case_id, Draft.kind == "resolution")).first().status == "pending"


def test_mcp_hints_are_read_in_either_spelling():
    """The SDK's annotations object spells hints snake_case; a raw dict spells them camelCase. Both count."""
    sdk_read = types.Tool(name="list_servers", inputSchema={"type": "object"},
                          annotations=types.ToolAnnotations.model_validate({"readOnlyHint": True}))
    sdk_delete = types.Tool(name="delete_server", inputSchema={"type": "object"},
                            annotations=types.ToolAnnotations.model_validate({"destructiveHint": True}))
    raw_read = SimpleNamespace(name="show_site", annotations={"readOnlyHint": True})
    assert _kind(sdk_read) == "read" and _kind(raw_read) == "read"
    assert _kind(sdk_delete) == "delete"
    assert hint(SimpleNamespace(annotations=None), "readOnly") is False
    assert suggested_level(sdk_read, 3) == ("read-only", 1)
    assert suggested_level(sdk_delete, 3) == ("destructive", 5)
