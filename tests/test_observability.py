"""Observability (sprint task M, issue #108): GET /metrics and who may read it, the numbers in /api/metrics, a quality
score per draft, and alerts that are told once per condition and again only after it cleared."""

from __future__ import annotations

import importlib
import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select

from athena import observability, queue
from athena.config import FEATURE_NEEDS, FEATURES, Config, ConnectorConfig, JevConfig, ObservabilityConfig, PagerConfig, PagerProduct
from athena.db import Approval, AuditEvent, Case, Draft, Outbound, now
from athena.db_ledger import ModelCall
from athena.db_notices import Notice
from athena.db_pager import Page
from athena.runtime import Athena
from athena.web.app import create_app

from conftest import FakeClient, make_config

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "fake-metrics-token"
BEARER = {"Authorization": f"Bearer {TOKEN}"}
ON = {"observability": True, "model_ledger": True}


def build(tmp_path: Any, *, features: dict[str, bool] | None = None, settings: dict[str, Any] | None = None, **overrides: Any) -> Athena:
    return Athena(make_config(tmp_path, products=["FlyWP", "Klasio"], features={**ON, **(features or {})},
                              observability=ObservabilityConfig(metrics_token=TOKEN, **(settings or {})), **overrides), client=FakeClient([]))


def add(athena: Athena, *rows: Any) -> Any:
    with athena.db.session() as s:
        s.add_all(rows)
        s.flush()
        return rows[0].id


def pid(athena: Athena, slug: str) -> str:
    return athena.products.resolve(slug).id


def a_case(athena: Athena, slug: str | None = "flywp", **fields: Any) -> str:
    return add(athena, Case(org_id="test", title="Priya's site is down", product_id=pid(athena, slug) if slug else None, **fields))


def a_draft(athena: Athena, case_id: str | None, *, by: str = "athena", kind: str = "reply", **fields: Any) -> str:
    fields.setdefault("thread_key", f"t-{now().timestamp()}-{by}")
    return add(athena, Draft(case_id=case_id, kind=kind, body="Hello Priya", content_hash="h", created_by=by, **fields))


def decide(athena: Athena, draft_id: str, decision: str = "approve", *, note: str = "", via: str = "web", by: str = "lead") -> None:
    add(athena, Approval(draft_id=draft_id, revision=1, content_hash="h", approver=by, decision=decision, note=note, via=via))


def spend(athena: Athena, usd: float | None, case_id: str | None = None, *, at: datetime | None = None, model: str = "claude-sonnet-5-5",
          purpose: str = "draft", outcome: str = "ok") -> None:
    add(athena, ModelCall(case_id=case_id, provider="anthropic", model=model, purpose=purpose, cost_usd=usd, outcome=outcome,
                          input_tokens=10, output_tokens=5, created_at=at or now()))


def triage(athena: Athena, case_id: str, kind: str, level: int | None) -> None:
    athena.db.audit("test", "jev", "jev.triage", case_id, route={"kind": kind, "level": level}, mode="on")


def parse(text: str) -> dict[str, float]:
    """{'name{labels}': value} of a Prometheus page, checking each line's shape on the way."""
    out = {}
    for line in text.splitlines():
        if line.startswith("#"):
            assert re.match(r"# (HELP|TYPE) athena_\w+ .+", line)
            continue
        found = re.fullmatch(r'(athena_\w+(?:\{\w+="[^"]*"(?:,\w+="[^"]*")*\})?) (-?[\d.e+-]+)', line)
        assert found, line
        assert found[1] not in out, f"{found[1]} is there twice"
        out[found[1]] = float(found[2])
    return out


def scrape(athena: Athena, at: datetime | None = None) -> dict[str, float]:
    return parse(observability.prometheus(athena, at))


def numbers(athena: Athena, days: float = 7) -> dict[str, Any]:
    got = observability.snapshot(athena, since=now() - timedelta(days=days))
    assert got["errors"] == []
    return got


def notices(athena: Athena) -> list[str]:
    return [text for text, _ in athena.connectors.get("desk").notices]


# ----- the flag ------------------------------------------------------------------------------------------------------------


