"""Round 10 (owner_sla.py, features.owner_sla): SLA v2. Everyone sees the queue; Athena nudges one person at a time.

The clock counts real minutes from the customer's first unanswered message. Targets by severity (8 h for a ticket nobody
has rated; 60 min in this world). 50% and 80% go to one person: the owner, else Athena's pick (on the inbox, on shift,
fewest waiting). Take it / I'm on it / Not me. Missed: the on-shift people on the inbox and the hourly team digest;
overdue (12 h, or 1.5 × the target): everyone on the inbox. A backlog message replaces per-ticket misses. Limits: one
message per person per digest gap, a daily cap, the rest held for the start-of-shift message. Late acknowledgments are
drafted as the owner and wait for a person's approval. Shadow mode writes `sla.would_warn` and sends nothing.

The world (test_freescout_scope_r6.build): Klasio and Dokan; alex Admin; sam and tom Engineers on Klasio; kim Engineer
on Dokan; lou a Lead. Conversation 11 is in mailbox 1 (Klasio): sam, tom, lou and alex work it; kim doesn't.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from athena import owner_sla, rules
from athena.config import PolicyConfig
from athena.db import AuditEvent, Case, Draft, now
from athena.db_accounts import User
from athena.profile import get_profile, update_profile
from athena.reply_stats import by_person, replies
from athena.tooling import ToolContext
from test_approvals_e2e_r9 import signed_in
from test_freescout_scope_r6 import PW, build, cases_by_ref, connect_own_freescout, fake, poll  # noqa: F401  (fixture)

WED = datetime(2026, 11, 18, 10, 0)  # a Wednesday, 10:00 UTC
WORKDAYS = {d: {"ranges": [{"start": "09:00", "end": "17:00"}]} for d in ("mon", "tue", "wed", "thu", "fri")}
MONDAYS = {"mon": {"ranges": [{"start": "09:00", "end": "17:00"}]}}


def stamp(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def add_conversation(fake, cid: int, subject: str, at: datetime = WED) -> None:
    fake.add(cid, 1, subject)
    fake.convs[cid]["threads"][0]["createdAt"] = stamp(at)  # when the customer wrote, as FreeScout says


def world(tmp_path, monkeypatch, fake, *, owner: str | None = "sam", live: bool = False, cid: int = 11, ack: bool = False,
          gap: float = 0):
    add_conversation(fake, cid, "Export is broken")
    athena = build(tmp_path, monkeypatch)
    athena.config.features["owner_sla"] = True
    athena.config.policy.auto_acknowledge = ack
    athena.config.policy.sla_warnings_live = live
    athena.config.policy.first_response_minutes = 60  # unrated tickets
    athena.config.policy.sla_digest_minutes = gap
    for who in ("sam", "lou", "alex", "tom", "kim"):  # everyone works 9–17 UTC on weekdays
        update_profile(athena.db, who, by="test", schedule=WORKDAYS, hours_enabled=True, timezone="UTC")
    for u in athena.accounts.list():  # conftest's athena.yaml Lead ("lead") has an account too: away all week here
        if u.id not in ("sam", "lou", "alex", "tom", "kim"):
            update_profile(athena.db, u.id, by="test", schedule=MONDAYS, hours_enabled=True, timezone="UTC")
    poll(athena)
    case = cases_by_ref(athena)[str(cid)]
    set_wait(athena, case.id, owner)
    return athena, case.id


def set_wait(athena, case_id: str, owner: str | None, at: datetime = WED) -> None:
    with athena.db.session() as s:
        c = s.get(Case, case_id)
        c.assignee, c.waiting_since, c.created_at = owner, at, at


def second_case(athena, fake, owner: str | None = None, at: datetime = WED, cid: int = 12) -> str:
    add_conversation(fake, cid, "Second problem", at)
    poll(athena)
    case_id = cases_by_ref(athena)[str(cid)].id
    set_wait(athena, case_id, owner, at)
    return case_id


def tick(athena, at: datetime) -> dict[str, int]:
    return asyncio.run(owner_sla.tick(athena, at))


def would_warn(athena) -> list[dict[str, Any]]:
    with athena.db.session() as s:
        return [{"to": a.detail["to"], "kinds": a.detail.get("kinds"), "lines": a.detail["lines"]} for a in
                s.scalars(select(AuditEvent).where(AuditEvent.action == "sla.would_warn").order_by(AuditEvent.id))]


def to_people(athena) -> list[tuple[str, list[str]]]:
    return [(w["to"], w["kinds"]) for w in would_warn(athena) if w["to"] != "team"]


def case_of(athena, case_id: str) -> Case:
    with athena.db.session() as s:
        return s.get(Case, case_id)


# ----- targets and the clock ---------------------------------------------------------------------------------------------


def test_the_targets_by_severity_with_8_hours_for_unrated_tickets(tmp_path, monkeypatch, fake):
    defaults = PolicyConfig()
    assert (defaults.first_response_minutes, defaults.sla_urgent_minutes, defaults.sla_high_minutes,
            defaults.sla_normal_minutes, defaults.sla_low_minutes, defaults.chat_response_minutes) == (480, 30, 60, 240, 480, 5)
    athena, case_id = world(tmp_path, monkeypatch, fake)
    case = case_of(athena, case_id)
    assert owner_sla.target_minutes(athena, case) == 60  # unrated: policy.first_response_minutes (60 in this world)
    case.severity, case.severity_set_by = "sev1", "lou"
    assert owner_sla.target_minutes(athena, case) == 30
    case.severity = "sev3"
    assert owner_sla.target_minutes(athena, case) == 240
    product = athena.products.get(case.product_id)
    product.settings = {"sla": {"first_response_minutes": {"sev3": 120}}}
    assert owner_sla.target_minutes(athena, case, product) == 120  # the product's own
    monkeypatch.setattr(owner_sla, "channel", lambda *_: "chat")
    assert owner_sla.target_minutes(athena, case, product) == 5


def test_the_clock_is_real_time_and_a_second_message_does_not_restart_it(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake)
    update_profile(athena.db, "sam", by="test", schedule=MONDAYS, hours_enabled=True, timezone="UTC")
    c = owner_sla.clock(athena, case_of(athena, case_id), WED + timedelta(hours=5))
    assert c.elapsed == 300 and c.step() == 100 and c.overdue == 720  # 12 h (1.5 × 60 min is less)
    fake.reply(11, "Any update?")
    fake.convs[11]["threads"][-1]["createdAt"] = stamp(WED + timedelta(hours=4))
    poll(athena)
    assert case_of(athena, case_id).waiting_since == WED


def test_rating_a_ticket_is_recorded(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake)
    assert case_of(athena, case_id).severity_set_by is None
    asyncio.run(athena.toolbox.call("update_case", {"case_id": case_id, "severity": "sev2"}, ToolContext(actor="lou")))
    assert (case_of(athena, case_id).severity, case_of(athena, case_id).severity_set_by) == ("sev2", "lou")


def test_the_migration_keeps_ratings_someone_made(tmp_path, monkeypatch, fake):
    from importlib import import_module

    from sqlalchemy import text

    athena, case_id = world(tmp_path, monkeypatch, fake)
    with athena.db.engine.begin() as conn:
        conn.execute(text("UPDATE cases SET severity = 'sev1', severity_set_by = NULL WHERE id = :id"), {"id": case_id})
    import_module("athena.migrations.1102_severity_rated").upgrade(athena.db.engine)
    assert case_of(athena, case_id).severity_set_by == "before-r10"


# ----- one person at a time ------------------------------------------------------------------------------------------------


def test_the_owner_alone_hears_at_50_and_80_then_the_inbox_when_missed(tmp_path, monkeypatch, fake):
    athena, _ = world(tmp_path, monkeypatch, fake)
    tick(athena, WED + timedelta(minutes=29))
    assert would_warn(athena) == []
    tick(athena, WED + timedelta(minutes=31))
    tick(athena, WED + timedelta(minutes=33))  # nothing new
    tick(athena, WED + timedelta(minutes=49))
    assert to_people(athena) == [("sam", ["nudge"]), ("sam", ["nudge"])]
    first = would_warn(athena)[0]["lines"][0]
    assert first.startswith("#11 “Export is broken” (Klasio)") and "waiting 31 min of 1 h" in first
    tick(athena, WED + timedelta(minutes=61))
    missed = to_people(athena)[2:]
    assert sorted(to for to, _ in missed) == ["lou", "sam", "tom"]  # on the inbox and on shift; not kim, not alex (Admin)
    assert all(kinds == ["missed"] for _, kinds in missed)
    team = [w for w in would_warn(athena) if w["to"] == "team"]
    assert len(team) == 1 and team[0]["lines"][0].startswith("Missed: #11")


def test_overdue_reaches_everyone_on_the_inbox_and_off_shift_people_get_it_later(tmp_path, monkeypatch, fake):
    athena, _ = world(tmp_path, monkeypatch, fake)
    tick(athena, WED + timedelta(hours=12, minutes=1))  # 22:01 UTC: everyone is off shift
    assert to_people(athena) == []
    [team] = [w for w in would_warn(athena) if w["to"] == "team"]
    assert team["lines"][0].startswith("Overdue: #11")
    tick(athena, WED + timedelta(hours=23, minutes=5))  # Thursday 09:05: on shift again
    assert sorted(to for to, _ in to_people(athena)) == ["lou", "sam", "tom"]


def test_an_unowned_ticket_goes_to_one_pick_then_the_next(tmp_path, monkeypatch, fake):
    athena, _ = world(tmp_path, monkeypatch, fake, owner=None)
    tick(athena, WED + timedelta(minutes=31))
    [(first, kinds)] = to_people(athena)
    assert kinds == ["nudge"] and first in ("lou", "sam", "tom") and "Nobody owns it." in would_warn(athena)[0]["lines"][0]
    tick(athena, WED + timedelta(minutes=49))
    later = [to for to, _ in to_people(athena)[1:]]
    assert first in later and len(later) == 2  # the one asked at 50% again, and one more person


def test_the_owner_off_shift_hands_the_nudge_to_someone_on_shift(tmp_path, monkeypatch, fake):
    athena, _ = world(tmp_path, monkeypatch, fake)
    update_profile(athena.db, "sam", by="test", schedule=MONDAYS, hours_enabled=True, timezone="UTC")
    tick(athena, WED + timedelta(minutes=31))
    [(to, _)] = to_people(athena)
    assert to in ("lou", "tom") and "Its owner (" in would_warn(athena)[0]["lines"][0]


def test_the_pick_spreads_the_work(tmp_path, monkeypatch, fake):
    athena, _ = world(tmp_path, monkeypatch, fake, owner=None)
    for who in ("lou", "alex"):  # only sam and tom can be picked
        update_profile(athena.db, who, by="test", schedule=MONDAYS, hours_enabled=True, timezone="UTC")
    second_case(athena, fake)
    tick(athena, WED + timedelta(minutes=31))
    assert sorted(to for to, _ in to_people(athena)) == ["sam", "tom"]  # one ticket each


def test_someone_who_never_set_a_time_zone_works_local_hours(tmp_path, monkeypatch, fake):
    athena, _ = world(tmp_path, monkeypatch, fake)
    athena.config.timezone = "Asia/Dhaka"  # UTC+6
    with athena.db.session() as s:  # an account from before round 11: hours, but no time zone of their own
        s.get(User, "tom").profile = {"schedule": WORKDAYS, "hours_enabled": True}
    tom = owner_sla._profile(athena, "tom", None)
    assert tom.timezone == "Asia/Dhaka"
    assert owner_sla.on_shift(tom, datetime(2026, 11, 18, 4, 0))  # 10:00 in Dhaka
    assert not owner_sla.on_shift(tom, datetime(2026, 11, 18, 14, 0))  # 20:00 in Dhaka (14:00 UTC, inside 9–17 UTC)
    assert owner_sla._profile(athena, "sam", None).timezone == "UTC"  # a time zone someone chose stays theirs
    assert get_profile(athena.db, "tom").timezone == "UTC"  # every other reader: as before


# ----- Take it, I'm on it, Not me ---------------------------------------------------------------------------------------


def test_take_it_assigns_in_athena_and_in_freescout(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake, owner=None)
    connect_own_freescout(athena, "sam", [1])  # sam is FreeScout user 7
    said = asyncio.run(owner_sla.take(athena, case_id, "sam"))
    assert said == "It's yours: #11." and case_of(athena, case_id).assignee == "sam"
    [put] = [r for r in fake.calls if r.method == "PUT"]
    assert put.url.path == "/api/conversations/11" and json.loads(put.content) == {"byUser": 7, "assignTo": 7}
    tick(athena, WED + timedelta(minutes=31))
    assert to_people(athena) == [("sam", ["nudge"])]
    with pytest.raises(owner_sla.SlaError, match="isn't in your inboxes"):
        asyncio.run(owner_sla.take(athena, case_id, "kim"))


def test_take_it_without_a_freescout_user_says_to_assign_there_too(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake, owner=None)
    said = asyncio.run(owner_sla.take(athena, case_id, "tom"))
    assert said.startswith("It's yours: #11. Assign it to yourself in FreeScout too")
    assert not [r for r in fake.calls if r.method == "PUT"]


def test_im_on_it_stops_nudges_to_others(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake, owner=None)
    assert owner_sla.claim(athena, case_id, "tom") == "Got it. Nobody else will be nudged about #11."
    tick(athena, WED + timedelta(minutes=31))
    tick(athena, WED + timedelta(minutes=49))
    assert to_people(athena) == [("tom", ["nudge"]), ("tom", ["nudge"])]
    [row] = owner_sla.queue(athena, athena.identity.get("lou"), WED + timedelta(minutes=50))
    assert row["holder"] == "tom" and row["claimed"] and not row["mine"]


def test_not_me_asks_the_next_person_at_once(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake, owner=None)
    tick(athena, WED + timedelta(minutes=31))
    [(first, _)] = to_people(athena)
    said = asyncio.run(owner_sla.pass_on(athena, case_id, first, WED + timedelta(minutes=32)))
    [(second, kinds)] = to_people(athena)[1:]
    assert said.startswith("OK, I asked") and second != first and kinds == ["nudge"]
    assert "Passed on to you." in would_warn(athena)[-1]["lines"][0]
    asyncio.run(owner_sla.pass_on(athena, case_id, second, WED + timedelta(minutes=33)))
    third = to_people(athena)[2][0]
    said = asyncio.run(owner_sla.pass_on(athena, case_id, third, WED + timedelta(minutes=34)))
    assert said.startswith("OK. Nobody else on that inbox is on shift") and len({first, second, third}) == 3


def test_two_people_cannot_both_take_a_ticket(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake, owner=None)
    assert asyncio.run(owner_sla.take(athena, case_id, "tom")).startswith("It's yours: #11.")
    said = asyncio.run(owner_sla.take(athena, case_id, "sam"))
    assert re.fullmatch(r"tom already took #11 \d+ min ago\.", said)
    assert owner_sla.claim(athena, case_id, "sam") == said  # I'm on it can't step over a Take it either
    assert case_of(athena, case_id).assignee == "tom" and owner_sla.claim_of(athena, case_of(athena, case_id))["user"] == "tom"
    # someone's I'm on it gives way only to a Take it from the ticket's owner or a Lead or Admin
    set_wait(athena, case_id, "sam", WED + timedelta(minutes=1))  # a new wait: the old claim is over
    assert owner_sla.claim(athena, case_id, "tom") == "Got it. Nobody else will be nudged about #11."
    assert asyncio.run(owner_sla.take(athena, case_id, "alex")).startswith("It's yours: #11.")  # an Admin
    set_wait(athena, case_id, "sam", WED + timedelta(minutes=2))
    owner_sla.claim(athena, case_id, "tom")
    assert asyncio.run(owner_sla.take(athena, case_id, "sam")).startswith("It's yours: #11.")  # its owner
    set_wait(athena, case_id, None, WED + timedelta(minutes=3))
    owner_sla.claim(athena, case_id, "tom")
    assert re.fullmatch(r"tom already took #11 \d+ min ago\.", asyncio.run(owner_sla.take(athena, case_id, "sam")))
    assert owner_sla.claim_of(athena, case_of(athena, case_id))["user"] == "tom"


def test_taking_twice_is_harmless(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake, owner=None)
    connect_own_freescout(athena, "sam", [1])
    assert asyncio.run(owner_sla.take(athena, case_id, "sam")) == "It's yours: #11."
    assert asyncio.run(owner_sla.take(athena, case_id, "sam")) == "It's yours: #11."
    assert len([r for r in fake.calls if r.method == "PUT"]) == 1  # assigned in FreeScout once
    assert owner_sla.claim(athena, case_id, "sam") == "Got it. Nobody else will be nudged about #11."
    assert owner_sla.claim_of(athena, case_of(athena, case_id))["how"] == "take"  # their Take it stands
    with athena.db.session() as s:
        taken = s.scalars(select(AuditEvent).where(AuditEvent.action.in_(("sla.taken", "sla.claimed")))).all()
    assert [a.action for a in taken] == ["sla.taken"]


def test_a_button_press_during_delivery_does_not_lose_the_count(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake, owner=None, live=True)
    other = second_case(athena, fake)
    at = WED + timedelta(minutes=31)
    everyone = owner_sla.people(athena)
    to = owner_sla.pick(everyone, case_of(athena, case_id), at, {}, {"sam", ""}, {})  # whom sam's "Not me" goes to
    told: list[str] = []

    async def dm(_athena, user_id: str, text: str, rows: Any = None) -> bool:
        await asyncio.sleep(0.01)  # the chat surface takes a moment
        told.append(user_id)
        return True

    monkeypatch.setattr(owner_sla, "send_private", dm)
    plan = owner_sla.Plan()
    plan.add(to.id, owner_sla.Item(other, "nudge", "#12 needs a look"))

    async def both() -> None:
        await asyncio.gather(owner_sla._deliver(athena, plan, {p.id: p for p in everyone}, at),
                             owner_sla.pass_on(athena, case_id, "sam", at))

    asyncio.run(both())
    assert told == [to.id, to.id]
    assert athena.db.kv_get(owner_sla.OUT_NS, to.id)["sent"] == 2


# ----- quiet when it's handled ----------------------------------------------------------------------------------------


def test_a_waiting_draft_turns_the_nudge_into_approve(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake)
    d = athena.dispatcher.create_draft(kind="reply", body="Fixed in 2.4.1.", case_id=case_id)
    tick(athena, WED + timedelta(minutes=31))
    [w] = would_warn(athena)
    assert w["to"] == "sam" and w["kinds"] == ["approve"] and w["lines"][0].startswith("Approve the draft for #11")
    with athena.db.session() as s:
        assert s.get(Draft, d.id).status == "pending"


def test_someone_drafting_in_freescout_holds_the_nudges(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake)
    conv = fake.convs[11]
    conv["threads"].append({"id": 1150, "type": "message", "state": "draft", "createdAt": stamp(WED + timedelta(minutes=5)),
                            "createdBy": {"id": 9, "type": "user", "firstName": "Tom"}, "body": "half a reply"})
    conv["updatedAt"] = fake.stamp()
    poll(athena)
    case = case_of(athena, case_id)
    assert (case.meta or {}).get("helpdesk_draft_by") == "Tom" and case.waiting_since == WED
    tick(athena, WED + timedelta(minutes=31))
    assert would_warn(athena) == []
    [row] = owner_sla.queue(athena, athena.identity.get("sam"), WED + timedelta(minutes=31))
    assert row["drafting_by"] == "Tom"


def test_waiting_on_the_customer_has_no_clock(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake)
    with athena.db.session() as s:
        s.get(Case, case_id).status = "awaiting_customer"
    tick(athena, WED + timedelta(hours=3))
    assert would_warn(athena) == []


# ----- instead of floods ---------------------------------------------------------------------------------------------------


def test_a_backlog_message_replaces_the_missed_lines(tmp_path, monkeypatch, fake):
    athena, _ = world(tmp_path, monkeypatch, fake, owner=None)
    athena.config.policy.backlog_threshold = 2
    second_case(athena, fake)
    tick(athena, WED + timedelta(minutes=61))
    kinds = dict(to_people(athena))
    assert kinds["lou"] == ["backlog"] and kinds["sam"] == ["backlog"] and "kim" not in kinds
    assert "2 tickets past target" in next(w for w in would_warn(athena) if w["to"] == "lou")["lines"][0]
    tick(athena, WED + timedelta(minutes=90))
    assert len(to_people(athena)) == len(kinds)  # at most every 2 h


def test_one_message_per_gap_merges_and_the_daily_cap_holds_the_rest(tmp_path, monkeypatch, fake):
    athena, _ = world(tmp_path, monkeypatch, fake, gap=30)
    second_case(athena, fake, owner="sam", at=WED + timedelta(minutes=10))

    def sams() -> list[list[str]]:
        return [sorted(k) for to, k in to_people(athena) if to == "sam"]

    tick(athena, WED + timedelta(minutes=31))  # #11 at 50%
    tick(athena, WED + timedelta(minutes=41))  # #12 at 50%: queued, the gap isn't over
    assert sams() == [["nudge"]]
    tick(athena, WED + timedelta(minutes=62))  # gap over: the queued nudge and #11's miss, as one message
    assert sams() == [["nudge"], ["missed", "nudge"]]
    athena.config.policy.sla_daily_cap = 2
    tick(athena, WED + timedelta(minutes=95))  # #12 missed: sam's cap for today is reached, so it waits
    assert len(sams()) == 2
    block = owner_sla.shift_block(athena, athena.identity.get("sam"), WED + timedelta(minutes=96), take_held=True)
    assert [h["kind"] for h in block["held"]] == ["missed"] and block["waiting"] == 2 and block["mine"] == 2
    assert owner_sla.shift_block(athena, athena.identity.get("sam"), WED + timedelta(minutes=96))["held"] == []


def test_preferences_only_mine_and_start_of_shift_only(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake, owner=None)
    for who, pref in (("lou", "brief"), ("sam", "mine")):
        update_profile(athena.db, who, by="test", notify={"sla": pref})
    tick(athena, WED + timedelta(minutes=31))
    assert to_people(athena) == [("tom", ["nudge"])]  # lou: start of shift only; sam: only his own; alex: an Admin
    set_wait(athena, case_id, "sam", WED + timedelta(minutes=40))
    tick(athena, WED + timedelta(minutes=71))
    assert to_people(athena)[-1] == ("sam", ["nudge"])  # his own ticket reaches him
    assert all(to != "lou" for to, _ in to_people(athena))


# ----- live, shadow, switches -----------------------------------------------------------------------------------------------


def test_live_messages_carry_the_buttons_and_the_team_digest_is_hourly(tmp_path, monkeypatch, fake):
    athena, _ = world(tmp_path, monkeypatch, fake, owner=None, live=True)
    told: list[tuple[str, str, Any]] = []
    team: list[str] = []

    async def dm(_athena, user_id: str, text: str, rows: Any = None) -> bool:
        told.append((user_id, text, rows))
        return True

    async def notify_team(text: str, **_: Any) -> None:
        team.append(text)

    monkeypatch.setattr(owner_sla, "send_private", dm)
    monkeypatch.setattr(athena.dispatcher, "notify_team", notify_team)
    tick(athena, WED + timedelta(minutes=31))
    [(_, text, rows)] = told
    assert text.startswith("SLA: #11") and [b.label for b in rows[0].buttons] == ["#11 ↗", "Take it", "I'm on it", "Not me"]
    second_case(athena, fake, at=WED + timedelta(minutes=30))
    tick(athena, WED + timedelta(minutes=61))
    tick(athena, WED + timedelta(minutes=95))  # #12 missed too, inside the hour: it waits for the next digest
    assert len(team) == 1 and team[0].startswith("SLA this hour:\n• Missed: #11")
    tick(athena, WED + timedelta(minutes=125))
    assert len(team) == 2 and "#12" in team[1]
    assert would_warn(athena) == []


def test_switched_off_feature_or_routine_sends_nothing(tmp_path, monkeypatch, fake):
    from athena import routines

    athena, case_id = world(tmp_path, monkeypatch, fake)
    athena.config.features["owner_sla"] = False
    assert tick(athena, WED + timedelta(hours=3)) is None
    athena.config.features["owner_sla"] = True
    routines.set_switches(athena, case_of(athena, case_id).product_id, {"sla_nudges": False}, by="alex")
    tick(athena, WED + timedelta(hours=3))
    assert would_warn(athena) == []


def test_the_old_one_time_team_alert_steps_aside(tmp_path, monkeypatch, fake):
    athena, _ = world(tmp_path, monkeypatch, fake)
    stats = asyncio.run(athena.supervisor.tick(now() + timedelta(days=1)))
    assert stats["sla_alerts"] == 0


# ----- late acknowledgments (D11) ------------------------------------------------------------------------------------------


def posted(fake) -> list[dict[str, Any]]:
    return [json.loads(r.content) for r in fake.calls if r.method == "POST" and r.url.path.endswith("/threads")]


def approve_ack(athena, stage: str) -> Draft:
    """The ack in the owner's name waits for a person (L3): the owner approves it, and only then is it posted."""
    with athena.db.session() as s:
        [d] = s.scalars(select(Draft).where(Draft.kind == "ack", Draft.status == "pending")).all()
    assert d.required_level == 3 and d.meta["stage"] == stage and d.meta["act_as"] == "sam"
    return asyncio.run(athena.dispatcher.approve(d.id, "sam", revision=d.revision, content_hash=d.content_hash))


