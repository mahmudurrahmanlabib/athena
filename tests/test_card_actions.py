"""What the buttons of the new approval card do (features.card_actions, card_actions.py): Skip and Draft it after all,
Snooze, Stop. Slack as in test_slack.py, cards as in test_cards.py."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import httpx
import pytest
from sqlalchemy import func, select

from athena import autosend, card_actions, cards, hands_off, owner_sla, rework, rewrites
from athena.connectors import slack_cards
from athena.connectors.chat_bot import approval_key
from athena.db import Approval, AuditEvent, Case, Draft, Message, Product, now
from athena.db_accounts import User
from athena.db_autosend import AutoSend
from athena.identity import CLI
from athena.profile import update_profile
from athena.runtime import Athena
from test_cards import (
    CHECKED,
    FLAG,
    NOON,
    approve,
    buttons,
    closed,
    desk,
    draft_on_case_again,
    key,
    lets_athena_send,
    quiet,
    remembered,
    reply,
    second_slack,
    summary,
)
from test_hands_off import team_reply
from test_slack import FakeSlack, build, choose, click, draft_on_case, rows_of, said, signed

from conftest import message_event, response, text_block

SKIP, STOP, AGAIN, MORE = "athena_card_skip", "athena_card_stop", "athena_card_again", "athena_card_more"
SKIPPED = "Skipped by Lena Lead. Athena leaves this ticket to you until you have replied."
SNOOZED = r"Snoozed by Lena Lead until (\d+ \w+ )?\d\d:\d\d\."
STOPPED = "Automatic send stopped by Lena Lead."


def audits(athena: Athena, action: str) -> list[AuditEvent]:
    with athena.db.session() as s:
        return list(s.scalars(select(AuditEvent).where(AuditEvent.action == action).order_by(AuditEvent.id)))


def case(athena: Athena, case_id: str) -> Case:
    with athena.db.session() as s:
        return s.get(Case, case_id)


def status(athena: Athena, d: Draft) -> str:
    return athena.dispatcher.get(d.id).status


def planned(athena: Athena, d: Draft) -> AutoSend | None:
    """The automatic send Athena planned for this draft, however it ended."""
    with athena.db.session() as s:
        return s.scalars(select(AutoSend).where(AutoSend.draft_id == d.id)).first()


def whispers(fake: FakeSlack) -> list[str]:
    """What only the person who pressed was told."""
    return [m["text"] for m in fake.of("chat.postEphemeral")]


def updates_of(fake: FakeSlack, ts: str = "100.0002") -> list[dict[str, Any]]:
    return [u for u in fake.of("chat.update") if u["ts"] == ts]


def line_of(update: dict[str, Any]) -> str:
    """The line that says how a card ended, whether or not a button follows it."""
    (line,) = [b for b in update["blocks"] if b["type"] == "context"]
    return line["elements"][0]["text"]


def model_runs(athena: Athena) -> int:
    return len(athena.brain.provider.client.requests)


async def finish(athena: Athena) -> None:
    """Let the runs that were started come to their end."""
    if athena._tasks:
        await asyncio.gather(*list(athena._tasks.values()), return_exceptions=True)


async def press(bot: Any, user: str, what: str, d: Draft, **where: Any) -> None:
    """Press one of the new card's buttons, or pick from its menu, on the card of `d`."""
    if what == "skip":
        await click(bot, user, SKIP, key(d), **where)
    elif what == "stop":
        await click(bot, user, STOP, key(d), **where)
    elif what == "again":
        await click(bot, user, AGAIN, key(d), **where)
    else:
        await choose(bot, user, what, key(d), **where)


async def sending_itself(tmp_path: Any) -> tuple[Athena, Any, FakeSlack, str, Draft]:
    """A reply on Lena's ticket that Athena has scheduled to send for her. Its card says so, and has Stop."""
    athena, bot, fake, case_id = await lets_athena_send(tmp_path)
    d = await reply(athena, case_id, confidence=0.9, meta=CHECKED)
    assert planned(athena, d).status == "scheduled" and "Sends itself at" in summary(fake.of("chat.update")[-1])
    return athena, bot, fake, case_id, d


# ----- the card ------------------------------------------------------------------------------------------------------------


async def test_stop_is_on_the_card_only_while_the_reply_is_scheduled_to_send_itself(tmp_path):
    athena, bot, fake, case_id, d = await sending_itself(tmp_path)
    first = fake.of("chat.postMessage")[-1]  # posted before auto-send looked at the draft
    assert [said(e) for e in rows_of(first["blocks"])[0]] == ["Approve", "Redraft…", "Edit…", "Skip", "Investigate"]
    shown = fake.of("chat.update")[-1]
    one, two = rows_of(shown["blocks"])
    assert [said(e) for e in one] == ["Approve", "Redraft…", "Edit…", "Skip", "Investigate", "Stop"] and [said(e) for e in two] == ["Quick rewrite", "More", "Edit in console"]
    assert (one[5]["action_id"], one[5]["value"]) == (STOP, key(d))


def test_every_button_and_choice_of_the_card_has_something_it_does():
    for row in slack_cards.layout() + slack_cards.layout("no_reply"):
        for item in row:
            if isinstance(item, slack_cards.Press):
                assert item.action in card_actions.ACTIONS and item.action.startswith(card_actions.PREFIX)
            elif isinstance(item, slack_cards.Menu):
                assert item.action in card_actions.MENUS and item.action.startswith(card_actions.PREFIX)
                assert all(choice in card_actions.CHOICES for group in item.groups for _, choice in group.choices)
    assert card_actions.AGAIN in card_actions.ACTIONS  # the button a skipped card keeps


async def test_a_button_added_later_gets_the_person_the_draft_and_where_the_card_is(tmp_path, monkeypatch):
    athena, bot, fake = desk(tmp_path)
    _, d = await draft_on_case(athena)
    got: list[card_actions.Click] = []

    async def probe(c: card_actions.Click) -> None:
        got.append(c)
        if len(got) == 2:
            raise card_actions.Refused("Not this time <!channel>.")

    monkeypatch.setitem(card_actions.ACTIONS, "athena_card_probe", card_actions.Does("probe", probe))
    await click(bot, "ULEAD", "athena_card_probe", key(d))
    (c,) = got
    assert (c.person.id, c.user, c.draft_id, c.revision, c.key, c.choice) == ("lead", "ULEAD", d.id, 1, key(d), "")
    assert (c.channel, c.message_id, c.thread, c.trigger, c.via) == ("CSUP", "100.0002", "100.0001", "trig-1", "slack")
    await click(bot, "ULEAD", "athena_card_probe", key(d))  # what an action refuses, only the person who pressed is told
    assert whispers(fake) == ["Not this time &lt;!channel&gt;."] and fake.of("chat.update") == []
    await click(bot, "UX", "athena_card_probe", key(d))  # and nobody Athena doesn't know gets as far as the action
    assert len(got) == 2 and audits(athena, "card.unmapped_user")[-1].detail["verb"] == "probe"


