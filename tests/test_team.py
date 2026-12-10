""""Hello Athena": DM setup, invite codes, DM commands, shift briefings with quests, nudges, handoff, and quiet hours."""

from __future__ import annotations

import itertools
import json
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from athena.db import AuditEvent, Knowledge, QuestLog, TeamMember
from athena.team import FOREVER, parse_days, parse_time
from test_slack import build, send

from conftest import message_event

_ids = itertools.count()
MONDAY = datetime(2026, 11, 16)  # a Monday; Asia/Dhaka is UTC+6, so 03:30 UTC is 09:30 there


def dhaka(hh: int, mm: int = 0, day: datetime = MONDAY) -> datetime:
    """A local Dhaka time on `day`, as the naive UTC the database uses."""
    return day + timedelta(hours=hh - 6, minutes=mm)


def team(tmp_path, **kw: Any):
    athena, bot, fake = build(tmp_path, **kw)
    athena.config.features = {"slack_bot": True, "hello_athena": True}
    athena.config.timezone = "Asia/Dhaka"
    return athena, bot, fake


async def dm(bot, text: str, user: str = "ULEAD") -> None:
    await send(bot, {"type": "event_callback", "event_id": f"Ev{next(_ids)}", "authorizations": [{"user_id": "UBOT", "is_bot": True}],
                     "event": {"type": "message", "channel_type": "im", "user": user, "text": text, "ts": f"{next(_ids)}.1",
                               "channel": f"D{user}"}})


async def press(bot, action: str, value: str = "", user: str = "ULEAD", trigger: str | None = None) -> None:
    from urllib.parse import urlencode

    p = {"type": "block_actions", "user": {"id": user}, "container": {"channel_id": f"D{user}", "message_ts": "9.9"},
         "actions": [{"action_id": action, "value": value}], **({"trigger_id": trigger} if trigger else {})}
    from test_slack import signed

    body = urlencode({"payload": json.dumps(p)}).encode()
    await bot.handle_webhook(body, signed(body, json_body=False))
    await bot.drain()


def last_text(fake) -> str:
    post = fake.of("chat.postMessage")[-1]
    return post["text"] + json.dumps(post.get("blocks") or [])


def member(athena, user: str = "ULEAD") -> TeamMember:
    return athena.team.member("slack", user)


async def opt_in(athena, bot, user: str = "ULEAD") -> TeamMember:
    await dm(bot, "Hello Athena!", user)
    await press(bot, "athena_setup_keep", user=user)
    await press(bot, "athena_setup_notify", "important", user=user)
    await press(bot, "athena_setup_confirm", user=user)
    return member(athena, user)


# ----- setup ------------------------------------------------------------------------------


async def test_hello_athena_sets_up_a_mapped_reviewer(tmp_path):
    athena, bot, fake = team(tmp_path)
    await dm(bot, "hello athena")
    assert "Hi Lena Lead" in last_text(fake) and "Asia/Dhaka" in last_text(fake) and "Keep these" in last_text(fake)
    m = member(athena)
    assert m.principal_id == "lead" and m.dm_channel == "DULEAD" and m.opted_in_at is None
    assert (await athena.team.tick(at=dhaka(10)))["briefings"] == 0  # not opted in yet, so never messaged first

    await press(bot, "athena_setup_keep")
    assert "Important only" in last_text(fake)
    await press(bot, "athena_setup_notify", "all")
    assert "Confirm" in last_text(fake)
    await press(bot, "athena_setup_confirm")
    m = member(athena)
    assert m.opted_in_at is not None and m.notify_level == "all" and m.setup["step"] == "done"
    with athena.db.session() as s:
        assert s.scalars(select(AuditEvent).where(AuditEvent.action == "team.opted_in")).one().actor == "lead"


async def test_hours_come_from_a_form_checked_in_code(tmp_path):
    athena, bot, fake = team(tmp_path)
    await dm(bot, "hello athena")
    await press(bot, "athena_setup_change", trigger="trig-9")
    view = fake.of("views.open")[-1]["view"]
    assert view["callback_id"] == "athena_setup_hours" and [b["block_id"] for b in view["blocks"]] == ["timezone", "days", "hours", "briefing"]

    def submit(values: dict[str, str]) -> Any:
        from urllib.parse import urlencode

        from test_slack import signed

        p = {"type": "view_submission", "user": {"id": "ULEAD"},
             "view": {"callback_id": "athena_setup_hours", "private_metadata": view["private_metadata"],
                      "state": {"values": {k: {k: {"value": v}} for k, v in values.items()}}}}
        body = urlencode({"payload": json.dumps(p)}).encode()
        return body, signed(body, json_body=False)

    body, headers = submit({"timezone": "Mars/Olympus", "days": "sun-thu", "hours": "18:00-09:00", "briefing": "9:15"})
    reply = await bot.handle_webhook(body, headers)
    assert reply.body["response_action"] == "errors" and set(reply.body["errors"]) == {"timezone", "hours"}
    body, headers = submit({"timezone": "Asia/Dhaka", "days": "sun-thu", "hours": "10-19", "briefing": "10:15"})
    assert (await bot.handle_webhook(body, headers)).body is None
    await bot.drain()
    m = member(athena)
    assert (m.timezone, m.work_days, m.work_start, m.work_end, m.briefing_time) == ("Asia/Dhaka", [6, 0, 1, 2, 3], "10:00", "19:00", "10:15")
    assert "Important only" in last_text(fake)  # on to notifications


