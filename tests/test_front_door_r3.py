"""Round 3: the chat app is the front door (web/embed.py). Console pages opened in a browser tab go to the chat app;
opened in a frame they render without the console's shell; only the console and the chat app may frame them."""

from __future__ import annotations

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from athena.config import FEATURES
from athena.identity import CLI
from athena.runtime import Athena
from athena.web.app import create_app
from athena.web.embed import chat_hash, section

from conftest import FakeClient, make_config

PW = "correct horse battery staple"
TAB = {"sec-fetch-dest": "document"}
FRAME = {"sec-fetch-dest": "iframe"}


@pytest.fixture
def athena(tmp_path, monkeypatch) -> Athena:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    monkeypatch.setenv("ATHENA_CHAT_URL", "http://localhost:3100")
    features = {name: True for name in FEATURES}
    features.pop("hybrid_search", None)
    a = Athena(make_config(tmp_path, features=features, products=["Klasio"]), client=FakeClient([]))
    a.accounts.hasher = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
    user, temp = a.accounts.create(email="admin@example.com", role="admin", by=CLI, name="Ada")
    a.accounts.change_password(user.id, temp, PW)
    return a


def signed_in(athena: Athena) -> TestClient:
    c = TestClient(create_app(athena, run_loop=False))
    c.__enter__()
    assert c.post("/api/auth/login", json={"email": "admin@example.com", "password": PW}).status_code == 200
    return c


def test_where_console_pages_live_in_the_chat_app():
    assert chat_hash("/") == "#/" and chat_hash("/login") == "#/" and chat_hash("/morning") == "#/"
    assert chat_hash("/chat", "ask=Why%20slow%3F") == "#/?ask=Why%20slow%3F"
    assert chat_hash("/inbox", "kind=tickets") == "#/athena/inbox?kind=tickets" and chat_hash("/cases/c_1") == "#/athena/inbox/c_1"
    assert chat_hash("/approvals") == "#/athena/approvals" and chat_hash("/drafts/d1") == "#/athena/approvals"
    assert chat_hash("/settings/config", "s=features") == "#/athena/settings?p=/settings/config%3Fs%3Dfeatures"
    assert chat_hash("/incidents/inc_1") == "#/athena/incidents/inc_1" and chat_hash("/knowledge") == "#/athena/knowledge"
    assert chat_hash("/knowledge", "entry=kn_1") == "#/athena/knowledge?p=/knowledge%3Fentry%3Dkn_1"
    assert chat_hash("/projects/new") == "#/athena/projects?p=/projects/new"
    assert [section(p) for p in ("/products/x", "/settings/users", "/goals", "/watched-pages", "/setup/brain", "/account")] == [
        "projects", "people", "goals", "watched", "setup", "settings"]


