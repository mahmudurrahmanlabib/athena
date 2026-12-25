"""Plan 026: in Background mode "Each owner's own AI" a waiting ticket is drafted on the own Claude Code or Codex of the
person who owns it, as them. Only their tickets, only with their sign-in, only while their switch is on, and never more
than their daily cap. Tickets nobody owns wait.

The CLIs are faked (tests/fixtures/fake_personal_cli.py), as in test_draft_on_demand.py: no network, no real sign-in.
The install has no team AI (supervisor only), like production.
"""

from __future__ import annotations

import asyncio
import json
import stat
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena import ai_connections as ai
from athena import notifications, owner_sla, rework
from athena.brain import BrainUnavailable, RunResult
from athena.db import AgentRun, AuditEvent, Case, Draft, Message, now
from athena.identity import CLI
from athena.profile import get_profile, update_profile
from athena.providers.base import NullListener, RunRequest
from athena.runtime import Athena
from athena.tooling import ToolContext
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event, response, text_block

FAKE = Path(__file__).parent / "fixtures" / "fake_personal_cli.py"
FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PASSWORD = "correct horse battery staple"
SAM_TOKEN = "sk-ant-oat01-" + "S" * 70 + "-sam-good"
KIM_TOKEN = "sk-ant-oat01-" + "K" * 70 + "-kim-good"
SAM_EXPIRED = "sk-ant-oat01-" + "S" * 70 + "-sam-expired"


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

    def runs() -> list[str]:
        """The tokens of the real runs (stream-json), not the connection tests."""
        return [r["env"].get("CLAUDE_CODE_OAUTH_TOKEN", "") for r in calls("claude") if "stream-json" in r["argv"]]

    return SimpleNamespace(calls=calls, runs=runs)


def build(tmp_path, *, team_ai: bool = False, mode: str | None = "owner_ai", team_scope: bool = False) -> Athena:
    """Sam and Kim (Engineers), Vic (Viewer) and Alex (Admin), on an install with no team AI unless `team_ai`."""
    cfg = make_config(tmp_path, features={"accounts": True, "background_work": True, "team_scope": team_scope})
    if not team_ai:
        cfg.model.provider = "none"
    a = Athena(cfg, client=FakeClient([]) if team_ai else None)
    a.accounts.hasher = FAST  # type: ignore[union-attr]
    for email, role, name in (("alex@example.com", "admin", "Alex Admin"), ("sam@example.com", "engineer", "Sam Rivera"),
                              ("kim@example.com", "engineer", "Kim Lee"), ("vic@example.com", "viewer", "Vic Viewer")):
        user, temp = a.accounts.create(email=email, role=role, name=name, by=CLI)  # type: ignore[union-attr]
        a.accounts.change_password(user.id, temp, PASSWORD)  # type: ignore[union-attr]
    if mode is not None:
        a.background.update({"mode": mode}, by="alex")  # type: ignore[union-attr]
    return a


async def ticket(athena: Athena, n: int, *, owner: str | None = None) -> str:
    case_id = (await athena.ingest(message_event(f"Question {n}", thread=f"t{n}", key=f"m{n}"))).case_id
    with athena.db.session() as s:
        case = s.get(Case, case_id)
        assert case.waiting_since is not None and case.needs_attention is True
        case.assignee = owner
    return case_id


async def finish(athena: Athena) -> None:
    if athena._tasks:
        await asyncio.gather(*list(athena._tasks.values()), return_exceptions=True)
    assert not athena._tasks


def notes(athena: Athena, case_id: str) -> list[str]:
    with athena.db.session() as s:
        return list(s.scalars(select(Message.body).where(Message.case_id == case_id, Message.direction == "internal")))


def flagged(athena: Athena, case_id: str) -> bool:
    with athena.db.session() as s:
        return bool(s.get(Case, case_id).needs_attention)


def signed_in(athena: Athena, who: str) -> TestClient:
    client = TestClient(create_app(athena, run_loop=False))
    client.__enter__()
    r = client.post("/api/auth/login", json={"email": f"{who}@example.com", "password": PASSWORD})
    assert r.status_code == 200, r.text
    return client


# ----- step 1: the mode ------------------------------------------------------------------------------------------------


async def test_owner_ai_is_a_mode_an_admin_can_choose(tmp_path, clis):
    athena = build(tmp_path, mode=None)
    alex, sam = signed_in(athena, "alex"), signed_in(athena, "sam")
    try:
        assert sam.put("/api/background", json={"mode": "owner_ai"}).status_code == 403  # an Engineer can't
        r = alex.put("/api/background", json={"mode": "owner_ai"})
        assert r.status_code == 200 and r.json()["settings"]["mode"] == "owner_ai"
        assert "owner_ai" in r.json()["modes"]
        page = alex.get("/settings/background").text
        assert "Each owner&#39;s own AI" in page or "Each owner's own AI" in page
        assert 'value="owner_ai" checked' in page
        assert "Nobody&#39;s plan is used for someone else&#39;s tickets." in page or "Nobody's plan is used" in page
        token = page.split('name="token" value="', 1)[1].split('"', 1)[0]
        done = alex.post("/settings/background", data={"token": token, "mode": "owner_ai"}, follow_redirects=False)
        assert done.status_code == 303 and "error" not in done.headers["location"]
    finally:
        alex.__exit__(None, None, None)
        sam.__exit__(None, None, None)
    assert await athena.background.hold([]) is None  # the loop runs; each ticket's owner decides
    assert athena.background.model_id() is None and athena._proactive_model() is None


# ----- step 2: whose ticket is this ------------------------------------------------------------------------------------


