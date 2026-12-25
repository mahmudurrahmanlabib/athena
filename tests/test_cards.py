"""Approval cards in chat that keep up with their drafts (features.card_actions, cards.py). Slack as in test_slack.py."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena import autosend, cards
from athena.config import ConnectorConfig
from athena.connectors.base import ConnectorSet
from athena.connectors.chat_bot import MAX_BODY, Button, ChatMessage
from athena.db import Approval, Case, Draft, Outbound, Product, now
from athena.db_autosend import AutoSend
from athena.dispatch import AUTO_SEND, IN_FLIGHT_GRACE, DispatchError
from athena.events import SET_ASIDE, UNJUDGED
from athena.helpdesk import parse_time
from athena.profile import update_profile
from athena.runtime import Athena
from athena.web.app import create_app
from test_mattermost import BASE as MATTERMOST
from test_mattermost import FakeMattermost
from test_slack import SECRET, FakeSlack, build, click, draft_on_case, rows_of, said

from conftest import message_event

FLAG = "card_actions"
NOON = datetime(2026, 12, 24, 6, 0)  # 12:00 in Dhaka, where these tests' team works


def desk(tmp_path: Any, *, on: bool = True, features: dict[str, bool] | None = None, **slack: Any) -> tuple[Athena, Any, FakeSlack]:
    """Athena with the Slack bot of test_slack.py, and the flag on unless `on` is False."""
    return build(tmp_path, features={FLAG: on, **(features or {})}, **slack)


def remembered(athena: Athena, draft_id: str) -> list[dict[str, Any]]:
    return list(athena.db.kv_get(cards.NS, draft_id) or [])


class Refusing(FakeSlack):
    """Slack that takes a card and then refuses to change it (the message was deleted, the bot left the channel)."""

    def __call__(self, r: httpx.Request) -> httpx.Response:
        if r.url.path.endswith("/chat.update"):
            self.calls.append(("chat.update", json.loads(r.content)))
            return httpx.Response(200, json={"ok": False, "error": "message_not_found"})
        return super().__call__(r)


class Unreachable(FakeSlack):
    """Slack that takes a card and then can't be reached to change it: no answer, or an answer that says "not now"."""

    def __init__(self, how: Any) -> None:
        super().__init__()
        self.how = how

    def __call__(self, r: httpx.Request) -> httpx.Response:
        if r.url.path.endswith("/chat.update"):
            self.calls.append(("chat.update", json.loads(r.content)))
            if isinstance(self.how, int):
                return httpx.Response(self.how, json={"ok": False})
            raise self.how("no answer", request=r)
        return super().__call__(r)


def second_slack(athena: Athena, fake: FakeSlack | None = None, **settings: Any) -> tuple[Any, FakeSlack]:
    """A second Slack bot beside the first: one person's DM (`threads: false`), where every card is its own message."""
    cfg = ConnectorConfig(type="slack", name="dm", bot_token="xoxb-test", signing_secret=SECRET, channel="D0LENA", threads=False,
                          **settings)
    bot = ConnectorSet([cfg], athena.ctx).get("dm")
    athena.connectors.add(bot)
    fake = fake or FakeSlack()
    bot._http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    return bot, fake


def mattermost(athena: Athena, **settings: Any) -> tuple[Any, FakeMattermost]:
    """A Mattermost bot beside the Slack one: another surface with its own cards."""
    athena.config.features["mattermost_bot"] = True
    cfg = ConnectorConfig(type="mattermost", name="mattermost", url=MATTERMOST, bot_token="mm-bot-token", channel="chsupport",
                          action_token="act-secret", websocket=False, **settings)
    bot = ConnectorSet([cfg], athena.ctx).get("mattermost")
    athena.connectors.add(bot)
    fake = FakeMattermost()
    bot._http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    return bot, fake


def closed(update: dict[str, Any]) -> str:
    """The one line a closed Slack card ends with. It has no buttons left."""
    assert not any(b["type"] == "actions" for b in update["blocks"])
    last = update["blocks"][-1]
    assert last["type"] == "context"
    return last["elements"][0]["text"]


def buttons(card: dict[str, Any]) -> list[dict[str, Any]]:
    return [e for b in card["blocks"] if b["type"] == "actions" for e in b["elements"]]


def without_rows(card: dict[str, Any]) -> dict[str, Any]:
    """A posted card without its rows of buttons: everything the reviewer reads."""
    return {**card, "blocks": [b for b in card["blocks"] if b["type"] != "actions"]}


def summary(card: dict[str, Any]) -> str:
    return card["blocks"][0]["text"]["text"]


async def approve(athena: Athena, d: Draft, *, by: str = "lead", via: str = "web") -> Draft:
    return await athena.dispatcher.approve(d.id, by, revision=d.revision, content_hash=d.content_hash, via=via)


def quiet(athena: Athena, case_id: str) -> None:
    """Nothing on this case for the loop to work, so a whole tick starts no run."""
    with athena.db.session() as s:
        s.get(Case, case_id).needs_attention = False


def key(d: Draft) -> str:
    """What the Approve button of this draft's card carries."""
    return f"{d.id}:{d.revision}:{d.content_hash[:16]}"


async def draft_on_case_again(athena: Athena, n: int = 2) -> tuple[str, Draft]:
    """Another customer's case with a waiting reply."""
    case_id = (await athena.ingest(message_event(body="Site is slow", thread=f"t{n}", key=f"k{n}"))).case_id
    d = await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="reply", body="Hi, we cleared the cache.", case_id=case_id))
    return case_id, d


# ----- remembering --------------------------------------------------------------------------------------------------


async def test_with_the_flag_on_a_posted_card_is_remembered(tmp_path):
    athena, bot, fake = desk(tmp_path)
    _, d = await draft_on_case(athena)
    (card,) = remembered(athena, d.id)
    assert (card["connector"], card["channel"], card["ts"]) == ("slack", "CSUP", "100.0002")
    assert abs((now() - parse_time(card["at"])).total_seconds()) < 60
    assert list(athena.db.kv_items(cards.NS)) == [d.id]  # the case's thread parent is no card


async def test_with_the_flag_off_nothing_is_stored_and_the_card_is_the_same(tmp_path):
    athena, bot, fake = desk(tmp_path, on=False)
    _, d = await draft_on_case(athena)
    assert athena.db.kv_items(cards.NS) == {}
    before = fake.of("chat.postMessage")[-1]
    await cards.announce(athena, d)  # with the flag off this module posts nothing either
    assert len(fake.of("chat.postMessage")) == 2

    athena.config.features[FLAG] = True
    await cards.announce(athena, d)  # the same draft's card again, now with the flag on: only its rows of buttons differ
    after = fake.of("chat.postMessage")[-1]
    assert len(fake.of("chat.postMessage")) == 3 and without_rows(after) == without_rows(before)
    assert [said(e) for e in rows_of(before["blocks"])[0]] == ["Approve", "Reject", "Edit in console"]
    assert [[said(e) for e in row] for row in rows_of(after["blocks"])] == [["Approve", "Redraft…", "Edit…", "Skip", "Investigate"], ["Quick rewrite", "More", "Edit in console"]]
    assert [c["ts"] for c in remembered(athena, d.id)] == ["100.0003"]


async def test_a_notice_without_a_draft_is_not_remembered_as_a_card(tmp_path):
    athena, bot, fake = desk(tmp_path)
    case_id, d = await draft_on_case(athena)
    # What a rework run that wrote nothing tells the team (rework._say_no_draft): kind "approval", no draft attached.
    await athena.dispatcher.notify_team(f"No new draft on {case_id} \"Help\" after Lena Lead's reject.", case=case_id, kind="approval")
    assert len(fake.of("chat.postMessage")) == 3
    assert list(athena.db.kv_items(cards.NS)) == [d.id] and len(remembered(athena, d.id)) == 1


def test_kv_items_lists_one_namespace(athena):
    athena.db.kv_set("one", "a", {"n": 1})
    athena.db.kv_set("one", "b", [2])
    athena.db.kv_set("two", "a", "other")
    assert athena.db.kv_items("one") == {"a": {"n": 1}, "b": [2]}
    assert athena.db.kv_items("none") == {}


# ----- settling: a card closes when its draft was decided somewhere else ---------------------------------------------


@pytest.mark.parametrize("via, where", [("web", "the console"), ("api", "the console"), ("telegram", "Telegram"), ("cli", "the terminal")])
async def test_a_draft_approved_elsewhere_closes_its_slack_card_and_says_who_and_where(tmp_path, via, where):
    athena, bot, fake = desk(tmp_path)
    _, d = await draft_on_case(athena)
    await approve(athena, d, via=via)
    assert await cards.settle(athena) == 1
    (update,) = fake.of("chat.update")
    assert (update["channel"], update["ts"]) == ("CSUP", "100.0002")
    assert closed(update) == f"Approved by Lena Lead in {where} (r1): sent"
    assert "Hi Priya, we re-ran the backup" in json.dumps(update["blocks"])  # the card still shows what was sent
    assert athena.db.kv_items(cards.NS) == {}
    assert await cards.settle(athena) == 0 and len(fake.of("chat.update")) == 1  # forgotten: never updated twice


async def test_a_card_closed_by_a_click_is_not_written_again_and_the_drafts_other_cards_name_slack(tmp_path):
    athena, bot, fake = desk(tmp_path)
    dm, direct = second_slack(athena)  # the same draft's card in Lena's own DM
    _, d = await draft_on_case(athena)
    assert [c["connector"] for c in remembered(athena, d.id)] == ["slack", "dm"]
    await click(bot, "ULEAD", "athena_approve", key(d))
    assert closed(fake.of("chat.update")[-1]) == "✅ Approved by Lena Lead (r1): sent"
    assert [c["connector"] for c in remembered(athena, d.id)] == ["dm"]  # the card that was clicked is done with
    assert await cards.settle(athena) == 1
    assert len(fake.of("chat.update")) == 1  # it keeps the words the click gave it: no second wording a tick later
    assert closed(direct.of("chat.update")[-1]) == "Approved by Lena Lead in Slack (r1): sent"
    assert athena.db.kv_items(cards.NS) == {}