def test_the_flag_is_off_by_default_and_then_nothing_is_there(tmp_path):
    assert "observability" in FEATURES and FEATURE_NEEDS["observability"] == ()
    assert Config().feature("observability") is False and Config().observability.metrics_token == ""
    athena = build(tmp_path, features={"observability": False}, settings={"daily_cost_usd": 1})
    client = TestClient(create_app(athena, run_loop=False))
    assert client.get("/metrics", headers=BEARER).status_code == 404
    assert "observability" not in client.get("/api/metrics", auth=("lead", "lead-token")).json()


async def test_with_the_flag_off_the_tick_tells_nobody(tmp_path):
    athena = build(tmp_path, features={"observability": False}, settings={"daily_cost_usd": 1})
    spend(athena, 50)
    assert await observability.tick(athena) is None
    assert "alerts" not in await athena.tick(wait=True)
    assert notices(athena) == []


# ----- who may read /metrics -----------------------------------------------------------------------------------------------


def test_metrics_takes_the_metrics_token_and_nothing_weaker(tmp_path):
    athena = build(tmp_path)
    athena.config.web.intake_token = "fake-intake-token"
    client = TestClient(create_app(athena, run_loop=False))
    ok = client.get("/metrics", headers=BEARER)
    assert ok.status_code == 200 and ok.headers["content-type"].startswith("text/plain; version=0.0.4")
    assert client.get("/metrics").status_code == 401
    for wrong in ("Bearer nope", "Bearer ", "Bearer", TOKEN, "Bearer fake-intake-token", "Bearer t\u00f6ken".encode("latin-1")):
        assert client.get("/metrics", headers={"Authorization": wrong}).status_code == 401, wrong
    assert client.get(f"/metrics?token={TOKEN}").status_code == 401
    # The token opens only this page.
    assert client.get("/api/metrics", headers=BEARER).status_code == 401
    assert client.post("/api/events", headers=BEARER, json={}).status_code == 401


def test_with_no_token_set_no_bearer_is_accepted_but_a_reviewer_is(tmp_path):
    athena = build(tmp_path)
    athena.config.observability.metrics_token = ""
    client = TestClient(create_app(athena, run_loop=False))
    for header in ("Bearer ", "Bearer", "Bearer None"):
        assert client.get("/metrics", headers={"Authorization": header}).status_code == 401
    assert client.get("/metrics", auth=("lead", "lead-token")).status_code == 200
    assert client.get("/metrics", auth=("lead", "wrong")).status_code == 401


def test_a_person_who_sees_only_some_products_cannot_read_the_whole_installs_metrics(tmp_path, monkeypatch):
    from athena.web import metrics_api

    athena = build(tmp_path)
    client = TestClient(create_app(athena, run_loop=False))
    monkeypatch.setattr(metrics_api, "shows_adoption", lambda who: who.id == "lead")
    assert client.get("/metrics", auth=("agent", "agent-token")).status_code == 403
    assert client.get("/metrics", auth=("lead", "lead-token")).status_code == 200


def test_the_shipped_proxies_do_not_route_metrics_to_athena():
    nginx = (ROOT / "deploy/agentwebui/nginx.conf").read_text()
    to_athena = []
    for modifier, path, body in re.findall(r"location\s+(=|~|\^~)?\s*(\S+)\s*\{([^}]*)\}", nginx):
        if "proxy_pass http://athena;" in body:
            to_athena.append((modifier, path))
    assert ("=", "/healthz") in to_athena and len(to_athena) > 8  # the pattern reads the file
    for modifier, path in to_athena:
        hit = {"=": path == "/metrics", "~": re.search(path, "/metrics") is not None}.get(modifier, "/metrics".startswith(path))
        assert not hit, f"location {modifier} {path} sends /metrics to Athena"
    for caddy in ("deploy/Caddyfile", "webui/deploy/Caddyfile"):
        text = "\n".join(line for line in (ROOT / caddy).read_text().splitlines() if not line.strip().startswith("#"))
        assert "metrics" not in text
    assert "@athena path /webhooks/* /voice/tools/* /api/events /healthz\n" in (ROOT / "deploy/Caddyfile").read_text()


# ----- the numbers ---------------------------------------------------------------------------------------------------------


