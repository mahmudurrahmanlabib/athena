"""The Discord bot: reads chosen channels into cases, approval buttons through the dispatcher, one reply in the thread.

Discord itself is `FakeDiscord` below: its REST API answered from memory, and a scripted Gateway connection."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select, text

from athena.config import ConnectorConfig, Reviewer
from athena.connector_tests import run as run_test
from athena.connectors import discord_api as dc
from athena.connectors.discord import watched_channels
from athena.connectors.discord_gateway import Gateway
from athena.connectors.discord_intake import SAME_TALK, SWEEP_EVERY, said
from athena.db import Approval, AuditEvent, Case, Draft, Message, Outbound
from athena.identity import CLI
from athena.redact import forget_url_secrets
from athena.runtime import Athena

from conftest import FakeClient, make_config, message_event

TOKEN = "fake-bot-token.for-tests"
GUILD, ME, APP = "100000000000000001", "100000000000000002", "100000000000000003"
HELP, FORUM, TEAM, ALERTS = "200000000000000001", "200000000000000002", "200000000000000003", "200000000000000004"
LEAD, JUNIOR, PRIYA, OMAR = "300000000000000001", "300000000000000002", "300000000000000003", "300000000000000004"
EVERYTHING = str(dc.INVITE_PERMISSIONS)


class FakeDiscord:
    """Discord's REST API, from memory. `fail` holds answers to give instead, by (method, path), used up one by one."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.fail: dict[tuple[str, str], list[Any]] = {}
        self.at = time.time() + 5
        self.n = 0
        self.flags = 1 << 19
        self.guilds = [{"id": GUILD, "name": "Klasio"}]
        self.endpoint: str | None = None
        self.roles = [{"id": GUILD, "permissions": EVERYTHING}]
        self.channels: dict[str, dict[str, Any]] = {
            HELP: {"id": HELP, "type": 0, "guild_id": GUILD, "name": "help"},
            FORUM: {"id": FORUM, "type": 15, "guild_id": GUILD, "name": "questions"},
            TEAM: {"id": TEAM, "type": 0, "guild_id": GUILD, "name": "support-team", "permission_overwrites": [
                {"id": GUILD, "allow": "0", "deny": str(dc.VIEW_CHANNEL)}, {"id": ME, "allow": str(dc.VIEW_CHANNEL), "deny": "0"}]},
            ALERTS: {"id": ALERTS, "type": 0, "guild_id": GUILD, "name": "alerts"},
        }
        self.messages: dict[str, list[dict[str, Any]]] = {}
        self.lose_answer = False  # take the next message, then break the connection before answering

    def new_id(self, after: float = 1.0) -> str:
        self.at += after
        self.n += 1
        return str(dc.at_time(self.at) + self.n)

    def write(self, channel: str, text: str, author: str = PRIYA, *, after: float = 1.0, bot: bool = False, **more: Any) -> dict[str, Any]:
        """Someone writes in a channel or thread."""
        m = {"id": self.new_id(after), "type": 0, "content": text, "channel_id": channel, "timestamp": "2026-12-23T10:00:00+00:00",
             "author": {"id": author, "bot": bot, "username": f"user{author[-1]}", "global_name": "Priya" if author == PRIYA else None}, **more}
        self.messages.setdefault(channel, []).append(m)
        if channel in self.channels:
            self.channels[channel]["last_message_id"] = m["id"]
        return m

    def answer_to(self, m: dict[str, Any]) -> dict[str, Any]:
        return {"type": 19, "message_reference": {"message_id": m["id"]}, "referenced_message": m}

    def thread(self, parent: str, name: str, *, id: str | None = None, **more: Any) -> str:
        tid = id or self.new_id()
        self.channels[tid] = {"id": tid, "type": 11, "guild_id": GUILD, "parent_id": parent, "name": name, "last_message_id": None,
                              "thread_metadata": {"archived": False, "locked": False}, **more}
        return tid

    def __call__(self, r: httpx.Request) -> httpx.Response:
        assert r.url.host == "discord.com" and r.url.path.startswith("/api/v10/")
        path = r.url.path.removeprefix("/api/v10")
        body = json.loads(r.content) if r.content else dict(r.url.params)
        self.calls.append((r.method, path, body))
        own_token = path.startswith(("/interactions/", "/webhooks/"))
        assert ("authorization" in r.headers) != own_token  # the bot token goes only where it is needed
        if not own_token and r.headers["authorization"] != f"Bot {TOKEN}":
            return self.no(401, 0, "401: Unauthorized")
        if queued := self.fail.get((r.method, path)):
            answer = queued.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        if own_token:
            return httpx.Response(204)
        return self.route(r.method, path.strip("/").split("/"), body)

    @staticmethod
    def no(status: int, code: int, message: str) -> httpx.Response:
        return httpx.Response(status, json={"code": code, "message": message})

    def route(self, method: str, p: list[str], body: dict[str, Any]) -> httpx.Response:
        def ok(value: Any) -> httpx.Response:
            return httpx.Response(200, json=value)

        match (method, *p):
            case ("GET", "applications", "@me"):
                return ok({"id": APP, "flags": self.flags, "interactions_endpoint_url": self.endpoint})
            case ("GET", "users", "@me"):
                return ok({"id": ME, "username": "athena-bot"})
            case ("GET", "users", "@me", "guilds"):
                return ok(self.guilds)
            case ("GET", "guilds", _, "channels"):
                return ok([c for c in self.channels.values() if c["type"] not in dc.THREADS])
            case ("GET", "guilds", _, "roles"):
                return ok(self.roles)
            case ("GET", "guilds", _, "members", _):
                return ok({"roles": []})
            case ("GET", "guilds", _, "threads", "active"):
                return ok({"threads": [c for c in self.channels.values() if c["type"] in dc.THREADS and not c["thread_metadata"]["archived"]]})
            case ("GET", "channels", cid, "threads", "archived", "public"):
                return ok({"threads": [c for c in self.channels.values() if c.get("parent_id") == cid and c["thread_metadata"]["archived"]],
                           "has_more": False})
            case ("GET", "channels", cid):
                return ok(self.channels[cid]) if cid in self.channels else self.no(404, 10003, "Unknown Channel")
            case ("GET", "channels", cid, "messages"):
                later = [m for m in self.messages.get(cid, []) if int(m["id"]) > int(body.get("after") or 0)]
                return ok(list(reversed(later[:int(body.get("limit") or 50)])))
            case ("GET", "channels", cid, "messages", mid):
                found = [m for m in self.messages.get(cid, []) if m["id"] == mid]
                return ok(found[0]) if found else self.no(404, 10008, "Unknown Message")
            case ("POST", "channels", cid, "messages"):
                if cid not in self.channels:
                    return self.no(404, 10003, "Unknown Channel")
                m = {"id": self.new_id(), "type": 0, "channel_id": cid, "author": {"id": ME, "username": "athena-bot", "bot": True}, **body}
                self.messages.setdefault(cid, []).append(m)
                self.channels[cid]["last_message_id"] = m["id"]
                if self.lose_answer:
                    self.lose_answer = False
                    raise httpx.ReadTimeout("gone")
                return ok(m)
            case ("POST", "channels", cid, "messages", mid, "threads"):
                if mid in self.channels:
                    return self.no(400, 160004, "A thread has already been created for this message")
                self.thread(cid, body["name"], id=mid)
                return ok(self.channels[mid])
            case ("PATCH", "channels", _, "messages", mid):
                return ok({"id": mid})
            case ("PUT", "channels", _, "thread-members", _):
                return httpx.Response(204)
        raise AssertionError(f"not faked: {method} {p}")

    def of(self, method: str, ending: str) -> list[Any]:
        return [b for m, p, b in self.calls if m == method and p.endswith(ending)]

    def sent(self, channel: str) -> list[str]:
        return [m["content"] for m in self.messages.get(channel, []) if m["author"]["id"] == ME]