def test_no_instant_ack_then_late_ack_as_the_owner_and_a_second_reply_when_overdue(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake, ack=True, live=True)  # shadow mode sends customers nothing
    assert posted(fake) == []  # nothing the moment the ticket came in
    connect_own_freescout(athena, "sam", [1])
    tick(athena, WED + timedelta(minutes=59))
    assert posted(fake) == []
    tick(athena, WED + timedelta(minutes=61))
    assert posted(fake) == []  # in sam's name, so it waits for a person
    with athena.db.session() as s:
        assert s.scalars(select(AuditEvent).where(AuditEvent.action == "sla.ack_drafted")).first().case_id == case_id
    approve_ack(athena, "late")
    [late] = posted(fake)
    assert late["user"] == 7 and "(reference #11)" in late["text"]  # as sam, with the number the customer sees
    case = case_of(athena, case_id)
    assert case.waiting_since == WED and case.first_response_at is None  # it holds the customer; it isn't an answer
    tick(athena, WED + timedelta(hours=12, minutes=1))
    approve_ack(athena, "still")
    [_, still] = posted(fake)
    assert still["user"] == 7 and "still working on your request" in still["text"]
    tick(athena, WED + timedelta(hours=14))
    assert len(posted(fake)) == 2  # once each per wait


def test_athenas_own_ack_in_freescout_does_not_end_the_wait(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake, ack=True, live=True)
    tick(athena, WED + timedelta(minutes=61))
    approve_ack(athena, "late")
    assert len(posted(fake)) == 1  # FreeScout answers with thread 9001
    conv = fake.convs[11]
    conv["threads"].append({"id": 9001, "type": "message", "state": "published", "createdAt": stamp(WED + timedelta(minutes=61)),
                            "createdBy": {"id": 4, "type": "user", "firstName": "Support"}, "body": "ack"})
    conv["updatedAt"] = fake.stamp()
    poll(athena)
    case = case_of(athena, case_id)
    assert case.waiting_since == WED and case.last_reply_by is None