async def test_a_rejected_cards_own_message_is_not_written_again_either(tmp_path):
    athena, bot, fake = desk(tmp_path)
    _, d = await draft_on_case(athena)
    await bot.decide(user="ULEAD", verb="reject", value=key(d), channel="CSUP", message_id="100.0002", note="Shorter")
    assert "Rejected by Lena Lead: Shorter" in closed(fake.of("chat.update")[-1])
    assert await cards.settle(athena) == 0 and len(fake.of("chat.update")) == 1 and athena.db.kv_items(cards.NS) == {}


async def test_a_card_clicked_by_the_first_of_two_approvers_is_closed_by_the_tick_with_what_became_of_the_draft(tmp_path):
    athena, bot, fake = desk(tmp_path)
    for r in athena.config.reviewers:  # everyone here may approve the most restricted actions
        r.max_level = 5
    assert athena.policy.approvals_required(5) == 2  # an install without the pager: two people approve one
    case_id = (await athena.ingest(message_event())).case_id
    d = await athena.dispatcher.submit(athena.dispatcher.create_draft(
        kind="action", body="Rotate the API key", case_id=case_id, required_level=5, action={"tool": "rotate_key", "input": {}}))
    await click(bot, "ULEAD", "athena_approve", key(d))
    assert closed(fake.of("chat.update")[-1]) == "✅ Approved by Lena Lead (r1): pending"
    assert athena.dispatcher.get(d.id).status == "pending"  # it waits for the second reviewer
    assert len(remembered(athena, d.id)) == 1  # so its card is not done with: the click's line is not how this ends
    assert await cards.settle(athena) == 0 and len(fake.of("chat.update")) == 1  # and it keeps that line while it waits
    await athena.dispatcher.reject(d.id, "agent", note="Not now", via="web")
    assert await cards.settle(athena) == 1
    assert closed(fake.of("chat.update")[-1]) == "Rejected by Ali Agent: Not now" and athena.db.kv_items(cards.NS) == {}


async def test_a_click_that_decided_nothing_leaves_the_card_to_the_tick(tmp_path):
    athena, bot, fake = desk(tmp_path)
    _, d = await draft_on_case(athena)
    await click(bot, "UJUN", "athena_approve", key(d))  # may not approve L3: told so, and the card stays as it is
    assert fake.of("chat.update") == [] and len(remembered(athena, d.id)) == 1
    await approve(athena, d)
    assert await cards.settle(athena) == 1


async def test_with_the_flag_off_a_click_closes_its_card_as_it_always_did(tmp_path):
    athena, bot, fake = desk(tmp_path, on=False)
    _, d = await draft_on_case(athena)
    await click(bot, "ULEAD", "athena_approve", key(d))
    assert closed(fake.of("chat.update")[-1]) == "✅ Approved by Lena Lead (r1): sent" and athena.db.kv_items(cards.NS) == {}


async def test_a_draft_that_was_sent_automatically_closes_its_card_with_the_time(tmp_path):
    athena, bot, fake = desk(tmp_path)
    athena.config.timezone = "Asia/Dhaka"
    _, d = await draft_on_case(athena)
    await approve(athena, d, via=AUTO_SEND)
    with athena.db.session() as s:  # the stored time, moved: sent at 08:15 UTC, a quarter past two in Dhaka
        s.scalars(select(Outbound).where(Outbound.draft_id == d.id)).one().sent_at = datetime(2026, 12, 24, 8, 15)
    assert cards.outcome_line(athena, athena.dispatcher.get(d.id), at=datetime(2026, 12, 24, 8, 16)) == "Sent automatically at 14:15"
    assert await cards.settle(athena) == 1  # whenever this runs: the day is named once it is no longer that day
    assert re.fullmatch(r"Sent automatically at (24 Dec )?14:15", closed(fake.of("chat.update")[-1]))


async def test_a_card_closed_on_a_later_day_names_the_day_it_was_sent(tmp_path):
    athena, bot, fake = desk(tmp_path)
    athena.config.timezone = "Asia/Dhaka"
    _, d = await draft_on_case(athena)
    await approve(athena, d, via=AUTO_SEND)
    with athena.db.session() as s:  # sent at 19:30 UTC, which is 01:30 on the 25th in Dhaka
        s.scalars(select(Outbound).where(Outbound.draft_id == d.id)).one().sent_at = datetime(2026, 12, 24, 19, 30)
    assert cards.outcome_line(athena, athena.dispatcher.get(d.id), at=datetime(2026, 12, 24, 19, 31)) == "Sent automatically at 01:30"
    assert cards.outcome_line(athena, athena.dispatcher.get(d.id), at=datetime(2026, 12, 26, 3, 0)) == "Sent automatically at 25 Dec 01:30"


async def test_a_rejected_drafts_card_says_who_and_why_with_contact_details_hidden(tmp_path):
    athena, bot, fake = desk(tmp_path)
    _, d = await draft_on_case(athena)
    said = "Ask which plan.\nShe wrote from priya@example.com and +1 555 123 4567. " + "x" * 300
    await athena.dispatcher.reject(d.id, "lead", note=said, via="web")
    assert await cards.settle(athena) == 1
    line = closed(fake.of("chat.update")[-1])
    assert line.startswith("Rejected by Lena Lead: Ask which plan. She wrote from [email] and [phone]. xxx")
    assert len(line) == len("Rejected by Lena Lead: ") + 200 and line.endswith("…")

    _, other = await draft_on_case_again(athena)
    await athena.dispatcher.reject(other.id, "lead", via="web")
    await cards.settle(athena)
    assert closed(fake.of("chat.update")[-1]) == "Rejected by Lena Lead: no reason given"


async def test_a_replaced_drafts_card_names_the_revision_and_the_person_who_edited_it(tmp_path):
    athena, bot, fake = desk(tmp_path)
    _, d = await draft_on_case(athena)
    newer = athena.dispatcher.edit(d.id, body="Hi Priya, fixed for good.", editor="lead")
    assert await cards.settle(athena) == 1
    update = fake.of("chat.update")[-1]
    assert update["ts"] == "100.0002" and closed(update) == f"Replaced by r{newer.revision} (edited by Lena Lead)"
    assert "re-ran the backup" in json.dumps(update["blocks"])  # the card it closes is the old revision's


async def test_a_replaced_drafts_card_says_when_the_customer_wrote_again(tmp_path):
    athena, bot, fake = desk(tmp_path)
    case_id, d = await draft_on_case(athena)
    await athena.ingest(message_event(body="It failed again last night", key="m2"))  # intake sets the waiting draft aside
    assert SET_ASIDE in athena.dispatcher.get(d.id).meta
    newer = await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="reply", body="Hi Priya, we found the cause.",
                                                                          case_id=case_id))
    assert await cards.settle(athena) == 1
    assert closed(fake.of("chat.update")[-1]) == f"Replaced by r{newer.revision}: the customer wrote again"
    assert [c["ts"] for c in remembered(athena, newer.id)] == ["100.0003"] and list(athena.db.kv_items(cards.NS)) == [newer.id]


async def test_a_draft_the_customer_overtook_closes_its_card_before_a_new_one_is_written(tmp_path):
    athena, bot, fake = desk(tmp_path)
    _, d = await draft_on_case(athena)
    await athena.ingest(message_event(body="It failed again last night", key="m2"))
    assert await cards.settle(athena) == 1
    assert closed(fake.of("chat.update")[-1]) == "No longer waiting: the customer wrote again"


async def test_a_dismissed_drafts_card_says_who_dismissed_it_and_why(tmp_path):
    athena, bot, fake = desk(tmp_path)
    _, d = await draft_on_case(athena)
    athena.recheck.dismiss([d.id], actor="lead", reason="I'll call her on +1 555 123 4567 myself", via="web")
    assert await cards.settle(athena) == 1
    assert closed(fake.of("chat.update")[-1]) == "Dismissed by Lena Lead: I'll call her on [phone] myself"


async def test_a_withdrawn_drafts_card_says_why(tmp_path):
    athena, bot, fake = desk(tmp_path)
    case_id, d = await draft_on_case(athena)
    athena.dispatcher.withdraw(d.id, actor="athena", code="answered", reason="Sam already answered this in the helpdesk", via="send")
    # A newer draft on the same thread does not make the withdrawn one "replaced": it left review before that.
    await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="reply", body="Hi Priya, one more thing.", case_id=case_id))
    assert await cards.settle(athena) == 1
    assert closed(fake.of("chat.update")[-1]) == "Withdrawn: Sam already answered this in the helpdesk"


async def test_a_failed_send_closes_the_card_and_never_claims_nothing_was_sent_when_that_is_unknown(tmp_path):
    athena, bot, fake = desk(tmp_path)
    _, d = await draft_on_case(athena)
    athena.connectors.get("desk").fail_next = True
    with pytest.raises(DispatchError):
        await approve(athena, d)
    assert athena.dispatcher.get(d.id).status == "failed"
    assert cards.outcome_line(athena, athena.dispatcher.get(d.id)) == "Not sent: delivery failed. The console has the details."
    with athena.db.session() as s:  # the helpdesk never said whether it arrived (DeliveryUnknown)
        s.scalars(select(Outbound).where(Outbound.draft_id == d.id)).one().status = "unknown"
    assert await cards.settle(athena) == 1
    assert closed(fake.of("chat.update")[-1]) == ("Not confirmed: it may or may not have reached the customer. Check the conversation "
                                                  "before sending again.")


async def test_any_other_end_says_the_status(tmp_path):
    athena, bot, fake = desk(tmp_path)
    _, d = await draft_on_case(athena)
    with athena.db.session() as s:
        s.get(Draft, d.id).status = "superseded"  # set aside with nothing that says why or by what
    assert await cards.settle(athena) == 1
    assert closed(fake.of("chat.update")[-1]) == "No longer waiting (superseded)."


