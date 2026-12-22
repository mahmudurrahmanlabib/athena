"""The model-call ledger and a case's trace (sprint task D, issue #97): every model call is a row with its tokens, cost
and purpose, and a case shows each step it went through with what the step cost and the total."""

from __future__ import annotations

import importlib
import json
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select, text

from athena import jev as jev_module
from athena import ledger
from athena.config import Config, JevConfig, ModelPrice
from athena.db import AgentRun, now
from athena.db_ledger import ModelCall
from athena.providers import ProviderError
from athena.runtime import Athena
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event, response, text_block, tool_block

ON = {"model_ledger": True}
OPUS_IN, OPUS_OUT, OPUS_READ = 4.00, 20.00, 0.20  # claude-opus-5-5, the default model, per million tokens


def rows(athena: Athena) -> list[ModelCall]:
    with athena.db.session() as s:
        return list(s.scalars(select(ModelCall).order_by(ModelCall.created_at)))


def build(tmp_path, *, features: dict[str, bool] | None = None, script: list[Any] | None = None, **overrides: Any) -> Athena:
    return Athena(make_config(tmp_path, features={**ON, **(features or {})}, **overrides), client=FakeClient(script or []))


def usage_response(*blocks: Any, input_tokens: int = 100, output_tokens: int = 20, cache_read: int = 0, cache_write: int = 0,
                   stop_reason: str = "end_turn") -> Any:
    return SimpleNamespace(content=list(blocks), stop_reason=stop_reason,
                           usage=SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens,
                                                 cache_read_input_tokens=cache_read, cache_creation_input_tokens=cache_write))


def opus(tin: int, tout: int, read: int = 0) -> float:
    return round((tin * OPUS_IN + tout * OPUS_OUT + read * OPUS_READ) / 1_000_000, 8)


# ----- the flag and the table ----------------------------------------------------------------------------------------


def test_the_flag_is_off_by_default_and_needs_nothing():
    from athena.config import FEATURE_NEEDS, FEATURES

    assert "model_ledger" in FEATURES and FEATURE_NEEDS["model_ledger"] == ()
    assert Config().feature("model_ledger") is False and Config().prices == {}


async def test_with_the_flag_off_nothing_is_written_and_no_trace_is_offered(tmp_path):
    athena = build(tmp_path, features={"model_ledger": False}, script=[response(text_block("Looked at it."))])
    case_id = (await athena.ingest(message_event())).case_id
    await athena.work_case(case_id)
    assert rows(athena) == []
    assert ledger.record_model_call(athena, provider="anthropic", model="claude-opus-5-5", purpose="draft") is None
    assert rows(athena) == []
    with TestClient(create_app(athena, run_loop=False)) as client:
        assert client.get(f"/api/cases/{case_id}/trace", auth=("lead", "lead-token")).status_code == 404
        page = client.get(f"/cases/{case_id}", auth=("lead", "lead-token"))
        assert page.status_code == 200 and 'id="trace"' not in page.text and "case-cost" not in page.text


def test_the_migration_creates_the_table_and_is_safe_to_run_twice(tmp_path):
    athena = build(tmp_path)
    with athena.db.engine.begin() as conn:
        conn.execute(text("DROP TABLE model_calls"))
    assert "model_calls" not in inspect(athena.db.engine).get_table_names()
    migration = importlib.import_module("athena.migrations.1404_model_calls")
    migration.upgrade(athena.db.engine)
    migration.upgrade(athena.db.engine)  # safe to run twice
    columns = {c["name"] for c in inspect(athena.db.engine).get_columns("model_calls")}
    assert {"id", "case_id", "run_id", "provider", "model", "purpose", "question_id", "input_tokens", "output_tokens",
            "cost_usd", "latency_ms", "outcome", "created_at"} <= columns
    assert ledger.record_model_call(athena, provider="anthropic", model="claude-opus-5-5", purpose="draft", input_tokens=5)


def test_recording_never_raises(tmp_path, caplog):
    broken = SimpleNamespace(session=lambda: (_ for _ in ()).throw(RuntimeError("database gone")))
    assert ledger.record_model_call(broken, provider="anthropic", model="m", purpose="draft") is None
    assert "couldn't record" in caplog.text


# ----- prices --------------------------------------------------------------------------------------------------------