async def test_a_waiting_ticket_is_drafted_on_its_owners_ai(tmp_path, clis):
    athena = build(tmp_path)
    await ai.connect_claude(athena, "sam", SAM_TOKEN)
    case_id = await ticket(athena, 1, owner="sam")
    assert await athena._dispatch_work() == 1
    assert "person:sam" in athena._tasks
    await finish(athena)
    run = [r for r in clis.calls("claude") if "stream-json" in r["argv"]][-1]
    assert run["env"] == {"CLAUDE_CODE_OAUTH_TOKEN": SAM_TOKEN, "CLAUDE_CONFIG_DIR": str(tmp_path / "ai" / "sam" / "claude")}
    with athena.db.session() as s:
        agent_run = s.scalars(select(AgentRun).where(AgentRun.case_id == case_id)).one()
        assert (agent_run.model, agent_run.origin) == ("personal:claude-code", "draft")  # Sam's plan, Sam's scope
        assert "This ticket is waiting and Sam Rivera owns it. Write the draft they would send" in agent_run.task
        assert s.get(Case, case_id).needs_attention is False  # claimed; new activity raises it again
        audit = s.scalars(select(AuditEvent).where(AuditEvent.action == "case.drafted")).one()
    assert audit.actor == "athena" and audit.detail["owner"] == "sam" and audit.detail["background"] is True
    assert notes(athena, case_id)[-1] == "Hello from Claude Code, token ending sam-good"
    assert ai.background_runs_today(athena, "sam") == 1
    assert athena.db.kv_get("health", "brain_down") is None  # no team AI is needed in this mode, so nothing is "down"
    assert athena.db.kv_get("background", "waiting_on")["no_owner"] == 0


async def test_a_ticket_with_no_owner_waits(tmp_path, clis):
    athena = build(tmp_path)
    await ai.connect_claude(athena, "sam", SAM_TOKEN)
    await ai.connect_claude(athena, "kim", KIM_TOKEN)
    tested = len(clis.calls())
    case_id = await ticket(athena, 1)
    with athena.db.session() as s:
        s.get(Case, case_id).assignee = "someone-who-left"  # an owner Athena doesn't know is nobody's
    assert await athena._dispatch_work() == 0
    assert not athena._tasks and len(clis.calls()) == tested  # nobody's plan was picked for it
    assert flagged(athena, case_id)  # still queued, no notice
    assert athena.db.kv_get("background", "waiting_on") == {"no_owner": 1, "owner_cant_see": {}, "no_draft_this_wait": 0,
                                                            "draft_waits": 0, "owner_has_no_ai": {}, "owner_switched_off": {},
                                                            "owner_paused": {}, "over_cap": {}}
    with athena.db.session() as s:
        assert list(s.scalars(select(AgentRun))) == []


async def test_a_suggested_owner_counts_as_the_owner(tmp_path, clis):
    athena = build(tmp_path)
    await ai.connect_claude(athena, "kim", KIM_TOKEN)
    await ai.connect_claude(athena, "sam", SAM_TOKEN)
    suggested = await ticket(athena, 1)
    stale = await ticket(athena, 2)
    with athena.db.session() as s:
        wait = owner_sla._wait(s.get(Case, suggested))
    athena.db.kv_set("suggested_owner", suggested, {"user": "kim", "wait": wait, "at": now().isoformat()})
    athena.db.kv_set("suggested_owner", stale, {"user": "sam", "wait": "an earlier wait", "at": now().isoformat()})
    assert await athena._dispatch_work() == 1
    await finish(athena)
    assert clis.runs() == [KIM_TOKEN]
    assert notes(athena, suggested)[-1].endswith("kim-good")
    assert flagged(athena, stale)  # a suggestion for an earlier wait doesn't stand: it waits
    assert athena.db.kv_get("background", "waiting_on")["no_owner"] == 1


async def test_one_background_run_per_person_at_a_time(tmp_path, clis):
    athena = build(tmp_path)
    await ai.connect_claude(athena, "sam", SAM_TOKEN)
    first = await ticket(athena, 1, owner="sam")
    second = await ticket(athena, 2, owner="sam")
    assert await athena._dispatch_work() == 1
    assert await athena._dispatch_work() == 0  # Sam's first run hasn't finished: his second ticket waits its turn
    await finish(athena)
    assert sum(not flagged(athena, c) for c in (first, second)) == 1
    assert await athena._dispatch_work() == 1
    await finish(athena)
    assert clis.runs() == [SAM_TOKEN, SAM_TOKEN]
    assert not flagged(athena, first) and not flagged(athena, second)


async def test_other_modes_behave_as_before(tmp_path, clis):
    athena = build(tmp_path, mode="default")
    await ai.connect_claude(athena, "sam", SAM_TOKEN)
    tested = len(clis.calls())
    case_id = await ticket(athena, 1, owner="sam")
    assert await athena._dispatch_work() == 0  # no team AI: nothing runs, on anyone's plan
    assert athena.db.kv_get("health", "brain_down") is not None
    athena.background.update({"mode": "wait_for_engineer"}, by="alex")
    assert await athena._dispatch_work() == 0 and athena.background.waiting() == [case_id]
    athena.background.update({"mode": "supervisor_only"}, by="alex")
    assert await athena._dispatch_work() == 0
    assert len(clis.calls()) == tested and flagged(athena, case_id)
    assert athena.db.kv_get("background", "waiting_on") is None

    team = build(tmp_path / "team", team_ai=True, mode="default")  # with a team AI the loop runs on it, as before
    team.brain.provider._client.script = [response(text_block("Triaged."))]
    await ai.connect_claude(team, "sam", SAM_TOKEN)
    team_case = await ticket(team, 1, owner="sam")
    assert await team._dispatch_work() == 1
    await finish(team)
    with team.db.session() as s:
        run = s.scalars(select(AgentRun).where(AgentRun.case_id == team_case)).one()
    assert (run.origin, run.model.startswith("personal:")) == ("proactive", False)
    assert clis.runs() == []


