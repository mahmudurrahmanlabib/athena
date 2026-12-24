"""One gate for "Athena leaves this ticket alone" (hands_off.py, features.card_actions): what a hold is, each way one
ends, and the places that ask before they act: the loop, the automatic first reply, and two notices that would nag."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from athena import closing, hands_off
from athena.db import AuditEvent, Case, Draft, now
from athena.events import InboundEvent
from athena.first_reply import tick as first_reply_tick
from athena.runtime import Athena
from test_first_reply import LATER, ME, sent, write
from test_first_reply import desk as first_reply_desk

from conftest import FakeClient, make_config, message_event, response, text_block

FLAG = "card_actions"


def build(tmp_path: Any, *, on: bool = True, **features: bool) -> Athena:
    return Athena(make_config(tmp_path, features={FLAG: on, **features}), client=FakeClient([]))


async def ticket(athena: Athena, n: int = 1) -> Case:
    """A customer's ticket, waiting for an answer."""
    case_id = (await athena.ingest(message_event(body="Backups fail", thread=f"t{n}", key=f"m{n}"))).case_id
    return case(athena, case_id)


def case(athena: Athena, case_id: str) -> Case:
    with athena.db.session() as s:
        return s.get(Case, case_id)


def held(athena: Athena, case_id: str, at: datetime | None = None) -> str | None:
    """Why Athena leaves this ticket alone now, asked the way every caller asks: with the case as it is."""
    return hands_off.reason(athena, case(athena, case_id), at)


def team_reply(thread: str = "t1", key: str = "fs-1", at: datetime | None = None) -> InboundEvent:
    """A teammate answered in the helpdesk (recorded without its text, at the helpdesk's own time)."""
    return InboundEvent(event_type="case.reply.sent", source="desk", idempotency_key=f"reply:{key}",
                        payload={"thread_ref": thread, "external_message_id": key, "at": (at or now()).isoformat(), "by": {"name": "Sam"}})


def audits(athena: Athena, action: str) -> list[AuditEvent]:
    with athena.db.session() as s:
        return list(s.scalars(select(AuditEvent).where(AuditEvent.action == action).order_by(AuditEvent.id)))


def flag(athena: Athena, case_id: str) -> list[Case]:
    """Something raised the ticket again (the stall watchdog, a risk flag), and the loop finds it in its queue."""
    with athena.db.session() as s:
        s.get(Case, case_id).needs_attention = True
    return [c for c in athena.attention_queue()[0] if c.id == case_id]


def flagged(athena: Athena, case_id: str) -> bool:
    return bool(case(athena, case_id).needs_attention)


def close(athena: Athena, case_id: str, **more: Any) -> None:
    """Lena closes the case, as only a person can."""
    with athena.db.session() as s:
        row = s.get(Case, case_id)
        closing.close(row, actor="lead", identity=athena.identity)
        for k, v in more.items():
            setattr(row, k, v)


# ----- a hold ------------------------------------------------------------------------------------------------------------


async def test_a_hold_is_one_entry_on_the_case_and_release_takes_it_away(tmp_path):
    athena = build(tmp_path)
    c = await ticket(athena)
    until = now() + timedelta(hours=1)
    entry = hands_off.hold(athena, c, why="snooze", by="lead", until=until)
    assert entry == athena.db.kv_get(hands_off.NS, c.id)
    assert set(entry) == {"why", "by", "at", "until", "wait", "waiting"}
    assert (entry["why"], entry["by"], entry["until"], entry["wait"]) == ("snooze", "lead", until.isoformat() + "Z", c.last_inbound_at.isoformat())
    assert entry["waiting"] is True  # the customer was waiting for an answer when it was set
    assert abs((now() - datetime.fromisoformat(entry["at"].removesuffix("Z"))).total_seconds()) < 60
    assert hands_off.hold(athena, c, why="skip", by="agent")["until"] is None  # a new hold takes the place of the old one
    assert athena.db.kv_get(hands_off.NS, c.id)["why"] == "skip"
    hands_off.release(athena, c.id)
    hands_off.release(athena, c.id)  # twice: nothing left to take away
    assert athena.db.kv_items(hands_off.NS) == {} and held(athena, c.id) is None
    with pytest.raises(ValueError):
        hands_off.hold(athena, c, why="because", by="lead")
    assert athena.db.kv_items(hands_off.NS) == {}


