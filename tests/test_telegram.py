"""Telegram as the team's channel: one bad chat doesn't keep a notice from the others, a stale or broken button doesn't
stall polling, and notices hide customers' emails and phone numbers. The Bot API is faked by replacing `_call`."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from typing import Any

import httpx
import pytest

from athena import card_actions, cards, quick_write
from athena.config import Reviewer
from athena.connectors import telegram_cards
from athena.connectors.telegram import Telegram
from athena.db import Draft
from athena.identity import CLI
from athena.runtime import Athena
from test_card_actions import audits, case, finish, planned, status
from test_cards import CHECKED, approve, key, lets_athena_send, remembered, reply

from conftest import FakeClient, make_config, message_event, response, text_block, tool_block


def bot_for(athena: Any, chats: list[int], fail: dict[tuple[str, Any], str] | None = None) -> tuple[Telegram, list[dict[str, Any]]]:
    """A Telegram connector whose Bot API calls are recorded; `fail` maps (method, chat id or callback id) to an error."""
    bot = Telegram("tg", {"bot_token": "1:fake", "team_chat_ids": chats}, athena.ctx)
    calls: list[dict[str, Any]] = []
    updates: list[dict[str, Any]] = []

    async def call(method: str, **payload: Any) -> Any:
        calls.append({"method": method, **payload})
        reason = (fail or {}).get((method, payload.get("chat_id", payload.get("callback_query_id"))))
        if reason:
            raise RuntimeError(f"Telegram {method}: {reason}")
        if method == "getUpdates":
            return [u for u in updates if u["update_id"] >= payload.get("offset", 0)]
        return {"message_id": len(calls)}

    bot._call = call  # type: ignore[method-assign]
    bot.updates = updates  # type: ignore[attr-defined]
    return bot, calls


async def test_one_bad_chat_does_not_block_the_others(athena):
    bot, calls = bot_for(athena, [-100, 123, -200], fail={("sendMessage", 123): "chat not found"})
    await bot.notify("Case gone quiet")  # one chat refused it: no error, so the notice counts as delivered
    assert [c["chat_id"] for c in calls] == [-100, 123, -200]

    dead, _ = bot_for(athena, [123, 456], fail={("sendMessage", 123): "chat not found", ("sendMessage", 456): "bot was kicked"})
    with pytest.raises(RuntimeError) as e:  # every chat refused it: raise, so the outbox keeps it and tries again
        await dead.notify("Case gone quiet")
    assert "123" in str(e.value) and "456" in str(e.value)


async def test_a_stale_button_does_not_stall_polling(athena, monkeypatch):
    d1 = athena.dispatcher.create_draft(kind="reply", body="One", thread_key="t:1")
    d2 = athena.dispatcher.create_draft(kind="reply", body="Two", thread_key="t:2")
    bot, calls = bot_for(athena, [-100], fail={("answerCallbackQuery", "cb-1"): "query is too old and response timeout expired"})
    card = {"chat": {"id": -100}, "message_id": 77}
    bot.updates += [  # type: ignore[attr-defined]
        {"update_id": 10, "callback_query": {"id": "cb-1", "from": {"id": 111}, "data": f"r:{d1.id}:{d1.revision}:{d1.content_hash[:16]}", "message": card}},
        {"update_id": 11, "callback_query": {"id": "cb-2", "from": {"id": 111}, "data": "r:boom:1", "message": card}},
        {"update_id": 12, "callback_query": {"id": "cb-3", "from": {"id": 111}, "data": f"r:{d2.id}:{d2.revision}:{d2.content_hash[:16]}", "message": card}},
    ]
    real = bot._on_decision

    async def on_decision(cq: dict[str, Any]) -> None:
        if cq["data"] == "r:boom:1":
            raise RuntimeError("something unexpected")
        await real(cq)

    monkeypatch.setattr(bot, "_on_decision", on_decision)
    assert await bot.poll() == []
    assert int(bot.cursor("offset", 0)) == 13  # every update is behind us, the broken one too
    assert athena.dispatcher.get(d1.id).status == "rejected"  # a stale button still decides: the dispatcher checks it
    assert athena.dispatcher.get(d2.id).status == "rejected"
    said = [c for c in calls if c["method"] == "sendMessage"]
    assert [c["reply_to_message_id"] for c in said] == [77, 77] and all("Rejected" in c["text"] for c in said)

    calls.clear()
    assert await bot.poll() == []
    assert [c["method"] for c in calls] == ["getUpdates"] and calls[0]["offset"] == 13


async def test_telegram_notices_hide_customer_emails_and_phones(athena):
    bot, calls = bot_for(athena, [-100])
    d = athena.dispatcher.create_draft(kind="reply", body="Hi Priya, we'll call you at +880 1712-345678 or write to priya@example.com.",
                                       internal_summary="Customer priya@example.com asked twice", thread_key="t:1")
    draft = athena.dispatcher.describe(d) | {"case_title": "Refund for priya@example.com (555) 123-4567"}
    await bot.notify("Approval needed for priya@example.com", draft=draft)
    [sent] = calls
    text = sent["text"]
    assert "priya@example.com" not in text and "1712-345678" not in text and "123-4567" not in text
    assert text.count("[email]") == 4 and text.count("[phone]") == 2
    assert sent["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == f"a:{d.id}:{d.revision}:{d.content_hash[:16]}"


async def test_close_on_a_shift_start_card_is_a_persons_click(athena):
    from athena.db import Case

    from conftest import message_event

    case_id = (await athena.ingest(message_event("Checkout is broken"))).case_id
    bot, calls = bot_for(athena, [-100])
    brief = athena.dispatcher.case_brief(case_id)
    for kind in ("shift_start", "ready_to_close"):
        await bot.notify("Waiting for you", case=brief, kind=kind)
        assert calls[-1]["reply_markup"] == {"inline_keyboard": [[{"text": "Close", "callback_data": f"c:{case_id}"}]]}
    await bot.notify("Case gone quiet", case=brief, kind="stalled")
    assert calls[-1]["reply_markup"] is None

    async def press(who: int) -> str:
        await bot._on_decision({"id": "cb", "from": {"id": who}, "data": f"c:{case_id}", "message": {"chat": {"id": -100}, "message_id": 7}})
        with athena.db.session() as s:
            return s.get(Case, case_id).status

    assert await press(999) != "closed" and "not mapped" in calls[-1]["text"]
    assert await press(111) == "closed" and calls[-1]["text"].startswith("Closed")


async def test_a_card_has_an_edit_button_that_opens_the_console(athena):
    d = athena.dispatcher.create_draft(kind="reply", body="Hello", thread_key="t:9")
    bot, calls = bot_for(athena, [-100])
    for base, edit in (("https://athena.example.com", True), ("http://localhost:8080", False)):  # Telegram refuses a local link
        athena.config.web.public_url = base
        await bot.notify("Approval needed", draft=athena.dispatcher.describe(d), kind="approval")
        rows = calls[-1]["reply_markup"]["inline_keyboard"]
        assert len(rows[0]) == 2
        assert rows[1:] == ([[{"text": "✏️ Edit in console", "url": f"{base}/drafts/{d.id}"}]] if edit else [])


# ----- the new card (features.card_actions) ----------------------------------------------------------------------------------

LENA, STRANGER, OMAR = 111, 999, 222


async def carded(tmp_path: Any, *, on: bool = True, script: list[Any] | None = None, kind: str = "reply",
                 **settings: Any) -> tuple[Athena, Telegram, list[dict[str, Any]], Draft]:
    """A customer's ticket with a waiting draft, and its card in the team's Telegram chat (message `card_of`)."""
    athena = Athena(make_config(tmp_path, features={"card_actions": on}, reviewers=[
        Reviewer(id="lead", name="Lena Lead", max_level=4, token="t", telegram_id=LENA),
        Reviewer(id="omar", name="Omar", max_level=4, token="t", telegram_id=OMAR)]), client=FakeClient(script or []))
    athena.config.web.public_url = "https://athena.example.com"
    bot, calls = bot_for(athena, [-100])
    bot.settings.update(settings)
    athena.connectors.add(bot)
    case_id = (await athena.ingest(message_event("Backups fail"))).case_id
    calls.clear()
    action = {"tool": "close_case", "input": {}} if kind == "action" else None
    d = await athena.dispatcher.submit(athena.dispatcher.create_draft(kind=kind, body="Hi Priya, the backup works.", case_id=case_id, action=action))
    return athena, bot, calls, d


def of(calls: list[dict[str, Any]], method: str) -> list[dict[str, Any]]:
    return [c for c in calls if c["method"] == method]


def card_of(athena: Athena, d: Draft) -> int:
    return next(int(c["ts"]) for c in remembered(athena, d.id) if c["connector"] == "tg")


def words(rows: list[list[dict[str, str]]]) -> list[list[str]]:
    return [[b["text"] for b in row] for row in rows]


async def tap(bot: Telegram, verb: str, d: Draft, card: int, who: int = LENA) -> None:
    prefix = verb if verb in ("a", "r") else f"x:{verb}"
    await bot._on_decision({"id": "cb", "from": {"id": who}, "data": f"{prefix}:{key(d)}",
                            "message": {"chat": {"id": -100}, "message_id": card}})
    while telegram_cards._tasks:
        await asyncio.gather(*telegram_cards._tasks)


def say(bot: Telegram, text: str, *, to: int | None = None, who: int = LENA) -> None:
    n = 1 + max((u["update_id"] for u in bot.updates), default=0)  # type: ignore[attr-defined]
    m: dict[str, Any] = {"chat": {"id": -100}, "message_id": 5000 + n, "from": {"id": who, "first_name": "X"}, "text": text}
    if to is not None:
        m["reply_to_message"] = {"message_id": to, "from": {"id": 1, "is_bot": True}, "text": telegram_cards.ASK}
    bot.updates.append({"update_id": n, "message": m})  # type: ignore[attr-defined]


FIRST_ROWS = [["✅ Approve", "Redraft", "Skip"], ["Investigate", "More"], ["✏️ Edit in console"]]


async def test_with_card_actions_off_a_draft_is_sent_exactly_as_before(tmp_path):
    athena, bot, calls, d = await carded(tmp_path, on=False)
    [sent] = calls
    url = f"https://athena.example.com/drafts/{d.id}"
    assert sent == {
        "method": "sendMessage", "chat_id": -100, "link_preview_options": {"is_disabled": True},
        "text": f"{athena.dispatcher._headline(d)}\n\nCase: {case(athena, d.case_id).title}\nReviewer note: -\n\n---\n"
                f"Hi Priya, the backup works.\n---\n{url}",
        "reply_markup": {"inline_keyboard": [
            [{"text": "✅ Approve", "callback_data": f"a:{key(d)}"}, {"text": "✖️ Reject", "callback_data": f"r:{key(d)}"}],
            [{"text": "✏️ Edit in console", "url": url}]]}}
    await tap(bot, "sk", d, 1)
    assert remembered(athena, d.id) == [] and status(athena, d) == "pending" and of(calls, "editMessageText") == []


async def test_the_reply_card_and_the_proposal_card_have_their_keyboards(tmp_path):
    athena, bot, calls, d = await carded(tmp_path)
    assert words(calls[0]["reply_markup"]["inline_keyboard"]) == FIRST_ROWS
    assert calls[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == f"a:{key(d)}"
    (kept,) = remembered(athena, d.id)
    assert (kept["connector"], kept["channel"], kept["ts"]) == ("tg", "-100", "1")
    described = athena.dispatcher.describe(d)
    assert words(bot.approval_keyboard({**described, "kind": "no_reply"})) == [
        ["✅ Close, no reply", "Write a reply instead"], ["Closing reply", "Skip"], ["✏️ Edit in console"]]
    assert words(bot.approval_keyboard({**described, "kind": "dev_issue"}))[0] == ["✅ Approve", "✖️ Reject"]


def test_every_button_fits_telegrams_64_bytes_and_has_something_it_does():
    longest = f"drf_{'f' * 12}:9999:{'f' * 16}"
    for name in telegram_cards.KEYBOARDS:
        for button in [b for row in telegram_cards.keys(name, longest, stop=True) for b in row]:
            data = button["callback_data"]
            assert 1 <= len(data.encode()) <= 64
            verb = data.split(":")[1]
            if data.startswith("a:") or verb in telegram_cards.SWAPS or verb == telegram_cards.NOTE:
                continue
            action, choice = telegram_cards.VERBS[verb]
            action = card_actions.PREFIX + action
            assert choice in card_actions.CHOICES if action in card_actions.MENUS else action in card_actions.ACTIONS
            assert action != card_actions.CLOSE_IT or choice in card_actions.CLOSES


async def test_each_swap_changes_only_the_keyboard_and_back_and_cancel_restore_the_first(tmp_path):
    athena, bot, calls, d = await carded(tmp_path)
    card = card_of(athena, d)
    first = calls[0]["reply_markup"]
    before = remembered(athena, d.id)
    for verb, rows in {
        "kbr": [["Shorter", "Simpler"], ["Ask first", "Closing"], ["With a note", "Back"]],
        "kbm": [["Snooze 1h", "3h", "Tomorrow 11:00"], ["No reply: leave open", "Close without reply…"], ["Back"]],
        "kbc": [["Spam", "Merged or duplicate", "Nothing to answer"], ["Cancel"]],
    }.items():
        calls.clear()
        await tap(bot, verb, d, card)
        assert [c["method"] for c in calls] == ["answerCallbackQuery", "editMessageReplyMarkup"]
        assert (calls[1]["chat_id"], calls[1]["message_id"], words(calls[1]["reply_markup"]["inline_keyboard"])) == (-100, card, rows)
        back = calls[1]["reply_markup"]["inline_keyboard"][-1][-1]["callback_data"]
        assert back == f"x:kbb:{key(d)}"
    await tap(bot, "kbb", d, card)
    assert calls[-1]["reply_markup"] == first
    assert status(athena, d) == "pending" and remembered(athena, d.id) == before


CLOSED_BY = "Closed by Lena Lead without a reply: "


@pytest.mark.parametrize("verb, line, left", [
    ("sk", "Skipped by Lena Lead.", "superseded"), ("sz1", "Snoozed by Lena Lead until ", "pending"),
    ("sz3", "Snoozed by Lena Lead until ", "pending"), ("szt", "Snoozed by Lena Lead until ", "pending"),
    ("lo", "No reply needed, marked by Lena Lead.", "superseded"), ("cls", CLOSED_BY + "spam.", "superseded"),
    ("cld", CLOSED_BY + "merged or duplicate.", "superseded"), ("cln", CLOSED_BY + "nothing to answer.", "superseded"),
    ("dg", "Investigating deeper for Lena Lead.", "pending"),
])
async def test_an_action_runs_once_as_that_person_and_closes_the_card(tmp_path, verb, line, left):
    athena, bot, calls, d = await carded(tmp_path, script=[response(text_block("It holds."))])
    card = card_of(athena, d)
    await tap(bot, verb, d, card)
    (edit,) = of(calls, "editMessageText")
    assert (edit["chat_id"], edit["message_id"], edit["reply_markup"]) == (-100, card, None)
    assert edit["text"].splitlines()[-1].startswith(line) and "Hi Priya, the backup works." in edit["text"]
    assert status(athena, d) == left and athena.connectors.get("desk").sent == []
    assert (case(athena, d.case_id).status == "closed") is verb.startswith("cl")
    done = [a for name in ("case.skipped", "case.snoozed", "case.no_reply_marked", "case.no_reply_closed", "case.investigate_asked")
            for a in audits(athena, name)]
    assert [(a.actor, a.detail["via"]) for a in done] == [("lead", "telegram")]
    said = len(calls)
    await tap(bot, verb, d, card)  # delivered twice
    assert [c["method"] for c in calls[said:]] == ["answerCallbackQuery"]
    assert sum(len(audits(athena, a.action)) for a in done) == 1
    await finish(athena)


@pytest.mark.parametrize("verb, label", [("qrs", "Shorter"), ("qrm", "Simpler words"), ("qra", "Ask for details first"), ("qrc", "Closing reply")])
async def test_each_preset_rewrites_the_draft_once_and_the_new_one_gets_a_card(tmp_path, monkeypatch, verb, label):
    athena, bot, calls, d = await carded(tmp_path)
    asked = []

    async def write(_: Any, **kw: Any) -> str:
        asked.append(kw["person"])
        return "Hi Priya, it works now."

    monkeypatch.setattr(quick_write, "write", write)
    card = card_of(athena, d)
    await tap(bot, verb, d, card)
    edits = of(calls, "editMessageText")
    assert edits[-1]["text"].endswith(f"Rewritten ({label}) for Lena Lead: r2 has its own card.")
    assert edits[-1]["reply_markup"] is None
    new = of(calls, "sendMessage")[-1]
    assert "Hi Priya, it works now." in new["text"] and words(new["reply_markup"]["inline_keyboard"]) == FIRST_ROWS
    await tap(bot, verb, d, card)
    assert asked == ["lead"] and "out of date" in calls[-1]["text"] and athena.connectors.get("desk").sent == []


async def test_a_rewrite_does_not_hold_up_polling(tmp_path, monkeypatch):
    athena, bot, calls, d = await carded(tmp_path)
    go = asyncio.Event()

    async def write(*_: Any, **kw: Any) -> str:
        await go.wait()
        return "Shorter."

    monkeypatch.setattr(quick_write, "write", write)
    bot.updates.append({"update_id": 1, "callback_query": {  # type: ignore[attr-defined]
        "id": "cb", "from": {"id": LENA}, "data": f"x:qrs:{key(d)}", "message": {"chat": {"id": -100}, "message_id": 1}}})
    assert await asyncio.wait_for(bot.poll(), 5) == [] and status(athena, d) == "pending"
    go.set()
    await asyncio.gather(*telegram_cards._tasks)
    assert status(athena, d) == "superseded"


async def test_the_proposal_buttons_ask_for_a_reply_or_close(tmp_path):
    script = [response(text_block("Nothing to add."))]
    athena, bot, calls, d = await carded(tmp_path, script=script, kind="no_reply")
    await tap(bot, "wr", d, card_of(athena, d))
    assert status(athena, d) == "rejected" and "Redraft asked by Lena Lead" in of(calls, "editMessageText")[-1]["text"]
    await finish(athena)


async def test_stop_is_there_while_a_reply_sends_itself_and_the_card_then_says_who_stopped_it(tmp_path):
    athena, _, _, case_id = await lets_athena_send(tmp_path)
    athena.accounts.update("lead", by=CLI, telegram_id=str(LENA))
    bot, calls = bot_for(athena, [-100])
    athena.connectors.add(bot)
    d = await reply(athena, case_id, confidence=0.9, meta=CHECKED)
    shown = of(calls, "editMessageText")[-1]  # the card is posted before auto-send looked at the draft
    assert words(shown["reply_markup"]["inline_keyboard"])[0] == ["✅ Approve", "Redraft", "Skip", "Stop"] and "Sends itself at" in shown["text"]
    card = card_of(athena, d)
    await tap(bot, "st", d, card)
    shown = of(calls, "editMessageText")[-1]  # the draft still waits, so its card keeps its other buttons
    assert words(shown["reply_markup"]["inline_keyboard"])[0] == ["✅ Approve", "Redraft", "Skip"]
    assert "Automatic send stopped by Lena Lead." in shown["text"] and planned(athena, d).status == "cancelled"
    edits = len(of(calls, "editMessageText"))
    await tap(bot, "st", d, card)
    assert len(of(calls, "editMessageText")) == edits and planned(athena, d).decided_by == "lead"


async def with_a_note(tmp_path: Any, **settings: Any) -> tuple[Athena, Telegram, list[dict[str, Any]], Draft, int]:
    """Lena pressed "With a note": the last is the prompt's message id."""
    athena, bot, calls, d = await carded(tmp_path, **settings)
    athena.brain.provider.client.script[:] = [
        response(tool_block("draft_reply", {"case_id": d.case_id, "body": "Hi Priya, fixed."}), stop_reason="tool_use"),
        response(text_block("Done."))]
    await tap(bot, "nt", d, card_of(athena, d))
    (entry,) = athena.db.kv_items(telegram_cards.PROMPTS)
    return athena, bot, calls, d, int(entry.rsplit(":", 1)[1])


