"""Multi-user accounts (PRD R15): sign-in, lockout, forced password change, Admin reset, domains, 2FA, yaml migration."""

from __future__ import annotations

import asyncio
import base64

import pytest
from argon2 import PasswordHasher
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena import totp
from athena.accounts import AccountError, Accounts
from athena.db_accounts import LoginEvent, User
from athena.dispatch import DispatchError
from athena.runtime import Athena
from athena.secretbox import SecretBox
from athena.web.app import create_app
from athena.web.auth import COOKIE, WebAuth, _safe_next

from conftest import FakeClient, make_config, message_event

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
GOOD = "correct horse battery staple"


def _athena(tmp_path, monkeypatch, **overrides) -> Athena:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    cfg = make_config(tmp_path, features={"accounts": True}, **overrides)
    athena = Athena(cfg, client=FakeClient([]))
    athena.accounts.hasher = FAST  # type: ignore[union-attr]
    return athena


@pytest.fixture
def athena(tmp_path, monkeypatch) -> Athena:
    return _athena(tmp_path, monkeypatch)


@pytest.fixture
def client(athena):
    with TestClient(create_app(athena, run_loop=False)) as c:
        yield c


def _admin(athena: Athena) -> tuple[str, str]:
    """An Admin who has set their own password. Returns (email, password)."""
    user, temp = athena.accounts.create(email="ada@example.com", role="admin", name="Ada", by="test")
    athena.accounts.change_password(user.id, temp, GOOD)
    return "ada@example.com", GOOD


def _login(client: TestClient, email: str, password: str, **extra) -> dict:
    r = client.post("/api/auth/login", json={"email": email, "password": password, **extra})
    assert r.status_code == 200, r.text
    return r.json()


def _basic(user: str, token: str) -> dict[str, str]:
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{token}".encode()).decode()}


# ----- the yaml reviewers keep working ----------------------------------------------------


def test_reviewers_from_athena_yaml_become_accounts_once(athena):
    users = {u.id: u for u in athena.accounts.list()}
    assert set(users) == {"lead", "agent", "junior", "cto", "sec"}
    assert users["lead"].role == "lead" and users["lead"].max_level == 4 and users["lead"].telegram_id == "111"
    assert users["cto"].role == "admin" and users["agent"].role == "engineer"
    assert all(u.source == "athena.yaml" and u.password_hash is None for u in users.values())
    # While they stay listed in athena.yaml, their role and level are changed there (round 6): an Admin's edit is
    # refused with where to change it, and the next start applies what athena.yaml says. The rest is the database's.
    with pytest.raises(AccountError, match="come from athena.yaml"):
        athena.accounts.update("agent", by="cto", max_level=2)
    athena.accounts.update("agent", by="cto", name="Agent Smith", max_level=3)  # the same level is no change
    athena.config.reviewer("agent").max_level = 2
    assert athena.accounts.seed_from_reviewers(athena.config.reviewers) == []
    assert athena.identity.get("agent").max_level == 2 and athena.identity.get("agent").name == "Agent Smith"


def test_yaml_tokens_still_sign_in_and_approve(athena, client):
    case_id = asyncio.run(athena.ingest(message_event())).case_id
    d = athena.dispatcher.create_draft(kind="reply", body="Fixed.", case_id=case_id)
    assert client.get("/api/inbox", headers=_basic("lead", "lead-token")).status_code == 200
    assert client.get("/api/inbox", headers=_basic("lead", "wrong")).status_code == 401
    r = client.post(f"/api/drafts/{d.id}/approve", json={"revision": 1, "content_hash": d.content_hash}, headers=_basic("agent", "agent-token"))
    assert r.status_code == 200 and r.json()["status"] == "sent"


def test_a_disabled_account_can_neither_sign_in_nor_approve(athena, client):
    case_id = asyncio.run(athena.ingest(message_event())).case_id
    d = athena.dispatcher.create_draft(kind="reply", body="Fixed.", case_id=case_id)
    athena.accounts.update("agent", by="cto", disabled=True)
    assert client.get("/api/inbox", headers=_basic("agent", "agent-token")).status_code == 401
    with pytest.raises(DispatchError):
        asyncio.run(athena.dispatcher.approve(d.id, "agent", revision=1, content_hash=d.content_hash))
    with pytest.raises(AccountError, match="your own account"):
        athena.accounts.update("cto", by="cto", disabled=True)


