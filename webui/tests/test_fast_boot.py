"""The chat app on a distant link (plan 021): each request costs about a second there, so the page opens with one
request (GET /api/bootstrap), the chat list poll is an empty 304 while nothing changed, long chats stay quick to read,
and the asset address only changes when a file's contents do."""
from __future__ import annotations

import os
import time
from pathlib import Path

from agentwebui import server
from agentwebui.server import STORE, TURNS
from agentwebui.store import Store
from agentwebui.turns import Turn

from .test_athena_auth import fake_athena, sign_in  # noqa: F401  (Athena with a person whose password must change)
from .test_athena_private_chats import PASSWORD, as_, athena, new_chat  # noqa: F401  (Athena with Sam, Kim and Lee)


async def same_as_the_four_routes(client) -> dict:
    """Bootstrap, checked against GET /api/session, /api/config, /api/chats and /api/projects asked one by one."""
    boot = await client.get("/api/bootstrap")
    assert boot.status == 200 and boot.headers["Cache-Control"] == "no-store"
    body = await boot.json()
    assert body["session"] == await (await client.get("/api/session")).json()
    if not body["session"]["signed_in"] or body["session"].get("must_change_password"):
        assert set(body) == {"session"}
        return body
    # Everything boot() in main.js reads from it.
    assert set(body) == {"session", "config", "chats", "chats_etag", "projects"}
    assert body["config"] == await (await client.get("/api/config")).json()
    chats = await client.get("/api/chats")
    assert body["chats"] == await chats.json() and body["chats_etag"] == chats.headers["ETag"]
    assert body["projects"] == await (await client.get("/api/projects")).json()
    return body


async def test_bootstrap_matches_the_four_routes(settings_for, client_for):
    client = await client_for(settings_for(password="secret"))
    signed_out = await same_as_the_four_routes(client)
    assert signed_out["session"]["signed_in"] is False
    assert (await client.post("/api/login", json={"password": "secret"})).status == 200
    await client.post("/api/projects", json={"name": "Billing"})
    await client.post("/api/chats", json={"target": "agent:fake", "title": "Refund question"})
    signed_in = await same_as_the_four_routes(client)
    assert [c["title"] for c in signed_in["chats"]] == ["Refund question"]
    assert [p["name"] for p in signed_in["projects"]] == ["Billing"]


async def test_bootstrap_holds_only_the_persons_own_chats(settings_for, client_for, athena):  # noqa: F811
    client = await client_for(settings_for(athena_url=str(athena.make_url("")).rstrip("/"), auth_mode="athena"))
    assert (await same_as_the_four_routes(client))["session"]["signed_in"] is False
    await as_(client, "sam@example.com")
    sams = await new_chat(client, "Sam's refund question")
    shared = await new_chat(client, "Sam's shared one")
    await client.put(f"/api/chats/{shared['id']}/shares", json={"people": ["kim"]})
    await as_(client, "kim@example.com")
    kims = await new_chat(client, "Kim's draft")
    body = await same_as_the_four_routes(client)
    assert {c["id"] for c in body["chats"]} == {kims["id"], shared["id"]}
    assert "shared_with" not in next(c for c in body["chats"] if c["id"] == shared["id"])
    assert sams["id"] not in str(body)
    await as_(client, "lee@example.com")
    assert (await same_as_the_four_routes(client))["chats"] == []


async def test_bootstrap_is_only_the_session_while_a_new_password_is_due(settings_for, client_for, fake_athena):  # noqa: F811
    client = await client_for(settings_for(athena_url=str(fake_athena.make_url("")).rstrip("/"), auth_mode="athena"))
    assert (await sign_in(client, "new@example.com", "temp-pass")).status == 200
    body = await same_as_the_four_routes(client)
    assert body["session"]["must_change_password"] is True


async def test_the_chat_list_answers_304_until_something_changes(settings_for, client_for, athena):  # noqa: F811
    client = await client_for(settings_for(athena_url=str(athena.make_url("")).rstrip("/"), auth_mode="athena"))
    await as_(client, "sam@example.com")
    chat = await new_chat(client, "Billing bug")
    etag = (await client.get("/api/chats")).headers["ETag"]

    async def changed() -> bool:
        nonlocal etag
        response = await client.get("/api/chats", headers={"If-None-Match": etag})
        if response.status == 304:
            assert await response.read() == b"" and response.headers["ETag"] == etag
            return False
        assert response.status == 200
        etag = response.headers["ETag"]
        return True

    assert not await changed()
    weak = await client.get("/api/chats", headers={"If-None-Match": f"W/{etag}"})  # as nginx or Cloudflare hand it back
    assert weak.status == 304
    assert (await client.patch(f"/api/chats/{chat['id']}", json={"title": "Billing bug, renamed"})).status == 200
    assert await changed() and not await changed()
    client.server.app[STORE].add_message(chat["id"], "user", "a new message")
    assert await changed() and not await changed()
    await client.put(f"/api/chats/{chat['id']}/shares", json={"people": ["kim"]})
    assert await changed() and not await changed()
    client.server.app[TURNS][chat["id"]] = Turn(chat["id"])  # a reply starting
    assert await changed() and not await changed()
    del client.server.app[TURNS][chat["id"]]  # and ending
    assert await changed()
    await as_(client, "kim@example.com")  # the same tag never stands for another person's list
    assert (await client.get("/api/chats", headers={"If-None-Match": etag})).status == 200