async def test_a_pending_drafts_card_is_not_touched(tmp_path):
    athena, bot, fake = desk(tmp_path)
    _, d = await draft_on_case(athena)
    before = remembered(athena, d.id)
    assert await cards.settle(athena) == 0
    assert fake.of("chat.update") == [] and remembered(athena, d.id) == before


async def test_an_approved_draft_on_its_way_out_keeps_its_card_until_it_is_known_how_it_ended(tmp_path):
    athena, bot, fake = desk(tmp_path)
    _, d = await draft_on_case(athena)
    with athena.db.session() as s:  # approved a moment ago, the delivery still in flight
        row = s.get(Draft, d.id)
        row.status = "approved"
        s.add(Approval(draft_id=d.id, revision=d.revision, content_hash=d.content_hash, approver="lead", decision="approve", via="web"))
    assert await cards.settle(athena) == 0 and fake.of("chat.update") == [] and len(remembered(athena, d.id)) == 1
    # Still approved and unsent long after: it will not go out by itself, so the card stops asking.
    assert await cards.settle(athena, at=now() + IN_FLIGHT_GRACE + timedelta(minutes=1)) == 1
    assert closed(fake.of("chat.update")[-1]) == "No longer waiting (approved)."


async def test_a_draft_the_callback_may_put_back_keeps_its_card_while_that_is_decided(tmp_path):
    athena, bot, fake = desk(tmp_path)
    case_id, d = await draft_on_case(athena)
    await athena.ingest(message_event(body="Any update?", key="m2"))
    with athena.db.session() as s:  # alone mode: the callback has not judged this message yet (events.note_unjudged)
        case = s.get(Case, case_id)
        case.meta = {**case.meta, UNJUDGED: [{"id": "msg_1", "at": now().isoformat()}]}
    assert await cards.settle(athena) == 0 and fake.of("chat.update") == []
    with athena.db.session() as s:  # judged: new information, so the draft stays set aside
        case = s.get(Case, case_id)
        case.meta = {k: v for k, v in case.meta.items() if k != UNJUDGED}
    assert await cards.settle(athena) == 1


async def test_two_cards_of_one_draft_on_two_chat_connectors_are_both_closed(tmp_path):
    athena, bot, fake = desk(tmp_path)
    mm, posts = mattermost(athena)
    _, d = await draft_on_case(athena)
    assert [(c["connector"], c["channel"], c["ts"]) for c in remembered(athena, d.id)] == [("slack", "CSUP", "100.0002"),
                                                                                         ("mattermost", "chsupport", "post2")]
    await approve(athena, d)
    assert await cards.settle(athena) == 2
    assert closed(fake.of("chat.update")[-1]) == "Approved by Lena Lead in the console (r1): sent"
    (patch,) = posts.of("PUT", "/posts/post2/patch")
    (attachment,) = patch["props"]["attachments"]
    assert "actions" not in attachment and attachment["text"].endswith("Approved by Lena Lead in the console (r1): sent")
    assert athena.db.kv_items(cards.NS) == {}


async def test_a_discord_card_in_its_cases_thread_is_closed_where_it_lives(tmp_path):
    import test_discord as discord

    athena, bot, chat, _, case = await discord.asked(tmp_path, features={"discord_bot": True, FLAG: True})
    d = await discord.drafted(athena, case.id)
    (shown,) = [m for msgs in chat.messages.values() for m in msgs if m.get("components") and "Approval needed" in m["content"]]
    assert chat.channels[shown["channel_id"]]["parent_id"] == discord.TEAM  # the card went into the case's own thread
    assert [(c["connector"], c["channel"], c["ts"]) for c in remembered(athena, d.id)] == [
        ("discord-bot", shown["channel_id"], shown["id"])]
    await approve(athena, d)
    assert await cards.settle(athena) == 1
    ((path, patch),) = [(p, b) for m, p, b in chat.calls if m == "PATCH"]
    assert path == f"/channels/{shown['channel_id']}/messages/{shown['id']}"  # a thread's messages are reached through the thread
    assert patch["components"] == [] and patch["content"].endswith("Approved by Lena Lead in the console (r1): sent")
    assert athena.db.kv_items(cards.NS) == {}


async def test_a_card_slack_refuses_to_update_is_tried_three_times_and_the_others_still_close(tmp_path, caplog):
    athena, bot, fake = desk(tmp_path)
    dm, refusing = second_slack(athena, Refusing())
    case_id, d = await draft_on_case(athena)
    await athena.dispatcher.reject(d.id, "lead", note="No", via="web")
    quiet(athena, case_id)
    with caplog.at_level(logging.WARNING, logger="athena.cards"):
        stats = await athena.tick()  # the whole tick: the step is there, and a card that fails does not break it
        assert stats["cards"] == 1 and "cards" not in (athena.db.kv_get("health", "tick_errors") or {})
        assert closed(fake.of("chat.update")[-1]) == "Rejected by Lena Lead: No" and len(refusing.of("chat.update")) == 1
        assert [(c["connector"], c["failures"]) for c in remembered(athena, d.id)] == [("dm", 1)]
        assert await cards.settle(athena) == 0
        assert [(c["connector"], c["failures"]) for c in remembered(athena, d.id)] == [("dm", 2)]
        assert await cards.settle(athena) == 0  # the third failure: the card is given up
        assert athena.db.kv_items(cards.NS) == {} and len(refusing.of("chat.update")) == 3
        assert await cards.settle(athena) == 0
    assert len(refusing.of("chat.update")) == 3 and len(fake.of("chat.update")) == 1
    said = [r.getMessage() for r in caplog.records if r.name == "athena.cards"]
    assert len(said) == 3 and all(d.id in line and "dm" in line and "\n" not in line for line in said)
    assert "Priya" not in caplog.text and "backup" not in caplog.text  # no customer text, no draft text


@pytest.mark.parametrize("how", [httpx.ConnectTimeout, httpx.ReadTimeout, 503, 429])
async def test_while_slack_cannot_be_reached_its_cards_wait_and_it_is_tried_once_a_tick(tmp_path, how, caplog):
    athena, bot, fake = desk(tmp_path)
    dm, away = second_slack(athena, Unreachable(how))
    _, d = await draft_on_case(athena)
    _, other = await draft_on_case_again(athena)
    await approve(athena, d)
    await approve(athena, other)
    with caplog.at_level(logging.WARNING, logger="athena.cards"):
        for _ in range(4):  # longer than a refused card is given: an outage is not the card's fault
            await cards.settle(athena)
    assert len(fake.of("chat.update")) == 2  # the channel's own cards closed on the first tick
    assert len(away.of("chat.update")) == 4  # one try a tick, not one per card: a Slack that hangs must not hold the tick up
    assert [(c["connector"], c.get("failures")) for c in remembered(athena, d.id) + remembered(athena, other.id)] == [("dm", None)] * 2
    said = [r.getMessage() for r in caplog.records if r.name == "athena.cards"]
    assert len(said) == 4 and all("dm" in line and "Priya" not in line for line in said)

    working = FakeSlack()
    dm._http = httpx.AsyncClient(transport=httpx.MockTransport(working))  # Slack is back
    assert await cards.settle(athena) == 2 and athena.db.kv_items(cards.NS) == {}
    assert closed(working.of("chat.update")[-1]) == "Approved by Lena Lead in the console (r1): sent"


@pytest.mark.parametrize("how", [httpx.ConnectTimeout, httpx.ReadTimeout, 503, 429])
async def test_while_discord_cannot_be_reached_its_cards_wait_and_it_is_tried_once_a_tick(tmp_path, how, caplog):
    import test_discord as discord

    athena, bot, chat, _, case = await discord.asked(tmp_path, features={"discord_bot": True, FLAG: True})
    d = await discord.drafted(athena, case.id)
    await cards.announce(athena, d)  # a second card of the same draft, in the same thread
    out = remembered(athena, d.id)
    assert len(out) == 2
    await approve(athena, d)

    def no_answer() -> Any:
        """What Discord's own client makes of it: "could not reach", "didn't answer", "a problem of its own", "slow down"."""
        if how == 429:
            return httpx.Response(429, json={"message": "You are being rate limited.", "retry_after": 60.0})
        return httpx.Response(how, json={}) if isinstance(how, int) else how("no answer")

    for card in out:
        chat.fail[("PATCH", f"/channels/{card['channel']}/messages/{card['ts']}")] = [no_answer() for _ in range(4)]
    with caplog.at_level(logging.WARNING, logger="athena.cards"):
        for _ in range(4):  # longer than a refused card is given: an outage is not the card's fault
            assert await cards.settle(athena) == 0
    assert [(c["connector"], c.get("failures")) for c in remembered(athena, d.id)] == [("discord-bot", None)] * 2
    # One try a tick, not one per card: a Discord that hangs must not hold the tick up. Told to slow down for a minute,
    # Discord's client does not even ask again.
    assert len([path for method, path, _ in chat.calls if method == "PATCH"]) == (1 if how == 429 else 4)
    said = [r.getMessage() for r in caplog.records if r.name == "athena.cards"]
    assert len(said) == 4 and all("discord-bot" in line and "Priya" not in line and "given up" not in line for line in said)

    chat.fail.clear()
    bot.api._paused.clear()  # Discord is back, and the minute it asked for is over
    assert await cards.settle(athena) == 2 and athena.db.kv_items(cards.NS) == {}
    assert [body["content"].endswith("Approved by Lena Lead in the console (r1): sent") for method, _, body in chat.calls
            if method == "PATCH"][-2:] == [True, True]


async def test_a_card_discord_refuses_to_update_is_still_given_up_after_three_tries(tmp_path):
    import test_discord as discord

    athena, bot, chat, _, case = await discord.asked(tmp_path, features={"discord_bot": True, FLAG: True})
    d = await discord.drafted(athena, case.id)
    (card,) = remembered(athena, d.id)
    await approve(athena, d)
    gone = [chat.no(404, 10008, "Unknown Message") for _ in range(3)]  # the message was deleted: Discord's own clear no
    chat.fail[("PATCH", f"/channels/{card['channel']}/messages/{card['ts']}")] = gone
    assert await cards.settle(athena) == 0 and [c["failures"] for c in remembered(athena, d.id)] == [1]
    assert await cards.settle(athena) == 0 and [c["failures"] for c in remembered(athena, d.id)] == [2]
    assert await cards.settle(athena) == 0 and athena.db.kv_items(cards.NS) == {} and gone == []