async def test_with_the_flag_off_no_hold_counts_and_none_is_touched(tmp_path):
    athena = build(tmp_path, on=False)
    c = await ticket(athena)
    entry = hands_off.hold(athena, c, why="skip", by="lead")
    assert held(athena, c.id) is None
    assert held(athena, c.id, at=now() + timedelta(days=8)) is None  # not let go of either: nothing here runs
    assert athena.db.kv_get(hands_off.NS, c.id) == entry
    assert [x.id for x in athena._worth_working(flag(athena, c.id))] == [c.id] and flagged(athena, c.id)
    assert audits(athena, "case.left_alone") == []


# ----- each way a skip ends ------------------------------------------------------------------------------------------------


async def test_a_skip_holds_while_the_customer_waits_for_the_answer_whatever_they_write(tmp_path):
    athena = build(tmp_path)
    athena.identity.get("lead")  # the person who said it
    c = await ticket(athena)
    hands_off.hold(athena, c, why="skip", by="lead")
    assert held(athena, c.id) == "lead said they handle this ticket themselves."
    await athena.ingest(message_event(body="Any news?", key="m2"))  # the customer writes again: the person still handles it
    await athena.ingest(message_event(body="Hello??", key="m3"))
    assert held(athena, c.id) == "lead said they handle this ticket themselves."
    assert held(athena, c.id, at=now() + timedelta(days=6, hours=23)) is not None


async def test_a_skip_ends_when_a_teammate_has_replied_in_the_helpdesk(tmp_path):
    athena = build(tmp_path)
    c = await ticket(athena)
    hands_off.hold(athena, c, why="skip", by="lead")
    await athena.ingest(team_reply())
    assert held(athena, c.id) is None and athena.db.kv_items(hands_off.NS) == {}  # over, and let go of


async def test_a_skip_has_ended_when_the_customer_writes_after_the_teams_reply(tmp_path):
    athena = build(tmp_path)
    c = await ticket(athena)
    hands_off.hold(athena, c, why="skip", by="lead")
    await athena.ingest(team_reply())
    await athena.ingest(message_event(body="Thanks. One more thing.", key="m2"))  # nobody asked in between
    assert case(athena, c.id).waiting_since is not None and held(athena, c.id) is None


async def test_a_reply_made_a_moment_before_the_skip_ends_it_too(tmp_path):
    athena = build(tmp_path)
    c = await ticket(athena)
    answered = now() - timedelta(seconds=20)  # they answered in the helpdesk, then pressed Skip before Athena had read it
    with athena.db.session() as s:
        s.get(Case, c.id).waiting_since = now() - timedelta(minutes=5)
    hands_off.hold(athena, case(athena, c.id), why="skip", by="lead")
    await athena.ingest(team_reply(at=answered))
    assert case(athena, c.id).last_outbound_at < datetime.fromisoformat(athena.db.kv_get(hands_off.NS, c.id)["at"].removesuffix("Z"))
    await athena.ingest(message_event(body="Thanks. One more thing.", key="m2"))
    assert held(athena, c.id) is None


async def test_a_skip_ends_when_an_approved_answer_went_out(tmp_path):
    athena = build(tmp_path)
    c = await ticket(athena)
    hands_off.hold(athena, c, why="skip", by="lead")
    d = athena.dispatcher.create_draft(kind="reply", body="Hi Priya, the backup ran.", case_id=c.id)
    await athena.dispatcher.approve(d.id, "lead", revision=d.revision, content_hash=d.content_hash)
    assert athena.dispatcher.get(d.id).status == "sent" and held(athena, c.id) is None


