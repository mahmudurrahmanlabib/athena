"""The More menu's "No reply needed" and "Assign to" (features.card_actions, card_actions.py). Slack as in test_slack.py;
FreeScout's API is faked at the HTTP level."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from athena import autosend, card_actions, cards, hands_off, no_reply, owner_sla
from athena.config import ConnectorConfig
from athena.connectors.base import ConnectorSet
from athena.db import Case, Draft, Outbound, now
from athena.db_autosend import AutoSend
from athena.events import InboundEvent
from athena.identity import CLI
from athena.runtime import Athena
from athena.tooling import ToolContext
from test_card_actions import audits, case, line_of, planned, press, squad, status, whispers
from test_cards import buttons, desk, key
from test_no_reply_needed import Recorder, later, proposal, propose
from test_slack import FakeSlack, choose, click, draft_on_case, rows_of, said, send, within_slacks_limits

from conftest import message_event

CLOSE_IT, BACK, FORM = card_actions.CLOSE_IT, card_actions.BACK, card_actions.ASSIGN_FORM
USERS = {"7": {"name": "Rafi Ahmed", "email": "rafi@example.com"}, "8": {"name": "Tom Team", "email": "tom@example.com"}}


async def ticket(tmp_path: Any, *, status_code: int = 200, **features: bool) -> tuple[Athena, Any, FakeSlack, Recorder, str, Draft]:
    """A FreeScout ticket with a waiting reply and its Slack card. Tom Team works it too, and his FreeScout user is known by email."""
    athena, bot, fake = desk(tmp_path, features={"accounts": True, "team_scope": True, **features})
    cfg = ConnectorConfig(type="freescout", name="freescout", url="https://help.example.com", api_key="fs-key", user_id=4)
    conn = ConnectorSet([cfg], athena.ctx).get("freescout")
    athena.connectors.add(conn)
    helpdesk = Recorder(status_code)
    conn._http = httpx.AsyncClient(transport=httpx.MockTransport(helpdesk))
    athena.db.kv_set("connections", "freescout:freescout", {"users": USERS})
    athena.accounts.create(email="tom@example.com", role="lead", name="Tom Team", by=CLI)  # works every inbox
    case_id = (await athena.ingest(InboundEvent(event_type="case.message.received", source="freescout", idempotency_key="m1", payload={
        "thread_ref": "123", "subject": "Backups", "body": "Thanks, I got the video.",
        "customer": {"name": "Priya", "email": "priya@example.com"}}))).case_id
    d = await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="reply", body="Hi Priya, glad it helped.", case_id=case_id))
    return athena, bot, fake, helpdesk, case_id, d


def tom(athena: Athena) -> str:
    return athena.identity.find_by_email("tom@example.com").id


def menu(card: dict[str, Any]) -> dict[str, list[str]]:
    (more,) = [e for row in rows_of(card["blocks"]) for e in row if e.get("action_id") == card_actions.MORE]
    return {g["label"]["text"]: [o["text"]["text"] for o in g["options"]] for g in more["option_groups"]}


async def save(bot: Any, by: str, callback: str, d: Draft, **values: str) -> Any:
    """Send in a form, as Slack does."""
    fields = {name: {name: {"selected_option": {"value": v}} if name in ("user", "then") else {"value": v}} for name, v in values.items()}
    meta = {"key": key(d), "channel": "CSUP", "ts": "100.0002", "thread": "100.0001"}
    return await send(bot, form={"payload": json.dumps({"type": "view_submission", "user": {"id": by}, "view": {
        "callback_id": callback, "private_metadata": json.dumps(meta), "state": {"values": fields}}})})


async def close(bot: Any, d: Draft, choice: str = "close_spam", user: str = "ULEAD") -> None:
    await choose(bot, user, choice, key(d))
    await click(bot, user, CLOSE_IT, f"{choice}|{key(d)}")


# ----- the menu ------------------------------------------------------------------------------------------------------------


async def test_the_more_menu_has_its_four_groups_within_slacks_limits(tmp_path):
    athena, bot, fake, _, case_id, d = await ticket(tmp_path)
    for n in range(12):
        athena.accounts.create(email=f"p{n}@example.com", role="lead", name=f"Person {n:02} " + "x" * 80, by=CLI)
    await cards.announce(athena, d)
    card = fake.of("chat.postMessage")[-1]
    within_slacks_limits(card["blocks"])
    groups = menu(card)
    assert list(groups) == ["Snooze", "No reply needed", "Assign to", "Teach a rule"]
    assert groups["No reply needed"] == ["Close: spam", "Close: merged or duplicate", "Close: nothing to answer", "Leave open, no reply"]
    named = groups["Assign to"][:-1]
    assert named[0] == "Assign to me" and len(named) == 8 and groups["Assign to"][-1] == "Someone else in FreeScout…"


async def test_a_ticket_outside_freescout_offers_nobody_there(tmp_path):
    athena, bot, fake = desk(tmp_path, features={"accounts": True})
    await draft_on_case(athena)
    assert all("Assign" in words for words in menu(fake.of("chat.postMessage")[-1]).get("Assign to", []))


# ----- Close without a reply -------------------------------------------------------------------------------------------------


async def test_a_close_choice_closes_nothing_and_asks_and_cancel_brings_the_card_back(tmp_path):
    athena, bot, fake, helpdesk, case_id, d = await ticket(tmp_path)
    await choose(bot, "ULEAD", "close_spam", key(d))
    asked = fake.of("chat.update")[-1]
    assert line_of(asked).startswith("Close ") and "without a reply?" in line_of(asked)
    assert [(said(b), b["value"]) for b in buttons(asked)] == [("Close it", f"close_spam|{key(d)}"), ("Cancel", key(d))]
    assert helpdesk.made() == [] and case(athena, case_id).status != "closed" and status(athena, d) == "pending"
    assert await cards.settle(athena) == 0  # the question stays until it is answered
    await click(bot, "ULEAD", BACK, key(d))
    assert said(buttons(fake.of("chat.update")[-1])[0]) == "Approve"


@pytest.mark.parametrize("choice, category, words", [("close_spam", "spam", "spam"), ("close_duplicate", "duplicate", "merged or duplicate"),
                                                     ("close_nothing", "customer_ended", "nothing to answer")])
async def test_close_it_closes_the_conversation_as_that_person_and_sends_nothing(tmp_path, choice, category, words):
    athena, bot, fake, helpdesk, case_id, d = await ticket(tmp_path)
    await close(bot, d, choice)
    (made,) = helpdesk.made()
    assert made[0] == "PUT" and made[1].endswith("/123") and made[2]["status"] == "closed"
    now_closed = case(athena, case_id)
    assert now_closed.status == "closed" and (now_closed.meta["no_reply"]["category"], now_closed.meta["no_reply"]["by"]) == (category, "lead")
    line = f"Closed by Lena Lead without a reply: {words}."
    assert line_of(fake.of("chat.update")[-1]) == line and buttons(fake.of("chat.update")[-1]) == []
    assert status(athena, d) == "superseded" and proposal(athena, case_id).status == "sent"
    (row,) = audits(athena, "case.no_reply_closed")
    assert (row.actor, row.detail["category"], row.detail["via"]) == ("lead", category, "slack")
    assert category in no_reply.CATEGORY_WORDS and no_reply.CATEGORY_WORDS[category] in no_reply.title(category)
    updates = len(fake.of("chat.update"))
    await click(bot, "ULEAD", CLOSE_IT, f"{choice}|{key(d)}")  # delivered twice
    assert len(helpdesk.made()) == 1 and len(audits(athena, "case.no_reply_closed")) == 1
    assert len(fake.of("chat.update")) == updates and whispers(fake) == []


async def test_a_proposal_that_already_waits_is_the_one_approved(tmp_path):
    athena, bot, fake, helpdesk, case_id, d = await ticket(tmp_path, no_reply_needed=True)
    await propose(athena, case_id, "marketing")
    waits = proposal(athena, case_id)
    await close(bot, d)
    assert proposal(athena, case_id).id == waits.id and status(athena, waits) == "sent"
    assert case(athena, case_id).meta["no_reply"]["category"] == "spam"


@pytest.mark.parametrize("who, why", [("customer", "the customer wrote again in FreeScout"), ("user", "someone replied in FreeScout"),
                                      ("down", "couldn't check freescout")])
async def test_a_close_is_refused_when_something_happened_since_the_card_was_posted(tmp_path, who, why):
    athena, bot, fake, helpdesk, case_id, d = await ticket(tmp_path)
    with athena.db.session() as s:  # the card is an hour old, and the helpdesk's news of half an hour ago is not read yet
        s.get(Draft, d.id).created_at = now() - timedelta(hours=1)
        s.get(Case, case_id).last_inbound_at = now() - timedelta(hours=2)
    if who == "down":
        helpdesk.read_status = 500
    else:
        helpdesk.read = {"id": 123, "status": "active", "_embedded": {"threads": [
            {"id": 9, "type": "customer" if who == "customer" else "message", "createdAt": later(-1800), "body": "One more thing",
             "createdBy": {"type": who, "id": 5}}]}}
    await close(bot, d)
    assert helpdesk.made() == [] and case(athena, case_id).status != "closed" and status(athena, d) == "pending"
    assert whispers(fake)[-1].startswith("Not closed: ") and why in whispers(fake)[-1]
    assert said(buttons(fake.of("chat.update")[-1])[0]) == "Approve" and audits(athena, "case.no_reply_closed") == []


async def test_the_model_is_still_offered_the_categories_it_always_was(tmp_path):
    athena, *_ = await ticket(tmp_path, no_reply_needed=True)
    offered = athena.toolbox.tools["propose_no_reply"].input_schema["properties"]["category"]["enum"]
    assert offered == ["spam", "marketing", "bounce", "auto_reply", "customer_ended"]
    out = await athena.toolbox.call("propose_no_reply", {"case_id": "case_x", "category": "duplicate", "reason": "r"}, ToolContext(origin="proactive"))
    assert out.is_error


async def test_the_cards_alone_give_the_model_no_way_to_propose_or_close(tmp_path):
    athena, *_ = await ticket(tmp_path)
    assert "propose_no_reply" not in athena.toolbox.tools
    assert "close_without_reply" not in {t["name"] for t in athena.toolbox.definitions()}
    assert (await athena.toolbox.call("close_without_reply", {"case_id": "case_x"}, ToolContext(origin="proactive"))).is_error


# ----- Leave open ------------------------------------------------------------------------------------------------------------


async def test_leave_open_marks_the_ticket_and_athena_leaves_it_alone_until_the_customer_writes(tmp_path):
    athena, bot, fake, helpdesk, case_id, d = await ticket(tmp_path)
    await choose(bot, "ULEAD", "leave_open", key(d))
    left = case(athena, case_id)
    assert left.status != "closed" and "no_reply" in left.meta["marks"] and status(athena, d) == "superseded" and helpdesk.made() == []
    assert line_of(fake.of("chat.update")[-1]) == "No reply needed, marked by Lena Lead. The ticket stays open."
    await choose(bot, "ULEAD", "leave_open", key(d))
    assert len(audits(athena, "case.no_reply_marked")) == 1 and whispers(fake) == []
    with athena.db.session() as s:
        s.get(Case, case_id).needs_attention = True
    assert athena._worth_working([case(athena, case_id)]) == []
    await athena.ingest(InboundEvent(event_type="case.message.received", source="freescout", idempotency_key="m2",
                                     payload={"thread_ref": "123", "body": "It broke again"}))
    again = case(athena, case_id)
    assert again.meta["marks"] == {} and hands_off.reason(athena, again) is None and [c.id for c in athena._worth_working([again])] == [case_id]


# ----- Assign ----------------------------------------------------------------------------------------------------------------


async def test_assign_to_a_teammate_does_what_the_console_does_and_tells_them(tmp_path, monkeypatch):
    athena, bot, fake, helpdesk, case_id, d = await ticket(tmp_path)
    told: list[tuple[str, str]] = []

    async def dm(_: Any, user: str, text: str, rows: Any = None) -> bool:
        told.append((user, text))
        return True

    monkeypatch.setattr(owner_sla, "send_private", dm)
    await choose(bot, "ULEAD", f"assign:{tom(athena)}", key(d))
    assert case(athena, case_id).assignee == tom(athena) and status(athena, d) == "pending"
    assert helpdesk.made() == [("PUT", "/api/conversations/123", {"byUser": 8, "assignTo": 8})]
    (row,) = audits(athena, "case.assigned")
    assert (row.actor, row.detail) == ("lead", {"to": tom(athena)}) and len(audits(athena, "sla.taken")) == 1  # as the console's
    ((who, text),) = told
    assert who == tom(athena) and text.startswith("Lena Lead assigned you ") and f"/drafts/{d.id}" in text
    update = fake.of("chat.update")[-1]
    assert line_of(update) == "Assigned to Tom Team by Lena Lead. The draft waits for them."
    assert hands_off.held(athena, case(athena, case_id)) is None
    await choose(bot, "ULEAD", f"assign:{tom(athena)}", key(d))
    assert len(told) == 1 and len(helpdesk.made()) == 1 and len(audits(athena, "case.assigned")) == 1
    (shown,) = buttons(update)
    await click(bot, "ULEAD", shown["action_id"], shown["value"])  # the draft still waits, and the card can come back
    assert said(buttons(fake.of("chat.update")[-1])[0]) == "Approve"


async def test_assigning_a_ticket_someone_else_took_is_refused_and_told(tmp_path):
    athena, bot, fake, helpdesk, case_id, d = await ticket(tmp_path)
    await owner_sla.take(athena, case_id, tom(athena))
    await choose(bot, "ULEAD", "assign:me", key(d))
    assert case(athena, case_id).assignee == tom(athena) and "Tom Team already took" in whispers(fake)[-1]
    assert audits(athena, "case.assigned") == [] and fake.of("chat.update") == []


async def test_someone_else_in_freescout_gets_the_ticket_and_athena_leaves_it_to_them(tmp_path):
    athena, bot, fake, helpdesk, case_id, d = await ticket(tmp_path)
    await choose(bot, "ULEAD", "assign_else", key(d))
    (view,) = [v["view"] for v in fake.of("views.open")]
    (field,) = view["blocks"]
    assert [o["text"]["text"] for o in field["element"]["options"]] == ["Rafi Ahmed"]  # Tom is in the menu by name
    await save(bot, "ULEAD", FORM, d, user="7")
    given = case(athena, case_id)
    assert helpdesk.made() == [("PUT", "/api/conversations/123", {"byUser": 7, "assignTo": 7})]
    assert (given.meta["helpdesk_assignee"]["id"], given.meta["helpdesk_assignee"]["name"], given.assignee) == ("7", "Rafi Ahmed", None)
    assert status(athena, d) == "superseded"
    assert athena.dispatcher.get(d.id).meta["withdrawn"]["reason"] == "Assigned to Rafi Ahmed in FreeScout"
    assert line_of(fake.of("chat.update")[-1]) == "Assigned to Rafi Ahmed in FreeScout by Lena Lead. Athena leaves it to them."
    (row,) = audits(athena, "case.assigned")
    assert (row.detail["to"], row.detail["in_helpdesk"]) == ("Rafi Ahmed", True)
    await save(bot, "ULEAD", FORM, d, user="7")
    assert len(helpdesk.made()) == 1 and len(audits(athena, "case.assigned")) == 1 and whispers(fake) == []

    assert hands_off.reason(athena, case(athena, case_id)) == "Lena Lead assigned this ticket to someone else in the helpdesk."

    async def owned_by(user: Any, n: int) -> None:
        await athena.ingest(InboundEvent(event_type="case.status.changed", source="freescout", idempotency_key=f"s{n}",
                                         payload={"thread_ref": "123", "status": "active", "assignee": user}))

    await owned_by({"external_user_id": "7", "name": "Rafi Ahmed"}, 1)
    assert hands_off.held(athena, case(athena, case_id)) is not None
    assert hands_off.held(athena, case(athena, case_id), now() + timedelta(days=8)) is None  # not for ever
    await owned_by(None, 2)
    assert "helpdesk_assignee" not in case(athena, case_id).meta and hands_off.held(athena, case(athena, case_id)) is None


async def test_assigning_a_ticket_they_already_took_still_stops_its_automatic_send(tmp_path):
    athena, bot, fake, case_id, d = await squad(tmp_path)
    await owner_sla.take(athena, case_id, "lead")
    await choose(bot, "ULEAD", "assign:me", key(d))
    assert "The draft waits for them." in line_of(fake.of("chat.update")[-1]) and planned(athena, d).status == "cancelled"
    await athena.supervisor.autosend.tick(now() + autosend.DELAY + timedelta(seconds=1))
    assert status(athena, d) == "pending"


@pytest.mark.parametrize("taken", [True, False])
async def test_assigning_a_reply_that_is_going_out_is_too_late_and_changes_nothing(tmp_path, taken):
    athena, bot, fake, case_id, d = await squad(tmp_path)
    if taken:
        await owner_sla.take(athena, case_id, "lead")
    with athena.db.session() as s:
        s.scalars(select(AutoSend).where(AutoSend.draft_id == d.id)).one().status = "sending"
    before = len(fake.of("chat.update"))
    await choose(bot, "ULEAD", "assign:me", key(d))
    assert whispers(fake) == ["Too late to assign: this reply is going out now."] and len(fake.of("chat.update")) == before
    assert audits(athena, "case.assigned") == []


@pytest.mark.parametrize("lifted", [True, False])
async def test_giving_a_ticket_to_the_same_freescout_user_again_dismisses_the_new_draft(tmp_path, lifted):
    athena, bot, fake, helpdesk, case_id, d = await ticket(tmp_path)
    await save(bot, "ULEAD", FORM, d, user="7")
    if lifted:
        hands_off.lift(athena, case_id, "lead")
        assert hands_off.held(athena, case(athena, case_id)) is None  # the hold is over; whose it is there stays known
    new = await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="reply", body="Hi Priya, one more thing.", case_id=case_id))
    await save(bot, "ULEAD", FORM, new, user="7")
    assert status(athena, new) == "superseded" and hands_off.held(athena, case(athena, case_id))["why"] == "assigned"
    assert len(audits(athena, "case.assigned")) == 2 and whispers(fake) == []
    await save(bot, "ULEAD", FORM, new, user="7")  # delivered twice
    assert len(helpdesk.made()) == 2 and len(audits(athena, "case.assigned")) == 2 and whispers(fake) == []


@pytest.mark.parametrize("user, code", [("7", 500), ("99", 200)])
async def test_when_freescout_refuses_or_the_pick_is_made_up_nothing_changes(tmp_path, user, code):
    athena, bot, fake, helpdesk, case_id, d = await ticket(tmp_path, status_code=code)
    await save(bot, "ULEAD", FORM, d, user=user)
    after = case(athena, case_id)
    assert "helpdesk_assignee" not in after.meta and status(athena, d) == "pending" and hands_off.held(athena, after) is None
    assert whispers(fake)[-1].startswith("Not assigned: ") and audits(athena, "case.assigned") == []


# ----- who may ---------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("what", ["close_spam", "close it", "leave_open", "assign:lead", "assign_else", "form"])
@pytest.mark.parametrize("user", ["UVERA", "UOMAR", "UX"])
async def test_a_viewer_a_person_without_the_product_and_a_stranger_decide_nothing(tmp_path, what, user):
    athena, bot, fake, case_id, d = await squad(tmp_path)
    before, updates = case(athena, case_id), len(fake.of("chat.update"))
    if what == "close it":
        await click(bot, user, CLOSE_IT, f"close_spam|{key(d)}")
    elif what == "form":
        await save(bot, user, FORM, d, user="7")
    else:
        await press(bot, user, what, d)
    after = case(athena, case_id)
    assert (after.status, after.assignee, after.meta) == (before.status, before.assignee, before.meta) and status(athena, d) == "pending"
    assert len(fake.of("chat.update")) == updates and fake.of("views.open") == [] and athena.db.kv_items(hands_off.NS) == {}
    assert len(audits(athena, "card.denied")) + len(audits(athena, "card.unmapped_user")) == 1 and len(whispers(fake)) == 1


async def test_someone_who_may_approve_but_not_work_cases_decides_nothing(tmp_path, monkeypatch):
    athena, bot, fake, helpdesk, case_id, d = await ticket(tmp_path)
    monkeypatch.setattr(card_actions.permissions, "lacks", lambda person, perm: perm == "work_cases")
    for what in ("leave_open", f"assign:{tom(athena)}", "close_spam"):
        await choose(bot, "ULEAD", what, key(d))
    await click(bot, "ULEAD", CLOSE_IT, f"close_spam|{key(d)}")
    assert status(athena, d) == "pending" and case(athena, case_id).assignee is None and helpdesk.made() == []
    assert len(audits(athena, "card.denied")) == 4
    with athena.db.session() as s:
        assert s.scalars(select(Outbound)).all() == []


async def test_a_ticket_from_the_fake_desk_closes_in_athena_only(tmp_path):
    athena, bot, fake = desk(tmp_path)
    case_id = (await athena.ingest(message_event(body="Buy followers"))).case_id
    d = await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="reply", body="Hi.", case_id=case_id))
    await close(bot, d)
    assert case(athena, case_id).meta["no_reply"]["closed_in"] == "Athena only" and athena.connectors.get("desk").sent == []
