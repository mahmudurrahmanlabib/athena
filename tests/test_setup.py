"""First-run setup, Test connection and the Health page (PRD R1)."""

from __future__ import annotations

import asyncio
import json
import os

import httpx
import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from athena.config import Config, ConnectorConfig
from athena.connectors.base import Connector, ConnectorContext, register
from athena.connectors.chatwoot import Chatwoot
from athena.connectors.freescout import FreeScout
from athena.connectors.github import GitHub
from athena.connectors.telegram import Telegram
from athena.runtime import Athena
from athena.web.app import create_app

from conftest import FakeClient, make_config

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PW = "correct horse battery staple"


@register
class BrokenFeed(Connector):
    type = "broken_feed"
    capabilities = frozenset({"intake"})

    async def poll(self) -> list:
        raise RuntimeError("feed host said 503")


@pytest.fixture(autouse=True)
def _environment_restored():
    """The console writes secrets into os.environ (as a restart would read them from .env): undo that per test."""
    from athena.config import FILE_ENV

    saved, loaded = dict(os.environ), set(FILE_ENV)
    yield
    os.environ.clear()
    os.environ.update(saved)
    FILE_ENV.clear()
    FILE_ENV.update(loaded)


def fresh(tmp_path, monkeypatch, **features) -> Athena:
    """A new install: accounts and setup on, no reviewers in athena.yaml, so no Admin yet."""
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    monkeypatch.delenv("ATHENA_SETUP_MODEL_KEY", raising=False)
    cfg = make_config(tmp_path, features={"accounts": True, "setup_ui": True, **features}, reviewers=[])
    a = Athena(cfg, client=FakeClient([]))
    a.accounts.hasher = FAST
    return a


def csrf_of(page: str) -> str:
    return page.split('name="token" value="')[1].split('"')[0]


def test_first_run_needs_the_setup_token_and_makes_an_admin(tmp_path, monkeypatch):
    athena = fresh(tmp_path, monkeypatch)
    with TestClient(create_app(athena, run_loop=False)) as c:
        token = athena.setup.issue_token()  # what the log printed at startup
        page = c.get(f"/setup?token={token}")  # the welcome page, with the link to step one
        assert page.status_code == 200 and "Setup link verified" in page.text and f"/setup/account?token={token}" in page.text
        page = c.get(f"/setup/account?token={token}")
        assert page.status_code == 200 and f'value="{token}"' in page.text and "Create Admin" in page.text
        r = c.post("/setup/admin", data={"setup_token": "guess", "email": "ada@example.com", "password": PW, "confirm": PW})
        assert r.status_code == 403 and athena.accounts.count() == 0
        r = c.post("/setup/admin", data={"setup_token": token, "email": "ada@example.com", "password": "short", "confirm": "short"})
        assert r.status_code == 422 and "12 characters" in r.text
        r = c.post("/setup/admin", data={"setup_token": token, "email": "ada@example.com", "name": "Ada", "password": PW,
                                         "confirm": PW}, follow_redirects=False)
        assert r.status_code == 303 and "athena_session=" in r.headers["set-cookie"]
        ada = athena.accounts.by_email("ada@example.com")
        assert ada.role == "admin" and not ada.must_change_password and athena.setup.state()["admin"] == "done"
        assert c.get("/setup").status_code == 200  # signed in by the step
        c.cookies.clear()
        # The token is spent, and the step refuses once an Admin exists.
        r = c.post("/setup/admin", data={"setup_token": token, "email": "eve@example.com", "password": PW, "confirm": PW},
                   follow_redirects=False)
        assert r.status_code == 303 and athena.accounts.by_email("eve@example.com") is None
        assert c.get("/setup").status_code == 401  # now it's for signed-in Admins


def admin_client(athena: Athena) -> TestClient:
    user, temp = athena.accounts.create(email="ada@example.com", role="admin", by="test", password=PW, must_change=False)
    c = TestClient(create_app(athena, run_loop=False))
    c.__enter__()
    assert c.post("/api/auth/login", json={"email": "ada@example.com", "password": PW}).status_code == 200
    return c