async def test_a_message_athena_sends_by_itself_does_not_end_a_skip(tmp_path):
    athena = build(tmp_path)
    c = await ticket(athena)
    hands_off.hold(athena, c, why="skip", by="lead")
    since = datetime.fromisoformat(athena.db.kv_get(hands_off.NS, c.id)["at"].removesuffix("Z"))
    ack = await athena.dispatcher.acknowledge(c.id, stage="late")  # the acknowledgment answers nothing: the wait goes on
    after = case(athena, c.id)
    assert ack.status == "sent" and after.last_outbound_at > since and after.waiting_since is not None
    assert held(athena, c.id) == "lead said they handle this ticket themselves."


async def test_a_skip_while_nobody_waits_holds_until_the_team_has_replied_since(tmp_path):
    athena = build(tmp_path)
    c = await ticket(athena)
    await athena.ingest(team_reply(key="fs-1"))  # answered: nobody waits. Later a follow-up's card is skipped
    assert case(athena, c.id).waiting_since is None
    entry = hands_off.hold(athena, case(athena, c.id), why="skip", by="lead")
    assert entry["waiting"] is False and held(athena, c.id) is not None  # not over just because nobody waits
    await athena.ingest(message_event(body="It broke again", key="m2"))  # what the customer writes does not lift it
    assert case(athena, c.id).waiting_since is not None and held(athena, c.id) is not None
    await athena.ingest(team_reply(key="fs-2"))
    assert held(athena, c.id) is None and athena.db.kv_items(hands_off.NS) == {}


async def test_a_skip_ends_when_the_case_is_closed_and_after_seven_days(tmp_path):
    athena = build(tmp_path)
    closed, old = await ticket(athena, 1), await ticket(athena, 2)
    hands_off.hold(athena, closed, why="skip", by="lead")
    hands_off.hold(athena, old, why="skip", by="lead")
    close(athena, closed.id)
    assert held(athena, closed.id) is None
    assert held(athena, old.id, at=now() + timedelta(days=7) - timedelta(minutes=1)) is not None
    assert held(athena, old.id, at=now() + timedelta(days=7, minutes=1)) is None
    assert athena.db.kv_items(hands_off.NS) == {}


# ----- each way a snooze ends ----------------------------------------------------------------------------------------------


async def test_a_snooze_holds_until_its_time(tmp_path):
    athena = build(tmp_path)
    c = await ticket(athena)
    until = datetime(2026, 12, 25, 5, 0)
    hands_off.hold(athena, c, why="snooze", by="lead", until=until)
    assert held(athena, c.id, at=until - timedelta(seconds=1)) == "lead snoozed this ticket until 2026-12-25 05:00 UTC."
    assert athena.db.kv_get(hands_off.NS, c.id) is not None
    assert held(athena, c.id, at=until) is None and athena.db.kv_items(hands_off.NS) == {}


async def test_a_snooze_ends_when_the_customer_writes_again(tmp_path):
    athena = build(tmp_path)
    c = await ticket(athena)
    with athena.db.session() as s:  # their first message a minute ago, so the next one is surely later
        s.get(Case, c.id).last_inbound_at = now() - timedelta(minutes=1)
    hands_off.hold(athena, case(athena, c.id), why="snooze", by="lead", until=now() + timedelta(hours=3))
    await athena.ingest(team_reply())  # a teammate's reply is not the customer writing
    assert held(athena, c.id) is not None
    await athena.ingest(message_event(body="It failed again", key="m2"))
    assert held(athena, c.id) is None and athena.db.kv_items(hands_off.NS) == {}


async def test_a_snooze_ends_when_the_case_is_closed(tmp_path):
    athena = build(tmp_path)
    c = await ticket(athena)
    hands_off.hold(athena, c, why="snooze", by="lead", until=now() + timedelta(hours=3))
    close(athena, c.id)
    assert held(athena, c.id) is None and athena.db.kv_items(hands_off.NS) == {}