async def test_a_card_whose_connector_is_gone_is_given_up_after_three_ticks(tmp_path):
    athena, bot, fake = desk(tmp_path)
    dm, direct = second_slack(athena)
    _, d = await draft_on_case(athena)
    athena.connectors.remove("dm")
    await approve(athena, d)
    assert await cards.settle(athena) == 1 and [c["connector"] for c in remembered(athena, d.id)] == ["dm"]
    await cards.settle(athena)
    await cards.settle(athena)
    assert athena.db.kv_items(cards.NS) == {} and direct.of("chat.update") == []


async def test_a_remembered_card_that_names_no_channel_is_given_up_like_any_card_that_cannot_be_updated(tmp_path):
    athena, bot, fake = desk(tmp_path)
    _, d = await draft_on_case(athena)
    athena.db.kv_set(cards.NS, d.id, [{"connector": "slack", "ts": "100.0002", "at": now().isoformat() + "Z"}])  # a damaged entry
    await approve(athena, d)
    assert await cards.settle(athena) == 0 and [c["failures"] for c in remembered(athena, d.id)] == [1]
    assert await cards.settle(athena) == 0 and [c["failures"] for c in remembered(athena, d.id)] == [2]
    assert await cards.settle(athena) == 0 and athena.db.kv_items(cards.NS) == {} and fake.of("chat.update") == []


async def test_cards_older_than_seven_days_are_dropped_without_an_update(tmp_path):
    athena, bot, fake = desk(tmp_path)
    _, d = await draft_on_case(athena)
    await approve(athena, d)
    assert await cards.settle(athena, at=now() + timedelta(days=7, minutes=1)) == 0
    assert fake.of("chat.update") == [] and athena.db.kv_items(cards.NS) == {}


async def test_a_tick_updates_at_most_twenty_cards_and_the_rest_follow(tmp_path):
    athena, bot, fake = desk(tmp_path)
    _, d = await draft_on_case(athena)
    for _ in range(24):  # the same draft shown again and again
        await cards.announce(athena, d)
    assert len(remembered(athena, d.id)) == 25
    await approve(athena, d)
    assert await cards.settle(athena) == 20 and len(remembered(athena, d.id)) == 5
    assert await cards.settle(athena) == 5 and athena.db.kv_items(cards.NS) == {}


async def test_with_the_flag_off_the_tick_updates_nothing(tmp_path):
    athena, bot, fake = desk(tmp_path)
    case_id, d = await draft_on_case(athena)
    await approve(athena, d)
    quiet(athena, case_id)
    athena.config.features[FLAG] = False
    stats = await athena.tick()
    assert "cards" not in stats and fake.of("chat.update") == [] and len(remembered(athena, d.id)) == 1
    assert await cards.settle(athena) == 0 and fake.of("chat.update") == []


async def test_a_draft_that_is_gone_is_forgotten(tmp_path):
    athena, bot, fake = desk(tmp_path)
    cards.remember(athena, "drf_gone", "slack", "CSUP", "100.0009")
    assert await cards.settle(athena) == 0
    assert fake.of("chat.update") == [] and athena.db.kv_items(cards.NS) == {}


# ----- closing a card now, and moving it to another draft --------------------------------------------------------------


async def test_close_updates_the_cards_at_once_and_forgets_them(tmp_path):
    athena, bot, fake = desk(tmp_path)
    mm, posts = mattermost(athena)
    _, d = await draft_on_case(athena)
    await cards.close(athena, d.id, "Skipped by Lena Lead <!channel>. Athena leaves this ticket to you.")
    (update,) = fake.of("chat.update")
    assert update["ts"] == "100.0002" and closed(update) == "Skipped by Lena Lead &lt;!channel&gt;. Athena leaves this ticket to you."
    assert len(posts.of("PUT", "/posts/post2/patch")) == 1
    assert athena.db.kv_items(cards.NS) == {}
    assert athena.dispatcher.get(d.id).status == "pending"  # closing a card decides nothing about its draft

    await cards.close(athena, d.id, "Skipped by Lena Lead.")  # the click arrived twice
    assert len(fake.of("chat.update")) == 1 and len(posts.of("PUT", "/posts/post2/patch")) == 1


async def test_a_closed_card_keeps_the_buttons_close_was_given_and_no_other(tmp_path):
    athena, bot, fake = desk(tmp_path)
    mm, posts = mattermost(athena)
    _, d = await draft_on_case(athena)
    again = Button("Draft it after all", "athena_card_again", key(d))
    await cards.close(athena, d.id, "Skipped by Lena Lead.", buttons=[again])
    (update,) = fake.of("chat.update")
    *_, line, row = update["blocks"]
    assert line == {"type": "context", "elements": [{"type": "mrkdwn", "text": "Skipped by Lena Lead."}]}
    assert row["type"] == "actions" and row["elements"] == [
        {"type": "button", "action_id": "athena_card_again", "value": key(d), "text": {"type": "plain_text", "text": "Draft it after all"}}]
    assert [b["action_id"] for b in buttons(update)] == ["athena_card_again"]  # Approve and Reject are gone
    (patch,) = posts.of("PUT", "/posts/post2/patch")  # a surface that shows no such button closes its card as it always did
    assert "actions" not in patch["props"]["attachments"][0] and patch["props"]["attachments"][0]["text"].endswith("Skipped by Lena Lead.")
    assert athena.db.kv_items(cards.NS) == {}

    _, other = await draft_on_case_again(athena)
    await approve(athena, other)
    assert await cards.settle(athena) == 2  # and a card the tick closes never gains one
    assert closed(fake.of("chat.update")[-1]) == "Approved by Lena Lead in the console (r1): sent"


async def test_a_card_closed_without_words_still_loses_its_buttons(tmp_path):
    athena, bot, fake = desk(tmp_path)
    _, d = await draft_on_case(athena)
    await cards.close(athena, d.id, " ")
    assert closed(fake.of("chat.update")[-1]) == "No longer waiting." and athena.db.kv_items(cards.NS) == {}


async def test_two_closes_at_the_same_moment_update_the_card_once(tmp_path):
    athena, bot, fake = desk(tmp_path)
    _, d = await draft_on_case(athena)

    async def slack_takes_a_moment(r: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0)  # the second close gets its turn while the first one's update is on its way
        return fake(r)

    bot._http = httpx.AsyncClient(transport=httpx.MockTransport(slack_takes_a_moment))
    await asyncio.gather(cards.close(athena, d.id, "Skipped by Lena Lead."), cards.close(athena, d.id, "Skipped by Lena Lead."))
    assert len(fake.of("chat.update")) == 1 and athena.db.kv_items(cards.NS) == {}


async def test_a_card_that_could_not_be_closed_stays_for_the_tick_to_close(tmp_path):
    athena, bot, fake = desk(tmp_path)
    dm, refusing = second_slack(athena, Refusing())
    _, d = await draft_on_case(athena)
    athena.recheck.dismiss([d.id], actor="lead", reason="I'll handle it myself", via="slack")
    await cards.close(athena, d.id, "Skipped by Lena Lead.")
    assert closed(fake.of("chat.update")[-1]) == "Skipped by Lena Lead."
    assert [(c["connector"], c["failures"]) for c in remembered(athena, d.id)] == [("dm", 1)]
    working = FakeSlack()
    dm._http = httpx.AsyncClient(transport=httpx.MockTransport(working))  # Slack answers again
    assert await cards.settle(athena) == 1
    assert closed(working.of("chat.update")[-1]) == "Dismissed by Lena Lead: I'll handle it myself"
    assert athena.db.kv_items(cards.NS) == {}


async def test_with_the_flag_off_close_updates_nothing(tmp_path):
    athena, bot, fake = desk(tmp_path)
    _, d = await draft_on_case(athena)
    athena.config.features[FLAG] = False
    await cards.close(athena, d.id, "Skipped by Lena Lead.")
    assert fake.of("chat.update") == [] and len(remembered(athena, d.id)) == 1


async def test_repoint_moves_a_drafts_cards_to_another_draft_and_refresh_shows_it_there(tmp_path):
    athena, bot, fake = desk(tmp_path)
    _, d = await draft_on_case(athena)
    newer = athena.dispatcher.edit(d.id, body="Hi Priya, fixed for good.", editor="lead")
    cards.repoint(athena, d.id, newer.id)
    assert remembered(athena, d.id) == [] and [c["ts"] for c in remembered(athena, newer.id)] == ["100.0002"]
    cards.repoint(athena, d.id, newer.id)  # twice: nothing is left to move
    assert [c["ts"] for c in remembered(athena, newer.id)] == ["100.0002"]

    assert await cards.refresh(athena, newer.id) == 1  # the same message now shows the new revision
    (update,) = fake.of("chat.update")
    assert update["ts"] == "100.0002" and "fixed for good" in json.dumps(update["blocks"])
    assert buttons(update)[0]["value"] == key(newer)
    assert await cards.settle(athena) == 0 and len(fake.of("chat.update")) == 1  # up to date: the tick leaves it alone


async def test_a_repointed_card_nobody_refreshed_is_brought_up_to_date_by_the_tick(tmp_path):
    athena, bot, fake = desk(tmp_path)
    _, d = await draft_on_case(athena)
    newer = athena.dispatcher.edit(d.id, body="Hi Priya, fixed for good.", editor="lead")
    cards.repoint(athena, d.id, newer.id)
    assert await cards.settle(athena) == 1
    (update,) = fake.of("chat.update")
    assert buttons(update)[0]["value"] == key(newer)
    assert await cards.settle(athena) == 0 and len(fake.of("chat.update")) == 1