async def test_a_form_of_the_card_reaches_its_handler_only_from_someone_athena_knows(tmp_path, monkeypatch):
    athena, bot, fake = desk(tmp_path)
    got: list[tuple[str, str, dict[str, str], dict[str, Any]]] = []

    async def form(to: Any, *, person: Any, user: str, values: dict[str, str], meta: dict[str, Any]) -> dict[str, str]:
        got.append((person.id, user, values, meta))
        return {} if values.get("note") else {"note": "Say what should change."}

    monkeypatch.setitem(card_actions.FORMS, "athena_card_probe", form)
    where = {"channel": "CSUP", "thread": "100.0001"}
    assert await bot.on_dialog(user="UX", callback="athena_card_probe", values={"note": "Shorter"}, meta=where) == {}
    assert got == [] and "isn't mapped" in whispers(fake)[-1]
    (row,) = audits(athena, "card.unmapped_user")
    assert (row.actor, row.detail) == ("slack:UX", {"verb": "probe", "via": "slack"})
    assert await bot.on_dialog(user="ULEAD", callback="athena_card_probe", values={"note": ""}, meta=where) == {"note": "Say what should change."}
    assert await bot.on_dialog(user="ULEAD", callback="athena_card_probe", values={"note": "Shorter"}, meta=where) == {}
    assert got == [("lead", "ULEAD", {"note": ""}, where), ("lead", "ULEAD", {"note": "Shorter"}, where)]
    assert await bot.on_dialog(user="ULEAD", callback="athena_card_nothing", values={}, meta=where) == {}  # a form nothing answers for
    athena.config.features[FLAG] = False
    assert await bot.on_dialog(user="ULEAD", callback="athena_card_probe", values={"note": ""}, meta=where) == {} and len(got) == 2


# ----- Skip ----------------------------------------------------------------------------------------------------------------


async def test_skip_dismisses_the_tickets_drafts_holds_it_and_closes_the_card(tmp_path):
    athena, bot, fake = desk(tmp_path)
    case_id, d = await draft_on_case(athena)
    check_in = await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="followup", body="Hi Priya, checking in.", case_id=case_id))
    issue = athena.dispatcher.create_draft(kind="dev_issue", body="Backups fail on PHP 8.4", case_id=case_id)  # not for the customer
    await press(bot, "ULEAD", "skip", d)

    assert [status(athena, x) for x in (d, check_in, issue)] == ["superseded", "superseded", "pending"]
    record = athena.dispatcher.get(d.id).meta["withdrawn"]
    assert (record["by"], record["dismissed"], record["reason"], record["via"]) == ("lead", True, "I'll handle it myself", "slack")
    assert athena.connectors.get("desk").sent == []
    with athena.db.session() as s:
        assert s.scalar(select(func.count()).select_from(Approval)) == 0  # dismissed, not rejected: no rejection is counted
        assert "awaiting_approval" not in s.get(Case, case_id).meta
        assert "Dismissed draft" in s.scalars(select(Message.body).where(Message.case_id == case_id, Message.direction == "internal")).all()[-1]
    assert rework.pending(athena, case_id) is None  # and the next run is given no instruction to rework anything
    hold = athena.db.kv_get(hands_off.NS, case_id)
    assert (hold["why"], hold["by"], hold["until"]) == ("skip", "lead", None)
    (row,) = audits(athena, "case.skipped")
    assert (row.actor, row.case_id, row.detail) == ("lead", case_id, {"draft_id": d.id, "dismissed": 2, "via": "slack"})

    (update,) = updates_of(fake)  # the card that was pressed: one line, and a way back
    assert line_of(update) == SKIPPED and update["blocks"][-2]["type"] == "context"
    assert [(said(e), e["action_id"], e["value"]) for e in buttons(update)] == [("Draft it after all", AGAIN, key(d))]
    assert remembered(athena, d.id) == [] and whispers(fake) == []
    assert await cards.settle(athena) == 1  # the other draft's card closes on the tick, as any dismissed draft's does
    assert closed(updates_of(fake, "100.0003")[-1]) == "Dismissed by Lena Lead: I'll handle it myself"


async def test_after_skip_the_loop_leaves_the_ticket_alone_until_the_team_has_replied(tmp_path):
    athena, bot, fake = build(tmp_path, script=[response(text_block("I looked, and wrote nothing."))], features={FLAG: True})
    case_id, d = await draft_on_case(athena)
    await press(bot, "ULEAD", "skip", d)

    def raised() -> None:  # the stall watchdog and the long-wait flag raise a waiting ticket again and again
        with athena.db.session() as s:
            s.get(Case, case_id).needs_attention = True

    raised()
    assert (await athena.tick(wait=True))["started"] == 0 and not case(athena, case_id).needs_attention
    await athena.ingest(message_event(body="Any news on my backups?", key="m2"))  # the customer writes again: still theirs
    assert case(athena, case_id).needs_attention
    assert (await athena.tick(wait=True))["started"] == 0 and not case(athena, case_id).needs_attention
    raised()
    assert (await athena.tick(wait=True))["started"] == 0
    assert model_runs(athena) == 0 and [a.case_id for a in audits(athena, "case.left_alone")] == [case_id]  # once for the hold

    await athena.ingest(team_reply())  # Lena answered in the helpdesk
    await athena.ingest(message_event(body="Thanks. One more thing: the restore?", key="m3"))
    assert (await athena.tick(wait=True))["started"] == 1 and model_runs(athena) == 1
    assert athena.db.kv_items(hands_off.NS) == {}


async def test_skip_takes_the_ticket_on_so_nobody_else_is_nudged(tmp_path):
    athena, bot, fake = desk(tmp_path, features={"accounts": True, "team_scope": True})
    case_id, d = await draft_on_case(athena)
    await press(bot, "ULEAD", "skip", d)
    took = owner_sla.claim_of(athena, case(athena, case_id))
    assert (took["user"], took["how"]) == ("lead", "claim") and status(athena, d) == "superseded"


def follow_ups(athena: Athena, case_id: str) -> list[Draft]:
    with athena.db.session() as s:
        return list(s.scalars(select(Draft).where(Draft.case_id == case_id, Draft.kind == "followup").order_by(Draft.created_at)))


