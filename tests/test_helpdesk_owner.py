"""The helpdesk's owner, when Athena does not know them (hands_off.follow_owner, policy.respect_helpdesk_owner)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from athena import assign, autosend, hands_off, rules
from athena.connectors.freescout import status_event
from athena.db import Case, Draft, now
from athena.events import InboundEvent
from athena.first_reply import tick as first_reply_tick
from athena.runtime import Athena
from test_card_actions import planned
from test_cards import CHECKED, lets_athena_send, reply
from test_first_reply import LATER, sent, write
from test_first_reply import desk as first_reply_desk
from test_hands_off import audits, case, flag, held, ticket

from conftest import FakeClient, make_config, message_event

NILS = {"external_user_id": "31", "name": "Nils Berg", "email": "nils@example.com"}
OWNER = {"id": "31", "name": "Nils Berg"}
SAYS = "The helpdesk says Nils Berg owns this ticket."


def build(tmp_path: Any, *, respect: bool = True, on: bool = True) -> Athena:
    athena = Athena(make_config(tmp_path, features={"card_actions": on}), client=FakeClient([]))
    athena.config.policy.respect_helpdesk_owner = respect
    athena.config.reviewers[0].email = "lead@example.com"
    athena.connectors.get("desk").settings["user_id"] = 7  # Athena's own helpdesk user
    return athena


async def assigned(athena: Athena, to: dict[str, Any] | None, thread: str = "t1", key: str = "s1", **more: Any) -> None:
    await athena.ingest(InboundEvent(event_type="case.status.changed", source="desk", idempotency_key=key,
                                     payload={"thread_ref": thread, "status": "active", "assignee": to, **more}))


def draft(athena: Athena, case_id: str) -> Draft:
    return athena.dispatcher.create_draft(kind="reply", body="Hi Priya, it is fixed.", case_id=case_id)


@pytest.mark.parametrize("then", [{"external_user_id": "9", "name": "Lena", "email": "lead@example.com"},
                                  {"external_user_id": "7", "name": "Athena", "email": None}, None])
async def test_an_unknown_owner_is_recorded_and_forgotten_with_nothing_else_changed_while_the_setting_is_off(tmp_path, then):
    athena = build(tmp_path, respect=False)
    c = await ticket(athena)
    with athena.db.session() as s:
        s.get(Case, c.id).assignee = "agent"
    d = draft(athena, c.id)
    before = case(athena, c.id)
    await assigned(athena, NILS)
    after = case(athena, c.id)
    assert after.meta["helpdesk_assignee"] == OWNER and held(athena, c.id) is None
    assert (after.assignee, after.last_activity_at, after.needs_attention) == ("agent", before.last_activity_at, before.needs_attention)
    assert athena.dispatcher.get(d.id).status == "pending" and audits(athena, "case.left_to_helpdesk_owner") == []
    assert [x.id for x in athena._worth_working(flag(athena, c.id))] == [c.id]
    await assigned(athena, then, key="s2")
    assert "helpdesk_assignee" not in case(athena, c.id).meta


async def test_a_status_that_does_not_name_an_owner_leaves_the_record(tmp_path):
    athena = build(tmp_path)
    c = await ticket(athena)
    await assigned(athena, NILS)
    await athena.ingest(InboundEvent(event_type="case.status.changed", source="desk", idempotency_key="s2",
                                     payload={"thread_ref": "t1", "status": "active"}))
    assert case(athena, c.id).meta["helpdesk_assignee"] == OWNER


@pytest.mark.parametrize("on", [True, False])
async def test_with_the_setting_on_the_ticket_is_left_to_its_owner_until_it_is_handed_back(tmp_path, on):
    athena = build(tmp_path, on=on)
    c = await ticket(athena)
    with athena.db.session() as s:
        s.get(Case, c.id).assignee = "agent"
    d = draft(athena, c.id)
    note = athena.dispatcher.create_draft(kind="dev_issue", body="Backups fail", case_id=c.id)  # not for the customer
    await assigned(athena, NILS)
    assert case(athena, c.id).assignee is None and athena.dispatcher.get(note.id).status == "pending"
    gone = athena.dispatcher.get(d.id)
    assert gone.status == "superseded" and (gone.meta["withdrawn"]["code"], gone.meta["withdrawn"]["reason"]) == (
        "reassigned", "The helpdesk assigned this to Nils Berg")
    (row,) = audits(athena, "case.left_to_helpdesk_owner")
    assert row.detail == {"owner": OWNER, "assignee_was": "agent", "withdrawn": 1} and len(audits(athena, "draft.withdrawn")) == 1

    assert held(athena, c.id) == SAYS and held(athena, c.id, at=now() + timedelta(days=30)) == SAYS  # no seven days here
    assert athena._worth_working(flag(athena, c.id)) == [] and athena._worth_working(flag(athena, c.id)) == []
    assert [a.detail["reason"] for a in audits(athena, "case.left_alone")] == [SAYS]

    asked_for = draft(athena, c.id)  # someone asked for a draft all the same: the same owner reported again leaves it
    await assigned(athena, NILS, key="s2", number=5)
    assert athena.dispatcher.get(asked_for.id).status == "pending"

    await assigned(athena, None, key="s3")
    assert held(athena, c.id) is None and case(athena, c.id).needs_attention
    assert [x.id for x in athena._worth_working(athena.attention_queue()[0])] == [c.id]


async def test_a_ticket_assigned_to_athenas_own_helpdesk_user_is_worked_as_before(tmp_path):
    athena = build(tmp_path)
    c = await ticket(athena)
    d = draft(athena, c.id)
    await assigned(athena, {"external_user_id": "7", "name": "Athena", "email": None})
    assert held(athena, c.id) is None and athena.dispatcher.get(d.id).status == "pending"
    assert [x.id for x in athena._worth_working(flag(athena, c.id))] == [c.id]


async def test_the_automatic_first_reply_neither_takes_nor_answers_it(tmp_path):
    athena = await first_reply_desk(tmp_path)
    athena.config.policy.respect_helpdesk_owner = True
    case_id = await write(athena)
    await assigned(athena, NILS)
    assert await first_reply_tick(athena, now() + LATER) == {"taken": 0, "sent": 0}
    assert sent(athena) == [] and case(athena, case_id).assignee is None


async def test_a_scheduled_send_of_a_withdrawn_draft_does_not_go(tmp_path):
    athena, _, _, case_id = await lets_athena_send(tmp_path)
    athena.config.policy.respect_helpdesk_owner = True
    d = await reply(athena, case_id, confidence=0.9, meta=CHECKED)
    assert planned(athena, d).status == "scheduled"
    await assigned(athena, NILS)
    await athena.supervisor.autosend.tick(now() + autosend.DELAY + timedelta(seconds=1))
    assert planned(athena, d).status == "skipped" and athena.connectors.get("desk").sent == []


async def test_athena_never_assigns_such_a_ticket_to_someone_else(tmp_path, monkeypatch):
    athena = build(tmp_path)
    athena.config.policy.auto_assign = "assign"
    c = await ticket(athena)
    other = (await athena.ingest(message_event(body="Hello", thread="t2", key="m2"))).case_id
    await assigned(athena, NILS)
    monkeypatch.setattr(assign.owner_sla, "people", lambda *a: [athena.identity.get("agent")])
    looked: list[str] = []
    monkeypatch.setattr(assign.owner_sla, "pick", lambda people, case, *a, **k: looked.append(case.id))
    await assign.tick(athena)
    assert set(looked) == {other} and hands_off.owner_of(case(athena, c.id)) == OWNER


def told(state: dict[str, str], owner: dict[str, Any] | None) -> InboundEvent | None:
    """What the FreeScout connector itself reports for this conversation, without the waiting time (no turns here)."""
    ev = status_event("desk", {"id": "t1", "status": "active", "number": 5, "assignee": owner}, [], state)
    if ev is not None:
        ev.payload.pop("waiting_since")
    return ev


async def test_a_ticket_that_returns_to_an_owner_it_had_before_is_followed_each_time(tmp_path):
    athena = build(tmp_path)
    c = await ticket(athena)
    nils, lena = {"id": 31, "firstName": "Nils", "email": "nils@example.com"}, {"id": 9, "firstName": "Lena", "email": "lead@example.com"}
    state: dict[str, str] = {}
    for owner, theirs in [(None, False), (nils, True), (None, False), (nils, True), (lena, False), (nils, True), (None, False)]:
        before = dict(state)
        d = draft(athena, c.id)
        ev = told(state, owner)
        assert ev is not None and not (await athena.ingest(ev)).deduped
        assert (held(athena, c.id) is not None) is theirs
        assert athena.dispatcher.get(d.id).status == ("superseded" if theirs else "pending")
        assert told(state, owner) is None  # nothing changed since
        again = told(before, owner)  # the same change read twice (a webhook and a poll) is still one event
        assert again is not None and (await athena.ingest(again)).deduped


def test_a_status_remembered_before_the_update_is_not_reported_again():
    state: dict[str, str] = {}
    first = told(state, None)
    assert first is not None and first.idempotency_key == f"status:t1:{state['t1']}" and ":" not in state["t1"]
    assert told(state, None) is None


async def test_an_owner_the_connector_calls_its_own_is_athena_herself(tmp_path):
    athena = build(tmp_path)
    athena.connectors.get("desk").settings.pop("user_id")
    c = await ticket(athena)
    d = draft(athena, c.id)
    await assigned(athena, {"external_user_id": "11", "name": "Mina Cole", "email": None, "own": True})
    assert held(athena, c.id) is None and hands_off.owner_of(case(athena, c.id)) is None
    assert athena.dispatcher.get(d.id).status == "pending"


async def test_a_new_ticket_a_rule_leaves_alone_is_not_acknowledged(tmp_path):
    athena = build(tmp_path)
    athena.config.policy.auto_acknowledge = True
    athena.config.reviewers[0].max_level = 5  # stands in for an Admin
    rules.add(athena, "lead", product_id=None, kind="leave_alone", text="Partner mail", match={"subject_contains": "partner"})
    left = (await athena.ingest(message_event(subject="Partner news", thread="t1", key="m1"))).case_id
    assert athena.connectors.get("desk").sent == []
    assert [a.case_id for a in audits(athena, "case.ack_skipped")] == [left]
    await athena.ingest(message_event(subject="Backups fail", thread="t2", key="m2", customer={"email": "sam@example.com"}))
    assert len(athena.connectors.get("desk").sent) == 1


async def test_an_owner_whose_email_nobody_knows_may_be_a_teammate_so_nothing_changes(tmp_path):
    athena = build(tmp_path)
    c = await ticket(athena)
    with athena.db.session() as s:
        s.get(Case, c.id).assignee = "agent"
    d = draft(athena, c.id)
    nobody = {"external_user_id": "31", "name": "Nils"}  # freescout-mcp gives no email, and no user list was read
    await assigned(athena, nobody)
    assert hands_off.owner_of(case(athena, c.id))["id"] == "31"
    assert case(athena, c.id).assignee == "agent" and athena.dispatcher.get(d.id).status == "pending"
    assert held(athena, c.id) is None and [x.id for x in athena._worth_working(flag(athena, c.id))] == [c.id]

    # The user list is read later and names a teammate: still nothing. It names a stranger: the ticket is theirs.
    athena.db.kv_set("connections", "freescout:desk", {"users": {"31": {"name": "Lena", "email": "lead@example.com"}}})
    assert held(athena, c.id) is None
    athena.db.kv_set("connections", "freescout:desk", {"users": {"31": {"name": "Nils", "email": "nils@example.com"}}})
    assert held(athena, c.id) == "The helpdesk says Nils owns this ticket."
    await assigned(athena, nobody, key="s2", number=5)
    assert case(athena, c.id).assignee is None and athena.dispatcher.get(d.id).status == "superseded"