async def test_refresh_leaves_a_decided_drafts_cards_to_settle(tmp_path):
    athena, bot, fake = desk(tmp_path)
    _, d = await draft_on_case(athena)
    await approve(athena, d)
    assert await cards.refresh(athena, d.id) == 0 and fake.of("chat.update") == []  # buttons are never put back on it


# ----- a draft edited in the console gets a card ----------------------------------------------------------------------


def form_token(client: TestClient, draft_id: str) -> str:
    """Lena's form token, from the page of a draft that waits (it is hers, not the draft's)."""
    found = re.search(r'name="token" value="([^"]+)"', client.get(f"/drafts/{draft_id}", auth=("lead", "t")).text)
    assert found, "no form token on the page"
    return found.group(1)


def edit_in_the_console(client: TestClient, path: str, draft_id: str, body: str, token: str) -> int:
    """Edit a draft through the JSON API or the console's own form. 200 when it was saved, 409 when it was refused."""
    if path == "api":
        return client.post(f"/api/drafts/{draft_id}/edit", json={"body": body}, auth=("lead", "t")).status_code
    r = client.post(f"/ui/drafts/{draft_id}/edit", data={"body": body, "token": token}, auth=("lead", "t"), follow_redirects=False)
    assert r.status_code == 303
    return 409 if "error=" in r.headers["location"] else 200


@pytest.mark.parametrize("path", ["api", "ui"])
def test_a_draft_edited_in_the_console_gets_a_card_for_its_new_revision(tmp_path, path):
    athena, bot, fake = desk(tmp_path)
    _, d = asyncio.run(draft_on_case(athena))
    with TestClient(create_app(athena, run_loop=False)) as client:
        token = form_token(client, d.id)
        assert edit_in_the_console(client, path, d.id, "Hi Priya, fixed for good.", token) == 200
        with athena.db.session() as s:
            newer = s.scalars(select(Draft).where(Draft.thread_key == d.thread_key, Draft.status == "pending")).one()
        card = fake.of("chat.postMessage")[-1]
        assert len(fake.of("chat.postMessage")) == 3 and card["thread_ts"] == "100.0001"  # in the case's thread, like the first
        assert f"draft {newer.id} r2" in card["text"] and "fixed for good" in json.dumps(card["blocks"])
        assert buttons(card)[0]["value"] == key(newer)
        assert [c["ts"] for c in remembered(athena, newer.id)] == ["100.0003"]
        assert edit_in_the_console(client, path, d.id, "Too late.", token) == 409  # the old revision can't be edited again
        assert len(fake.of("chat.postMessage")) == 3  # and a refused edit posts nothing
        assert asyncio.run(cards.settle(athena)) == 1  # the tick closes the old revision's card
    update = fake.of("chat.update")[-1]
    assert update["ts"] == "100.0002" and closed(update) == "Replaced by r2 (edited by Lena Lead)"


@pytest.mark.parametrize("path", ["api", "ui"])
def test_with_the_flag_off_an_edit_in_the_console_posts_no_card(tmp_path, path):
    athena, bot, fake = desk(tmp_path, on=False)
    _, d = asyncio.run(draft_on_case(athena))
    with TestClient(create_app(athena, run_loop=False)) as client:
        assert edit_in_the_console(client, path, d.id, "Hi Priya, fixed for good.", form_token(client, d.id)) == 200
    assert len(fake.of("chat.postMessage")) == 2 and athena.db.kv_items(cards.NS) == {}


# ----- what a card says besides the draft ------------------------------------------------------------------------------


async def first_reply(athena: Athena, case_id: str, body: str, at: datetime) -> Draft:
    """The fixed first reply in Lena's name, sent without a click (first_reply.py), at a time the test knows."""
    d = athena.dispatcher.create_draft(kind="ack", body=body, case_id=case_id, created_by="policy:first_reply",
                                       meta={"act_as": "lead", "stage": "first"})
    await approve(athena, d, via=AUTO_SEND)
    with athena.db.session() as s:
        s.scalars(select(Outbound).where(Outbound.draft_id == d.id)).one().sent_at = at
    return d


def wrote_at(athena: Athena, case_id: str, at: datetime) -> None:
    """When the customer last wrote, moved to a time the test knows."""
    with athena.db.session() as s:
        s.get(Case, case_id).last_inbound_at = at


async def test_a_card_says_what_the_customer_was_already_told(tmp_path):
    athena, bot, fake = desk(tmp_path)
    athena.config.timezone = "Asia/Dhaka"
    case_id = (await athena.ingest(message_event(body="Backups fail"))).case_id
    wrote_at(athena, case_id, datetime(2026, 12, 24, 5, 0))
    await first_reply(athena, case_id, "Hi Priya, thanks for writing.", datetime(2026, 12, 24, 5, 10))
    await first_reply(athena, case_id, "Hi Priya,\n\nI'm looking into it.\nUrgent? Call +1 555 123 4567 or write to help@example.com.",
                      datetime(2026, 12, 24, 5, 30))
    d = athena.dispatcher.create_draft(kind="reply", body="Hi Priya, the backup ran.", case_id=case_id)
    described = athena.dispatcher.describe(d)
    told = "“Hi Priya, I'm looking into it. Urgent? Call [phone] or write to [email].”"  # the latest one, on one line
    assert cards.lines(athena, described, at=NOON) == [f"Customer was told 11:30: {told}"]
    assert cards.lines(athena, described, at=NOON + timedelta(days=1)) == [f"Customer was told 24 Dec 11:30: {told}"]
    wrote_at(athena, case_id, datetime(2026, 12, 24, 5, 45))  # they wrote again: nothing they were told answers that
    assert cards.lines(athena, described, at=NOON) == []


async def test_what_the_customer_was_told_is_cut_at_200_characters(tmp_path):
    athena, bot, fake = desk(tmp_path)
    case_id = (await athena.ingest(message_event(body="Backups fail"))).case_id
    await first_reply(athena, case_id, "word " * 100, now())
    d = athena.dispatcher.create_draft(kind="reply", body="Hi Priya, the backup ran.", case_id=case_id)
    (line,) = cards.lines(athena, athena.dispatcher.describe(d))
    quoted = line.split(": “", 1)[1].removesuffix("”")
    assert len(quoted) == 200 and quoted.endswith("word…")
    await first_reply(athena, case_id, " \n ", now() + timedelta(seconds=1))  # a later message with no words: nothing to quote
    assert cards.lines(athena, athena.dispatcher.describe(d)) == []


async def test_the_line_is_on_the_card_under_the_reviewer_note(tmp_path):
    athena, bot, fake = desk(tmp_path)
    case_id = (await athena.ingest(message_event(body="Backups fail"))).case_id
    await first_reply(athena, case_id, "Hi Priya, I'm on it. Mail help@example.com if it is <urgent>.", now())
    await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="reply", body="Hi Priya, the backup ran.", case_id=case_id,
                                                                  internal_summary="Backup fixed"))
    lines = summary(fake.of("chat.postMessage")[-1]).split("\n")
    assert lines[-2] == "Reviewer note: Backup fixed"
    said = r"“Hi Priya, I'm on it\. Mail \[email\] if it is &lt;urgent&gt;\.”"
    assert re.fullmatch(rf"Customer was told (\d+ \w+ )?\d\d:\d\d: {said}", lines[-1])  # the day too, should midnight fall in between


async def test_a_card_never_quotes_its_own_draft_as_what_the_customer_was_told(tmp_path):
    athena, bot, fake = desk(tmp_path)
    _, d = await draft_on_case(athena)
    await approve(athena, d)
    assert cards.lines(athena, athena.dispatcher.describe(athena.dispatcher.get(d.id))) == []
    await cards.settle(athena)
    assert "Customer was told" not in json.dumps(fake.of("chat.update")[-1])


async def test_a_card_says_when_its_draft_sends_itself_or_why_auto_send_held_it(tmp_path):
    athena, bot, fake = desk(tmp_path)
    athena.config.timezone = "Asia/Dhaka"
    case_id, d = await draft_on_case(athena)
    described = athena.dispatcher.describe(d)
    assert cards.lines(athena, described, at=NOON) == []  # auto-send never looked at it

    def held(reason: str, detail: str, **about: Any) -> None:
        athena.db.audit("test", "athena", "autosend.held", case_id, user_id="lead", mode="all", reason=reason, detail=detail,
                        **{"draft_id": d.id, "revision": d.revision, **about})

    held("low_confidence", "55% is under 80%.", revision=d.revision + 1)  # about another revision
    held("flagged", "Flags: vip.", draft_id="drf_another")  # about another draft on the case
    assert cards.lines(athena, described, at=NOON) == []
    held("low_confidence", "55% is under 80%.")
    assert cards.lines(athena, described, at=NOON) == ["Auto-send held: Athena isn't sure enough of this reply."]
    held("customer_risk", "The customer wrote: I want my money back")  # the latest entry counts, and only its sentence
    assert cards.lines(athena, described, at=NOON) == ["Auto-send held: The customer wrote about a refund, a cancellation or legal action."]

    with athena.db.session() as s:
        s.add(AutoSend(org_id="test", draft_id=d.id, revision=d.revision, content_hash=d.content_hash, case_id=case_id, user_id="lead",
                       mode="all", due_at=datetime(2026, 12, 24, 6, 1)))
    assert cards.lines(athena, described, at=NOON) == ["Sends itself at 12:01"]


async def test_a_card_says_who_stopped_its_automatic_send_while_it_waits(tmp_path):
    athena, bot, fake, case_id = await lets_athena_send(tmp_path)
    d = await reply(athena, case_id, confidence=0.9, meta=CHECKED)
    assert "Sends itself at" in summary(fake.of("chat.update")[-1])
    athena.supervisor.autosend.cancel(d.id, "lead", note="cancelled in the console")  # POST /api/me/auto-sends/…/cancel
    assert cards.lines(athena, athena.dispatcher.describe(d)) == ["Automatic send stopped by Lena Lead."]
    assert await cards.settle(athena) == 1  # the card follows on the tick
    update = fake.of("chat.update")[-1]
    assert summary(update).endswith("\nAutomatic send stopped by Lena Lead.") and "Sends itself" not in summary(update)
    assert "Stop" not in [said(b) for b in buttons(update)]
    await approve(athena, d)
    assert cards.lines(athena, athena.dispatcher.describe(athena.dispatcher.get(d.id))) == []  # decided: nothing about auto-send