async def test_after_skip_on_a_follow_ups_card_the_next_follow_up_is_not_drafted(tmp_path):
    athena, bot, fake = desk(tmp_path)
    case_id, d = await draft_on_case(athena)
    await approve(athena, d)  # answered, and then resolved: two follow-ups are scheduled
    athena.supervisor.resolve(case_id, root_cause="disk full", resolution="cleaned", evidence=["backup #812 ran"], actor="lead")
    await athena.supervisor.tick(now() + timedelta(hours=25))
    (first,) = follow_ups(athena, case_id)
    assert (first.status, first.meta["stage"]) == ("pending", 1)
    card = fresh_ts(fake)
    assert [said(e) for e in rows_of(fake.of("chat.postMessage")[-1]["blocks"])[0]] == ["Approve", "Redraft…", "Edit…", "Skip", "Investigate"]
    await press(bot, "ULEAD", "skip", first, ts=card)  # Lena checks in with the customer herself
    assert line_of(updates_of(fake, card)[-1]) == SKIPPED and status(athena, first) == "superseded"

    posted = len(fake.of("chat.postMessage"))
    await athena.supervisor.tick(now() + timedelta(hours=73))  # the second follow-up is due, and she has not written yet
    assert [x.meta["stage"] for x in follow_ups(athena, case_id)] == [1] and len(fake.of("chat.postMessage")) == posted
    (row,) = audits(athena, "followup.skipped")
    assert (row.actor, row.case_id) == ("supervisor", case_id)
    assert row.detail == {"stage": 2, "reason": "Lena Lead said they handle this ticket themselves."}
    assert athena.connectors.get("desk").sent[-1].draft_id == d.id  # nothing went to the customer since the answer


# ----- Draft it after all --------------------------------------------------------------------------------------------------


async def test_draft_it_after_all_lifts_the_hold_and_starts_a_draft_as_that_person(tmp_path):
    athena, bot, fake = build(tmp_path, script=[response(text_block("I wrote a draft."))], features={FLAG: True})
    case_id, d = await draft_on_case(athena)
    await press(bot, "ULEAD", "skip", d)
    await press(bot, "ULEAD", "again", d)
    assert athena.db.kv_items(hands_off.NS) == {}
    await finish(athena)
    assert model_runs(athena) == 1
    asked = json.dumps(athena.brain.provider.client.requests[-1]["messages"][-1]["content"])
    assert "Lena Lead asked for a draft reply on this case" in asked
    (row,) = audits(athena, "case.draft_asked")
    assert (row.actor, row.case_id, row.detail) == ("lead", case_id, {"draft_id": d.id, "ai": "Team AI", "via": "slack"})
    (lifted,) = audits(athena, "case.hold_lifted")  # and who ended whose skip
    assert (lifted.actor, lifted.case_id, lifted.detail) == ("lead", case_id, {"why": "skip", "held_by": "lead", "via": "slack"})
    update = updates_of(fake)[-1]  # the card that was pressed: the button is gone and the line says what follows
    assert closed(update) == "New draft on its way" and len(updates_of(fake)) == 2 and whispers(fake) == []


async def test_draft_it_after_all_says_why_when_nothing_could_start(tmp_path):
    athena, bot, fake = build(tmp_path, script=[response(text_block("I wrote a draft."))], features={FLAG: True})
    case_id, d = await draft_on_case(athena)
    await press(bot, "ULEAD", "skip", d)
    athena.db.kv_set("run_budget", f"case:{case_id}", [now().isoformat()] * 6)  # the case has had its runs for this hour
    await press(bot, "UAGT", "again", d)
    assert closed(updates_of(fake)[-1]) == "No new draft: This case used its hourly run budget. Try again later; it stays flagged."
    assert athena._tasks == {} and audits(athena, "case.draft_asked") == []
    assert athena.db.kv_items(hands_off.NS) == {} and case(athena, case_id).needs_attention  # the loop takes it when it can
    (lifted,) = audits(athena, "case.hold_lifted")  # no run started, and the log still says who ended the skip
    assert (lifted.actor, lifted.case_id, lifted.detail) == ("agent", case_id, {"why": "skip", "held_by": "lead", "via": "slack"})
    await press(bot, "UAGT", "again", d)  # pressed again: no hold is left to lift, and nothing more is written
    assert len(audits(athena, "case.hold_lifted")) == 1 and athena._tasks == {}
    athena.db.kv_set("run_budget", f"case:{case_id}", [])  # the hour is over
    assert (await athena.tick(wait=True))["started"] == 1 and model_runs(athena) == 1


async def test_draft_it_after_all_on_an_old_card_leaves_a_later_snooze_alone(tmp_path):
    athena, bot, fake = build(tmp_path, script=[response(text_block("I wrote a draft."))], features={FLAG: True})
    case_id, d = await draft_on_case(athena)
    await press(bot, "ULEAD", "skip", d)
    await athena.ingest(team_reply())  # Lena answered in the helpdesk, and the ticket moved on
    await athena.ingest(message_event(body="Thanks. One more thing: the restore?", key="m2"))
    newer = await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="reply", body="Hi Priya, about the restore.", case_id=case_id))
    card_actions.snooze(athena, newer.id, newer.revision, athena.identity.get("agent"), "snooze_3h", via="slack")  # Ali: not now
    hold = athena.db.kv_get(hands_off.NS, case_id)
    assert (hold["why"], hold["by"]) == ("snooze", "agent")
    quiet(athena, case_id)
    updates = len(fake.of("chat.update"))

    await press(bot, "ULEAD", "again", d)  # the old card still has its button
    (told,) = whispers(fake)
    assert re.fullmatch(r"Not done: Ali Agent snoozed this ticket until \d{4}-\d\d-\d\d \d\d:\d\d UTC\.", told)
    assert athena.db.kv_get(hands_off.NS, case_id) == hold and athena.db.kv_get(card_actions.SNOOZE_NS, newer.id) is not None
    assert athena._tasks == {} and model_runs(athena) == 0 and not case(athena, case_id).needs_attention
    assert len(fake.of("chat.update")) == updates and status(athena, newer) == "pending"
    assert audits(athena, "case.hold_lifted") == [] and audits(athena, "case.draft_asked") == []


async def test_draft_it_after_all_belongs_only_on_the_card_of_a_skipped_draft(tmp_path):
    athena, bot, fake = desk(tmp_path)
    case_id, d = await draft_on_case(athena)
    card_actions.snooze(athena, d.id, d.revision, athena.identity.get("lead"), "snooze_1h", via="slack")
    hold = athena.db.kv_get(hands_off.NS, case_id)
    await press(bot, "ULEAD", "again", d)  # nobody skipped this draft: whoever sent that press made it up
    assert whispers(fake) == ["That button doesn't belong on this draft's card."]
    assert athena.db.kv_get(hands_off.NS, case_id) == hold and athena._tasks == {} and fake.of("chat.update") == []
    assert status(athena, d) == "pending" and audits(athena, "case.hold_lifted") == []