async def test_typed_settings_work_without_forms(tmp_path):
    athena, bot, fake = team(tmp_path)
    await dm(bot, "hello athena")
    await dm(bot, "set days fri")
    await dm(bot, "set timezone Nowhere/City")
    assert "isn't a time zone" in last_text(fake)
    await dm(bot, "set notify important")
    await dm(bot, "confirm")
    m = member(athena)
    assert m.work_days == [4] and m.opted_in_at is not None


async def test_unmapped_people_link_with_a_one_time_invite_code(tmp_path):
    athena, bot, fake = team(tmp_path)
    await dm(bot, "hello athena", user="UX")
    assert "invite code" in last_text(fake) and member(athena, "UX").principal_id is None
    await dm(bot, "code AAAA-BBBB", user="UX")
    assert "isn't valid" in last_text(fake)
    code = athena.team.invite("agent")
    await dm(bot, f"code {code}", user="UX")
    assert member(athena, "UX").principal_id == "agent" and "Hi Ali Agent" in last_text(fake)
    assert (await bot.principal("UX")).id == "agent"  # their clicks now count as the agent's
    await dm(bot, f"code {code}", user="UNEW")
    assert "isn't valid" in last_text(fake)  # one use only
    with athena.db.session() as s:
        assert len(s.scalars(select(AuditEvent).where(AuditEvent.action == "team.invite_refused")).all()) == 2
    with pytest.raises(ValueError):
        athena.team.invite("nobody")


async def test_dm_commands(tmp_path):
    athena, bot, fake = team(tmp_path)
    await opt_in(athena, bot)
    await dm(bot, "pause")
    assert member(athena).paused_until == FOREVER
    assert (await athena.team.tick(at=dhaka(10)))["briefings"] == 0
    await dm(bot, "resume")
    assert member(athena).paused_until is None
    await dm(bot, "pause 2h")
    assert member(athena).paused_until < FOREVER
    await dm(bot, "resume")
    await dm(bot, "quiet")
    assert member(athena).notify_level == "briefing"
    await dm(bot, "resume")
    assert member(athena).notify_level == "important"
    await dm(bot, "settings")
    assert "Notifications: *important*" in last_text(fake)
    await dm(bot, "help")
    assert "`stop`" in last_text(fake)
    await dm(bot, "stop")
    assert member(athena).opted_in_at is None
    assert (await athena.team.tick(at=dhaka(10, day=MONDAY + timedelta(days=1))))["briefings"] == 0


# ----- the shift --------------------------------------------------------------------------


async def test_briefing_quests_nudges_and_handoff_respect_hours(tmp_path):
    athena, bot, fake = team(tmp_path)
    athena.config.team.nudges_per_hour = 1
    await opt_in(athena, bot)
    case_id = (await athena.ingest(message_event())).case_id
    d1 = await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="reply", body="Fixed it", case_id=case_id))
    with athena.db.session() as s:
        s.add(Knowledge(org_id="test", title="Backups run at 02:00", body="...", status="proposed", product_id=_product(athena)))
    posted = lambda: [p for p in fake.of("chat.postMessage") if p["channel"] == "DULEAD"]  # noqa: E731
    start = len(posted())

    assert await athena.team.tick(at=dhaka(8)) == {"briefings": 0, "nudges": 0, "handoffs": 0}  # before the shift
    assert len(posted()) == start

    stats = await athena.team.tick(at=dhaka(9, 30))
    assert stats["briefings"] == 1 and stats["nudges"] == 1  # the briefing, and one nudge (the hourly limit)
    brief = posted()[start]
    blocks = json.dumps(brief["blocks"])
    assert "Your briefing for 2026-11-16" in blocks and "Streak: 0 days" in blocks
    assert f"{d1.id}" in blocks and "Backups run at 02:00" in blocks and "5 pts" in blocks  # verifying knowledge is an outcome
    assert "10 pts" not in blocks  # approving a draft earns nothing on its own (decision 6)
    assert all(label in blocks for label in ("Open", "Approve", "Snooze", "Done"))
    assert (await athena.team.tick(at=dhaka(9, 40)))["briefings"] == 0  # once a day

    d2 = await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="followup", body="Checking in", case_id=case_id,
                                                                       thread_key="x:followup"))
    assert (await athena.team.tick(at=dhaka(9, 50)))["nudges"] == 0  # the hour's nudge is spent
    assert (await athena.team.tick(at=dhaka(10, 31)))["nudges"] == 1
    assert d2.id in json.dumps(posted()[-1]["blocks"])

    handoff = await athena.team.tick(at=dhaka(18, 10))
    assert handoff["handoffs"] == 1
    team_post = fake.of("chat.postMessage")[-1]
    assert team_post["channel"] == "#alerts" and "Handoff from Lena Lead" in team_post["text"] and "2 approvals pending" in team_post["text"]
    assert "Handoff from Lena Lead" in posted()[-1]["text"]
    count = len(posted())
    assert await athena.team.tick(at=dhaka(18, 20)) == {"briefings": 0, "nudges": 0, "handoffs": 0}
    assert await athena.team.tick(at=dhaka(21)) == {"briefings": 0, "nudges": 0, "handoffs": 0}  # after hours
    saturday = MONDAY + timedelta(days=5)
    await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="reply", body="Weekend", case_id=case_id, thread_key="w"))
    assert await athena.team.tick(at=dhaka(10, day=saturday)) == {"briefings": 0, "nudges": 0, "handoffs": 0}  # day off
    assert len(posted()) == count