async def test_refresh_can_leave_cards_that_already_show_the_draft_as_it_is(tmp_path):
    athena, bot, fake = desk(tmp_path)
    _, d = await draft_on_case(athena)
    assert await cards.refresh(athena, d.id, changed_only=True) == 0 and fake.of("chat.update") == []
    assert await cards.refresh(athena, d.id) == 1  # without it, every card is shown again


async def test_a_card_says_what_it_was_reworked_from(tmp_path):
    athena, bot, fake = desk(tmp_path)
    case_id, old = await draft_on_case(athena)
    await athena.dispatcher.reject(old.id, "lead", note="Shorter", via="web")
    asked = "Shorter, and ask priya@example.com\nwhich plan she is on"
    new = await athena.dispatcher.submit(athena.dispatcher.create_draft(
        kind="reply", body="Hi Priya, which plan are you on?", case_id=case_id, meta={"rework_of": old.id, "rework_note": asked}))
    assert summary(fake.of("chat.postMessage")[-1]).endswith("\nReworked from r1: Shorter, and ask [email] which plan she is on")

    await athena.dispatcher.reject(new.id, "lead", via="web")  # no reason given this time
    await athena.dispatcher.submit(athena.dispatcher.create_draft(
        kind="reply", body="Hi Priya, are you on Pro?", case_id=case_id, meta={"rework_of": new.id, "rework_note": ""}))
    assert summary(fake.of("chat.postMessage")[-1]).endswith("\nReworked after a reject")


async def test_a_card_with_nothing_to_say_has_no_extra_lines(tmp_path):
    athena, bot, fake = desk(tmp_path)
    _, d = await draft_on_case(athena)
    assert cards.lines(athena, athena.dispatcher.describe(d)) == []
    assert summary(fake.of("chat.postMessage")[-1]).split("\n")[-1] == "Reviewer note: Backup fixed"


async def test_every_extra_line_is_masked_and_escaped_on_the_card_whoever_wrote_it(tmp_path):
    athena, bot, fake = build(tmp_path, threads=False, show_contact_details=True)  # even where the reply itself is shown whole
    _, d = await draft_on_case(athena)
    described = {**cards.placed(bot, "#support", athena.dispatcher.describe(d)), "card_lines": ["Call priya@example.com <!channel>"]}
    assert described["show_contact_details"] is True
    assert bot.card_text(described)[0].endswith("\nCall [email] &lt;!channel&gt;")
    # The way to the ticket where it lives stays the summary's last line.
    linked = {**described, "case_link": {"url": "https://desk.example.com/conversation/7", "label": "#7", "title": "Open in FreeScout"}}
    assert bot.card_text(linked)[0].split("\n")[-2:] == ["Call [email] &lt;!channel&gt;",
                                                         "<https://desk.example.com/conversation/7|Open in FreeScout: #7>"]


async def test_a_long_reviewer_note_gives_way_to_the_cards_lines(tmp_path):
    athena, bot, fake = desk(tmp_path)
    case_id, old = await draft_on_case(athena)
    await athena.dispatcher.reject(old.id, "lead", note="Shorter", via="web")
    await athena.dispatcher.submit(athena.dispatcher.create_draft(
        kind="reply", body="Hi Priya, which plan are you on?", case_id=case_id, internal_summary="n" * 4000,
        meta={"rework_of": old.id, "rework_note": "w" * 400}))
    shown = summary(fake.of("chat.postMessage")[-1])
    line = "Reworked from r1: " + "w" * 199 + "…"
    assert shown.endswith("\n" + line)  # whole, inside what Slack shows of one block
    note = next(x for x in shown.split("\n") if x.startswith("Reviewer note: "))
    assert len(note) == len("Reviewer note: ") + 2000 - len(line) - 1 and len(shown) < 2900


ANSWER = "Hi Priya,\n\nYou can reset it from Settings, Account, Reset password. The link in the email works once."
CHECKED = {"verification": {"revision": 1, "status": "verified", "counts": {"supported": 1, "unsupported": 0, "unverifiable": 0}}}


async def lets_athena_send(tmp_path: Any, person: str = "all") -> tuple[Athena, Any, FakeSlack, str]:
    """Lena lets Athena send for her on Klasio (features.auto_send) and owns a new ticket there. Returns the case too."""
    athena, bot, fake = desk(tmp_path, features={"accounts": True, "auto_send": True})
    athena.products.sync(["Klasio"])
    with athena.db.session() as s:
        s.get(Product, athena.products.resolve("Klasio").id).settings = {"auto_send": "all"}
    update_profile(athena.db, "lead", by="test", auto_send=person, auto_send_permitted=True)
    case_id = (await athena.ingest(message_event(body="How do I reset my password?", product="Klasio"))).case_id
    with athena.db.session() as s:
        s.get(Case, case_id).assignee = "lead"
    return athena, bot, fake, case_id


async def reply(athena: Athena, case_id: str, **kw: Any) -> Draft:
    return await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="reply", body=ANSWER, case_id=case_id, **kw))


async def test_the_card_says_it_sends_itself_once_auto_send_has_decided_and_closes_when_it_went(tmp_path):
    athena, bot, fake, case_id = await lets_athena_send(tmp_path)
    d = await reply(athena, case_id, confidence=0.9, meta=CHECKED)
    card = fake.of("chat.postMessage")[-1]
    assert "Sends itself" not in summary(card)  # the card is posted before auto-send looks at the draft (dispatch.submit)
    with athena.db.session() as s:
        row = s.scalars(select(AutoSend).where(AutoSend.draft_id == d.id)).one()
    assert row.status == "scheduled"
    (update,) = fake.of("chat.update")  # the same card, a moment later, in place
    assert (update["channel"], update["ts"]) == ("CSUP", "100.0002")
    assert re.search(rf"\nSends itself at (\d+ \w+ )?{row.due_at:%H:%M}$", summary(update))
    # It can still be decided, and stopped (card_actions.py).
    assert [said(b) for b in buttons(update)] == ["Approve", "Redraft…", "Edit…", "Skip", "Investigate", "Stop", "Quick rewrite", "More", "Edit in console"]
    assert buttons(update)[0]["value"] == key(d)
    assert await cards.settle(athena) == 0 and len(fake.of("chat.update")) == 1  # nothing changed since: left alone

    assert await athena.supervisor.autosend.tick(now() + autosend.DELAY + timedelta(seconds=1)) == 1
    assert await cards.settle(athena) == 1
    assert closed(fake.of("chat.update")[-1]).startswith("Sent automatically at ")


async def test_the_card_says_why_auto_send_held_its_draft(tmp_path):
    athena, bot, fake, case_id = await lets_athena_send(tmp_path)
    d = await reply(athena, case_id, confidence=0.5)
    (update,) = fake.of("chat.update")
    assert update["ts"] == "100.0002" and summary(update).endswith("\nAuto-send held: Athena isn't sure enough of this reply.")
    assert buttons(update)[0]["value"] == key(d)
    assert await cards.settle(athena) == 0 and len(fake.of("chat.update")) == 1


async def test_a_card_is_left_as_posted_when_auto_send_has_nothing_to_say(tmp_path):
    athena, bot, fake, case_id = await lets_athena_send(tmp_path, person="off")  # Lena sends her own replies
    d = await reply(athena, case_id, confidence=0.9, meta=CHECKED)
    assert fake.of("chat.update") == [] and await cards.on_review(athena, d) is None
    assert await cards.settle(athena) == 0 and fake.of("chat.update") == []


async def test_a_send_that_is_skipped_when_due_changes_the_cards_line_on_the_next_tick(tmp_path):
    athena, bot, fake, case_id = await lets_athena_send(tmp_path)
    d = await reply(athena, case_id, confidence=0.9, meta=CHECKED)
    assert "Sends itself at" in summary(fake.of("chat.update")[-1])
    autosend.pause(athena, "lead")  # an Admin stops auto-send before this one is due
    assert await athena.supervisor.autosend.tick(now() + autosend.DELAY + timedelta(seconds=1)) == 0
    assert athena.dispatcher.get(d.id).status == "pending"
    assert await cards.settle(athena) == 1  # the card no longer says it will send itself
    update = fake.of("chat.update")[-1]
    assert "Sends itself" not in summary(update) and summary(update).endswith("\nAuto-send held: An Admin paused auto-send.")
    assert update["ts"] == "100.0002" and buttons(update)[0]["value"] == key(d)  # it waits for a person, on the same card
    assert await cards.settle(athena) == 0 and len(fake.of("chat.update")) == 2


@pytest.mark.parametrize("due", [False, True])
@pytest.mark.parametrize("decision, says", [("approve", "Approved by Lena Lead in Telegram (r1): sent"),
                                            ("reject", "Rejected by Lena Lead: Wrong plan")])
async def test_a_card_closed_after_a_person_decided_says_nothing_about_auto_send(tmp_path, decision, says, due):
    athena, bot, fake, case_id = await lets_athena_send(tmp_path)
    d = await reply(athena, case_id, confidence=0.9, meta=CHECKED)
    assert "Sends itself at" in summary(fake.of("chat.update")[-1])  # scheduled, and the card says so while it waits
    if decision == "approve":  # a person decides inside the minute, somewhere else
        await approve(athena, d, via="telegram")
    else:
        await athena.dispatcher.reject(d.id, "lead", note="Wrong plan", via="web")
    with athena.db.session() as s:  # nothing takes the planned send back when a person decides: it ends when it comes due
        assert s.scalars(select(AutoSend).where(AutoSend.draft_id == d.id)).one().status == "scheduled"
    if due:  # the tick that would have sent it runs before the card is closed: it finds the draft decided and leaves it
        assert await athena.supervisor.autosend.tick(now() + autosend.DELAY + timedelta(seconds=1)) == 0
    assert await cards.settle(athena) == 1
    update = fake.of("chat.update")[-1]
    assert update["ts"] == "100.0002" and closed(update) == says
    assert "Sends itself" not in summary(update) and "Auto-send" not in summary(update)  # a rejected reply is not going out
    assert athena.db.kv_items(cards.NS) == {}


