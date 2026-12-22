"""Telegram as the team's channel: one bad chat doesn't keep a notice from the others, a stale or broken button doesn't
stall polling, and notices hide customers' emails and phone numbers. The Bot API is faked by replacing `_call`."""

from __future__ import annotations

from typing import Any

import pytest

from athena.connectors.telegram import Telegram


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