def test_prices_come_from_the_table_and_athena_yaml_wins_for_the_models_it_names():
    assert ledger.cost_of(None, "claude-opus-5-5", input_tokens=1_000_000, output_tokens=1_000_000) == OPUS_IN + OPUS_OUT
    # OpenRouter's name, a dated id and a cache read all find the right price
    assert ledger.price_for(None, "anthropic/claude-opus-5.5").input == OPUS_IN
    assert ledger.price_for(None, "claude-haiku-4-5-20251001").input == 1.00
    assert ledger.cost_of(None, "claude-opus-5-5", input_tokens=1_000_000, cache_read_tokens=1_000_000) == OPUS_READ
    assert ledger.cost_of(None, "claude-opus-5-5", input_tokens=1_000_000, cache_write_tokens=1_000_000) == OPUS_IN * 1.25
    assert ledger.price_for(None, "llama3.1:70b") is None and ledger.cost_of(None, "gpt-local", input_tokens=10) is None
    cfg = Config(prices={"claude-opus-5-5": ModelPrice(input=1, output=2), "gpt-local": ModelPrice(input=0.5, output=1)})
    assert ledger.cost_of(cfg, "claude-opus-5-5", input_tokens=1_000_000, output_tokens=1_000_000) == 3.0
    assert ledger.cost_of(cfg, "gpt-local", input_tokens=2_000_000) == 1.0
    assert ledger.price_for(cfg, "claude-sonnet-5-5").input == 2.00  # the rest of the table still applies


# ----- providers write one row per call --------------------------------------------------------------------------------


async def test_an_anthropic_run_writes_one_row_per_request_with_its_case_run_and_cost(tmp_path):
    athena = build(tmp_path, script=[
        usage_response(tool_block("search_knowledge", {"query": "checkout"}), input_tokens=100, output_tokens=20,
                       cache_read=1000, stop_reason="tool_use"),
        usage_response(text_block("Looked at it."), input_tokens=50, output_tokens=10),
    ])
    case_id = (await athena.ingest(message_event())).case_id
    result = await athena.work_case(case_id)
    assert result.input_tokens == 1150  # the run's own totals are unchanged by the ledger
    first, second = rows(athena)
    with athena.db.session() as s:
        [run] = s.scalars(select(AgentRun).where(AgentRun.case_id == case_id)).all()
    assert {first.run_id, second.run_id} == {run.id} and {first.case_id, second.case_id} == {case_id}
    assert (first.provider, first.model, first.purpose, first.outcome) == ("anthropic", "claude-opus-5-5", "draft", "ok")
    assert (first.input_tokens, first.cache_read_tokens, first.output_tokens) == (1100, 1000, 20)
    assert first.cost_usd == pytest.approx(opus(100, 20, read=1000)) and second.cost_usd == pytest.approx(opus(50, 10))
    assert first.latency_ms is not None and first.latency_ms >= 0


async def test_a_failed_anthropic_call_is_recorded_as_an_error(tmp_path):
    class Broken:
        beta = SimpleNamespace(messages=SimpleNamespace(create=None))

        def __init__(self):
            self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

        async def create(self, **_: Any) -> Any:
            raise RuntimeError("upstream 500")

    athena = build(tmp_path)
    athena.brain.provider._client = Broken()
    case_id = (await athena.ingest(message_event())).case_id
    with pytest.raises(RuntimeError):
        await athena.brain.run("Look at it", ctx=_ctx(case_id))
    [row] = rows(athena)
    assert row.outcome == "error" and row.case_id == case_id and row.cost_usd is None and row.input_tokens == 0


def _ctx(case_id: str | None = None, **extra: Any) -> Any:
    from athena.tooling import ToolContext

    return ToolContext(origin="web", case_id=case_id, extra=extra)