def test_model_and_organization_steps(tmp_path, monkeypatch):
    athena = fresh(tmp_path, monkeypatch)
    c = admin_client(athena)
    try:
        token = csrf_of(c.get("/setup?step=model").text)
        r = c.post("/setup/model", data={"token": token, "provider": "openrouter", "name": ""})
        assert "needs an API key" in r.text
        c.post("/setup/model", data={"token": token, "provider": "openrouter", "name__openrouter": "anthropic/claude-sonnet-5.5",
                                     "api_key__openrouter": "sk-or-v1-0123456789abcdef"})
        # The model is the console's override of athena.yaml; its key is in the .env beside it, never in YAML.
        override, env = (tmp_path / "athena.override.yaml").read_text(), (tmp_path / ".env").read_text()
        assert "provider: openrouter" in override and "0123456789abcdef" not in override
        assert "ATHENA_CFG_MODEL_OPENROUTER_API_KEY=sk-or-v1-0123456789abcdef" in env
        assert athena.db.kv_get("setup", "model") is None
        assert athena.config.model.provider == "openrouter" and "openrouter" in athena.brain.describe().lower()
        # Leaving the key empty keeps it.
        c.post("/setup/model", data={"token": token, "provider": "openrouter", "name__openrouter": "x/y"})
        assert athena.config.model.name == "x/y" and athena.config.model.api_key_env == "ATHENA_CFG_MODEL_OPENROUTER_API_KEY"
        c.post("/setup/organization", data={"token": token, "organization_name": "weDevs", "team_name": "Night Owls"})
        assert athena.config.organization_name == "weDevs" and athena.config.policy.team_name == "Night Owls"
        # A restart applies them again.
        again = Athena(Config.model_validate(athena.config.model_dump(exclude_unset=True)), client=FakeClient([]))
        assert again.config.organization_name == "weDevs" and again.config.model.provider == "openrouter"
    finally:
        c.__exit__(None, None, None)


def test_what_athena_yaml_sets_stays_there(tmp_path, monkeypatch):
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    cfg = Config.model_validate({"organization_id": "t", "data_dir": str(tmp_path), "organization_name": "Acme",
                                 "model": {"provider": "anthropic"}, "features": {"accounts": True, "setup_ui": True},
                                 "proactive": {"daily_briefing_hour": None}})
    athena = Athena(cfg, client=FakeClient([]))
    with pytest.raises(ValueError, match="athena.yaml"):
        athena.setup.save_model(provider="openrouter", api_key="x" * 20, by="ada")
    with pytest.raises(ValueError, match="athena.yaml"):
        athena.setup.save_org(organization_name="Other", team_name="", by="ada")


def test_people_channels_and_product_steps(tmp_path, monkeypatch):
    athena = fresh(tmp_path, monkeypatch, connector_store=True)
    c = admin_client(athena)
    try:
        token = csrf_of(c.get("/setup?step=users").text)
        r = c.post("/setup/users", data={"token": token, "email": "sam@example.com", "name": "Sam", "role": "engineer"})
        assert r.status_code == 200 and "shown once" in r.text and athena.accounts.by_email("sam@example.com").must_change_password
        c.post("/setup/skip/users", data={"token": token})
        page = c.get("/setup?step=team_channel&type=chat_webhook").text
        assert 'name="url"' in page and 'type="password" name="url"' in page  # a webhook URL is a credential
        r = c.post("/setup/channel/team", data={"token": token, "type": "chat_webhook", "name": "team-hook",
                                                "url": "https://hooks.slack.example/T000/B000/secretsecret"})
        assert r.status_code == 200 and "only be checked by posting" in r.text
        assert athena.connectors.get("team-hook") is not None and athena.setup.state()["team_channel"] == "done"
        stored = athena.connector_store.get("team-hook")
        assert stored.record.settings == {} and stored.secrets["url"].endswith("secretsecret")
        r = c.post("/setup/channel/customer", data={"token": token, "type": "freescout", "url": "https://help.example.com"})
        assert "API key is required" in r.text
        c.post("/setup/skip/customer_channel", data={"token": token})
        c.post("/setup/product", data={"token": token, "name": "Klasio", "website": "https://klasio.example", "docs": "https://docs.klasio.example"})
        product = athena.products.resolve("Klasio")
        assert product.settings["sources"] == {"website": "https://klasio.example", "docs": "https://docs.klasio.example"}
        assert not athena.setup.complete() and athena.setup.next_step() == "organization"
        for step in ("organization", "tools"):
            c.post(f"/setup/skip/{step}", data={"token": token})
        assert athena.setup.complete()
        assert "is set up" in c.get("/setup").text and "Continue setup" not in c.get("/").text
    finally:
        c.__exit__(None, None, None)