def build(tmp_path, fake: FakeDiscord | None = None, *, features: dict[str, bool] | None = None, products: list[str] | None = None,
          **settings: Any) -> tuple[Athena, Any, FakeDiscord]:
    cfg = make_config(
        tmp_path,
        reviewers=[Reviewer(id="lead", name="Lena Lead", max_level=4, token="t", discord_user_id=LEAD),
                   Reviewer(id="junior", max_level=2, token="t2", discord_user_id=JUNIOR)],
        connectors=[ConnectorConfig(type="fake", name="desk"),
                    ConnectorConfig(type="discord", name="discord-bot", **{
                        "bot_token": TOKEN, "channel": TEAM, "channels": [{"id": HELP, "name": "#help"}, FORUM], **settings})],
        products=products or [], features=features if features is not None else {"discord_bot": True})
    athena = Athena(cfg, client=FakeClient([]))
    fake = fake or FakeDiscord()
    bot = athena.connectors.get("discord-bot")
    if bot is not None:
        bot._http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
        bot.api._sleep = no_sleep
    return athena, bot, fake


async def no_sleep(seconds: float) -> None:
    return None


async def poll(athena: Athena) -> int:
    return await athena.poll_connectors(force=True)


def cases(athena: Athena) -> list[Case]:
    with athena.db.session() as s:
        return list(s.scalars(select(Case).where(Case.source == "discord-bot").order_by(Case.created_at, Case.id)))


def bodies(athena: Athena, case_id: str) -> list[str]:
    with athena.db.session() as s:
        return [m.body for m in s.scalars(select(Message).where(Message.case_id == case_id, Message.direction == "inbound").order_by(text("rowid")))]


def last_poll(athena: Athena) -> dict[str, Any]:
    return athena.db.kv_get("connector_poll", "discord-bot", {})


async def asked(tmp_path, text: str = "Export to CSV fails", **settings: Any) -> tuple[Athena, Any, FakeDiscord, dict[str, Any], Case]:
    """One customer question, read into a case."""
    athena, bot, fake = build(tmp_path, **settings)
    await poll(athena)
    m = fake.write(HELP, text)
    await poll(athena)
    return athena, bot, fake, m, cases(athena)[0]


async def drafted(athena: Athena, case_id: str, body: str = "Hi Priya, the export works again.") -> Draft:
    return await athena.dispatcher.submit(
        athena.dispatcher.create_draft(kind="reply", body=body, case_id=case_id, internal_summary="Export fixed"))


async def approve(athena: Athena, d: Draft) -> Draft:
    return await athena.dispatcher.approve(d.id, "lead", revision=d.revision, content_hash=d.content_hash)


def click(user: str, custom_id: str, *, kind: int = 3, fields: Any = None, id: str = "900000000000000001") -> dict[str, Any]:
    return {"id": id, "type": kind, "token": "click-token", "application_id": APP, "channel_id": TEAM, "member": {"user": {"id": user}},
            "message": {"id": "800000000000000001"}, "data": {"custom_id": custom_id, **({"components": fields} if fields else {})}}


def key(d: Draft) -> str:
    return f"{d.id}:{d.revision}:{d.content_hash[:16]}"


# ----- the flag ---------------------------------------------------------------------------


def test_off_without_its_feature_flag(tmp_path):
    athena, bot, _ = build(tmp_path, features={})
    assert bot is None and athena.connectors.gated == {"discord-bot": "discord_bot"}


async def test_the_notice_only_webhook_needs_no_flag(tmp_path):
    got: list[Any] = []

    def answer(r: httpx.Request) -> httpx.Response:
        got.append((str(r.url), json.loads(r.content)))
        return httpx.Response(204)

    athena = Athena(make_config(tmp_path, connectors=[ConnectorConfig(type="chat_webhook", name="discord", style="discord",
                                                                      url="https://discord.com/api/webhooks/1/abc")]), client=FakeClient([]))
    conn = athena.connectors.get("discord")
    conn._http = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    await conn.notify("A case needs a person")
    assert got[0][0] == "https://discord.com/api/webhooks/1/abc" and "A case needs a person" in got[0][1]["content"]
    assert "approve" not in conn.capabilities and "intake" not in conn.capabilities


# ----- reading ----------------------------------------------------------------------------


async def test_a_message_in_a_watched_channel_becomes_one_case(tmp_path):
    athena, bot, fake = build(tmp_path)
    fake.write(HELP, "written before Athena was set up", after=-3600)
    fake.at = time.time() + 5
    await poll(athena)
    assert cases(athena) == []  # read from the moment the channel was chosen
    m = fake.write(HELP, "Export to CSV fails")
    fake.write(ALERTS, "nobody chose this channel")
    await poll(athena)
    [case] = cases(athena)
    assert case.title == "Export to CSV fails" and case.thread_ref == f"{GUILD}/{HELP}/{m['id']}"
    assert bot.url_for(case.thread_ref) == f"https://discord.com/channels/{GUILD}/{HELP}/{m['id']}"
    assert not any(ALERTS in p for _, p, _ in fake.calls)
    with athena.db.session() as s:  # nothing goes out by itself, not even an acknowledgment
        assert s.scalar(select(func.count()).select_from(Outbound)) == 0
    assert not [c for c in fake.calls if c[0] == "POST" and HELP in c[1]]


async def test_no_second_case_after_a_repeated_poll_a_restart_or_an_edit(tmp_path):
    athena, bot, fake, m, case = await asked(tmp_path)
    await poll(athena)
    m["content"] = "Export to CSV fails, edited"
    m["edited_timestamp"] = "2026-12-23T10:05:00+00:00"
    await poll(athena)
    again, bot2, _ = build_same(athena, tmp_path, fake)
    await poll(again)
    fake.write(HELP, "Another question", OMAR)
    await poll(again)
    assert [c.title for c in cases(again)] == ["Export to CSV fails", "Another question"]
    assert bodies(again, case.id) == ["Export to CSV fails"]


def build_same(athena: Athena, tmp_path, fake: FakeDiscord) -> tuple[Athena, Any, FakeDiscord]:
    """Athena started again on the same database."""
    second = Athena(athena.config, client=FakeClient([]))
    bot = second.connectors.get("discord-bot")
    bot._http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    bot.api._sleep = no_sleep
    return second, bot, fake


async def test_a_crash_before_the_mark_was_saved_makes_no_second_case(tmp_path):
    athena, bot, fake = build(tmp_path)
    await poll(athena)
    fake.write(HELP, "Export to CSV fails")
    for ev in await bot.poll():  # taken in, and then Athena stops before ingested()
        await athena.ingest(ev)
    again, _, _ = build_same(athena, tmp_path, fake)
    await poll(again)
    assert len(cases(again)) == 1 and bodies(again, cases(again)[0].id) == ["Export to CSV fails"]


async def test_bots_webhooks_notices_and_teammates_are_not_read(tmp_path):
    athena, _, fake = build(tmp_path)
    await poll(athena)
    fake.write(HELP, "I am Athena", ME, bot=True)
    fake.write(HELP, "another bot", OMAR, bot=True)
    fake.write(HELP, "a webhook", OMAR, webhook_id="1")
    fake.write(HELP, "", OMAR, type=7)  # "Omar joined"
    fake.write(HELP, "We're on it", LEAD)
    await poll(athena)
    assert cases(athena) == []