# ----- step 3: each person's switch and cap ----------------------------------------------------------------------------


async def test_switching_it_off_stops_background_runs_for_that_person(tmp_path, clis):
    athena = build(tmp_path)
    await ai.connect_claude(athena, "sam", SAM_TOKEN)
    await ai.connect_claude(athena, "kim", KIM_TOKEN)
    update_profile(athena.db, "sam", by="sam", background_ai=False)
    sams = await ticket(athena, 1, owner="sam")
    kims = await ticket(athena, 2, owner="kim")
    assert await athena._dispatch_work() == 1
    await finish(athena)
    assert clis.runs() == [KIM_TOKEN]
    assert flagged(athena, sams) and not flagged(athena, kims)
    assert athena.db.kv_get("background", "waiting_on")["owner_switched_off"] == {"sam": 1}
    assert not ai.background_ok(athena, "sam") and ai.background_block(athena, "sam") == "owner_switched_off"


async def test_the_daily_cap_is_respected(tmp_path, clis):
    athena = build(tmp_path)
    await ai.connect_claude(athena, "sam", SAM_TOKEN)
    assert get_profile(athena.db, "sam").background_daily_cap == 30 and get_profile(athena.db, "sam").background_ai is True
    update_profile(athena.db, "sam", by="sam", background_daily_cap=1)
    first = await ticket(athena, 1, owner="sam")
    second = await ticket(athena, 2, owner="sam")
    assert await athena._dispatch_work() == 1
    await finish(athena)
    assert await athena._dispatch_work() == 0  # today's one is used
    assert athena.db.kv_get("background", "waiting_on")["over_cap"] == {"sam": 1}
    assert clis.runs() == [SAM_TOKEN] and flagged(athena, first) != flagged(athena, second)
    day = ai.local_day(athena, "sam")
    assert athena.db.kv_get("background_runs", f"sam:{day}") == 1
    athena.db.kv_set("background_runs", f"sam:{day}", 0)  # the next day (in Sam's time zone) starts at zero
    assert ai.background_ok(athena, "sam")
    with pytest.raises(ValueError, match="between 0 and 200"):
        update_profile(athena.db, "sam", by="sam", background_daily_cap=201)


async def test_a_person_changes_only_their_own_switch(tmp_path, clis):
    athena = build(tmp_path)
    await ai.connect_claude(athena, "sam", SAM_TOKEN)
    sam = signed_in(athena, "sam")
    try:
        page = sam.get("/account/ai").text
        assert "Draft my waiting tickets on my AI" in page and "Today: 0 background drafts on your Claude Code (limit 30)" in page
        token = page.split('name="token" value="', 1)[1].split('"', 1)[0]
        r = sam.post("/account/ai/background", data={"token": token, "background_daily_cap": "5", "user_id": "kim"},
                     follow_redirects=False)  # the switch left off; a user id in the form is not read
        assert r.status_code == 303 and r.headers["location"].endswith("?done=background#ai-background")
        bad = sam.post("/account/ai/background", data={"token": token, "background_ai": "on", "background_daily_cap": "500"},
                       follow_redirects=False)
        assert "error=" in bad.headers["location"]
        assert sam.post("/account/ai/background", data={"token": "wrong", "background_ai": "on"}).status_code in (400, 403)
        r = sam.post("/api/me/ai/background", json={"on": True, "cap": 7, "user": "kim"})
        assert r.status_code == 200 and r.json()["background"]["on"] is True and r.json()["background"]["cap"] == 7
        assert sam.post("/api/me/ai/background", json={"on": "no"}).status_code == 422
        r = sam.post("/api/me/ai/background", json={"on": False})
        assert r.json()["background"] == {"on": False, "cap": 7, "today": 0, "ai": "Claude Code", "mode_on": True, "paused": None}
    finally:
        sam.__exit__(None, None, None)
    assert (get_profile(athena.db, "sam").background_ai, get_profile(athena.db, "sam").background_daily_cap) == (False, 7)
    kim = get_profile(athena.db, "kim")
    assert (kim.background_ai, kim.background_daily_cap) == (True, 30)  # untouched
    with athena.db.session() as s:
        changed = [e.detail["user_id"] for e in s.scalars(select(AuditEvent).where(AuditEvent.action == "profile.updated"))]
    assert set(changed) == {"sam"}


# ----- step 4: a broken sign-in pauses that person, quietly ------------------------------------------------------------


