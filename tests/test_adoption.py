"""Plan 024: whether Athena helps, in numbers (adoption.py), on /api/metrics and in a weekly message to the Admins."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any

from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena import adoption, owner_sla
from athena.adoption import adoption as numbers
from athena.ai_connections import AIConnection
from athena.config import BaselineConfig, ConnectorConfig, Reviewer
from athena.db import AgentRun, Approval, AuditEvent, Case, Draft, now
from athena.db_accounts import LoginEvent, UserSession
from athena.identity import CLI
from athena.runtime import Athena
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PW = "correct horse battery staple"
KB = "kb_0123456789ab"
NOBODY = {"count": None, "median_wait": None, "within_target_share": None}


def seeded(tmp_path: Any, **overrides: Any) -> tuple[Athena, list[str], datetime]:
    """One week: 10 customer cases (Dokan 4, Wedevs 4, Klasio 2; only Klasio has verified knowledge). Athena drafted on
    six: three approved as written, one edited then approved, one rejected, one still pending. First replies (minutes
    the customer waited): with a draft before them 30, 60, 90, 120; without 600, 700 (its draft came later), 800, 1000."""
    cfg = make_config(tmp_path, products=["Klasio", "Dokan", "Wedevs"], **overrides)
    cfg.baseline = BaselineConfig(first_response_median_minutes=740, under_30_min_share=0.229, close_median_minutes=804,
                                  measured="FreeScout, 30 days")
    athena = Athena(cfg, client=FakeClient([]))
    t0 = now().replace(microsecond=0)
    product = ["Klasio", "Klasio", "Dokan", "Dokan", "Dokan", "Dokan", "Wedevs", "Wedevs", "Wedevs", "Wedevs"]
    cases = [asyncio.run(athena.ingest(message_event(f"Question {i}", thread=f"t{i}", key=f"m{i}", product=p))).case_id
             for i, p in enumerate(product)]
    athena.knowledge.add("Klasio quizzes", "Reset the quiz cache.", product="Klasio", status="verified")
    with athena.db.session() as s:
        for c in s.scalars(select(Case).where(Case.id.in_(cases))):
            c.created_at, c.severity = t0 - timedelta(days=2), "unknown"
    drafted = t0 - timedelta(hours=10)
    drafts = [athena.dispatcher.create_draft(kind="reply", body=f"Answer {i}", case_id=cases[i],
                                             evidence=[f"{KB}: the quiz cache"] if i < 3 else ["the customer's log"])
              for i in range(6)]
    edited = athena.dispatcher.edit(drafts[3].id, body="Answer 3, put better", editor="lead")
    with athena.db.session() as s:
        for d in s.scalars(select(Draft)):
            d.created_at = drafted
        for d, status in ((drafts[0], "sent"), (drafts[1], "sent"), (drafts[2], "approved"), (edited, "sent"), (drafts[4], "rejected")):
            s.get(Draft, d.id).status = status
        for d, who, decision in ((drafts[0], "lead", "approve"), (drafts[1], "lead", "approve"), (drafts[2], "agent", "approve"),
                                 (edited, "lead", "approve"), (drafts[4], "agent", "reject")):
            s.add(Approval(draft_id=d.id, revision=d.revision, content_hash=d.content_hash, approver=who, decision=decision,
                           created_at=t0 - timedelta(hours=6)))
        s.add_all([
            LoginEvent(user_id="lead", success=True, reason="ok", created_at=t0 - timedelta(days=1)),
            LoginEvent(user_id="agent", success=False, reason="bad_credentials", created_at=t0 - timedelta(days=1)),
            UserSession(id="s" * 64, user_id="junior", expires_at=t0 + timedelta(days=7), last_seen_at=t0 - timedelta(hours=1)),
            AIConnection(user_id="lead", provider="claude-code", status="connected"),
            AIConnection(user_id="agent", provider="codex", status="pending"),
            AgentRun(origin="proactive", task="t", started_at=t0 - timedelta(hours=9)),
            AgentRun(origin="proactive", task="t", started_at=t0 - timedelta(hours=8), error="overloaded"),
            AgentRun(origin="draft", task="t", model="personal:claude-code", started_at=t0 - timedelta(hours=7)),
        ])
    org = athena.config.organization_id
    for who in ("lead", "lead", "agent"):
        athena.db.audit(org, who, "case.work_requested", cases[0], via="web")

    def reply(i: int, waited: float, hours_ago: float) -> None:
        athena.db.audit(org, "athena", "case.replied_in_helpdesk", cases[i], by="sam", name="Sam",
                        at=(t0 - timedelta(hours=hours_ago)).isoformat(), waited_min=waited)

    for i, waited in enumerate((30, 60, 90, 120)):
        reply(i, waited, 5)
    reply(4, 700, 12)  # before Athena's draft on that case
    for i, waited in ((6, 600), (7, 800), (8, 1000)):
        reply(i, waited, 5)
    reply(6, 5, 2)  # a second reply on a case: not its first
    return athena, cases, t0


def test_a_seeded_week_gives_exact_numbers(tmp_path):
    athena, _, t0 = seeded(tmp_path)
    a = numbers(athena, t0 - timedelta(days=7), t0 + timedelta(minutes=1))
    assert a["tickets_in"] == 10
    assert a["products"] == {"total": 3, "with_knowledge": 1, "without_knowledge": 2, "without_names": ["Dokan", "Wedevs"]}
    assert a["drafts"] == {"created": 6, "approved_unchanged": 3, "approved_edited": 1, "rejected": 1, "pending": 1, "ignored": 0,
                           "replaced": 0, "grounded": 3, "grounded_share": 0.5}
    assert a["replies"] == {"with_draft": {"count": 4, "median_wait": 75.0, "within_target_share": 0.25},
                            "without_draft": {"count": 4, "median_wait": 750.0, "within_target_share": 0.0}}
    assert a["people"] == {"signed_in": 2, "drafting": 2, "approving": 2, "own_ai": 1}
    assert a["ai"] == {"runs": 3, "background": 2, "person_started": 1, "own_ai": 1, "failed": 1}
    assert a["baseline"] == {"first_response_median_minutes": 740, "under_30_min_share": 0.229, "close_median_minutes": 804,
                             "measured": "FreeScout, 30 days"}


def test_a_draft_nobody_looked_at_for_two_days_counts_as_ignored(tmp_path):
    athena, _, t0 = seeded(tmp_path)
    a = numbers(athena, t0 - timedelta(days=7), t0 + timedelta(days=2))  # the pending draft is 58 hours old by then
    assert (a["drafts"]["pending"], a["drafts"]["ignored"]) == (0, 1)


def test_an_empty_install_says_no_data_in_every_block(athena):
    a = numbers(athena, now() - timedelta(days=7))
    assert a["tickets_in"] == 0
    assert a["products"] == {"total": None, "with_knowledge": None, "without_knowledge": None, "without_names": []}
    assert set(a["drafts"].values()) == {None}
    assert a["replies"] == {"with_draft": NOBODY, "without_draft": NOBODY}
    assert set(a["people"].values()) == {None} and set(a["ai"].values()) == {None}
    assert a["baseline"] is None


# ----- /api/metrics ------------------------------------------------------------------------------------------------------


def client_for(athena: Athena, who: str) -> TestClient:
    c = TestClient(create_app(athena, run_loop=False))
    c.__enter__()
    r = c.post("/api/auth/login", json={"email": f"{who}@example.com", "password": PW})
    assert r.status_code == 200, r.text
    return c


def test_an_admin_sees_the_adoption_block_and_an_engineer_does_not(tmp_path, monkeypatch):
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    athena, _, _ = seeded(tmp_path, features={"accounts": True})
    athena.accounts.hasher = FAST
    for email, role in (("ada@example.com", "admin"), ("eli@example.com", "engineer"), ("lou@example.com", "lead")):
        user, temp = athena.accounts.create(email=email, role=role, by=CLI)
        athena.accounts.change_password(user.id, temp, PW)
    seen = {}
    for who in ("ada", "lou", "eli"):
        c = client_for(athena, who)
        try:
            seen[who] = c.get("/api/metrics").json()
        finally:
            c.__exit__(None, None, None)
    assert seen["ada"]["adoption"]["drafts"]["created"] == 6
    assert seen["ada"]["adoption"]["people"]["signed_in"] >= 3  # ada, lou and eli just signed in, besides the seeded two
    assert seen["lou"]["adoption"]["tickets_in"] == 10
    assert "adoption" not in seen["eli"]  # no team-wide people counts for an Engineer
    assert seen["eli"]["new_customer_cases"] == 10  # the rest of the metrics are unchanged


# ----- the weekly message ------------------------------------------------------------------------------------------------


def digest_world(tmp_path: Any, *connectors: ConnectorConfig, **features: bool) -> Athena:
    cfg = make_config(tmp_path, features=features, timezone="Asia/Dhaka")
    cfg.connectors += list(connectors)
    cfg.reviewers = [Reviewer(id="ada", role="admin", max_level=5), Reviewer(id="bo", role="admin", max_level=5),
                     Reviewer(id="eli", role="engineer", max_level=3)]
    return Athena(cfg, client=FakeClient([]))


def dms(monkeypatch: Any, reached: bool = True) -> list[tuple[str, str]]:
    told: list[tuple[str, str]] = []

    async def send_private(_athena: Any, user_id: str, text: str, rows: Any = None) -> bool:
        if reached:
            told.append((user_id, text))
        return reached

    monkeypatch.setattr(owner_sla, "send_private", send_private)
    return told


MONDAY_0830_DHAKA = datetime(2026, 11, 23, 2, 30)  # UTC; Dhaka is UTC+6


async def test_the_digest_is_sent_once_a_week_to_admins(tmp_path, monkeypatch):
    athena = digest_world(tmp_path, weekly_digest=True)
    told = dms(monkeypatch)
    assert await adoption.tick(athena, MONDAY_0830_DHAKA) is None  # before 09:00 on Monday
    sent = await adoption.tick(athena, MONDAY_0830_DHAKA + timedelta(hours=1))
    assert sent == {"week": "2026-W48", "admins": 2, "team": False}
    assert [who for who, _ in told] == ["ada", "bo"]
    assert told[0][1].startswith("Athena, week of 2026-11-16\n") and len(told[0][1].splitlines()) <= 8
    for later in (timedelta(hours=2), timedelta(days=1), timedelta(days=6, hours=21)):  # the rest of that week
        assert await adoption.tick(athena, MONDAY_0830_DHAKA + later) is None
    assert len(told) == 2
    nxt = await adoption.tick(athena, MONDAY_0830_DHAKA + timedelta(days=7, hours=1))
    assert nxt is not None and nxt["week"] == "2026-W49" and len(told) == 4
    assert told[2][1].startswith("Athena, week of 2026-11-23\n")
    assert athena.connectors.get("desk").notices == []  # nothing to the team channel while an Admin was told
    with athena.db.session() as s:
        audits = s.scalars(select(AuditEvent).where(AuditEvent.action == "digest.sent")).all()
    assert [a.detail["to"] for a in audits] == [["ada", "bo"], ["ada", "bo"]]


async def test_the_digest_says_no_data_yet_on_a_new_install(tmp_path, monkeypatch):
    athena = digest_world(tmp_path, weekly_digest=True)
    told = dms(monkeypatch)
    await adoption.tick(athena, MONDAY_0830_DHAKA + timedelta(hours=1))
    text = told[0][1].splitlines()
    assert text[0] == "Athena, week of 2026-11-16"
    assert text[1] == "No data yet: no tickets, replies or drafts this week."
    assert text[2].startswith("Needs you: ") and len(text) == 3  # the Admin's first unfinished checklist item


async def test_the_digest_is_off_without_the_flag(tmp_path, monkeypatch):
    athena = digest_world(tmp_path)
    told = dms(monkeypatch)
    assert await adoption.tick(athena, MONDAY_0830_DHAKA + timedelta(hours=1)) is None
    stats = await athena.tick()
    assert "weekly_digest" not in stats and told == [] and athena.db.kv_get(adoption.NS, "week") is None


async def test_the_digest_goes_to_the_team_channel_once_when_no_admin_has_a_dm(tmp_path):
    """Production has no chat bot linked: the real send_private reaches nobody, so the team's Telegram chat hears it."""
    athena = digest_world(tmp_path, ConnectorConfig(type="telegram", name="tg", bot_token="1:fake", team_chat_ids=[-100]),
                          weekly_digest=True)
    bot = athena.connectors.get("tg")
    calls: list[dict[str, Any]] = []

    async def call(method: str, **payload: Any) -> Any:
        calls.append({"method": method, **payload})
        return {"message_id": len(calls)}

    bot._call = call  # type: ignore[method-assign]
    sent = await adoption.tick(athena, MONDAY_0830_DHAKA + timedelta(hours=1))
    assert sent == {"week": "2026-W48", "admins": 0, "team": True}
    assert [c["chat_id"] for c in calls if c["method"] == "sendMessage"] == [-100]
    assert calls[0]["text"].startswith("Athena, week of 2026-11-16")
    assert athena.connectors.get("desk").notices[0][0].startswith("Athena, week of 2026-11-16")
    assert await adoption.tick(athena, MONDAY_0830_DHAKA + timedelta(hours=3)) is None
    assert len([c for c in calls if c["method"] == "sendMessage"]) == 1


def test_the_message_has_a_line_per_block_with_data(tmp_path):
    athena, _, t0 = seeded(tmp_path)
    a = numbers(athena, t0 - timedelta(days=7), t0 + timedelta(minutes=1))
    assert adoption.compose(athena, a, "2026-11-16", "Connect a team channel").splitlines() == [
        "Athena, week of 2026-11-16",
        "Tickets in: 10. First reply, median: 1 h 15 min with a draft, 12 h 30 min without (before Athena: 12 h 20 min).",
        "Drafts: 6 written, 3 approved as written, 1 edited, 0 never looked at.",
        "Grounded in your docs: 50% of drafts. Products with no knowledge: Dokan, Wedevs.",
        "People: 2 signed in, 2 used Draft a reply, 2 approved.",
        "Needs you: Connect a team channel.",
    ]