async def test_with_a_note_asks_and_the_reply_redrafts_with_it(tmp_path):
    athena, bot, calls, d, prompt = await with_a_note(tmp_path, customer_intake=True)
    ask = calls[-1]
    assert ask["text"] == "Reply to this message with what should change."
    assert ask["reply_markup"] == {"force_reply": True, "selective": True} and ask["entities"][0]["user"]["id"] == LENA
    await tap(bot, "nt", d, card_of(athena, d))  # pressed twice: asked once
    assert len([c for c in of(calls, "sendMessage") if c["text"] == ask["text"]]) == 1 and status(athena, d) == "pending"

    say(bot, "Don't promise a day.", to=prompt)
    say(bot, "Don't promise a day.", to=prompt)
    assert await bot.poll() == []
    assert status(athena, d) == "rejected" and athena.db.kv_items(telegram_cards.PROMPTS) == {}
    closed = of(calls, "editMessageText")
    assert "Redraft asked by Lena Lead: “Don't promise a day.”" in closed[-1]["text"].splitlines()[-1] and closed[-1]["reply_markup"] is None
    assert len(closed) == 1 and [a.actor for a in audits(athena, "draft.redraft_asked")] == ["lead"]
    await finish(athena)
    assert "Don't promise a day." in json.dumps(athena.brain.provider.client.requests[0]["messages"][0]["content"], ensure_ascii=False)
    assert athena.connectors.get("desk").sent == []


