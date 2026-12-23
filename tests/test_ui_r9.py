"""Round 9 (UI): framed console pages follow the chat app's theme; People is a full-width list with each person on a
page of their own; Settings has a home that groups every section, and no second nav inside the chat app's frame."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from athena.config import FEATURES
from athena.identity import CLI
from athena.runtime import Athena
from athena.web import ui
from athena.web.app import create_app

from conftest import FakeClient, engineers_work_cases_only, make_config

PW = "correct horse battery staple"
FRAME = {"sec-fetch-dest": "iframe"}
STATIC = Path(__file__).resolve().parent.parent / "src" / "athena" / "web" / "static"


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
    a.accounts.create(email="sam@example.com", role="engineer", by=CLI, name="Sam Rivera")
    return a


@pytest.fixture
def client(athena):
    with TestClient(create_app(athena, run_loop=False)) as c:
        assert c.post("/api/auth/login", json={"email": "admin@example.com", "password": PW}).status_code == 200
        yield c


def html_tag(page: str) -> str:
    return re.search(r"<html[^>]*>", page).group(0)


def body_tag(page: str) -> str:
    return re.search(r"<body[^>]*>", page).group(0)


# ----- the chat app's theme ------------------------------------------------------------------------------------------


def test_a_framed_page_is_drawn_in_the_chat_apps_theme_and_the_next_pages_keep_it(client):
    first = client.get("/settings/health?athena_theme=light", headers=FRAME)
    assert 'data-theme="light"' in html_tag(first.text)
    assert '<meta name="color-scheme" content="light">' in first.text
    assert client.cookies.get("athena_theme") == "light"
    assert "httponly" not in first.headers["set-cookie"].lower()  # athena.js rewrites it when the theme changes
    nxt = client.get("/goals", headers=FRAME).text  # the next page in the frame: no parameter, the cookie
    assert 'data-theme="light"' in html_tag(nxt)
    wizard = client.get("/setup/workspace", headers=FRAME).text  # the setup steps' own shell too
    assert 'data-theme="light"' in html_tag(wizard) and "embed" in body_tag(wizard)
    dark = client.get("/settings/health?athena_theme=dark", headers=FRAME)
    assert "data-theme" not in html_tag(dark.text) and '<meta name="color-scheme" content="dark">' in dark.text
    assert client.cookies.get("athena_theme") == "dark"


def test_the_theme_is_only_for_the_frame_and_never_for_sign_in(client):
    client.get("/settings/health?athena_theme=light", headers=FRAME)
    assert "data-theme" not in html_tag(client.get("/settings/health").text)  # the console in its own tab stays dark
    assert "data-theme" not in html_tag(client.get("/settings/health?athena_theme=nonsense", headers=FRAME).text)
    client.cookies.set("athena_theme", "light")
    client.post("/logout")
    login = client.get("/login", headers=FRAME).text  # the sign-in pages are white on their own and never themed
    assert "data-theme" not in html_tag(login) and 'class="signin"' in login


def test_the_console_has_a_light_palette_and_applies_a_theme_sent_while_a_page_is_open():
    css = (STATIC / "athena.css").read_text()
    light = css.split('html[data-theme="light"] body {', 1)[1].split("}", 1)[0]
    for token in ("--bg: #FFFFFF", "--tx: #18181B", "--ac: #6E56CF", "--fg: 24,24,27", "--glass:", "--line:", "--ok-tx:",
                  "--warn-tx:", "--bad-tx:", "--seg-on:", "--shadow-pop:"):
        assert token in light, token
    assert "rgba(255,255,255," not in css.split("/* ===== 13. sign-in")[0].replace("rgba(255,255,255,.25)", "").replace(
        "rgba(255,255,255,.18); color: #fff", "").replace("color: rgba(255,255,255,.6)", "").replace(
        "--seg-on: rgba(255,255,255,.16)", "")  # overlays follow the theme: rgba(var(--fg), a)
    js = (STATIC / "athena.js").read_text()
    assert "athena:theme" in js and "e.source !== window.parent" in js and "athena_theme=" in js


# ----- People ----------------------------------------------------------------------------------------------------------


def test_people_is_one_full_width_list_and_each_person_a_page_of_their_own(client, athena):
    sam = athena.accounts.by_email("sam@example.com")
    listing = client.get("/settings/users", headers=FRAME).text
    assert 'id="people-list"' in listing and "Pick someone to see their access" not in listing
    assert 'data-person data-redraw' not in listing and f'href="/settings/users/{sam.id}"' in listing
    assert 'aria-label="Role for Sam Rivera"' in listing  # the row's own role picker, beside the row, not over it
    page = client.get(f"/settings/users/{sam.id}", headers=FRAME).text
    assert 'id="people-list"' not in page and "<h1>Sam Rivera</h1>" in page and 'data-person data-redraw' in page
    assert '<a href="/settings/users">People</a>' in page  # the back link (framed, the crumbs are one link: athena.css)
    confirm = client.get(f"/settings/users/{sam.id}/role?role=viewer", headers=FRAME).text
    assert "Sam Rivera to Viewer?" in confirm and 'id="people-list"' not in confirm
    assert client.get(f"/settings/users/{sam.id}/delete", headers=FRAME).status_code == 200


# ----- Settings ------------------------------------------------------------------------------------------------------


def test_the_settings_home_groups_every_section_with_a_line_each(client):
    home = client.get("/settings", headers=FRAME)
    assert home.status_code == 200
    text = home.text
    for title in ("People and access", "Products and routines", "Connections and services", "Running Athena",
                  "Developer tools"):
        assert title in text, title
    for href in ("/settings/users", "/settings/teams", "/settings/access", "/settings/sign-ins", "/settings/projects",
                 "/settings/routines", "/settings/connections", "/settings/services", "/settings/background",
                 "/settings/config", "/settings/health", "/settings/retention", "/setup"):
        assert f'href="{href}"' in text, href
    assert "Everything athena doctor checks, in one place." in text  # each section says what it is for
    assert '<details class="fold st-fold">' in text  # Developer tools stay folded
    assert 'class="subnav"' not in text and "Only Admins and Leads reset passwords" not in text


def test_framed_settings_pages_have_no_second_nav_but_a_way_back(client):
    framed = client.get("/settings/health", headers=FRAME).text
    assert 'class="subnav"' not in framed and 'class="with-side"' not in framed
    assert '<a href="/settings">Settings</a>' in framed  # the breadcrumb, drawn as "‹ Settings" in the frame
    own_tab = client.get("/settings/health").text  # the console on its own keeps its Settings nav, now in groups
    assert 'class="subnav"' in own_tab and 'href="/settings">' in own_tab and "People and access" in own_tab
    assert "Only Admins and Leads reset passwords" not in own_tab


def test_a_settings_page_added_with_one_registration_lands_beside_its_neighbours(client):
    link = ui.SettingsLink("r9-roles", "Roles & permissions", "/settings/r9-roles", icon="shield", order=35,
                           when=lambda a: True, desc="What each role may do.")
    ui.add_settings_link(link)
    try:
        assert ui.section_of(link) == "people"  # no section given: beside Teams (30)
        text = client.get("/settings", headers=FRAME).text
        people = text.split('id="st-people"', 1)[1].split("</section>", 1)[0]
        assert "Roles &amp; permissions" in people and "What each role may do." in people
        ui.add_settings_link(ui.SettingsLink("r9-roles", "Roles & permissions", "/settings/r9-roles", order=5,
                                             when=lambda a: True))
        assert ui.section_of(ui.SETTINGS_LINKS["r9-roles"]) == "more"  # nothing before it: a group of its own
        assert "More settings" in client.get("/settings", headers=FRAME).text
        ui.add_settings_section(ui.SettingsSection("r9-sec", "Roles", "Who may do what.", order=15))
        ui.add_settings_link(ui.SettingsLink("r9-roles", "Roles & permissions", "/settings/r9-roles", section="r9-sec",
                                             when=lambda a: True))
        text = client.get("/settings", headers=FRAME).text
        assert text.index('id="st-people"') < text.index('id="st-r9-sec"') < text.index('id="st-products"')
    finally:
        ui.SETTINGS_LINKS.pop("r9-roles", None)
        ui.SETTINGS_SECTIONS.pop("r9-sec", None)


def test_an_engineers_settings_home_lists_only_what_they_look_after(athena):
    user, temp = athena.accounts.create(email="eli@example.com", role="engineer", by=CLI, name="Eli")
    athena.accounts.change_password(user.id, temp, PW)
    with TestClient(create_app(athena, run_loop=False)) as c:
        assert c.post("/api/auth/login", json={"email": "eli@example.com", "password": PW}).status_code == 200
        home = c.get("/settings", follow_redirects=False)
        assert home.status_code == 200 and "/settings/projects" in home.text
        for path in ("/settings/users", "/settings/access", "/settings/connections", "/settings/health", "/settings/roles"):
            assert f'href="{path}"' not in home.text, path
        engineers_work_cases_only(athena)
        assert c.get("/settings", follow_redirects=False).status_code == 403
