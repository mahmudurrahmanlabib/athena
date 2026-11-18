"""The console's UI foundation: the _ui.html macros, the shell, the sign-in pages, the design kit and the brand tiles."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from argon2 import PasswordHasher
from fastapi import FastAPI
from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient

from athena.db import now
from athena.db_accounts import User
from athena.runtime import Athena
from athena.web import brands, ui
from athena.web.app import create_app

from conftest import FakeClient, make_config

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
GOOD = "correct horse battery staple"
WEB = Path(ui.__file__).parent


def _athena(tmp_path, monkeypatch, **features) -> Athena:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    athena = Athena(make_config(tmp_path, features={"accounts": True, **features}), client=FakeClient([]))
    athena.accounts.hasher = FAST  # type: ignore[union-attr]
    return athena


@pytest.fixture
def athena(tmp_path, monkeypatch) -> Athena:
    return _athena(tmp_path, monkeypatch)


@pytest.fixture
def client(athena):
    with TestClient(create_app(athena, run_loop=False)) as c:
        yield c


def _person(athena: Athena, email: str, role: str, name: str, *, by: str = "test") -> User:
    user, temp = athena.accounts.create(email=email, role=role, name=name, by=by)
    athena.accounts.change_password(user.id, temp, GOOD)
    return user


def _login(client: TestClient, email: str, password: str = GOOD) -> None:
    r = client.post("/login", data={"email": email, "password": password}, follow_redirects=False)
    assert r.status_code == 303, r.text


# ----- the macros -------------------------------------------------------------------------


@pytest.fixture
def render(athena):
    templates = Jinja2Templates(directory=WEB / "templates")
    ui.install(FastAPI(), athena, templates, require=lambda request: None)

    def go(source: str, **ctx) -> str:
        return templates.env.from_string('{% import "_ui.html" as ui %}' + source).render(**ctx)

    return go


def test_icons_draw_known_names_and_nothing_for_unknown_ones(render):
    html = render("{{ ui.icon('check', 20) }}")
    assert html.startswith("<svg") and 'width="20"' in html and 'aria-hidden="true"' in html and "M20 6 9 17l-5-5" in html
    assert 'aria-label="Done"' in render("{{ ui.icon('check', label='Done') }}")
    assert render("{{ ui.icon('no-such-icon') }}") == ""
    for name in ("key", "lock", "eye-off", "plug", "git-branch", "trophy", "eye-watch", "log-out", "sparkles"):
        assert "<svg" in render("{{ ui.icon(name) }}", name=name), name


def test_brand_tiles_and_the_letter_fallback(render):
    html = render("{{ ui.brand_tile('slack', 40) }}")
    assert 'src="/static/brands/slack.png"' in html and 'width="40"' in html and "border-radius:9px" in html
    assert 'src="/static/brands/uptime-kuma.png"' in render("{{ ui.brand_tile('kuma') }}")  # an alias
    unknown = render("{{ ui.brand_tile('quokka-desk', 32) }}")
    assert "<img" not in unknown and "letter" in unknown and ">Q<" in unknown


def test_avatar_status_and_layout_macros(render):
    avatar = render("{{ ui.avatar(u, 40, photo=false) }}", u={"id": "ada", "name": "Ada Lovelace"})
    assert ">AL<" in avatar and "width:40px" in avatar and "<img" not in avatar
    assert 'class="pill ok' in render("{{ ui.pill('Active', 'ok', dot=true) }}")
    assert "callout warn" in render("{{ ui.callout('Careful', 'warn') }}")
    toggle = render("{{ ui.toggle('auto', checked=true, label='Auto-send') }}")
    assert 'role="switch"' in toggle and "checked" in toggle and 'name="auto"' in toggle
    seg = render("{{ ui.seg('mode', [('off', 'Off'), ('all', 'All')], value='all', label='Mode') }}")
    assert 'role="radiogroup"' in seg and 'value="all" checked' in seg and 'value="off">' in seg
    choice = render("{{ ui.choice('mode', 'off', 'Off', 'Every reply waits', checked=true) }}")
    assert 'type="radio"' in choice and "checked" in choice and "Every reply waits" in choice
    head = render("{% call ui.page_head('People', 'Everyone') %}<a href='/x'>Act</a>{% endcall %}")
    assert "<h1>People</h1>" in head and "page-head-actions" in head and "Act" in head
    crumbs = render("{{ ui.crumbs([('Settings', '/settings/users'), ('People', none)]) }}")
    assert 'href="/settings/users"' in crumbs and 'aria-current="page">People' in crumbs
    dev = render("{% call ui.dev_details() %}<code>GET /api/health</code>{% endcall %}")
    assert '<details class="dev"' in dev and "For developers" in dev and "/api/health" in dev
    empty = render("{{ ui.empty('Nothing yet', 'It shows up here.', 'inbox', '/x', 'Do it') }}")
    assert "Nothing yet" in empty and 'href="/x"' in empty
    row = render("{% call ui.row('Slack', 'Team chat', brand='slack') %}OK{% endcall %}")
    assert "row-title" in row and "slack.png" in row and "row-end" in row


def test_steppers(render):
    steps = [{"key": "a", "title": "One", "done": True}, {"key": "b", "title": "Two"}, {"key": "c", "title": "Three"}]
    bar = render("{{ ui.stepper(steps, 'b') }}", steps=steps)
    assert bar.count("<li") == 3 and 'aria-current="step"' in bar and 'class="done"' in bar
    side = render("{{ ui.steplist(steps, 'b', 'Your setup') }}", steps=steps)
    assert "Step 2 of 3" in side and 'aria-current="step"' in side and 'role="progressbar"' in side


# ----- brands -----------------------------------------------------------------------------


def test_every_brand_png_is_registered_and_every_entry_has_its_file():
    files = {p.stem for p in (WEB / "static" / "brands").glob("*.png")}
    assert files == set(brands.BRANDS)
    assert brands.missing_files() == []
    assert {"uptime-kuma", "claude-code", "google-calendar", "email", "crisp", "appsumo", "tidycal"} <= files
    assert brands.BRANDS["tidycal"]["placeholder"] and not brands.BRANDS["slack"]["placeholder"]
    tile = brands.brand_tile("nope", 64)
    assert tile["src"] is None and tile["letter"] == "N" and tile["radius"] == 15
    assert (WEB / "static" / "athena-splash.webp").is_file() and "viewBox=\"0 0 64 64\"" in (WEB / "static" / "owl.svg").read_text()


# ----- the shell --------------------------------------------------------------------------


def test_shell_for_an_admin(athena, client):
    _person(athena, "ada@example.com", "admin", "Ada Lovelace")
    athena.products.sync(["Klasio", "Dokan"])
    _login(client, "ada@example.com")
    page = client.get("/").text
    assert 'href="/static/owl.svg"' in page and 'aria-label="Main"' in page and "Sign out" in page
    assert 'href="/settings/users"' in page and "Your account" in page and "Ada Lovelace" in page
    assert "All projects" in page and "Klasio" in page and "Dokan" in page
    klasio = next(p for p in athena.products.all() if p.slug == "klasio")
    r = client.get(f"/project?to={klasio.id}&next=/approvals", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/approvals" and ui.PROJECT_COOKIE in r.headers["set-cookie"]
    assert f'/project?to={klasio.id}&amp;next=/approvals" aria-current="true"' in client.get("/approvals").text
    assert client.get("/project?to=prd_unknown&next=https://evil.example", follow_redirects=False).headers["location"] == "/"
    settings = client.get("/settings/users").text
    assert 'aria-label="Settings"' in settings and 'class="subnav-link" href="/settings/users" aria-current="page"' in settings
    assert "Design kit" in settings and "For developers" in settings and "Back to console" in settings


def test_shell_for_someone_who_is_not_an_admin(athena, client):
    _person(athena, "ada@example.com", "admin", "Ada Lovelace")
    _person(athena, "sam@example.com", "engineer", "Sam Rivera", by="ada")
    _login(client, "sam@example.com")
    page = client.get("/").text
    assert 'href="/settings/users"' not in page and "Sam Rivera" in page and "Sign out" in page
    assert 'href="/approvals"' in page and 'href="/knowledge"' in page
    assert client.get("/settings/design").status_code == 403


def test_settings_links_show_only_when_their_route_exists(athena, client):
    _person(athena, "ada@example.com", "admin", "Ada Lovelace")
    _login(client, "ada@example.com")
    ui.add_settings_link(ui.SettingsLink("ui-test", "Not built yet", "/settings/not-built-yet", icon="layers", order=5))
    try:
        assert "Not built yet" not in client.get("/settings/access").text
        ui.add_settings_link(ui.SettingsLink("ui-test", "Sign-in log", "/settings/sign-ins", icon="layers", order=5))
        assert "Sign-in log" in client.get("/settings/access").text
    finally:
        ui.SETTINGS_LINKS.pop("ui-test", None)


def test_design_kit_is_for_admins(athena, client):
    _person(athena, "ada@example.com", "admin", "Ada Lovelace")
    _person(athena, "lee@example.com", "engineer", "Lee", by="ada")  # Leads and Viewers see Settings (round 8)
    assert client.get("/settings/design").status_code == 401
    _login(client, "lee@example.com")
    assert client.get("/settings/design").status_code == 403
    client.cookies.clear()
    _login(client, "ada@example.com")
    r = client.get("/settings/design")
    assert r.status_code == 200 and "Design kit" in r.text
    assert all(f"/static/brands/{slug}.png" in r.text for slug in brands.BRANDS)
    assert all(f"<span>{name}</span>" in r.text for name in ui.ICONS)


# ----- signing in -------------------------------------------------------------------------


def test_sign_in_page_looks_like_the_design(athena, client):
    athena.config.organization_name = ""
    r = client.get("/login?next=/approvals")
    assert r.status_code == 200 and 'action="/login"' in r.text and 'name="next" value="/approvals"' in r.text
    assert "Wishdom on Watch" in r.text and "Humans approve what goes out." in r.text and "/static/athena-splash.webp" in r.text
    assert "Self-hosted" in r.text and "Acme" not in r.text and 'href="/login/forgot"' in r.text
    assert "First time here?" in r.text


def test_forgot_password_lists_admins_by_name_only(athena, client):
    _person(athena, "ada@example.com", "admin", "Ada Lovelace")
    grace = _person(athena, "grace@example.com", "admin", "Grace Hopper", by="ada")
    _person(athena, "sam@example.com", "engineer", "Sam Rivera", by="ada")
    athena.accounts.update(grace.id, by="ada", disabled=True)
    page = client.get("/login/forgot?email=sam@example.com").text
    assert "To Ada Lovelace" in page and "Grace Hopper" not in page and "Sam Rivera" not in page
    assert "ada@example.com" not in page  # admins' emails are never shown to signed-out visitors
    assert "My sign-in email is <b>sam@example.com</b>" in page and "Settings → People → Reset password" in page
    assert 'data-copy-from="#admin-message"' in page and "Copy a message to your admin" in page
    assert "<script" not in client.get('/login/forgot?email="><script>alert(1)</script>').text.split("</head>")[1]
    assert "My sign-in email is" not in client.get("/login/forgot?email=not-an-email").text


def test_an_expired_temporary_password_says_so(athena, client):
    _person(athena, "ada@example.com", "admin", "Ada Lovelace")
    user, temp = athena.accounts.create(email="sam@example.com", role="engineer", name="Sam", by="ada")
    with athena.db.session() as s:
        s.get(User, user.id).temp_password_at = now() - timedelta(hours=100)
    r = client.post("/login", data={"email": "sam@example.com", "password": temp})
    assert r.status_code == 401 and "Your temporary password has expired. Ask your admin for a new one." in r.text


def test_first_password_page(athena, client):
    ada = _person(athena, "ada@example.com", "admin", "Ada Lovelace")
    athena.accounts.update_settings({"password_require_digit": True}, by=ada.id)
    _, temp = athena.accounts.create(email="sam@example.com", role="engineer", name="Sam Rivera", by=ada.id)
    _login(client, "sam@example.com", temp)
    page = client.get("/account/password").text
    assert "Choose your own password" in page and "<nav hidden>" in page and "Ada Lovelace" in page
    assert 'data-rule="length"' in page and "At least 12 characters" in page and 'data-rule="digit"' in page
    assert 'data-rule="email"' in page and 'data-rule="symbol"' not in page and "Your setup" in page
    assert "Save password and continue" in page and 'action="/logout"' in page
    token = page.split('name="token" value="')[1].split('"')[0]
    r = client.post("/account/password", data={"token": token, "current_password": temp, "new_password": "short",
                                               "confirm_password": "short"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/account/password?error=")
    new = GOOD + " 7"
    r = client.post("/account/password", data={"token": token, "current_password": temp, "new_password": new,
                                               "confirm_password": new, "totp": "on"})
    assert r.status_code == 200 and '<code class="secret">' in r.text and "<nav hidden>" not in r.text
    assert athena.accounts.login("sam@example.com", new).reason in ("ok", "otp_required")


def test_wizard_layouts(render, athena):
    class Req:
        query_params: dict = {}

    steps = [{"key": "account", "title": "Your account", "sub": "Admin and two-factor", "icon": "user", "done": True},
             {"key": "brain", "title": "Connect AI", "sub": "Each person's own, plus the team's", "icon": "cpu"}]
    page = ('{% extends "wizard.html" %}{% set wizard_title = "Setup" %}{% set wizard_badge = "Admin setup" %}'
            '{% block content %}<form id="wizard-form"></form>{% endblock %}')
    side = render(page, request=Req(), me=None, wizard_steps=steps, wizard_current="brain", wizard_steps_title="Admin setup",
                  back_url="/setup?step=account", skip_action="/setup/skip/brain", continue_label="Save and continue", csrf="t")
    assert 'class="wizard-side"' in side and "Step 2 of 2" in side and 'href="/setup?step=account"' in side
    assert 'action="/setup/skip/brain"' in side and 'form="wizard-form"' in side and "Admin setup" in side
    bar = render(page, request=Req(), me=None, wizard_steps=steps, wizard_current="brain", wizard_layout="bar")
    assert 'class="wizard-side"' not in bar and 'class="stepper"' in bar and "wizard-foot" not in bar
    solo = render(page, request=Req(), me=None)
    assert "wizard-main solo" in solo and "stepper" not in solo
