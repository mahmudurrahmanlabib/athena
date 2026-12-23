"""Bring your own Claude (PRD R17): OAuth 2.1 against Athena accounts, and the /mcp tools each person gets."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import json
import secrets
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from markupsafe import escape
from sqlalchemy import select

from athena.db import AuditEvent
from athena.identity import CLI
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
        user, temp = athena.accounts.create(email=email, role=role, by=CLI)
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


def register(c: TestClient, redirect: str = REDIRECT, name: str = "Claude Code") -> dict[str, Any]:
    r = c.post("/register", json={"redirect_uris": [redirect], "client_name": name, "token_endpoint_auth_method": "none",
                                  "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]})
    assert r.status_code == 201, r.text
    return r.json()


def sign_in(c: TestClient, who: str) -> None:
    c.cookies.clear()
    assert c.post("/api/auth/login", json={"email": f"{who}@example.com", "password": PW}).status_code == 200


def connect(c: TestClient, who: str, redirect: str = REDIRECT, name: str = "Claude Code") -> dict[str, Any]:
    """The whole dance an app does: register, /authorize, sign in, consent, /token. Returns the tokens."""
    client = register(c, redirect, name)
    verifier, challenge = pkce()
    r = c.get("/authorize", params={"response_type": "code", "client_id": client["client_id"], "redirect_uri": redirect,
                                    "code_challenge": challenge, "code_challenge_method": "S256", "state": "st4te",
                                    "scope": "athena", "resource": RESOURCE}, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].startswith("/oauth/consent?request="), r.text
    consent = r.headers["location"]
    sign_in(c, who)
    page = c.get(consent)
    assert page.status_code == 200 and html.escape(name, quote=False) in page.text and urlparse(redirect).netloc in page.text
    token = page.text.split('name="token" value="')[1].split('"')[0]
    request_id = parse_qs(urlparse(consent).query)["request"][0]
    r = c.post("/oauth/consent", data={"token": token, "request": request_id, "decision": "allow"}, follow_redirects=False)
    assert r.status_code == 302
    back = urlparse(r.headers["location"])
    assert f"{back.scheme}://{back.netloc}{back.path}" == redirect
    q = parse_qs(back.query)
    assert q["state"] == ["st4te"]
    r = c.post("/token", data={"grant_type": "authorization_code", "code": q["code"][0], "redirect_uri": redirect,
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
    text, error = asyncio.run(call_tool(athena, sam, "approve_draft", {"draft_id": l4.id, "revision": l4.revision,
                                                                     "content_hash": l4.content_hash}))
    assert error and "may not approve L4" in text  # a Support engineer stops at L3
    other = athena.dispatcher.create_draft(kind="reply", body="Fixed", case_id=cases["klasio"])
    text, error = asyncio.run(call_tool(athena, sam, "approve_draft", {"draft_id": other.id, "revision": other.revision,
                                                                     "content_hash": other.content_hash}))
    assert error and "draft not found" in text  # another team's draft
    mine = athena.dispatcher.create_draft(kind="reply", body="Fixed", case_id=cases["dokan"])
    # An agent that never read the draft can't approve whatever is current: the revision and hash it saw are required.
    for missing in ({"draft_id": mine.id}, {"draft_id": mine.id, "revision": mine.revision},
                    {"draft_id": mine.id, "content_hash": mine.content_hash},
                    {"draft_id": mine.id, "revision": mine.revision, "content_hash": "0" * 64}):
        text, error = asyncio.run(call_tool(athena, sam, "approve_draft", missing))
        assert error and athena.dispatcher.get(mine.id).status == "pending", missing
    text, error = asyncio.run(call_tool(athena, sam, "approve_draft", {"draft_id": mine.id, "revision": mine.revision,
                                                                       "content_hash": mine.content_hash}))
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


# ----- Google Antigravity: another client of the same endpoint (docs/BYO_ANTIGRAVITY.md) ------------------------------

# What Antigravity registers with (dynamic client registration): its own client name and its hosted callback page,
# which shows the person the code to paste back into Antigravity.
ANTIGRAVITY = "https://antigravity.google/oauth-callback"


def test_antigravity_connects_and_works_as_the_signed_in_person(world):
    athena, c, cases = world
    tokens = connect(c, "kim", ANTIGRAVITY, "Google Antigravity")
    mcp = Mcp(c, tokens["access_token"])
    assert {"my_queue", "get_case", "draft_reply", "approve_draft"} <= set(mcp.tools())
    queue = json.loads(mcp.call("my_queue")[0])
    assert {row["id"] for row in queue["cases"]} == {cases["klasio"]}  # kim's team only
    text, error = mcp.call("get_case", case_id=cases["klasio"])
    case = json.loads(text)
    assert not error and case["messages_newest_first"] and all(m["untrusted"] for m in case["messages_newest_first"] if m["direction"] == "inbound")
    text, error = mcp.call("get_case", case_id=cases["dokan"])
    assert error and "unknown case" in text  # another team's case, same as from Claude
    with athena.db.session() as s:
        audit = [(a.actor, a.detail.get("tool"), a.detail.get("client_id"))
                 for a in s.scalars(select(AuditEvent).where(AuditEvent.action == "mcp.tool"))]
    assert ("kim", "get_case", tokens["client_id"]) in audit


def test_a_reply_from_antigravity_stays_a_draft_until_a_reviewer_approves(world):
    athena, c, cases = world
    from athena.db import Outbound

    mcp = Mcp(c, connect(c, "kim", ANTIGRAVITY, "Google Antigravity")["access_token"])
    text, error = mcp.call("draft_reply", case_id=cases["klasio"], body="Clear the quiz cache, then reload.")
    assert not error and "waiting for human approval" in text
    draft = [d for d in athena.dispatcher.pending() if d.case_id == cases["klasio"] and d.kind == "reply"][-1]
    assert draft.created_by == "kim" and draft.status == "pending"
    with athena.db.session() as s:
        assert s.scalars(select(Outbound).where(Outbound.draft_id == draft.id)).first() is None  # nothing sent
    text, error = Mcp(c, connect(c, "vic", ANTIGRAVITY, "Google Antigravity")["access_token"]).call("approve_draft", draft_id=draft.id)
    assert error and "isn't available to your role" in text  # a Viewer's Antigravity can't approve it either


def test_antigravity_refresh_rotates_like_any_other_app(world):
    _, c, _ = world
    first = connect(c, "kim", ANTIGRAVITY, "Google Antigravity")
    r = c.post("/token", data={"grant_type": "refresh_token", "refresh_token": first["refresh_token"], "client_id": first["client_id"]})
    assert r.status_code == 200 and r.json()["refresh_token"] != first["refresh_token"]
    Mcp(c, r.json()["access_token"])
    again = c.post("/token", data={"grant_type": "refresh_token", "refresh_token": first["refresh_token"], "client_id": first["client_id"]})
    assert again.json()["error"] == "invalid_grant"


def test_connected_apps_lists_antigravity_and_disconnect_cuts_it_off_at_once(world):
    athena, c, _ = world
    tokens = connect(c, "kim", ANTIGRAVITY, "Google Antigravity")
    connect(c, "sam", ANTIGRAVITY, "Google Antigravity")
    mcp = Mcp(c, tokens["access_token"])
    sign_in(c, "kim")
    page = c.get("/account/connections").text
    assert "Google Antigravity" in page and "Signs in through antigravity.google" in page and "unless you disconnect it" in page
    mine = athena.remote_mcp.connections("kim")
    assert len(mine) == 1 and mine[0]["redirect_host"] == "antigravity.google"
    sams = athena.remote_mcp.connections("sam")[0]["grant_id"]
    assert sams not in page  # a person sees only their own connections...
    csrf = page.split('name="token" value="')[1].split('"')[0]
    assert c.post(f"/account/connections/{sams}/disconnect", data={"token": csrf}).status_code == 404  # ...and can't end another's
    assert athena.remote_mcp.connections("sam")
    c.post(f"/account/connections/{mine[0]['grant_id']}/disconnect", data={"token": csrf})
    c.cookies.clear()
    r = mcp.rpc("tools/list")  # the very next call with the old token
    assert r.status_code == 401
    r = c.post("/token", data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": tokens["client_id"]})
    assert r.status_code == 400


def test_a_client_supplied_name_is_only_shown_and_is_escaped(world):
    athena, c, _ = world
    evil = '<script>alert(1)</script> Google Antigravity'
    connect(c, "kim", ANTIGRAVITY, evil)
    sign_in(c, "kim")
    page = c.get("/account/connections").text
    assert evil not in page and "&lt;script&gt;alert(1)&lt;/script&gt; Google Antigravity" in page
    from athena.remote_mcp import tools_for as tools

    assert set(tools(athena.identity.get("kim"))) == set(Mcp(c, connect(c, "kim", ANTIGRAVITY, evil)["access_token"]).tools())


def test_account_settings_show_how_to_add_athena_to_antigravity(world):
    _, c, _ = world
    sign_in(c, "kim")
    page = c.get("/account/connections").text
    assert 'id="antigravity-h"' in page and "Athena in Antigravity" in page
    assert "http://127.0.0.1:8088/mcp" in page and "agy mcp add athena http://127.0.0.1:8088/mcp" in page
    assert str(escape('"serverUrl": "http://127.0.0.1:8088/mcp"')) in page
    assert "Nothing connected yet" in page and "docs/BYO_ANTIGRAVITY.md" in page and 'href="#antigravity-h"' in page
    assert "Athena in your Claude" not in page  # the page no longer speaks only of Claude


def test_athena_keeps_nothing_it_could_use_an_antigravity_connection_with(world):
    """Athena holds only hashes of the tokens it issued and no secret for the app, so nothing on the server (background
    work included) can act through someone's Antigravity, and no Google credential ever reaches Athena."""
    athena, c, _ = world
    tokens = connect(c, "kim", ANTIGRAVITY, "Google Antigravity")
    from athena.db_mcp import OAuthClient, OAuthToken

    with athena.db.session() as s:
        client = s.get(OAuthClient, tokens["client_id"])
        stored = json.dumps([[t.token_hash, t.scopes, t.resource] for t in s.scalars(select(OAuthToken))])
        assert client.secret is None and "client_secret" not in client.info
    assert tokens["access_token"] not in stored and tokens["refresh_token"] not in stored
    assert "google" not in json.dumps(client.info).replace("antigravity.google/oauth-callback", "").replace("Google Antigravity", "").lower()
    asyncio.run(athena.tick())
    with athena.db.session() as s:
        assert not list(s.scalars(select(AuditEvent).where(AuditEvent.action == "mcp.tool")))  # the loop never calls it