@pytest.mark.parametrize("team", [[-100], [-200]])  # also in a chat that only a route posts to
@pytest.mark.parametrize("how", ["someone else", "too late"])
async def test_a_reply_from_someone_else_or_too_late_does_nothing(tmp_path, how, team):
    athena, bot, calls, d, prompt = await with_a_note(tmp_path, customer_intake=True)
    bot.settings["team_chat_ids"] = team
    if how == "too late":
        ((k, entry),) = athena.db.kv_items(telegram_cards.PROMPTS).items()
        old = card_actions.now() - timedelta(minutes=31)
        athena.db.kv_set(telegram_cards.PROMPTS, k, {**entry, "at": old.isoformat() + "Z"})
    said = len(calls)
    say(bot, "Shorter", to=prompt, who=OMAR if how == "someone else" else LENA)
    assert await bot.poll() == [] and status(athena, d) == "pending" and [c["method"] for c in calls[said:]] == ["getUpdates"]


async def test_a_plain_message_in_the_team_chat_is_ignored_and_a_long_note_can_be_sent_again(tmp_path):
    athena, bot, calls, d, prompt = await with_a_note(tmp_path, customer_intake=True)
    say(bot, "Shorter please")
    assert await bot.poll() == [] and status(athena, d) == "pending"
    say(bot, "x" * 1001, to=prompt)
    assert await bot.poll() == [] and status(athena, d) == "pending" and "Keep it under 1,000" in calls[-1]["text"]
    say(bot, "Shorter", to=prompt)
    assert await bot.poll() == [] and status(athena, d) == "rejected"
    await finish(athena)


