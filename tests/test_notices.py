"""Team notices go through an outbox (dispatch.notify_team, db_notices.py): a channel that refuses one keeps it for a
later try, a dead channel backs off, old alerts are dropped instead of flooding the chat, and Admins see on the bell and
on Health when notices aren't arriving, the AI is down or a background step fails."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from sqlalchemy import select

from athena import dispatch, health, notifications
from athena.db import now
from athena.db_notices import Notice
from athena.identity import Principal

REAL_NOW = now


def failing(channel: Any, times: int) -> list[str]:
    """Make the fake team channel refuse the next `times` notices (every one with a large number). Returns the calls."""
    calls: list[str] = []
    left = {"n": times}

    async def notify(text: str, *, draft: dict[str, Any] | None = None) -> None:
        calls.append(text)
        if left["n"] > 0:
            left["n"] -= 1
            raise RuntimeError("Telegram sendMessage to chat 123: chat not found")
        channel.notices.append((text, draft))

    channel.notify = notify
    return calls


def clock(monkeypatch: Any, later: timedelta) -> None:
    monkeypatch.setattr(dispatch, "now", lambda: REAL_NOW() + later)


def rows(athena: Any) -> list[Notice]:
    with athena.db.session() as s:
        return list(s.scalars(select(Notice).order_by(Notice.created_at)))


async def test_a_failed_notice_is_kept_and_sent_later(athena, channel, monkeypatch, caplog):
    calls = failing(channel, 1)
    with caplog.at_level(logging.WARNING, logger="athena.dispatch"):
        await athena.dispatcher.notify_team("Case gone quiet", kind="stalled")  # never raises
    [row] = rows(athena)
    assert (row.status, row.attempts, row.connector) == ("pending", 1, "desk")
    assert "chat not found" in row.last_error
    warned = [r for r in caplog.records if r.name == "athena.dispatch"]
    assert len(warned) == 1 and warned[0].levelno == logging.WARNING and warned[0].exc_info is None  # one line, no traceback
    assert athena.dispatcher.notify_health("desk")["failing_since"]

    assert await athena.dispatcher.drain_notices() == 0  # not due yet: it backs off two minutes
    clock(monkeypatch, timedelta(minutes=3))
    assert await athena.dispatcher.drain_notices() == 1
    assert [t for t, _ in channel.notices] == ["Case gone quiet"] and len(calls) == 2
    [row] = rows(athena)
    assert row.status == "sent" and row.sent_at is not None
    state = athena.dispatcher.notify_health("desk")
    assert state["failing_since"] is None and state["failures"] == 0 and state["last_ok"]
    assert await athena.dispatcher.drain_notices() == 0  # sent once, never again


async def test_a_dead_channel_backs_off(athena, channel, monkeypatch):
    calls = failing(channel, 1000)
    for i in range(dispatch.CIRCUIT_AFTER):
        await athena.dispatcher.notify_team(f"alert {i}", kind="notice")
    assert len(calls) == dispatch.CIRCUIT_AFTER
    await athena.dispatcher.notify_team("one more", kind="notice")
    assert len(calls) == dispatch.CIRCUIT_AFTER  # the circuit is open: queued, not tried
    assert athena.dispatcher.notices_waiting("desk") == dispatch.CIRCUIT_AFTER + 1

    clock(monkeypatch, timedelta(minutes=5))
    assert await athena.dispatcher.drain_notices() == 0
    assert len(calls) == dispatch.CIRCUIT_AFTER  # still waiting for the channel's next try (32 minutes out)
    clock(monkeypatch, timedelta(minutes=40))
    assert await athena.dispatcher.drain_notices() == 0
    assert len(calls) == dispatch.CIRCUIT_AFTER + 1  # one try for the whole channel, not one per waiting notice
    assert athena.dispatcher.notify_health("desk")["failures"] == dispatch.CIRCUIT_AFTER + 1
    assert all(r.status == "pending" for r in rows(athena))


async def test_old_notices_are_dropped_not_flooded(athena, channel, monkeypatch):
    failing(channel, 3)
    d = athena.dispatcher.create_draft(kind="reply", body="Hello again", thread_key="t:1")
    old = athena.dispatcher.create_draft(kind="reply", body="Decided meanwhile", thread_key="t:2")
    await athena.dispatcher.notify_team("Case gone quiet", kind="stalled")
    await athena.dispatcher.notify_team("Approval needed", draft=athena.dispatcher.describe(d), kind="approval")
    await athena.dispatcher.notify_team("Approval needed too", draft=athena.dispatcher.describe(old), kind="approval")
    await athena.dispatcher.reject(old.id, "lead", note="no")
    assert channel.notices == []

    clock(monkeypatch, timedelta(hours=25))
    assert await athena.dispatcher.drain_notices() == 1
    assert [t for t, _ in channel.notices] == ["Approval needed"]  # a day-old alert is noise; the approval still waits
    status = {r.text: r.status for r in rows(athena)}
    assert status == {"Case gone quiet": "dropped", "Approval needed": "sent", "Approval needed too": "dropped"}

    failing(channel, 1)
    await athena.dispatcher.notify_team("Approval needed later", draft=athena.dispatcher.describe(d), kind="approval")
    clock(monkeypatch, timedelta(hours=73))
    assert await athena.dispatcher.drain_notices() == 0  # three days on, even an approval request is let go
    assert {r.text: r.status for r in rows(athena)}["Approval needed later"] == "dropped"


# ----- Admins see what is down ------------------------------------------------------------------------------------------


ADMIN = Principal(id="ada", role="admin", max_level=5)
ENGINEER = Principal(id="eng", role="engineer", max_level=3)


def system(athena: Any, who: Principal, later: timedelta) -> list[dict[str, Any]]:
    return [i for i in notifications.for_principal(athena, who, at=REAL_NOW() + later) if i["kind"] == "system"]


async def test_admins_get_a_bell_item_when_the_channel_is_dead(athena, channel):
    failing(channel, 1000)
    await athena.dispatcher.notify_team("Case gone quiet", kind="stalled")
    assert system(athena, ADMIN, timedelta(minutes=2)) == []  # a blip isn't news

    notifications.mark_seen(athena, ADMIN.id)
    [item] = system(athena, ADMIN, timedelta(minutes=15))
    assert item["title"] == "Team notices aren't arriving on desk"
    assert "1 waiting" in item["detail"] and "chat not found" in item["detail"]
    assert item["href"] == "/settings/health" and item["tone"] == "bad"
    assert item["unread"]  # unread until it works again, however often they open the bell

    since = (REAL_NOW() - timedelta(minutes=30)).isoformat() + "Z"
    athena.db.kv_set("health", "brain_down", {"since": since, "reason": "no API key", "waiting": 4})
    athena.db.kv_set("health", "tick_errors", {"supervisor": {"at": (REAL_NOW() + timedelta(minutes=14)).isoformat() + "Z",
                                                                  "error": "boom"}})
    titles = [i["title"] for i in system(athena, ADMIN, timedelta(minutes=15))]
    assert any(t.startswith("Athena's AI has been unreachable since ") for t in titles)
    assert "A background step is failing: supervisor" in titles

    failing(channel, 0)
    await athena.dispatcher.notify_team("Back", kind="notice")
    athena.db.kv_set("health", "brain_down", None)
    athena.db.kv_set("health", "tick_errors", {})
    assert system(athena, ADMIN, timedelta(minutes=15)) == []


async def test_engineers_do_not_see_system_items(athena, channel):
    failing(channel, 1000)
    await athena.dispatcher.notify_team("Case gone quiet", kind="stalled")
    athena.db.kv_set("health", "brain_down", {"since": "2026-01-01T00:00:00Z", "reason": "no API key", "waiting": 4})
    assert system(athena, ENGINEER, timedelta(minutes=15)) == []
    assert system(athena, Principal(id="lee", role="lead", max_level=4), timedelta(minutes=15))  # Leads manage connections


async def test_health_says_notices_are_not_arriving(athena, channel):
    failing(channel, 1000)
    await athena.dispatcher.notify_team("Case gone quiet", kind="stalled")
    out = health.collect(athena)
    bad = [c["text"] for c in out["checks"] if c["level"] == "bad"]
    assert any(t.startswith("Team notices aren't arriving on desk: 1 waiting since ") for t in bad), bad
    supervisor = next(g for g in out["groups"] if g["key"] == "supervisor")
    [row] = [r for r in supervisor["rows"] if r["title"] == "Alerts go to"]
    assert row["value"].startswith("desk: not arriving since ") and row["tone"] == "bad"
    assert supervisor["status"] == "bad"
