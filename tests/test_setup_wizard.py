"""The admin setup wizard's pages (welcome → account → brain → workspace → connections → tools → product → done),
Tools & MCP (mcp_store), Athena in your Claude, and the install guide."""

from __future__ import annotations

import importlib
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from athena.config import McpServerConfig
from athena.connectors.mcp import McpConnection
from athena.identity import CLI
from athena.mcp_store import McpStore
from athena.runtime import Athena
from athena.secretbox import SecretBox
from athena.web.app import create_app
from athena.web.setup_routes import install_plan

from conftest import FakeClient, make_config

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PW = "correct horse battery staple"
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _environment_restored():
    """The console writes secrets into os.environ (as a restart would read them from .env): undo that per test."""
    import os

    from athena.config import FILE_ENV

    saved, loaded = dict(os.environ), set(FILE_ENV)
    yield
    os.environ.clear()
    os.environ.update(saved)
    FILE_ENV.clear()
    FILE_ENV.update(loaded)


def fresh(tmp_path, monkeypatch, script=None, **features) -> Athena:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    monkeypatch.delenv("ATHENA_SETUP_MODEL_KEY", raising=False)
    cfg = make_config(tmp_path, features={"accounts": True, "setup_ui": True, **features}, reviewers=[])
    a = Athena(cfg, client=FakeClient(script or []))
    a.accounts.hasher = FAST
    return a


def signed_in(athena: Athena, email: str = "ada@example.com", role: str = "admin") -> TestClient:
    if athena.accounts.by_email(email) is None:
        athena.accounts.create(email=email, name=email.split("@")[0].title(), role=role, by=CLI, password=PW, must_change=False)
    c = TestClient(create_app(athena, run_loop=False))
    c.__enter__()
    assert c.post("/api/auth/login", json={"email": email, "password": PW}).status_code == 200
    return c


def csrf_of(page: str) -> str:
    return page.split('name="token" value="')[1].split('"')[0]


@pytest.fixture
def admin(tmp_path, monkeypatch):
    athena = fresh(tmp_path, monkeypatch, connector_store=True)
    c = signed_in(athena)
    c.athena = athena
    c.csrf = csrf_of(c.get("/setup/account").text)
    yield c
    c.__exit__(None, None, None)


# ----- welcome and your account -----------------------------------------------------------------


def test_welcome_before_and_after_the_first_admin(tmp_path, monkeypatch):
    athena = fresh(tmp_path, monkeypatch)
    with TestClient(create_app(athena, run_loop=False)) as c:
        page = c.get("/setup?token=wrong").text
        assert "Meet Athena." in page and "Needs the setup link" in page and "athena setup-token" in page
        assert 'href="/login"' in page and "Triage" in page and "Coordination" in page  # the ten hats
        for title in ("Your account", "Workspace &amp; people", "Connections", "Tools &amp; MCP", "First product"):
            assert title in page
        token = athena.setup.issue_token()
        page = c.get(f"/setup?token={token}").text
        assert "Setup link verified" in page and f'href="/setup/account?token={token}"' in page
        page = c.get(f"/setup/account?token={token}").text
        assert "Setup token accepted" in page and "••••••" + token[-4:] in page and "Who approves what" in page
        assert c.get("/setup/brain").status_code == 401  # every other step is for signed-in Admins