async def test_a_card_approved_with_a_click_does_not_gain_the_auto_send_line_on_the_next_tick(tmp_path):
    athena, bot, fake, case_id = await lets_athena_send(tmp_path)
    d = await reply(athena, case_id, confidence=0.9, meta=CHECKED)
    await click(bot, "ULEAD", "athena_approve", key(d))
    update = fake.of("chat.update")[-1]  # the click's own update, and the last this card gets
    assert closed(update) == "✅ Approved by Lena Lead (r1): sent" and "Sends itself" not in summary(update)
    assert await cards.settle(athena) == 0 and fake.of("chat.update")[-1] == update


async def test_a_card_closed_after_auto_send_held_its_draft_no_longer_says_why(tmp_path):
    athena, bot, fake, case_id = await lets_athena_send(tmp_path)
    d = await reply(athena, case_id, confidence=0.5)
    assert "Auto-send held: Athena isn't sure enough of this reply." in summary(fake.of("chat.update")[-1])
    await approve(athena, d)
    assert await cards.settle(athena) == 1
    update = fake.of("chat.update")[-1]
    assert closed(update) == "Approved by Lena Lead in the console (r1): sent" and "Auto-send" not in summary(update)


async def test_with_the_flag_off_a_card_with_everything_to_say_is_todays_card(tmp_path):
    athena, bot, fake = desk(tmp_path, on=False)
    case_id, old = await draft_on_case(athena)
    await first_reply(athena, case_id, "Hi Priya, I'm on it.", now())
    await athena.dispatcher.reject(old.id, "lead", note="Longer", via="web")
    d = await athena.dispatcher.submit(athena.dispatcher.create_draft(
        kind="reply", body="Hi Priya. " * 320, case_id=case_id, internal_summary="Longer now",
        meta={"rework_of": old.id, "rework_note": "Longer"}))
    off = fake.of("chat.postMessage")[-1]
    assert summary(off).split("\n")[-1] == "Reviewer note: Longer now" and buttons(off)[0]["text"]["text"] == "Approve"
    assert athena.db.kv_items(cards.NS) == {}

    athena.config.features[FLAG] = True
    await cards.announce(athena, d)  # the same draft with the flag on: two lines more, and the button says how much
    on = fake.of("chat.postMessage")[-1]
    extra = summary(on).removeprefix(summary(off)).split("\n")
    assert extra[0] == "" and extra[1].startswith("Customer was told ") and extra[2] == "Reworked from r1: Longer" and len(extra) == 3
    assert buttons(on)[0]["text"]["text"] == "Approve all 3,200 characters"
    # Nothing else differs, but the rows of buttons (card_actions.py): Redraft and Skip say what Reject meant, and the rest
    # of what was there is still there, in its order.
    on["blocks"][0]["text"]["text"] = summary(off)
    buttons(on)[0]["text"]["text"] = "Approve"
    assert without_rows(on) == without_rows(off)
    assert [b for b in buttons(on) if not b["action_id"].startswith("athena_card_")] == [
        b for b in buttons(off) if b["action_id"] != "athena_reject"]


# ----- contact details in one person's own DM (a setting, not the flag) -----------------------------------------------


@pytest.mark.parametrize("settings, whole", [
    ({"threads": False, "show_contact_details": True}, True),
    ({"show_contact_details": True}, False),  # a channel with case threads: never
    ({"threads": False}, False),  # a DM, and nobody asked for it
    ({"threads": False, "show_contact_details": "yes"}, False),  # only a plain true turns it on
])
async def test_the_reply_is_shown_whole_only_with_the_setting_on_a_dm_connector(tmp_path, settings, whole):
    athena, bot, fake = build(tmp_path, **settings)
    case_id = (await athena.ingest(message_event(body="Invoice please", subject="Invoice for priya@example.com"))).case_id
    await athena.dispatcher.submit(athena.dispatcher.create_draft(
        kind="reply", case_id=case_id, internal_summary="Told her to write to billing@example.com",
        body="Hi Priya, write to billing@example.com or call +1 555 123 4567. Your key is sk-ant-abcdefghijklmnop."))
    card = fake.of("chat.postMessage")[-1]
    body = card["blocks"][1]["text"]["text"]
    assert ("billing@example.com" in body and "+1 555 123 4567" in body) is whole
    assert ("[email]" in body or "[phone]" in body) is not whole
    assert "sk-ant-" not in body and "[REDACTED API KEY]" in body  # a secret stays hidden wherever the card goes
    # The case's title, the reviewer note and the notice's own text never show them.
    assert "priya@example.com" not in summary(card) and "billing@example.com" not in summary(card)
    assert summary(card).count("[email]") == 2 and "@example.com" not in card["text"]


# The setting vouches for the bot's own channel and for nowhere else. A `threads: false` bot posts in other places too:
# a product's own channel, a route's, the alert channel, the conversation someone wrote to it in.

CONTACTS = "Hi Priya, write to billing@example.com or call +1 555 123 4567. Your key is sk-ant-abcdefghijklmnop."


def shows_contacts(card: dict[str, Any]) -> bool:
    """Whether a Slack card shows the reply's address and number. A secret is hidden wherever the card goes."""
    text = card["blocks"][1]["text"]["text"]
    assert "sk-ant-" not in text and "[REDACTED API KEY]" in text
    shown = "billing@example.com" in text and "+1 555 123 4567" in text
    assert shown is not ("[email]" in text or "[phone]" in text)
    return shown


async def reply_with_contacts(athena: Athena, *, product: str | None = None, n: int = 1) -> tuple[str, Draft]:
    """A waiting reply that names an address and a number, on a new ticket (of `product`, when one is given)."""
    about = {"product": product} if product else {}
    case_id = (await athena.ingest(message_event(body="Invoice please", thread=f"c{n}", key=f"c{n}", **about))).case_id
    return case_id, await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="reply", case_id=case_id, body=CONTACTS))


def klasio_gets_its_own_channel(athena: Athena) -> None:
    """Someone names a Slack channel for the product on its page (settings.slack_channel): its cards go there."""
    athena.products.sync(["Klasio"])
    with athena.db.session() as s:
        s.get(Product, athena.products.resolve("Klasio").id).settings = {"slack_channel": "C0KLASIO"}


async def test_a_card_that_goes_to_a_products_channel_hides_contact_details(tmp_path):
    athena, bot, fake = build(tmp_path, threads=False, show_contact_details=True)
    klasio_gets_its_own_channel(athena)
    await reply_with_contacts(athena, product="Klasio")
    card = fake.of("chat.postMessage")[-1]
    assert card["channel"] == "C0KLASIO" and not shows_contacts(card)  # a team reads there, whatever the bot's own channel is
    await reply_with_contacts(athena, n=2)  # a ticket of no product: the bot's own channel, where the setting counts
    card = fake.of("chat.postMessage")[-1]
    assert card["channel"] == "#support" and shows_contacts(card)


async def test_a_card_that_a_route_or_the_alert_channel_takes_elsewhere_hides_contact_details(tmp_path):
    athena, bot, fake = build(tmp_path, features={"chat_routing": True}, threads=False, show_contact_details=True,
                              routes=[{"product": "klasio", "channel": "C0ROUTED"}])
    athena.products.sync(["Klasio"])
    await reply_with_contacts(athena, product="Klasio")
    card = fake.of("chat.postMessage")[-1]
    assert card["channel"] == "C0ROUTED" and not shows_contacts(card)
    await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="notice", body=CONTACTS))  # a draft on no ticket
    card = fake.of("chat.postMessage")[-1]
    assert card["channel"] == "#alerts" and not shows_contacts(card)


async def test_a_route_to_the_bots_own_channel_keeps_the_reply_whole(tmp_path):
    # A bot that posts only what its routes send it, into the DM that is also its channel.
    athena, bot, fake = build(tmp_path, features={"chat_routing": True}, threads=False, show_contact_details=True, routes_only=True,
                              routes=[{"notice": ["approval", "new_message"], "channel": "#support"}])
    await reply_with_contacts(athena)
    card = fake.of("chat.postMessage")[-1]
    assert card["channel"] == "#support" and shows_contacts(card)


@pytest.mark.parametrize("flag", [True, False])
async def test_a_card_in_the_bots_own_channel_stays_whole_when_it_is_updated_and_closed(tmp_path, flag):
    athena, bot, fake = desk(tmp_path, on=flag, threads=False, show_contact_details=True)
    _, d = await reply_with_contacts(athena)
    (card,) = fake.of("chat.postMessage")
    assert card["channel"] == "#support" and shows_contacts(card)
    if flag:  # shown again in place, under the id Slack gave the channel: the same place by another name
        assert await cards.refresh(athena, d.id) == 1
        update = fake.of("chat.update")[-1]
        assert update["channel"] == "CSUP" and shows_contacts(update) and buttons(update)
    await click(bot, "ULEAD", "athena_approve", key(d), ts="100.0001")  # a click names the channel by that id too
    update = fake.of("chat.update")[-1]
    assert closed(update) == "✅ Approved by Lena Lead (r1): sent" and shows_contacts(update)
    if flag:  # and a card the tick closes there is whole as well
        _, other = await reply_with_contacts(athena, n=2)
        await approve(athena, other)
        assert await cards.settle(athena) == 1 and shows_contacts(fake.of("chat.update")[-1])
        assert closed(fake.of("chat.update")[-1]) == "Approved by Lena Lead in the console (r1): sent"