async def test_an_expired_sign_in_pauses_only_that_person(tmp_path, clis, monkeypatch):
    athena = build(tmp_path)
    await ai.connect_claude(athena, "sam", SAM_EXPIRED)  # Claude refuses it (401), as an expired token
    await ai.connect_claude(athena, "kim", KIM_TOKEN)
    told: list[tuple[str, str]] = []
    team: list[str] = []

    async def private(_athena: Any, user_id: str, text: str, rows: Any = None) -> bool:
        told.append((user_id, text))
        return False  # no chat DM: the bell shows it

    async def notify_team(text: str, **_: Any) -> None:
        team.append(text)

    monkeypatch.setattr(owner_sla, "send_private", private)
    monkeypatch.setattr(athena.dispatcher, "notify_team", notify_team)
    sams = await ticket(athena, 1, owner="sam")
    kims = await ticket(athena, 2, owner="kim")
    assert await athena._dispatch_work() == 2
    await finish(athena)
    assert flagged(athena, sams) and not flagged(athena, kims)  # Sam's ticket is back on the queue; Kim's was drafted
    paused = ai.background_paused(athena, "sam")
    assert paused is not None and "Claude refused this token" in paused["why"] and paused["provider"] == "claude-code"
    assert ai.background_paused(athena, "kim") is None
    assert ai.get(athena.db, "sam", "claude-code").status == "problem"  # his card says so
    assert len(told) == 1 and told[0][0] == "sam"
    assert told[0][1].startswith("Athena couldn't use your Claude Code for your waiting tickets: Claude refused this token")
    assert told[0][1].endswith("Reconnect it in Connect your AI.")
    assert team == []  # no team-channel notice
    assert not athena.db.kv_get("run_failures", f"case:{sams}", 0)  # the case's failure counter is untouched
    assert SAM_EXPIRED not in json.dumps(paused) and SAM_EXPIRED not in told[0][1]
    sam = athena.identity.get("sam")
    bell = [i for i in notifications.for_principal(athena, sam) if i["kind"] == "own_ai"]
    assert len(bell) == 1 and bell[0]["unread"] and bell[0]["href"] == "/account/ai"
    assert not [i for i in notifications.for_principal(athena, athena.identity.get("kim")) if i["kind"] == "own_ai"]

    before = len(clis.runs())
    assert await athena._dispatch_work() == 0  # paused: Sam's plan isn't tried again every minute
    assert len(clis.runs()) == before
    assert athena.db.kv_get("background", "waiting_on")["owner_paused"] == {"sam": 1}
    await athena._background_failed(sams, "sam", "claude-code", "Still refused.")
    assert len(told) == 1  # told once a day


async def test_reconnecting_resumes(tmp_path, clis, monkeypatch):
    athena = build(tmp_path)

    async def private(*_: Any, **__: Any) -> bool:
        return False

    monkeypatch.setattr(owner_sla, "send_private", private)
    await ai.connect_claude(athena, "sam", SAM_EXPIRED)
    case_id = await ticket(athena, 1, owner="sam")
    assert await athena._dispatch_work() == 1
    await finish(athena)
    assert ai.background_paused(athena, "sam") is not None and not ai.background_ok(athena, "sam")
    await ai.test(athena, "sam", "claude-code")  # a test that still fails keeps it paused
    assert ai.background_paused(athena, "sam") is not None
    await ai.connect_claude(athena, "sam", SAM_TOKEN)  # a new token that works: the test inside clears the pause
    assert ai.background_paused(athena, "sam") is None and ai.background_ok(athena, "sam")
    with athena.db.session() as s:
        assert [e.actor for e in s.scalars(select(AuditEvent).where(AuditEvent.action == "ai.background_resumed"))] == ["sam"]
    assert await athena._dispatch_work() == 1
    await finish(athena)
    assert clis.runs()[-1] == SAM_TOKEN and not flagged(athena, case_id)


# ----- step 5: who asked -----------------------------------------------------------------------------------------------


async def test_a_background_draft_is_not_marked_as_requested(tmp_path, clis):
    athena = build(tmp_path)
    case_id = await ticket(athena, 1, owner="sam")
    body = {"case_id": case_id, "body": "Thanks, Priya. Could you tell us which page shows the error?"}
    background = ToolContext(origin="draft", actor="athena (for sam)", operator="sam", case_id=case_id, extra={"background": True})
    asked = ToolContext(origin="draft", actor="athena (for sam)", operator="sam", case_id=case_id)
    assert not (await athena.toolbox.call("draft_reply", body, background)).is_error
    assert not (await athena.toolbox.call("draft_reply", {**body, "body": "Second try."}, asked)).is_error
    with athena.db.session() as s:
        drafts = list(s.scalars(select(Draft).where(Draft.case_id == case_id, Draft.kind == "reply").order_by(Draft.created_at)))
    metas = {d.body: (d.meta or {}) for d in drafts}
    assert "requested_by" not in metas[body["body"]]  # nobody asked for it: auto-send may treat it as Athena's own
    assert metas["Second try."]["requested_by"] == "sam"  # a draft Sam pressed for stays his


# ----- the guarantees --------------------------------------------------------------------------------------------------


async def test_a_personal_model_never_runs_without_its_persons_sign_in(tmp_path, clis):
    athena = build(tmp_path)
    await ai.connect_claude(athena, "sam", SAM_TOKEN)
    for ctx in (ToolContext(origin="proactive", operator="sam"),
                ToolContext(origin="draft", operator="sam", extra={"background": True})):
        with pytest.raises(BrainUnavailable, match="only with that person's own sign-in"):
            await athena.brain.run("x", ctx=ctx, model_id="personal:claude-code")
    provider = athena.brain.provider_for("personal:claude-code")
    with pytest.raises(BrainUnavailable, match="only with that person's own sign-in"):
        await provider.run(RunRequest(task="x", ctx=ToolContext(origin="draft", operator="sam", extra={"background": True}),
                                      history=[], listener=NullListener(), permission=None, cancel=None, extra_tools=None),
                           RunResult(text="", stop_reason=""))
    assert clis.runs() == []
    with athena.db.session() as s:
        assert "personal:claude-code" not in set(s.scalars(select(AgentRun.model)))