async def test_quest_buttons_count_only_real_work(tmp_path):
    athena, bot, fake = team(tmp_path)
    await opt_in(athena, bot)
    await opt_in(athena, bot, user="UJUN")
    case_id = (await athena.ingest(message_event())).case_id
    d = await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="reply", body="Fixed it", case_id=case_id))
    with athena.db.session() as s:
        s.add(Knowledge(org_id="test", title="Proposed fact", body="...", status="proposed", product_id=_product(athena)))
    await athena.team.tick(at=dhaka(9, 30))
    with athena.db.session() as s:
        quests = {q.kind: q for q in s.scalars(select(QuestLog).where(QuestLog.principal_id == "lead"))}
        assert set(quests) == {"approval", "knowledge"}
        assert not s.scalars(select(QuestLog).where(QuestLog.principal_id == "junior", QuestLog.kind == "approval")).all()  # L2 can't

    await press(bot, "athena_quest_done", quests["knowledge"].id)
    assert "still looks open" in last_text(fake)
    await press(bot, "athena_quest_snooze", quests["knowledge"].id)
    await press(bot, "athena_quest_done", quests["approval"].id, user="UJUN")
    assert "isn't yours" in last_text(fake)
    await press(bot, "athena_quest_approve", quests["approval"].id)  # a button without the revision it named approves nothing
    assert athena.dispatcher.get(d.id).status == "pending" and "stale approval" in last_text(fake)
    await press(bot, "athena_quest_approve", f"{quests['approval'].id}:{d.revision}:{d.content_hash[:16]}")
    assert athena.dispatcher.get(d.id).status == "sent" and "points" not in last_text(fake)  # approving earns nothing
    with athena.db.session() as s:
        rows = {q.kind: q for q in s.scalars(select(QuestLog).where(QuestLog.principal_id == "lead"))}
        assert rows["approval"].status == "done" and rows["knowledge"].status == "snoozed"
        rows["approval"].done_at = dhaka(10)  # it happened on Monday, as far as the next briefing knows
        from athena.db import Approval

        s.scalars(select(Approval)).one().created_at = dhaka(10)

    await athena.team.tick(at=dhaka(9, 30, day=MONDAY + timedelta(days=1)))
    tuesday = json.dumps([p for p in fake.of("chat.postMessage") if p["channel"] == "DULEAD"][-1]["blocks"])
    assert "Yesterday: 1 quests done, 1 drafts approved" in tuesday and "Streak: 1 day." in tuesday


async def test_hello_is_just_a_question_when_the_feature_is_off(tmp_path):
    from conftest import response, text_block

    athena, bot, fake = build(tmp_path, script=[response(text_block("Hi! How can I help?"))])
    await dm(bot, "hello athena")
    assert member(athena) is None
    assert fake.of("chat.update")[-1]["text"] == "Hi! How can I help?"
    stats = await athena.tick()
    assert "team" not in stats


def test_parsers():
    assert parse_days("sun-thu") == [6, 0, 1, 2, 3] and parse_days("mon,wed fri") == [0, 2, 4]
    assert parse_time("9") == "09:00" and parse_time("17:30") == "17:30"
    with pytest.raises(ValueError):
        parse_days("funday")
    with pytest.raises(ValueError):
        parse_time("25:00")


def _product(athena) -> str:
    """Knowledge belongs to a product: the one these tests' entries go in."""
    athena.products.sync(["Hosting"])
    return athena.products.find("Hosting").id