async def test_draft_it_after_all_pressed_twice_starts_one_run(tmp_path):
    athena, bot, fake = build(tmp_path, script=[response(text_block("I wrote a draft."))], features={FLAG: True})
    case_id, d = await draft_on_case(athena)
    await press(bot, "ULEAD", "skip", d)
    p = {"type": "block_actions", "user": {"id": "ULEAD"}, "container": {"channel_id": "CSUP", "message_ts": "100.0002"},
         "actions": [{"action_id": AGAIN, "value": key(d)}]}
    body = urlencode({"payload": json.dumps(p)}).encode()
    await bot.handle_webhook(body, signed(body, json_body=False))
    await bot.handle_webhook(body, signed(body, json_body=False))
    await bot.drain()
    await finish(athena)
    assert model_runs(athena) == 1 and len(audits(athena, "case.draft_asked")) == 1
    assert {closed(u) for u in updates_of(fake)[1:]} == {"New draft on its way"} and whispers(fake) == []


async def test_draft_it_after_all_needs_what_draft_a_reply_needs_in_the_console(tmp_path):
    athena, bot, fake = desk(tmp_path, features={"accounts": True})
    case_id, d = await draft_on_case(athena)
    await press(bot, "ULEAD", "skip", d)
    assert athena.identity.get("agent").role == "engineer"
    athena.permissions.save({"engineer": {"perms": {"work_cases": False}}}, actor=CLI)  # Engineers approve, and no longer work cases
    await press(bot, "UAGT", "again", d)  # Ali could have approved the draft, but may not ask for one
    assert whispers(fake) == ["Not done: only Admins and Leads can do that."]
    assert athena.db.kv_get(hands_off.NS, case_id)["why"] == "skip" and athena._tasks == {} and len(updates_of(fake)) == 1
    (row,) = audits(athena, "card.denied")
    assert (row.actor, row.detail) == ("agent", {"draft_id": d.id, "verb": "draft_again", "reason": "may not work cases", "via": "slack"})


# ----- Snooze --------------------------------------------------------------------------------------------------------------


async def test_snooze_keeps_the_draft_stops_its_automatic_send_and_brings_the_card_back(tmp_path):
    athena, bot, fake, case_id, d = await sending_itself(tmp_path)
    await press(bot, "ULEAD", "snooze_1h", d)

    assert status(athena, d) == "pending"  # the draft stays as it is
    send = planned(athena, d)
    assert (send.status, send.decided_by, send.reason) == ("cancelled", "lead", "snoozed from slack")
    assert re.fullmatch(SNOOZED, closed(fake.of("chat.update")[-1])) and remembered(athena, d.id) == [] and whispers(fake) == []
    hold = athena.db.kv_get(hands_off.NS, case_id)
    until = datetime.fromisoformat(hold["until"].removesuffix("Z"))
    assert (hold["why"], hold["by"]) == ("snooze", "lead") and abs((until - now() - timedelta(hours=1)).total_seconds()) < 60
    (row,) = audits(athena, "case.snoozed")
    assert (row.actor, row.case_id) == ("lead", case_id)
    assert row.detail == {"draft_id": d.id, "revision": 1, "until": hold["until"], "choice": "snooze_1h", "via": "slack"}

    posted = len(fake.of("chat.postMessage"))
    assert await card_actions.tick(athena) == 0 and len(fake.of("chat.postMessage")) == posted  # not yet
    assert await athena.supervisor.autosend.tick(now() + autosend.DELAY + timedelta(seconds=1)) == 0 and status(athena, d) == "pending"

    due = until + timedelta(seconds=1)
    assert await card_actions.tick(athena, at=due) == 1
    fresh = fake.of("chat.postMessage")[-1]  # a new card, in the ticket's thread, for the same revision
    assert len(fake.of("chat.postMessage")) == posted + 1 and fresh["thread_ts"] == "100.0001"
    assert buttons(fresh)[0]["value"] == key(d) and summary(fresh).endswith(f"\n{STOPPED}")
    assert [said(e) for e in rows_of(fresh["blocks"])[0]] == ["Approve", "Redraft…", "Edit…", "Skip", "Investigate"]  # nothing is scheduled any more
    assert [c["ts"] for c in remembered(athena, d.id)] == [fresh_ts(fake)]
    assert athena.db.kv_items(hands_off.NS) == {} and athena.db.kv_items(card_actions.SNOOZE_NS) == {}
    (ended,) = audits(athena, "case.snooze_ended")
    assert (ended.actor, ended.case_id, ended.detail) == ("athena", case_id, {"draft_id": d.id, "revision": 1, "by": "lead"})
    assert await card_actions.tick(athena, at=due) == 0 and len(fake.of("chat.postMessage")) == posted + 1  # a tick that runs twice


def fresh_ts(fake: FakeSlack) -> str:
    """The id Slack gave the message it took last."""
    return f"100.{fake.n:04d}"


async def test_two_ticks_at_the_same_moment_bring_each_card_back_once(tmp_path):
    athena, bot, fake = desk(tmp_path)
    _, one = await draft_on_case(athena)
    _, two = await draft_on_case_again(athena)
    await press(bot, "ULEAD", "snooze_3h", one)
    await press(bot, "ULEAD", "snooze_3h", two, ts=fresh_ts(fake))

    async def over_the_network(r: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0)  # a real call to Slack takes a moment, and the other tick runs meanwhile
        return fake(r)

    bot._http = httpx.AsyncClient(transport=httpx.MockTransport(over_the_network))
    posted = len(fake.of("chat.postMessage"))
    due = now() + timedelta(hours=3, seconds=1)
    back = await asyncio.gather(card_actions.tick(athena, at=due), card_actions.tick(athena, at=due))
    assert sum(back) == 2 and len(fake.of("chat.postMessage")) == posted + 2  # both ticks read both snoozes: one card each
    assert sorted(a.detail["draft_id"] for a in audits(athena, "case.snooze_ended")) == sorted([one.id, two.id])
    assert sorted(buttons(m)[0]["value"] for m in fake.of("chat.postMessage")[posted:]) == sorted([key(one), key(two)])