def test_a_browser_tab_goes_to_the_chat_app(athena):
    c = signed_in(athena)
    r = c.get("/settings/health", headers=TAB, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "http://localhost:3100/#/athena/settings?p=/settings/health"
    assert c.get("/", headers=TAB, follow_redirects=False).headers["location"] == "http://localhost:3100/#/"
    assert c.get("/login", headers=TAB, follow_redirects=False).headers["location"] == "http://localhost:3100/#/"
    # not pages, or pages that must stay: never redirected
    assert c.get("/api/auth/admins", headers=TAB).status_code == 200
    assert c.get("/healthz", headers=TAB).status_code == 200
    oauth = c.get("/login?next=/oauth/authorize", headers=TAB, follow_redirects=False)  # signed in: on to the consent page
    assert "localhost:3100" not in oauth.headers.get("location", "")
    # tests, scripts and API clients send no Sec-Fetch-Dest: the console answers as before
    assert c.get("/settings/health").status_code == 200


def test_first_run_setup_stays_on_the_console(tmp_path, monkeypatch):
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    monkeypatch.setenv("ATHENA_CHAT_URL", "http://localhost:3100")
    a = Athena(make_config(tmp_path, features={"accounts": True, "setup_ui": True}), client=FakeClient([]))
    with TestClient(create_app(a, run_loop=False)) as c:
        r = c.get("/setup?token=abc", headers=TAB, follow_redirects=False)
        assert r.status_code != 303 or "localhost:3100" not in r.headers.get("location", "")


def test_in_a_frame_the_console_has_no_shell(athena):
    c = signed_in(athena)
    framed = c.get("/settings/health", headers=FRAME).text
    assert 'class="console embed"' in framed and 'data-chat-origin="http://localhost:3100"' in framed
    assert '<aside class="sidebar"' not in framed and '<header class="topbar">' not in framed and "Back to console" not in framed
    plain = c.get("/inbox").text
    assert '<header class="topbar">' in plain and "embed" not in plain.split("<body", 1)[1].split(">", 1)[0]
    wizard = c.get("/setup/workspace", headers=FRAME).text
    assert 'class="wizard embed"' in wizard and '<header class="wizard-top">' not in wizard
    assert c.get("/settings/health", headers=FRAME).headers["content-security-policy"].endswith(
        "frame-ancestors 'self' http://localhost:3100")


def test_settings_opens_the_settings_home(athena):
    r = signed_in(athena).get("/settings", follow_redirects=False)  # round 9: a page of its own, not a redirect
    assert r.status_code == 200 and 'href="/settings/health"' in r.text and "Running Athena" in r.text


def test_without_the_chat_app_the_console_is_its_own_front_door(tmp_path, monkeypatch):
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    monkeypatch.delenv("ATHENA_CHAT_URL", raising=False)
    a = Athena(make_config(tmp_path, features={"accounts": True}), client=FakeClient([]))
    with TestClient(create_app(a, run_loop=False)) as c:
        assert c.get("/login", headers=TAB).status_code == 200
        assert "frame-ancestors 'self'" in c.get("/login", headers=FRAME).headers["content-security-policy"]
        assert "embed" not in c.get("/login", headers=FRAME).text.split("<body", 1)[1].split(">", 1)[0]


def test_the_chat_apps_project_follows_into_the_frame(athena):
    c = signed_in(athena)
    klasio = athena.products.resolve("Klasio")
    r = c.get(f"/goals?athena_project={klasio.id}", headers=FRAME)
    assert r.status_code == 200 and f"project={klasio.id}" not in r.headers.get("location", "")
    assert c.cookies.get("athena_project") == klasio.id  # the next pages in the frame stay on it
    c.get("/goals?athena_project=", headers=FRAME)
    assert not c.cookies.get("athena_project")


def test_the_chat_apps_container_can_point_at_athenas_data(tmp_path, monkeypatch):
    """`athena acp` runs in the chat app's container, where Athena's data volume has another path (ATHENA_DATA_DIR)."""
    from athena.config import load_config

    (tmp_path / "athena.yaml").write_text("data_dir: /data\n")
    monkeypatch.setenv("ATHENA_DATA_DIR", str(tmp_path / "shared"))
    assert load_config(tmp_path / "athena.yaml").data_dir == str(tmp_path / "shared")


def test_a_switched_off_athena_yaml_connector_does_not_lock_its_page(tmp_path, monkeypatch):
    """The example config's placeholders (enabled: false) must not make a connection page read-only."""
    from athena.config import ConnectorConfig

    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    features = {"accounts": True, "connector_store": True, "setup_ui": True}
    cfg = make_config(tmp_path, features=features)
    cfg.connectors.append(ConnectorConfig(type="freescout", name="helpdesk", enabled=False, url="https://support.example.com"))
    a = Athena(cfg, client=FakeClient([]))
    a.accounts.hasher = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
    user, temp = a.accounts.create(email="admin@example.com", role="admin", by=CLI, name="Ada")
    a.accounts.change_password(user.id, temp, PW)
    c = signed_in(a)
    page = c.get("/settings/connections/freescout").text
    assert "is set in athena.yaml" not in page and 'name="url"' in page
    assert 'name="url" value="" placeholder="https://help.example.com" inputmode="url">' in page  # editable, not disabled


def test_static_files_are_cached_so_framed_pages_load_fast(athena):
    c = signed_in(athena)
    page = c.get("/settings/health").text
    css = page.split('href="/static/athena.css?v=')[1].split('"')[0]
    assert c.get(f"/static/athena.css?v={css}").headers["cache-control"] == "public, max-age=31536000, immutable"
    assert c.get("/static/owl.svg").headers["cache-control"] == "public, max-age=3600"


async def test_telegram_errors_say_why_and_never_carry_the_bot_token(tmp_path):
    import httpx

    from athena.connectors.telegram import Telegram

    conn = Telegram("tg", {"bot_token": "123456:SECRET-TOKEN", "team_chat_ids": [-100]}, None)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"ok": False, "error_code": 400, "description": "Bad Request: chat not found"})

    conn._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with pytest.raises(RuntimeError) as e:
        await conn._call("sendMessage", chat_id=-100, text="hi")
    assert "chat not found" in str(e.value) and "SECRET-TOKEN" not in str(e.value) and "-100" in str(e.value)


async def test_telegram_plain_messages_send_no_null_fields():
    import json

    import httpx

    from athena.connectors.telegram import Telegram

    sent = []
    conn = Telegram("tg", {"bot_token": "123456:TOKEN", "team_chat_ids": [-100]}, None)

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": {}})

    conn._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await conn.notify("Hello team")
    assert sent and "reply_markup" not in sent[0] and sent[0]["chat_id"] == -100