def test_first_admin_with_domains_and_two_factor(tmp_path, monkeypatch):
    from athena import totp

    athena = fresh(tmp_path, monkeypatch)
    with TestClient(create_app(athena, run_loop=False)) as c:
        token = athena.setup.issue_token()
        form = {"setup_token": token, "email": "ada@example.com", "name": "Ada", "password": PW, "confirm": PW, "totp": "on"}
        r = c.post("/setup/admin", data={**form, "allowed_domains": "acme.test"})
        assert r.status_code == 422 and "allowed domains" in r.text and athena.accounts.count() == 0
        r = c.post("/setup/admin", data={**form, "allowed_domains": "not a domain!"})
        assert r.status_code == 422 and "is not a domain" in r.text
        r = c.post("/setup/admin", data={**form, "allowed_domains": "example.com, acme.test"}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/setup/account?done=created&totp=1"
        assert athena.accounts.settings().allowed_email_domains == ["example.com", "acme.test"]
        page = c.get(r.headers["location"]).text
        assert "Your Admin account is ready" in page and 'action="/setup/account/totp/setup"' in page
        page = c.post("/setup/account/totp/setup", data={"token": csrf_of(page)}).text
        secret = re.search(r'id="totp-key">([A-Z2-7]+)<', page).group(1)
        r = c.post("/setup/account/totp/enable", data={"token": csrf_of(page), "code": "000000"}, follow_redirects=False)
        assert "error=" in r.headers["location"]
        r = c.post("/setup/account/totp/enable", data={"token": csrf_of(page), "code": totp.code_at(secret, totp.counter())},
                   follow_redirects=False)
        assert r.headers["location"] == "/setup/account?done=totp" and athena.accounts.by_email("ada@example.com").totp_enabled
        # Afterwards the step keeps the domains; the admin's own domain must stay allowed.
        r = c.post("/setup/account", data={"token": csrf_of(page), "allowed_domains": "acme.test"}, follow_redirects=False)
        assert "error=" in r.headers["location"]
        r = c.post("/setup/account", data={"token": csrf_of(page), "allowed_domains": ""}, follow_redirects=False)
        assert r.headers["location"] == "/setup/workspace" and athena.accounts.settings().allowed_email_domains == []


def test_setup_is_closed_when_a_yaml_admin_exists(tmp_path, monkeypatch):
    from athena.config import Reviewer
    from athena.setup import announce_token

    athena = fresh(tmp_path, monkeypatch)
    token = athena.setup.issue_token()  # a link from before the Admin was added to athena.yaml
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    cfg = make_config(tmp_path, features={"accounts": True, "setup_ui": True},
                      reviewers=[Reviewer(id="boss", max_level=5, role="admin", email="boss@example.com")])
    athena = Athena(cfg, client=FakeClient([]))  # a restart: the yaml Admin is copied in, without a password
    athena.accounts.hasher = FAST
    assert [u.id for u in athena.accounts.admins()] == ["boss"] and not athena.accounts.admins_with_password()
    assert announce_token(athena) is None and athena.db.kv_get("setup", "token") is None  # no new link, the old one burnt
    with TestClient(create_app(athena, run_loop=False)) as c:
        assert "Needs the setup link" not in c.get(f"/setup?token={token}").text
        r = c.post("/setup/admin", data={"setup_token": token, "email": "eve@example.com", "password": PW, "confirm": PW},
                   follow_redirects=False)
        assert r.status_code == 303 and "already" in r.headers["location"]
    assert athena.accounts.by_email("eve@example.com") is None
    # Even a link made after the Admin exists (`athena setup-token`) doesn't work.
    assert not athena.setup.token_ok(athena.setup.issue_token())


def test_the_setup_token_expires_after_a_day(tmp_path, monkeypatch):
    from datetime import timedelta

    from athena.db import now

    athena = fresh(tmp_path, monkeypatch)
    with TestClient(create_app(athena, run_loop=False)) as c:
        token = athena.setup.issue_token()
        assert athena.setup.token_ok(token)
        stored = athena.db.kv_get("setup", "token")
        athena.db.kv_set("setup", "token", {**stored, "at": (now() - timedelta(hours=23)).isoformat()})
        assert athena.setup.token_ok(token)
        athena.db.kv_set("setup", "token", {**stored, "at": (now() - timedelta(hours=25)).isoformat()})
        assert not athena.setup.token_ok(token)
        r = c.post("/setup/admin", data={"setup_token": token, "email": "ada@example.com", "password": PW, "confirm": PW})
        assert r.status_code == 403 and athena.accounts.count() == 0
        athena.db.kv_set("setup", "token", stored["hash"])  # an older install's token, stored without its time
        assert not athena.setup.token_ok(token)


def test_old_step_links_land_on_the_new_pages(admin):
    for old, new in (("model", "/setup/brain"), ("organization", "/setup/workspace"), ("users", "/setup/workspace"),
                     ("tools", "/setup/tools"), ("product", "/setup/product"), ("done", "/setup/done")):
        r = admin.get(f"/setup?step={old}", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == new
    r = admin.get("/setup?step=team_channel&type=telegram", follow_redirects=False)
    assert r.headers["location"] == "/setup/connections?type=telegram&which=team"


def test_api_setup_lists_the_five_steps(admin):
    """No AI step: each person connects their own AI; the team's AI is in Settings → Background."""
    data = admin.get("/api/setup").json()
    assert [s["id"] for s in data["steps"]] == ["account", "workspace", "connections", "tools", "product"]
    assert data["steps"][0]["state"] == "done" and data["next"] == "workspace" and data["next_href"] == "/setup/workspace"
    assert [p["id"] for p in data["steps"][2]["parts"]] == ["team_channel", "customer_channel"]
    assert all(s["href"] == f"/setup/{s['id']}" for s in data["steps"])


# ----- Team AI (Settings → Background) ---------------------------------------------------------


@pytest.fixture
def bg_admin(tmp_path, monkeypatch):
    athena = fresh(tmp_path, monkeypatch, connector_store=True, background_work=True)
    c = signed_in(athena)
    c.athena = athena
    c.csrf = csrf_of(c.get("/setup/account").text)
    yield c
    c.__exit__(None, None, None)


def test_team_ai_lives_in_background_and_the_old_step_goes_there(bg_admin):
    athena = bg_admin.athena
    r = bg_admin.get("/setup/brain", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/settings/background#team-ai"
    page = bg_admin.get("/settings/background").text
    grid = page[page.index('class="provider-grid team-grid"'):]
    grid = grid[:grid.index("</fieldset>")]
    assert ["OpenRouter" in grid, "Local or compatible" in grid, "Anthropic API" in grid, "No team AI" in grid] == [True] * 4
    assert sorted(("OpenRouter", "Local or compatible", "Anthropic API", "No team AI"), key=grid.index) == [
        "OpenRouter", "Local or compatible", "Anthropic API", "No team AI"]
    assert 'value="claude-code"' not in grid and 'value="codex"' not in grid  # each person's own, never the team's
    choice = page[page.index('name="personal__claude-code"'):]
    assert '<option value="on" selected' in choice[:choice.index("</select>")] and "Org key + budget" in page
    assert 'list="known-anthropic"' in page and 'name="api_key__anthropic"' in page and 'name="base_url"' in page
    r = bg_admin.post("/setup/model", data={"token": bg_admin.csrf, "provider": "openrouter",
                                            "api_key__openrouter": "sk-or-v1-0123456789abcdef"}, follow_redirects=False)
    assert r.headers["location"].startswith("/settings/background") and athena.config.model.provider == "openrouter"
    r = bg_admin.post("/setup/model", data={"token": bg_admin.csrf, "provider": "openai", "base_url": "http://localhost:11434/v1",
                                            "name__openai": "llama3.3"}, follow_redirects=False)
    assert athena.config.model.provider == "openai" and athena.config.model.name == "llama3.3"
    bg_admin.post("/setup/model", data={"token": bg_admin.csrf, "provider": "none"})
    assert athena.config.model.provider == "none" and not athena.brain.available
    r = bg_admin.post("/setup/model", data={"token": bg_admin.csrf, "provider": "codex"}, follow_redirects=False)
    assert "error=" in r.headers["location"] and athena.config.model.provider == "none"
    from athena import ai_connections

    bg_admin.post("/setup/model", data={"token": bg_admin.csrf, "personal_posted": "1", "personal__claude-code": "off",
                                        "personal__codex": "on", "personal__antigravity": "hidden"})
    assert ai_connections.allowed(athena.db) == ["codex", "antigravity"] and ai_connections.listed(athena.db) == ["codex"]
    r = bg_admin.post("/setup/model", data={"token": bg_admin.csrf, "personal_posted": "1", "personal__codex": "maybe"}, follow_redirects=False)
    assert "error=" in r.headers["location"] and ai_connections.listed(athena.db) == ["codex"]


def test_without_background_work_the_team_model_is_in_configuration(admin):
    r = admin.get("/setup/brain", follow_redirects=False)
    assert r.headers["location"] == "/settings/config?s=model"


def test_team_ai_test_call(bg_admin, monkeypatch):
    from athena.brain import BrainUnavailable

    athena = bg_admin.athena

    def down() -> None:
        raise BrainUnavailable("no API key: set ANTHROPIC_API_KEY")

    monkeypatch.setattr(athena.brain.provider, "check", down)
    r = bg_admin.post("/setup/brain/test", data={"token": bg_admin.csrf}, follow_redirects=False)
    assert r.headers["location"] == "/settings/background#team-ai"
    result = athena.setup.model_test()
    assert result is None or result["ok"] is False


def test_background_modes_still_save(bg_admin):
    athena = bg_admin.athena
    r = bg_admin.post("/setup/model", data={"token": bg_admin.csrf, "provider": "none", "mode": "org_api_key"}, follow_redirects=False)
    assert "monthly+budget" in r.headers["location"].replace("%20", "+")
    bg_admin.post("/setup/model", data={"token": bg_admin.csrf, "provider": "none", "mode": "org_api_key",
                                        "monthly_token_budget": "2,000,000", "pause_when_over": "on"})
    s = athena.background.settings()
    assert (s.mode, s.monthly_token_budget, s.pause_when_over) == ("org_api_key", 2_000_000, True)


# ----- workspace and people ----------------------------------------------------------------------


def test_workspace_org_time_zone_and_approval_defaults(admin):
    athena = admin.athena
    page = admin.get("/setup/workspace").text
    assert "How far Athena goes alone" in page and 'name="templated_on_own"' in page and "Add a second Admin" in page
    [ack] = re.findall(r'<input[^>]*name="auto_acknowledge"[^>]*>', page)
    assert "checked" not in ack and "Off unless you turn it on" in page  # issue #51: a person opts in
    r = admin.post("/setup/organization", data={"token": admin.csrf, "organization_name": "weDevs", "team_name": "Night Owls",
                                                "timezone": "Mars/Olympus", "approvals": "1"}, follow_redirects=False)
    assert "isn%27t%20a%20time%20zone" in r.headers["location"]
    r = admin.post("/setup/organization", data={"token": admin.csrf, "organization_name": "weDevs", "team_name": "Night Owls",
                                                "timezone": "Asia/Dhaka", "approvals": "1", "auto_acknowledge": "on"},
                   follow_redirects=False)
    assert r.headers["location"] == "/setup/connections"
    assert athena.config.timezone == "Asia/Dhaka" and athena.config.policy.team_name == "Night Owls"
    assert athena.config.policy.auto_allowed_up_to == 1 and athena.policy.needs_human(2) and athena.config.policy.auto_acknowledge
    assert athena.setup.state()["organization"] == "done" and athena.setup.state()["users"] == "skipped"
    # Saved again (the bug was: once applied, the wizard's own values looked "set in athena.yaml").
    admin.post("/setup/organization", data={"token": admin.csrf, "organization_name": "weDevs Inc", "team_name": "Night Owls",
                                            "timezone": "Asia/Dhaka", "approvals": "1", "templated_on_own": "on"})
    assert athena.config.organization_name == "weDevs Inc" and not athena.policy.needs_human(2)
    assert not athena.config.policy.auto_acknowledge
    page = admin.get("/setup/workspace").text
    assert "— Night Owls" in page and "weDevs Inc · 1 person" in page
    # A restart applies them again.
    from athena.config import Config

    again = Athena(Config.model_validate(athena.config.model_dump(exclude_unset=True) | {"timezone": "UTC"}), client=FakeClient([]))
    assert again.config.policy.auto_allowed_up_to == 2


def test_approval_defaults_athena_yaml_sets_stay_there(tmp_path, monkeypatch):
    athena = fresh(tmp_path, monkeypatch)
    athena.config.policy.auto_allowed_up_to = 0  # as when athena.yaml has policy.auto_allowed_up_to
    c = signed_in(athena)
    try:
        page = c.get("/setup/workspace").text
        assert 'name="templated_on_own"' not in page and "Set in athena.yaml" in page
        c.post("/setup/organization", data={"token": csrf_of(page), "organization_name": "X", "team_name": "Y", "approvals": "1",
                                            "templated_on_own": "on"})
        assert athena.config.policy.auto_allowed_up_to == 0
    finally:
        c.__exit__(None, None, None)


def test_invite_many_people_passwords_once_and_apart_from_the_link(admin):
    athena = admin.athena
    r = admin.post("/setup/users", data={"token": admin.csrf, "emails": "sam@example.com, priya@example.com\nnot-an-email",
                                         "role": "engineer"})
    assert r.status_code == 200 and "2 accounts created" in r.text and "not-an-email" in r.text and "valid email" in r.text
    sam, priya = athena.accounts.by_email("sam@example.com"), athena.accounts.by_email("priya@example.com")
    assert sam.must_change_password and priya.role == "engineer" and athena.setup.state()["users"] == "done"
    passwords = re.findall(r'<code class="secret" id="pw-\d">([^<]+)</code>', r.text)
    assert len(passwords) == 2 and all(r.text.count(pw) == 1 for pw in passwords)
    copies = re.findall(r'data-copy="([^"]*)"', r.text)
    assert "http://127.0.0.1:8088/" in copies and not any(pw in c for pw in passwords for c in copies)
    assert "data-copy-from=\"#pw-1\"" in r.text
    page = admin.get("/setup/workspace").text
    assert "waiting for first sign-in" in page and "password made 0 h ago" in page
    assert "Add a second Admin" in page
    admin.post("/setup/users", data={"token": admin.csrf, "emails": "kim@example.com", "role": "admin"})
    assert "Add a second Admin" not in admin.get("/setup/workspace").text
    r = admin.post("/setup/users", data={"token": admin.csrf, "emails": "  "})
    assert r.status_code == 422 and "at least one work email" in r.text


# ----- connections, product, skip and done -------------------------------------------------------------


def test_connections_show_what_is_set_up_and_hand_off_to_the_hub(admin):
    import asyncio

    athena = admin.athena
    page = admin.get("/setup/connections").text
    assert "Not yet" in page and "Open Connections" in page  # the Connections hub is part of the console
    athena.connector_store.create(type="chat_webhook", name="team-hook", settings={"url": "https://hooks.example/T/B/xyz123456"}, by="ada")
    asyncio.run(athena.reload_connector("team-hook"))
    page = admin.get("/setup/connections").text
    assert "Connected" in page and 'href="/settings/connections"' in page and "Open Connections" in page
    assert athena.setup.state()["team_channel"] == "done" and "customer_channel" not in athena.setup.state()
    r = admin.post("/setup/skip/connections", data={"token": admin.csrf}, follow_redirects=False)
    assert r.headers["location"] == "/setup/tools"
    assert athena.setup.state()["customer_channel"] == "skipped" and athena.setup.state()["team_channel"] == "done"


def test_product_step_inline_or_hand_off(admin):
    athena = admin.athena
    page = admin.get("/setup/product").text
    assert 'href="/projects/new?setup=1"' in page  # the full add-a-product flow is part of the console
    r = admin.post("/setup/product", data={"token": admin.csrf, "name": "Klasio", "website": "https://klasio.example"},
                   follow_redirects=False)
    assert r.headers["location"] == "/setup/done" and athena.setup.state()["product"] == "done"
    assert athena.products.resolve("Klasio").settings["sources"] == {"website": "https://klasio.example"}
    page = admin.get("/setup/product").text
    assert 'href="/projects/new?setup=1"' in page and "Add another product" in page and "Klasio" in page


def test_a_product_made_elsewhere_counts(admin):
    admin.athena.products.sync(["Dokan"])
    admin.get("/setup/product")
    assert admin.athena.setup.state()["product"] == "done"


def test_skip_never_undoes_done_and_account_cannot_be_skipped(admin):
    athena = admin.athena
    athena.setup.mark("users")
    admin.post("/setup/skip/workspace", data={"token": admin.csrf})
    assert athena.setup.state()["users"] == "done" and athena.setup.state()["organization"] == "skipped"
    assert admin.post("/setup/skip/account", data={"token": admin.csrf}).status_code == 404
    assert admin.post("/setup/skip/nope", data={"token": admin.csrf}).status_code == 404


def test_done_page_and_finishing(admin):
    athena = admin.athena
    page = admin.get("/setup/done").text
    assert "Almost there." in page and "Finish the remaining steps" in page
    for step in ("brain", "workspace", "connections", "tools", "product"):
        admin.post(f"/setup/skip/{step}", data={"token": admin.csrf})
    assert athena.setup.complete()
    page = admin.get("/setup/done").text
    assert "Athena is set up." in page and 'href="/"' in page and "Finish the remaining steps" not in page
    assert "Athena is set up." in admin.get("/setup").text


def test_setup_pages_are_for_admins(admin):
    athena = admin.athena
    athena.accounts.create(email="kim@example.com", role="engineer", by=CLI, password=PW, must_change=False)
    with TestClient(create_app(athena, run_loop=False)) as lead:
        lead.post("/api/auth/login", json={"email": "kim@example.com", "password": PW})
        for url in ("/setup/brain", "/setup/workspace", "/setup/tools", "/setup/tools/claude", "/setup/install", "/setup/done"):
            assert lead.get(url).status_code == 403, url
        assert lead.post("/setup/tools/check", data={"token": "x"}).status_code == 403


# ----- tools and MCP ------------------------------------------------------------------------------------


def schema() -> dict:
    return {"type": "object", "properties": {}}


FAKE_TOOLS = [
    SimpleNamespace(name="site_status", description="Is the site up", input_schema=schema(),
                    annotations=SimpleNamespace(readOnlyHint=True, destructiveHint=False)),
    SimpleNamespace(name="purge_cache", description="Clear the page cache", input_schema=schema(), annotations=None),
    SimpleNamespace(name="delete_site", description="Delete a site", input_schema=schema(),
                    annotations=SimpleNamespace(readOnlyHint=False, destructiveHint=True)),
]


@pytest.fixture
def fake_mcp(monkeypatch):
    seen: list[tuple[str | None, dict]] = []

    async def fake_open(self, timeout: float = 30.0) -> None:
        seen.append((self.cfg.url, dict(self.cfg.headers)))
        if "down" in (self.cfg.url or ""):
            raise RuntimeError(f"MCP server '{self.cfg.name}' failed to start: connection refused")
        self.tools = list(FAKE_TOOLS)

    monkeypatch.setattr(McpConnection, "open", fake_open)
    return seen


def test_add_review_edit_and_remove_an_mcp_server(admin, fake_mcp, tmp_path):
    athena = admin.athena
    secret = "Bearer sekret-token-123456"
    r = admin.post("/setup/tools/check", data={"token": admin.csrf, "name": "hosting", "url": "https://mcp.example.com/mcp",
                                               "authorization": secret, "level": "3"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/setup/tools?review=1")
    assert fake_mcp[-1] == ("https://mcp.example.com/mcp", {"Authorization": secret})
    assert athena.config.mcp_servers == [] and "sekret" not in json.dumps(athena.db.kv_get("mcp", "pending:" + athena.accounts.by_email("ada@example.com").id))
    page = admin.get("/setup/tools?review=1").text
    assert "Found 3 tools on hosting" in page and "sekret" not in page and "Authorization header encrypted" in page
    assert 'name="level:site_status" value="1" form="add-form" checked' in page  # read-only: low
    assert 'name="level:purge_cache" value="3" form="add-form" checked' in page  # no hint: the server's default
    assert 'name="level:delete_site" value="5" form="add-form" checked' in page  # destructive: two people
    assert "3 of 3 allowed · 1 need a reviewer · 1 need two people" in page
    r = admin.post("/setup/tools/add", data={"token": admin.csrf, "opened": opened(page), "allow": ["site_status", "purge_cache"],
                                             "level:site_status": "1", "level:purge_cache": "2", "level:delete_site": "5"}, follow_redirects=False)
    assert r.headers["location"] == "/setup/tools?done=added%3Ahosting"
    stored = athena.setup.mcp.get("hosting")
    assert stored["allow"] == ["site_status", "purge_cache"] and stored["levels"]["purge_cache"] == 2
    assert "sekret" not in json.dumps(athena.db.kv_get("mcp", "servers")) and athena.setup.state()["tools"] == "done"
    assert [m.name for m in athena.config.mcp_servers] == ["hosting"] and athena.config.mcp_servers[0].headers["Authorization"] == secret
    tools = {n: t.level for n, t in athena.toolbox.tools.items() if t.source == "mcp:hosting"}
    assert tools == {"mcp__hosting__site_status": 1, "mcp__hosting__purge_cache": 2}
    page = admin.get("/setup/tools").text
    assert "hosting" in page and "Running" in page and "2 of 3 tools" in page and "sekret" not in page
    assert "1 server · 2 tools" in page  # the step list's summary
    # A restart starts it again from the database, header decrypted.
    again = Athena(make_config(tmp_path, features=dict(athena.config.features), reviewers=[]), client=FakeClient([]))
    assert [(m.name, m.headers) for m in again.config.mcp_servers] == [("hosting", {"Authorization": secret})]
    # Edit its tools: only delete_site, at L5.
    page = admin.get("/setup/tools?server=hosting").text
    r = admin.post("/setup/tools/hosting/tools", data={"token": admin.csrf, "opened": opened(page), "allow": ["delete_site"],
                                                       "level:delete_site": "5",
                                                       "level:site_status": "1"}, follow_redirects=False)
    assert r.headers["location"] == "/setup/tools?done=saved%3Ahosting"
    assert {n: t.level for n, t in athena.toolbox.tools.items() if t.source == "mcp:hosting"} == {"mcp__hosting__delete_site": 5}
    page = admin.get("/setup/tools?server=hosting").text
    assert "1 of 3 allowed · 0 need a reviewer · 1 need two people" in page and "Remove hosting" in page
    # Remove it.
    admin.post("/setup/tools/hosting/remove", data={"token": admin.csrf})
    assert athena.setup.mcp.list() == [] and athena.config.mcp_servers == []
    assert not any(t.source == "mcp:hosting" for t in athena.toolbox.tools.values())


def opened(page: str) -> str:
    """The tool table's mark of what was saved when the page was opened."""
    return re.search(r'name="opened" value="(\w+)"', page).group(1)


def find_tools(c, name="hosting") -> None:
    r = c.post("/setup/tools/check", data={"token": c.csrf, "name": name, "url": "https://mcp.example.com/mcp", "level": "3"},
               follow_redirects=False)
    assert r.status_code == 303, r.text


def test_the_buttons_come_before_a_long_tool_list(admin, fake_mcp):
    find_tools(admin)
    page = admin.get("/setup/tools?review=1").text
    assert page.index("tools-bar") < page.index("Add server</button>") < page.index("tool-list") and page.count("Add server</button>") == 1
    admin.post("/setup/tools/add", data={"token": admin.csrf, "opened": opened(page), "allow": ["site_status"]})
    page = admin.get("/setup/tools?server=hosting").text
    assert page.index("Save tools</button>") < page.index("tool-list") and page.count("Save tools</button>") == 1


def test_mcp_server_refusals(admin, fake_mcp):
    athena = admin.athena
    form = {"token": admin.csrf, "name": "hosting", "url": "https://mcp.example.com/mcp", "level": "3"}
    for change, words in (({"name": "Bad Name"}, "lowercase letters"), ({"url": "ftp://x"}, "starts with https"),
                          ({"url": "https://down.example/mcp"}, "couldn&#39;t list its tools")):
        r = admin.post("/setup/tools/check", data={**form, **change})
        assert r.status_code == 422 and words in r.text, words
    athena.config.mcp_servers.append(McpServerConfig(name="hosting", command="/nonexistent/hosting-mcp"))  # one from athena.yaml
    r = admin.post("/setup/tools/check", data=form)
    assert r.status_code == 422 and "already an MCP server named hosting" in r.text
    r = admin.post("/setup/tools/hosting/remove", data={"token": admin.csrf}, follow_redirects=False)
    assert "athena.yaml" in r.headers["location"].replace("%20", " ") and athena.config.mcp_servers
    assert "set in athena.yaml" in admin.get("/setup/tools").text
    r = admin.post("/setup/tools/add", data={"token": admin.csrf}, follow_redirects=False)
    assert "expired" in r.headers["location"]


def test_command_servers_get_an_athena_yaml_snippet(admin):
    page = admin.get("/setup/tools?runs=command&name=Hosting&command=npx&args=-y+%40acme%2Fhosting-mcp&level=4").text
    assert "mcp_servers:" in page and "- name: hosting" in page and "command: &#34;npx&#34;" in page
    assert "args: [&#34;-y&#34;, &#34;@acme/hosting-mcp&#34;]" in page and "level: 4" in page
    assert admin.get("/setup/tools?preset=github").text.count("https://api.githubcopilot.com/mcp/") == 1


def test_per_tool_levels_in_the_mcp_bridge():
    conn = McpConnection(McpServerConfig(name="crm", url="https://x", level=3, allow=["a", "b"], levels={"a": 0}))
    conn.tools = [SimpleNamespace(name=n, description=n, input_schema=schema()) for n in ("a", "b", "c")]
    assert {t.name: t.level for t in conn.as_tools()} == {"mcp__crm__a": 0, "mcp__crm__b": 3}


def test_mcp_headers_rotate_with_the_server_key(tmp_path):
    from athena.db import Database

    db = Database(f"sqlite:///{tmp_path / 'a.db'}")
    db.create_all()
    old, new = "o" * 40, "n" * 40
    McpStore(db, SecretBox([old]), "t").add(McpServerConfig(name="crm", url="https://x", headers={"Authorization": "Bearer abcdefgh1234"}),
                                            by="ada", taken=set())
    assert McpStore(db, SecretBox([new]), "t").configs() == []  # can't be read: skipped, never a crash
    assert McpStore(db, SecretBox([new, old]), "t").rotate_key() == 1
    assert McpStore(db, SecretBox([new]), "t").configs()[0].headers == {"Authorization": "Bearer abcdefgh1234"}


# ----- Athena in your Claude -------------------------------------------------------------------------------


def test_bring_your_own_claude_page(tmp_path, monkeypatch):
    athena = fresh(tmp_path, monkeypatch, remote_mcp=True)
    c = signed_in(athena)
    try:
        page = c.get("/setup/tools/claude").text
        assert "claude mcp add --transport http athena http://127.0.0.1:8088/mcp" in page and "remote MCP server is off" not in page
        assert "Your connected apps" in page and "What each engineer sees when they connect" in page
        page = c.get("/setup/tools/claude?client=codex").text
        assert "codex mcp add athena --url http://127.0.0.1:8088/mcp" in page and "codex mcp login athena" in page
        page = c.get("/setup/tools/claude?client=cursor").text
        assert "&#34;mcpServers&#34;: {&#34;athena&#34;: {&#34;url&#34;: &#34;http://127.0.0.1:8088/mcp&#34;}}" in page
    finally:
        c.__exit__(None, None, None)


def test_bring_your_own_claude_says_how_to_turn_it_on(admin):
    page = admin.get("/setup/tools/claude").text
    assert "remote MCP server is off" in page and "remote_mcp: true" in page and "Your connected apps" not in page


# ----- install ------------------------------------------------------------------------------------------------


def test_install_plan_uses_only_documented_flags():
    script = (ROOT / "install.sh").read_text()
    plan = install_plan({"where": "server", "set": "1", "domain": "athena.example.com", "admin_email": "you@example.com",
                         "db": "sqlite", "n8n": "on", "kuma": "on", "build": "on"})
    cmd = plan["lines"][-1][0]
    assert cmd == "./install.sh --domain athena.example.com --admin-email you@example.com --sqlite --with n8n,uptime-kuma --build-webui"
    assert all(f"{flag})" in script for flag in re.findall(r"--[a-z-]+", cmd))
    assert plan["profiles"] == ["core", "https", "n8n", "uptime-kuma"] and plan["public_url"] == "https://athena.example.com"
    plain = install_plan({})
    assert plain["lines"][-1][0] == "./install.sh" and plain["profiles"] == ["core", "postgres"]
    bad = install_plan({"where": "server", "domain": "not a domain!", "admin_email": "nope"})
    assert bad["bad_domain"] and bad["bad_email"] and bad["lines"][-1][0] == "./install.sh"
    laptop = install_plan({"where": "laptop"})
    assert [cmd for cmd, _ in laptop["lines"]][1:] == ["pipx install --editable .", "athena init", "athena demo", "athena serve"]
    docker = install_plan({"where": "docker", "set": "1", "n8n": "on"})
    assert "docker compose up -d --build" in docker["script"] and docker["profiles"] == ["postgres", "n8n"]
    assert "setup_ui: true" in script  # install.sh turns on the wizard it points people at


def test_install_page(admin):
    page = admin.get("/setup/install?where=server&set=1&domain=athena.example.com&kuma=on").text
    assert "./install.sh --domain athena.example.com --with uptime-kuma" in page and 'data-autosubmit' in page
    assert "Keep a copy of ATHENA_SECRET_KEY" in page and "docker compose exec athena athena setup-token" in page
    assert "ssh -L 8088:127.0.0.1:8088" in page
    page = admin.get("/setup/install?where=laptop").text
    assert "athena init" in page and "setup_ui: true" in page and "grep ATHENA_SECRET_KEY ~/.athena/.env" in page
    nav = admin.get("/settings/health").text
    assert 'href="/setup/install"' in nav  # Settings → For developers → Install


# ----- the migration --------------------------------------------------------------------------------------


def test_installs_that_finished_setup_skip_the_new_tools_step(tmp_path):
    from athena.db import Database

    migration = importlib.import_module("athena.migrations.0560_setup_tools_step")
    db = Database(f"sqlite:///{tmp_path / 'a.db'}")
    db.create_all()
    finished = {k: "done" for k in migration.BEFORE}
    db.kv_set("setup", "state", finished)
    migration.upgrade(db.engine)
    assert db.kv_get("setup", "state") == {**finished, "tools": "skipped"}
    db.kv_set("setup", "state", {"admin": "done"})
    migration.upgrade(db.engine)
    assert db.kv_get("setup", "state") == {"admin": "done"}