def test_roles_that_are_not_reviewers_never_approve(athena):
    case_id = asyncio.run(athena.ingest(message_event())).case_id
    d = athena.dispatcher.create_draft(kind="reply", body="Fixed.", case_id=case_id, required_level=1)
    for role in ("viewer", "operator"):  # an old "operator" is a Viewer (round 8)
        user, _ = athena.accounts.create(email=f"{role}@example.com", role=role, by="cto")
        assert athena.identity.get(user.id).max_level == 0 and athena.identity.get(user.id).role == "viewer"
        assert not athena.policy.can_approve(athena.identity.get(user.id), 1)
    user, _ = athena.accounts.create(email="eng@example.com", role="engineer", by="cto")  # Engineers approve up to L3
    assert athena.identity.get(user.id).max_level == 3 and athena.policy.can_approve(athena.identity.get(user.id), 1)
    with pytest.raises(AccountError, match="up to L4"):
        athena.accounts.create(email="lee@example.com", role="lead", max_level=5, by="cto")
    with pytest.raises(AccountError, match="up to L3"):
        athena.accounts.create(email="eng2@example.com", role="engineer", max_level=4, by="cto")
    with pytest.raises(AccountError, match="can't approve"):
        athena.accounts.create(email="view@example.com", role="viewer", max_level=2, by="cto")
    assert d.required_level == 1


# ----- sign-in ----------------------------------------------------------------------------


def test_login_sets_a_strict_cookie_and_returns_a_bearer_token(athena, client):
    email, password = _admin(athena)
    r = client.post("/api/auth/login", json={"email": "ADA@example.com ", "password": password})
    assert r.status_code == 200
    body = r.json()
    assert body["user"]["role"] == "admin" and body["must_change_password"] is False and body["token"]
    cookie = r.headers["set-cookie"].lower()
    assert f"{COOKIE}=" in cookie and "httponly" in cookie and "samesite=strict" in cookie and "secure" not in cookie
    assert client.get("/api/inbox").status_code == 200  # the cookie
    client.cookies.clear()
    assert client.get("/api/inbox").status_code == 401
    assert client.get("/api/inbox", headers={"Authorization": f"Bearer {body['token']}"}).status_code == 200
    assert client.get("/api/auth/session", headers={"Authorization": f"Bearer {body['token']}"}).json()["user"]["email"] == email
    client.post("/api/auth/logout", headers={"Authorization": f"Bearer {body['token']}"})
    assert client.get("/api/inbox", headers={"Authorization": f"Bearer {body['token']}"}).status_code == 401


def test_cookie_is_secure_over_https(tmp_path, monkeypatch):
    athena = _athena(tmp_path, monkeypatch)
    athena.config.web.public_url = "https://athena.example.com"
    _admin(athena)
    with TestClient(create_app(athena, run_loop=False)) as c:
        r = c.post("/api/auth/login", json={"email": "ada@example.com", "password": GOOD})
        assert "secure" in r.headers["set-cookie"].lower()


def test_wrong_email_and_wrong_password_look_the_same(athena, client):
    _admin(athena)
    a = client.post("/api/auth/login", json={"email": "nobody@example.com", "password": GOOD})
    b = client.post("/api/auth/login", json={"email": "ada@example.com", "password": "nope"})
    assert a.status_code == b.status_code == 401 and a.json() == b.json()


def test_lockout_per_address_and_per_account(athena, client):
    _admin(athena)
    for _ in range(8):
        assert client.post("/api/auth/login", json={"email": "ada@example.com", "password": "nope"}).status_code == 401
    r = client.post("/api/auth/login", json={"email": "ada@example.com", "password": GOOD})
    assert r.status_code == 429 and r.json()["code"] == "rate_limited"
    # The account stays locked from another address too, and the address stays locked for other accounts.
    assert athena.accounts.login("ada@example.com", GOOD, ip="203.0.113.9").reason == "rate_limited"
    assert athena.accounts.login("other@example.com", "x", ip="testclient").reason == "rate_limited"
    with athena.db.session() as s:
        reasons = [e.reason for e in s.scalars(select(LoginEvent).order_by(LoginEvent.id))]
    assert reasons.count("bad_credentials") == 8 and "rate_limited" in reasons


