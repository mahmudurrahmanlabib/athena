"""Bring your own Claude (PRD R17): OAuth 2.1 against Athena accounts, and the /mcp tools each person gets."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import secrets
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena.db import AuditEvent
from athena.remote_mcp import call_tool, tools_for
from athena.runtime import Athena
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PW = "correct horse battery staple"
REDIRECT = "http://localhost:33418/callback"
RESOURCE = "http://127.0.0.1:8088/mcp"
PROTOCOL = "2025-06-18"


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Klasio (lead kim, viewer vic) and Dokan (support sam); Admin ada, Engineer eli, Operator olga."""
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    cfg = make_config(tmp_path, products=["Klasio", "Dokan"],
                      features={"accounts": True, "team_scope": True, "remote_mcp": True, "background_work": True})
    athena = Athena(cfg, client=FakeClient([]))
    athena.accounts.hasher = FAST
    for email, role in (("ada@example.com", "admin"), ("kim@example.com", "engineer"), ("vic@example.com", "viewer"),
                        ("sam@example.com", "engineer"), ("eli@example.com", "engineer"), ("olga@example.com", "operator")):
        user, temp = athena.accounts.create(email=email, role=role, by="test")
        athena.accounts.change_password(user.id, temp, PW)
    products = {p.slug: p.id for p in athena.products.all()}
    k, d = athena.access.create_team("Klasio", by="ada"), athena.access.create_team("Dokan", by="ada")
    athena.access.set_members(k.id, ["kim", "vic"], by="ada")
    athena.access.set_products(k.id, [products["klasio"]], by="ada")
    athena.access.set_members(d.id, ["sam"], by="ada")
    athena.access.set_products(d.id, [products["dokan"]], by="ada")
    cases = {"klasio": asyncio.run(athena.ingest(message_event("Klasio quiz broke", thread="t1", key="m1", product="Klasio"))).case_id,
             "dokan": asyncio.run(athena.ingest(message_event("Dokan vendor 500", thread="t2", key="m2", product="Dokan"))).case_id}
    client = TestClient(create_app(athena, run_loop=False))
    client.__enter__()
    yield athena, client, cases
    client.__exit__(None, None, None)


def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


