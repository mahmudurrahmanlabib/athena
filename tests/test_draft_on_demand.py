"""Plan 017: "Draft a reply" on a case runs as the person who pressed it: on the team's AI when there is one, else on
their own Claude Code or Codex. The background loop still never uses anyone's own AI.

The CLIs are faked (tests/fixtures/fake_personal_cli.py), as in test_personal_ai_r4.py: no network, no real sign-in.
"""

from __future__ import annotations

import json
import stat
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena import ai_connections as ai
from athena.db import AgentRun, AuditEvent, Case, Draft, Message
from athena.identity import CLI
from athena.runtime import Athena
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event, response, text_block, tool_block

FAKE = Path(__file__).parent / "fixtures" / "fake_personal_cli.py"
FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PASSWORD = "correct horse battery staple"
SAM_TOKEN = "sk-ant-oat01-" + "S" * 70 + "-sam-good"


@pytest.fixture
def clis(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "cli-log.jsonl"
    for name in ("claude", "codex"):
        script = bin_dir / name
        # The log's path is in the script: a person's run gets only a few of the server's variables (plan 016).
        script.write_text(f"#!/bin/sh\nFAKE_AI_FLAVOR={name} FAKE_AI_LOG='{log}' exec {sys.executable} {FAKE} \"$@\"\n")
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("ATHENA_CLAUDE_CLI", str(bin_dir / "claude"))
    monkeypatch.setenv("ATHENA_CODEX_CLI", str(bin_dir / "codex"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "server-anthropic-key")  # the server's own: a person's run never sees it
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)

    def calls(flavor: str | None = None) -> list[dict[str, Any]]:
        rows = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return [r for r in rows if flavor is None or r["flavor"] == flavor]

    return SimpleNamespace(calls=calls)


def build(tmp_path, *, team_ai: bool, script: list[Any] | None = None, team_scope: bool = False, **overrides: Any) -> Athena:
    """Sam (Engineer), Vic (Viewer) and Alex (Admin). Without `team_ai` the install is supervisor only, like production."""
    cfg = make_config(tmp_path, features={"accounts": True, "team_scope": team_scope}, **overrides)
    if not team_ai:
        cfg.model.provider = "none"
    a = Athena(cfg, client=FakeClient(script or []) if team_ai else None)
    a.accounts.hasher = FAST  # type: ignore[union-attr]
    for email, role, name in (("alex@example.com", "admin", "Alex Admin"), ("sam@example.com", "engineer", "Sam Rivera"),
                              ("vic@example.com", "viewer", "Vic Viewer")):
        user, temp = a.accounts.create(email=email, role=role, name=name, by=CLI)  # type: ignore[union-attr]
        a.accounts.change_password(user.id, temp, PASSWORD)  # type: ignore[union-attr]
    return a


def signed_in(athena: Athena, who: str) -> TestClient:
    client = TestClient(create_app(athena, run_loop=False))
    client.__enter__()
    r = client.post("/api/auth/login", json={"email": f"{who}@example.com", "password": PASSWORD})
    assert r.status_code == 200, r.text
    return client


def settle(athena: Athena, seconds: float = 20.0) -> None:
    """Wait for the runs a route started in the app's own loop to finish."""
    deadline = time.monotonic() + seconds
    while athena._tasks and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not athena._tasks


def notes(athena: Athena, case_id: str) -> list[str]:
    with athena.db.session() as s:
        return list(s.scalars(select(Message.body).where(Message.case_id == case_id, Message.direction == "internal")))


# ----- which AI the draft runs on --------------------------------------------------------------------------------------


async def test_with_no_team_ai_the_draft_runs_on_the_persons_own(tmp_path, clis):
    athena = build(tmp_path, team_ai=False)
    await ai.connect_claude(athena, "sam", SAM_TOKEN)
    case_id = (await athena.ingest(message_event())).case_id
    assert athena.queue_case(case_id, "sam") == {"queued": True, "with": "Your Claude Code"}
    await athena._tasks[f"case:{case_id}"]
    run = clis.calls("claude")[-1]
    assert run["env"] == {"CLAUDE_CODE_OAUTH_TOKEN": SAM_TOKEN, "CLAUDE_CONFIG_DIR": str(tmp_path / "ai" / "sam" / "claude")}
    with athena.db.session() as s:
        agent_run = s.scalars(select(AgentRun).where(AgentRun.case_id == case_id)).one()
        assert (agent_run.model, agent_run.origin) == ("personal:claude-code", "draft")  # Sam's plan pays, not the team's
        assert "Sam Rivera asked for a draft reply" in agent_run.task and "info_request" in agent_run.task
        assert s.get(Case, case_id).needs_attention is True  # no draft came of it, so it is still flagged
    assert notes(athena, case_id) == ["Hello from Claude Code, token ending sam-good"]  # the run's summary, as work_case keeps it
    with athena.db.session() as s:
        audit = s.scalars(select(AuditEvent).where(AuditEvent.action == "case.drafted")).one()
    assert audit.actor == "sam" and audit.detail == {"model": "personal:claude-code", "drafted": False}


async def test_without_any_ai_the_person_is_told_how_to_connect(tmp_path, clis):
    athena = build(tmp_path, team_ai=False)
    case_id = (await athena.ingest(message_event())).case_id
    with athena.db.session() as s:
        s.get(Case, case_id).needs_attention = False
    started = athena.queue_case(case_id, "sam")
    assert started["queued"] is False and started["connect"] == "/account/ai"
    assert "Connect your own Claude Code or Codex in Connect your AI, then press Draft a reply again." in started["reason"]
    assert "supervisor only" in started["reason"]  # why the team's AI can't
    with athena.db.session() as s:
        assert s.get(Case, case_id).needs_attention is True  # the loop works it once the team's AI can
    assert not athena._tasks
    assert await athena.draft_for(case_id, "sam") is None  # called directly: one line on the case, and nothing ran
    assert notes(athena, case_id)[-1].startswith("No draft: There's no model access right now")
    assert clis.calls() == []
    ai.set_allowed(athena.db, [], by="alex", org_id=athena.config.organization_id)  # an Admin turned personal AI off
    off = athena.queue_case(case_id, "sam")
    assert off["queued"] is False and "Ask an Admin" in off["reason"] and "connect" not in off


async def test_the_draft_run_sees_only_the_persons_products(tmp_path, clis):
    """Kim works Klasio only. Her draft run can't read a Dokan case, and drafts on her Klasio case for approval."""
    athena = build(tmp_path, team_ai=True, team_scope=True, products=["Klasio", "Dokan"])
    kim, _ = athena.accounts.create(email="kim@example.com", role="engineer", name="Kim Lee", by=CLI)  # type: ignore[union-attr]
    products = {p.slug: p.id for p in athena.products.all()}
    team = athena.access.create_team("Klasio squad", by="alex")
    athena.access.set_members(team.id, [kim.id], by="alex")
    athena.access.set_products(team.id, [products["klasio"]], by="alex")
    klasio = (await athena.ingest(message_event("Quiz broke", thread="t1", key="m1", product="Klasio"))).case_id
    dokan = (await athena.ingest(message_event("Vendor page 500", thread="t2", key="m2", product="Dokan"))).case_id
    client = athena.brain.provider._client
    client.script = [
        response(tool_block("get_case", {"case_id": dokan}, id="tu_1")),
        response(tool_block("draft_reply", {"case_id": klasio, "kind": "info_request",
                                            "body": "Which quiz shows the error, and what does it say?"}, id="tu_2")),
        response(text_block("No knowledge matched; asked the customer which quiz.")),
    ]
    result = await athena.draft_for(klasio, kim.id)
    assert result is not None and result.text.startswith("No knowledge matched")
    said = client.requests[1]["messages"][-1]["content"][0]
    assert said["is_error"] and f"unknown case {dokan}" in said["content"]  # another team's case is no way in
    with athena.db.session() as s:
        draft = s.scalars(select(Draft).where(Draft.case_id == klasio, Draft.kind != "ack")).one()  # the ack went at intake
        assert (draft.kind, draft.status, draft.created_by) == ("info_request", "pending", f"athena (for {kim.id})")
        assert s.get(Case, klasio).needs_attention is False  # a draft waits for a person now
        assert s.scalars(select(AgentRun.origin).where(AgentRun.case_id == klasio)).one() == "draft"
    assert clis.calls() == []  # the team's AI ran it: nobody's own plan


async def test_the_background_loop_still_cannot_use_a_personal_model(tmp_path, clis):
    athena = build(tmp_path, team_ai=False)
    await ai.connect_claude(athena, "sam", SAM_TOKEN)
    before = len(clis.calls())
    case_id = (await athena.ingest(message_event())).case_id
    assert await athena.work_case(case_id) is None  # no team AI: the loop's run doesn't start, on anyone's plan
    assert await athena._dispatch_work() == 0
    assert len(clis.calls()) == before
    with athena.db.session() as s:
        assert s.get(Case, case_id).needs_attention is True
        assert list(s.scalars(select(AgentRun))) == []


# ----- the routes ------------------------------------------------------------------------------------------------------


async def test_the_work_route_says_which_ai_it_used(tmp_path, clis):
    athena = build(tmp_path, team_ai=True, script=[response(text_block("Looked; nothing to draft yet."))])
    await ai.connect_claude(athena, "sam", SAM_TOKEN)
    first = (await athena.ingest(message_event("Site down", thread="t1", key="m1"))).case_id
    second = (await athena.ingest(message_event("Login fails", thread="t2", key="m2"))).case_id
    sam = signed_in(athena, "sam")
    alex = signed_in(athena, "alex")
    try:
        r = sam.post(f"/api/cases/{first}/work", json={})
        assert r.status_code == 202 and r.json() == {"queued": True, "with": "Team AI"}
        settle(athena)
        athena.brain.provider.mark_unavailable("no credentials")  # the team's AI goes away
        r = sam.post(f"/api/cases/{second}/work", json={})
        assert r.json() == {"queued": True, "with": "Your Claude Code"}
        settle(athena)
        assert clis.calls("claude")[-1]["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == SAM_TOKEN
        r = alex.post(f"/api/cases/{second}/work", json={})  # Alex connected nothing
        assert r.json()["queued"] is False and r.json()["connect"] == "/account/ai" and "Connect your own" in r.json()["reason"]
        page = sam.get(f"/cases/{first}").text
        assert "Draft a reply" in page
        token = page.split('name="token" value="', 1)[1].split('"', 1)[0]
        done = sam.post(f"/ui/cases/{first}/work", data={"token": token}, follow_redirects=False)
        assert done.status_code == 303 and "Drafting+on+Your+Claude+Code" in done.headers["location"]
        settle(athena)
        assert "Drafting on Your Claude Code" in sam.get(done.headers["location"]).text
        assert sam.post("/api/cases/case_nope/work", json={}).status_code == 404
    finally:
        sam.__exit__(None, None, None)
        alex.__exit__(None, None, None)
    with athena.db.session() as s:
        said = [(e.actor, e.detail.get("with"), e.detail["via"]) for e in
                s.scalars(select(AuditEvent).where(AuditEvent.action == "case.work_requested").order_by(AuditEvent.id))]
    assert said == [("sam", "Team AI", "api"), ("sam", "Your Claude Code", "api"), ("alex", None, "api"),
                    ("sam", "Your Claude Code", "web")]


async def test_a_viewer_cannot_start_a_draft(tmp_path, clis):
    athena = build(tmp_path, team_ai=True)
    case_id = (await athena.ingest(message_event())).case_id
    vic = signed_in(athena, "vic")
    try:
        r = vic.post(f"/api/cases/{case_id}/work", json={})
        assert r.status_code == 403 and r.json()["detail"] == "Viewers can look but not change anything"
        token = vic.get(f"/cases/{case_id}").text.split('name="token" value="', 1)[1].split('"', 1)[0]
        assert vic.post(f"/ui/cases/{case_id}/work", data={"token": token}, follow_redirects=False).status_code == 403
    finally:
        vic.__exit__(None, None, None)
    assert not athena._tasks
    with athena.db.session() as s:
        assert list(s.scalars(select(AgentRun))) == []
        assert list(s.scalars(select(AuditEvent).where(AuditEvent.action == "case.work_requested"))) == []