async def test_one_conversation_stays_one_case(tmp_path):
    athena, bot, fake, m, case = await asked(tmp_path)
    fake.write(HELP, "It says error 500")  # the same person, moments later
    teammate = fake.write(HELP, "Which browser?", LEAD, **fake.answer_to(m))
    fake.write(HELP, "Firefox", after=SAME_TALK + 60, **fake.answer_to(teammate))
    fake.write(HELP, "Same here!", OMAR, **fake.answer_to(m))
    fake.thread(HELP, "help thread", id=m["id"])
    fake.write(m["id"], "And here is a screenshot", attachments=[{"filename": "error.png"}])
    await poll(athena)
    assert [c.id for c in cases(athena)] == [case.id]
    assert bodies(athena, case.id) == ["Export to CSV fails", "It says error 500", "Firefox", "user4 wrote:\nSame here!",
                                       "And here is a screenshot\n[Attached: error.png]"]
    fake.write(HELP, "A new problem", after=SAME_TALK + 60)
    await poll(athena)
    assert len(cases(athena)) == 2


async def test_a_forum_post_is_a_case_named_after_its_title(tmp_path):
    athena, bot, fake = build(tmp_path)
    await poll(athena)
    post = fake.thread(FORUM, "Can't log in on mobile")
    fake.write(post, "It worked yesterday")
    private = fake.thread(FORUM, "private", type=12)
    fake.write(private, "not for Athena")
    await poll(athena)
    [case] = cases(athena)
    assert case.title == "Can't log in on mobile" and case.thread_ref == f"{GUILD}/{FORUM}/{post}"
    assert bot.url_for(case.thread_ref) == f"https://discord.com/channels/{GUILD}/{post}"


async def test_a_message_in_a_thread_archived_while_athena_was_down_is_still_read(tmp_path):
    athena, _, fake = build(tmp_path)
    await poll(athena)
    post = fake.thread(FORUM, "Refund?")
    fake.write(post, "I was charged twice")
    fake.channels[post]["thread_metadata"] = {"archived": True, "locked": False, "archive_timestamp": "2099-01-01T00:00:00+00:00"}
    again, _, _ = build_same(athena, tmp_path, fake)
    await poll(again)
    assert [c.title for c in cases(again)] == ["Refund?"]
    assert SWEEP_EVERY < 3600 + 1  # Discord may archive a thread after an hour


async def test_a_long_archived_thread_is_finished_at_the_next_poll_after_a_restart(tmp_path):
    athena, _, fake = build(tmp_path)
    await poll(athena)
    post = fake.thread(FORUM, "Refund?")
    for i in range(620):
        fake.write(post, f"line {i}", after=0.01)
    fake.channels[post]["thread_metadata"] = {"archived": True, "locked": False, "archive_timestamp": "2099-01-01T00:00:00+00:00"}
    again, _, _ = build_same(athena, tmp_path, fake)
    await poll(again)
    await poll(again)
    assert len(bodies(again, cases(again)[0].id)) == 620


async def test_only_the_chosen_thread_is_read(tmp_path):
    fake = FakeDiscord()
    tid = fake.thread(HELP, "Beta testers")
    athena, _, _ = build(tmp_path, fake, channels=[tid])
    await poll(athena)
    fake.write(HELP, "in the channel")
    fake.write(tid, "in the thread")
    fake.write(tid, "also in the thread", OMAR)
    await poll(athena)
    [case] = cases(athena)
    assert case.title == "Beta testers" and bodies(athena, case.id) == ["in the thread", "user4 wrote:\nalso in the thread"]


async def test_a_long_backlog_is_read_in_order_and_whole(tmp_path):
    athena, _, fake = build(tmp_path)
    await poll(athena)
    m = fake.write(HELP, "first")
    fake.thread(HELP, "t", id=m["id"])
    for i in range(620):
        fake.write(m["id"], f"line {i}", after=0.01)
    await poll(athena)
    await poll(athena)
    [case] = cases(athena)
    assert bodies(athena, case.id) == ["first", *(f"line {i}" for i in range(620))]


async def test_hidden_message_text_is_reported_and_nothing_is_skipped(tmp_path):
    athena, _, fake = build(tmp_path)
    await poll(athena)
    m = fake.write(HELP, "")
    fake.flags = 0
    await poll(athena)
    assert last_poll(athena)["ok"] is False and "Message Content Intent" in last_poll(athena)["error"]
    fake.flags, m["content"] = 1 << 19, "Now you can read me"
    await poll(athena)
    assert [c.title for c in cases(athena)] == ["Now you can read me"]


async def test_one_broken_channel_doesnt_stop_the_others(tmp_path):
    athena, bot, fake = build(tmp_path)
    await poll(athena)
    fake.fail[("GET", f"/channels/{HELP}/messages")] = [fake.no(403, 50001, "Missing Access")]
    fake.write(HELP, "waits")
    post = fake.thread(FORUM, "Forum question")
    fake.write(post, "hello")
    await poll(athena)
    assert [c.title for c in cases(athena)] == ["Forum question"] and "View Channels" in bot.intake.problems[HELP]
    await poll(athena)
    assert sorted(c.title for c in cases(athena)) == ["Forum question", "waits"]


async def test_helping_someone_else_doesnt_swallow_your_own_question(tmp_path):
    athena, _, fake, m, priyas = await asked(tmp_path)
    fake.write(HELP, "Clear your cache, Priya", OMAR, **fake.answer_to(m))
    fake.write(HELP, "How do I get a refund?", OMAR)
    fake.write(HELP, "I paid twice", OMAR)
    await poll(athena)
    [first, second] = cases(athena)
    assert first.id == priyas.id and bodies(athena, first.id)[-1].endswith("Clear your cache, Priya")
    assert bodies(athena, second.id) == ["How do I get a refund?", "I paid twice"]


async def test_health_names_a_broken_channel_even_when_another_has_news(tmp_path):
    athena, _, fake = build(tmp_path)
    await poll(athena)
    fake.fail[("GET", f"/channels/{HELP}/messages")] = [fake.no(403, 50001, "Missing Access")]
    fake.write(fake.thread(FORUM, "Forum question"), "hello")
    await poll(athena)
    assert len(cases(athena)) == 1 and last_poll(athena)["ok"] is False and "#help" in last_poll(athena)["error"]
    await poll(athena)
    assert last_poll(athena)["ok"] is True


async def test_a_message_that_could_not_be_stored_is_read_again(tmp_path, monkeypatch):
    athena, bot, fake = build(tmp_path)
    post = fake.thread(FORUM, "Refund?")
    fake.channels[post]["thread_metadata"] = {"archived": True, "locked": False, "archive_timestamp": "2099-01-01T00:00:00+00:00"}
    await poll(athena)
    bot.intake._looked.clear()  # as after a restart: the archived threads are looked at once
    fake.write(HELP, "First")
    fake.write(post, "I was charged twice")
    real = athena.intake._record

    def full(ev: Any, key: str) -> Any:
        if ev.payload["body"] == "I was charged twice":
            raise OSError("disk full")
        return real(ev, key)

    monkeypatch.setattr(athena.intake, "_record", full)
    await poll(athena)
    assert [c.title for c in cases(athena)] == ["First"] and "could not be stored" in last_poll(athena)["error"]
    monkeypatch.setattr(athena.intake, "_record", real)
    await poll(athena)
    assert sorted(c.title for c in cases(athena)) == ["First", "Refund?"] and last_poll(athena)["ok"] is True
    assert bodies(athena, next(c.id for c in cases(athena) if c.title == "First")) == ["First"]