async def test_a_reply_snoozed_before_auto_send_has_looked_at_it_does_not_send_itself(tmp_path):
    athena, bot, fake, case_id = await lets_athena_send(tmp_path)
    dm, direct = second_slack(athena)  # one more team channel, told after #support
    tell, pressed = dm.notify, []

    async def slow(text: str, **told: Any) -> None:
        # The card is out in #support and this channel is still being told. Auto-send looks at a draft only after every
        # channel was told (Dispatcher.submit), and Lena picks More, 1 hour, now.
        if told.get("draft") and not pressed:
            pressed.append(told["draft"]["id"])
            await choose(bot, "ULEAD", "snooze_1h", approval_key(told["draft"]))
        await tell(text, **told)

    dm.notify = slow
    d = await reply(athena, case_id, confidence=0.9, meta=CHECKED)
    assert pressed == [d.id] and re.fullmatch(SNOOZED, closed(updates_of(fake)[-1])) and status(athena, d) == "pending"
    assert planned(athena, d) is None  # nothing was scheduled when she pressed, and nothing is afterwards
    (held,) = audits(athena, "autosend.held")
    assert (held.detail["draft_id"], held.detail["reason"], held.detail["user_id"]) == (d.id, "left_alone", "lead")
    assert re.fullmatch(r"Lena Lead snoozed this ticket until [\d: -]+ UTC\.", held.detail["detail"])
    assert await athena.supervisor.autosend.tick(now() + autosend.DELAY + timedelta(seconds=1)) == 0
    assert status(athena, d) == "pending" and athena.connectors.get("desk").sent == []
    # The card that reached the other channel after she pressed says why this reply does not go by itself.
    assert summary(direct.of("chat.update")[-1]).endswith(
        "\nAuto-send held: A person told Athena to leave this ticket alone, so this reply waits for them.")

    assert await card_actions.tick(athena, at=now() + timedelta(hours=1, seconds=1)) == 1  # the snooze is over: a fresh card
    assert planned(athena, d) is None and status(athena, d) == "pending"  # and it waits for a person, as a snoozed reply does
    assert await athena.supervisor.autosend.tick(now() + timedelta(hours=1, minutes=2)) == 0


@pytest.mark.parametrize("how", ["snooze", "skip"])
async def test_a_reject_with_a_note_on_a_held_ticket_still_gets_its_rework(tmp_path, how):
    athena, bot, fake = build(tmp_path, script=[response(text_block("I looked, and wrote nothing."))], features={FLAG: True})
    case_id, d = await draft_on_case(athena)
    if how == "snooze":
        await press(bot, "ULEAD", "snooze_1h", d)
    else:  # skipped, and then a teammate put a draft of their own on the ticket
        await press(bot, "ULEAD", "skip", d)
        d = await athena.dispatcher.submit(athena.dispatcher.create_draft(
            kind="reply", body="Hi Priya, try the restore.", case_id=case_id, created_by="agent"))
    quiet(athena, case_id)
    await athena.dispatcher.reject(d.id, "lead", note="Shorter, please", via="web")  # on the console's Approvals page
    assert case(athena, case_id).needs_attention and rework.untried(athena, case_id)
    assert (await athena.tick(wait=True))["started"] == 1 and model_runs(athena) == 1  # they asked for it: no hold stops that
    assert "Shorter, please" in json.dumps(athena.brain.provider.client.requests[-1]["messages"][-1]["content"])
    assert athena.db.kv_get(hands_off.NS, case_id)["why"] == how  # the hold itself stands

    # One try for each instruction. That run wrote nothing and the team was told: the ticket is left alone again.
    assert not rework.untried(athena, case_id) and rework.pending(athena, case_id) is not None
    with athena.db.session() as s:
        s.get(Case, case_id).needs_attention = True
    assert (await athena.tick(wait=True))["started"] == 0 and model_runs(athena) == 1 and not case(athena, case_id).needs_attention


async def test_a_snoozed_draft_the_customer_overtook_is_not_posted_again(tmp_path):
    athena, bot, fake = desk(tmp_path)
    case_id, d = await draft_on_case(athena)
    with athena.db.session() as s:  # their first message a minute ago, so the next one is surely later
        s.get(Case, case_id).last_inbound_at = now() - timedelta(minutes=1)
    await press(bot, "ULEAD", "snooze_1h", d)
    assert hands_off.reason(athena, case(athena, case_id)) is not None
    await athena.ingest(message_event(body="It failed again last night", key="m2"))  # intake sets the waiting draft aside
    assert status(athena, d) == "superseded"
    assert hands_off.reason(athena, case(athena, case_id)) is None  # and the snooze is over: the loop may read what they wrote
    posted = len(fake.of("chat.postMessage"))
    assert await card_actions.tick(athena, at=now() + timedelta(hours=2)) == 0
    assert len(fake.of("chat.postMessage")) == posted and athena.db.kv_items(card_actions.SNOOZE_NS) == {}
    assert audits(athena, "case.snooze_ended") == []


async def test_a_due_snooze_brings_its_card_back_also_when_its_hold_was_let_go_first(tmp_path):
    athena, bot, fake = desk(tmp_path)
    case_id, d = await draft_on_case(athena)
    lena = athena.identity.get("lead")
    line = card_actions.snooze(athena, d.id, d.revision, lena, "snooze_1h", via="slack", at=now() - timedelta(hours=2))
    assert line.startswith("Snoozed by Lena Lead until ")
    assert hands_off.reason(athena, case(athena, case_id)) is None  # whoever asked first found the hold over, and let it go
    quiet(athena, case_id)
    posted = len(fake.of("chat.postMessage"))
    stats = await athena.tick()  # the whole tick: the step is there
    assert stats["snoozes"] == 1 and len(fake.of("chat.postMessage")) == posted + 1
    assert "snoozes" not in (athena.db.kv_get("health", "tick_errors") or {})


async def test_with_the_flag_off_no_card_comes_back_and_the_tick_has_no_such_step(tmp_path):
    athena, bot, fake = desk(tmp_path)
    case_id, d = await draft_on_case(athena)
    await press(bot, "ULEAD", "snooze_1h", d)
    quiet(athena, case_id)
    athena.config.features[FLAG] = False
    posted = len(fake.of("chat.postMessage"))
    assert await card_actions.tick(athena, at=now() + timedelta(hours=2)) == 0
    assert "snoozes" not in await athena.tick() and len(fake.of("chat.postMessage")) == posted
    assert len(athena.db.kv_items(card_actions.SNOOZE_NS)) == 1  # kept for when it is on again


async def test_each_snooze_ends_when_it_says_in_the_persons_own_time_zone(tmp_path):
    athena, bot, fake, case_id = await lets_athena_send(tmp_path)
    athena.config.timezone = "Europe/Berlin"
    update_profile(athena.db, "lead", by="test", timezone="Asia/Dhaka")
    with athena.db.session() as s:  # Ali's profile names no time zone: the team's counts
        ali = s.get(User, "agent")
        ali.profile = {k: v for k, v in (ali.profile or {}).items() if k != "timezone"}
    lena, ali = athena.identity.get("lead"), athena.identity.get("agent")
    d = await reply(athena, case_id, confidence=0.5)

    def snoozed(who: Any, choice: str) -> tuple[str, str]:
        athena.db.kv_set(card_actions.SNOOZE_NS, d.id, None)  # each time as if it were the first
        line = card_actions.snooze(athena, d.id, d.revision, who, choice, via="slack", at=NOON)
        return line, athena.db.kv_get(hands_off.NS, case_id)["until"]

    assert snoozed(lena, "snooze_1h") == ("Snoozed by Lena Lead until 13:00.", "2026-12-24T07:00:00Z")  # noon in Dhaka
    assert snoozed(lena, "snooze_3h") == ("Snoozed by Lena Lead until 15:00.", "2026-12-24T09:00:00Z")
    assert snoozed(lena, "snooze_tomorrow") == ("Snoozed by Lena Lead until 25 Dec 11:00.", "2026-12-25T05:00:00Z")
    assert snoozed(ali, "snooze_tomorrow") == ("Snoozed by Ali Agent until 25 Dec 11:00.", "2026-12-25T10:00:00Z")
    with pytest.raises(card_actions.Refused):
        card_actions.snooze(athena, d.id, d.revision, lena, "snooze_forever", via="slack", at=NOON + timedelta(days=2))