def test_without_the_flag_there_is_no_connected_apps_page(tmp_path, monkeypatch):
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    athena = Athena(make_config(tmp_path, features={"accounts": True}), client=FakeClient([]))
    athena.accounts.hasher = FAST
    user, temp = athena.accounts.create(email="kim@example.com", role="engineer", by=CLI)
    athena.accounts.change_password(user.id, temp, PW)
    with TestClient(create_app(athena, run_loop=False)) as c:
        sign_in(c, "kim")
        assert c.get("/account/connections").status_code == 404
        assert c.post("/register", json={"redirect_uris": [ANTIGRAVITY], "client_name": "Google Antigravity"}).status_code in (404, 405)


@pytest.mark.parametrize("on", [False, True], ids=["rules off", "rules on"])
def test_the_tool_list_names_the_reply_rules_only_with_the_flag(world, on):
    from athena.remote_mcp import DESCRIPTIONS

    athena, c, _ = world
    athena.config.features["product_reply_rules"] = on
    mcp = Mcp(c, connect(c, "kim")["access_token"])
    described = {t["name"]: t["description"] for t in mcp.rpc("tools/list").json()["result"]["tools"]}
    for name in ("get_case", "draft_reply"):
        if on:
            assert "reply rules" in described[name], described[name]
        else:  # as before the flag existed
            assert described[name] == DESCRIPTIONS[name] and "rules" not in described[name]