def test_what_people_wrote_reads_as_text():
    m = {"content": f"hi <@{PRIYA}> and <@!{OMAR}>", "mentions": [{"id": PRIYA, "username": "priya"}],
         "message_snapshots": [{"message": {"content": "the old message"}}], "sticker_items": [{"name": "wave"}]}
    assert said(m) == "hi @priya and @someone\n(forwarded) the old message\n[Sticker: wave]"


def test_channel_settings_keep_only_discord_ids():
    got = watched_channels([HELP, {"id": int(FORUM), "product": "klasio"}, "#help", None, HELP, {"name": "x"}, "\u0662" * 18])
    assert [(w.id, w.product) for w in got] == [(HELP, ""), (FORUM, "klasio")] and watched_channels("nope") == []


# ----- rate limits and the token ------------------------------------------------------------


async def test_a_short_rate_limit_is_waited_out(tmp_path):
    athena, bot, fake = build(tmp_path)
    await poll(athena)
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    bot.api._sleep = sleep
    fake.write(HELP, "Export fails")
    fake.fail[("GET", f"/channels/{HELP}/messages")] = [
        httpx.Response(429, headers={"Retry-After": "2"}, json={"retry_after": 1.8, "global": False, "message": "slow down"})]
    await poll(athena)
    assert len(cases(athena)) == 1 and slept and 1.5 < slept[0] <= 2.0


async def test_a_long_rate_limit_stops_the_poll_and_asks_nothing_until_it_is_over(tmp_path):
    athena, bot, fake = build(tmp_path)
    await poll(athena)
    fake.write(HELP, "Export fails")
    fake.fail[("GET", f"/channels/{HELP}/messages")] = [
        httpx.Response(429, headers={"Retry-After": "60"}, json={"retry_after": 60, "global": True, "message": "slow down"})]
    await poll(athena)
    before = len(fake.calls)
    await poll(athena)
    assert len(fake.calls) == before and "slow down" in last_poll(athena)["error"] and cases(athena) == []
    bot.api._paused.clear()  # a minute later
    await poll(athena)
    assert len(cases(athena)) == 1


async def test_a_longer_pause_asked_for_meanwhile_is_kept(tmp_path):
    _, bot, _ = build(tmp_path)
    route = bot.api._route("GET", f"/channels/{HELP}/messages")
    bot.api._pause(route, 1)

    async def sleep(seconds: float) -> None:
        bot.api._pause("", 60)  # another call was told to wait while this one slept

    bot.api._sleep = sleep
    with pytest.raises(dc.RateLimited) as e:
        await bot.api.call("GET", f"/channels/{HELP}/messages", wait=5)
    assert e.value.retry_after > 50 and bot.api._paused[""] > time.monotonic() + 50
    bot.api._pause("", 1)  # and a shorter one doesn't cut it
    assert bot.api._paused[""] > time.monotonic() + 50


