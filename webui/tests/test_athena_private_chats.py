"""Private chats (Athena, round 10): with AUTH_MODE=athena each chat is its owner's. Nobody else sees it, opens it,
searches it or writes in it, unless its owner shares it; the people it is shared with may read it and make their
own copy, never write in it. With one shared PASSWORD there is one person, who has every chat."""
from __future__ import annotations

import base64
import secrets

import pytest
from aiohttp import web

from agentwebui.store import Store

PEOPLE = {"sam@example.com": ("sam", "Sam"), "kim@example.com": ("kim", "Kim"), "lee@example.com": ("lee", "Lee")}
PASSWORD = "a-good-password-1"


@pytest.fixture
async def athena(aiohttp_server):
    tokens: dict[str, str] = {}

    async def handle(request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else None
        if request.path == "/api/auth/login":
            email = body["email"].lower()
            if email not in PEOPLE or body["password"] != PASSWORD:
                return web.json_response({"error": "Wrong email or password.", "code": "bad_credentials"}, status=401)
            token = secrets.token_urlsafe(16)
            tokens[token] = email
            return web.json_response({**session(email), "token": token})
        auth = request.headers.get("Authorization", "")
        email = tokens.get(auth[7:]) if auth.startswith("Bearer ") else None
        if email is None:
            return web.json_response({"error": "sign in first"}, status=401)
        if request.path == "/api/auth/session":
            return web.json_response(session(email))
        if request.path == "/api/people/directory":
            return web.json_response({"me": PEOPLE[email][0], "people": [
                {"id": pid, "name": name, "email": mail} for mail, (pid, name) in PEOPLE.items()]})
        return web.json_response({"detail": "Not Found"}, status=404)

    def session(email: str) -> dict:
        pid, name = PEOPLE[email]
        return {"signed_in": True, "must_change_password": False, "expires_at": "2099-01-01T00:00:00Z",
                "user": {"id": pid, "email": email, "name": name, "role": "engineer"}}

    app = web.Application()
    app.router.add_route("*", "/api/{tail:.+}", handle)
    return await aiohttp_server(app)


@pytest.fixture
async def client(settings_for, client_for, athena):
    return await client_for(settings_for(athena_url=str(athena.make_url("")).rstrip("/"), auth_mode="athena"))


async def as_(client, email: str) -> None:
    client.session.cookie_jar.clear()
    assert (await client.post("/api/login", json={"email": email, "password": PASSWORD})).status == 200


async def new_chat(client, title: str, **extra) -> dict:
    response = await client.post("/api/chats", json={"target": "agent:fake", "title": title, **extra})
    assert response.status == 201
    return await response.json()


async def test_a_chat_is_its_owners_alone(client):
    await as_(client, "sam@example.com")
    sams = await new_chat(client, "Sam's refund question")
    assert sams["owner"] == "sam" and sams["mine"] and sams["shared_with"] == []
    await as_(client, "kim@example.com")
    kims = await new_chat(client, "Kim's draft")
    listed = await (await client.get("/api/chats")).json()
    assert [c["id"] for c in listed] == [kims["id"]]
    assert (await (await client.get("/api/search", params={"q": "refund"})).json()) == []
    for method, path in [("GET", ""), ("PATCH", ""), ("DELETE", ""), ("POST", "/clone"), ("POST", "/messages"),
                         ("POST", "/retry"), ("POST", "/cancel"), ("GET", "/events"), ("PUT", "/shares"),
                         ("POST", "/leave")]:
        response = await client.request(method, f"/api/chats/{sams['id']}{path}", json={})
        assert response.status == 404, (method, path)  # never says the chat exists
    await as_(client, "sam@example.com")
    assert [c["id"] for c in await (await client.get("/api/chats")).json()] == [sams["id"]]
    assert [c["id"] for c in await (await client.get("/api/search", params={"q": "refund"})).json()] == [sams["id"]]


async def test_a_shared_chat_can_be_read_and_copied_but_not_changed(client):
    await as_(client, "sam@example.com")
    chat = await new_chat(client, "Billing bug")
    shared = await client.put(f"/api/chats/{chat['id']}/shares", json={"people": ["kim", "sam", "kim"]})
    assert shared.status == 200 and (await shared.json()) == {"shared_with": ["kim"]}  # never the owner, once each
    assert (await client.put(f"/api/chats/{chat['id']}/shares", json={"people": ["nobody"]})).status == 422

    await as_(client, "kim@example.com")
    listed = await (await client.get("/api/chats")).json()
    assert [(c["id"], c["mine"], c["owner"]) for c in listed] == [(chat["id"], False, "sam")]
    assert "shared_with" not in listed[0]  # only the owner learns whom it is shared with
    opened = await client.get(f"/api/chats/{chat['id']}")
    assert opened.status == 200 and (await opened.json())["title"] == "Billing bug"
    for method, path, body in [("PATCH", "", {"title": "mine now"}), ("DELETE", "", None),
                               ("POST", "/messages", {"text": "hi"}), ("PUT", "/shares", {"people": ["lee"]})]:
        response = await client.request(method, f"/api/chats/{chat['id']}{path}", json=body)
        assert response.status == 403 and (await response.json())["code"] == "shared_read_only", (method, path)
    copy = await (await client.post(f"/api/chats/{chat['id']}/clone")).json()
    assert copy["owner"] == "kim" and copy["mine"] and copy["shared_with"] == []

    await as_(client, "lee@example.com")
    assert (await (await client.get("/api/chats")).json()) == []
    assert (await client.get(f"/api/chats/{copy['id']}")).status == 404

    await as_(client, "kim@example.com")
    assert (await client.post(f"/api/chats/{chat['id']}/leave")).status == 204
    assert [c["id"] for c in await (await client.get("/api/chats")).json()] == [copy["id"]]
    await as_(client, "sam@example.com")
    assert (await (await client.get(f"/api/chats/{chat['id']}")).json())["shared_with"] == []
    assert (await client.post(f"/api/chats/{chat['id']}/leave")).status == 422  # the owner deletes instead


async def test_files_follow_their_chat(client):
    await as_(client, "sam@example.com")
    data = base64.b64encode(b"secret numbers").decode()
    upload = await (await client.post("/api/files", json={"name": "q3.txt", "type": "text/plain", "data": data})).json()
    assert (await client.get(f"/api/files/{upload['id']}")).status == 200
    chat = await new_chat(client, "Q3")
    await as_(client, "kim@example.com")
    assert (await client.get(f"/api/files/{upload['id']}")).status == 404
    mine = await new_chat(client, "Kim's")
    # Someone else's upload can't be attached to a message to read it.
    sent = await client.post(f"/api/chats/{mine['id']}/messages", json={"text": "", "files": [upload["id"]]})
    assert sent.status == 422
    await as_(client, "sam@example.com")
    assert (await client.put(f"/api/chats/{chat['id']}/shares", json={"people": ["kim"]})).status == 200


async def test_temporary_chats_are_private_too_and_never_shared(client):
    await as_(client, "sam@example.com")
    temp = await new_chat(client, "scratch", temporary=True)
    assert temp["temporary"] and temp["owner"] == "sam"
    assert (await client.put(f"/api/chats/{temp['id']}/shares", json={"people": ["kim"]})).status == 422
    await as_(client, "kim@example.com")
    assert (await client.get(f"/api/chats/{temp['id']}")).status == 404


async def test_one_shared_password_is_one_person_with_every_chat(settings_for, client_for):
    client = await client_for(settings_for())
    chat = await (await client.post("/api/chats", json={"target": "agent:fake", "title": "anyone"})).json()
    assert chat["mine"] and chat["owner"] == "" and "shared_with" not in chat
    assert [c["id"] for c in await (await client.get("/api/chats")).json()] == [chat["id"]]
    assert (await client.put(f"/api/chats/{chat['id']}/shares", json={"people": ["kim"]})).status == 404


def test_an_older_database_gains_owners_and_shares(tmp_path):
    import sqlite3

    path = tmp_path / "chats.db"
    old = sqlite3.connect(path)
    old.executescript("CREATE TABLE chats (id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL, "
                      "target TEXT NOT NULL, cwd TEXT NOT NULL DEFAULT '', session_id TEXT NOT NULL DEFAULT '', "
                      "created_at REAL NOT NULL, updated_at REAL NOT NULL);"
                      "INSERT INTO chats VALUES ('c1', 'old', 'agent', 'athena', '', '', 1, 1);")
    old.close()
    store = Store(path)
    chat = store.get_chat("c1")
    assert chat["owner"] == "" and store.shares("c1") == []
    assert store.list_chats("sam") == []  # nobody's until it is given an owner
    store.db.execute("UPDATE chats SET owner = 'sam' WHERE id = 'c1'")
    assert [c["id"] for c in store.list_chats("sam")] == ["c1"]
    assert store.set_shares("c1", ["kim"]) == ["kim"] and [c["id"] for c in store.list_chats("kim")] == ["c1"]
    store.db.execute("DELETE FROM chats WHERE id = 'c1'")
    assert store.shares("c1") == []  # shares go with their chat
