"""Crisp and FreeScout say "too many requests": Athena waits, tells the team, and loses neither a message nor a first reply."""

from __future__ import annotations

import time
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select

from athena import connection_watch
from athena.connectors.base import Delivery, SlowDown, retry_after
from athena.db import Case, Draft, Message, Outbound, now
from athena.first_reply import tick
from test_crisp import build, inbound, visitor
from test_first_reply import LATER, desk, sent, write


def paths(fake) -> list[str]:
    return [r.url.path.rsplit("/", 2)[-1] for r in fake.requests]


def limited(crisp, *, code: int = 429, headers: dict[str, str] | None = None) -> None:
    """Crisp answers every call with "too many requests"."""
    crisp._http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(code, headers=headers or {}, json={"error": True})))


def told(athena, monkeypatch) -> list[str]:
    said: list[str] = []

    async def notify(text, **kw):
        assert kw.get("kind") == "ops_alert"
        said.append(text)

    monkeypatch.setattr(athena.dispatcher, "notify_team", notify)
    return said


async def test_an_unread_chat_is_read_again_only_when_it_changed(tmp_path):
    athena, crisp, fake = build(tmp_path)
    chat = fake.conversations[0]
    chat["updated_at"] = 1
    fake.recent = [chat]
    await athena.poll_connectors(force=True)
    await athena.poll_connectors(force=True)  # the case it became is looked at once more
    for _ in range(3):
        fake.requests.clear()
        await athena.poll_connectors(force=True)
        assert paths(fake).count("messages") == 0 and len(fake.requests) == 2
    fake.messages["session_1"].append(visitor(9, "Anyone there?", ago_s=1))
    chat["unread"]["operator"] = 3  # Crisp's own time didn't move: the count alone is enough
    fake.requests.clear()
    await athena.poll_connectors(force=True)
    assert inbound(athena)[-1] == "Anyone there?" and paths(fake).count("messages") == 1

    crisp.save_cursor("unread_read", {"session_1": [[1, 3], time.time() - 3600]})  # now and then it is read all the same
    fake.requests.clear()
    await athena.poll_connectors(force=True)
    assert paths(fake).count("messages") == 1


async def test_a_chat_resolved_after_its_last_message_is_noticed(tmp_path):
    athena, crisp, fake = build(tmp_path)
    fake.recent = [{"session_id": "session_1", "updated_at": 1, "state": "unresolved"}]
    await athena.poll_connectors(force=True)
    await athena.poll_connectors(force=True)
    fake.conversations = []
    fake.recent = [{"session_id": "session_1", "updated_at": 1, "state": "resolved"}]
    await athena.poll_connectors(force=True)
    with athena.db.session() as s:
        assert s.scalar(select(Case.status)) in ("closed", "resolved")


async def test_messages_that_could_not_be_stored_are_read_again(tmp_path, monkeypatch):
    athena, crisp, fake = build(tmp_path)
    fake.conversations[0]["updated_at"] = 1
    real = athena.ingest

    async def broken(ev):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(athena, "ingest", broken)
    with pytest.raises(RuntimeError):
        await athena.poll_connectors(force=True)
    monkeypatch.setattr(athena, "ingest", real)
    await athena.poll_connectors(force=True)
    assert len(inbound(athena)) == 2


@pytest.mark.parametrize("code", [429, 420])
async def test_polls_wait_longer_each_time_and_start_over_once_it_works(tmp_path, code):
    athena, crisp, fake = build(tmp_path)
    good = crisp.http
    limited(crisp, code=code)
    waits = []
    for _ in range(6):
        crisp._slow_until = 0.0
        await athena.poll_connectors(force=True)
        waits.append(round(crisp._slow_until - time.monotonic()))
        assert crisp.slowed() and not crisp.poll_due()
    assert waits == [60, 120, 240, 480, 900, 900]
    crisp._slow_until, crisp._last_poll, crisp._http = 0.0, -1e9, good
    assert crisp.poll_due() and await athena.poll_connectors() == 2  # what came in meanwhile
    assert crisp._slow_times == 0


async def test_it_waits_as_long_as_the_service_asks(tmp_path):
    athena, crisp, fake = build(tmp_path)
    limited(crisp, headers={"Retry-After": "300"})
    await athena.poll_connectors(force=True)
    assert 298 <= crisp._slow_until - time.monotonic() <= 300
    assert retry_after("Wed, 21 Oct 2015 07:28:00 GMT") == 0 and retry_after("soon") is None and retry_after(None) is None


async def test_a_limit_half_way_keeps_what_was_read(tmp_path):
    athena, crisp, fake = build(tmp_path)
    fake.conversations = [{"session_id": s, "updated_at": 1, "unread": {"operator": 1}} for s in ("session_1", "session_2")]
    fake.messages["session_2"] = [visitor(20, "Second chat", session="session_2")]
    allowed = {"n": 2}

    def answer(r):
        allowed["n"] -= 1
        return fake(r) if allowed["n"] >= 0 else httpx.Response(429)

    crisp._http = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    await athena.poll_connectors(force=True)
    assert len(inbound(athena)) == 2 and crisp.slowed()
    allowed["n"] = 99
    await athena.poll_connectors(force=True)
    assert inbound(athena)[-1] == "Second chat"