async def test_nobodys_plan_runs_someone_elses_ticket(tmp_path, clis):
    """Sam's and Kim's tickets each run on their owner's own token; Alex's ticket (no AI connected) waits, even though
    Sam's and Kim's AI are idle, and so does one assigned to Vic, a Viewer, who works no cases."""
    athena = build(tmp_path)
    await ai.connect_claude(athena, "sam", SAM_TOKEN)
    await ai.connect_claude(athena, "kim", KIM_TOKEN)
    sams = await ticket(athena, 1, owner="sam")
    kims = await ticket(athena, 2, owner="kim")
    alexs = await ticket(athena, 3, owner="alex")
    vics = await ticket(athena, 4, owner="vic")
    await ai.connect_claude(athena, "vic", "sk-ant-oat01-" + "V" * 70 + "-vic-good")
    assert await athena._dispatch_work() == 2
    await finish(athena)
    assert sorted(clis.runs()) == sorted([SAM_TOKEN, KIM_TOKEN])
    assert notes(athena, sams)[-1].endswith("sam-good") and notes(athena, kims)[-1].endswith("kim-good")
    assert flagged(athena, alexs) and notes(athena, alexs) == []
    assert flagged(athena, vics) and notes(athena, vics) == []
    waiting_on = athena.db.kv_get("background", "waiting_on")
    assert waiting_on["owner_has_no_ai"] == {"alex": 1} and waiting_on["no_owner"] == 1  # Vic's: nobody who works cases
    with athena.db.session() as s:
        runs = {r.case_id: r.task for r in s.scalars(select(AgentRun))}
    assert set(runs) == {sams, kims}
    assert "Sam Rivera owns it" in runs[sams] and "Kim Lee owns it" in runs[kims]
    assert await athena._dispatch_work() == 0  # and again: Alex's ticket still waits for Alex
    assert len(clis.runs()) == 2


# ----- tickets nobody owns, owners who can't see them, runs that end without a draft ------------------------------------


def inbox_owned_by(athena: Athena, **settings: Any) -> None:
    """Set who owns the "desk" inbox (connector settings `inbox_owner` / `mailbox_owners`)."""
    athena.connectors.get("desk").settings.update(settings)


async def test_a_ticket_nobody_owns_is_drafted_for_the_owner_of_its_inbox(tmp_path, clis):
    athena = build(tmp_path)
    await ai.connect_claude(athena, "kim", KIM_TOKEN)
    inbox_owned_by(athena, inbox_owner="kim")
    case_id = await ticket(athena, 1)
    assert await athena._dispatch_work() == 1
    await finish(athena)
    assert clis.runs() == [KIM_TOKEN]
    with athena.db.session() as s:
        case = s.get(Case, case_id)
        assert case.assignee is None  # drafted for Kim, assigned to nobody
        audit = s.scalars(select(AuditEvent).where(AuditEvent.action == "case.drafted")).one()
    assert audit.detail["owner"] == "kim" and ai.background_runs_today(athena, "kim") == 1
    assert athena.db.kv_get("background", "waiting_on")["no_owner"] == 0


# the web form saves text keys, athena.yaml numbers; merged, both are there and the later (the web's) wins
@pytest.mark.parametrize("owners", [{"15": "sam@example.com"}, {15: "sam@example.com"}, {15: "kim", "15": "sam@example.com"}])
async def test_a_mailbox_owner_wins_over_the_inbox_owner_and_an_email_names_them(tmp_path, clis, owners):
    athena = build(tmp_path)
    await ai.connect_claude(athena, "sam", SAM_TOKEN)
    await ai.connect_claude(athena, "kim", KIM_TOKEN)
    inbox_owned_by(athena, inbox_owner="kim", mailbox_owners=owners)
    case_id = await ticket(athena, 1)
    with athena.db.session() as s:
        s.get(Case, case_id).mailbox_id = "15"
    assert await athena._dispatch_work() == 1
    await finish(athena)
    assert clis.runs() == [SAM_TOKEN]


async def test_the_inbox_owners_daily_cap_holds_and_is_counted(tmp_path, clis):
    athena = build(tmp_path)
    await ai.connect_claude(athena, "kim", KIM_TOKEN)
    update_profile(athena.db, "kim", by="kim", background_daily_cap=0)
    inbox_owned_by(athena, inbox_owner="kim")
    case_id = await ticket(athena, 1)
    assert await athena._dispatch_work() == 0
    assert clis.runs() == [] and flagged(athena, case_id)
    assert athena.db.kv_get("background", "waiting_on")["over_cap"] == {"kim": 1}


def scoped(tmp_path) -> Athena:
    """build(), with per-team access on: Sam works only another inbox, so he can't see tickets from "desk"."""
    from athena.access import set_user_inboxes

    athena = build(tmp_path, team_scope=True)
    set_user_inboxes(athena.db, "sam", ["elsewhere"], by="test")
    return athena


async def test_an_owner_who_cant_see_the_ticket_is_passed_over(tmp_path, clis):
    athena = scoped(tmp_path)
    await ai.connect_claude(athena, "sam", SAM_TOKEN)
    await ai.connect_claude(athena, "kim", KIM_TOKEN)
    case_id = await ticket(athena, 1, owner="sam")
    assert await athena._dispatch_work() == 0  # Sam's scope hides it: no run that could only say "unknown case"
    assert clis.runs() == [] and flagged(athena, case_id)
    assert athena.db.kv_get("background", "waiting_on")["owner_cant_see"] == {"sam": 1}
    inbox_owned_by(athena, inbox_owner="kim")
    assert await athena._dispatch_work() == 1  # the inbox's owner drafts it instead; Sam stays its assignee
    await finish(athena)
    assert clis.runs() == [KIM_TOKEN]
    with athena.db.session() as s:
        assert s.get(Case, case_id).assignee == "sam"