def test_an_empty_install_reads_zero_not_missing(tmp_path):
    got = scrape(build(tmp_path))
    for name in ('athena_holding_replies_24h{product="flywp"}', "athena_auto_actions_24h", 'athena_queue_items{product="klasio"}',
                 'athena_queue_oldest_age_seconds{product="none"}', "athena_pages_open", 'athena_pages_24h{status="acked"}',
                 'athena_cases_24h{level="none",route="brain"}', "athena_jev_fallbacks_24h", 'athena_jev_calls_24h{outcome="ok"}',
                 'athena_model_cost_today_usd{product="flywp"}', 'athena_drafts_rejected_24h{reason="tone"}',
                 'athena_alerts_active{alert="queue_late"}', "athena_metrics_errors", "athena_jev_up"):
        assert got[name] == 0, name
    assert "athena_drafts_approved_unedited_ratio" not in got  # no share of nothing


def test_cases_by_level_and_route_count_each_case_once_by_its_latest_sort(tmp_path):
    athena = build(tmp_path)
    one, two, three = a_case(athena), a_case(athena), a_case(athena, "klasio")
    a_case(athena)  # Jev never sorted it
    a_case(athena, kind="internal")  # not a customer's
    triage(athena, one, "fallback", None)
    triage(athena, one, "brain", 3)
    triage(athena, two, "brain", 3)
    triage(athena, three, "mark", 0)
    assert numbers(athena)["cases"] == [{"route": "brain", "level": 3, "cases": 2}, {"route": "mark", "level": 0, "cases": 1},
                                        {"route": "untriaged", "level": None, "cases": 1}]
    got = scrape(athena)
    assert got['athena_cases_24h{level="3",route="brain"}'] == 2 and got['athena_cases_24h{level="none",route="untriaged"}'] == 1
    assert got["athena_jev_fallbacks_24h"] == 1  # messages, so the fallback before the second sort still counts


def test_jev_calls_and_cost_per_day_product_and_model(tmp_path):
    athena = build(tmp_path)
    case, other = a_case(athena), a_case(athena, "klasio")
    spend(athena, 1.5, case)
    spend(athena, 0.5, case)
    spend(athena, 0.25, other, model="claude-opus-5-5")
    spend(athena, None, None, model="mystery")
    spend(athena, 4.0, case, at=now() - timedelta(days=3))
    spend(athena, 0.001, case, model="jev", purpose="jev")
    spend(athena, 0, case, model="jev", purpose="jev", outcome="error")
    got = numbers(athena)
    today, before = now().date().isoformat(), (now() - timedelta(days=3)).date().isoformat()
    rows = {(e["day"], e["product"], e["model"]): (e["calls"], e["cost_usd"]) for e in got["cost"]["by_day"]}
    assert rows[(today, "flywp", "claude-sonnet-5-5")] == (2, 2.0) and rows[(before, "flywp", "claude-sonnet-5-5")] == (1, 4.0)
    assert rows[(today, "klasio", "claude-opus-5-5")] == (1, 0.25) and rows[(today, None, "mystery")] == (1, 0.0)
    assert got["cost"]["unpriced_calls"] == 1 and got["cost"]["total_usd"] == 6.251 and got["cost"]["today_usd"] == 2.251
    assert (got["jev"]["calls"], got["jev"]["answered"], got["jev"]["failed"]) == (2, 1, 1)
    page = scrape(athena)
    assert page['athena_model_cost_usd_24h{product="flywp",model="claude-sonnet-5-5"}'] == 2
    assert page['athena_model_calls_24h{product="none",model="mystery"}'] == 1
    assert page['athena_jev_calls_24h{outcome="error"}'] == 1


def test_approved_unedited_rate_leaves_out_people_and_auto_sends(tmp_path):
    athena = build(tmp_path)
    case = a_case(athena)
    decide(athena, a_draft(athena, case, status="sent"))  # as written
    original = a_draft(athena, case, status="superseded", thread_key="edited")
    decide(athena, a_draft(athena, case, by="lead", status="sent", thread_key="edited", meta={"edited_from": original}))
    decide(athena, a_draft(athena, case, by="agent", status="sent"))  # a person wrote it from scratch
    mine = a_draft(athena, case, by="agent", status="superseded", thread_key="own")
    decide(athena, a_draft(athena, case, by="lead", status="sent", thread_key="own", meta={"edited_from": mine}))
    decide(athena, a_draft(athena, case, status="sent"), via="auto_send")
    decide(athena, a_draft(athena, case, kind="action", status="approved"))
    got = numbers(athena)["approvals"]
    assert got == {"approved": 2, "unedited": 1, "rate": 0.5,
                   "by_product": [{"product": "flywp", "approved": 2, "unedited": 1, "rate": 0.5}]}
    assert scrape(athena)["athena_drafts_approved_unedited_ratio"] == 0.5