# A reply that repeats an internal note is approved by a person in Athena, never over this connection (round 7, G1): an
# agent holding a reviewer's token could otherwise draft one and approve it itself. my_queue and get_case show its
# warning and its whole body, and give no hash to approve it with; other drafts are cut and approvable as before.

LONG_LIST_REPLY = "Hi! Please check these fields on your screen: Name, Email, Phone.\n\n" + "Then try again, please. " * 120


@pytest.mark.parametrize("meta", [{"internal_list": [{"knowledge_id": "k1", "title": "Ticket note", "labels": ["Name", "Email", "Phone"]}]},
                                  {"internal_quote": {"knowledge_id": "k1", "title": "Ticket note"}}], ids=["a list", "a quote"])
def test_mcp_shows_the_whole_reply_that_repeats_an_internal_note(world, meta):
    athena, c, cases = world
    assert len(LONG_LIST_REPLY) > 2000
    mcp = Mcp(c, connect(c, "kim")["access_token"])

    def shown(draft_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        queued = {row["draft_id"]: row for row in json.loads(mcp.call("my_queue")[0])["approvals"]}
        opened = {d["id"]: d for d in json.loads(mcp.call("get_case", case_id=cases["klasio"])[0])["open_drafts"]}
        return queued[draft_id], opened[draft_id]

    noted = athena.dispatcher.create_draft(kind="reply", body=LONG_LIST_REPLY, case_id=cases["klasio"], meta=meta)
    queued, opened = shown(noted.id)
    assert queued["body"] == LONG_LIST_REPLY and queued["body_is_whole"] is True and queued["internal_list"]
    assert "content_hash" not in queued and queued["approve_in_athena"].endswith(f"/drafts/{noted.id}")
    assert opened["body"] == LONG_LIST_REPLY and opened["body_is_whole"] is True and opened["internal_list"]
    plain = athena.dispatcher.create_draft(kind="reply", body=LONG_LIST_REPLY, case_id=cases["klasio"])
    queued, opened = shown(plain.id)  # as before
    assert queued["body"] == LONG_LIST_REPLY[:1500] and "body_is_whole" not in queued and queued["content_hash"] == plain.content_hash
    assert opened["body"] == LONG_LIST_REPLY[:2000] and "body_is_whole" not in opened


@pytest.mark.parametrize("meta", [{"internal_list": [{"knowledge_id": "k1", "title": "Ticket note", "labels": ["Name", "Email", "Phone"]}]},
                                  {"internal_quote": {"knowledge_id": "k1", "title": "Ticket note"}}], ids=["a list", "a quote"])
def test_an_agent_cannot_approve_a_reply_that_repeats_an_internal_note_over_mcp(world, meta):
    athena, _, cases = world
    kim = athena.identity.get("kim")
    d = athena.dispatcher.create_draft(kind="reply", body="Please check Name, Email and Phone.", case_id=cases["klasio"], meta=meta)
    text, error = asyncio.run(call_tool(athena, kim, "approve_draft", {"draft_id": d.id, "revision": d.revision,
                                                                       "content_hash": d.content_hash}))
    assert error and "repeats an internal note" in text and "in Athena" in text, text
    assert athena.dispatcher.get(d.id).status == "pending"
    with athena.db.session() as s:
        refused = [a.detail.get("refused") for a in s.scalars(select(AuditEvent).where(AuditEvent.action == "mcp.tool"))
                   if a.detail.get("tool") == "approve_draft"]
    assert refused == ["internal_note"]



# Out of scope, a note reply is "draft not found" over MCP too, audited as Dispatcher.approve audits it, and nothing in the
# answer or the tool's audit row says it repeats a note (round 10).
def test_an_attempt_on_a_note_reply_out_of_scope_over_mcp_is_audited_and_says_nothing(world):
    athena, _, cases = world
    kim = athena.identity.get("kim")  # an Engineer on Klasio only
    meta = {"internal_list": [{"knowledge_id": "k1", "title": "Ticket note", "labels": ["Name", "Email", "Phone"]}]}
    d = athena.dispatcher.create_draft(kind="reply", body="Please check Name, Email and Phone.", case_id=cases["dokan"], meta=meta)
    text, error = asyncio.run(call_tool(athena, kim, "approve_draft", {"draft_id": d.id, "revision": d.revision,
                                                                       "content_hash": d.content_hash}))
    assert error and "draft not found" in text and "note" not in text and "/drafts/" not in text, text
    assert athena.dispatcher.get(d.id).status == "pending"
    with athena.db.session() as s:
        denied = list(s.scalars(select(AuditEvent).where(AuditEvent.action == "approval.denied")))
        rows = [a for a in s.scalars(select(AuditEvent).where(AuditEvent.action == "mcp.tool")) if a.detail.get("tool") == "approve_draft"]
    assert [(a.actor, a.case_id, a.detail["reason"], a.detail["draft_id"]) for a in denied] == [("kim", cases["dokan"], "out of scope", d.id)]
    [row] = rows
    assert "refused" not in row.detail and "note" not in json.dumps(row.detail)

# With internal_quote_lists off the tool list reads as on main; the sentence about note replies comes with the flag (round 8, 2a).
@pytest.mark.parametrize("on", [False, True], ids=["lists off", "lists on"])
def test_approve_draft_mentions_note_replies_only_with_the_list_flag(world, on):
    athena, c, _ = world
    athena.config.features["internal_quote_lists"] = on
    athena.config.features["product_reply_rules"] = False
    mcp = Mcp(c, connect(c, "kim")["access_token"])
    described = {t["name"]: t["description"] for t in mcp.rpc("tools/list").json()["result"]["tools"]}
    main = "Approve a pending draft as yourself, up to your level on that product. Athena then sends it."
    if on:
        assert described["approve_draft"].startswith(main + " ") and "internal note" in described["approve_draft"]
    else:
        assert described["approve_draft"] == main