async def test_a_run_that_ends_without_a_draft_waits_for_the_customers_next_message(tmp_path, clis):
    athena = build(tmp_path)
    await ai.connect_claude(athena, "sam", SAM_TOKEN)
    case_id = await ticket(athena, 1, owner="sam")
    assert await athena._dispatch_work() == 1
    await finish(athena)  # the fake CLI answers in words and drafts nothing
    with athena.db.session() as s:
        s.get(Case, case_id).needs_attention = True  # the at-risk flag or the stall watchdog raises it again
    assert await athena._dispatch_work() == 0
    assert clis.runs() == [SAM_TOKEN] and not flagged(athena, case_id)
    assert athena.db.kv_get("background", "waiting_on")["no_draft_this_wait"] == 1
    await athena.ingest(message_event("Any news?", thread="t1", key="m1-again"))  # the customer writes again
    assert flagged(athena, case_id)
    assert await athena._dispatch_work() == 1
    await finish(athena)
    assert clis.runs() == [SAM_TOKEN, SAM_TOKEN]


async def test_a_run_whose_tools_cant_see_the_case_is_a_failed_run(tmp_path, clis, monkeypatch):
    athena = scoped(tmp_path)
    await ai.connect_claude(athena, "sam", SAM_TOKEN)
    case_id = await ticket(athena, 1, owner="sam")

    async def run(task: str, *, ctx: ToolContext, **_: Any) -> RunResult:
        out = await athena.toolbox.call("get_case", {"case_id": case_id}, ctx)
        assert out.is_error and "unknown case" in str(out.content)
        return RunResult(text="I couldn't open the case.", stop_reason="end_turn")

    monkeypatch.setattr(athena.brain, "run", run)
    await athena.draft_for(case_id, "sam", background=True)
    with athena.db.session() as s:
        actions = [a.action for a in s.scalars(select(AuditEvent).where(AuditEvent.case_id == case_id))]
    assert "case.background_draft_failed" in actions and "case.drafted" not in actions
    with athena.db.session() as s:
        s.get(Case, case_id).needs_attention = True
    inbox_owned_by(athena, inbox_owner="kim")
    assert await athena._dispatch_work() == 0  # not run again in this wait, on anyone's plan
    assert athena.db.kv_get("background", "waiting_on")["no_draft_this_wait"] == 1


# ----- a draft that waits is not written again; a reviewer's change is --------------------------------------------------


def a_waiting_draft(athena: Athena, case_id: str, body: str = "Try clearing the cache.") -> Draft:
    """A reply that waits for approval, with the ticket off the queue, as the run that wrote it leaves it."""
    draft = athena.dispatcher.create_draft(kind="reply", body=body, case_id=case_id)
    with athena.db.session() as s:
        s.get(Case, case_id).needs_attention = False
    return draft


def flag_again(athena: Athena, case_id: str) -> None:
    """What the long-wait flag and other sweeps do to a ticket: back on the queue, with nothing new on it."""
    with athena.db.session() as s:
        s.get(Case, case_id).needs_attention = True


async def test_a_waiting_draft_is_not_written_again_when_the_ticket_is_flagged(tmp_path, clis):
    athena = build(tmp_path)
    await ai.connect_claude(athena, "sam", SAM_TOKEN)
    case_id = await ticket(athena, 1, owner="sam")
    draft = a_waiting_draft(athena, case_id)
    flag_again(athena, case_id)
    assert await athena._dispatch_work() == 0
    assert clis.runs() == [] and not flagged(athena, case_id)  # nothing ran on Sam's plan, and it is off the queue
    assert athena.db.kv_get("background", "waiting_on")["draft_waits"] == 1
    assert athena.dispatcher.get(draft.id).status == "pending" and ai.background_runs_today(athena, "sam") == 0
    flag_again(athena, case_id)
    assert await athena._dispatch_work() == 0 and clis.runs() == []  # and again, however often it is raised


async def test_a_new_customer_message_still_gets_a_new_draft(tmp_path, clis):
    athena = build(tmp_path)
    await ai.connect_claude(athena, "sam", SAM_TOKEN)
    case_id = await ticket(athena, 1, owner="sam")
    old = a_waiting_draft(athena, case_id)
    flag_again(athena, case_id)
    assert await athena._dispatch_work() == 0  # nothing new: the draft waits for Sam
    await athena.ingest(message_event("It still fails after that.", thread="t1", key="m1-again"))
    assert athena.dispatcher.get(old.id).status == "superseded" and flagged(athena, case_id)  # intake set the old draft aside
    assert await athena._dispatch_work() == 1
    await finish(athena)
    assert clis.runs() == [SAM_TOKEN] and athena.db.kv_get("background", "waiting_on")["draft_waits"] == 0


async def test_a_ticket_with_a_pending_rework_is_drafted_although_nothing_else_waits(tmp_path, clis):
    athena = build(tmp_path)
    await ai.connect_claude(athena, "sam", SAM_TOKEN)
    case_id = await ticket(athena, 1, owner="sam")
    draft = a_waiting_draft(athena, case_id, "We are very sorry. This will be fixed on Friday.")
    await athena.dispatcher.reject(draft.id, "sam", note="Shorter, and no day.")
    assert flagged(athena, case_id)  # the reject put it back on the queue
    assert await athena._dispatch_work() == 1
    await finish(athena)
    assert clis.runs() == [SAM_TOKEN]
    with athena.db.session() as s:
        task = s.scalars(select(AgentRun).where(AgentRun.case_id == case_id)).one().task
    assert "Sam Rivera read draft r1 (reply) and asked for a change." in task
    assert "<reviewer_instruction>\nShorter, and no day.\n</reviewer_instruction>" in task and "This will be fixed on Friday." in task
    assert "Write the draft they would send" not in task
    assert rework.pending(athena, case_id) is not None  # the fake CLI wrote no draft: the instruction waits for the next try