@pytest.mark.parametrize(("note", "reason"), [
    ("", "no_reason"), ("  ", "no_reason"), ("The price is wrong", "wrong_facts"), ("we can't promise a refund", "policy"),
    ("Too robotic", "tone"), ("didn't answer his second question", "incomplete"), ("Sam already answered this", "not_needed"),
    ("hmm, Priya Raman", "other")])
def test_reject_reasons_are_fixed_words(note, reason):
    assert observability.reject_reason(note) == reason and reason in observability.REASONS


def test_holding_replies_and_automatic_actions_count_once_they_exist(tmp_path):
    athena = build(tmp_path)
    case = a_case(athena)
    for i, (kind, status, sent) in enumerate([("holding", "sent", now()), ("holding", "failed", None), ("reply", "sent", now()),
                                              ("holding", "sent", now() - timedelta(days=2))]):
        add(athena, Outbound(draft_id=a_draft(athena, case, kind=kind), idempotency_key=f"k{i}", status=status, sent_at=sent))
    athena.db.audit("test", "athena:auto", "auto.done", case, tool="add_note")
    athena.db.audit("test", "athena:auto", "dispatch.sent", case, kind="holding")  # counted as a holding reply
    athena.db.audit("test", "athena:auto", "callback.judged", case, kind="chasing")  # a note, not an action
    athena.db.audit("test", "athena", "auto.done", case)
    add(athena, Outbound(draft_id=a_draft(athena, a_case(athena), kind="reply", meta={"knowledge_id": "kn_1"}), idempotency_key="kb",
                         status="sent", sent_at=now()))
    got = scrape(athena)
    assert (got['athena_cases_answered_24h{source="knowledge"}'], got['athena_cases_answered_24h{source="run"}']) == (1, 1)
    assert got['athena_holding_replies_24h{product="flywp"}'] == 1 and got["athena_auto_actions_24h"] == 1


def test_pages_time_to_ack_and_queue_age(tmp_path):
    athena = build(tmp_path)
    case, at = a_case(athena), now()
    for minutes in (2, 4, 30):
        add(athena, Page(org_id="test", case_id=case, product_id=pid(athena, "flywp"), status="acked", acked_by="lead",
                         created_at=at - timedelta(hours=1), acked_at=at - timedelta(hours=1) + timedelta(minutes=minutes)))
    add(athena, Page(org_id="test", status="open", created_at=at - timedelta(days=2)))
    queue.add(athena, case_id=case, kind="reply", level=3)
    old = queue.add(athena, case_id=case, kind="action", level=4)
    done = queue.add(athena, case_id=case, kind="note", level=3)
    queue.mark(athena, done.id, "done", by="lead")
    with athena.db.session() as s:
        s.get(type(old), old.id).created_at = at - timedelta(hours=2)
    got = scrape(athena, at)
    assert got['athena_page_ack_seconds{stat="median"}'] == 240 and got['athena_page_ack_seconds{stat="max"}'] == 1800
    assert got['athena_pages_24h{status="acked"}'] == 3 and got["athena_pages_open"] == 1
    assert got['athena_queue_items{product="flywp"}'] == 2 and got['athena_queue_oldest_age_seconds{product="flywp"}'] == 7200


# ----- quality per draft ---------------------------------------------------------------------------------------------------