def test_no_ack_when_someone_replied_or_acks_are_off(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake, ack=False)
    tick(athena, WED + timedelta(minutes=61))
    assert posted(fake) == []
    athena.config.policy.auto_acknowledge = True
    with athena.db.session() as s:
        s.get(Case, case_id).waiting_since = None  # a teammate replied
    tick(athena, WED + timedelta(hours=13))
    assert posted(fake) == []


def test_no_late_ack_while_a_teammate_is_drafting(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake, ack=True, live=True)
    with athena.db.session() as s:
        s.get(Case, case_id).meta = {"helpdesk_draft_by": "Tom"}
    tick(athena, WED + timedelta(minutes=61))
    assert posted(fake) == []
    with athena.db.session() as s:
        s.get(Case, case_id).meta = {}
    d = athena.dispatcher.create_draft(kind="reply", body="Fixed in 2.4.1.", case_id=case_id)  # an Athena draft waits
    tick(athena, WED + timedelta(hours=12, minutes=1))
    assert posted(fake) == []
    with athena.db.session() as s:
        assert s.get(Draft, d.id).status == "pending"


@pytest.mark.parametrize("why", ["owner", "rule"])
def test_no_late_ack_on_a_ticket_athena_leaves_alone(tmp_path, monkeypatch, fake, why):
    athena, case_id = world(tmp_path, monkeypatch, fake, ack=True, live=True, owner=None)
    if why == "owner":
        athena.config.policy.respect_helpdesk_owner = True
        with athena.db.session() as s:
            s.get(Case, case_id).meta = {"helpdesk_assignee": {"id": "31", "name": "Nils"}}
    else:
        athena.config.features["card_actions"] = True
        rules.add(athena, "alex", product_id=None, kind="leave_alone", text="Exports", match={"subject_contains": "export"})
    tick(athena, WED + timedelta(minutes=61))
    tick(athena, WED + timedelta(hours=13))
    assert posted(fake) == []
    with athena.db.session() as s:
        assert s.scalars(select(Draft).where(Draft.case_id == case_id, Draft.kind == "ack")).all() == []
        assert {a.case_id for a in s.scalars(select(AuditEvent).where(AuditEvent.action == "case.ack_skipped"))} == {case_id}


