"""Jev sorts, code routes (sprint task F, issue #100). Jev is faked with httpx.MockTransport; the 50 recorded cases in
fixtures/jev_triage_50.json are recorded answers, not live Jev output."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import select

from athena import jev as J
from athena.config import JevConfig
from athena.db import AuditEvent, Case, Message
from athena.jev_triage import questions, route
from athena.runtime import Athena

from conftest import FakeClient, make_config, message_event, response, text_block

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "jev_triage_50.json").read_text())
PRODUCTS = ["FlyWP", "FlyCommerce", "Klasio"]


def parsed(raw: dict[str, Any]) -> dict[str, J.Answer]:
    asked = questions(PRODUCTS)
    return {qid: J.parse_answer(asked[qid], raw[qid]) for qid in asked}


def test_replay_of_50_recorded_cases_routes_each_and_skips_the_brain_for_spam_and_no_reply():
    table = []
    for case in FIXTURE["cases"]:
        r = route(parsed(case["answers"]))
        got = f"{r.kind}:{r.mark}" if r.kind == "mark" else f"{r.kind}:{r.model}"
        table.append((case["id"], got, case["expect"], r.words()))
    wrong = [row for row in table if row[1] != row[2]]
    assert len(table) == 50 and not wrong, wrong
    brain_today = len(table)  # today every new message gets a Brain run
    brain_with_jev = sum(1 for _, got, _, _ in table if got.startswith("brain"))
    assert brain_with_jev == 32 and brain_today - brain_with_jev == 18  # 10 spam + 8 no-reply marked, no Brain run


def test_the_table_never_marks_on_an_unsettled_answer_or_a_possible_risk():
    base = FIXTURE["cases"][0]["answers"]  # spam at p > 0.85
    assert route(parsed(base)).kind == "mark"
    risky = {**base, "security_risk": {"type": "noul", "noul": 0.35}}
    assert route(parsed(risky)).kind == "brain"  # a spam-looking "your site is hacked" goes to the Brain
    unsettled = {**base, "spam": {"type": "noul", "noul": 0.6}}
    assert route(parsed(unsettled)).kind == "brain"
    assert route(None).kind == "fallback"
    howto = next(c for c in FIXTURE["cases"] if c["message"].startswith("How do I add a custom domain"))
    assert route(parsed(howto["answers"]), kb_hit={"id": "kn_1"}).kind == "kb"


def completion(answers: dict[str, Any]) -> dict[str, Any]:
    return {"choices": [{"message": {"role": "assistant", "content": json.dumps({"answers": answers})}}],
            "usage": {"prompt_tokens": 400, "cost": 0.00002}}


def build(tmp_path, monkeypatch, *, mode: str, answers: dict[str, Any] | None, script: list[Any] | None = None,
          key: bool = True) -> tuple[Athena, list[httpx.Request]]:
    if key:
        monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-fake")
    else:
        monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    cfg = make_config(tmp_path, features={"jev": True}, jev=JevConfig(), jev_triage=mode, products=PRODUCTS)
    brain = FakeClient(script or [])
    athena = Athena(cfg, client=brain)
    athena.fake_brain = brain
    athena.products.sync(PRODUCTS)
    seen: list[httpx.Request] = []

    def handler(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        return httpx.Response(200, json=completion(answers or {}))

    athena.jev.transport = httpx.MockTransport(handler)
    return athena, seen


def spam() -> dict[str, Any]:
    return next(c for c in FIXTURE["cases"] if c["expect"] == "mark:spam")["answers"]


def audits(athena, action: str) -> list[AuditEvent]:
    with athena.db.session() as s:
        return list(s.scalars(select(AuditEvent).where(AuditEvent.action == action)))


async def test_on_spam_is_marked_and_the_brain_never_runs(tmp_path, monkeypatch):
    athena, seen = build(tmp_path, monkeypatch, mode="on", answers=spam())
    case_id = (await athena.ingest(message_event(body="Boost your Google ranking with our backlinks!"))).case_id
    assert await athena.work_case(case_id) is None
    assert len(seen) == 1 and athena.fake_brain.requests == []  # one Jev call, no Brain call
    with athena.db.session() as s:
        case = s.get(Case, case_id)
        assert case.status != "closed" and "spam" in case.meta["marks"]  # marked, never closed
        assert case.meta["route"]["kind"] == "mark"
    [row] = audits(athena, "jev.triage")
    assert row.detail["route"]["kind"] == "mark" and row.detail["answers"]["spam"].startswith("yes")
    # Flagged again later (the stall watchdog, a sweep): the same message isn't asked about again, and the Brain still
    # doesn't run on a case Jev marked.
    with athena.db.session() as s:
        s.get(Case, case_id).needs_attention = True
    assert await athena.work_case(case_id) is None
    assert len(seen) == 1 and athena.fake_brain.requests == []


async def test_shadow_records_jev_next_to_the_brain_and_changes_nothing_visible(tmp_path, monkeypatch):
    athena, seen = build(tmp_path, monkeypatch, mode="shadow", answers=spam(), script=[response(text_block("Looked at it."))])
    case_id = (await athena.ingest(message_event(body="Boost your Google ranking with our backlinks!"))).case_id
    result = await athena.work_case(case_id)
    assert result is not None and len(athena.fake_brain.requests) == 1  # the Brain ran, as today
    with athena.db.session() as s:
        case = s.get(Case, case_id)
        assert "marks" not in (case.meta or {}) and "route" not in (case.meta or {}) and case.severity_set_by != "jev"
        notes = [m.body for m in s.scalars(select(Message).where(Message.case_id == case_id, Message.direction == "internal"))]
    assert not any("Sorted as" in n for n in notes)
    [triage] = audits(athena, "jev.triage")
    [shadow] = audits(athena, "jev.shadow")
    assert triage.detail["mode"] == "shadow" and shadow.detail["jev"]["mark"] == "spam"
    assert shadow.detail["brain"] == {"drafts": [], "marks": []} and shadow.detail["agrees"] is False


async def test_jev_unavailable_is_todays_path_recorded_as_fallback(tmp_path, monkeypatch):
    athena, seen = build(tmp_path, monkeypatch, mode="on", answers=spam(), key=False,
                         script=[response(text_block("Looked at it."))])
    case_id = (await athena.ingest(message_event(body="Boost your Google ranking with our backlinks!"))).case_id
    assert await athena.work_case(case_id) is not None and seen == []
    [row] = audits(athena, "jev.triage")
    assert row.detail["route"]["kind"] == "fallback"


async def test_on_a_real_problem_goes_to_the_brain_with_jevs_severity_and_product(tmp_path, monkeypatch):
    sev1 = next(c for c in FIXTURE["cases"] if c["message"].startswith("All my sites are down"))["answers"]
    athena, _ = build(tmp_path, monkeypatch, mode="on", answers=sev1, script=[response(text_block("On it."))])
    case_id = (await athena.ingest(message_event(body="All my sites are down after your server update"))).case_id
    assert await athena.work_case(case_id) is not None
    with athena.db.session() as s:
        case = s.get(Case, case_id)
        assert case.meta["route"] == {"kind": "brain", "model": "deep", "knowledge_id": None, "by": "jev"}
        assert (case.severity, case.severity_set_by) == ("sev1", "jev")
        assert case.product_id is not None


async def test_off_asks_nothing(tmp_path, monkeypatch):
    athena, seen = build(tmp_path, monkeypatch, mode="off", answers=spam(), script=[response(text_block("ok"))])
    case_id = (await athena.ingest(message_event(body="Boost your ranking"))).case_id
    await athena.work_case(case_id)
    assert seen == [] and audits(athena, "jev.triage") == []