async def test_a_draft_decided_elsewhere_closes_its_telegram_card(tmp_path):
    athena, bot, calls, d = await carded(tmp_path)
    await approve(athena, d, via="slack")
    assert await cards.settle(athena) == 1
    (edit,) = of(calls, "editMessageText")
    assert edit["text"].endswith("Approved by Lena Lead in Slack (r1): sent") and edit["reply_markup"] is None
    assert await cards.settle(athena) == 0


async def test_approve_on_the_card_closes_it_at_once(tmp_path):
    athena, bot, calls, d = await carded(tmp_path)
    await tap(bot, "a", d, card_of(athena, d))
    assert of(calls, "editMessageText")[-1]["text"].endswith("Approved by Lena Lead in Telegram (r1): sent")
    assert len(athena.connectors.get("desk").sent) == 1 and remembered(athena, d.id) == []


@pytest.mark.parametrize("verb", ["a", "sk", "kbm", "cls", "nt", "qrs", "st"])
async def test_a_stranger_changes_nothing_is_told_and_is_audited(tmp_path, verb):
    athena, bot, calls, d = await carded(tmp_path)
    await tap(bot, verb, d, card_of(athena, d), who=STRANGER)
    assert status(athena, d) == "pending" and [c["method"] for c in calls[1:]] == ["answerCallbackQuery", "sendMessage"]
    assert "not mapped to a reviewer" in calls[-1]["text"]
    (row,) = audits(athena, "approval.unmapped_user" if verb == "a" else "card.unmapped_user")
    assert (row.actor, row.case_id, row.detail["draft_id"], row.detail["via"]) == ("telegram:999", d.case_id, d.id, "telegram")