def register(c: TestClient, redirect: str = REDIRECT) -> dict[str, Any]:
    r = c.post("/register", json={"redirect_uris": [redirect], "client_name": "Claude Code", "token_endpoint_auth_method": "none",
                                  "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]})
    assert r.status_code == 201, r.text
    return r.json()


def sign_in(c: TestClient, who: str) -> None:
    c.cookies.clear()
    assert c.post("/api/auth/login", json={"email": f"{who}@example.com", "password": PW}).status_code == 200


def connect(c: TestClient, who: str) -> dict[str, Any]:
    """The whole dance a Claude app does: register, /authorize, sign in, consent, /token. Returns the tokens."""
    client = register(c)
    verifier, challenge = pkce()
    r = c.get("/authorize", params={"response_type": "code", "client_id": client["client_id"], "redirect_uri": REDIRECT,
                                    "code_challenge": challenge, "code_challenge_method": "S256", "state": "st4te",
                                    "scope": "athena", "resource": RESOURCE}, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].startswith("/oauth/consent?request="), r.text
    consent = r.headers["location"]
    sign_in(c, who)
    page = c.get(consent)
    assert page.status_code == 200 and "Claude Code" in page.text and "localhost:33418" in page.text
    token = page.text.split('name="token" value="')[1].split('"')[0]
    request_id = parse_qs(urlparse(consent).query)["request"][0]
    r = c.post("/oauth/consent", data={"token": token, "request": request_id, "decision": "allow"}, follow_redirects=False)
    assert r.status_code == 302
    back = urlparse(r.headers["location"])
    assert f"{back.scheme}://{back.netloc}{back.path}" == REDIRECT
    q = parse_qs(back.query)
    assert q["state"] == ["st4te"]
    r = c.post("/token", data={"grant_type": "authorization_code", "code": q["code"][0], "redirect_uri": REDIRECT,
                               "client_id": client["client_id"], "code_verifier": verifier, "resource": RESOURCE})
    assert r.status_code == 200, r.text
    c.cookies.clear()
    return {**r.json(), "client_id": client["client_id"], "code": q["code"][0], "verifier": verifier}


class Mcp:
    """A minimal streamable-HTTP MCP client over the test client (JSON responses)."""

    def __init__(self, c: TestClient, access_token: str):
        self.c, self.n = c, 0
        self.headers = {"Authorization": f"Bearer {access_token}", "Accept": "application/json, text/event-stream"}
        r = self.rpc("initialize", {"protocolVersion": PROTOCOL, "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}})
        self.headers.update({"mcp-session-id": r.headers["mcp-session-id"], "mcp-protocol-version": PROTOCOL})
        self.c.post("/mcp", headers=self.headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"})

    def rpc(self, method: str, params: dict[str, Any] | None = None) -> Any:
        self.n += 1
        return self.c.post("/mcp", headers=self.headers, json={"jsonrpc": "2.0", "id": self.n, "method": method, "params": params or {}})

    def tools(self) -> list[str]:
        return [t["name"] for t in self.rpc("tools/list").json()["result"]["tools"]]

    def call(self, name: str, **args: Any) -> tuple[str, bool]:
        result = self.rpc("tools/call", {"name": name, "arguments": args}).json()["result"]
        return result["content"][0]["text"], bool(result.get("isError"))


# ----- OAuth ----------------------------------------------------------------------------------


def test_metadata_points_clients_at_athena(world):
    _, c, _ = world
    meta = c.get("/.well-known/oauth-authorization-server").json()
    assert meta["code_challenge_methods_supported"] == ["S256"] and meta["registration_endpoint"].endswith("/register")
    prm = c.get("/.well-known/oauth-protected-resource/mcp").json()
    assert prm["resource"] == RESOURCE and prm["authorization_servers"] == ["http://127.0.0.1:8088"]
    assert c.get("/.well-known/oauth-protected-resource").json()["resource"] == RESOURCE
    r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert r.status_code == 401 and "oauth-protected-resource/mcp" in r.headers["www-authenticate"]


def test_full_flow_then_tools_as_that_person(world):
    athena, c, cases = world
    tokens = connect(c, "kim")
    assert tokens["token_type"].lower() == "bearer" and tokens["expires_in"] == 3600 and tokens["refresh_token"]
    mcp = Mcp(c, tokens["access_token"])
    assert set(mcp.tools()) == {"my_queue", "get_case", "search_knowledge", "search_cases", "my_goals", "add_note", "draft_issue",
                                "draft_reply", "approve_draft"}
    text, error = mcp.call("get_case", case_id=cases["klasio"])
    assert not error and "Klasio quiz broke" in text
    text, error = mcp.call("get_case", case_id=cases["dokan"])  # another team's case
    assert error and "unknown case" in text
    queue = json.loads(mcp.call("my_queue")[0])
    assert {row["id"] for row in queue["cases"]} == {cases["klasio"]}
    with athena.db.session() as s:
        audit = [(a.actor, a.detail.get("tool")) for a in s.scalars(select(AuditEvent).where(AuditEvent.action == "mcp.tool"))]
    assert ("kim", "get_case") in audit and ("kim", "my_queue") in audit


def test_tokens_are_stored_hashed(world):
    athena, c, _ = world
    tokens = connect(c, "kim")
    from athena.db_mcp import OAuthToken

    with athena.db.session() as s:
        stored = [t.token_hash for t in s.scalars(select(OAuthToken))]
    assert tokens["access_token"] not in stored and hashlib.sha256(tokens["access_token"].encode()).hexdigest() in stored


def test_pkce_wrong_redirect_and_code_reuse_fail(world):
    _, c, _ = world
    client = register(c)
    verifier, challenge = pkce()
    params = {"response_type": "code", "client_id": client["client_id"], "code_challenge": challenge,
              "code_challenge_method": "S256", "state": "s", "scope": "athena"}
    r = c.get("/authorize", params={**params, "redirect_uri": "http://localhost:9/elsewhere"}, follow_redirects=False)
    assert r.status_code == 400  # not a registered redirect URI: never redirected anywhere
    tokens = connect(c, "kim")
    r = c.post("/token", data={"grant_type": "authorization_code", "code": tokens["code"], "redirect_uri": REDIRECT,
                               "client_id": tokens["client_id"], "code_verifier": tokens["verifier"]})
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"  # a code works once
    # ...and its second use ends what the first one gave out
    assert c.post("/mcp", headers={"Authorization": f"Bearer {tokens['access_token']}"}, json={}).status_code == 401
    other = connect(c, "kim")
    bad = c.post("/token", data={"grant_type": "authorization_code", "code": "nope", "redirect_uri": REDIRECT,
                                 "client_id": other["client_id"], "code_verifier": "x" * 50})
    assert bad.status_code == 400


def test_pkce_verifier_must_match(world):
    _, c, _ = world
    client = register(c)
    verifier, challenge = pkce()
    r = c.get("/authorize", params={"response_type": "code", "client_id": client["client_id"], "redirect_uri": REDIRECT,
                                    "code_challenge": challenge, "code_challenge_method": "S256", "state": "s"}, follow_redirects=False)
    sign_in(c, "kim")
    consent = r.headers["location"]
    token = c.get(consent).text.split('name="token" value="')[1].split('"')[0]
    r = c.post("/oauth/consent", data={"token": token, "request": parse_qs(urlparse(consent).query)["request"][0],
                                       "decision": "allow"}, follow_redirects=False)
    code = parse_qs(urlparse(r.headers["location"]).query)["code"][0]
    r = c.post("/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
                               "client_id": client["client_id"], "code_verifier": secrets.token_urlsafe(48)})
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"


def test_consent_needs_sign_in_and_can_be_denied(world):
    _, c, _ = world
    client = register(c)
    _, challenge = pkce()
    r = c.get("/authorize", params={"response_type": "code", "client_id": client["client_id"], "redirect_uri": REDIRECT,
                                    "code_challenge": challenge, "code_challenge_method": "S256", "state": "s"}, follow_redirects=False)
    consent = r.headers["location"]
    page = c.get(consent)
    assert page.status_code == 401 and 'action="/login"' in page.text  # Athena's own sign-in page, never a claude.ai one
    sign_in(c, "kim")
    token = c.get(consent).text.split('name="token" value="')[1].split('"')[0]
    request_id = parse_qs(urlparse(consent).query)["request"][0]
    r = c.post("/oauth/consent", data={"token": token, "request": request_id, "decision": "deny"}, follow_redirects=False)
    assert parse_qs(urlparse(r.headers["location"]).query)["error"] == ["access_denied"]
    assert c.post("/oauth/consent", data={"token": token, "request": request_id, "decision": "allow"}).status_code == 400  # used


def test_refresh_rotates_and_a_reused_refresh_token_ends_the_grant(world):
    _, c, _ = world
    first = connect(c, "kim")
    refresh = {"grant_type": "refresh_token", "refresh_token": first["refresh_token"], "client_id": first["client_id"]}
    r = c.post("/token", data=refresh)
    assert r.status_code == 200, r.text
    second = r.json()
    assert second["refresh_token"] != first["refresh_token"] and second["access_token"] != first["access_token"]
    assert c.post("/mcp", headers={"Authorization": f"Bearer {first['access_token']}"}, json={}).status_code == 401  # rotated away
    Mcp(c, second["access_token"])  # the new one works
    assert c.post("/token", data=refresh).json()["error"] == "invalid_grant"  # the old refresh token came back...
    r = c.post("/mcp", headers={"Authorization": f"Bearer {second['access_token']}", "Accept": "application/json, text/event-stream"},
               json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert r.status_code == 401  # ...so the whole grant ends


def test_revocation_and_disabled_accounts(world):
    athena, c, _ = world
    tokens = connect(c, "kim")
    r = c.post("/revoke", data={"token": tokens["refresh_token"], "client_id": tokens["client_id"], "client_secret": ""})
    assert r.status_code == 200, r.text
    assert c.post("/mcp", headers={"Authorization": f"Bearer {tokens['access_token']}"}, json={}).status_code == 401
    tokens = connect(c, "sam")
    athena.accounts.update("sam", by="ada", disabled=True)
    assert c.post("/mcp", headers={"Authorization": f"Bearer {tokens['access_token']}"}, json={}).status_code == 401
    r = c.post("/token", data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": tokens["client_id"]})
    assert r.status_code == 400


def test_connected_apps_can_be_disconnected(world):
    athena, c, _ = world
    tokens = connect(c, "kim")
    sign_in(c, "kim")
    page = c.get("/account/connections").text
    assert "Claude Code" in page
    grant = athena.remote_mcp.connections("kim")[0]["grant_id"]
    token = page.split('name="token" value="')[1].split('"')[0]
    c.post(f"/account/connections/{grant}/disconnect", data={"token": token})
    assert athena.remote_mcp.connections("kim") == []
    c.cookies.clear()
    assert c.post("/mcp", headers={"Authorization": f"Bearer {tokens['access_token']}"}, json={}).status_code == 401


def test_registration_refuses_odd_redirects(world):
    _, c, _ = world
    r = c.post("/register", json={"redirect_uris": ["http://evil.example/cb"], "client_name": "x", "token_endpoint_auth_method": "none"})
    assert r.status_code == 400 and r.json()["error"] == "invalid_redirect_uri"
    assert c.post("/register", json={"redirect_uris": ["https://claude.ai/api/mcp/auth_callback"], "client_name": "claude.ai",
                                     "token_endpoint_auth_method": "none"}).status_code == 201


def test_client_secrets_are_encrypted_at_rest(world):
    athena, c, _ = world
    r = c.post("/register", json={"redirect_uris": [REDIRECT], "client_name": "Desktop", "token_endpoint_auth_method": "client_secret_post"})
    secret = r.json()["client_secret"]
    from athena.db_mcp import OAuthClient

    with athena.db.session() as s:
        row = s.get(OAuthClient, r.json()["client_id"])
    assert secret not in json.dumps(row.info) and row.secret.startswith("f1:") and secret not in row.secret


# ----- tools per role ------------------------------------------------------------------------------


def test_tools_follow_the_role(world):
    athena, _, _ = world
    names = {who: set(tools_for(athena.identity.get(who))) for who in ("ada", "kim", "sam", "vic", "eli", "olga")}
    assert "approve_draft" in names["kim"] and "approve_draft" in names["sam"] and "approve_draft" in names["ada"]
    assert names["vic"] == {"my_queue", "get_case", "search_knowledge", "search_cases", "my_goals"}
    assert names["eli"] == names["kim"]  # every Engineer notes, drafts and approves (round 8)
    assert names["olga"] == names["vic"]  # an old "operator" is a Viewer: reads only
    text, error = asyncio.run(call_tool(athena, athena.identity.get("vic"), "draft_reply", {"case_id": "x", "body": "hi"}))
    assert error and "isn't available to your role" in text


def test_approve_via_mcp_respects_level_and_scope(world):
    athena, _, cases = world
    sam = athena.identity.get("sam")
    l4 = athena.dispatcher.create_draft(kind="action", body="Restart", case_id=cases["dokan"], required_level=4,
                                        action={"tool": "noop", "input": {}})
    text, error = asyncio.run(call_tool(athena, sam, "approve_draft", {"draft_id": l4.id}))
    assert error and "may not approve L4" in text  # a Support engineer stops at L3
    other = athena.dispatcher.create_draft(kind="reply", body="Fixed", case_id=cases["klasio"])
    text, error = asyncio.run(call_tool(athena, sam, "approve_draft", {"draft_id": other.id}))
    assert error and "draft not found" in text  # another team's draft
    mine = athena.dispatcher.create_draft(kind="reply", body="Fixed", case_id=cases["dokan"])
    text, error = asyncio.run(call_tool(athena, sam, "approve_draft", {"draft_id": mine.id, "content_hash": mine.content_hash}))
    assert not error and "sent" in text
    from athena.db import Approval

    with athena.db.session() as s:
        assert s.scalars(select(Approval).where(Approval.draft_id == mine.id)).one().via == "mcp"


def test_drafts_and_notes_are_authored_by_the_person(world):
    athena, _, cases = world
    kim = athena.identity.get("kim")
    text, error = asyncio.run(call_tool(athena, kim, "draft_reply", {"case_id": cases["klasio"], "body": "Clear the quiz cache."}))
    assert not error and "waiting for human approval" in text
    drafts = [d for d in athena.dispatcher.pending() if d.case_id == cases["klasio"] and d.kind == "reply"]
    assert drafts and drafts[-1].created_by == "kim"
    assert not asyncio.run(call_tool(athena, kim, "add_note", {"case_id": cases["klasio"], "note": "Checked logs."}))[1]


def test_my_goals_lists_todays_quests(world):
    athena, _, cases = world
    athena.dispatcher.create_draft(kind="reply", body="Fixed", case_id=cases["klasio"])
    goals = json.loads(asyncio.run(call_tool(athena, athena.identity.get("kim"), "my_goals", {}))[0])
    assert goals["goals"] == [] and "Phase 4" in goals["goals_note"]
    assert any(q["kind"] == "approval" for q in goals["quests"])


def test_without_the_flag_there_is_no_mcp_endpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    athena = Athena(make_config(tmp_path, features={"accounts": True}), client=FakeClient([]))
    with TestClient(create_app(athena, run_loop=False)) as c:
        assert c.post("/mcp", json={}).status_code in (401, 404, 405)
        assert c.get("/.well-known/oauth-authorization-server").status_code == 404
    assert athena.remote_mcp is None
