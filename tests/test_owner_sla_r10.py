"""Round 10 (owner_sla.py, features.owner_sla): few, well-aimed SLA warnings, and who replied when (reply_stats.py).

The owner hears at 50% and 80% of the target, counting their working hours; the team only when it's missed or nobody
owns the case; Leads on shift when the owner is off and the customer has waited 80% in real time; Leads when a case
stays unowned. Each warning goes once per wait, a new customer message starts them over, one message per person per
tick, and in shadow mode (policy.sla_warnings_live off) nothing is sent: the audit log says what would have been.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select

from athena import owner_sla
from athena.db import AuditEvent, Case, now
from athena.profile import Profile, update_profile
from athena.reply_stats import by_person, replies
from test_freescout_scope_r6 import build, cases_by_ref, fake, poll  # noqa: F401  (fake is a fixture)

WED = datetime(2026, 11, 18, 10, 0)  # a Wednesday, 10:00 UTC
WORKDAYS = {d: {"ranges": [{"start": "09:00", "end": "17:00"}]} for d in ("mon", "tue", "wed", "thu", "fri")}


def world(tmp_path, monkeypatch, fake, *, owner: str | None = "sam", live: bool = False, cid: int = 11):
    fake.add(cid, 1, "Export is broken")
    athena = build(tmp_path, monkeypatch)
    athena.config.features["owner_sla"] = True
    athena.config.policy.auto_acknowledge = False
    athena.config.policy.sla_warnings_live = live
    athena.config.policy.first_response_minutes = 60
    for who in ("sam", "lou", "alex", "tom", "kim"):  # everyone works 9–17 UTC on weekdays
        update_profile(athena.db, who, by="test", schedule=WORKDAYS, hours_enabled=True, timezone="UTC")
    poll(athena)
    case = cases_by_ref(athena)[str(cid)]
    with athena.db.session() as s:
        c = s.get(Case, case.id)
        c.assignee, c.waiting_since, c.created_at = owner, WED, WED
    return athena, case.id


def tick(athena, at: datetime) -> dict[str, int]:
    return asyncio.run(owner_sla.tick(athena, at))


def would_warn(athena) -> list[dict[str, Any]]:
    with athena.db.session() as s:
        return [{"to": a.detail["to"], "lines": a.detail["lines"]} for a in
                s.scalars(select(AuditEvent).where(AuditEvent.action == "sla.would_warn").order_by(AuditEvent.id))]


# ----- the clock -------------------------------------------------------------------------------------------------------


def test_only_working_minutes_count():
    p = Profile(schedule=WORKDAYS, hours_enabled=True, timezone="UTC")
    fri_4pm, mon_10am = datetime(2026, 11, 20, 16, 0), datetime(2026, 11, 23, 10, 0)
    assert owner_sla.working_minutes(p, fri_4pm, mon_10am) == 120  # Friday 16–17 and Monday 9–10
    assert owner_sla.working_minutes(None, fri_4pm, mon_10am) == (mon_10am - fri_4pm).total_seconds() / 60
    off = Profile(schedule=WORKDAYS, hours_enabled=False, timezone="UTC")
    assert owner_sla.working_minutes(off, WED, WED + timedelta(hours=2)) == 120
    dhaka = Profile(schedule=WORKDAYS, hours_enabled=True, timezone="Asia/Dhaka")  # 9–17 there is 3–11 UTC
    assert owner_sla.working_minutes(dhaka, datetime(2026, 11, 18, 2, 0), datetime(2026, 11, 18, 12, 0)) == 480


def test_the_target_comes_from_the_product_then_the_policy(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake)
    with athena.db.session() as s:
        case = s.get(Case, case_id)
    assert owner_sla.target_minutes(athena, case) == 60
    product = athena.products.get(case.product_id)
    product.settings = {"sla": {"first_response_minutes": {case.severity: 240}}}
    assert owner_sla.target_minutes(athena, case, product) == 240


# ----- who hears, once ---------------------------------------------------------------------------------------------------


def test_the_owner_hears_at_50_and_80_and_the_team_when_missed_each_once(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake)
    assert tick(athena, WED + timedelta(minutes=29)) == {"warned": 0, "missed": 0, "unowned": 0}
    tick(athena, WED + timedelta(minutes=31))
    tick(athena, WED + timedelta(minutes=33))  # nothing new
    tick(athena, WED + timedelta(minutes=49))
    tick(athena, WED + timedelta(minutes=61))
    tick(athena, WED + timedelta(minutes=90))  # nothing new
    sent = would_warn(athena)
    assert [w["to"] for w in sent] == ["sam", "sam", "sam", "team"]
    assert "50% of the target" in sent[0]["lines"][0] and "80% of the target" in sent[1]["lines"][0]
    assert sent[2]["lines"][0].startswith("Missed") and "#11" in sent[2]["lines"][0]
    assert "https://help.example.com/conversation/11" in sent[0]["lines"][0]


def test_a_new_wait_starts_the_warnings_over(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake)
    tick(athena, WED + timedelta(minutes=31))
    with athena.db.session() as s:
        s.get(Case, case_id).waiting_since = WED + timedelta(hours=2)
    tick(athena, WED + timedelta(hours=2, minutes=31))
    assert [w["to"] for w in would_warn(athena)] == ["sam", "sam"]


def test_nobody_answers_once_a_teammate_replied(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake)
    with athena.db.session() as s:
        s.get(Case, case_id).waiting_since = None  # helpdesk.py: a reply ends the wait
    tick(athena, WED + timedelta(hours=5))
    assert would_warn(athena) == []


def test_an_unowned_case_tells_the_team_once_and_the_leads_once(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake, owner=None)
    athena.config.policy.unassigned_minutes = 30
    tick(athena, WED + timedelta(minutes=31))
    tick(athena, WED + timedelta(minutes=61))
    tick(athena, WED + timedelta(minutes=90))
    sent = would_warn(athena)
    assert sorted(w["to"] for w in sent) == ["lead", "lou", "team"]  # every Lead (conftest's yaml "lead" is one too)
    assert next(w for w in sent if w["to"] == "team")["lines"][0].startswith("Nobody owns this.")
    assert next(w for w in sent if w["to"] == "lou")["lines"][0].startswith("Nobody owns #11")


def test_when_the_owner_is_off_the_leads_on_shift_hear(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake)
    update_profile(athena.db, "sam", by="test", schedule={"mon": {"ranges": [{"start": "09:00", "end": "17:00"}]}},
                   hours_enabled=True, timezone="UTC")  # Sam works Mondays only: at 50 min (83% in real time) his clock stands
    update_profile(athena.db, "lead", by="test", schedule={"sun": {"ranges": [{"start": "09:00", "end": "17:00"}]}},
                   hours_enabled=True, timezone="UTC")  # the other Lead is off too: only Lou, on shift, hears
    tick(athena, WED + timedelta(minutes=50))
    sent = would_warn(athena)
    assert [w["to"] for w in sent] == ["lou"] and sent[0]["lines"][0].endswith("Its owner is off shift.")
    tick(athena, WED + timedelta(minutes=70))
    assert len(would_warn(athena)) == 1  # once per wait


def test_one_message_per_person_per_tick(tmp_path, monkeypatch, fake):
    athena, first = world(tmp_path, monkeypatch, fake)
    fake.add(12, 1, "Second problem")
    poll(athena)
    second = cases_by_ref(athena)["12"].id
    with athena.db.session() as s:
        c = s.get(Case, second)
        c.assignee, c.waiting_since = "sam", WED
    tick(athena, WED + timedelta(minutes=31))
    [w] = would_warn(athena)
    assert w["to"] == "sam" and len(w["lines"]) == 2


def test_live_warnings_go_to_the_owners_dm_and_the_team_channel(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake, live=True)
    told: list[tuple[str, str]] = []
    team: list[str] = []

    async def dm(_athena, user_id: str, text: str) -> bool:
        told.append((user_id, text))
        return True

    async def notify_team(text: str, **_: Any) -> None:
        team.append(text)

    monkeypatch.setattr(owner_sla, "send_private", dm)
    monkeypatch.setattr(athena.dispatcher, "notify_team", notify_team)
    tick(athena, WED + timedelta(minutes=31))
    tick(athena, WED + timedelta(minutes=61))
    assert [u for u, _ in told] == ["sam", "sam"] and len(team) == 1 and team[0].startswith("SLA: Missed")
    assert would_warn(athena) == []


def test_switched_off_feature_or_routine_sends_nothing(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake)
    athena.config.features["owner_sla"] = False
    assert tick(athena, WED + timedelta(hours=3)) is None
    athena.config.features["owner_sla"] = True
    from athena import routines

    with athena.db.session() as s:
        pid = s.get(Case, case_id).product_id
    routines.set_switches(athena, pid, {"sla_nudges": False}, by="alex")
    tick(athena, WED + timedelta(hours=3))
    assert would_warn(athena) == []


def test_the_old_one_time_team_alert_steps_aside(tmp_path, monkeypatch, fake):
    athena, _ = world(tmp_path, monkeypatch, fake)
    stats = asyncio.run(athena.supervisor.tick(now() + timedelta(days=1)))
    assert stats["sla_alerts"] == 0


# ----- the bell ------------------------------------------------------------------------------------------------------------


def test_the_bell_shows_the_owners_clock(tmp_path, monkeypatch, fake):
    from athena import notifications

    athena, case_id = world(tmp_path, monkeypatch, fake)
    [item] = [i for i in notifications._assigned(athena, athena.identity.get("sam"), WED + timedelta(minutes=50))]
    assert item["tone"] == "warn" and "waiting 50 min of 1 h" in item["detail"] and item["link"]["label"] == "#11"


# ----- who replied when ------------------------------------------------------------------------------------------------------


def test_replies_per_person_from_the_audit_log(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake)
    at = now()
    for who, waited in (("sam", 20.0), ("sam", 80.0), ("Mahfuz I", 10.0)):
        athena.db.audit(athena.config.organization_id, "freescout", "case.replied_in_helpdesk", case_id, by=who, name=who,
                        at=at.isoformat(), waited_min=waited)
    athena.db.audit(athena.config.organization_id, "lou", "dispatch.sent", case_id, kind="reply", waited_min=5.0)
    athena.db.audit(athena.config.organization_id, "lou", "dispatch.sent", case_id, kind="ack")  # not an answer
    rows = {r["who"]: r for r in by_person(athena, replies(athena, at - timedelta(hours=1), at + timedelta(minutes=1)))}
    assert rows["sam"]["replies"] == 2 and rows["sam"]["median_wait"] == 50.0 and rows["sam"]["within_pct"] == 50
    assert rows["Mahfuz I"]["name"] == "Mahfuz I" and rows["lou"]["replies"] == 1
    assert list(rows) == ["sam", "Mahfuz I", "lou"] or rows["sam"]["replies"] == max(r["replies"] for r in rows.values())


def test_a_reply_in_freescout_records_how_long_the_customer_waited(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake)
    conv = fake.convs[11]
    conv["threads"].append({"id": 1150, "type": "message", "state": "published", "createdAt": "2026-11-18T10:45:00Z",
                            "createdBy": {"id": 9, "type": "user", "firstName": "Sam", "email": "sam@example.com"}, "body": "x"})
    conv["updatedAt"] = fake.stamp()
    poll(athena)
    with athena.db.session() as s:
        [a] = s.scalars(select(AuditEvent).where(AuditEvent.action == "case.replied_in_helpdesk")).all()
    assert a.detail["by"] == "sam" and a.detail["waited_min"] == 45.0


def test_overview_and_morning_carry_the_numbers(tmp_path, monkeypatch, fake):
    from athena.morning import morning
    from athena.overview import overview

    athena, case_id = world(tmp_path, monkeypatch, fake)
    team = overview(athena, athena.identity.get("lou"), at=WED + timedelta(minutes=50))["team"]
    assert team["owners"][0]["name"] and team["owners"][0]["waiting"] == 1 and team["owners"][0]["oldest_words"] == "50 min"
    m = morning(athena, athena.identity.get("sam"))
    assert m["replies"] == {"replies": 0, "median_wait": None, "median_words": ""}