@pytest.mark.parametrize("verb", ["sk", "kbr", "cls", "nt"])
async def test_a_press_on_a_card_whose_draft_was_replaced_says_so_and_closes_it(tmp_path, verb):
    athena, bot, calls, d = await carded(tmp_path)
    card = card_of(athena, d)
    new = athena.dispatcher.edit(d.id, body="Hi Priya, fixed.", editor="omar")
    await tap(bot, verb, d, card)
    assert calls[-1]["text"] == "This card is out of date. Replaced by r2 (edited by Omar)" and calls[-1]["reply_to_message_id"] == card
    assert of(calls, "editMessageText")[-1]["text"].endswith("Replaced by r2 (edited by Omar)")
    assert status(athena, new) == "pending" and case(athena, d.case_id).status != "closed"


async def test_a_reviewer_below_the_drafts_level_changes_nothing(tmp_path):
    athena, bot, calls, d = await carded(tmp_path)
    next(r for r in athena.config.reviewers if r.id == "omar").max_level = 1
    for verb in ("sk", "kbm", "nt", "cls"):
        await tap(bot, verb, d, card_of(athena, d), who=OMAR)
        assert calls[-1]["text"].startswith("Not done: ")
    assert status(athena, d) == "pending" and len(audits(athena, "card.denied")) == 4 and of(calls, "editMessageReplyMarkup") == []