def test_no_late_ack_after_a_helpdesk_reply(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake, ack=True, live=True)
    conv = fake.convs[11]  # tom answered in FreeScout a moment ago; Athena's last poll hasn't seen it yet
    conv["threads"].append({"id": 1150, "type": "message", "state": "published", "createdAt": stamp(WED + timedelta(minutes=60)),
                            "createdBy": {"id": 9, "type": "user", "firstName": "Tom"}, "body": "Fixed it"})
    tick(athena, WED + timedelta(minutes=61))
    assert posted(fake) == [] and "11" in fake.reads()
    with athena.db.session() as s:
        [skipped] = s.scalars(select(AuditEvent).where(AuditEvent.action == "sla.ack_skipped")).all()
    assert skipped.case_id == case_id and skipped.detail["reason"] == "answered"


def test_a_failed_helpdesk_check_means_no_ack(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake, ack=True, live=True)
    conn = athena.connectors.get(case_of(athena, case_id).connector)

    async def down(*_: Any) -> str | None:
        raise httpx.ConnectError("FreeScout is down")

    monkeypatch.setattr(conn, "answered_since", down)
    tick(athena, WED + timedelta(minutes=61))
    assert posted(fake) == []
    with athena.db.session() as s:
        [skipped] = s.scalars(select(AuditEvent).where(AuditEvent.action == "sla.ack_skipped")).all()
    assert skipped.detail["reason"] == "helpdesk_check_failed"