async def test_an_emptied_bucket_is_left_alone_until_it_refills(tmp_path):
    athena, bot, fake = build(tmp_path)
    await poll(athena)
    fake.fail[("GET", f"/channels/{HELP}/messages")] = [
        httpx.Response(200, json=[], headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset-After": "30"})]
    await poll(athena)
    with pytest.raises(dc.RateLimited):
        await bot.api.call("GET", f"/channels/{HELP}/messages", wait=5)


async def test_a_refused_token_is_not_tried_again_and_never_shown(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    athena, bot, fake = build(tmp_path, bot_token="fake-old-token.value")
    await poll(athena)
    asked_once = len(fake.calls)
    await poll(athena)
    assert len(fake.calls) == asked_once == 1
    assert "paste a new one" in last_poll(athena)["error"]
    bot.settings["bot_token"] = "fake secret\nwith a break"
    with pytest.raises(dc.TokenRefused) as e:
        await bot.api.call("GET", "/users/@me", again=True)
    for secret in ("fake-old-token.value", "fake secret"):
        assert secret not in str(e.value) and secret not in last_poll(athena)["error"] and secret not in caplog.text


def test_a_clicks_token_is_hidden_in_logs():
    line = "HTTP Request: POST https://discord.com/api/v10/interactions/900000000000000001/aW50ZXJ.abc-_/callback"
    assert "aW50ZXJ" not in forget_url_secrets(line) and forget_url_secrets(line).endswith("/callback")


# ----- replying -------------------------------------------------------------------------------


async def test_an_approved_reply_goes_into_the_messages_own_thread_once(tmp_path):
    athena, bot, fake, m, case = await asked(tmp_path)
    d = await drafted(athena, case.id, "Hi @everyone, it works again.")
    assert fake.sent(HELP) == [] and m["id"] not in fake.channels  # nothing before a person approves
    sent = await approve(athena, d)
    assert sent.status == "sent" and fake.sent(m["id"]) == ["Hi @everyone, it works again."] and fake.sent(HELP) == []
    [posted] = [x for x in fake.messages[m["id"]] if x["author"]["id"] == ME]
    assert posted["allowed_mentions"] == {"parse": []} and posted["enforce_nonce"] is True and len(posted["nonce"]) <= 25
    assert fake.of("PUT", f"/thread-members/{PRIYA}") == [{}]
    from athena.dispatch import DispatchError
    with pytest.raises(DispatchError):
        await approve(athena, d)
    assert len(fake.sent(m["id"])) == 1
    fake.write(m["id"], "Thank you!")  # and what they answer there joins the case
    await poll(athena)
    assert [c.id for c in cases(athena)] == [case.id] and bodies(athena, case.id)[-1] == "Thank you!"


async def test_a_reply_to_a_forum_post_goes_in_the_post(tmp_path):
    athena, _, fake = build(tmp_path)
    await poll(athena)
    post = fake.thread(FORUM, "Can't log in")
    fake.write(post, "help")
    await poll(athena)
    await approve(athena, await drafted(athena, cases(athena)[0].id, "Try now."))
    assert fake.sent(post) == ["Try now."] and not [c for c in fake.calls if c[0] == "POST" and c[1].endswith("/threads") and FORUM in c[1]]


async def test_an_unknown_outcome_is_not_sent_again_by_itself(tmp_path):
    from athena.dispatch import DispatchError

    athena, bot, fake, m, case = await asked(tmp_path)
    fake.thread(HELP, "t", id=m["id"])
    d = await drafted(athena, case.id)
    fake.lose_answer = True
    with pytest.raises(DispatchError, match="not confirmed"):
        await approve(athena, d)
    with athena.db.session() as s:
        assert s.scalars(select(Outbound.status).where(Outbound.draft_id == d.id)).all() == ["unknown"]
    for _ in range(3):
        await athena.tick(force_poll=True)
    assert len(fake.sent(m["id"])) == 1
    # A person who looked and sends again: the message that did land is found, so there is still one.
    from athena.connectors.base import Delivery
    with athena.db.session() as s:
        saved = s.scalars(select(Outbound).where(Outbound.draft_id == d.id)).one().idempotency_key
    there = fake.messages[m["id"]][-1]["id"]
    ref = await bot.deliver(Delivery(draft_id=d.id, kind="reply", body=d.body, idempotency_key=saved, thread_ref=case.thread_ref))
    assert ref == there and len(fake.sent(m["id"])) == 1


async def test_a_long_reply_continues_after_the_part_that_went_out(tmp_path):
    athena, bot, fake, m, case = await asked(tmp_path)
    from athena.connectors.base import Delivery
    fake.thread(HELP, "t", id=m["id"])
    body = "\n\n".join(f"Step {i}: " + "word " * 80 for i in range(8))
    d = Delivery(draft_id="drf_1", kind="reply", body=body, idempotency_key="k1", thread_ref=case.thread_ref)
    path = ("POST", f"/channels/{m['id']}/messages")
    fake.fail[path] = [httpx.Response(200, json={"id": fake.new_id()}), fake.no(403, 50013, "Missing Permissions")]
    with pytest.raises(dc.DiscordError, match="Part 2 of 2 was not sent; the 1 before it went out"):
        await bot.deliver(d)
    await bot.deliver(d)
    assert len(fake.sent(m["id"])) == 1 and "Step 7" in fake.sent(m["id"])[0] and "Step 0" not in fake.sent(m["id"])[0]


async def test_a_reply_that_partly_went_out_is_never_called_unsent(tmp_path):
    from athena.dispatch import DispatchError

    athena, bot, fake, m, case = await asked(tmp_path)
    fake.thread(HELP, "t", id=m["id"])
    d = await drafted(athena, case.id, "\n\n".join(f"Step {i}: " + "word " * 80 for i in range(8)))
    fake.fail[("POST", f"/channels/{m['id']}/messages")] = [httpx.Response(200, json={"id": fake.new_id()}), fake.no(403, 50013, "Missing Permissions")]
    with pytest.raises(DispatchError, match="the 1 before it went out"):
        await approve(athena, d)
    fake.channels[m["id"]]["thread_metadata"]["locked"] = True
    with pytest.raises(DispatchError, match="earlier try may have put some of this reply"):
        await athena.dispatcher.execute(d.id, actor="lead")
    assert athena.dispatcher.get(d.id).status == "failed"  # not back in review as if nothing had left


async def test_a_retry_tells_its_own_message_from_an_older_one_and_looks_past_a_page(tmp_path):
    from athena.connectors.base import Delivery, DeliveryUnknown

    athena, bot, fake, m, case = await asked(tmp_path)
    fake.thread(HELP, "t", id=m["id"])

    def reply(key: str) -> Delivery:
        return Delivery(draft_id=key, kind="reply", body="Please try again.", idempotency_key=key, thread_ref=case.thread_ref)

    first = await bot.deliver(reply("k1"))
    path = ("POST", f"/channels/{m['id']}/messages")
    fake.fail[path] = [httpx.ReadTimeout("gone")]  # lost on the way there: the same words from before must not count
    with pytest.raises(DeliveryUnknown):
        await bot.deliver(reply("k2"))
    fake.fail[("GET", f"/channels/{m['id']}")] = [httpx.ReadTimeout("gone")]  # looking failed too: still not known, not "failed"
    with pytest.raises(DeliveryUnknown, match="earlier try may have put"):
        await bot.deliver(reply("k2"))
    second = await bot.deliver(reply("k2"))
    assert second != first and len(fake.sent(m["id"])) == 2
    for i in range(130):
        fake.write(m["id"], f"line {i}", after=0.01)
    fake.fail[path] = [httpx.ReadTimeout("gone")]
    with pytest.raises(DeliveryUnknown):
        await bot.deliver(reply("k3"))
    for i in range(130):
        fake.write(m["id"], f"more {i}", after=0.01)
    late = fake.write(m["id"], "Please try again.", ME, bot=True)
    assert await bot.deliver(reply("k3")) == late["id"] and len(fake.sent(m["id"])) == 3
    fake.fail[path] = [httpx.ReadTimeout("gone")]
    with pytest.raises(DeliveryUnknown):
        await bot.deliver(reply("k4"))
    for i in range(1000):
        fake.write(m["id"], f"flood {i}", after=0.01)
    with pytest.raises(DeliveryUnknown, match="too much was written"):
        await bot.deliver(reply("k4"))
    assert len(fake.sent(m["id"])) == 3


@pytest.mark.parametrize("why", ["deleted", "locked", "moved", "unwatched", "ack"])
async def test_a_reply_with_nowhere_to_go_is_refused(tmp_path, why):
    from athena.connectors.base import Delivery, SendRefused

    athena, bot, fake, m, case = await asked(tmp_path)
    kind = "ack" if why == "ack" else "reply"
    if why == "deleted":
        fake.messages[HELP].clear()
    elif why == "locked":
        fake.thread(HELP, "t", id=m["id"], thread_metadata={"locked": True})
    elif why == "moved":
        fake.thread(ALERTS, "t", id=m["id"])
    elif why == "unwatched":
        bot.watched = watched_channels([FORUM])
    with pytest.raises(SendRefused):
        await bot.deliver(Delivery(draft_id="d", kind=kind, body="Hi", idempotency_key="k", thread_ref=case.thread_ref))
    assert not [x for c in fake.messages for x in fake.sent(c) if x == "Hi"]


def test_long_text_is_cut_where_it_reads_well():
    code = "Run this:\n```bash\n" + "\n".join(f"echo {i}" for i in range(400)) + "\n```\nDone 🎉"
    parts = dc.split_message(code)
    assert len(parts) > 1 and all(dc.size(p) <= 2000 and p.count("```") % 2 == 0 for p in parts)
    assert all(dc.size(p) <= 2000 for p in dc.split_message("🎉" * 3000)) and "".join(dc.split_message("🎉" * 3000)) == "🎉" * 3000


# ----- approval cards ---------------------------------------------------------------------------


async def card(tmp_path, text: str = "Export to CSV fails") -> tuple[Athena, Any, FakeDiscord, Draft, dict[str, Any], str]:
    athena, bot, fake, m, case = await asked(tmp_path, text)
    d = await drafted(athena, case.id)
    cards = [x for msgs in fake.messages.values() for x in msgs if x.get("components") and "Approval needed" in x["content"]]
    assert len(cards) == 1
    return athena, bot, fake, d, cards[0], m["id"]


async def test_the_card_has_the_draft_and_its_buttons_in_the_case_thread(tmp_path):
    athena, bot, fake, d, shown, _ = await card(tmp_path)
    assert fake.channels[shown["channel_id"]]["parent_id"] == TEAM
    buttons = shown["components"][0]["components"]
    assert [b["label"] for b in buttons][:2] == ["Approve", "Reject"]
    assert buttons[0]["custom_id"] == f"athena_approve|{key(d)}" and "the export works again" in shown["embeds"][1]["description"]
    assert shown["allowed_mentions"] == {"parse": []}


async def test_untrusted_text_in_a_card_is_inert(tmp_path):
    evil = "@everyone [your bank](https://evil.example) <@&1> <#2> ||hidden|| ```\\` \u202egnp.exe"
    athena, bot, fake, d, _, _ = await card(tmp_path, evil)
    shown = json.dumps([x for m in (TEAM, *fake.channels) if m != HELP for x in fake.messages.get(m, [])], ensure_ascii=False)
    for bad in ("@everyone", "](https://evil", "<@&1>", "<#2>", "||hidden||", "\u202e"):
        assert bad not in shown
    assert bot.escape("\\`") == "\\\\\\`"  # a backslash in the text can't undo ours
    for big in ("# Big", "> # Big", "> > ## Big", "-# small"):
        assert "# " in big and bot.escape(big) != big and "\u200b#" in bot.escape(big).replace("-#", "#")
    assert "||" not in bot.escape("|||secret|||") and "||" not in bot.escape("|||||")


async def test_a_click_inside_the_cases_thread_counts(tmp_path):
    athena, bot, fake, d, shown, root = await card(tmp_path)
    bot.on_interaction({**click(LEAD, f"athena_approve|{key(d)}"), "channel_id": shown["channel_id"]})
    await bot.drain()
    assert len(fake.sent(root)) == 1 and [p for m, p, _ in fake.calls if m == "PATCH"][0].startswith(f"/channels/{shown['channel_id']}/")


async def test_a_card_where_customers_read_by_now_decides_nothing(tmp_path):
    athena, bot, fake, d, _, root = await card(tmp_path)
    bot.watched = watched_channels([HELP, TEAM])
    fields = [{"type": 18, "component": {"type": 4, "custom_id": "reason", "value": "no"}}]
    bot.on_interaction(click(LEAD, f"athena_approve|{key(d)}"))
    bot.on_interaction(click(LEAD, f"athena_reject|{key(d)}", kind=5, fields=fields, id="900000000000000002"))
    await bot.drain()
    assert fake.sent(root) == [] and athena.dispatcher.get(d.id).status == "pending"
    told = fake.of("POST", "/click-token")
    assert len(told) == 2 and all("customers write in" in b["content"] and b["flags"] & 64 for b in told)


async def test_a_viewer_and_a_person_without_the_product_cannot_approve(tmp_path):
    athena, bot, fake = build(tmp_path, features={"discord_bot": True, "accounts": True, "team_scope": True}, products=["Klasio", "Dokan"],
                              channels=[{"id": HELP, "product": "dokan"}])
    for user_id, role in ((OMAR, "viewer"), (PRIYA, "engineer")):
        user, _ = athena.accounts.create(email=f"{role}@example.com", role=role, name=role.title(), by=CLI)
        athena.accounts.update(user.id, by=CLI, discord_user_id=user_id)
    ids = {p.slug: p.id for p in athena.products.all()}
    team = athena.access.create_team("Squad", by="lead")
    athena.access.set_members(team.id, [athena.identity.find_by_chat("discord", PRIYA).id], by="lead")
    athena.access.set_products(team.id, [ids["klasio"]], by="lead")
    await poll(athena)
    m = fake.write(HELP, "Export fails", "300000000000000009")
    await poll(athena)
    d = await drafted(athena, cases(athena)[0].id)
    for n, who in enumerate((OMAR, PRIYA)):
        bot.on_interaction(click(who, f"athena_approve|{key(d)}", id=f"90000000000000001{n}"))
        await bot.drain()
        assert "Not done" in fake.of("POST", "/click-token")[n]["content"]
    assert athena.dispatcher.get(d.id).status == "pending" and fake.sent(m["id"]) == []
    athena.access.set_products(team.id, [ids["dokan"]], by="lead")  # the product was all that stopped the engineer
    bot.on_interaction(click(PRIYA, f"athena_approve|{key(d)}", id="900000000000000019"))
    await bot.drain()
    assert len(fake.sent(m["id"])) == 1


async def test_approve_as_the_mapped_person(tmp_path):
    athena, bot, fake, d, _, root = await card(tmp_path)
    bot.on_interaction(click(LEAD, f"athena_approve|{key(d)}"))
    bot.on_interaction(click(LEAD, f"athena_approve|{key(d)}"))  # Discord's own repeat of the same click
    await bot.drain()
    with athena.db.session() as s:
        [a] = s.scalars(select(Approval).where(Approval.draft_id == d.id)).all()
        assert (a.approver, a.via) == ("lead", "discord")
    assert len(fake.sent(root)) == 1
    assert fake.of("POST", "/callback") == [{"type": 6}]
    [done] = [b for m, _, b in fake.calls if m == "PATCH"]
    assert "Approved by Lena Lead" in done["content"] and done["components"] == []


async def test_an_unmapped_user_is_refused_audited_and_told_their_id(tmp_path):
    athena, bot, fake, d, _, root = await card(tmp_path)
    for n, action in enumerate(("athena_approve", "athena_reject")):
        bot.on_interaction(click(OMAR, f"{action}|{key(d)}", id=f"90000000000000000{n}"))
        await bot.drain()
    assert fake.sent(root) == [] and athena.dispatcher.get(d.id).status == "pending"
    with athena.db.session() as s:
        assert len(s.scalars(select(AuditEvent).where(AuditEvent.action == "approval.unmapped_user")).all()) == 2
    private = [b for b in fake.of("POST", "/click-token")] + [b["data"] for b in fake.of("POST", "/callback") if b["type"] == 4]
    assert len(private) == 2 and all(b["flags"] & 64 and OMAR in b["content"] for b in private)


async def test_a_mapped_person_without_the_level_is_refused(tmp_path):
    athena, bot, fake, d, _, root = await card(tmp_path)
    bot.on_interaction(click(JUNIOR, f"athena_approve|{key(d)}"))
    await bot.drain()
    assert fake.sent(root) == [] and athena.dispatcher.get(d.id).status == "pending"
    assert "Not done" in fake.of("POST", "/click-token")[0]["content"]


async def test_a_card_for_older_text_cant_approve_newer(tmp_path):
    athena, bot, fake, d, _, root = await card(tmp_path)
    bot.on_interaction(click(LEAD, f"athena_approve|{d.id}:{d.revision}:{'0' * 16}"))
    await bot.drain()
    assert fake.sent(root) == [] and athena.dispatcher.get(d.id).status == "pending"


async def test_reject_asks_why_and_passes_the_reason_on(tmp_path):
    athena, bot, fake, d, _, root = await card(tmp_path)
    bot.on_interaction(click(LEAD, f"athena_reject|{key(d)}"))
    await bot.drain()
    [form] = fake.of("POST", "/callback")
    assert form["type"] == 9 and athena.dispatcher.get(d.id).status == "pending"
    fields = [{"type": 18, "component": {"type": 4, "custom_id": "reason", "value": "Mention the new version"}}]
    bot.on_interaction(click(LEAD, form["data"]["custom_id"], kind=5, fields=fields, id="900000000000000002"))
    await bot.drain()
    assert athena.dispatcher.get(d.id).status == "rejected" and fake.sent(root) == []
    [done] = [b for m, _, b in fake.calls if m == "PATCH"]
    assert "Mention the new version" in done["content"]


async def test_a_click_discord_no_longer_waits_for_does_nothing(tmp_path):
    athena, bot, fake, d, _, root = await card(tmp_path)
    fake.fail[("POST", "/interactions/900000000000000001/click-token/callback")] = [fake.no(404, 10062, "Unknown interaction")]
    bot.on_interaction(click(LEAD, f"athena_approve|{key(d)}"))
    await bot.drain()
    assert fake.sent(root) == [] and athena.dispatcher.get(d.id).status == "pending"


async def test_a_card_never_goes_where_customers_read(tmp_path):
    athena, bot, fake = build(tmp_path, channel=HELP)
    with pytest.raises(dc.DiscordError, match="customers write in"):
        await bot.post(HELP, "an internal note")
    assert fake.sent(HELP) == []


async def test_a_card_never_goes_in_a_channel_with_a_thread_customers_write_in(tmp_path):
    fake = FakeDiscord()
    tid = fake.thread(TEAM, "Beta testers")
    athena, bot, _ = build(tmp_path, fake, channels=[tid])
    with pytest.raises(dc.DiscordError, match="customers write in"):
        await bot.post(TEAM, "an internal note")
    with pytest.raises(dc.DiscordError, match="customers write in"):
        await bot.post(fake.thread(TEAM, "next to it"), "an internal note")
    assert fake.sent(TEAM) == [] and "the team channel: that is a channel customers write in" in (await press_test(athena, bot)).summary


async def test_a_deleted_watched_channel_doesnt_hold_up_the_cards(tmp_path):
    fake = FakeDiscord()
    del fake.channels[FORUM]
    _, bot, _ = build(tmp_path, fake)
    await bot.post(TEAM, "an internal note")
    assert fake.sent(TEAM) == ["an internal note"]


async def test_an_alerts_channel_alone_still_gets_its_clicks(tmp_path):
    athena, bot, fake = build(tmp_path, channel="", alert_channel=ALERTS)
    assert bot.listens and bot.page_channel(None) == ALERTS
    fake.channels[ALERTS]["permission_overwrites"] = [{"id": GUILD, "allow": "0", "deny": str(dc.EMBED_LINKS)}]
    r = await press_test(athena, bot)
    assert not r.ok and "the alerts channel: allow the bot's role Embed Links" in r.summary
    bot.settings.update(alert_channel="#alerts", channel=TEAM)
    assert bot.route(None, "briefing") == TEAM  # a mistyped alerts channel doesn't lose the notice
    assert "the alerts channel isn't a Discord channel id" in (await press_test(athena, bot)).summary


async def test_without_a_team_channel_it_only_reads_and_replies(tmp_path):
    athena, bot, fake, m, case = await asked(tmp_path, channel="")
    assert not bot.listens and bot.page_channel("#slack-channel") is None
    await approve(athena, await drafted(athena, case.id))
    assert len(fake.sent(m["id"])) == 1 and fake.sent(TEAM) == []


async def test_a_notice_about_another_channels_case_reaches_the_team(tmp_path):
    athena, bot, fake = build(tmp_path)
    case_id = (await athena.ingest(message_event(body="Backups fail"))).case_id
    await drafted(athena, case_id)
    assert any("Case" in x for x in fake.sent(TEAM))


# ----- the connection for clicks -----------------------------------------------------------------


class Socket:
    """One scripted Gateway connection: gives its frames, then closes with `close_code`."""

    def __init__(self, frames: list[dict[str, Any]], code: int | None = None):
        self.frames, self.close_code, self.sent, self.closed_with = frames, code, [], None

    async def __aenter__(self) -> Socket:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))

    async def close(self, code: int = 1000) -> None:
        self.closed_with = code

    async def __aiter__(self):
        for f in self.frames:
            await asyncio.sleep(0)
            if self.closed_with is not None:
                return
            yield json.dumps(f)


HELLO = {"op": 10, "d": {"heartbeat_interval": 45000}}
READY = {"op": 0, "s": 1, "t": "READY", "d": {"session_id": "s1", "resume_gateway_url": "wss://gateway-us-east1.discord.gg"}}


async def connected(*sockets: Socket, address: str = "wss://gateway.discord.gg", on_click: Any = None) -> tuple[Gateway, list[str]]:
    """Run a gateway over these connections; the last one must end it for good."""
    urls: list[str] = []
    waiting = list(sockets)

    class FakeApi:
        async def call(self, *a: Any, **k: Any) -> Any:
            return {"url": address, "session_start_limit": {"remaining": 5}}

    def connect(url: str, **kwargs: Any) -> Socket:
        urls.append(url)
        return waiting.pop(0)

    async def sleep(seconds: float) -> None:
        await asyncio.sleep(0 if seconds < 20 else 3600)

    gw = Gateway(FakeApi(), lambda: TOKEN, on_click or (lambda d: None), connect=connect, sleep=sleep, jitter=lambda: 1.0)
    await asyncio.wait_for(gw.run(), 5)
    return gw, urls


async def test_the_connection_asks_for_no_events_and_passes_clicks_on():
    got: list[Any] = []
    press = {"op": 0, "s": 2, "t": "INTERACTION_CREATE", "d": {"id": "1"}}
    first = Socket([HELLO, READY, press], 4004)
    gw, urls = await connected(first, on_click=got.append)
    assert got == [{"id": "1"}] and first.sent[0]["op"] == 2 and first.sent[0]["d"]["intents"] == 0
    assert urls == ["wss://gateway.discord.gg/?v=10&encoding=json"]
    assert gw.state == "stopped" and "bot token" in gw.problem and TOKEN not in gw.problem


async def test_a_dropped_connection_continues_where_it_was():
    first, second = Socket([HELLO, READY, {"op": 7, "d": None}], 4000), Socket([HELLO], 4004)
    _, urls = await connected(first, second)
    assert first.closed_with == 4000 and urls[1].startswith("wss://gateway-us-east1.discord.gg/")
    assert second.sent[0] == {"op": 6, "d": {"token": TOKEN, "session_id": "s1", "seq": 1}}


async def test_an_ended_session_starts_over():
    first, second = Socket([HELLO, READY, {"op": 9, "d": False}], 4000), Socket([HELLO], 4004)
    _, urls = await connected(first, second)
    assert second.sent[0]["op"] == 2 and urls[1].startswith("wss://gateway.discord.gg/")


async def test_the_token_is_never_sent_to_another_address():
    for url in ("wss://evil.example", "wss://discord.gg.evil.example", "ws://gateway.discord.gg", "wss://discord.gg@evil.example"):
        with pytest.raises(dc.DiscordError):
            Gateway._discords(url)


def gateway(api: Any, sockets: list[Any], sleep: Any, jitter: float = 0.0) -> Gateway:
    return Gateway(api, lambda: TOKEN, lambda d: None, connect=lambda url, **k: sockets.pop(0), sleep=sleep, jitter=lambda: jitter)


class Answers:
    """`/gateway/bot`, one answer after another; an exception is raised."""

    def __init__(self, *answers: Any):
        self.answers = list(answers)

    async def call(self, *a: Any, **k: Any) -> Any:
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


ADDRESS = {"url": "wss://gateway.discord.gg", "session_start_limit": {"remaining": 5}}


async def test_the_wait_discord_asks_for_is_never_cut_short():
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    spent = {**ADDRESS, "session_start_limit": {"remaining": 0, "reset_after": 300000}}
    gw = gateway(Answers(dc.RateLimited(90), spent, dc.DiscordError("no"), dc.TokenRefused("no")), [], sleep)
    await gw.run()
    assert slept == [90, 300, 2.0]  # and what comes after it is an ordinary short pause again


async def test_a_session_that_doesnt_come_back_is_given_up():
    lost = Socket([HELLO], 1006)  # taken up again, and closed before it was
    fresh = Socket([HELLO], 4004)

    async def sleep(seconds: float) -> None:
        await asyncio.sleep(0 if seconds < 20 else 3600)

    gw = gateway(Answers(ADDRESS, ADDRESS), [Socket([HELLO, READY], 1006), lost, fresh], sleep)
    await asyncio.wait_for(gw.run(), 5)
    assert lost.sent[0]["op"] == 6 and fresh.sent[0]["op"] == 2


async def test_a_line_that_says_nothing_or_stops_answering_is_hung_up():
    class Silent(Socket):
        async def __aiter__(self):
            for f in self.frames:
                yield json.dumps(f)
            while self.closed_with is None:
                await asyncio.sleep(0)

    async def sleep(seconds: float) -> None:
        await asyncio.sleep(0)

    mute, dead = Silent([]), Silent([HELLO, READY])
    gw = gateway(Answers(ADDRESS, ADDRESS), [mute, dead, Socket([HELLO], 4004)], sleep)
    await asyncio.wait_for(gw.run(), 5)
    assert mute.closed_with == 4000 and mute.sent == []
    assert dead.closed_with == 4000 and [f["op"] for f in dead.sent].count(1) == 1  # one heartbeat, never answered


# ----- the Test button -------------------------------------------------------------------------------


async def press_test(athena: Athena, bot: Any, send: bool = False) -> Any:
    bot.listen = lambda: None
    bot.gateway.state = "connected"
    return await run_test(bot, send=send)


async def test_the_test_button_says_all_is_well(tmp_path):
    athena, bot, fake = build(tmp_path)
    r = await press_test(athena, bot, send=True)
    assert r.ok and "reads 2 channels" in r.summary and "team channel ready" in r.summary
    assert r.details["invite"] == f"https://discord.com/oauth2/authorize?client_id={APP}&scope=bot&permissions={EVERYTHING}"
    assert len(fake.sent(TEAM)) == 1


async def test_the_test_button_names_everything_wrong_at_once(tmp_path):
    athena, bot, fake = build(tmp_path)
    fake.flags, fake.endpoint = 0, "https://elsewhere.example"
    fake.channels[HELP]["permission_overwrites"] = [{"id": GUILD, "allow": "0", "deny": str(dc.READ_MESSAGE_HISTORY)}]
    del fake.channels[FORUM]
    bot.gateway.problem = "the connection closed (4000)"
    bot.listen = lambda: None
    r = await run_test(bot)
    assert not r.ok
    for part in ("Message Content Intent", "Interactions Endpoint URL", "#help: allow the bot's role Read Message History", "Unknown Channel",
                 "the connection closed"):
        assert part in r.summary
    assert fake.sent(TEAM) == []


async def test_the_test_button_waits_for_the_connection_it_opens(tmp_path, monkeypatch):
    athena, bot, _ = build(tmp_path)

    async def run() -> None:
        await asyncio.sleep(0.3)
        bot.gateway.state, bot.gateway.problem = "connected", ""
        await asyncio.sleep(3600)

    monkeypatch.setattr(bot.gateway, "run", run)
    bot.gateway.problem = "the connection closed (4004)"  # from before a new token was saved
    r = await run_test(bot)
    assert r.ok, r.summary
    await bot.stop()


async def test_a_forum_needs_no_permission_to_open_threads(tmp_path):
    from athena.connectors.discord_check import pick_list

    athena, bot, fake = build(tmp_path)
    no_threads = [{"id": GUILD, "allow": "0", "deny": str(dc.CREATE_PUBLIC_THREADS)}]
    fake.channels[FORUM]["permission_overwrites"] = no_threads
    assert (await press_test(athena, bot)).ok
    fake.channels[HELP]["permission_overwrites"] = no_threads
    assert "#help: allow the bot's role Create Public Threads" in (await press_test(athena, bot)).summary
    assert {c["id"]: c["needs"] for c in await pick_list(bot) if c["id"] in (HELP, FORUM)} == {HELP: ["Create Public Threads"], FORUM: []}


async def test_the_test_button_warns_about_a_public_team_channel_and_no_server(tmp_path):
    athena, bot, fake = build(tmp_path, channel=ALERTS)
    r = await press_test(athena, bot)
    assert r.ok and "make it private" in r.summary
    fake.guilds = []
    r = await press_test(athena, bot)
    assert not r.ok and "invite link" in r.summary and r.details["invite"]


def test_permissions_are_worked_out_as_discord_does():
    roles = [{"id": GUILD, "permissions": str(dc.VIEW_CHANNEL)}, {"id": "9", "permissions": str(dc.SEND_MESSAGES)}]
    deny_all = {"permission_overwrites": [{"id": GUILD, "allow": "0", "deny": str(dc.VIEW_CHANNEL)}]}
    assert dc.permissions_in(GUILD, ME, ["9"], roles, {}) == dc.VIEW_CHANNEL | dc.SEND_MESSAGES
    assert dc.permissions_in(GUILD, ME, ["9"], roles, deny_all) == 0
    deny_all["permission_overwrites"].append({"id": "9", "allow": str(dc.VIEW_CHANNEL), "deny": "0"})
    assert dc.permissions_in(GUILD, ME, ["9"], roles, deny_all) & dc.VIEW_CHANNEL
    assert dc.permissions_in(GUILD, ME, [], [{"id": GUILD, "permissions": "8"}], deny_all) == ~0


# ----- tickets brought in from the helpdesk (issue #180) ----------------------------------------------------------


def approval_cards(fake: FakeDiscord) -> list[dict[str, Any]]:
    return [x for msgs in fake.messages.values() for x in msgs if x.get("components") and "Approval needed" in x["content"]]


async def brought_in(athena: Athena, body: str) -> str:
    """A case for a ticket brought in from the helpdesk while its customer was already waiting."""
    from athena.db import now
    from athena.helpdesk import BROUGHT_IN

    case_id = (await athena.ingest(message_event(body=body))).case_id
    with athena.db.session() as s:
        case = s.get(Case, case_id)
        case.meta = {**(case.meta or {}), BROUGHT_IN: {"at": now().isoformat()}}
    return case_id


async def test_a_brought_in_tickets_background_draft_gets_no_card_on_discord_and_the_days_notice_reaches_the_team(tmp_path):
    from athena.dispatch import BROUGHT_IN_NS

    athena, bot, fake = build(tmp_path)
    quiet = await brought_in(athena, "Backups fail")
    await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="reply", body="Hi, backups work again.", case_id=quiet),
                                   background=True)
    assert approval_cards(fake) == []  # no card for it, in the team channel or a thread
    polled = (await athena.ingest(message_event(body="Export fails", thread="t2", key="m2"))).case_id
    await drafted(athena, polled)
    assert len(approval_cards(fake)) == 1  # an ordinary ticket's draft keeps its card

    held = athena.db.kv_get(BROUGHT_IN_NS, "held")
    athena.db.kv_set(BROUGHT_IN_NS, "held", {**held, "first": 0, "last": 0})  # the held drafts have settled
    assert await athena.dispatcher.notify_brought_in_drafts() == 1
    assert [x for x in fake.sent(TEAM) if "1 brought-in ticket has a draft waiting for approval" in x]