def openai_reply(content: str = "Done.", **usage: Any) -> dict[str, Any]:
    return {"model": usage.pop("model", None) or "anthropic/claude-opus-5.5",
            "choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 30, **usage}}


def http(replies: list[Any], seen: list[Any]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        status, body = replies.pop(0)
        return httpx.Response(status, json=body)

    return httpx.MockTransport(handler)


async def test_openrouter_takes_the_cost_from_its_reply(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-fake")
    cfg = make_config(tmp_path, features=ON)
    cfg.model.provider = "openrouter"
    athena = Athena(cfg)
    athena.brain.provider._transport = http([(200, openai_reply(cost=0.0123))], seen := [])
    await athena.brain.run("Say hi", ctx=_ctx(purpose="holding"))
    [row] = rows(athena)
    assert (row.provider, row.model, row.purpose) == ("openrouter", "anthropic/claude-opus-5.5", "holding")
    assert (row.input_tokens, row.output_tokens, row.cost_usd, row.outcome) == (120, 30, 0.0123, "ok")
    assert "usage" not in seen[0]  # the request itself is unchanged


async def test_an_openai_compatible_model_is_priced_from_the_table_and_a_refusal_is_an_error(tmp_path, monkeypatch):
    cfg = make_config(tmp_path, features=ON, prices={"gpt-local": ModelPrice(input=1.0, output=2.0)})
    cfg.model.provider, cfg.model.name, cfg.model.base_url = "openai", "gpt-local", "http://localhost:11434/v1"
    athena = Athena(cfg)
    athena.brain.provider._transport = http([
        (200, openai_reply(model="gpt-local", prompt_tokens=1000, completion_tokens=500, prompt_tokens_details={"cached_tokens": 0})),
        (400, {"error": "bad request"}),
    ], [])
    await athena.brain.run("Say hi", ctx=_ctx())
    with pytest.raises(ProviderError):
        await athena.brain.run("Say hi again", ctx=_ctx())
    ok, failed = rows(athena)
    assert (ok.provider, ok.model, ok.purpose, ok.cost_usd) == ("openai", "gpt-local", "ask", pytest.approx(0.002))
    assert failed.outcome == "error" and failed.cost_usd is None


# ----- Jev and the draft check ---------------------------------------------------------------------------------------


def jev_completion(answers: dict[str, Any]) -> dict[str, Any]:
    return {"choices": [{"message": {"role": "assistant", "content": json.dumps({"answers": answers})}}],
            "usage": {"prompt_tokens": 400, "cost": 0.00002}}


def with_jev(athena: Athena) -> list[httpx.Request]:
    seen: list[httpx.Request] = []

    def handler(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        return httpx.Response(200, json=jev_completion({"q": {"type": "noul", "noul": 0.9}}))

    athena.jev.transport = httpx.MockTransport(handler)
    return seen


async def test_every_jev_call_writes_a_row_with_purpose_jev_on_its_own_athena_only(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-fake")
    one = build(tmp_path / "one", features={"jev": True}, jev=JevConfig())
    other = build(tmp_path / "two", features={"jev": True}, jev=JevConfig())
    with_jev(one)
    assert jev_module.ledger_hooks == []  # nothing process-wide: each Athena keeps its own hook
    await one.jev.ask_yes_no("Is this spam?", "win a prize", purpose="triage", case_id="cas_1")
    [row] = rows(one)
    assert (row.purpose, row.question_id, row.case_id, row.provider) == ("jev", "triage:q", "cas_1", "openrouter")
    assert (row.input_tokens, row.cost_usd, row.outcome, row.model) == (400, 0.00002, "ok", "~typesafe/jev-latest")
    assert rows(other) == []


CLEAN = json.dumps({"claims": [{"claim": "Clearing the cache fixes it", "status": "supported", "evidence": [1], "note": ""}]})


async def test_the_draft_check_is_recorded_as_a_check_on_its_own_run(tmp_path):
    athena = build(tmp_path, features={"draft_verification": True})
    athena.verifier.client = FakeClient([response(text_block(CLEAN))])
    case_id = (await athena.ingest(message_event())).case_id
    d = athena.dispatcher.create_draft(kind="reply", body="Clear the cache.", case_id=case_id,
                                       evidence=["kb_1: clearing the cache fixes it"], confidence=0.9)
    await athena.dispatcher.submit(d)
    [row] = rows(athena)
    with athena.db.session() as s:
        [run] = s.scalars(select(AgentRun).where(AgentRun.origin == "verify")).all()
    assert (row.purpose, row.run_id, row.case_id) == ("check", run.id, case_id)
    assert row.cost_usd == pytest.approx(opus(100, 20))


# ----- the trace ----------------------------------------------------------------------------------------------------


SEV1 = {"spam": {"type": "noul", "noul": 0.02}, "no_reply": {"type": "noul", "noul": 0.03},
        "security_risk": {"type": "noul", "noul": 0.05}, "deep": {"type": "noul", "noul": 0.2},
        "severity": {"type": "choice", "choice": "high", "confidence": 0.9}, "intent": {"type": "choice", "choice": "problem"}}


async def test_a_case_worked_end_to_end_shows_every_step_and_a_total_cost(tmp_path, monkeypatch):
    """A message comes in, Jev sorts it, the route sends it to the Brain, which drafts a reply; the checker checks it,
    the gate holds it for a person, Sam approves, it is sent, and a person closes the case."""
    from test_jev_triage import FIXTURE

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-fake")
    answers = next(c for c in FIXTURE["cases"] if c["message"].startswith("All my sites are down"))["answers"]
    athena = build(tmp_path, features={"jev": True, "draft_verification": True}, jev=JevConfig(), jev_triage="on",
                   products=["FlyWP", "FlyCommerce", "Klasio"])
    athena.products.sync(["FlyWP", "FlyCommerce", "Klasio"])
    athena.jev.transport = httpx.MockTransport(lambda r: httpx.Response(200, json=jev_completion(answers)))
    athena.verifier.client = FakeClient([response(text_block(CLEAN))])
    case_id = (await athena.ingest(message_event(body="All my sites are down after your server update"))).case_id
    athena.brain.provider._client = FakeClient([
        response(tool_block("draft_reply", {"case_id": case_id, "body": "We're on it: the update is being rolled back.",
                                            "kind": "reply", "confidence": 0.9, "evidence": ["kb_1: rollback runbook"]}, "t1")),
        response(text_block("Drafted a reply.")),
    ])
    await athena.work_case(case_id)
    [draft] = [d for d in athena.dispatcher.pending() if d.case_id == case_id and d.kind == "reply"]

    with TestClient(create_app(athena, run_loop=False)) as client:
        r = client.post(f"/api/drafts/{draft.id}/approve", json={"revision": draft.revision, "content_hash": draft.content_hash},
                        auth=("agent", "agent-token"))
        assert r.status_code == 200, r.text
        assert client.post(f"/api/cases/{case_id}/close", auth=("lead", "lead-token")).status_code == 200
        got = client.get(f"/api/cases/{case_id}/trace", auth=("lead", "lead-token"))
        assert got.status_code == 200, got.text
        trace = got.json()
        page = client.get(f"/cases/{case_id}", auth=("lead", "lead-token")).text

    steps = [i["step"] for i in trace["items"]]
    for step in ("in", "sort", "route", "draft", "check", "gate", "approval", "send", "mark"):
        assert step in steps, (step, steps)
    # The automatic acknowledgment is drafted, gated and sent at intake, before Jev sorts; the reply's own chain then
    # reads in the flow's order.
    chain = [i["step"] for i in trace["items"] if i["detail"].get("draft_id") in (None, draft.id)]
    firsts = [chain.index(s) for s in ("in", "sort", "route", "draft", "check", "gate", "approval", "send", "mark")]
    assert firsts == sorted(firsts), chain
    every = rows(athena)
    assert {r.purpose for r in every} == {"jev", "draft", "check"}
    assert trace["total"]["calls"] == len(every) == 4  # one Jev ask, two drafting requests, one check
    assert trace["total"]["cost_usd"] == pytest.approx(sum(r.cost_usd for r in every)) and trace["total"]["cost_usd"] > 0
    assert trace["total"]["unpriced"] == 0
    by_step = {s["step"]: s for s in trace["steps"]}
    assert by_step["sort"]["cost_usd"] == pytest.approx(0.00002)
    assert by_step["draft"]["cost_usd"] == pytest.approx(2 * opus(100, 20))
    assert by_step["check"]["cost_usd"] == pytest.approx(opus(100, 20))
    assert sum(s["cost_usd"] or 0 for s in trace["steps"]) == pytest.approx(trace["total"]["cost_usd"])
    gate = next(i for i in trace["items"] if i["step"] == "gate" and i["detail"].get("draft_id") == draft.id)
    assert gate["detail"]["waits"] is True and "waits for a person" in gate["what"]
    assert ledger.case_cost(athena.db, case_id)["cost_usd"] == pytest.approx(trace["total"]["cost_usd"])
    # The case page shows the trace and the total
    assert 'id="trace"' in page and f"${trace['total']['cost_usd']:.4f}" in page and "Jev sorted the message" in page


async def test_a_run_without_ledger_rows_still_shows_with_its_tokens_and_no_cost(tmp_path):
    athena = build(tmp_path)
    case_id = (await athena.ingest(message_event())).case_id
    with athena.db.session() as s:
        s.add(AgentRun(case_id=case_id, origin="proactive", model="claude-code · default", task="t", input_tokens=900,
                       output_tokens=40, stop_reason="end_turn"))
    from athena import trace

    got = trace.build(athena, case_id)
    [run] = [i for i in got["items"] if i["source"] == "run"]
    assert (run["step"], run["input_tokens"], run["cost_usd"]) == ("draft", 900, None)
    assert got["total"] == {"calls": 0, "cost_usd": 0, "input_tokens": 0, "output_tokens": 0, "unpriced": 0}


def test_the_trace_keeps_the_same_product_scope_as_the_case(tmp_path, monkeypatch):
    import asyncio

    from test_approvals_e2e_r9 import signed_in
    from test_support_loop_e2e import ENGINEER, world

    athena, _ = world(tmp_path, monkeypatch)
    athena.config.features["model_ledger"] = True
    athena.products.sync(["Klasio", "FlyWP"])
    mine = asyncio.run(athena.ingest(message_event("Quiz export does nothing", product="Klasio"))).case_id
    theirs = asyncio.run(athena.ingest(message_event("Backups fail", thread="t2", key="m2", product="FlyWP"))).case_id
    sam = signed_in(athena, ENGINEER)
    try:
        assert sam.get(f"/api/cases/{mine}/trace").status_code == 200
        assert sam.get(f"/api/cases/{theirs}/trace").status_code == 404
        assert sam.get("/api/cases/cas_nope/trace").status_code == 404
    finally:
        sam.__exit__(None, None, None)


# ----- reading it back, retention -----------------------------------------------------------------------------------


async def test_spend_totals_by_day_model_purpose_provider_and_product(tmp_path):
    athena = build(tmp_path, products=["Klasio"])
    klasio = next(p.id for p in athena.products.all() if p.slug == "klasio")
    case_id = (await athena.ingest(message_event(product="Klasio"))).case_id
    for model, purpose, cost in (("claude-opus-5-5", "draft", 0.5), ("claude-opus-5-5", "check", 0.25),
                                 ("~typesafe/jev-latest", "jev", 0.001)):
        ledger.record_model_call(athena, case_id=case_id, provider="anthropic", model=model, purpose=purpose, cost_usd=cost,
                                 input_tokens=10)
    ledger.record_model_call(athena, provider="openai", model="gpt-local", purpose="ask", input_tokens=5)  # no case, no price
    since = now() - timedelta(days=1)
    [day] = ledger.spend(athena.db, since=since)
    assert day["key"] == now().date().isoformat() and day["calls"] == 4 and day["cost_usd"] == pytest.approx(0.751)
    assert day["unpriced"] == 1 and day["input_tokens"] == 35
    assert [e["key"] for e in ledger.spend(athena.db, since=since, by="model")][0] == "claude-opus-5-5"
    assert {e["key"]: e["cost_usd"] for e in ledger.spend(athena.db, since=since, by="purpose")}["check"] == 0.25
    products = {e["key"]: e["calls"] for e in ledger.spend(athena.db, since=since, by="product")}
    assert products == {klasio: 3, None: 1}
    assert [e["calls"] for e in ledger.spend(athena.db, since=since, by="product", product_ids={klasio})] == [3]
    assert ledger.spend(athena.db, since=now() + timedelta(days=1)) == []
    with pytest.raises(ValueError):
        ledger.spend(athena.db, since=since, by="colour")


async def test_retention_unlinks_a_purged_cases_calls_and_keeps_their_cost(tmp_path):
    from athena.retention import Retention

    athena = build(tmp_path)
    case_id = (await athena.ingest(message_event())).case_id
    ledger.record_model_call(athena, case_id=case_id, provider="anthropic", model="claude-opus-5-5", purpose="draft",
                             cost_usd=0.1)
    Retention(athena).delete_cases([case_id])
    [row] = rows(athena)
    assert row.case_id is None and row.cost_usd == 0.1