async def test_a_hold_nobody_can_read_is_let_go(tmp_path):
    athena = build(tmp_path)
    c = await ticket(athena)
    athena.db.kv_set(hands_off.NS, c.id, {"why": "something newer", "by": "lead", "at": now().isoformat() + "Z"})
    assert held(athena, c.id) is None and athena.db.kv_items(hands_off.NS) == {}
    athena.db.kv_set(hands_off.NS, c.id, {"why": "snooze", "by": "lead", "at": "soon", "until": "later"})
    assert held(athena, c.id) is None and athena.db.kv_items(hands_off.NS) == {}
    for junk in ({"why": ["skip"], "by": "lead"}, ["skip"], "skip"):
        athena.db.kv_set(hands_off.NS, c.id, junk)
        assert held(athena, c.id) is None and athena.db.kv_items(hands_off.NS) == {}


# ----- the loop -----------------------------------------------------------------------------------------------------------


async def test_a_held_ticket_leaves_the_queue_with_one_audit_row_for_the_hold(tmp_path):
    athena = build(tmp_path)
    c, other = await ticket(athena, 1), await ticket(athena, 2)
    hands_off.hold(athena, c, why="skip", by="lead")
    assert [x.id for x in athena._worth_working(athena.attention_queue()[0])] == [other.id]
    assert not flagged(athena, c.id) and flagged(athena, other.id)
    assert athena._worth_working(flag(athena, c.id)) == []  # raised again on a later tick: off again, and not written twice
    assert athena._worth_working(flag(athena, c.id)) == []
    (row,) = audits(athena, "case.left_alone")
    assert (row.actor, row.case_id, row.detail) == ("athena", c.id, {"why": "skip", "by": "lead",
                                                                    "reason": "lead said they handle this ticket themselves."})
    assert athena.db.kv_get(hands_off.NS, c.id)["told"]

    hands_off.hold(athena, case(athena, c.id), why="snooze", by="agent", until=now() + timedelta(hours=1))  # another hold: its own row
    assert athena._worth_working(flag(athena, c.id)) == []
    assert [a.detail["why"] for a in audits(athena, "case.left_alone")] == ["skip", "snooze"]
    hands_off.release(athena, c.id)
    assert [x.id for x in athena._worth_working(flag(athena, c.id))] == [c.id] and flagged(athena, c.id)


async def test_a_closed_cases_last_learning_pass_is_not_held_back(tmp_path):
    athena = build(tmp_path)
    c = await ticket(athena)
    hands_off.hold(athena, c, why="snooze", by="lead", until=now() + timedelta(hours=3))
    close(athena, c.id, meta={**(c.meta or {}), "learning_pending": True}, needs_attention=True)
    assert [x.id for x in athena._worth_working(athena.attention_queue()[0])] == [c.id] and flagged(athena, c.id)


async def test_a_person_who_asks_for_a_draft_themselves_is_not_stopped_by_a_hold(tmp_path):
    athena = Athena(make_config(tmp_path, features={FLAG: True}), client=FakeClient([response(text_block("I wrote nothing."))]))
    c = await ticket(athena)
    hands_off.hold(athena, c, why="skip", by="lead")
    assert athena.queue_case(c.id, "agent")["queued"] is True  # "Draft a reply" in the console
    await asyncio.gather(*list(athena._tasks.values()))
    assert len(athena.brain.provider.client.requests) == 1
    assert held(athena, c.id) is not None  # and the hold stands: the loop still leaves the ticket alone


# ----- the automatic first reply -------------------------------------------------------------------------------------------


async def test_a_held_ticket_gets_no_automatic_first_reply_and_another_still_does(tmp_path):
    athena = await first_reply_desk(tmp_path, card_actions=True)
    held_id, free_id = await write(athena, 1), await write(athena, 2)
    hands_off.hold(athena, case(athena, held_id), why="skip", by=ME)
    assert await first_reply_tick(athena, now() + LATER) == {"taken": 1, "sent": 1}
    (d,) = sent(athena)
    assert d.kind == "ack" and case(athena, free_id).assignee == ME
    with athena.db.session() as s:
        assert [x.case_id for x in s.scalars(select(Draft))] == [free_id]
    assert case(athena, held_id).assignee is None  # not taken either: it was left before anything was done about it
    (row,) = audits(athena, "first_reply.left_alone")
    assert row.case_id == held_id and row.detail["why"] == f"{ME} said they handle this ticket themselves."
    hands_off.release(athena, held_id)
    assert (await first_reply_tick(athena, now() + LATER))["sent"] == 0 and len(sent(athena)) == 1  # decided once, as every case is