# ----- Stop ----------------------------------------------------------------------------------------------------------------


async def test_stop_cancels_the_scheduled_send_and_the_card_says_so(tmp_path):
    athena, bot, fake, case_id, d = await sending_itself(tmp_path)
    await press(bot, "ULEAD", "stop", d)
    send = planned(athena, d)
    assert (send.status, send.decided_by, send.reason) == ("cancelled", "lead", "stopped from slack")
    update = fake.of("chat.update")[-1]  # the same card stays, and can still be decided
    assert update["ts"] == "100.0002" and summary(update).endswith(f"\n{STOPPED}") and "Sends itself" not in summary(update)
    assert [said(e) for e in rows_of(update["blocks"])[0]] == ["Approve", "Redraft…", "Edit…", "Skip", "Investigate"] and buttons(update)[0]["value"] == key(d)
    assert status(athena, d) == "pending" and len(remembered(athena, d.id)) == 1 and whispers(fake) == []
    (row,) = audits(athena, "autosend.cancelled")
    assert (row.actor, row.detail["note"]) == ("lead", "stopped from slack")
    assert await athena.supervisor.autosend.tick(now() + autosend.DELAY + timedelta(seconds=1)) == 0 and status(athena, d) == "pending"
    assert await cards.settle(athena) == 0 and len(fake.of("chat.update")) == 2  # up to date: the tick leaves it alone


@pytest.mark.parametrize("what", ["stop", "snooze_1h"])
async def test_too_late_to_stop_a_send_is_told_and_changes_nothing(tmp_path, what):
    athena, bot, fake, case_id, d = await sending_itself(tmp_path)
    with athena.db.session() as s:  # the supervisor's tick took it this moment: it is on its way out
        s.scalars(select(AutoSend).where(AutoSend.draft_id == d.id)).one().status = "sending"
    await press(bot, "ULEAD", what, d)
    (told,) = whispers(fake)
    assert told.startswith("Too late") and planned(athena, d).status == "sending"
    assert len(fake.of("chat.update")) == 1 and len(remembered(athena, d.id)) == 1 and status(athena, d) == "pending"
    assert athena.db.kv_items(hands_off.NS) == {} and athena.db.kv_items(card_actions.SNOOZE_NS) == {}
    assert audits(athena, "autosend.cancelled") == [] and audits(athena, "case.snoozed") == []


async def test_stop_with_nothing_scheduled_says_so(tmp_path):
    athena, bot, fake = desk(tmp_path)
    _, d = await draft_on_case(athena)
    await press(bot, "ULEAD", "stop", d)
    assert whispers(fake) == ["Nothing is scheduled to send for this draft."] and fake.of("chat.update") == []
    assert status(athena, d) == "pending"


# ----- who may ---------------------------------------------------------------------------------------------------------------


async def squad(tmp_path: Any) -> tuple[Athena, Any, FakeSlack, str, Draft]:
    """Lena (a Lead), Vera (a Viewer) and Omar, an Engineer whose team works Dokan only. A reply waits on a Klasio
    ticket of Lena's, scheduled to send itself."""
    athena, bot, fake = desk(tmp_path, features={"accounts": True, "team_scope": True, "auto_send": True})
    athena.products.sync(["Klasio", "Dokan"])
    ids = {p.slug: p.id for p in athena.products.all()}
    with athena.db.session() as s:
        s.get(Product, ids["klasio"]).settings = {"auto_send": "all"}
    update_profile(athena.db, "lead", by="test", auto_send="all", auto_send_permitted=True)
    people = {}
    for slack_id, role, name in (("UVERA", "viewer", "Vera Viewer"), ("UOMAR", "engineer", "Omar Engineer")):
        user, _ = athena.accounts.create(email=f"{role}@example.com", role=role, name=name, by=CLI)
        athena.accounts.update(user.id, by=CLI, slack_user_id=slack_id)
        people[role] = user.id
    team = athena.access.create_team("Dokan squad", by="lead")
    athena.access.set_members(team.id, [people["engineer"]], by="lead")
    athena.access.set_products(team.id, [ids["dokan"]], by="lead")
    case_id = (await athena.ingest(message_event(body="How do I reset my password?", product="Klasio"))).case_id
    with athena.db.session() as s:
        s.get(Case, case_id).assignee = "lead"
    d = await reply(athena, case_id, confidence=0.9, meta=CHECKED)
    assert planned(athena, d).status == "scheduled"
    return athena, bot, fake, case_id, d


@pytest.mark.parametrize("what", ["skip", "snooze_3h", "stop", "again"])
@pytest.mark.parametrize("user, why", [("UVERA", "you can't approve this draft"), ("UOMAR", "draft not found"), ("UX", "isn't mapped")])
async def test_a_viewer_a_person_without_the_product_and_a_stranger_change_nothing(tmp_path, what, user, why):
    athena, bot, fake, case_id, d = await squad(tmp_path)
    if what == "again":  # the button is on the card Lena skipped
        await press(bot, "ULEAD", "skip", d)
    before = (status(athena, d), planned(athena, d).status, athena.db.kv_items(hands_off.NS), athena.db.kv_items(card_actions.SNOOZE_NS),
              len(fake.of("chat.update")), remembered(athena, d.id))
    await press(bot, user, what, d)
    assert (status(athena, d), planned(athena, d).status, athena.db.kv_items(hands_off.NS), athena.db.kv_items(card_actions.SNOOZE_NS),
            len(fake.of("chat.update")), remembered(athena, d.id)) == before
    assert athena._tasks == {} and audits(athena, "case.draft_asked") == [] and len(audits(athena, "case.skipped")) == int(what == "again")
    told = fake.of("chat.postEphemeral")[-1]
    assert told["user"] == user and why in told["text"]
    verb = {"skip": "skip", "snooze_3h": "snooze", "stop": "stop", "again": "draft_again"}[what]
    if user == "UX":
        (row,) = audits(athena, "card.unmapped_user")
        assert (row.actor, row.case_id, row.detail) == ("slack:UX", case_id, {"draft_id": d.id, "verb": verb, "via": "slack"})
    else:
        (row,) = audits(athena, "card.denied")
        who = athena.identity.find_by_chat("slack", user).id
        assert (row.actor, row.case_id, row.detail) == (who, case_id, {"draft_id": d.id, "verb": verb, "reason": why, "via": "slack"})