def test_first_login_forces_a_password_change(athena, client):
    _admin(athena)
    user, temp = athena.accounts.create(email="sam@example.com", role="engineer", by="ada")
    body = _login(client, "sam@example.com", temp)
    assert body["must_change_password"] is True
    assert client.get("/api/inbox").status_code == 403
    assert client.get("/", follow_redirects=False).headers["location"] == "/account/password"
    assert client.get("/account/password").status_code == 200
    r = client.post("/api/auth/password", json={"current_password": temp, "new_password": "short"})
    assert r.status_code == 422 and "12 characters" in r.json()["detail"]
    r = client.post("/api/auth/password", json={"current_password": temp, "new_password": GOOD})
    assert r.status_code == 200
    assert client.get("/api/inbox").status_code == 200  # this session survives the change
    assert athena.accounts.login("sam@example.com", temp).reason == "bad_credentials"


def test_admin_reset_signs_out_and_forces_a_change_again(athena, client):
    _admin(athena)
    user, temp = athena.accounts.create(email="sam@example.com", role="engineer", by="ada")
    athena.accounts.change_password(user.id, temp, GOOD)
    token = athena.accounts.login("sam@example.com", GOOD).token
    _login(client, "ada@example.com", GOOD)
    r = client.post(f"/api/users/{user.id}/reset-password")
    new_temp = r.json()["temporary_password"]
    assert r.status_code == 200 and new_temp != temp
    assert athena.accounts.session(token) is None
    assert athena.accounts.login("sam@example.com", GOOD).reason == "bad_credentials"
    result = athena.accounts.login("sam@example.com", new_temp)
    assert result.ok and result.user.must_change_password


def test_only_admins_and_leads_manage_accounts(athena, client):
    _admin(athena)
    user, temp = athena.accounts.create(email="sam@example.com", role="engineer", by="ada")
    athena.accounts.change_password(user.id, temp, GOOD)
    _login(client, "sam@example.com", GOOD)
    assert client.post("/api/users", json={"email": "x@example.com", "role": "viewer"}).status_code == 403
    assert client.get("/api/users").status_code == 403
    assert client.get("/settings/users").status_code == 403
    assert client.put("/api/access", json={"allowed_email_domains": []}).status_code == 403
    client.cookies.clear()
    assert client.post("/api/users", json={"email": "x@example.com", "role": "viewer"}, headers=_basic("junior", "junior-token")).status_code == 403
    # a Lead (round 8): manages accounts, never an Admin's
    lead = client.get("/api/users", headers=_basic("lead", "lead-token"))
    assert lead.status_code == 200
    r = client.post("/api/users", json={"email": "y@example.com", "role": "admin"}, headers=_basic("lead", "lead-token"))
    assert r.status_code == 403 and "make anyone an Admin" in r.json()["detail"]
    assert client.patch("/api/users/ada", json={"name": "Not Ada"}, headers=_basic("lead", "lead-token")).status_code == 403
    _login(client, "ada@example.com", GOOD)
    r = client.post("/api/users", json={"email": "x@example.com", "role": "viewer", "name": "X"})
    assert r.status_code == 201 and r.json()["temporary_password"] and r.json()["must_change_password"]
    assert "password_hash" not in r.json() and "totp_secret" not in r.json()


def test_allowed_email_domains(athena, client):
    _admin(athena)
    _login(client, "ada@example.com", GOOD)
    r = client.put("/api/access", json={"allowed_email_domains": ["@Example.com", "corp.example.org"]})
    assert r.status_code == 200 and r.json()["allowed_email_domains"] == ["example.com", "corp.example.org"]
    r = client.post("/api/users", json={"email": "eve@gmail.com", "role": "viewer"})
    assert r.status_code == 422 and "allowed email domain" in r.json()["detail"]
    assert client.post("/api/users", json={"email": "bob@corp.example.org", "role": "viewer"}).status_code == 201
    assert client.put("/api/access", json={"allowed_email_domains": ["not a domain"]}).status_code == 422
    assert client.put("/api/access", json={"session_hours": 0}).status_code == 422


def test_the_last_admin_stays(athena):
    _admin(athena)
    athena.accounts.update("cto", by="ada", disabled=True)  # the L5 reviewers from athena.yaml are Admins too
    athena.accounts.update("sec", by="ada", disabled=True)
    with pytest.raises(AccountError, match="last Admin"):
        athena.accounts.update("ada", by="sec", role="lead")
    with pytest.raises(AccountError, match="last Admin"):
        athena.accounts.update("ada", by="sec", disabled=True)
    assert [a.id for a in athena.accounts.admins()] == ["ada"]


def test_session_length_applies_to_open_sessions(athena):
    _admin(athena)
    token = athena.accounts.login("ada@example.com", GOOD).token
    assert athena.accounts.session(token) is not None
    with athena.db.session() as s:
        for row in s.scalars(select(type(athena.accounts.session(token)[1]))):
            row.created_at = row.created_at.replace(year=row.created_at.year - 1)
            row.last_seen_at = row.created_at
    assert athena.accounts.session(token) is None