async def test_a_reviewers_change_is_drafted_even_while_another_draft_waits(tmp_path, clis):
    athena = build(tmp_path)
    await ai.connect_claude(athena, "sam", SAM_TOKEN)
    case_id = await ticket(athena, 1, owner="sam")
    reply = a_waiting_draft(athena, case_id)
    question = athena.dispatcher.create_draft(kind="info_request", body="Which plugin version is it?", case_id=case_id)
    await athena.dispatcher.reject(reply.id, "sam", note="Say which cache.")
    assert athena.dispatcher.get(question.id).status == "pending"  # a draft still waits, and nothing is new from the customer
    assert await athena._dispatch_work() == 1  # but a reviewer asked for a change
    await finish(athena)
    assert clis.runs() == [SAM_TOKEN] and athena.db.kv_get("background", "waiting_on")["draft_waits"] == 0


async def test_a_flag_on_a_ticket_whose_draft_waits_still_gets_the_draft_it_asks_for(tmp_path, clis):
    athena = build(tmp_path)
    await ai.connect_claude(athena, "sam", SAM_TOKEN)
    case_id = await ticket(athena, 1, owner="sam")
    old = a_waiting_draft(athena, case_id, "Sorry about that! Try clearing the cache.")
    await athena.riskflags.raise_flag(case_id, "legal", reason="They say their lawyer will write to us.",
                                      evidence=["my lawyer will hear about this"], source="person", actor="alex")
    assert flagged(athena, case_id) and notes(athena, case_id)[-1].endswith(" to approve.")  # the flag's note promises a draft
    assert await athena._dispatch_work() == 1  # and one is written: the flag is news the waiting draft never read
    await finish(athena)
    assert clis.runs() == [SAM_TOKEN] and athena.db.kv_get("background", "waiting_on")["draft_waits"] == 0
    assert athena.dispatcher.get(old.id).status == "pending"  # the fake CLI wrote nothing in its place


async def test_the_result_of_an_approved_action_is_news_for_a_ticket_whose_draft_waits(tmp_path, clis):
    athena = build(tmp_path)
    await ai.connect_claude(athena, "sam", SAM_TOKEN)
    case_id = await ticket(athena, 1, owner="sam")
    a_waiting_draft(athena, case_id)
    action = athena.dispatcher.create_draft(kind="action", body="Run `add_note`", case_id=case_id, required_level=4,
                                            action={"tool": "add_note", "input": {"case_id": case_id, "note": "Cache cleared."}})
    assert await athena._dispatch_work() == 0  # proposing it raised nothing
    done = await athena.dispatcher.approve(action.id, "alex", revision=action.revision, content_hash=action.content_hash)
    assert done.status == "sent" and flagged(athena, case_id)  # it ran, and its result is on the ticket
    assert await athena._dispatch_work() == 1
    await finish(athena)
    assert clis.runs() == [SAM_TOKEN]


@pytest.mark.parametrize("kind, body, extra", [
    ("ack", "Thanks, Sam has your message.", {"required_level": 3}),
    ("action", "Run `restart_site`", {"required_level": 4, "action": {"tool": "restart_site", "input": {}}})])
async def test_rejecting_something_that_is_not_the_answer_does_not_rewrite_the_answer_that_waits(tmp_path, clis, kind, body, extra):
    athena = build(tmp_path)
    await ai.connect_claude(athena, "sam", SAM_TOKEN)
    case_id = await ticket(athena, 1, owner="sam")
    reply = a_waiting_draft(athena, case_id)
    late = athena.dispatcher.create_draft(kind=kind, body=body, case_id=case_id, **extra)  # made after the answer
    await athena.dispatcher.reject(late.id, "alex", note="Rejected from Telegram")  # the real answer already waits for Sam
    assert flagged(athena, case_id) and rework.pending(athena, case_id) is None  # no run is asked to rework "the reply"
    assert await athena._dispatch_work() == 0 and clis.runs() == []
    assert athena.db.kv_get("background", "waiting_on")["draft_waits"] == 1 and not flagged(athena, case_id)
    assert athena.dispatcher.get(reply.id).status == "pending"


def last_task(athena: Athena, case_id: str) -> str:
    with athena.db.session() as s:
        return s.scalars(select(AgentRun).where(AgentRun.case_id == case_id).order_by(AgentRun.started_at.desc())).first().task


def told_no_draft(athena: Athena) -> list[str]:
    return [text for text, _ in athena.connectors.get("desk").notices if text.startswith("No new draft")]  # type: ignore[union-attr]


async def test_a_reviewers_change_gets_its_run_on_a_ticket_whose_earlier_run_wrote_nothing(tmp_path, clis):
    athena = build(tmp_path)
    await ai.connect_claude(athena, "sam", SAM_TOKEN)
    case_id = await ticket(athena, 1, owner="sam")
    assert await athena._dispatch_work() == 1  # the fake CLI answers in words and drafts nothing
    await finish(athena)
    flag_again(athena, case_id)
    assert await athena._dispatch_work() == 0 and athena.db.kv_get("background", "waiting_on")["no_draft_this_wait"] == 1
    asked = athena.dispatcher.create_draft(kind="reply", body="Try clearing the cache.", case_id=case_id)  # Sam asked for it in a chat
    await athena.dispatcher.reject(asked.id, "sam", note="Say which cache.")
    assert await athena._dispatch_work() == 1  # no run has been given Sam's words yet: they get one
    await finish(athena)
    assert "<reviewer_instruction>\nSay which cache.\n</reviewer_instruction>" in last_task(athena, case_id)
    assert clis.runs() == [SAM_TOKEN, SAM_TOKEN]
    flag_again(athena, case_id)  # that run wrote nothing either: one try for each instruction, then the ticket waits
    assert await athena._dispatch_work() == 0 and athena.db.kv_get("background", "waiting_on")["no_draft_this_wait"] == 1
    assert clis.runs() == [SAM_TOKEN, SAM_TOKEN] and not flagged(athena, case_id)