def test_shadow_mode_only_audits_acknowledgments(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake, ack=True, live=False)
    tick(athena, WED + timedelta(minutes=61))
    tick(athena, WED + timedelta(hours=12, minutes=1))
    assert posted(fake) == []
    with athena.db.session() as s:
        assert not s.scalars(select(Draft).where(Draft.case_id == case_id, Draft.kind == "ack")).all()
        would = s.scalars(select(AuditEvent).where(AuditEvent.action == "sla.would_ack").order_by(AuditEvent.id)).all()
    assert [(a.case_id, a.detail["stage"]) for a in would] == [(case_id, "late"), (case_id, "still")]


# ----- what people see ------------------------------------------------------------------------------------------------------


def test_the_queue_and_the_start_of_shift_words(tmp_path, monkeypatch, fake):
    athena, first = world(tmp_path, monkeypatch, fake)
    second = second_case(athena, fake, at=WED + timedelta(minutes=40))
    rows = owner_sla.queue(athena, athena.identity.get("lou"), WED + timedelta(minutes=50))
    assert [r["id"] for r in rows] == [first, second]  # least time left first
    assert rows[0]["holder_name"] and rows[0]["link"]["label"] == "#11" and rows[1]["holder"] is None
    assert rows[0]["severity_words"] == "unrated" and rows[0]["tone"] == "warn"
    assert owner_sla.queue(athena, athena.identity.get("kim"), WED + timedelta(minutes=50)) == []  # not her inbox
    block = owner_sla.shift_block(athena, athena.identity.get("lou"), WED + timedelta(minutes=50))
    assert owner_sla.shift_words(block) == "2 waiting in your inboxes: 2 due within the hour, 1 nobody owns."