# ----- the console ------------------------------------------------------------------------


def test_console_shows_a_login_page_and_signs_in_with_a_form(athena, client):
    _admin(athena)
    r = client.get("/approvals")
    assert r.status_code == 401 and 'action="/login"' in r.text and 'name="next" value="/approvals"' in r.text
    assert "www-authenticate" not in r.headers  # no browser password prompt over the form
    r = client.post("/login", data={"email": "ada@example.com", "password": "nope", "next": "/approvals"})
    assert r.status_code == 401 and "Wrong email or password" in r.text
    r = client.post("/login", data={"email": "ada@example.com", "password": GOOD, "next": "/approvals"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/approvals"
    page = client.get("/approvals")
    assert page.status_code == 200 and 'href="/settings/users"' in page.text and "Sign out" in page.text
    assert client.post("/logout", follow_redirects=False).headers["location"] == "/login"
    assert client.get("/approvals").status_code == 401


def test_admin_creates_a_user_in_settings(athena, client):
    _admin(athena)
    _login(client, "ada@example.com", GOOD)
    page = client.get("/settings/users/new")
    token = page.text.split('name="token" value="')[1].split('"')[0]
    r = client.post("/settings/users", data={"token": token, "email": "kim@example.com", "name": "Kim", "role": "lead",
                                             "max_level": "3", "slack_user_id": "U123"})
    assert r.status_code == 200 and "shown only now" in r.text
    temp = r.text.split('<code class="secret">')[1].split("<")[0]
    assert athena.accounts.login("kim@example.com", temp).ok
    assert athena.identity.find_by_chat("slack", "U123").id == "kim"
    assert athena.identity.get("kim").max_level == 3
    r = client.post("/settings/users", data={"token": "forged", "email": "z@example.com", "role": "viewer"})
    assert r.status_code == 403


def test_cross_site_posts_are_refused(athena, client):
    _admin(athena)
    _login(client, "ada@example.com", GOOD)
    r = client.post("/api/users", json={"email": "x@example.com", "role": "viewer"}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = client.post("/login", data={"email": "ada@example.com", "password": GOOD}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403


def test_next_never_leaves_the_site():
    assert _safe_next("/cases/case_1?x=1") == "/cases/case_1?x=1"
    for bad in ("https://evil.example", "//evil.example", "/\\evil.example", "evil", ""):
        assert _safe_next(bad) == "/"


def test_trusted_proxy_reports_the_client_address(tmp_path, monkeypatch):
    athena = _athena(tmp_path, monkeypatch)
    athena.config.web.trusted_proxies = ["172.16.0.0/12", "127.0.0.1"]
    auth = WebAuth(athena, None)  # type: ignore[arg-type]

    def request(peer: str, xff: str = "", proto: str = "") -> Request:
        headers = [(b"x-forwarded-for", xff.encode()), (b"x-forwarded-proto", proto.encode())]
        return Request({"type": "http", "method": "GET", "path": "/", "headers": headers, "client": (peer, 5000),
                        "scheme": "http", "server": ("athena", 8088), "query_string": b""})

    # Agent WebUI (on the Docker network) reports the browser; spoofed hops before it are ignored.
    assert auth.client_ip(request("172.18.0.4", "10.9.9.9, 198.51.100.7")) == "198.51.100.7"
    assert auth.client_ip(request("172.18.0.4", "198.51.100.7, 127.0.0.1")) == "198.51.100.7"
    assert auth.client_ip(request("203.0.113.5", "198.51.100.7")) == "203.0.113.5"  # not a trusted proxy
    assert auth.secure(request("172.18.0.4", proto="https")) and not auth.secure(request("203.0.113.5", proto="https"))


def test_untrusted_peers_cannot_pick_their_address(athena, client):
    _admin(athena)
    client.post("/api/auth/login", json={"email": "ada@example.com", "password": GOOD}, headers={"X-Forwarded-For": "198.51.100.7"})
    assert athena.accounts.login_events(limit=1)[0]["ip"] == "testclient"


# ----- two-factor -------------------------------------------------------------------------


def test_totp_setup_login_and_no_replay(athena, client):
    _admin(athena)
    _login(client, "ada@example.com", GOOD)
    secret = client.post("/api/auth/totp/setup", json={}).json()["secret"]
    with athena.db.session() as s:
        stored = s.get(User, "ada").totp_secret
    assert stored.startswith("f1:") and secret not in stored  # encrypted at rest
    assert client.post("/api/auth/totp/enable", json={"code": "000000" if totp.code_at(secret, totp.counter()) != "000000" else "111111"}).status_code == 422
    assert client.post("/api/auth/totp/enable", json={"code": totp.code_at(secret, totp.counter())}).status_code == 200
    client.cookies.clear()
    r = client.post("/api/auth/login", json={"email": "ada@example.com", "password": GOOD})
    assert r.status_code == 401 and r.json()["code"] == "otp_required"
    code = totp.code_at(secret, totp.counter() + 1)
    assert client.post("/api/auth/login", json={"email": "ada@example.com", "password": GOOD, "otp": code}).status_code == 200
    r = client.post("/api/auth/login", json={"email": "ada@example.com", "password": GOOD, "otp": code})
    assert r.status_code == 401 and r.json()["code"] == "bad_otp"  # a used code can't be replayed
    athena.accounts.disable_totp("ada", by="cto")  # an Admin helps someone who lost their phone
    assert athena.accounts.login("ada@example.com", GOOD).ok


def test_totp_codes():
    secret = "JBSWY3DPEHPK3PXP"
    assert totp.code_at(secret, 1) == totp.code_at(secret, 1) and len(totp.code_at(secret, 1)) == 6
    # RFC 6238 test vector (SHA-1, T=59s): 94287082, last six digits.
    rfc = base64.b32encode(b"12345678901234567890").decode()
    assert totp.code_at(rfc, 59 // 30) == "287082"
    assert totp.verify(rfc, "287082", at=59) == 1 and totp.verify(rfc, "287082", at=59, after=1) is None
    assert totp.provisioning_uri(secret, "ada@example.com").startswith("otpauth://totp/Athena%3Aada%40example.com?secret=")


# ----- off by default ---------------------------------------------------------------------


def test_without_the_flag_nothing_changes(tmp_path):
    athena = Athena(make_config(tmp_path), client=FakeClient([]))
    assert athena.accounts is None and type(athena.identity).__name__ == "ConfigIdentityProvider"
    with TestClient(create_app(athena, run_loop=False)) as c:
        assert c.post("/api/auth/login", json={"email": "a@b.c", "password": "x"}).status_code in (404, 405)
        assert c.get("/login").status_code in (401, 404)
        r = c.get("/")
        assert r.status_code == 401 and r.headers["www-authenticate"].startswith("Basic")
        assert c.get("/", headers=_basic("lead", "lead-token")).status_code == 200


def test_accounts_service_rejects_bad_input(athena):
    with pytest.raises(AccountError, match="valid email"):
        athena.accounts.create(email="not-an-email", role="viewer", by="cto")
    with pytest.raises(AccountError, match="role must be"):
        athena.accounts.create(email="a@example.com", role="owner", by="cto")
    athena.accounts.create(email="a@example.com", role="viewer", by="cto")
    with pytest.raises(AccountError, match="already exists"):
        athena.accounts.create(email="A@example.com", role="viewer", by="cto")
    with pytest.raises(AccountError, match="already belongs to lead"):
        athena.accounts.create(email="b@example.com", role="viewer", telegram_id="111", by="cto")
    assert athena.accounts.create(email="lead@example.com", role="viewer", by="cto")[0].id == "lead-2"  # ids never collide


def test_accounts_need_no_web_server(tmp_path):
    db_athena = Athena(make_config(tmp_path, features={"accounts": True}), client=FakeClient([]))
    accounts = Accounts(db_athena.db, "test", SecretBox(["x" * 32], source="test"), hasher=FAST)
    user, temp = accounts.create(email="cli@example.com", role="admin", by="cli")
    assert accounts.login("cli@example.com", temp).ok


def test_every_settings_and_account_page_renders(athena, client):
    _admin(athena)
    _login(client, "ada@example.com", GOOD)
    athena.accounts.login("ada@example.com", "nope", ip="198.51.100.7")
    for path in ("/account", "/account/password", "/settings/users", "/settings/users/new", "/settings/users/lead",
                 "/settings/access", "/settings/sign-ins"):
        r = client.get(path)
        assert r.status_code == 200, path
        assert "Traceback" not in r.text
    assert client.get("/settings/users/nobody").status_code == 404
    token = client.get("/settings/access").text.split('name="token" value="')[1].split('"')[0]
    r = client.post("/settings/access", data={"token": token, "allowed_email_domains": "example.com, example.org",
                                              "password_min_length": "14", "session_hours": "12", "totp_allowed": "on"})
    assert r.status_code == 200
    s = athena.accounts.settings()
    assert s.allowed_email_domains == ["example.com", "example.org"] and s.password_min_length == 14 and s.session_hours == 12
    page = client.get("/settings/sign-ins").text
    assert "198.51.100.7" in page and "bad credentials" in page


def test_nav_is_hidden_until_the_temporary_password_is_changed(athena, client):
    _admin(athena)
    _, temp = athena.accounts.create(email="sam@example.com", role="engineer", by="ada")
    _login(client, "sam@example.com", temp)
    assert "<nav hidden>" in client.get("/account/password").text
    client.post("/api/auth/password", json={"current_password": temp, "new_password": GOOD})
    assert "<nav hidden>" not in client.get("/account").text


def test_people_directory_names_active_people_for_anyone_signed_in(athena, client):
    """Private chats (round 10): any signed-in person may see whom a chat can be shared with: id, name and email of
    each active account, nothing more. Signed out, nothing."""
    _admin(athena)
    user, temp = athena.accounts.create(email="sam@example.com", role="engineer", by="ada", name="Sam")
    athena.accounts.change_password(user.id, temp, GOOD)
    gone, _ = athena.accounts.create(email="gone@example.com", role="viewer", by="ada")
    athena.accounts.update(gone.id, by="ada", disabled=True)
    assert client.get("/api/people/directory").status_code == 401
    _login(client, "sam@example.com", GOOD)
    r = client.get("/api/people/directory")
    assert r.status_code == 200 and r.json()["me"] == user.id
    people = {p["id"]: p for p in r.json()["people"]}
    assert set(people) >= {"ada", user.id} and gone.id not in people
    assert people[user.id] == {"id": user.id, "name": "Sam", "email": "sam@example.com"}


@pytest.mark.parametrize("how", ["reset", "disable", "sign_out_everywhere"])
def test_ending_someones_sessions_also_ends_their_connected_claude_apps(athena, how):
    from mcp.shared.auth import OAuthClientInformationFull

    from athena.db import AuditEvent
    from athena.remote_mcp import AthenaOAuthProvider

    _admin(athena)
    user, temp = athena.accounts.create(email="sam@example.com", role="engineer", by="ada")
    athena.accounts.change_password(user.id, temp, GOOD)
    provider = AthenaOAuthProvider(athena, "http://127.0.0.1:8088/mcp")
    app = OAuthClientInformationFull(client_id="claude-app", redirect_uris=["http://localhost:33418/callback"])
    tokens = provider._issue("claude-app", user.id, "grant-1", ["athena"], None)
    assert asyncio.run(provider.load_access_token(tokens.access_token)) is not None
    assert asyncio.run(provider.load_refresh_token(app, tokens.refresh_token)) is not None

    if how == "reset":  # and then the person picks a new password: the old connection must not come back with it
        temp = athena.accounts.reset_password(user.id, by="ada")
        athena.accounts.change_password(user.id, temp, "another long passphrase here")
    elif how == "disable":  # and enabled again later
        athena.accounts.update(user.id, by="ada", disabled=True)
        athena.accounts.update(user.id, by="ada", disabled=False)
    else:
        athena.accounts.sign_out_everywhere(user.id, by="ada")

    assert asyncio.run(provider.load_access_token(tokens.access_token)) is None
    assert asyncio.run(provider.load_refresh_token(app, tokens.refresh_token)) is None
    with athena.db.session() as s:
        audit = s.scalars(select(AuditEvent).where(AuditEvent.action == "user.mcp_grants_revoked")).one()
        assert audit.actor == "ada" and audit.detail["grants"] == 1


def test_signing_yourself_out_elsewhere_keeps_your_connected_claude_apps(athena):
    from athena.remote_mcp import AthenaOAuthProvider

    user, temp = athena.accounts.create(email="sam@example.com", role="engineer", by="test")
    athena.accounts.change_password(user.id, temp, GOOD)
    token = athena.accounts.login("sam@example.com", GOOD).token
    provider = AthenaOAuthProvider(athena, "http://127.0.0.1:8088/mcp")
    tokens = provider._issue("claude-app", user.id, "grant-1", ["athena"], None)
    athena.accounts.sign_out_everywhere(user.id, by=user.id, keep=token)
    assert asyncio.run(provider.load_access_token(tokens.access_token)) is not None