def test_each_draft_gets_its_scores_and_what_is_not_known_stays_none(tmp_path):
    athena = build(tmp_path)
    case = a_case(athena)

    def checked(**counts: int) -> dict[str, Any]:
        return {"verification": {"revision": 1, "status": "verified", "counts": counts}}

    good = a_draft(athena, case, status="sent", meta={"jev_check": {"score": 0.9}, **checked(supported=3, unsupported=0, unverifiable=1)})
    decide(athena, good)
    edited = a_draft(athena, case, status="superseded", thread_key="e", meta=checked(supported=1, unsupported=1))
    decide(athena, a_draft(athena, case, by="lead", status="sent", thread_key="e", meta={"edited_from": edited}))
    bad = a_draft(athena, case, status="rejected", meta={"jev_check": 0.2})
    decide(athena, bad, "reject", note="wrong price")
    waiting = a_draft(athena, case, meta={"jev_check": "high", "verification": {"revision": 9, "status": "verified", "counts": {}}})
    auto = a_draft(athena, case, status="sent")
    decide(athena, auto, via="auto_send")
    got = numbers(athena)["quality"]
    scores = {d["draft_id"]: (d["outcome"], d["jev_check"], d["verification"], d["reviewer"], d["overall"]) for d in got["latest"]}
    assert scores == {good: ("approved_unedited", 0.9, 1.0, 1.0, 0.967), edited: ("approved_edited", None, 0.5, 0.5, 0.5),
                      bad: ("rejected", 0.2, None, 0.0, 0.1), waiting: ("waiting", None, None, None, None),
                      auto: ("automatic", None, None, None, None)}
    assert got["drafts"] == 5 and got["scored"] == {"jev_check": 2, "verification": 2, "reviewer": 3, "overall": 3}
    assert got["average"]["reviewer"] == 0.5 and got["average"]["jev_check"] == 0.55
    assert scrape(athena)['athena_draft_quality_score{component="reviewer"}'] == 0.5


# ----- /api/metrics, privacy and size --------------------------------------------------------------------------------------


def test_api_metrics_has_the_block_within_a_persons_products(tmp_path):
    from athena.scope import Scope

    athena = build(tmp_path)
    mine, theirs = a_case(athena), a_case(athena, "klasio")
    for case in (mine, theirs):
        spend(athena, 1, case)
        decide(athena, a_draft(athena, case, status="sent"))
        queue.add(athena, case_id=case, kind="reply", level=3)
    spend(athena, 1, None)
    block = TestClient(create_app(athena, run_loop=False)).get("/api/metrics?days=9999", auth=("lead", "lead-token")).json()["observability"]
    assert block["errors"] == [] and block["cost"]["total_usd"] == 3 and block["approvals"]["approved"] == 2
    assert block["alerts_active"] == [] and len(block["quality"]["latest"]) == 2
    narrow = Scope(None, everything=False, products=frozenset({pid(athena, "flywp")}))
    assert not narrow.everything
    got = observability.snapshot(athena, since=now() - timedelta(days=1), scope=narrow)
    assert got["errors"] == [] and "alerts_active" not in got
    assert got["cost"]["total_usd"] == 1 and got["cost"]["today_usd"] == 1 and got["approvals"]["approved"] == 1
    assert [e["product"] for e in got["queue"]["by_product"]] == ["flywp"]
    assert [d["case_id"] for d in got["quality"]["latest"]] == [mine]


def test_the_page_names_no_customer_person_or_case_and_its_labels_are_capped(tmp_path, monkeypatch):
    monkeypatch.setattr(observability, "MAX_MODELS", 3)
    monkeypatch.setattr(observability, "MAX_PRODUCTS", 1)
    athena = build(tmp_path)
    case = a_case(athena, "klasio")
    for i in range(8):
        spend(athena, 1, case, model=f"model-{i}")
    decide(athena, a_draft(athena, case, status="rejected"), "reject", note="Priya Raman says this is wrong", by="agent")
    add(athena, Page(org_id="test", case_id=case, reason="Priya lost data", ladder=["lead"], status="acked", acked_by="lead", acked_at=now()))
    text = observability.prometheus(athena)
    got = parse(text)
    labels = "".join(re.findall(r"\{[^}]*\}", text))
    for secret in ("Priya", case, '"lead"', '"agent"', TOKEN):
        assert secret not in labels and secret not in text.replace("# HELP", ""), secret
    models = {m for m in re.findall(r'model="([^"]*)"', text)}
    assert len(models) == 4 and "other" in models
    assert set(re.findall(r'product="([^"]*)"', text)) == {"flywp", "other", "none"}
    assert sum(v for k, v in got.items() if k.startswith("athena_model_cost_usd_24h")) == 8  # capped, not dropped


def test_a_label_value_cannot_break_out_of_its_line(tmp_path):
    athena = build(tmp_path)
    spend(athena, 1, None, model='x"} 1\nathena_fake 2')
    assert not re.search(r"^athena_fake", observability.prometheus(athena), re.M)


