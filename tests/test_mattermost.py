"""The Mattermost bot does what the Slack bot does, over Mattermost's transport."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlencode

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena.config import ConnectorConfig, Reviewer
from athena.db import Approval, AuditEvent, Case
from athena.runtime import Athena
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event, response, text_block

BASE = "https://chat.example.com"
ACTION_TOKEN = "act-secret"
COMMAND_TOKEN = "cmd-secret"


class FakeMattermost:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.thread: dict[str, Any] = {"order": [], "posts": {}}
        self.n = 0

    def __call__(self, r: httpx.Request) -> httpx.Response:
        path = r.url.path
        body = json.loads(r.content) if r.content else None
        if not path.startswith("/api/v4/"):
            self.calls.append(("response_url", path, body))
            return httpx.Response(200, json={})
        assert r.headers["authorization"] == "Bearer mm-bot-token"
        path = path.removeprefix("/api/v4")
        self.calls.append((r.method, path, body))
        if r.method == "POST" and path == "/posts":
            self.n += 1
            return httpx.Response(201, json={"id": f"post{self.n}", "channel_id": body["channel_id"]})
        if path == "/users/me":
            return httpx.Response(200, json={"id": "BOT"})
        if path.startswith("/users/"):
            uid = path.rsplit("/", 1)[-1]
            email = "agent@example.com" if uid in ("mmagent", "mmunverified", "mmguest") else ""
            return httpx.Response(200, json={"id": uid, "email": email, "email_verified": uid != "mmunverified",
                                             "roles": "system_guest" if uid == "mmguest" else "system_user"})
        if path.endswith("/thread") or path.endswith("/posts"):
            return httpx.Response(200, json=self.thread)
        return httpx.Response(200, json={})

    def of(self, method: str, path: str) -> list[Any]:
        return [b for m, p, b in self.calls if m == method and (p == path or (path.endswith("*") and p.startswith(path[:-1])))]


def build(tmp_path, script: list[Any] | None = None) -> tuple[Athena, Any, FakeMattermost]:
    cfg = make_config(
        tmp_path,
        reviewers=[Reviewer(id="lead", name="Lena Lead", max_level=4, token="t", mattermost_user_id="mmlead"),
                   Reviewer(id="agent", name="Ali Agent", max_level=3, token="t", email="agent@example.com"),
                   Reviewer(id="junior", max_level=2, token="t", mattermost_user_id="mmjunior")],
        connectors=[ConnectorConfig(type="fake", name="desk"),
                    ConnectorConfig(type="mattermost", name="mattermost", url=BASE, bot_token="mm-bot-token", channel="chsupport",
                                    action_token=ACTION_TOKEN, command_token=COMMAND_TOKEN, websocket=False)],
        features={"mattermost_bot": True, "hello_athena": True},
    )
    athena = Athena(cfg, client=FakeClient(script or []))
    fake = FakeMattermost()
    bot = athena.connectors.get("mattermost")
    bot._http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    return athena, bot, fake


async def act(bot, user: str, action: str, value: str, *, token: str = ACTION_TOKEN, post: str = "post2") -> Any:
    body = json.dumps({"user_id": user, "channel_id": "chsupport", "post_id": post, "trigger_id": "trig",
                       "context": {"action": action, "value": value, "token": token}}).encode()
    reply = await bot.handle_webhook(body, {"content-type": "application/json"})
    await bot.drain()
    return reply


async def draft_on_case(athena):
    case_id = (await athena.ingest(message_event())).case_id
    d = await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="reply", body="Hi Priya, fixed.", case_id=case_id))
    return case_id, d


async def test_case_threads_and_cards(tmp_path):
    athena, bot, fake = build(tmp_path)
    case_id, d = await draft_on_case(athena)
    parent, card = fake.of("POST", "/posts")[:2]
    assert parent["channel_id"] == "chsupport" and "root_id" not in parent and case_id in parent["message"]
    assert card["root_id"] == "post1"
    actions = card["props"]["attachments"][0]["actions"]
    assert [a["name"] for a in actions] == ["Approve", "Reject"]
    assert actions[0]["integration"] == {"url": "http://127.0.0.1:8088/webhooks/mattermost",
                                         "context": {"action": "athena_approve", "value": f"{d.id}:{d.revision}:{d.content_hash[:16]}", "token": ACTION_TOKEN}}
    assert f"/drafts/{d.id}" in card["props"]["attachments"][0]["text"]  # Edit in console
    with athena.db.session() as s:
        assert s.get(Case, case_id).meta["mattermost"]["ts"] == "post1"
    await athena.dispatcher.notify_team("Escalated", case=case_id, kind="notice")
    assert fake.of("POST", "/posts")[-1]["root_id"] == "post1"


async def test_buttons_go_through_the_dispatcher(tmp_path):
    athena, bot, fake = build(tmp_path)
    _, d = await draft_on_case(athena)
    with pytest.raises(PermissionError):
        await act(bot, "mmlead", "athena_approve", f"{d.id}:{d.revision}:{d.content_hash[:16]}", token="forged")
    await act(bot, "mmjunior", "athena_approve", f"{d.id}:{d.revision}:{d.content_hash[:16]}")
    assert "may not approve L3" in fake.of("POST", "/posts/ephemeral")[-1]["post"]["message"]
    await act(bot, "mmstranger", "athena_approve", f"{d.id}:{d.revision}:{d.content_hash[:16]}")
    assert "isn't mapped" in fake.of("POST", "/posts/ephemeral")[-1]["post"]["message"]
    await act(bot, "mmlead", "athena_approve", f"{d.id}:{d.revision}:{d.content_hash[:16]}")
    await act(bot, "mmlead", "athena_approve", f"{d.id}:{d.revision}:{d.content_hash[:16]}")  # a double click
    assert athena.dispatcher.get(d.id).status == "sent"
    assert len([x for x in athena.connectors.get("desk").sent if x.draft_id == d.id]) == 1
    patch = fake.of("PUT", "/posts/post2/patch")[-1]
    assert "Approved by Lena Lead" in patch["props"]["attachments"][0]["text"] and "actions" not in patch["props"]["attachments"][0]
    with athena.db.session() as s:
        assert s.scalars(select(Approval).where(Approval.draft_id == d.id)).one().via == "mattermost"
        assert s.scalars(select(AuditEvent).where(AuditEvent.action == "approval.unmapped_user")).one().actor == "mattermost:mmstranger"


async def test_an_unverified_or_guest_email_is_not_the_account_with_that_email(tmp_path):
    athena, bot, fake = build(tmp_path)
    assert (await bot.principal("mmagent")).id == "agent"
    assert await bot.principal("mmunverified") is None  # anyone can type an address Mattermost never checked
    assert await bot.principal("mmguest") is None  # a guest from outside the team


async def test_email_mapping_and_reject_with_a_reason(tmp_path):
    athena, bot, fake = build(tmp_path)
    _, d = await draft_on_case(athena)
    await act(bot, "mmagent", "athena_reject", f"{d.id}:{d.revision}:{d.content_hash[:16]}")
    dialog = fake.of("POST", "/actions/dialogs/open")[-1]
    assert dialog["trigger_id"] == "trig" and dialog["dialog"]["callback_id"] == "athena_reject"
    submit = {"type": "dialog_submission", "callback_id": "athena_reject", "user_id": "mmagent", "state": dialog["dialog"]["state"],
              "submission": {"reason": "Wrong product"}, "cancelled": False}
    reply = await bot.handle_webhook(json.dumps(submit).encode(), {"content-type": "application/json"})
    await bot.drain()
    assert reply.body == {} and athena.dispatcher.get(d.id).status == "rejected"
    with athena.db.session() as s:
        a = s.scalars(select(Approval).where(Approval.draft_id == d.id)).one()
        assert (a.approver, a.note, a.via) == ("agent", "Wrong product", "mattermost")
    forged = {**submit, "state": json.dumps({"value": f"{d.id}:{d.revision}:{d.content_hash[:16]}", "token": "nope"})}
    with pytest.raises(PermissionError):
        await bot.handle_webhook(json.dumps(forged).encode(), {"content-type": "application/json"})


async def test_mentions_and_dms_arrive_over_the_websocket(tmp_path):
    athena, bot, fake = build(tmp_path, script=[response(text_block("It was a **CDN** outage.")), response(text_block("Nothing urgent."))])
    case_id, _ = await draft_on_case(athena)
    fake.thread = {"order": ["post1", "x1"], "posts": {"post1": {"id": "post1", "user_id": "BOT", "message": "Case header", "create_at": 1},
                                                       "x1": {"id": "x1", "user_id": "mmjunior", "message": "customer is angry", "create_at": 2}}}

    def posted(post: dict[str, Any], **data: Any) -> dict[str, Any]:
        return {"event": "posted", "data": {"post": json.dumps(post), **data}}

    bot.on_ws_event(posted({"id": "m1", "user_id": "mmlead", "channel_id": "chsupport", "root_id": "post1", "message": "@athena why?"},
                           channel_type="O", mentions=json.dumps(["BOT"])))
    await bot.drain()
    prompt = json.dumps(athena.brain.provider.client.requests[-1]["messages"][-1]["content"])
    assert case_id in prompt and "customer is angry" in prompt and "Lena Lead" in prompt
    reply = fake.of("POST", "/posts")[-1]
    assert reply["root_id"] == "post1" and "Looking into it" in reply["message"]
    assert fake.of("PUT", f"/posts/{'post' + str(fake.n)}/patch")[-1]["message"] == "It was a **CDN** outage."

    before = len(fake.calls)
    bot.on_ws_event(posted({"id": "m2", "user_id": "mmlead", "channel_id": "chsupport", "message": "lunch?"}, channel_type="O", mentions="[]"))
    bot.on_ws_event(posted({"id": "m3", "user_id": "BOT", "channel_id": "dm1", "message": "me"}, channel_type="D"))
    bot.on_ws_event(posted({"id": "m4", "user_id": "mmlead", "channel_id": "chsupport", "message": "x", "type": "system_join_channel"},
                           channel_type="O", mentions=json.dumps(["BOT"])))
    bot.on_ws_event({"event": "typing", "data": {}})
    await bot.drain()
    assert len(fake.calls) == before

    bot.on_ws_event(posted({"id": "m5", "user_id": "mmlead", "channel_id": "dm1", "message": "anything urgent?"}, channel_type="D"))
    bot.on_ws_event(posted({"id": "m5", "user_id": "mmlead", "channel_id": "dm1", "message": "anything urgent?"}, channel_type="D"))
    await bot.drain()
    assert fake.of("POST", "/posts")[-1]["channel_id"] == "dm1" and len(athena.brain.provider.client.requests) == 2


async def test_hello_athena_works_the_same(tmp_path):
    athena, bot, fake = build(tmp_path)
    bot.on_ws_event({"event": "posted", "data": {"post": json.dumps({"id": "h1", "user_id": "mmlead", "channel_id": "dm1",
                                                                     "message": "Hello Athena"}), "channel_type": "D"}})
    await bot.drain()
    msg = fake.of("POST", "/posts")[-1]
    assert "Hi Lena Lead" in msg["message"] and msg["props"]["attachments"][0]["actions"][0]["name"] == "Keep these"
    member = athena.team.member("mattermost", "mmlead")
    await act(bot, "mmlead", "athena_setup_keep", member.id)
    await act(bot, "mmlead", "athena_setup_notify", "important")
    await act(bot, "mmlead", "athena_setup_confirm", member.id)
    assert athena.team.member("mattermost", "mmlead").opted_in_at is not None


def test_slash_command_with_its_token(tmp_path):
    athena, bot, fake = build(tmp_path)
    with TestClient(create_app(athena, run_loop=False)) as client:
        form = {"command": "/athena", "text": "briefing", "user_id": "mmlead", "token": COMMAND_TOKEN,
                "response_url": f"{BASE}/hooks/commands/abc"}
        headers = {"content-type": "application/x-www-form-urlencoded"}
        assert client.post("/webhooks/mattermost", content=urlencode({**form, "token": "x"}), headers=headers).status_code == 401
        r = client.post("/webhooks/mattermost", content=urlencode(form), headers=headers)
        assert r.status_code == 200 and r.json()["response_type"] == "ephemeral"
        client.portal.call(bot.drain)
        assert "daily briefing" in fake.of("response_url", "/hooks/commands/abc")[-1]["text"]
        client.post("/webhooks/mattermost", content=urlencode({**form, "response_url": "https://evil.example.com/x"}), headers=headers)
        client.portal.call(bot.drain)
    assert len([c for c in fake.calls if c[0] == "response_url"]) == 1


def test_off_without_its_flag(tmp_path):
    cfg = make_config(tmp_path, connectors=[ConnectorConfig(type="mattermost", name="mm", url=BASE, bot_token="x", channel="c")])
    assert Athena(cfg, client=FakeClient([])).connectors.gated == {"mm": "mattermost_bot"}


async def test_the_websocket_loop_reads_events(tmp_path):
    """The real loop, against a local WebSocket server: authenticates with the bot token and hands on `posted` events."""
    import asyncio

    from websockets.asyncio.server import serve

    athena, bot, fake = build(tmp_path)
    seen_auth = []
    got: list[dict[str, Any]] = []
    bot.on_ws_event = got.append

    async def handler(ws: Any) -> None:
        seen_auth.append(ws.request.headers.get("Authorization"))
        await ws.send(json.dumps({"event": "hello", "data": {}}))
        await ws.send(json.dumps({"event": "posted", "data": {"post": "{}"}}))
        await asyncio.sleep(1)

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        bot.settings["url"] = f"http://127.0.0.1:{port}"
        bot.settings["websocket"] = True
        await bot.start()
        for _ in range(50):
            if len(got) == 2:
                break
            await asyncio.sleep(0.02)
        await bot.stop()
    assert seen_auth == ["Bearer mm-bot-token"] and [e["event"] for e in got] == ["hello", "posted"]