def test_the_bell_shows_mine_and_late_unowned_tickets(tmp_path, monkeypatch, fake):
    from athena import notifications

    athena, case_id = world(tmp_path, monkeypatch, fake)
    [item] = notifications._assigned(athena, athena.identity.get("sam"), WED + timedelta(minutes=50))
    assert item["tone"] == "warn" and "waiting 50 min of 1 h" in item["detail"] and item["link"]["label"] == "#11"
    set_wait(athena, case_id, None)
    [item] = notifications._assigned(athena, athena.identity.get("tom"), WED + timedelta(minutes=50))
    assert item["title"].startswith("Nobody owns this") and "take it?" in item["detail"]
    assert notifications._assigned(athena, athena.identity.get("tom"), WED + timedelta(minutes=20)) == []


def test_the_api_and_the_case_page(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake, owner=None)
    monkeypatch.setattr(owner_sla, "now", lambda: WED + timedelta(minutes=40))
    tom = signed_in(athena, "tom@example.com")
    try:
        body = tom.get("/api/sla/queue").json()
        assert body["on"] and body["rows"][0]["id"] == case_id and body["counts"]["unowned"] == 1
        page = tom.get(f"/cases/{case_id}").text
        assert "I&#39;m on it" in page and "Nobody owns it" in page
        r = tom.post(f"/api/cases/{case_id}/sla/claim")
        assert r.status_code == 200 and r.json()["said"].startswith("Got it.")
        tom.post("/api/auth/login", json={"email": "lou@example.com", "password": PW})
        assert "is on it" in tom.get(f"/cases/{case_id}").text  # now signed in as lou
        tom.post("/api/auth/login", json={"email": "kim@example.com", "password": PW})
        assert tom.post(f"/api/cases/{case_id}/sla/take").status_code in (403, 404)  # kim: not her inbox
    finally:
        tom.__exit__(None, None, None)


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