async def test_a_person_who_may_not_approve_that_level_cannot_skip_it(tmp_path):
    athena, bot, fake = desk(tmp_path)
    _, d = await draft_on_case(athena)
    await press(bot, "UJUN", "skip", d)  # may approve up to L2; a reply to a customer is L3
    assert status(athena, d) == "pending" and "can't approve this draft" in whispers(fake)[-1]
    assert athena.db.kv_items(hands_off.NS) == {} and len(audits(athena, "card.denied")) == 1


@pytest.mark.parametrize("what", ["skip", "snooze_1h", "stop"])
async def test_a_button_of_the_new_card_on_any_other_draft_does_nothing(tmp_path, what):
    athena, bot, fake = desk(tmp_path)
    case_id = (await athena.ingest(message_event())).case_id
    waiting = await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="reply", body="Hi Priya, it ran.", case_id=case_id))
    action = await athena.dispatcher.submit(athena.dispatcher.create_draft(
        kind="action", body="Restart the shop", case_id=case_id, required_level=4, action={"tool": "restart_site", "input": {}}))
    await press(bot, "ULEAD", what, action)  # a card that has no such button: someone made the press up
    assert whispers(fake) == ["That button doesn't belong on this draft's card."]
    assert [status(athena, x) for x in (waiting, action)] == ["pending", "pending"] and athena.db.kv_items(hands_off.NS) == {}
    await click(bot, "ULEAD", SKIP, "not-a-draft")
    assert whispers(fake)[-1] == "That button doesn't name a draft. Open the console instead."
    await choose(bot, "ULEAD", "snooze_next_year", key(waiting))
    assert whispers(fake)[-1] == "That choice isn't on this card any more." and status(athena, waiting) == "pending"
    assert athena.db.kv_items(hands_off.NS) == {}


async def test_a_button_that_names_another_revision_changes_nothing(tmp_path):
    athena, bot, fake = desk(tmp_path)
    _, d = await draft_on_case(athena)
    await click(bot, "ULEAD", SKIP, f"{d.id}:{d.revision + 1}:{d.content_hash[:16]}")
    assert whispers(fake) == ["That button doesn't match its draft. Open the console instead."]
    assert status(athena, d) == "pending" and athena.db.kv_items(hands_off.NS) == {} and fake.of("chat.update") == []


async def test_with_the_flag_off_a_press_of_the_new_buttons_does_nothing(tmp_path):
    athena, bot, fake = desk(tmp_path)
    _, d = await draft_on_case(athena)
    athena.config.features[FLAG] = False
    calls = len(fake.calls)
    for what in ("skip", "snooze_1h", "stop", "again"):
        await press(bot, "ULEAD", what, d)
        await press(bot, "UX", what, d)
    assert status(athena, d) == "pending" and len(fake.calls) == calls and athena.db.kv_items(hands_off.NS) == {}
    assert athena.db.kv_items(card_actions.SNOOZE_NS) == {} and athena._tasks == {}
    assert [audits(athena, a) for a in ("card.unmapped_user", "card.denied", "case.skipped", "case.snoozed", "case.draft_asked")] == [[]] * 5


# ----- a card that is out of date ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("what", ["skip", "snooze_1h", "stop"])
async def test_a_card_whose_draft_was_replaced_says_it_is_out_of_date_and_changes_nothing(tmp_path, what):
    athena, bot, fake = desk(tmp_path)
    case_id, d = await draft_on_case(athena)
    newer = athena.dispatcher.edit(d.id, body="Hi Priya, fixed for good.", editor="lead")
    await press(bot, "ULEAD", what, d)  # the old revision's card
    assert whispers(fake) == ["This card is out of date. Replaced by r2 (edited by Lena Lead)"]
    assert status(athena, newer) == "pending" and "withdrawn" not in athena.dispatcher.get(d.id).meta
    assert athena.db.kv_items(hands_off.NS) == {} and athena.db.kv_items(card_actions.SNOOZE_NS) == {}
    assert audits(athena, "case.skipped") == [] and audits(athena, "case.snoozed") == []
    (update,) = updates_of(fake)  # and the card stops asking, now
    assert closed(update) == "Replaced by r2 (edited by Lena Lead)" and remembered(athena, d.id) == []
    assert await cards.settle(athena) == 0 and len(fake.of("chat.update")) == 1


async def test_a_card_the_tick_had_given_up_is_closed_when_someone_presses_it(tmp_path):
    athena, bot, fake = desk(tmp_path)
    _, d = await draft_on_case(athena)
    await athena.dispatcher.reject(d.id, "lead", note="Shorter", via="web")
    athena.db.kv_set(cards.NS, d.id, [])  # three refused updates ago, the tick stopped trying this card
    await press(bot, "ULEAD", "skip", d)
    assert whispers(fake) == ["This card is out of date. Rejected by Lena Lead: Shorter"]
    assert closed(updates_of(fake)[-1]) == "Rejected by Lena Lead: Shorter" and remembered(athena, d.id) == []


@pytest.mark.parametrize("what", ["skip", "snooze_1h", "stop"])
async def test_a_press_on_a_card_the_tick_had_given_up_still_changes_that_card(tmp_path, what):
    athena, bot, fake, case_id, d = await sending_itself(tmp_path)
    athena.db.kv_set(cards.NS, d.id, [])  # older than seven days, or refused three times: the tick no longer knows this card
    before = len(updates_of(fake))
    await press(bot, "ULEAD", what, d)
    (update,) = updates_of(fake)[before:]  # the card that was pressed says what happened, like any other
    if what == "stop":
        assert summary(update).endswith(f"\n{STOPPED}") and [said(e) for e in rows_of(update["blocks"])[0]] == ["Approve", "Redraft…", "Edit…", "Skip", "Investigate"]
        assert [c["ts"] for c in remembered(athena, d.id)] == ["100.0002"]  # its draft waits: the tick keeps it up to date again
    else:
        assert re.fullmatch(SKIPPED if what == "skip" else SNOOZED, line_of(update)) and remembered(athena, d.id) == []
        assert [said(e) for e in buttons(update)] == (["Draft it after all"] if what == "skip" else [])
    await press(bot, "ULEAD", what, d)  # delivered twice: the card was written once
    assert len(updates_of(fake)) == before + 1 and whispers(fake) == []