async def test_a_card_somewhere_else_stays_hidden_when_it_is_updated_and_closed(tmp_path):
    athena, bot, fake = desk(tmp_path, threads=False, show_contact_details=True)
    klasio_gets_its_own_channel(athena)
    await reply_with_contacts(athena)
    assert shows_contacts(fake.of("chat.postMessage")[-1])  # the bot has shown a reply whole in its own channel
    _, d = await reply_with_contacts(athena, product="Klasio", n=2)
    card = fake.of("chat.postMessage")[-1]
    assert (card["channel"], remembered(athena, d.id)[0]["ts"]) == ("C0KLASIO", "100.0002") and not shows_contacts(card)
    assert await cards.refresh(athena, d.id) == 1
    update = fake.of("chat.update")[-1]
    assert update["channel"] == "C0KLASIO" and not shows_contacts(update)
    await click(bot, "ULEAD", "athena_approve", key(d), channel="C0KLASIO", ts="100.0002")
    update = fake.of("chat.update")[-1]
    assert (update["channel"], closed(update)) == ("C0KLASIO", "✅ Approved by Lena Lead (r1): sent") and not shows_contacts(update)
    _, other = await reply_with_contacts(athena, product="Klasio", n=3)  # and a card the tick closes there stays hidden too
    await approve(athena, other)
    assert await cards.settle(athena) == 1
    update = fake.of("chat.update")[-1]
    assert (update["channel"], closed(update)) == ("C0KLASIO", "Approved by Lena Lead in the console (r1): sent") and not shows_contacts(update)


async def test_a_card_shown_again_in_someone_elses_conversation_hides_contact_details(tmp_path):
    athena, bot, fake = build(tmp_path, threads=False, show_contact_details=True)
    _, d = await reply_with_contacts(athena)
    assert shows_contacts(fake.of("chat.postMessage")[-1])
    # Ali writes "approve drf_…" to the bot in a DM of his own (features.slack_intent) and is shown the card there.
    asked = ChatMessage(user="UAGT", channel="D0ALI", text=f"approve {d.id}", id="200.0001", dm=True)
    await bot.point_at_cards(asked, athena.identity.get("agent"), None, None)
    again = fake.of("chat.postMessage")[-1]
    assert again["channel"] == "D0ALI" and buttons(again)[0]["value"] == key(d) and not shows_contacts(again)


@pytest.mark.parametrize("on", [True, False])
async def test_a_card_shown_again_for_approve_it_is_remembered_and_closed_like_any_card(tmp_path, on):
    athena, bot, fake = desk(tmp_path, on=on)
    _, d = await draft_on_case(athena)
    # Lena writes "approve drf_…" to the bot in her DM (features.slack_intent) and is shown the card again there.
    asked = ChatMessage(user="ULEAD", channel="D0LENA", text=f"approve {d.id}", id="200.0001", dm=True)
    await bot.point_at_cards(asked, athena.identity.get("lead"), None, None)
    again = fake.of("chat.postMessage")[-1]
    assert again["channel"] == "D0LENA" and buttons(again)[0]["value"] == key(d)
    assert [(c["channel"], c["ts"]) for c in remembered(athena, d.id)] == ([("CSUP", "100.0002"), ("D0LENA", "100.0004")] if on else [])
    if not on:  # exactly the card it always was: nothing added, nothing kept
        assert again["blocks"] == bot.blocks(athena.dispatcher.describe(d))
    await approve(athena, d)
    assert await cards.settle(athena) == (2 if on else 0)
    if on:
        (update,) = [u for u in fake.of("chat.update") if u["ts"] == "100.0004"]
        assert update["channel"] == "D0LENA" and closed(update) == "Approved by Lena Lead in the console (r1): sent"


async def test_with_the_flag_on_a_card_shown_again_is_whole_only_in_the_bots_own_channel(tmp_path):
    athena, bot, fake = desk(tmp_path, threads=False, show_contact_details=True)
    _, d = await reply_with_contacts(athena)
    here = ChatMessage(user="ULEAD", channel="CSUP", text=f"approve {d.id}", id="200.0001", dm=True)  # "#support", by its id
    await bot.point_at_cards(here, athena.identity.get("lead"), None, None)
    assert shows_contacts(fake.of("chat.postMessage")[-1])
    elsewhere = ChatMessage(user="UAGT", channel="D0ALI", text=f"approve {d.id}", id="200.0002", dm=True)
    await bot.point_at_cards(elsewhere, athena.identity.get("agent"), None, None)
    assert fake.of("chat.postMessage")[-1]["channel"] == "D0ALI" and not shows_contacts(fake.of("chat.postMessage")[-1])


@pytest.mark.parametrize("on", [True, False])
async def test_a_hello_athena_nudge_card_is_remembered_and_closed_like_any_card(tmp_path, on):
    from test_team import dhaka, opt_in, team

    athena, bot, fake = team(tmp_path)
    athena.config.features[FLAG] = on
    await opt_in(athena, bot)
    _, d = await draft_on_case(athena)
    assert (await athena.team.tick(at=dhaka(9, 30)))["nudges"] == 1  # Lena is at work: the new approval reaches her DM
    nudge = fake.of("chat.postMessage")[-1]
    assert nudge["channel"] == "DULEAD" and buttons(nudge)[0]["value"] == key(d)
    assert [c["channel"] for c in remembered(athena, d.id)] == (["CSUP", "DULEAD"] if on else [])
    assert not on or remembered(athena, d.id)[-1]["ts"] == f"100.{fake.n:04d}"  # the message Slack took last
    if not on:
        assert nudge["blocks"] == bot.blocks(athena.dispatcher.describe(d))
    await approve(athena, d)
    assert await cards.settle(athena) == (2 if on else 0)
    if on:
        assert closed([u for u in fake.of("chat.update") if u["channel"] == "DULEAD"][-1]) == "Approved by Lena Lead in the console (r1): sent"


async def test_a_reply_is_whole_only_where_the_card_was_placed_and_only_on_a_bot_set_to_show_it(tmp_path):
    athena, bot, fake = build(tmp_path)  # the team's channel: case threads, the setting not given
    dm, direct = second_slack(athena, show_contact_details=True)  # Lena's DM, D0LENA
    _, d = await reply_with_contacts(athena)
    assert shows_contacts(direct.of("chat.postMessage")[-1]) and not shows_contacts(fake.of("chat.postMessage")[-1])
    described = athena.dispatcher.describe(d)
    assert not shows_contacts({"blocks": dm.blocks(described)})  # nobody said where this card goes: hidden
    await dm.post("D0ALI", "Approval needed", draft=described)  # as a nudge reaches a teammate's own DM (team.py)
    assert direct.of("chat.postMessage")[-1]["channel"] == "D0ALI" and not shows_contacts(direct.of("chat.postMessage")[-1])
    here = cards.placed(dm, "D0LENA", described)
    assert shows_contacts({"blocks": dm.blocks(here)}) and "show_contact_details" not in described  # the caller's dict is left alone
    assert not shows_contacts({"blocks": bot.blocks(here)})  # the mark means nothing to a bot that is not set to show them
    assert "show_contact_details" not in cards.placed(dm, "C0KLASIO", here)  # decided for each place, never carried along
    assert cards.placed(bot, "#support", described) == described and cards.placed(dm, "", described) == described


async def test_the_id_slack_gave_the_bots_channel_counts_only_while_the_bot_still_points_there(tmp_path):
    athena, bot, fake = build(tmp_path, threads=False, show_contact_details=True)
    _, d = await reply_with_contacts(athena)
    described = athena.dispatcher.describe(d)
    assert cards.placed(bot, "CSUP", described)["show_contact_details"] is True  # "#support", as Slack named it in its answer
    bot.settings["channel"] = "D0OWNER"  # an Admin points the bot at another conversation
    assert "show_contact_details" not in cards.placed(bot, "CSUP", described)
    assert "show_contact_details" not in cards.placed(bot, "#support", described)
    assert cards.placed(bot, "D0OWNER", described)["show_contact_details"] is True
    del bot.settings["channel"]  # no channel of its own: nowhere is its own
    assert cards.placed(bot, "D0OWNER", described) == described


async def test_a_mattermost_bot_shows_the_reply_whole_in_its_own_channel_too(tmp_path):
    athena, bot, fake = build(tmp_path)
    mm, posts = mattermost(athena, threads=False, show_contact_details=True)
    await reply_with_contacts(athena)
    card = posts.of("POST", "/posts")[-1]
    text = card["props"]["attachments"][0]["text"]  # Mattermost's own escape puts a zero-width space after the @
    assert card["channel_id"] == "chsupport" and "billing@\u200bexample.com" in text and "+1 555 123 4567" in text
    assert "[email]" not in text and "[phone]" not in text and "sk-ant-" not in text
    assert not shows_contacts(fake.of("chat.postMessage")[-1])  # the Slack bot beside it was not asked to


# ----- the Approve button says when the card was cut ------------------------------------------------------------------


async def test_the_approve_button_names_the_full_length_when_the_card_was_cut(tmp_path):
    athena, bot, fake = desk(tmp_path)
    case_id = (await athena.ingest(message_event(body="Backups fail"))).case_id
    d = await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="reply", body="Hi Priya. " * 320, case_id=case_id))
    card = fake.of("chat.postMessage")[-1]
    assert "truncated" in card["blocks"][1]["text"]["text"]
    assert [said(b) for b in buttons(card)] == ["Approve all 3,200 characters", "Redraft…", "Edit…", "Skip", "Investigate", "Quick rewrite", "More", "Edit in console"]
    assert buttons(card)[0]["value"] == key(d)

    described = athena.dispatcher.describe(d)
    labelled = {**described, "approve_label": "Run refund"}  # a draft with a label of its own keeps it
    assert buttons({"blocks": bot.blocks(labelled)})[0]["text"]["text"] == "Run refund"
    whole = {**described, "body": "x" * MAX_BODY}  # exactly what the card shows: nothing was cut
    assert buttons({"blocks": bot.blocks(whole)})[0]["text"]["text"] == "Approve"
    athena.config.features[FLAG] = False
    assert buttons({"blocks": bot.blocks(described)})[0]["text"]["text"] == "Approve"