async def test_a_refused_reply_is_not_called_sent_or_failed(tmp_path):
    athena, crisp, fake = build(tmp_path)
    limited(crisp)
    with pytest.raises(SlowDown, match="Crisp is limiting"):
        await crisp.deliver(Delivery(draft_id="d", kind="reply", body="Hi", idempotency_key="k", thread_ref="session_1"))


async def test_the_team_hears_once_when_it_cannot_read_and_once_when_it_can(tmp_path, monkeypatch):
    athena, crisp, fake = build(tmp_path)
    said, good, at = told(athena, monkeypatch), crisp.http, now()
    limited(crisp)
    await athena.poll_connectors(force=True)
    await connection_watch.tick(athena, at)
    assert said == []  # it may be over in a minute
    for minutes in (6, 7, 60):
        await connection_watch.tick(athena, at + timedelta(minutes=minutes))
    assert len(said) == 1 and "can't read Crisp (chat)" in said[0] and "too often" in said[0]
    crisp._slow_until, crisp._http = 0.0, good
    await athena.poll_connectors(force=True)
    for minutes in (61, 62):
        await connection_watch.tick(athena, at + timedelta(minutes=minutes))
    assert len(said) == 2 and "can read Crisp (chat) again" in said[1]


async def test_the_team_hears_before_the_daily_limit(tmp_path, monkeypatch):
    athena, crisp, fake = build(tmp_path)
    assert crisp.daily_limit() is None  # a plugin's quota is its own
    crisp.settings["tier"] = "website"
    assert crisp.daily_limit() == 10_000
    crisp.settings["tier"] = "plugin"
    said, at = told(athena, monkeypatch), now().replace(hour=1)
    crisp.settings["daily_limit"] = 10
    await crisp.api.unread_conversations()
    assert crisp.calls == 1
    crisp.calls = 7
    await connection_watch.tick(athena, at)
    assert said == [] and crisp.calls == 0
    for _ in range(3):
        crisp.calls = 1
        await connection_watch.tick(athena, at)
    assert len(said) == 1 and "8 of the 10" in said[0]
    crisp.calls = 8
    await connection_watch.tick(athena, at + timedelta(days=1))
    assert len(said) == 2


async def test_a_first_reply_turned_away_goes_out_later_and_only_once(tmp_path):
    athena = await desk(tmp_path)
    conn = athena.connectors.get("desk")
    cid = await write(athena)
    real = conn.deliver

    async def busy(d):
        conn._slow_until = time.monotonic() + 60
        raise SlowDown("too many requests")

    conn.deliver = busy
    assert (await tick(athena, now() + LATER))["sent"] == 0
    conn.deliver = real
    assert (await tick(athena, now() + LATER))["sent"] == 0  # still waiting
    conn._slow_until = 0.0
    assert (await tick(athena, now() + LATER))["sent"] == 1
    assert (await tick(athena, now() + LATER))["sent"] == 0
    assert len(sent(athena)) == 1
    with athena.db.session() as s:
        assert sorted(s.scalars(select(Draft.status))) == ["sent", "superseded"]
        assert s.get(Case, cid).waiting_since is not None


async def test_a_first_reply_that_may_have_arrived_is_never_repeated(tmp_path):
    athena = await desk(tmp_path)
    conn = athena.connectors.get("desk")
    await write(athena)

    async def lost(d):
        conn._slow_until = time.monotonic() + 60
        raise RuntimeError("connection lost")

    real, conn.deliver = conn.deliver, lost
    await tick(athena, now() + LATER)
    conn.deliver, conn._slow_until = real, 0.0
    assert (await tick(athena, now() + LATER))["sent"] == 0 and sent(athena) == []


async def test_an_approved_reply_turned_away_waits_for_approval_again_and_says_so(tmp_path, monkeypatch):
    from test_autosend import reply

    athena = await desk(tmp_path)
    conn = athena.connectors.get("desk")
    cid = await write(athena)
    draft = await reply(athena, cid, confidence=0.4)
    said = []

    async def notify(text, **kw):
        said.append((kw.get("kind"), text))

    async def busy(d):
        raise SlowDown("FreeScout is limiting how often Athena may ask; try again in 1 min")

    monkeypatch.setattr(athena.dispatcher, "notify_team", notify)
    conn.deliver = busy
    with pytest.raises(Exception, match="limiting"):
        await athena.dispatcher.approve(draft.id, "agent", revision=draft.revision, content_hash=draft.content_hash, via="slack")
    assert [k for k, _ in said] == ["delivery_failed"] and "waits for approval again" in said[0][1]
    with athena.db.session() as s:
        assert s.get(Draft, draft.id).status == "pending" and s.scalar(select(Outbound.status)) == "refused"
        assert s.scalar(select(Message).where(Message.direction == "outbound")) is None


async def test_freescout_backs_off_too(tmp_path, monkeypatch):
    from test_freescout_scope_r6 import build as desk_with_freescout

    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, _real=httpx.AsyncClient, **kw: _real(
        *a, **{**kw, "transport": httpx.MockTransport(lambda r: httpx.Response(429, headers={"Retry-After": "120"}))}))
    athena = desk_with_freescout(tmp_path, monkeypatch)
    conn = next(c for c in athena.connectors.all() if c.type == "freescout")
    await athena.poll_connectors(force=True)
    assert conn.slowed() and athena.db.kv_get("connector_poll", conn.name)["ok"] is False