def test_one_section_that_fails_is_counted_and_the_rest_still_answer(tmp_path, monkeypatch):
    def broken(_: Any) -> Any:
        raise RuntimeError("no such table")

    monkeypatch.setitem(observability.SECTIONS, "pages", broken)
    got = scrape(build(tmp_path))
    assert got["athena_metrics_errors"] == 1 and "athena_pages_open" not in got and "athena_auto_actions_24h" in got


def test_the_dashboard_uses_only_metrics_that_exist():
    board = json.loads((ROOT / "deploy/grafana/athena.json").read_text())
    exprs = [t["expr"] for p in board["panels"] for t in p.get("targets", [])]
    used = set(re.findall(r"\bathena_\w+", " ".join(exprs)))
    assert len(exprs) > 15 and used <= set(observability.METRICS), used - set(observability.METRICS)
    assert not re.search(r"\b(rate|increase|irate)\(", " ".join(exprs))  # gauges, not counters
    assert len({p["id"] for p in board["panels"]}) == len(board["panels"])


def test_every_metric_is_documented_and_can_be_served(tmp_path):
    docs = (ROOT / "docs/DEPLOYMENT.md").read_text()
    assert [m for m in observability.METRICS if f"`{m}`" not in docs] == []
    athena = build(tmp_path)
    case = a_case(athena)
    decide(athena, a_draft(athena, case, status="sent", meta={"jev_check": 1}))
    spend(athena, 1, case)
    add(athena, Page(org_id="test", status="acked", acked_at=now()))
    assert {k.split("{")[0] for k in scrape(athena)} == set(observability.METRICS)


def test_the_indexes_are_there_and_the_migration_runs_twice(tmp_path):
    athena = build(tmp_path)
    importlib.import_module("athena.migrations.1413_observability_indexes").upgrade(athena.db.engine)
    found = {i["name"] for t in ("drafts", "approvals", "outbound", "pages", "audit_events") for i in inspect(athena.db.engine).get_indexes(t)}
    assert {"ix_drafts_created_at", "ix_approvals_created_at", "ix_outbound_sent_at", "ix_pages_created_at", "ix_audit_events_actor_at"} <= found


# ----- alerts --------------------------------------------------------------------------------------------------------------


async def test_cost_over_budget_is_told_once_and_again_the_next_day(tmp_path):
    athena = build(tmp_path, settings={"daily_cost_usd": 2, "product_daily_cost_usd": {"klasio": 1}})
    noon = now().replace(hour=12, minute=0)
    spend(athena, 2, a_case(athena), at=noon)
    assert await observability.tick(athena, noon) == {"raised": 0, "cleared": 0, "active": 0}  # at the budget, not over it
    spend(athena, 0.5, a_case(athena), at=noon)
    assert (await observability.tick(athena, noon))["raised"] == 1
    for minutes in range(1, 4):
        assert (await observability.tick(athena, noon + timedelta(minutes=minutes)))["raised"] == 0
    assert len(notices(athena)) == 1 and "$2.50" in notices(athena)[0] and "$2.00" in notices(athena)[0]
    tomorrow = noon + timedelta(days=1)
    spend(athena, 9, None, at=tomorrow)
    assert await observability.tick(athena, tomorrow) == {"raised": 1, "cleared": 1, "active": 1}
    assert len(notices(athena)) == 2


async def test_a_products_own_budget_is_its_own_condition(tmp_path):
    athena = build(tmp_path, settings={"product_daily_cost_usd": {"klasio": 1}})
    spend(athena, 5, a_case(athena, "flywp"))
    assert (await observability.tick(athena))["raised"] == 0
    spend(athena, 5, a_case(athena, "klasio"))
    assert (await observability.tick(athena))["raised"] == 1
    assert "Klasio" in notices(athena)[0]