async def test_a_reject_that_leads_to_no_new_draft_is_not_left_unsaid(tmp_path, clis):
    athena = build(tmp_path)
    await ai.connect_claude(athena, "sam", SAM_TOKEN)
    case_id = await ticket(athena, 1, owner="sam")
    draft = a_waiting_draft(athena, case_id)
    await athena.dispatcher.reject(draft.id, "sam", note="Rejected from Telegram")  # the button's own words: no reason given
    assert await athena._dispatch_work() == 1
    await finish(athena)
    assert "Sam Rivera rejected draft r1 (reply) without giving a reason." in last_task(athena, case_id)
    said = (f'No new draft on {case_id} "Help" after Sam Rivera\'s reject. Athena\'s run ended without writing one. '
            "It said: Hello from Claude Code, token ending sam-good")
    assert told_no_draft(athena) == [said]  # Sam is not left waiting for a rewrite that isn't coming
    flag_again(athena, case_id)
    assert await athena._dispatch_work() == 0 and athena.db.kv_get("background", "waiting_on")["no_draft_this_wait"] == 1
    assert told_no_draft(athena) == [said] and rework.pending(athena, case_id) is not None  # kept for when the customer writes


async def test_a_customer_who_writes_while_their_draft_is_being_written_gets_another(tmp_path, clis, monkeypatch):
    athena = build(tmp_path)
    await ai.connect_claude(athena, "sam", SAM_TOKEN)
    case_id = await ticket(athena, 1, owner="sam")
    read: list[str] = []

    async def run(task: str, *, ctx: ToolContext, **_: Any) -> RunResult:
        if not read:  # the first run has read the ticket; now the customer adds something
            await athena.ingest(message_event("It also fails on my phone.", thread="t1", key="m1-more"))
        read.append(task)
        out = await athena.toolbox.call("draft_reply", {"case_id": case_id, "body": f"Draft {len(read)}."}, ctx)
        assert not out.is_error, out.content
        return RunResult(text="", stop_reason="end_turn")

    monkeypatch.setattr(athena.brain, "run", run)
    assert await athena._dispatch_work() == 1
    await finish(athena)
    assert flagged(athena, case_id)  # the draft never read their last message: it does not count as the answer that waits
    assert await athena._dispatch_work() == 1 and athena.db.kv_get("background", "waiting_on")["draft_waits"] == 0
    await finish(athena)
    assert "It also fails on my phone." in read[1] and "It also fails on my phone." not in read[0]
    with athena.db.session() as s:
        drafts = {d.body: d.status for d in s.scalars(select(Draft).where(Draft.case_id == case_id, Draft.kind == "reply"))}
    assert drafts == {"Draft 1.": "superseded", "Draft 2.": "pending"} and not flagged(athena, case_id)
    flag_again(athena, case_id)
    assert await athena._dispatch_work() == 0 and athena.db.kv_get("background", "waiting_on")["draft_waits"] == 1


async def test_a_rework_the_customer_overtook_gets_one_more_run_and_is_not_run_again_and_again(tmp_path, clis, monkeypatch):
    athena = build(tmp_path)
    await ai.connect_claude(athena, "sam", SAM_TOKEN)
    case_id = await ticket(athena, 1, owner="sam")
    draft = a_waiting_draft(athena, case_id)
    await athena.dispatcher.reject(draft.id, "sam", note="Rejected from Telegram")
    runs: list[str] = []

    async def run(task: str, *, ctx: ToolContext, **_: Any) -> RunResult:
        runs.append(task)
        if len(runs) > 1:  # with their new message to read as well, the run can't tell what was wrong, and says so
            return RunResult(text="I can't tell what was wrong with it.", stop_reason="end_turn")
        await athena.ingest(message_event("It also fails on my phone.", thread="t1", key="m1-more"))  # while the rework is written
        out = await athena.toolbox.call("draft_reply", {"case_id": case_id, "body": "Try another browser."}, ctx)
        assert not out.is_error, out.content
        return RunResult(text="", stop_reason="end_turn")

    monkeypatch.setattr(athena.brain, "run", run)
    assert await athena._dispatch_work() == 1
    await finish(athena)
    # What it wrote was set aside, so Sam's reject is still to be answered, by the run that reads the new message.
    assert flagged(athena, case_id) and rework.untried(athena, case_id) and told_no_draft(athena) == []
    assert await athena._dispatch_work() == 1
    await finish(athena)
    said = (f'No new draft on {case_id} "Help" after Sam Rivera\'s reject. Athena\'s run ended without writing one. '
            "It said: I can't tell what was wrong with it.")
    kept = rework.pending(athena, case_id)
    assert kept is not None and kept["tried"] and told_no_draft(athena) == [said]  # that run was the try, and Sam is told
    for _ in range(3):  # the long-wait flag, then the stall check on every tick: none of them starts another run
        flag_again(athena, case_id)
        assert await athena._dispatch_work() == 0 and not flagged(athena, case_id)
        assert athena.db.kv_get("background", "waiting_on")["no_draft_this_wait"] == 1
    assert len(runs) == 2 and ai.background_runs_today(athena, "sam") == 2 and told_no_draft(athena) == [said]
    with athena.db.session() as s:
        assert len(list(s.scalars(select(AuditEvent).where(AuditEvent.action == "rework.no_draft")))) == 1