@pytest.mark.parametrize("code, words_, waits", [(400, "Bad Request: message is not modified: same content", 0),
                                                 (400, "Bad Request: message to edit not found", 1), (429, "Too Many Requests", 0)])
async def test_what_telegram_answers_to_an_edit_decides_whether_it_counts_against_the_card(tmp_path, code, words_, waits):
    athena, bot, calls, d = await carded(tmp_path)
    del bot._call  # the real one, on a faked API
    bot._http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(code, json={"ok": False, "description": words_})))
    await approve(athena, d)
    await cards.settle(athena)
    kept = remembered(athena, d.id)
    assert [c.get("failures", 0) for c in kept] == ([] if "not modified" in words_ else [waits])


async def test_the_outcome_and_the_card_lines_are_never_cut_off_a_long_card(tmp_path):
    from athena.connectors.telegram import MAX_TEXT, card_text, units

    athena, bot, calls, d = await carded(tmp_path)
    draft = {**athena.dispatcher.describe(d), "body": "é🙂" * 4000, "internal_summary": "n" * 5000, "evidence": ["e" * 900] * 9,
             "judgments": "j" * 900, "card_lines": ["Customer was told 10:00: " + "w" * 200, "Sends itself at 11:00"]}
    text = card_text("Approval needed", draft, "Skipped by Lena Lead.")
    assert units(text) <= MAX_TEXT and text.endswith("Skipped by Lena Lead.") and "Sends itself at 11:00" in text


async def test_asking_for_a_note_stops_the_automatic_send(tmp_path):
    athena, _, _, case_id = await lets_athena_send(tmp_path)
    athena.accounts.update("lead", by=CLI, telegram_id=str(LENA))
    bot, calls = bot_for(athena, [-100])
    athena.connectors.add(bot)
    d = await reply(athena, case_id, confidence=0.9, meta=CHECKED)
    await tap(bot, "nt", d, card_of(athena, d))
    assert [c for c in of(calls, "sendMessage") if c["text"] == telegram_cards.ASK]
    assert "Automatic send stopped by Lena Lead." in of(calls, "editMessageText")[-1]["text"]
    assert planned(athena, d).status == "cancelled" and status(athena, d) == "pending"