async def test_with_the_flag_off_a_ticket_with_a_hold_is_greeted_like_any_other(tmp_path):
    athena = await first_reply_desk(tmp_path)
    cid = await write(athena)
    hands_off.hold(athena, case(athena, cid), why="skip", by=ME)
    assert await first_reply_tick(athena, now() + LATER) == {"taken": 1, "sent": 1}
    assert audits(athena, "first_reply.left_alone") == []


# ----- two notices that would undo a snooze ----------------------------------------------------------------------------------


def notices(athena: Athena) -> list[str]:
    return [text for text, _ in athena.connectors.get("desk").notices]


async def waiting_draft(athena: Athena, n: int) -> Case:
    c = await ticket(athena, n)
    athena.dispatcher.create_draft(kind="reply", body="Hi Priya, the backup ran.", case_id=c.id)
    return c


def told_about(athena: Athena, words: str, *cases: Case) -> set[str]:
    """Which of these cases a notice with these words names."""
    said = [t for t in notices(athena) if words in t]
    return {c.id for c in cases if any(c.id in t for t in said)}


@pytest.mark.parametrize("on", [True, False])
async def test_the_daily_draft_is_waiting_notice_is_held_back_for_a_snoozed_ticket(tmp_path, on):
    athena = build(tmp_path, on=on)
    snoozed, plain = await waiting_draft(athena, 1), await waiting_draft(athena, 2)
    morning = (now() + timedelta(days=2)).replace(hour=1, minute=0, second=0, microsecond=0)  # a day and more without a decision
    hands_off.hold(athena, snoozed, why="snooze", by="lead", until=morning + timedelta(hours=1))
    assert (await athena.supervisor.tick(at=morning))["stalled"] == (1 if on else 2)
    assert told_about(athena, "A draft is waiting", snoozed, plain) == ({plain.id} if on else {snoozed.id, plain.id})
    # Later that day the snooze is over. Its card comes back by itself: the day's notice is not sent on top of it.
    assert (await athena.supervisor.tick(at=morning + timedelta(hours=2)))["stalled"] == 0
    assert (await athena.supervisor.tick(at=morning + timedelta(days=1)))["stalled"] == 2  # the next day, like any waiting draft


@pytest.mark.parametrize("on", [True, False])
async def test_a_held_ticket_is_flagged_for_its_long_wait_and_left_out_of_the_notice(tmp_path, on):
    athena = build(tmp_path, on=on, risk_flags=True)
    athena.config.risk_flags.long_wait_hours = 8
    snoozed, plain = await ticket(athena, 1), await ticket(athena, 2)
    later = now() + timedelta(hours=9)
    hands_off.hold(athena, snoozed, why="snooze", by="lead", until=later + timedelta(hours=1))
    stats = await athena.riskflags.tick(later)
    assert stats["waits"] == (1 if on else 2)
    assert [t for t in notices(athena) if "waited more than" in t] == [f"{1 if on else 2} ticket(s) have waited more than 8h for a reply."]
    assert [{f.type for f in athena.riskflags.active(c.id)} for c in (snoozed, plain)] == [{"at_risk"}] * 2  # the badge: either way


@pytest.mark.parametrize("on", [True, False])
async def test_when_every_long_wait_is_held_there_is_no_notice(tmp_path, on):
    athena = build(tmp_path, on=on, risk_flags=True)
    athena.config.risk_flags.long_wait_hours = 8
    c = await ticket(athena)
    hands_off.hold(athena, c, why="skip", by="lead")
    await athena.riskflags.tick(now() + timedelta(hours=9))
    assert bool([t for t in notices(athena) if "waited more than" in t]) is not on
    assert {f.type for f in athena.riskflags.active(c.id)} == {"at_risk"}