def test_unfinished_setup_shows_a_banner_to_admins(tmp_path, monkeypatch):
    athena = fresh(tmp_path, monkeypatch)
    c = admin_client(athena)
    try:
        assert "Continue setup" in c.get("/").text
        assert c.get("/api/setup").json()["next"] == "account"
        c.get("/setup")  # an Admin made outside the wizard counts as step one
        assert c.get("/api/setup").json()["next"] == "workspace"  # no AI step: people connect their own
    finally:
        c.__exit__(None, None, None)


# ----- Health and Test connection ---------------------------------------------------------


def test_health_page_and_api(tmp_path, monkeypatch):
    athena = fresh(tmp_path, monkeypatch)
    athena.connectors.add(BrokenFeed("feedy", {}, athena.ctx))
    asyncio.run(athena.poll_connectors(force=True))
    c = admin_client(athena)
    try:
        details = c.get("/api/health/details").json()
        texts = [x["text"] for x in details["checks"]]
        assert any("feedy: last poll failed" in t and "503" in t for t in texts)
        assert any("trusted_proxies" in t for t in texts) and details["checks"][0]["level"] == "bad"
        feedy = next(x for x in details["connectors"] if x["name"] == "feedy")
        assert feedy["last_poll"]["ok"] is False and feedy["polls"]
        r = c.post("/api/connectors/desk/test", json={})
        assert r.status_code == 200 and r.json()["ok"] is None and "no connection test" in r.json()["summary"]
        assert c.post("/api/connectors/nope/test", json={}).status_code == 404
        page = c.get("/settings/health")
        assert page.status_code == 200 and "feedy" in page.text and "no connection test" in page.text
        token = csrf_of(page.text)
        assert c.post("/settings/health/test/desk", data={"token": token}).status_code == 200
    finally:
        c.__exit__(None, None, None)
    athena.accounts.create(email="kim@example.com", role="engineer", by="ada", password=PW, must_change=False)
    with TestClient(create_app(athena, run_loop=False)) as eng:  # Engineers have no Health (round 8)
        eng.post("/api/auth/login", json={"email": "kim@example.com", "password": PW})
        assert eng.get("/settings/health").status_code == 403 and eng.get("/api/health/details").status_code == 403
    athena.accounts.create(email="vee@example.com", role="viewer", by="ada", password=PW, must_change=False)
    with TestClient(create_app(athena, run_loop=False)) as viewer:  # Viewers look, never act
        viewer.post("/api/auth/login", json={"email": "vee@example.com", "password": PW})
        assert viewer.get("/settings/health").status_code == 200
        r = viewer.post("/settings/health/test/desk", data={"token": csrf_of(viewer.get("/settings/health").text)})
        assert r.status_code == 403 and r.json()["detail"] == "Viewers can look but not change anything"


def ctx(tmp_path) -> ConnectorContext:
    return ConnectorContext(db=None, config=make_config(tmp_path))  # type: ignore[arg-type]


def with_api(conn: Connector, handler) -> Connector:
    conn._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return conn


def test_steps_athena_yaml_manages_count_as_done(tmp_path, monkeypatch):
    athena = fresh(tmp_path, monkeypatch)
    athena.config.model_fields_set.add("model")  # as when athena.yaml has a model: section
    c = admin_client(athena)
    try:
        token = csrf_of(c.get("/setup/account").text)
        for step in ("organization", "users"):
            c.post(f"/setup/skip/{step}", data={"token": token})
        state = athena.setup.state()
        assert {k: state[k] for k in ("organization", "users")} == {"organization": "skipped", "users": "skipped"}
    finally:
        c.__exit__(None, None, None)


def test_webwatch_without_pages_is_not_a_failure(tmp_path):
    from athena.connectors.webwatch import WebWatch

    result = asyncio.run(WebWatch("webwatch", {}, ctx(tmp_path)).test())
    assert result.ok is None and "no pages to watch yet" in result.summary