async def test_a_card_whose_draft_is_on_its_way_out_keeps_its_buttons_until_it_is_known_how_that_ended(tmp_path):
    athena, bot, fake = desk(tmp_path)
    _, d = await draft_on_case(athena)
    with athena.db.session() as s:  # approved a moment ago, the delivery still in flight
        s.get(Draft, d.id).status = "approved"
        s.add(Approval(draft_id=d.id, revision=d.revision, content_hash=d.content_hash, approver="lead", decision="approve", via="web"))
    await press(bot, "ULEAD", "skip", d)
    assert whispers(fake) == ["This card is out of date. It is being decided right now: the card says how that ended in a moment."]
    assert fake.of("chat.update") == [] and len(remembered(athena, d.id)) == 1 and status(athena, d) == "approved"


async def test_a_card_whose_draft_is_gone_says_so(tmp_path):
    athena, bot, fake = desk(tmp_path)
    await draft_on_case(athena)
    await click(bot, "ULEAD", SKIP, "drf_000000000000:1:0123456789abcdef")
    assert whispers(fake) == ["Not done: draft not found"] and fake.of("chat.update") == []


# ----- pressed twice ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("what, done", [("skip", "case.skipped"), ("snooze_3h", "case.snoozed"), ("stop", "autosend.cancelled")])
async def test_a_button_pressed_twice_does_its_work_once(tmp_path, what, done):
    athena, bot, fake, case_id, d = await sending_itself(tmp_path)
    element = {"action_id": {"skip": SKIP, "stop": STOP}.get(what, MORE)}
    if what in ("skip", "stop"):
        element["value"] = key(d)
    else:
        element.update(type="static_select", selected_option={"value": f"{what}|{key(d)}"})
    p = {"type": "block_actions", "user": {"id": "ULEAD"}, "container": {"channel_id": "CSUP", "message_ts": "100.0002"}, "actions": [element]}
    body = urlencode({"payload": json.dumps(p)}).encode()
    await bot.handle_webhook(body, signed(body, json_body=False))  # Slack does not tell a second delivery from the first
    await bot.handle_webhook(body, signed(body, json_body=False))
    await bot.drain()
    state = (status(athena, d), planned(athena, d).status, athena.db.kv_items(hands_off.NS), athena.db.kv_items(card_actions.SNOOZE_NS))
    updates = fake.of("chat.update")
    assert len(updates) == 2 and len(audits(athena, done)) == 1 and whispers(fake) == []  # the card: scheduled, then this
    await press(bot, "ULEAD", what, d)  # and once more, later
    assert (status(athena, d), planned(athena, d).status, athena.db.kv_items(hands_off.NS), athena.db.kv_items(card_actions.SNOOZE_NS)) == state
    assert fake.of("chat.update") == updates and len(audits(athena, done)) == 1 and whispers(fake) == []
    assert len(audits(athena, "draft.dismissed")) == int(what == "skip") and len(audits(athena, "autosend.cancelled")) == int(what != "skip")
    if what == "stop":
        assert summary(updates[-1]).endswith(f"\n{STOPPED}")
    else:
        assert re.fullmatch(SKIPPED if what == "skip" else SNOOZED, line_of(updates[-1]))


async def test_a_second_snooze_of_a_snoozed_draft_keeps_the_first(tmp_path):
    athena, bot, fake = desk(tmp_path)
    case_id, d = await draft_on_case(athena)
    lena = athena.identity.get("lead")
    first = card_actions.snooze(athena, d.id, d.revision, lena, "snooze_1h", via="slack")
    until = athena.db.kv_get(hands_off.NS, case_id)["until"]
    assert card_actions.snooze(athena, d.id, d.revision, lena, "snooze_3h", via="slack") == first
    assert athena.db.kv_get(hands_off.NS, case_id)["until"] == until and len(audits(athena, "case.snoozed")) == 1


async def pressed_early(athena: Athena, case_id: str, press_it: Any) -> Draft:
    """A reply whose card is out while another channel is still being told: `press_it` is what happens in that moment,
    before auto-send has looked at the draft."""
    dm, _ = second_slack(athena)
    tell, pressed = dm.notify, []

    async def slow(text: str, **told: Any) -> None:
        if told.get("draft") and not pressed:
            pressed.append(told["draft"]["id"])
            await press_it(approval_key(told["draft"]))
        await tell(text, **told)

    dm.notify = slow
    d = await reply(athena, case_id, confidence=0.9, meta=CHECKED)
    assert pressed == [d.id]
    return d


@pytest.mark.parametrize("what", ["rewrite", "assign", "redraft", "edit"])
async def test_a_draft_taken_in_hand_before_auto_send_has_looked_at_it_does_not_send_itself(tmp_path, monkeypatch, what):
    athena, bot, fake, case_id = await lets_athena_send(tmp_path)

    async def fails(*_: Any, **kw: Any) -> str:
        raise rewrites.CannotRewrite("The AI took too long.")

    monkeypatch.setattr(rewrites, "compose", fails)  # the draft waits for a person also when nothing came of it

    async def press_it(value: str) -> None:
        if what == "assign":
            await choose(bot, "ULEAD", "assign:me", value)
        elif what == "rewrite":
            await choose(bot, "ULEAD", "shorter", value)
        else:
            await click(bot, "ULEAD", card_actions.REDRAFT if what == "redraft" else card_actions.EDIT, value)

    d = await pressed_early(athena, case_id, press_it)
    assert planned(athena, d) is None
    assert audits(athena, "autosend.held")[-1].detail["reason"] == "in_hand"
    assert await athena.supervisor.autosend.tick(now() + autosend.DELAY + timedelta(seconds=1)) == 0
    assert status(athena, d) == "pending" and athena.connectors.get("desk").sent == []


@pytest.mark.parametrize("what", [card_actions.REDRAFT, card_actions.EDIT])
async def test_opening_redraft_or_edit_stops_the_automatic_send_and_the_card_says_so(tmp_path, what):
    athena, bot, fake, case_id, d = await sending_itself(tmp_path)
    await click(bot, "ULEAD", what, key(d))
    assert len(fake.of("views.open")) == 1 and planned(athena, d).status == "cancelled"
    assert summary(fake.of("chat.update")[-1]).endswith(f"\n{STOPPED}")
    assert await athena.supervisor.autosend.tick(now() + autosend.DELAY + timedelta(seconds=1)) == 0 and status(athena, d) == "pending"


@pytest.mark.parametrize("what", [card_actions.REDRAFT, card_actions.EDIT])
async def test_redraft_and_edit_are_too_late_once_the_reply_is_going_out(tmp_path, what):
    athena, bot, fake, case_id, d = await sending_itself(tmp_path)
    with athena.db.session() as s:
        s.scalars(select(AutoSend).where(AutoSend.draft_id == d.id)).one().status = "sending"
    await click(bot, "ULEAD", what, key(d))
    assert whispers(fake)[0].startswith("Too late to ") and fake.of("views.open") == []
