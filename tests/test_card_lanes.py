"""Where the approval card, the night replies, the team's rules and the helpdesk's owner meet (features.card_actions)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from athena import card_actions, cards, hands_off, night, quick_write
from athena.db import Case, now
from athena.db_autosend import AutoSend
from athena.db_rules import TeamRule
from athena.events import InboundEvent
from athena.first_reply import tick
from athena.identity import CLI
from test_card_actions import audits, case, status
from test_card_decisions import FORM, menu, save, ticket
from test_card_rewrites import writer
from test_cards import key
from test_first_reply import LATER, sent, write
from test_hands_off import flag
from test_night import ASKED, QUESTION, dark
from test_slack import choose, rows_of, said, within_slacks_limits
from test_telegram import LENA, card_of, carded, of, tap

RULE = "Never promise a date for a fix."


def teach(athena: Any, **kw: Any) -> None:
    """A rule for every product; who may add one is tested in test_rules.py."""
    with athena.db.session() as s:
        s.add(TeamRule(org_id="test", created_by="lead", **kw))


async def owned_by(athena: Any, user: dict[str, Any] | None, n: int, source: str = "freescout", thread: str = "123") -> None:
    await athena.ingest(InboundEvent(event_type="case.status.changed", source=source, idempotency_key=f"own{n}",
                                     payload={"thread_ref": thread, "status": "active", "assignee": user}))


# ----- the team's writing rules ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("active", [True, False])
async def test_a_quick_rewrite_is_given_the_teams_writing_rules(tmp_path, monkeypatch, active):
    athena, bot, fake, _, _, d = await ticket(tmp_path)
    if active:
        teach(athena, kind="writing", text=RULE)
    calls = writer(monkeypatch)
    await choose(bot, "ULEAD", "shorter", key(d))
    task = calls[0]["task"]
    assert ("<team_rules>" in task) is active and (f"- {RULE}" in task.split("</case>")[1]) is active
    assert task.endswith(card_actions.PRESETS["shorter"].instruction)


@pytest.mark.parametrize("on", [True, False])
async def test_the_night_writer_is_given_the_teams_writing_rules(tmp_path, monkeypatch, on):
    athena = await dark(tmp_path, monkeypatch, card_actions=on)
    teach(athena, kind="writing", text=RULE)
    calls = writer(monkeypatch, ASKED)
    await write(athena, body=QUESTION)
    assert (await tick(athena, now() + LATER))["sent"] == 1 and [d.kind for d in sent(athena)] == ["info_request"]
    task = calls[0]["task"]
    assert (f"- {RULE}" in task) is on and task.endswith("Write the first reply.")


# ----- whose the ticket is in the helpdesk -----------------------------------------------------------------------------------

RAFI = {"external_user_id": "7", "name": "Rafi A.", "email": "rafi@example.com"}


@pytest.mark.parametrize("respect", [True, False])
async def test_a_ticket_given_away_on_the_card_and_the_helpdesks_owner_agree(tmp_path, respect):
    athena, bot, fake, helpdesk, case_id, d = await ticket(tmp_path)
    athena.config.policy.respect_helpdesk_owner = respect
    await save(bot, "ULEAD", FORM, d, user="7")
    kept = case(athena, case_id).meta["helpdesk_assignee"]
    await owned_by(athena, RAFI, 1)  # the helpdesk reports what the card did
    assert case(athena, case_id).meta["helpdesk_assignee"] == kept == {"id": "7", "name": "Rafi Ahmed", "by": "lead"}
    assert hands_off.reason(athena, case(athena, case_id)) == "Lena Lead assigned this ticket to someone else in the helpdesk."
    assert athena._worth_working(flag(athena, case_id)) == [] and audits(athena, "case.left_to_helpdesk_owner") == []

    # After a week the card's hold is over. Whose ticket it is in the helpdesk stays known, and counts with the setting on.
    why = hands_off.reason(athena, case(athena, case_id), now() + timedelta(days=8))
    assert why == ("FreeScout says Rafi Ahmed owns this ticket." if respect else None)
    assert hands_off.owner_of(case(athena, case_id)) == kept


@pytest.mark.parametrize("respect", [True, False])
@pytest.mark.parametrize("to", [None, {"external_user_id": "8", "name": "Tom Team", "email": "tom@example.com"}])
async def test_a_ticket_given_away_on_the_card_and_handed_back_is_worked_again(tmp_path, respect, to):
    athena, bot, fake, helpdesk, case_id, d = await ticket(tmp_path)
    athena.config.policy.respect_helpdesk_owner = respect
    await save(bot, "ULEAD", FORM, d, user="7")
    assert athena._worth_working(flag(athena, case_id)) == [] and not case(athena, case_id).needs_attention
    await owned_by(athena, to, 1)
    after = case(athena, case_id)
    assert after.needs_attention and hands_off.owner_of(after) is None and hands_off.reason(athena, after) is None
    assert [c.id for c in athena._worth_working(athena.attention_queue()[0])] == [case_id]


@pytest.mark.parametrize("respect", [True, False])
async def test_a_ticket_that_moves_on_to_another_stranger_ends_the_cards_hold(tmp_path, respect):
    athena, bot, fake, helpdesk, case_id, d = await ticket(tmp_path)
    athena.config.policy.respect_helpdesk_owner = respect
    await save(bot, "ULEAD", FORM, d, user="7")
    await owned_by(athena, {"external_user_id": "31", "name": "Nils", "email": "nils@example.com"}, 1)
    assert hands_off.held(athena, case(athena, case_id)) is None
    assert hands_off.reason(athena, case(athena, case_id)) == ("FreeScout says Nils owns this ticket." if respect else None)


# ----- one gate --------------------------------------------------------------------------------------------------------------


async def leave(athena: Any, case_id: str, how: str) -> None:
    if how == "rule":
        teach(athena, kind="leave_alone", text="From partners", match={"sender": "priya@example.com"})
    elif how == "owner":
        athena.config.policy.respect_helpdesk_owner = True
        await owned_by(athena, {"external_user_id": "31", "name": "Nils", "email": "nils@example.com"}, 1, "desk", "t1")
    else:
        with athena.db.session() as s:
            row = s.get(Case, case_id)
            row.meta = {**(row.meta or {}), hands_off.OWNER: {"id": "31", "name": "Nils"}}
        hands_off.hold(athena, case(athena, case_id), why=how, by="lead", to="31", until=now() + timedelta(days=1))


@pytest.mark.parametrize("while_writing", [False, True])
@pytest.mark.parametrize("how", ["rule", "owner", "skip", "snooze", "no_reply", "assigned"])
async def test_nothing_goes_out_at_night_on_a_ticket_athena_leaves_alone(tmp_path, monkeypatch, how, while_writing):
    athena = await dark(tmp_path, monkeypatch, card_actions=True)
    case_id = await write(athena, body=QUESTION, customer={"name": "Priya", "email": "priya@example.com"})
    wrote: list[str] = []

    async def slow(*_: Any, **kw: Any) -> str:
        wrote.append(kw["case_id"])
        await leave(athena, case_id, how)
        return ASKED

    monkeypatch.setattr(quick_write, "write", slow)
    if not while_writing:
        await leave(athena, case_id, how)
    assert (await tick(athena, now() + LATER))["sent"] == 0
    assert sent(athena) == [] and len(wrote) == int(while_writing) and night.FEATURE in athena.config.features
    assert len(audits(athena, "first_reply.left_alone")) == 1 and athena._worth_working(flag(athena, case_id)) == []


# ----- the card, and Telegram's buttons --------------------------------------------------------------------------------------


async def test_the_card_with_everything_on_it_stays_within_slacks_limits(tmp_path):
    athena, bot, fake, _, case_id, d = await ticket(tmp_path)
    athena.config.web.public_url = "https://athena.example.com"
    for n in range(12):
        athena.accounts.create(email=f"p{n}@example.com", role="lead", name=f"Person {n:02} " + "x" * 80, by=CLI)
    with athena.db.session() as s:
        s.add(AutoSend(org_id="test", draft_id=d.id, case_id=case_id, user_id="lead", mode="all", due_at=now(),
                       revision=d.revision, content_hash=d.content_hash))
    await cards.announce(athena, d)
    card = fake.of("chat.postMessage")[-1]
    one, two = rows_of(card["blocks"])
    assert [said(e) for e in one] == ["Approve", "Redraft…", "Edit…", "Skip", "Investigate", "Stop"]
    assert [said(e) for e in two][:3] == ["Quick rewrite", "More", "Edit in console"]
    groups = menu(card)
    assert list(groups) == ["Snooze", "No reply needed", "Assign to", "Teach a rule"]
    assert groups["Teach a rule"] == ["How replies are written…", "Leave tickets like this alone…"]
    within_slacks_limits(card["blocks"])
    assert len(card["blocks"]) <= 50


async def test_telegram_takes_a_page_and_a_card_button_on_the_same_bot(tmp_path, monkeypatch):
    athena, bot, calls, d = await carded(tmp_path)
    card, took = card_of(athena, d), []

    async def ack(page_id: str, who: str, *, via: str) -> str:
        took.append((page_id, who, via))
        return "you have page"

    monkeypatch.setattr(athena.pager, "ack", ack)
    await bot.send_page(str(LENA), "The site is down", "pg_1")
    data = calls[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    await bot._on_decision({"id": "cb", "from": {"id": LENA}, "data": data, "message": {"chat": {"id": LENA}, "message_id": 9}})
    assert took == [("pg_1", "lead", "telegram")] and status(athena, d) == "pending" and of(calls, "editMessageText") == []
    await tap(bot, "sk", d, card)
    assert len(took) == 1 and status(athena, d) == "superseded" and of(calls, "editMessageText")[0]["message_id"] == card