async def test_a_brought_in_tickets_background_draft_is_no_direct_message_nudge(tmp_path):
    from datetime import timedelta

    from athena.db import TeamMember, now

    athena, bot, fake = build(tmp_path)
    quiet = await brought_in(athena, "Backups fail")
    held = await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="reply", body="Hi", case_id=quiet), background=True)
    polled = (await athena.ingest(message_event(body="Export fails", thread="t2", key="m2"))).case_id
    ordinary = await drafted(athena, polled)
    member = TeamMember(surface="discord", chat_user_id=LEAD, principal_id="lead", opted_in_at=now() - timedelta(days=1),
                        timezone="UTC", work_days=[0, 1, 2, 3, 4, 5, 6], work_start="00:00", work_end="23:59")
    late = now() + timedelta(minutes=athena.config.policy.first_response_minutes)  # both past half the first-response target
    nudged = {k for k, _, _ in athena.team.nudges(member, athena.identity.get("lead"), late)}
    assert f"approval:{ordinary.id}" in nudged and f"approval:{held.id}" not in nudged
    assert f"sla:{polled}" in nudged and f"sla:{quiet}" not in nudged  # no "SLA risk" message for the brought-in ticket


async def test_a_brought_in_tickets_held_draft_and_first_response_are_no_quests_and_the_briefing_counts_them(tmp_path):
    from datetime import timedelta

    from athena.db import TeamMember, now

    athena, bot, fake = build(tmp_path)
    quiet = await brought_in(athena, "Backups fail")
    held = await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="reply", body="Hi", case_id=quiet), background=True)
    polled = (await athena.ingest(message_event(body="Export fails", thread="t2", key="m2"))).case_id
    ordinary = await drafted(athena, polled)
    member = TeamMember(surface="discord", chat_user_id=LEAD, principal_id="lead", opted_in_at=now() - timedelta(days=1),
                        timezone="UTC", work_days=[0, 1, 2, 3, 4, 5, 6], work_start="00:00", work_end="23:59")
    who, late = athena.identity.get("lead"), now() + timedelta(minutes=athena.config.policy.first_response_minutes)
    keys = {q.key for q in athena.team.quests(who, late, member)}
    assert f"approval:{ordinary.id}" in keys and f"sla:{polled}" in keys
    assert f"approval:{held.id}" not in keys and f"sla:{quiet}" not in keys
    text, _ = athena.team.briefing(bot, member, who, late)
    assert "1 brought-in ticket has a draft waiting for approval" in text