async def test_jev_down_for_more_than_ten_minutes_is_told_once_and_again_after_it_recovered(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "fake-key")
    athena = build(tmp_path, features={"jev": True}, jev=JevConfig())
    athena.jev.transport = httpx.MockTransport(lambda r: httpx.Response(500))  # what the check before the alert hears
    start = now()

    def fails(at: datetime) -> None:
        athena.jev.clock = lambda: at
        athena.jev._note("Jev answered HTTP 500: secret provider text")

    fails(start)
    assert (await observability.tick(athena, start + timedelta(minutes=9)))["raised"] == 0
    fails(start + timedelta(minutes=10))
    late = start + timedelta(minutes=11)
    assert (await observability.tick(athena, late))["raised"] == 1
    assert (await observability.tick(athena, late + timedelta(hours=5)))["raised"] == 0
    assert len(notices(athena)) == 1 and "secret provider text" not in notices(athena)[0]
    got = scrape(athena, late)
    assert got["athena_jev_up"] == 0 and got["athena_jev_unavailable_seconds"] == 660
    assert got['athena_alerts_active{alert="jev_unavailable"}'] == 1

    athena.jev._note(None)  # it answers again
    assert (await observability.tick(athena, late + timedelta(hours=6)))["cleared"] == 1
    assert scrape(athena)["athena_jev_up"] == 1
    again = late + timedelta(hours=7)
    fails(again)
    assert (await observability.tick(athena, again + timedelta(minutes=5)))["raised"] == 0  # the ten minutes start over
    assert (await observability.tick(athena, again + timedelta(minutes=11)))["raised"] == 1
    assert len(notices(athena)) == 2


