"""AUTH_MODE=athena: signing in with Athena accounts, against a fake Athena that answers like its /api/auth routes."""
from __future__ import annotations

import secrets
import socket

import pytest
from aiohttp import web

from agentwebui import athena_auth, config, server


@pytest.fixture
async def fake_athena(aiohttp_server):
    """Just enough of Athena's accounts API (athena PR #14) to see what this server sends it."""
    users = {
        "sam@example.com": {"password": "sam-password-1", "must_change": False, "otp": None, "name": "Sam"},
        "new@example.com": {"password": "temp-pass", "must_change": True, "otp": None, "name": "New"},
        "otp@example.com": {"password": "otp-password-1", "must_change": False, "otp": "123456", "name": "Otto"},
        "late@example.com": {"password": "temp-pass-old", "must_change": True, "otp": None, "name": "Late", "expired": True},
    }
    admins: dict = {"list": [{"name": "Alex Morgan", "email": "alex@example.com"}, {"name": "  Priya   Shah "}, "Tom",
                             {"name": ""}, {"email": "x@example.com"}, 42]}
    tokens: dict[str, str] = {}
    seen: list[dict] = []

    def body_for(email: str) -> dict:
        u = users[email]
        return {"signed_in": True, "must_change_password": u["must_change"], "expires_at": "2099-01-01T00:00:00Z",
                "user": {"id": email.split("@")[0], "email": email, "name": u["name"], "role": "engineer",
                         "role_label": "Engineer", "max_level": 3, "reviewer": True, "totp_enabled": bool(u["otp"])}}

    def who(request: web.Request) -> str | None:
        auth = request.headers.get("Authorization", "")
        return tokens.get(auth[7:]) if auth.startswith("Bearer ") else None

    async def handle(request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else None
        seen.append({"method": request.method, "path": request.path, "body": body,
                     "auth": request.headers.get("Authorization", ""), "xff": request.headers.get("X-Forwarded-For"),
                     "origin": request.headers.get("Origin")})
        path = request.path
        if path == "/api/auth/login":
            email = body["email"].lower()
            if email == "locked@example.com":
                return web.json_response({"error": "Too many tries.", "code": "rate_limited"}, status=429)
            u = users.get(email)
            if u is None or body["password"] != u["password"]:
                return web.json_response({"error": "Wrong email or password.", "code": "bad_credentials"}, status=401)
            if u.get("expired"):
                return web.json_response({"error": "temporary password expired", "code": "temp_expired"}, status=403)
            if u["otp"] and not body.get("otp"):
                return web.json_response({"error": "Enter the code.", "code": "otp_required"}, status=401)
            if u["otp"] and body["otp"] != u["otp"]:
                return web.json_response({"error": "That code didn't match. Try the next one.", "code": "bad_otp"}, status=401)
            token = secrets.token_urlsafe(16)
            tokens[token] = email
            return web.json_response({**body_for(email), "token": token})
        if path == "/api/auth/admins":
            if admins["list"] is None:  # an Athena without the route
                return web.json_response({"detail": "Not Found"}, status=404)
            return web.json_response({"admins": admins["list"]})
        email = who(request)
        if email is None:
            return web.json_response({"error": "sign in first", "signed_in": False}, status=401)
        if path == "/api/auth/session":
            return web.json_response(body_for(email))
        if path == "/api/auth/logout":
            tokens.pop(request.headers["Authorization"][7:], None)
            return web.json_response({"signed_in": False})
        if path == "/api/auth/password":
            u = users[email]
            if body["current_password"] != u["password"]:
                return web.json_response({"detail": "your current password is wrong"}, status=422)
            if len(body["new_password"]) < 12:
                return web.json_response({"detail": "use at least 12 characters"}, status=422)
            u["password"], u["must_change"] = body["new_password"], False
            return web.json_response({"ok": True, "must_change_password": False})
        if users[email]["must_change"]:
            return web.json_response({"detail": "change your password first"}, status=403)
        if path == "/api/inbox":
            return web.json_response({"cases": [], "for": email})
        return web.json_response({"detail": "Not Found"}, status=404)

    app = web.Application()
    app.router.add_route("*", "/api/{tail:.+}", handle)
    srv = await aiohttp_server(app)
    srv.seen, srv.users, srv.tokens, srv.admins = seen, users, tokens, admins
    return srv


@pytest.fixture
async def athena_client(settings_for, client_for, fake_athena):
    url = str(fake_athena.make_url("")).rstrip("/")
    return await client_for(settings_for(athena_url=url, auth_mode="athena",
                                         athena_console_url="https://athena.example.com/console"))


def calls(fake_athena, path: str) -> list[dict]:
    return [s for s in fake_athena.seen if s["path"] == path]


async def sign_in(client, email="sam@example.com", password="sam-password-1", **extra):
    return await client.post("/api/login", json={"email": email, "password": password, **extra})


# ----- settings ---------------------------------------------------------------------------


def test_athena_mode_is_configured_and_checked(tmp_path):
    none = tmp_path / "none"
    settings = config.load(none, environ={"AUTH_MODE": "Athena", "ATHENA_URL": "http://athena:8088", "HOST": "0.0.0.0",
                                          "ATHENA_CONSOLE_URL": "https://athena.example.com"})
    # No PASSWORD and no ATHENA_REVIEWER_TOKEN needed: people sign in, and the bridge uses their sessions.
    assert settings.auth_mode == "athena" and settings.protected and settings.athena_console_url == "https://athena.example.com"
    assert config.load(none, environ={}).auth_mode == "password"
    with pytest.raises(config.ConfigError, match="needs ATHENA_URL"):
        config.load(none, environ={"AUTH_MODE": "athena"})
    with pytest.raises(config.ConfigError, match="password or athena"):
        config.load(none, environ={"AUTH_MODE": "sso"})
    with pytest.raises(config.ConfigError, match="AUTH_MODE=password"):
        config.load(none, environ={"AUTH_MODE": "athena", "ATHENA_URL": "http://a:1", "PASSWORD": "p", "EMBED_SECRET": "x" * 32})
    with pytest.raises(config.ConfigError, match="ATHENA_CONSOLE_URL"):
        config.load(none, environ={"AUTH_MODE": "athena", "ATHENA_URL": "http://a:1", "ATHENA_CONSOLE_URL": "athena/console"})
    with pytest.raises(config.ConfigError, match="set PASSWORD"):  # password mode keeps its rule
        config.load(none, environ={"HOST": "0.0.0.0"})


# ----- signing in -------------------------------------------------------------------------


async def test_session_before_and_after_sign_in(athena_client, fake_athena):
    before = await (await athena_client.get("/api/session")).json()
    assert before == {"mode": "athena", "password_required": True, "email_required": True, "signed_in": False,
                      "must_change_password": False, "user": None, "console_url": "https://athena.example.com/console",
                      "one_sign_in": False}
    assert (await athena_client.get("/api/chats")).status == 401
    response = await sign_in(athena_client)
    assert response.status == 200
    body = await response.json()
    assert body["signed_in"] and body["user"]["email"] == "sam@example.com" and "token" not in body
    cookie = response.headers["Set-Cookie"]
    assert f"{server.COOKIE}=" in cookie and "HttpOnly" in cookie and "SameSite=Strict" in cookie and "Max-Age=" in cookie
    assert (await athena_client.get("/api/chats")).status == 200
    after = await (await athena_client.get("/api/session")).json()
    assert after["signed_in"] and after["user"]["name"] == "Sam"
    sent = calls(fake_athena, "/api/auth/login")[-1]
    assert sent["body"] == {"email": "sam@example.com", "password": "sam-password-1"}
    assert sent["xff"] == "127.0.0.1" and sent["origin"] is None  # the browser's address; no Origin server to server


async def test_wrong_password_and_athenas_limit_pass_through(athena_client, fake_athena):
    wrong = await sign_in(athena_client, password="nope")
    assert wrong.status == 401 and await wrong.json() == {"error": "Wrong email or password.", "code": "bad_credentials"}
    assert "Set-Cookie" not in wrong.headers
    locked = await sign_in(athena_client, email="locked@example.com")
    assert locked.status == 429 and (await locked.json())["code"] == "rate_limited"


async def test_two_factor_asks_for_the_code_then_signs_in(athena_client, fake_athena, monkeypatch):
    monkeypatch.setattr(server, "LOGIN_TRIES", 2)
    for _ in range(3):  # waiting for a code isn't a wrong try
        ask = await sign_in(athena_client, email="otp@example.com", password="otp-password-1")
        assert ask.status == 401 and (await ask.json())["code"] == "otp_required"
    bad = await sign_in(athena_client, email="otp@example.com", password="otp-password-1", otp="000000")
    assert bad.status == 401 and (await bad.json())["code"] == "bad_otp"
    ok = await sign_in(athena_client, email="otp@example.com", password="otp-password-1", otp=" 123456 ")
    assert ok.status == 200
    assert calls(fake_athena, "/api/auth/login")[-1]["body"]["otp"] == "123456"


async def test_an_expired_temporary_password_says_ask_an_admin(athena_client, fake_athena, monkeypatch):
    monkeypatch.setattr(server, "LOGIN_TRIES", 2)
    for _ in range(3):  # the right password, too late: not a wrong guess, so it never locks the address
        expired = await sign_in(athena_client, email="late@example.com", password="temp-pass-old")
        assert expired.status == 403 and "Set-Cookie" not in expired.headers
        assert await expired.json() == {"error": "Your temporary password has expired. Ask an Admin for a new one.",
                                        "code": "temp_expired"}
    assert (await sign_in(athena_client)).status == 200


async def test_a_403_without_a_code_is_not_passed_off_as_a_sign_in_answer(athena_client, fake_athena, monkeypatch):
    async def refused(request, method, path, **kw):
        return 403, {"detail": "cross-site request refused"}
    monkeypatch.setattr(athena_auth, "_call", refused)
    response = await sign_in(athena_client)
    assert response.status == 502 and await response.json() == {"error": "Athena answered 403"}


async def test_the_admins_are_listed_before_sign_in_by_name_only(athena_client, fake_athena):
    response = await athena_client.get("/api/account/admins")
    assert response.status == 200 and response.headers["Cache-Control"] == "no-store"
    assert await response.json() == {"admins": ["Alex Morgan", "Priya Shah", "Tom"]}
    asked = calls(fake_athena, "/api/auth/admins")
    assert len(asked) == 1 and asked[0]["auth"] == ""  # no session: it's for people who can't sign in
    fake_athena.admins["list"] = [{"name": "Someone else"}]
    assert (await (await athena_client.get("/api/account/admins")).json())["admins"][0] == "Alex Morgan"  # kept a while
    assert len(calls(fake_athena, "/api/auth/admins")) == 1


async def test_without_athenas_list_the_page_says_an_admin(athena_client, fake_athena, monkeypatch):
    monkeypatch.setattr(athena_auth, "ADMINS_SECONDS", 0)
    fake_athena.admins["list"] = None
    assert await (await athena_client.get("/api/account/admins")).json() == {"admins": []}
    fake_athena.admins["list"] = [{"name": f"Admin {i}"} for i in range(30)] + [{"name": "x" * 200}]
    names = (await (await athena_client.get("/api/account/admins")).json())["admins"]
    assert len(names) == athena_auth.MAX_ADMINS and names[0] == "Admin 0"


async def test_admins_when_athena_is_unreachable(settings_for, client_for):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    client = await client_for(settings_for(athena_url=f"http://127.0.0.1:{port}", auth_mode="athena"))
    response = await client.get("/api/account/admins")
    assert response.status == 200 and await response.json() == {"admins": []}


async def test_this_server_limits_wrong_tries_before_asking_athena(athena_client, fake_athena, monkeypatch):
    monkeypatch.setattr(server, "LOGIN_TRIES", 2)
    for _ in range(2):
        assert (await sign_in(athena_client, password="nope")).status == 401
    asked = len(calls(fake_athena, "/api/auth/login"))
    limited = await sign_in(athena_client)
    assert limited.status == 429 and (await limited.json())["code"] == "rate_limited"
    assert len(calls(fake_athena, "/api/auth/login")) == asked


async def test_sessions_are_checked_with_athena_and_cached(athena_client, fake_athena, monkeypatch):
    await sign_in(athena_client)
    for _ in range(3):
        assert (await athena_client.get("/api/chats")).status == 200
    assert calls(fake_athena, "/api/auth/session") == []  # the sign-in's own answer is cached
    monkeypatch.setattr(athena_auth, "CHECK_SECONDS", 0)
    assert (await athena_client.get("/api/chats")).status == 200
    checked = calls(fake_athena, "/api/auth/session")[-1]
    assert checked["auth"].startswith("Bearer ") and checked["xff"] == "127.0.0.1"
    fake_athena.tokens.clear()  # an Admin disabled the account, or reset its password, in Athena
    assert (await athena_client.get("/api/chats")).status == 401
    assert (await (await athena_client.get("/api/session")).json())["signed_in"] is False


async def test_a_temporary_password_must_change_first(athena_client, fake_athena):
    response = await sign_in(athena_client, email="new@example.com", password="temp-pass")
    assert response.status == 200 and (await response.json())["must_change_password"] is True
    locked = await athena_client.get("/api/chats")
    assert locked.status == 403
    assert await locked.json() == {"error": "change your password first", "code": "password_change_required"}
    assert (await athena_client.get("/api/athena/inbox")).status == 403
    assert (await (await athena_client.get("/api/session")).json())["must_change_password"] is True
    short = await athena_client.post("/api/account/password",
                                     json={"current_password": "temp-pass", "new_password": "short"})
    assert short.status == 422 and (await short.json())["error"] == "use at least 12 characters"
    new = {"current_password": "temp-pass", "new_password": "a-long-new-password"}
    changed = await athena_client.post("/api/account/password", json=new)
    assert changed.status == 200 and await changed.json() == {"ok": True, "must_change_password": False}
    assert (await athena_client.get("/api/chats")).status == 200  # asked Athena again: the cache was dropped
    sent = calls(fake_athena, "/api/auth/password")[-1]
    assert sent["auth"].startswith("Bearer ") and sent["body"] == new


async def test_sign_out_ends_the_athena_session(athena_client, fake_athena):
    await sign_in(athena_client)
    out = await athena_client.post("/api/logout", json={})
    assert out.status == 200 and f"{server.COOKIE}=\"\"" in out.headers["Set-Cookie"]
    assert len(calls(fake_athena, "/api/auth/logout")) == 1 and fake_athena.tokens == {}
    assert (await athena_client.get("/api/chats")).status == 401


async def test_one_sign_in_for_athenas_console_on_the_same_host(settings_for, client_for, fake_athena):
    url = str(fake_athena.make_url("")).rstrip("/")
    client = await client_for(settings_for(athena_url=url, auth_mode="athena", athena_console_cookie="athena_session"))
    response = await sign_in(client)
    token = next(iter(fake_athena.tokens))
    cookies = response.headers.getall("Set-Cookie")
    console = next(c for c in cookies if c.startswith("athena_session="))
    assert f"athena_session={token};" in console and "HttpOnly" in console and "SameSite=Strict" in console and "Path=/" in console
    out = await client.post("/api/logout", json={})
    assert any(c.startswith('athena_session="";') for c in out.headers.getall("Set-Cookie"))
    assert (await (await client.get("/api/session")).json())["one_sign_in"] is True  # the sign-in page says so
    plain = await (await client_for(settings_for(athena_url=url, auth_mode="athena"))).post(
        "/api/login", json={"email": "sam@example.com", "password": "sam-password-1"})
    assert not any(c.startswith("athena_session=") for c in plain.headers.getall("Set-Cookie"))  # off unless asked


async def test_signed_in_at_the_console_opens_the_chat_too(settings_for, client_for, fake_athena):
    """The console shows the chat app in a frame on the same host: its own session cookie is enough."""
    url = str(fake_athena.make_url("")).rstrip("/")
    client = await client_for(settings_for(athena_url=url, auth_mode="athena", athena_console_cookie="athena_session"))
    await sign_in(client)
    token = next(iter(fake_athena.tokens))
    client.session.cookie_jar.clear()
    assert (await client.get("/api/chats")).status == 401
    client.session.cookie_jar.update_cookies({"athena_session": token})
    assert (await client.get("/api/chats")).status == 200
    plain = await client_for(settings_for(athena_url=url, auth_mode="athena"))
    plain.session.cookie_jar.update_cookies({"athena_session": token})
    assert (await plain.get("/api/chats")).status == 401  # only with ATHENA_CONSOLE_COOKIE


def test_the_console_cookie_needs_athena_mode(tmp_path):
    none = tmp_path / "none"
    with pytest.raises(config.ConfigError, match="needs AUTH_MODE=athena"):
        config.load(none, environ={"ATHENA_CONSOLE_COOKIE": "athena_session", "PASSWORD": "p"})
    with pytest.raises(config.ConfigError, match="cookie name"):
        config.load(none, environ={"AUTH_MODE": "athena", "ATHENA_URL": "http://a:1", "ATHENA_CONSOLE_COOKIE": "a b;"})
    ok = config.load(none, environ={"AUTH_MODE": "athena", "ATHENA_URL": "http://a:1", "ATHENA_CONSOLE_COOKIE": "athena_session"})
    assert ok.athena_console_cookie == "athena_session"


async def test_the_dashboard_bridge_acts_as_the_person(athena_client, fake_athena):
    await sign_in(athena_client)
    token = next(iter(fake_athena.tokens))
    response = await athena_client.get("/api/athena/inbox")
    assert response.status == 200 and (await response.json())["for"] == "sam@example.com"
    assert calls(fake_athena, "/api/inbox")[-1]["auth"] == f"Bearer {token}"
    fake_athena.tokens.clear()  # Athena ended the session after this server last checked it
    ended = await athena_client.get("/api/athena/inbox")
    assert ended.status == 401  # the browser's own session: sign in again, not a 502


async def test_a_message_to_athena_says_who_sent_it(settings_for, client_for, fake_athena, monkeypatch, tmp_path):
    """Athena's own agent (`athena acp`) hears who wrote each message, so she acts with that person's access and asks
    them, not her operator, to confirm a change. Any other agent hears nothing about the person."""
    from .conftest import events

    monkeypatch.setenv("FAKE_MODE", "echo")
    log = tmp_path / "methods.log"
    monkeypatch.setenv("FAKE_LOG", str(log))
    url = str(fake_athena.make_url("")).rstrip("/")
    base = settings_for(athena_url=url, auth_mode="athena")
    agents = (*base.agents, config.Agent("athena", "Athena", base.agents[0].command, base.agents[0].cwd))
    client = await client_for(base.__class__(**{**base.__dict__, "agents": agents}))
    await sign_in(client)
    for target in ("agent:athena", "agent:fake"):
        chat = await (await client.post("/api/chats", json={"target": target})).json()
        await events(await client.post(f"/api/chats/{chat['id']}/messages", json={"text": "hi"}))
    metas = [line for line in log.read_text().split() if line.startswith("meta:")]
    assert metas == ['meta:{"athena":{"person":"sam"}}']


async def test_a_message_to_athena_for_nobody_is_never_sent(settings_for, client_for, fake_athena, monkeypatch, tmp_path):
    """With per-person sign-in, a message Athena can't put a name to (the session lookup came back with no person)
    is refused with a 401 before anything is kept or sent: unnamed, Athena would act for her operator."""
    from agentwebui import athena

    from .conftest import events

    monkeypatch.setenv("FAKE_MODE", "echo")
    log = tmp_path / "methods.log"
    monkeypatch.setenv("FAKE_LOG", str(log))
    url = str(fake_athena.make_url("")).rstrip("/")
    base = settings_for(athena_url=url, auth_mode="athena")
    agents = (*base.agents, config.Agent("athena", "Athena", base.agents[0].command, base.agents[0].cwd))
    client = await client_for(base.__class__(**{**base.__dict__, "agents": agents}))
    await sign_in(client)
    chat = await (await client.post("/api/chats", json={"target": "agent:athena"})).json()
    await events(await client.post(f"/api/chats/{chat['id']}/messages", json={"text": "hi"}))
    store = client.server.app[server.STORE]
    kept = len(store.messages(chat["id"]))

    async def nobody(request, agent_id):
        return None

    monkeypatch.setattr(athena, "person_meta", nobody)
    for path, body in ((f"/api/chats/{chat['id']}/messages", {"text": "and now?"}), (f"/api/chats/{chat['id']}/retry", {})):
        r = await client.post(path, json=body)
        assert r.status == 401 and (await r.json()) == {"error": "sign in first"}, path
    assert len(store.messages(chat["id"])) == kept
    assert log.read_text().split().count("session/prompt") == 1


async def test_a_message_to_athena_names_the_product_its_project_stands_for(settings_for, client_for, fake_athena, monkeypatch,
                                                                           tmp_path):
    """Knowledge is per product: a chat in a project linked to an Athena product (config.athena_product) tells Athena
    which product, so she searches that product's knowledge only. Other agents hear nothing."""
    from .conftest import events

    monkeypatch.setenv("FAKE_MODE", "echo")
    log = tmp_path / "methods.log"
    monkeypatch.setenv("FAKE_LOG", str(log))
    url = str(fake_athena.make_url("")).rstrip("/")
    base = settings_for(athena_url=url, auth_mode="athena")
    agents = (*base.agents, config.Agent("athena", "Athena", base.agents[0].command, base.agents[0].cwd))
    client = await client_for(base.__class__(**{**base.__dict__, "agents": agents}))
    await sign_in(client)
    # Made by someone who manages products: Sam, an Engineer, may not (round 11).
    project = client.server.app[server.STORE].save_project(None, name="Klasio", config={"athena_product": "prd_k"})
    for target in ("agent:athena", "agent:fake"):
        chat = await (await client.post("/api/chats", json={"target": target, "project_id": project["id"]})).json()
        await events(await client.post(f"/api/chats/{chat['id']}/messages", json={"text": "hi"}))
    metas = [line for line in log.read_text().split() if line.startswith("meta:")]
    assert metas == ['meta:{"athena":{"person":"sam","product":"prd_k"}}']


async def test_athenas_sessions_open_as_the_persons_chat(settings_for, client_for, fake_athena, monkeypatch, tmp_path):
    """Round 8: a session with Athena opens naming the person (ACP `_meta` on session/new), so her model menu lists
    only their own Claude Code and Codex, for a chat and for the options a new chat shows. Other agents hear nothing."""
    from .conftest import events

    monkeypatch.setenv("FAKE_MODE", "echo")
    log = tmp_path / "methods.log"
    monkeypatch.setenv("FAKE_LOG", str(log))
    url = str(fake_athena.make_url("")).rstrip("/")
    base = settings_for(athena_url=url, auth_mode="athena")
    agents = (*base.agents, config.Agent("athena", "Athena", base.agents[0].command, base.agents[0].cwd))
    client = await client_for(base.__class__(**{**base.__dict__, "agents": agents}))
    await sign_in(client)
    for target in ("agent:athena", "agent:fake"):
        chat = await (await client.post("/api/chats", json={"target": target})).json()
        await events(await client.post(f"/api/chats/{chat['id']}/messages", json={"text": "hi"}))
    for agent in ("athena", "fake"):
        assert (await client.get(f"/api/agents/{agent}/options?refresh=1")).status == 200
    lines = log.read_text().split()
    assert lines.count("session/new") == 4
    assert [line for line in lines if line.startswith("newmeta:")] == ['newmeta:{"athena":{"person":"sam"}}'] * 2


async def test_a_public_host_is_protected_by_athena_sign_in(settings_for, client_for, fake_athena):
    url = str(fake_athena.make_url("")).rstrip("/")
    client = await client_for(settings_for(athena_url=url, auth_mode="athena"))
    assert (await client.get("/api/chats", headers={"Host": "chat.example.com"})).status == 401  # not 403 "localhost only"


async def test_athena_unreachable_is_a_502(settings_for, client_for):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    client = await client_for(settings_for(athena_url=f"http://127.0.0.1:{port}", auth_mode="athena"))
    response = await sign_in(client)
    assert response.status == 502 and (await response.json())["code"] == "athena_unreachable"
    assert (await client.get("/api/chats")).status == 401  # no cookie: nothing to check


# ----- password mode is unchanged ---------------------------------------------------------


async def test_password_mode_has_no_admins_list(settings_for, client_for):
    client = await client_for(settings_for(password="secret"))
    assert (await client.get("/api/account/admins")).status == 401  # behind the PASSWORD like everything else
    assert (await client.post("/api/login", json={"password": "secret"})).status == 200
    assert (await client.get("/api/account/admins")).status == 404


async def test_password_mode_has_no_account_password_route(settings_for, client_for):
    client = await client_for(settings_for(password="secret"))
    assert (await client.post("/api/login", json={"password": "secret"})).status == 200
    response = await client.post("/api/account/password", json={"current_password": "secret", "new_password": "x" * 12})
    assert response.status == 404
    assert "mode" not in await (await client.get("/api/session")).json()


async def test_athenas_model_menu_is_each_persons_own_and_an_old_shared_one_is_never_shown(settings_for, client_for,
                                                                                         fake_athena, monkeypatch, tmp_path):
    """Round 9 (production): the chat app kept one saved model menu per agent, shared by everyone, and Athena's still
    listed the team's OpenRouter models and "(your account)" labels from before round 8. With per-person sign-in,
    Athena's menu is never saved for everyone: an old one is dropped at start, and each person's is asked of Athena
    with their name (their own Claude Code and Codex) and saved for them alone, for a minute. Other agents as before."""
    from agentwebui.store import Store

    monkeypatch.setenv("FAKE_MODE", "echo")
    log = tmp_path / "methods.log"
    monkeypatch.setenv("FAKE_LOG", str(log))
    url = str(fake_athena.make_url("")).rstrip("/")
    base = settings_for(athena_url=url, auth_mode="athena")
    agents = (*base.agents, config.Agent("athena", "Athena", base.agents[0].command, base.agents[0].cwd))
    stale = [{"id": "model", "name": "Model", "category": "model", "type": "select", "currentValue": "sonnet",
              "options": [{"value": "sonnet", "name": "Claude Sonnet 5.5 (OpenRouter)"},
                          {"value": "personal:claude-code", "name": "Claude Code (your account)"}]}]
    old = Store(base.data_dir / "chats.db")
    old.set_agent_options("athena", stale)
    old.set_agent_options("fake", stale)
    client = await client_for(base.__class__(**{**base.__dict__, "agents": agents}))
    store = client.server.app[server.STORE]
    assert store.agent_options("athena") is None, "the shared menu saved before is gone"
    assert store.agent_options("fake") == stale, "other agents keep theirs"
    await sign_in(client)
    shown = {a["id"]: a["options"] for a in (await (await client.get("/api/config")).json())["agents"]}
    assert shown["athena"] is None and shown["fake"] == stale
    menu = (await (await client.get("/api/agents/athena/options")).json())["options"]
    assert "OpenRouter" not in str(menu) and "(your account)" not in str(menu)
    assert [line for line in log.read_text().split() if line.startswith("newmeta:")] == ['newmeta:{"athena":{"person":"sam"}}']
    assert store.agent_options("athena@sam") == menu and store.agent_options("athena") is None
    # a chat's own session reporting its menu doesn't make it everyone's
    from .conftest import events
    chat = await (await client.post("/api/chats", json={"target": "agent:athena"})).json()
    await events(await client.post(f"/api/chats/{chat['id']}/messages", json={"text": "hi"}))
    assert store.agent_options("athena") is None
    # within a minute the person's saved menu answers; after it, Athena is asked again
    assert (await (await client.get("/api/agents/athena/options")).json())["options"] == menu
    asked = log.read_text().split().count("session/new")
    store.db.execute("UPDATE agent_options SET updated_at = updated_at - 120 WHERE agent_id = 'athena@sam'")
    await client.get("/api/agents/athena/options")
    assert log.read_text().split().count("session/new") == asked + 1
