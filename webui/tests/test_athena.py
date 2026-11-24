from __future__ import annotations

import asyncio
import base64
import socket

import pytest
from aiohttp import web

from agentwebui import athena, config


@pytest.fixture
async def fake_athena(aiohttp_server):
    """Athena's reviewer API, enough of it to see what the bridge sends and to answer the way FastAPI does."""
    seen: list[dict] = []

    async def handle(request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else None
        seen.append({"method": request.method, "path": request.path, "query": dict(request.query), "body": body,
                     "auth": request.headers.get("Authorization", "")})
        user, _, token = base64.b64decode(request.headers.get("Authorization", "Basic ")[6:]).decode().partition(":")
        if (user, token) != ("lead", "secret-token"):
            return web.json_response({"detail": "unknown reviewer"}, status=401,
                                     headers={"WWW-Authenticate": 'Basic realm="Athena"'})
        tail = request.match_info["tail"]
        if tail == "inbox":
            return web.json_response({"cases": [{"id": "cas_1", "title": "Site down"}], "incidents": [],
                                      "pending_approvals": 2, "model_available": False})
        if tail == "cases":
            return web.json_response([{"id": "cas_1", "status": request.query.get("status", "open")}])
        if tail == "cases/cas_1/work":
            return web.json_response({"queued": True, "reason": None}, status=202)
        if tail == "drafts/drf_1/approve":
            return web.json_response({"detail": "draft drf_1 is at r3, not r2"}, status=409)
        if tail == "me/projects":
            return web.json_response([{"id": "prd_1", "slug": "klasio", "name": "Klasio", "logo": None, "needs_you": 2}])
        if tail == "me/profile" and request.method == "PUT":
            return web.json_response({**body, "initials": "LE"})
        if tail == "me/notifications":
            return web.json_response({"items": [{"id": "approval:drf_1", "kind": "approval", "title": "Reply waits for your approval",
                                                 "detail": "“Site down” · L3", "href": "/drafts/drf_1", "at": "2026-11-16T09:00:00Z",
                                                 "tone": "info", "unread": True}], "unread": 1, "seen_at": None})
        if tail == "me/notifications/seen":
            return web.json_response({"seen_at": (body or {}).get("at") or "2026-11-16T09:05:00Z", "unread": 0})
        if tail == "me/ai":
            return web.json_response({"allowed": ["claude-code", "codex"], "connected": [], "use": "team",
                                      "connections": [{"provider": "claude-code", "state": "none", "words": "Not connected"}],
                                      "page": "/account/ai"})
        if tail == "setup":
            return web.json_response({"steps": [{"id": "admin", "label": "Admin account", "state": "done"}],
                                      "complete": False, "next": "model"})
        if tail == "connectors/freescout-main/test":
            return web.json_response({"ok": True, "summary": "signed in", "checked_at": "2026-11-15T09:00:00Z", "ms": 120})
        if tail == "slow":
            await asyncio.sleep(5)
        if tail == "html":
            return web.Response(text="<h1>Bad gateway</h1>", status=500, content_type="text/html")
        return web.json_response({"detail": "Not Found"}, status=404)

    app = web.Application()
    app.router.add_route("*", "/api/{tail:.+}", handle)
    server = await aiohttp_server(app)
    server.seen = seen
    return server


def athena_settings(settings_for, server, **kw):
    url = str(server.make_url("")).rstrip("/")
    return settings_for(athena_url=url, athena_reviewer="lead", athena_reviewer_token="secret-token", **kw)


async def test_config_says_whether_the_dashboard_is_on(settings_for, client_for, fake_athena):
    off = await client_for(settings_for())
    assert (await (await off.get("/api/config")).json())["athena"] == {"enabled": False}
    on = await client_for(athena_settings(settings_for, fake_athena))
    assert (await (await on.get("/api/config")).json())["athena"] == {"enabled": True}


async def test_without_athena_url_the_route_is_404(settings_for, client_for):
    client = await client_for(settings_for())
    response = await client.get("/api/athena/inbox")
    assert response.status == 404 and "ATHENA_URL" in (await response.json())["error"]


async def test_the_bridge_needs_the_session(settings_for, client_for, fake_athena):
    client = await client_for(athena_settings(settings_for, fake_athena, password="pw"))
    assert (await client.get("/api/athena/inbox")).status == 401
    assert (await client.post("/api/athena/cases/cas_1/work", json={})).status == 401
    assert fake_athena.seen == []
    assert (await client.post("/api/login", json={"password": "pw"})).status == 200
    assert (await client.get("/api/athena/inbox")).status == 200


async def test_reads_pass_through_with_the_query_and_basic_auth(settings_for, client_for, fake_athena):
    client = await client_for(athena_settings(settings_for, fake_athena))
    response = await client.get("/api/athena/inbox")
    assert response.status == 200 and response.headers["Cache-Control"] == "no-store"
    assert await response.json() == {"cases": [{"id": "cas_1", "title": "Site down"}], "incidents": [],
                                     "pending_approvals": 2, "model_available": False}
    assert await (await client.get("/api/athena/cases?status=closed")).json() == [{"id": "cas_1", "status": "closed"}]
    sent = fake_athena.seen[-1]
    assert sent["path"] == "/api/cases" and sent["query"] == {"status": "closed"} and sent["method"] == "GET"
    assert sent["auth"] == "Basic " + base64.b64encode(b"lead:secret-token").decode()


async def test_posts_send_the_json_body_and_keep_athenas_status(settings_for, client_for, fake_athena):
    client = await client_for(athena_settings(settings_for, fake_athena))
    queued = await client.post("/api/athena/cases/cas_1/work", json={})
    assert queued.status == 202 and await queued.json() == {"queued": True, "reason": None}
    stale = await client.post("/api/athena/drafts/drf_1/approve", json={"revision": 2, "content_hash": "abc"})
    assert stale.status == 409 and await stale.json() == {"detail": "draft drf_1 is at r3, not r2"}
    assert fake_athena.seen[-1]["body"] == {"revision": 2, "content_hash": "abc"}
    missing = await client.get("/api/athena/cases/cas_404")
    assert missing.status == 404 and await missing.json() == {"detail": "Not Found"}


async def test_draft_a_reply_is_forwarded_with_the_persons_session(settings_for, client_for, aiohttp_server):
    """Draft a reply (plan 017) runs on the team's AI or the person's own: Athena must hear who pressed it, so in athena
    mode the bridge sends that person's own session, and passes back which AI it used or how to connect one."""
    tokens: dict[str, str] = {}
    seen: list[dict] = []

    async def handle(request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else None
        if request.path == "/api/auth/login":
            token = f"session-{body['email'].split('@')[0]}"
            tokens[token] = body["email"]
            return web.json_response({"signed_in": True, "must_change_password": False, "expires_at": "2099-01-01T00:00:00Z",
                                      "token": token, "user": {"id": body["email"].split("@")[0], "email": body["email"],
                                                               "name": "Sam", "role": "engineer"}})
        auth = request.headers.get("Authorization", "")
        email = tokens.get(auth[7:]) if auth.startswith("Bearer ") else None
        if email is None:
            return web.json_response({"error": "sign in first"}, status=401)
        if request.path == "/api/auth/session":
            return web.json_response({"signed_in": True, "must_change_password": False, "expires_at": "2099-01-01T00:00:00Z",
                                      "user": {"id": email.split("@")[0], "email": email, "name": "Sam", "role": "engineer"}})
        seen.append({"method": request.method, "path": request.path, "auth": auth, "body": body})
        if request.path == "/api/cases/c1/work":
            return web.json_response({"queued": True, "with": "Your Claude Code"}, status=202)
        if request.path == "/api/cases/c2/work":
            return web.json_response({"queued": False, "reason": "Connect your own Claude Code or Codex in Connect your AI.",
                                      "connect": "/account/ai"}, status=202)
        return web.json_response({"detail": "Not Found"}, status=404)

    app = web.Application()
    app.router.add_route("*", "/api/{tail:.+}", handle)
    server = await aiohttp_server(app)
    client = await client_for(settings_for(athena_url=str(server.make_url("")).rstrip("/"), auth_mode="athena"))
    assert (await client.post("/api/athena/cases/c1/work", json={})).status == 401 and seen == []  # no session, no draft
    assert (await client.post("/api/login", json={"email": "sam@example.com", "password": "a-good-password-1"})).status == 200
    started = await client.post("/api/athena/cases/c1/work", json={})
    assert started.status == 202 and await started.json() == {"queued": True, "with": "Your Claude Code"}
    assert seen[-1] == {"method": "POST", "path": "/api/cases/c1/work", "auth": "Bearer session-sam", "body": {}}
    refused = await client.post("/api/athena/cases/c2/work", json={})
    assert (await refused.json())["connect"] == "/account/ai" and seen[-1]["auth"] == "Bearer session-sam"


async def test_an_admin_places_knowledge_in_a_product_through_the_bridge(settings_for, client_for, fake_athena):
    """Knowledge is per product: the Knowledge view's Unassigned list moves an entry with POST knowledge/{id}/product."""
    client = await client_for(athena_settings(settings_for, fake_athena))
    moved = await client.post("/api/athena/knowledge/kb_1/product", json={"product_id": "prd_1"})
    assert moved.status == 404 and fake_athena.seen[-1]["path"] == "/api/knowledge/kb_1/product"  # this fake Athena has no such route
    assert fake_athena.seen[-1]["body"] == {"product_id": "prd_1"}
    before = len(fake_athena.seen)
    assert (await client.get("/api/athena/knowledge/kb_1/product")).status == 404 and len(fake_athena.seen) == before


async def test_the_home_and_setup_paths_pass_through(settings_for, client_for, fake_athena):
    client = await client_for(athena_settings(settings_for, fake_athena))
    projects = await client.get("/api/athena/me/projects")
    assert projects.status == 200 and (await projects.json())[0]["name"] == "Klasio"
    setup = await client.get("/api/athena/setup")
    assert setup.status == 200 and (await setup.json())["next"] == "model"
    tested = await client.post("/api/athena/connectors/freescout-main/test", json={})
    assert tested.status == 200 and (await tested.json())["ok"] is True
    assert fake_athena.seen[-1]["path"] == "/api/connectors/freescout-main/test"
    # An Athena that doesn't have a route yet answers 404 as it is, so the page can leave that part out.
    for path in ("me/morning", "me/profile", "health/details"):
        missing = await client.get(f"/api/athena/{path}")
        assert missing.status == 404 and await missing.json() == {"detail": "Not Found"}
        assert fake_athena.seen[-1]["path"] == f"/api/{path}"


async def test_the_views_paths_pass_through_with_their_query(settings_for, client_for, fake_athena):
    """Inbox, Overview, Approvals, Knowledge and Usage read these (redesign round 3); Athena decides who sees what."""
    client = await client_for(athena_settings(settings_for, fake_athena))
    for path, query in (("inbox/stats", "project=prd_1&kind=tickets"), ("me/now", "project=prd_1"),
                        ("approvals", "project=prd_1&kind=reply"), ("knowledge/list", "status=proposed&q=import"),
                        ("usage/month", "")):
        answer = await client.get(f"/api/athena/{path}" + (f"?{query}" if query else ""))
        assert answer.status == 404 and await answer.json() == {"detail": "Not Found"}  # this fake Athena has none of them
        sent = fake_athena.seen[-1]
        assert sent["method"] == "GET" and sent["path"] == f"/api/{path}"
        assert sent["query"] == dict(pair.split("=") for pair in query.split("&") if pair)
    for method, path in (("POST", "approvals"), ("POST", "inbox/stats"), ("GET", "inbox/stats/x"), ("GET", "me/now/x"),
                         ("GET", "knowledge/list/x"), ("PUT", "usage/month"), ("GET", "usage/months")):
        before = len(fake_athena.seen)
        refused = await client.request(method, f"/api/athena/{path}", json={} if method in ("POST", "PUT") else None)
        assert refused.status == 404 and len(fake_athena.seen) == before


async def test_the_home_reads_whether_the_person_connected_their_own_ai(settings_for, client_for, fake_athena):
    """Round 4: the home's "Finish your setup" asks Athena whether the person connected their own Claude Code or Codex.
    Connecting (a token, an API key, a sign-in) happens only on Athena's own page in the frame, never through here."""
    client = await client_for(athena_settings(settings_for, fake_athena))
    answer = await client.get("/api/athena/me/ai")
    assert answer.status == 200 and (await answer.json())["connected"] == []
    assert fake_athena.seen[-1]["method"] == "GET" and fake_athena.seen[-1]["path"] == "/api/me/ai"
    for method, path in (("POST", "me/ai/claude"), ("POST", "me/ai/codex/key"), ("POST", "me/ai/codex/device"),
                         ("GET", "me/ai/codex/device"), ("POST", "me/ai/use"), ("POST", "me/ai/claude-code/disconnect"),
                         ("PUT", "me/ai"), ("POST", "me/ai"), ("GET", "me/ai/x")):
        before = len(fake_athena.seen)
        refused = await client.request(method, f"/api/athena/{path}", json={"token": "sk-ant-oat01-x"} if method != "GET" else None)
        assert refused.status == 404 and len(fake_athena.seen) == before


async def test_the_person_saves_their_own_profile_with_put(settings_for, client_for, fake_athena):
    client = await client_for(athena_settings(settings_for, fake_athena))
    saved = await client.put("/api/athena/me/profile", json={"auto_send": "routine"})
    assert saved.status == 200 and await saved.json() == {"auto_send": "routine", "initials": "LE"}
    sent = fake_athena.seen[-1]
    assert sent["method"] == "PUT" and sent["path"] == "/api/me/profile" and sent["body"] == {"auto_send": "routine"}
    assert (await client.put("/api/athena/me/profile", json=["auto_send"])).status == 400
    elsewhere = await client.put("/api/athena/me/profile", json={}, headers={"Origin": "https://evil.example"})
    assert elsewhere.status == 403
    assert len(fake_athena.seen) == 1


async def test_the_bell_reads_and_marks_the_persons_notifications(settings_for, client_for, fake_athena):
    client = await client_for(athena_settings(settings_for, fake_athena))
    listed = await client.get("/api/athena/me/notifications?limit=20")
    assert listed.status == 200 and listed.headers["Cache-Control"] == "no-store"
    body = await listed.json()
    assert body["unread"] == 1 and body["items"][0]["href"] == "/drafts/drf_1"
    assert fake_athena.seen[-1]["path"] == "/api/me/notifications" and fake_athena.seen[-1]["query"] == {"limit": "20"}
    seen = await client.post("/api/athena/me/notifications/seen", json={"at": "2026-11-16T09:00:00Z"})
    assert seen.status == 200 and (await seen.json())["seen_at"] == "2026-11-16T09:00:00Z"
    sent = fake_athena.seen[-1]
    assert sent["method"] == "POST" and sent["path"] == "/api/me/notifications/seen" and sent["body"] == {"at": "2026-11-16T09:00:00Z"}
    # Marking read is a write: the cross-site rule applies before anything reaches Athena.
    before = len(fake_athena.seen)
    elsewhere = await client.post("/api/athena/me/notifications/seen", json={}, headers={"Origin": "https://evil.example"})
    assert elsewhere.status == 403 and len(fake_athena.seen) == before


@pytest.mark.parametrize("method, path", [
    ("GET", "secrets"), ("GET", "configure"), ("GET", "chat"), ("GET", "cases/cas_1/messages"),
    ("GET", "drafts/drf_1/approve"), ("POST", "inbox"), ("POST", "drafts/drf_1/delete"), ("POST", "events"),
    ("GET", "cases/../configure"), ("GET", "cases/..%2Fconfigure"), ("GET", "cases/a.b"), ("GET", "knowledge/kb_1"),
    ("POST", "knowledge/kb_1/status/x"), ("GET", "inbox/"),
    ("GET", "me/github"), ("GET", "me/scope"), ("GET", "me/auto-sends"), ("GET", "me"), ("POST", "me/profile"),
    ("PUT", "me/morning"), ("PUT", "cases/cas_1"), ("PUT", "setup"), ("POST", "setup/skip/model"), ("GET", "health"),
    ("GET", "connectors"), ("GET", "connectors/freescout-main/test"), ("POST", "connectors/a/b/test"), ("GET", "users"),
    ("POST", "me/notifications"), ("GET", "me/notifications/seen"), ("PUT", "me/notifications/seen"),
    ("GET", "me/notifications/x"), ("POST", "me/notifications/seen/x"),
])
async def test_paths_outside_the_allowlist_never_reach_athena(settings_for, client_for, fake_athena, method, path):
    client = await client_for(athena_settings(settings_for, fake_athena))
    response = await client.request(method, f"/api/athena/{path}", json={} if method in ("POST", "PUT") else None)
    assert response.status == 404
    assert fake_athena.seen == []


async def test_the_json_and_cross_site_rules_apply(settings_for, client_for, fake_athena):
    client = await client_for(athena_settings(settings_for, fake_athena))
    as_form = await client.post("/api/athena/drafts/drf_1/reject", data="note=x",
                                headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert as_form.status == 415
    elsewhere = await client.post("/api/athena/drafts/drf_1/reject", json={}, headers={"Origin": "https://evil.example"})
    assert elsewhere.status == 403
    not_an_object = await client.post("/api/athena/knowledge", json=["title"])
    assert not_an_object.status == 400
    assert fake_athena.seen == []


async def test_502_when_athena_is_unreachable(settings_for, client_for):
    with socket.socket() as probe:  # a port nothing listens on
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    client = await client_for(settings_for(athena_url=f"http://127.0.0.1:{port}", athena_reviewer_token="t"))
    response = await client.get("/api/athena/inbox")
    assert response.status == 502 and await response.json() == {"error": "Athena is unreachable"}


async def test_502_when_athena_is_too_slow(settings_for, client_for, fake_athena, monkeypatch):
    monkeypatch.setattr(athena, "ALLOWED", {**athena.ALLOWED, "GET": athena.re.compile("slow")})
    monkeypatch.setattr(athena, "TIMEOUT", athena.aiohttp.ClientTimeout(total=0.2))
    client = await client_for(athena_settings(settings_for, fake_athena))
    response = await client.get("/api/athena/slow")
    assert response.status == 502 and await response.json() == {"error": "Athena is unreachable"}


async def test_a_refused_reviewer_is_not_the_browsers_401(settings_for, client_for, fake_athena):
    url = str(fake_athena.make_url("")).rstrip("/")
    client = await client_for(settings_for(athena_url=url, athena_reviewer_token="wrong"))
    response = await client.get("/api/athena/inbox")
    assert response.status == 502 and "ATHENA_REVIEWER_TOKEN" in (await response.json())["error"]


async def test_an_answer_without_json_is_a_502(settings_for, client_for, fake_athena, monkeypatch):
    monkeypatch.setattr(athena, "ALLOWED", {**athena.ALLOWED, "GET": athena.re.compile("html")})
    client = await client_for(athena_settings(settings_for, fake_athena))
    response = await client.get("/api/athena/html")
    assert response.status == 502 and "without JSON" in (await response.json())["error"]


def test_athena_settings_are_read_and_checked(tmp_path):
    env = tmp_path / ".env"
    env.write_text("ATHENA_URL=http://athena:8088/\nATHENA_REVIEWER_TOKEN=${ATHENA_LEAD_TOKEN}\n")
    settings = config.load(env, environ={"ATHENA_LEAD_TOKEN": "tok"})
    assert (settings.athena_url, settings.athena_reviewer, settings.athena_reviewer_token) == ("http://athena:8088", "lead", "tok")
    assert config.load(tmp_path / "none", environ={}).athena_url == ""
    with pytest.raises(config.ConfigError, match="ATHENA_REVIEWER_TOKEN"):
        config.load(env, environ={})
    with pytest.raises(config.ConfigError, match="full address"):
        config.load(tmp_path / "none", environ={"ATHENA_URL": "athena:8088", "ATHENA_REVIEWER_TOKEN": "t"})


# ----- Athena's settings changed: its `athena acp` agents restart, never during a reply -------------------------------


@pytest.fixture
async def versioned_athena(aiohttp_server):
    """An Athena whose answers carry X-Athena-Config, the version of its config files."""
    state = {"version": "v1"}

    async def handle(request: web.Request) -> web.Response:
        return web.json_response({"ok": True}, headers={"X-Athena-Config": state["version"]})

    app = web.Application()
    app.router.add_route("*", "/api/{tail:.+}", handle)
    app.router.add_get("/healthz", handle)
    server = await aiohttp_server(app)
    server.state = state
    return server


def with_athena_agent(settings_for, server, tmp_path):
    import sys
    from dataclasses import replace

    from agentwebui.config import Agent
    from tests.conftest import FAKE_AGENT

    agents = (Agent("athena", "Athena", (sys.executable, FAKE_AGENT), str(tmp_path)),
              Agent("other", "Other", (sys.executable, FAKE_AGENT), str(tmp_path)))
    return replace(athena_settings(settings_for, server), agents=agents)


def test_athenas_agents_are_found_by_id_or_command(tmp_path):
    from agentwebui.config import Agent

    settings = config.Settings(agents=(Agent("athena", "A", ("x",), "."), Agent("ops", "B", ("/opt/athena/bin/athena", "acp"), "."),
                                       Agent("claude", "C", ("claude-agent-acp",), ".")))
    assert athena.athena_agents(settings) == ("athena", "ops")


async def test_a_new_athena_config_restarts_its_idle_agents(settings_for, client_for, versioned_athena, tmp_path):
    from agentwebui.server import AGENTS

    client = await client_for(with_athena_agent(settings_for, versioned_athena, tmp_path))
    agents = client.app[AGENTS]
    mine, other = agents.get("athena"), agents.get("other")
    await mine.start()
    await other.start()
    assert (await client.get("/api/athena/status")).status == 200  # the first version is only remembered
    assert mine.running and client.app[athena.BRIDGE].config_version == "v1"
    versioned_athena.state["version"] = "v2"
    assert (await client.get("/api/athena/status")).status == 200
    assert not mine.running and other.running  # only Athena's agent; the next message starts it with the new settings
    await other.stop()


async def test_an_agent_in_the_middle_of_a_reply_restarts_after_it(settings_for, client_for, versioned_athena, tmp_path):
    from agentwebui.acp import Session
    from agentwebui.server import AGENTS

    client = await client_for(with_athena_agent(settings_for, versioned_athena, tmp_path))
    process = client.app[AGENTS].get("athena")
    await process.start()
    await client.get("/api/athena/status")
    process.sessions["s1"] = Session(str(tmp_path))
    process.sessions["s1"].turn = object()  # a reply in progress
    versioned_athena.state["version"] = "v2"
    await client.get("/api/athena/status")
    assert process.running and process.stale
    process.sessions["s1"].turn = None  # the reply is done: the next message restarts it first
    session_id, _session, _lost = await process.open(str(tmp_path))
    assert session_id and not process.stale and process.running
    await process.stop()


async def test_the_watcher_reads_the_version_from_healthz(settings_for, client_for, versioned_athena, tmp_path, monkeypatch):
    import asyncio

    monkeypatch.setattr(athena, "CONFIG_POLL_SECONDS", 0.05)
    client = await client_for(with_athena_agent(settings_for, versioned_athena, tmp_path))
    for _ in range(40):
        if client.app[athena.BRIDGE].config_version == "v1":
            break
        await asyncio.sleep(0.05)
    assert client.app[athena.BRIDGE].config_version == "v1"