def test_shares_are_read_in_one_query(tmp_path: Path):
    store = Store(tmp_path / "chats.db")
    chats = [store.create_chat("agent", "fake", title=f"chat {i}", owner="sam") for i in range(12)]
    store.set_shares(chats[0]["id"], ["kim", "lee"])
    store.set_shares(chats[5]["id"], ["lee"])
    seen: list[str] = []
    store.db.set_trace_callback(seen.append)
    shares = store.shares_for([c["id"] for c in chats])
    store.db.set_trace_callback(None)
    assert len(seen) == 1
    assert shares[chats[0]["id"]] == store.shares(chats[0]["id"]) == ["kim", "lee"]
    assert shares[chats[5]["id"]] == ["lee"] and shares[chats[1]["id"]] == []
    assert store.shares_for([]) == {}


async def test_the_chat_list_reads_shares_once_not_once_per_chat(settings_for, client_for, athena):  # noqa: F811
    client = await client_for(settings_for(athena_url=str(athena.make_url("")).rstrip("/"), auth_mode="athena"))
    await as_(client, "sam@example.com")
    for i in range(8):
        await new_chat(client, f"chat {i}")
    seen: list[str] = []
    db = client.server.app[STORE].db
    db.set_trace_callback(seen.append)
    listed = await (await client.get("/api/chats")).json()
    db.set_trace_callback(None)
    assert len(listed) == 8 and all(c["shared_with"] == [] for c in listed)
    assert len([q for q in seen if "FROM chat_shares WHERE chat_id" in q]) == 1


def test_a_long_chat_reads_quickly(tmp_path: Path):
    store = Store(tmp_path / "chats.db")
    chat = store.create_chat("model", "local/small")
    for i in range(1000):
        store.add_message(chat["id"], "user", f"question {i}")
        store.add_message(chat["id"], "assistant", f"answer {i}")
    took = []
    for _ in range(3):  # the best of three, so a busy machine doesn't decide it (one pass takes about 10 ms)
        started = time.perf_counter()
        thread = store.messages(chat["id"])
        took.append(time.perf_counter() - started)
    assert min(took) < 0.1
    assert len(thread) == 2000 and all(m["siblings"] == [m["id"]] for m in thread)
    assert [m["parent"] for m in thread[:3]] == [0, thread[0]["id"], thread[1]["id"]]


def test_a_new_message_follows_the_thread_on_screen(tmp_path: Path):
    store = Store(tmp_path / "chats.db")
    chat = store.create_chat("model", "local/small")
    question = store.add_message(chat["id"], "user", "question")
    first = store.add_message(chat["id"], "assistant", "first answer")
    second = store.add_message(chat["id"], "assistant", "second answer", parent=question["id"])
    assert store.show_version(chat["id"], first["id"])
    follow_up = store.add_message(chat["id"], "user", "about the first answer")
    assert follow_up["parent"] == first["id"]
    assert [m["id"] for m in store.messages(chat["id"])] == [question["id"], first["id"], follow_up["id"]]
    assert store.messages(chat["id"])[1]["siblings"] == [first["id"], second["id"]]
    store.update_chat(chat["id"], leaf=987654)  # a leaf that isn't one of the chat's messages: the newest one
    assert store.add_message(chat["id"], "assistant", "reply")["parent"] == follow_up["id"]
    empty = store.create_chat("model", "local/small")
    assert store.add_message(empty["id"], "user", "first")["parent"] == 0


def test_the_asset_version_ignores_file_times(tmp_path: Path):
    (tmp_path / "js").mkdir()
    module = tmp_path / "js" / "main.js"
    module.write_text("export const a = 1;\n")
    (tmp_path / "index.html").write_text("<!doctype html>")
    before = server._assets_version(tmp_path)
    later = time.time() + 3600
    os.utime(module, (later, later))  # a deploy extracts every file afresh
    assert server._assets_version(tmp_path) == before
    module.write_text("export const a = 2;\n")
    assert server._assets_version(tmp_path) != before
    assert server._assets_version() == server._assets_version(server.STATIC)