async def test_jev_with_no_key_counts_from_when_it_was_first_seen(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    athena = build(tmp_path, features={"jev": True}, jev=JevConfig())
    start = now()
    assert (await observability.tick(athena, start))["raised"] == 0
    assert (await observability.tick(athena, start + timedelta(minutes=11)))["raised"] == 1
    monkeypatch.setenv("OPENROUTER_API_KEY", "fake-key")
    assert (await observability.tick(athena, start + timedelta(minutes=12)))["cleared"] == 1
    monkeypatch.delenv("OPENROUTER_API_KEY")
    assert (await observability.tick(athena, start + timedelta(minutes=13)))["raised"] == 0


async def test_a_late_queue_is_told_once_per_product_and_again_after_it_was_emptied(tmp_path):
    athena = build(tmp_path)  # the first-reply target here is 30 minutes
    case, at = a_case(athena), now()

    def waits(kind: str, minutes: float) -> str:
        row = queue.add(athena, case_id=case, kind=kind, level=3)
        with athena.db.session() as s:
            s.get(type(row), row.id).created_at = at - timedelta(minutes=minutes)
        return row.id

    first = waits("reply", 20)
    assert (await observability.tick(athena, at))["raised"] == 0
    assert (await observability.tick(athena, at + timedelta(minutes=11)))["raised"] == 1
    second = waits("action", 60)  # one more late item is the same condition
    assert (await observability.tick(athena, at + timedelta(minutes=12)))["raised"] == 0
    queue.mark(athena, first, "done", by="lead")
    assert await observability.tick(athena, at + timedelta(minutes=13)) == {"raised": 0, "cleared": 0, "active": 1}
    queue.mark(athena, second, "done", by="lead")
    assert (await observability.tick(athena, at + timedelta(minutes=14)))["cleared"] == 1
    waits("reply", 45)
    assert (await observability.tick(athena, at))["raised"] == 1
    assert len(notices(athena)) == 2 and all("FlyWP" in n and "Priya" not in n for n in notices(athena))


async def test_queue_sla_minutes_wins_over_the_cases_target(tmp_path):
    athena = build(tmp_path, settings={"queue_sla_minutes": 120})
    queue.add(athena, case_id=a_case(athena), kind="reply", level=3)
    assert (await observability.tick(athena, now() + timedelta(minutes=119)))["raised"] == 0
    assert (await observability.tick(athena, now() + timedelta(minutes=121)))["raised"] == 1


async def test_each_unacknowledged_page_is_told_once_and_an_ack_clears_it(tmp_path):
    athena = build(tmp_path)
    at = now()
    page = add(athena, Page(org_id="test", case_id=a_case(athena), reason="Priya lost data", ladder=["lead"], step=2, created_at=at))
    assert (await observability.tick(athena, at + timedelta(minutes=14)))["raised"] == 0
    assert (await observability.tick(athena, at + timedelta(minutes=16)))["raised"] == 1
    with athena.db.session() as s:
        s.get(Page, page).status = "exhausted"  # the ladder ran out: still the same page nobody took
    assert (await observability.tick(athena, at + timedelta(minutes=40)))["raised"] == 0
    other = add(athena, Page(org_id="test", ladder=["lead"], created_at=at))
    assert (await observability.tick(athena, at + timedelta(minutes=41)))["raised"] == 1
    with athena.db.session() as s:
        s.get(Page, other).status = "acked"
    assert (await observability.tick(athena, at + timedelta(minutes=42)))["cleared"] == 1
    assert len(notices(athena)) == 2 and page in notices(athena)[0] and "Priya" not in notices(athena)[0]


async def test_alerts_use_the_outbox_survive_a_restart_and_are_audited(tmp_path):
    athena = build(tmp_path, settings={"daily_cost_usd": 1})

    async def down(text: str, **_: Any) -> None:
        raise RuntimeError("channel down")

    athena.connectors.get("desk").notify = down
    spend(athena, 5)
    stats = await athena.tick(wait=True)
    assert stats["alerts"]["raised"] == 1
    with athena.db.session() as s:
        kept = [(n.kind, n.status) for n in s.scalars(select(Notice))]
        audits = [a.detail["alert"] for a in s.scalars(select(AuditEvent).where(AuditEvent.action == "alert.raised"))]
    assert kept == [("ops_alert", "pending")] and audits == ["cost_over_budget"]  # the outbox retries it; the alert isn't raised twice
    again = Athena(athena.config, client=FakeClient([]))
    assert (await observability.tick(again))["raised"] == 0


async def test_a_check_that_fails_keeps_its_alerts_and_the_others_still_run(tmp_path, monkeypatch):
    athena = build(tmp_path, settings={"daily_cost_usd": 1})
    spend(athena, 5)
    await observability.tick(athena)

    def broken(*_: Any) -> Any:
        raise RuntimeError("no such table")

    real = observability.ALERTS["cost_over_budget"]
    monkeypatch.setitem(observability.ALERTS, "cost_over_budget", broken)
    add(athena, Page(org_id="test", ladder=["lead"], created_at=now() - timedelta(hours=1)))
    with pytest.raises(RuntimeError):  # the runtime's step guard shows it on Health
        await observability.tick(athena)
    assert len(notices(athena)) == 2
    monkeypatch.setitem(observability.ALERTS, "cost_over_budget", real)
    assert (await observability.tick(athena))["raised"] == 0


async def test_a_products_alert_goes_to_its_alert_channel_and_the_rest_to_the_teams(tmp_path, monkeypatch):
    athena = build(tmp_path, features={"slack_bot": True}, settings={"daily_cost_usd": 1, "product_daily_cost_usd": {"flywp": 1, "klasio": 1}},
                   pager=PagerConfig(products={"flywp": PagerProduct(alert_channel="C_FLYWP")}),
                   connectors=[ConnectorConfig(type="slack", name="slack", bot_token="xoxb-fake", signing_secret="fake",
                                               channel="C_TEAM", alert_channel="C_ALERTS", shared_counts=True)])
    bot = athena.connectors.get("slack")
    posted: list[tuple[str, str, Any]] = []

    async def post(channel: str, text: str, *, thread: Any = None, **_: Any) -> None:
        posted.append((channel, text, thread))

    monkeypatch.setattr(bot, "post", post)
    spend(athena, 5, a_case(athena, "flywp"))
    spend(athena, 5, a_case(athena, "klasio"))
    await observability.tick(athena)
    assert [c for c, _, _ in posted] == ["C_ALERTS", "C_FLYWP", "C_ALERTS"] and all(t is None for _, _, t in posted)
    assert "FlyWP" in posted[1][1] and "Klasio" in posted[2][1]


async def test_one_failed_jev_call_in_a_quiet_hour_is_no_outage(tmp_path, monkeypatch):
    from athena.jev import noul

    monkeypatch.setenv("OPENROUTER_API_KEY", "fake-key")
    athena = build(tmp_path, features={"jev": True}, jev=JevConfig())
    athena.jev.transport = httpx.MockTransport(lambda r: httpx.Response(500))
    assert await athena.jev.ask({"q": noul("Is it?")}, {}) is None
    athena.jev.transport = httpx.MockTransport(lambda r: httpx.Response(200, json={"answers": {"q": {"type": "noul", "noul": 0.9}}}))
    assert (await observability.tick(athena, now() + timedelta(minutes=11)))["raised"] == 0  # asked again first: it answers
    assert notices(athena) == [] and athena.jev.status()["reachable"] is True