def test_connection_tests_per_type(tmp_path):
    def telegram(r: httpx.Request) -> httpx.Response:
        if r.url.path.endswith("/getMe"):
            return httpx.Response(200, json={"ok": True, "result": {"username": "athena_bot"}})
        ok = r.url.params.get("chat_id") == "-100"
        return httpx.Response(200 if ok else 400, json={"ok": ok})

    tg = with_api(Telegram("tg", {"bot_token": "123:abc", "team_chat_ids": [-100]}, ctx(tmp_path)), telegram)
    result = asyncio.run(tg.test())
    assert result.ok and "@athena_bot" in result.summary and result.checked_at
    tg = with_api(Telegram("tg", {"bot_token": "123:abc", "team_chat_ids": [-100, -200]}, ctx(tmp_path)), telegram)
    assert asyncio.run(tg.test()).ok is False

    fs = with_api(FreeScout("fs", {"url": "https://help.example.com", "api_key": "k", "mailbox_id": 2, "user_id": 1}, ctx(tmp_path)),
                  lambda r: httpx.Response(200, json={"_embedded": {"mailboxes": [{"id": 1, "name": "Sales"}]}}))
    assert "mailbox 2 isn't visible" in asyncio.run(fs.test()).summary
    fs = with_api(FreeScout("fs", {"url": "https://help.example.com", "api_key": "bad"}, ctx(tmp_path)), lambda r: httpx.Response(401))
    assert asyncio.run(fs.test()).summary == "the credentials were refused (401)"

    cw = with_api(Chatwoot("cw", {"url": "https://cw.example.com", "account_id": 1, "api_token": "t", "inbox_ids": [3]}, ctx(tmp_path)),
                  lambda r: httpx.Response(200, json={"payload": [{"id": 3, "name": "Email"}]}))
    assert asyncio.run(cw.test()).ok

    gh = with_api(GitHub("gh", {"repo": "acme/app", "token": "ghp_x"}, ctx(tmp_path)),
                  lambda r: httpx.Response(200, json={"full_name": "acme/app", "permissions": {"pull": True}}))
    assert "but not open issues" in asyncio.run(gh.test()).summary


def test_inbound_webhooks_say_where_to_point_them(tmp_path):
    from athena.connectors.monitoring import Monitoring

    open_hook = asyncio.run(Monitoring("mon", {}, ctx(tmp_path)).test())
    assert open_hook.ok is False and "anyone" in open_hook.summary
    guarded = asyncio.run(Monitoring("mon", {"token": "t" * 20}, ctx(tmp_path)).test())
    assert guarded.ok is None and "/webhooks/mon" in guarded.summary


def test_test_results_never_echo_secrets(tmp_path, monkeypatch):
    athena = fresh(tmp_path, monkeypatch, connector_store=True)
    from athena import health

    athena.connector_store.create(type="fake", name="leaky", settings={"api_key": "fk_live_supersecret_9999"}, by="ada")
    asyncio.run(athena.reload_connector("leaky"))

    async def leaky(conn, send):
        from athena.connector_tests import TestResult

        return TestResult(False, "server said: bad key fk_live_supersecret_9999")

    from athena import connector_tests

    connector_tests.TESTERS["fake"] = leaky
    try:
        row = asyncio.run(health.test_connector(athena, "leaky"))
    finally:
        connector_tests.TESTERS.pop("fake")
    assert "supersecret" not in row["summary"] and "supersecret" not in json.dumps(athena.db.kv_get("connector_test", "leaky"))


def test_setup_token_command(tmp_path, monkeypatch, capsys):
    from athena.cli import main

    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    path = tmp_path / "athena.yaml"
    path.write_text(f"organization_id: t\ndata_dir: {tmp_path}\nfeatures: {{accounts: true, setup_ui: true}}\n")
    main(["-c", str(path), "setup-token"])
    url = capsys.readouterr().out.strip()
    assert "/setup?token=" in url
    athena = Athena(Config.model_validate({"organization_id": "t", "data_dir": str(tmp_path),
                                           "features": {"accounts": True, "setup_ui": True}}), client=FakeClient([]))
    assert athena.setup.token_ok(url.split("token=")[1])


def test_without_the_flag_there_is_no_wizard(tmp_path, monkeypatch):
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    athena = Athena(make_config(tmp_path, features={"accounts": True}), client=FakeClient([]))
    assert athena.setup is None
    with TestClient(create_app(athena, run_loop=False)) as c:
        assert c.get("/setup").status_code in (401, 404)
        assert ConnectorConfig  # imported for symmetry with other tests
