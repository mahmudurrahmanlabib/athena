"""Round 2: Goals, Watched pages and Routines live inside the console (base.html / settings_layout.html), and wear the
setup wizard only inside the setup or hand-over flow (?flow=setup). Every form saves and stays on its page; errors
show in place."""

from __future__ import annotations

import re

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from athena import access, goals, routines
from athena.config import FEATURES
from athena.db import Product
from athena.identity import CLI
from athena.profile import update_profile
from athena.runtime import Athena
from athena.web.app import create_app
from athena.web.ui import PROJECT_COOKIE

from conftest import FakeClient, engineers_work_cases_only, make_config

PW = "correct horse battery staple"
PEOPLE = {"alex": "admin", "priya": "lead", "sam": "engineer", "nadia": "engineer", "olu": "viewer"}
SHELL = 'aria-label="Main"'  # the console's sidebar nav
WIZARD = "wizard-foot"


@pytest.fixture
def athena(tmp_path, monkeypatch) -> Athena:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    features = {name: True for name in FEATURES}
    features.pop("hybrid_search", None)
    athena = Athena(make_config(tmp_path, features=features, products=["Klasio", "Dokan"]), client=FakeClient([]))
    athena.accounts.hasher = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
    for name, role in PEOPLE.items():
        user, temp = athena.accounts.create(email=f"{name}@example.com", role=role, by=CLI, name=name.title())
        athena.accounts.change_password(user.id, temp, PW)
    klasio = athena.products.resolve("Klasio")
    access.set_user_projects(athena.db, _uid(athena, "sam"), [klasio.id], by=CLI)
    access.set_user_projects(athena.db, _uid(athena, "priya"), [klasio.id], by=CLI)
    return athena


def _uid(athena: Athena, name: str) -> str:
    return next(u.id for u in athena.accounts.list() if u.email == f"{name}@example.com")


def _pid(athena: Athena, slug: str) -> str:
    return athena.products.resolve(slug).id


def _client(athena: Athena, name: str) -> TestClient:
    c = TestClient(create_app(athena, run_loop=False))
    assert c.post("/api/auth/login", json={"email": f"{name}@example.com", "password": PW}).status_code == 200
    return c


def _token(html: str) -> str:
    return re.search(r'name="token" value="([0-9a-f]+)"', html).group(1)


@pytest.fixture
def alex(athena):
    with _client(athena, "alex") as c:
        yield c


# ----- two contexts --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/goals", "/watched-pages", "/settings/routines", "/settings/routines/klasio/tech-watch"])
def test_each_page_is_a_console_page(alex, path):
    r = alex.get(path)
    assert r.status_code == 200
    html = r.text
    assert SHELL in html and 'class="topbar"' in html  # the console's sidebar and top bar
    assert WIZARD not in html and "Admin setup" not in html and 'class="steplist"' not in html
    assert "Save and continue" not in html and "Skip for now" not in html and "Set goals later" not in html


def test_settings_pages_keep_the_settings_nav(alex):
    for path in ("/settings/routines", "/settings/routines/klasio/tech-watch"):
        html = alex.get(path).text
        assert 'aria-label="Settings"' in html  # settings_nav.html stays visible
        assert re.search(r'href="/settings/routines"[^>]*aria-current="page"', html)  # tab = routines
    assert "Settings</span>" in alex.get("/settings/routines/klasio/tech-watch").text  # the breadcrumb


def test_the_main_nav_highlights_goals_and_watched_pages(alex):
    assert re.search(r'href="/goals" aria-current="page"', alex.get("/goals").text)
    assert re.search(r'href="/watched-pages" aria-current="page"', alex.get("/watched-pages").text)


def test_old_urls_lead_into_the_console(alex):
    def where(path: str) -> str:
        r = alex.get(path, follow_redirects=False)
        assert r.status_code == 303, path
        return r.headers["location"]

    assert where("/routines").startswith("/settings/routines?project=")
    assert where("/routines/klasio") == "/settings/routines?project=klasio"
    assert where("/routines/klasio?show=auto") == "/settings/routines?project=klasio&show=auto"
    assert where("/routines/klasio/tech-watch") == "/settings/routines/klasio/tech-watch"
    assert where("/routines/klasio/goals?period=month") == "/goals?project=klasio&period=month"


def test_the_setup_flow_wears_the_wizard(alex):
    for path, step in (("/routines/klasio?flow=setup", "1 of 3"), ("/routines/klasio/tech-watch?flow=setup", "2 of 3"),
                       ("/routines/klasio/goals?flow=setup", "3 of 3")):
        html = alex.get(path).text
        assert 'class="steplist"' in html and f"routines · {step}" in html and WIZARD in html, path
        assert SHELL not in html
        for href in ("/routines/klasio?flow=setup", "/routines/klasio/tech-watch?flow=setup", "/routines/klasio/goals?flow=setup"):
            assert f'href="{href}"' in html  # every step stays in the flow
    assert "Save routines and continue" in alex.get("/routines/klasio?flow=setup").text
    assert "Save goals and go on duty" in alex.get("/routines/klasio/goals?flow=setup").text
    html = alex.get("/watched-pages?flow=setup").text
    assert WIZARD in html and "Admin setup" in html and "Save and continue to tools" in html and SHELL not in html
    r = alex.get("/routines?flow=setup", follow_redirects=False)
    assert r.headers["location"].endswith("?flow=setup")


def test_uptime_kuma_hands_the_setup_flow_to_watched_pages():
    from athena.web.companions import NEXT

    assert NEXT["watch"] == "/watched-pages?flow=setup"


def test_settings_routines_is_for_admins_and_leads(athena, alex):
    assert alex.get("/settings/routines").status_code == 200
    with _client(athena, "priya") as c:
        html = c.get("/settings/routines").text
        assert "Routines" in html and "Klasio" in html and "Dokan" in html.split("<main")[1]  # a Lead: every product
    with _client(athena, "olu") as c:
        assert c.get("/settings/routines").status_code == 200  # a Viewer looks (round 8)
    with _client(athena, "sam") as c:
        html = c.get("/settings/routines").text
        assert "Klasio" in html and "Dokan" not in html  # an Engineer: the products they work
        engineers_work_cases_only(athena)
        assert c.get("/settings/routines").status_code == 403
        assert c.get("/settings/routines/klasio/tech-watch").status_code in (403, 404)
    from athena.web.ui import SETTINGS_LINKS

    assert SETTINGS_LINKS["routines"].href == "/settings/routines"


def test_settings_routines_links_tech_watch_goals_and_shows_last_runs(athena, alex):
    html = alex.get("/settings/routines?project=klasio").text
    assert 'href="/settings/routines/klasio/tech-watch"' in html and 'href="/goals?project=klasio"' in html
    assert "Every 60 s" in html or "Every " in html  # schedules
    assert "Not run yet" in html  # a routine that leaves records but hasn't run
    athena.db.kv_set("techwatch_last_ok", _pid(athena, "klasio"), "2026-01-01T07:00:00")
    assert "Last ran" in alex.get("/settings/routines?project=klasio").text
    runs = routines.last_runs(athena, athena.products.resolve("klasio"))
    assert "tech_watch" in runs and "voc" not in runs  # routines that keep no record are left out, not guessed


def test_routines_save_and_stay(athena, alex):
    klasio = _pid(athena, "klasio")
    token = _token(alex.get("/settings/routines?project=klasio").text)
    r = alex.post("/routines/klasio", data={"token": token, "shown": ["stalled"]}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/settings/routines?project=klasio&done=")
    assert "stalled" in routines.switched_off(athena.db, klasio)
    html = alex.get(r.headers["location"]).text
    assert "routines change on the next tick" in html and SHELL in html
    alex.post("/routines/klasio", data={"token": token, "shown": ["risk_flags"]})  # fixed: never switched off from a form
    assert routines.runs(athena.db, "risk_flags", klasio)


def test_tech_watch_forms_stay_in_settings(athena, alex):
    klasio = _pid(athena, "klasio")
    token = _token(alex.get("/settings/routines/klasio/tech-watch").text)
    r = alex.post("/routines/klasio/tech-watch/settings", data={"token": token, "run_hour": "6"}, follow_redirects=False)
    assert r.headers["location"] == "/settings/routines/klasio/tech-watch?done=Saved"
    r = alex.post("/routines/klasio/tech-watch/stack", data={"token": token, "ecosystem": "npm", "name": "lodash", "version": "4.17.20"},
                  follow_redirects=False)
    assert r.headers["location"].startswith("/settings/routines/klasio/tech-watch?done=Added") and r.headers["location"].endswith("#stack")
    routines.set_switches(athena, klasio, {"tech_watch": False}, by="test")
    html = alex.get("/settings/routines/klasio/tech-watch").text
    assert "Start the watch" in html and "Start the watch and continue" not in html
    r = alex.post("/routines/klasio/tech-watch/start", data={"token": token}, follow_redirects=False)
    assert r.headers["location"].startswith("/settings/routines/klasio/tech-watch?done=") and routines.runs(athena.db, "tech_watch", klasio)


# ----- Goals ---------------------------------------------------------------------------------------------------------


def test_goals_follow_the_project_switcher(athena, alex):
    html = alex.get("/goals").text  # "All projects": the picker shows inline
    assert 'aria-label="Product"' in html and "/goals?project=klasio" in html and "/goals?project=dokan" in html
    alex.cookies.set(PROJECT_COOKIE, _pid(athena, "klasio"))
    html = alex.get("/goals").text
    assert "Team · Klasio" in html and "/goals?project=dokan" not in html  # follows the switcher, no picker
    assert "Team · Dokan" in alex.get("/goals?project=dokan").text  # named explicitly
    with _client(athena, "sam") as c:
        assert "Team · Klasio" in c.get("/goals?project=dokan").text  # not his project: his own instead


def test_goals_count_the_people_on_the_project(athena, alex):
    alex.cookies.set(PROJECT_COOKIE, _pid(athena, "klasio"))
    assert "2 people work this product" in alex.get("/goals").text  # Sam and Priya, directly
    team = athena.access.create_team("Klasio crew", by=CLI)
    athena.access.set_members(team.id, [_uid(athena, "nadia")], by=CLI)
    athena.access.set_products(team.id, [_pid(athena, "klasio")], by=CLI)
    people = {p.id for p in goals.project_people(athena, _pid(athena, "klasio"))}
    assert people == {_uid(athena, n) for n in ("sam", "priya", "nadia")}  # members and team members, no unassigned admin
    assert "3 people work this product" in alex.get("/goals").text
    assert "Nobody is assigned to this product yet" in alex.get("/goals?project=dokan").text


def test_goals_say_where_your_own_quests_are(athena, alex):
    alex.cookies.set(PROJECT_COOKIE, _pid(athena, "klasio"))
    html = alex.get("/goals").text
    assert "Your quests for today" in html and "Also on your morning page" in html and "Alex&#39;s morning page" not in html


def test_the_streak_row_is_five_or_seven_days(athena):
    sam = _uid(athena, "sam")
    assert len(goals.streak(athena, sam)["week"]) == 5
    update_profile(athena.db, sam, by="test", weekends=True, weekend_days=["sat"])
    assert [d["label"] for d in goals.streak(athena, sam)["week"]][5:] in (["Sat", "Sun"], ["Today", "Sun"], ["Sat", "Today"])


def test_goal_forms_save_and_stay(athena, alex):
    klasio = _pid(athena, "klasio")
    token = _token(alex.get("/goals?project=klasio").text)
    r = alex.post("/routines/klasio/goals/setup", data={"token": token, "metric": ["first_response", "csat"],
                                                        "target_first_response": "20", "target_csat": "4.6"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/goals?project=klasio&done=Saved%202%20goals")
    assert {g.metric for g in goals.goals(athena, klasio)} == {"first_response", "csat"}
    html = alex.get(r.headers["location"]).text
    assert "Saved 2 goals" in html and SHELL in html and "20 min or less" in html
    r = alex.post("/routines/klasio/goals/add", data={"token": token, "metric": "nope"}, follow_redirects=False)
    assert "error=" in r.headers["location"] and r.headers["location"].startswith("/goals?project=klasio")
    r = alex.post("/routines/klasio/goals/leaderboard", data={"token": token, "on": "on", "who": "team", "period": "month"},
                  follow_redirects=False)
    assert goals.leaderboard_on(athena, klasio) and r.headers["location"].startswith("/goals?project=klasio&who=team&period=month")
    assert not goals.leaderboard_on(athena, _pid(athena, "dokan"))  # per project team, off by default
    engineers_work_cases_only(athena)
    with _client(athena, "sam") as c:
        html = c.get("/goals").text
        assert "Save goals" not in html and "Add a goal" not in html and "Whose numbers" in html
        token = _token(c.get("/account").text)
        assert c.post("/routines/klasio/goals/add", data={"token": token, "metric": "csat"}).status_code == 403


# ----- Watched pages -------------------------------------------------------------------------------------------------


def test_watched_pages_follow_the_switcher_and_list_status(athena, alex):
    athena.watches.add(by="test", url="https://klasio.example.com/changelog", label="Klasio changelog", product_id=_pid(athena, "klasio"))
    athena.watches.add(by="test", url="https://dokan.example.com/changelog", label="Dokan changelog", product_id=_pid(athena, "dokan"))
    html = alex.get("/watched-pages").text
    assert "Klasio changelog" in html and "Dokan changelog" in html and "Not checked yet" in html
    alex.cookies.set(PROJECT_COOKIE, _pid(athena, "dokan"))
    html = alex.get("/watched-pages").text
    assert "Dokan changelog" in html and "Klasio changelog" not in html and "Watching for Dokan" in html


def test_watch_a_page_saves_and_shows_errors_in_place(athena, alex):
    token = _token(alex.get("/watched-pages").text)
    r = alex.post("/watched-pages", data={"token": token, "url": "https://klasio.example.com/pricing", "label": "Pricing",
                                          "product_id": _pid(athena, "klasio"), "every_minutes": "30"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/watched-pages?done=Watching%20Pricing")
    [page] = athena.watches.all()
    assert page.every_minutes == 30 and page.product_id == _pid(athena, "klasio")
    bad = alex.post("/watched-pages", data={"token": token, "url": "ftp://klasio.example.com", "label": "Kept"})
    assert bad.status_code == 400 and SHELL in bad.text
    assert re.search(r'class="field invalid">\s*<label class="field-label" for="wp-new-url">', bad.text)
    assert "Watch an http(s) URL" in bad.text and 'value="Kept"' in bad.text  # the form keeps what was typed
    bad = alex.post("/watched-pages", data={"token": token, "url": "https://x.example.com", "every_minutes": "2"})
    assert bad.status_code == 400 and "every 5 minutes to every 7 days" in bad.text
    bad = alex.post("/watched-pages", data={"token": token, "url": "https://x.example.com", "ignore_regex": "("})
    assert bad.status_code == 400 and "Ignore_regex" in bad.text and "<details class=\"fold cp-fold\" open>" in bad.text
    assert len(athena.watches.all()) == 1
    edit = alex.post(f"/watched-pages/{page.id}/edit", data={"token": token, "label": "Pricing", "css": "main ((", "enabled": "on"})
    assert edit.status_code == 400 and f'id="wp-{page.id}" role="listitem" open' in edit.text and "Css:" in edit.text
    r = alex.post(f"/watched-pages/{page.id}/edit", data={"token": token, "label": "Plans", "every_minutes": "60", "enabled": "on"},
                  follow_redirects=False)
    assert r.headers["location"] == f"/watched-pages?done=Saved%20Plans#wp-{page.id}" and athena.watches.get(page.id).label == "Plans"
    r = alex.post(f"/watched-pages/{page.id}/remove", data={"token": token}, follow_redirects=False)
    assert "Stopped%20watching" in r.headers["location"] and athena.watches.all() == []


def test_propose_pages_from_a_project(athena, alex):
    klasio = _pid(athena, "klasio")
    with athena.db.session() as s:
        s.get(Product, klasio).settings = {"changelog": "https://klasio.example.com/changelog", "docs": "https://docs.klasio.example.com/"}
    html = alex.get(f"/watched-pages?propose={klasio}").text
    assert "https://klasio.example.com/changelog" in html and "https://docs.klasio.example.com/" in html
    token = _token(html)
    r = alex.post("/watched-pages", data={"token": token, "from_product": klasio, "proposed": "1",
                                          "pick": ["https://klasio.example.com/changelog"]}, follow_redirects=False)
    assert r.status_code == 303 and "Watching%201%20more%20page" in r.headers["location"]
    assert [p.url for p in athena.watches.all()] == ["https://klasio.example.com/changelog"]
    none = alex.post("/watched-pages", data={"token": token, "from_product": klasio, "proposed": "1"})
    assert none.status_code == 400 and "Pick at least one page" in none.text
    html = alex.get(f"/watched-pages?propose={klasio}").text
    assert 'name="pick" value="https://klasio.example.com/changelog"' not in html  # watched already: not proposed again
    assert 'name="pick" value="https://docs.klasio.example.com/"' in html


def test_the_watch_mode_is_the_admins(athena, alex):
    from athena.companions import watch_mode

    token = _token(alex.get("/watched-pages").text)
    r = alex.post("/watched-pages/mode", data={"token": token, "mode": "own"}, follow_redirects=False)
    assert r.headers["location"].startswith("/watched-pages?done=Saved") and watch_mode(athena.db) == "own"
    r = alex.post("/watched-pages/mode", data={"token": token, "mode": "builtin", "flow": "setup", "next": "tools"},
                  follow_redirects=False)
    assert r.headers["location"].startswith("/setup/tools") and watch_mode(athena.db) == "builtin"
    with _client(athena, "olu") as c:  # a Viewer sees it, can't change it
        html = c.get("/watched-pages").text
        assert 'name="mode" value="own"' not in html and "Set for every product" in html
        assert c.post("/watched-pages/mode", data={"token": _token(html), "mode": "off"}).status_code == 403
    with _client(athena, "priya") as c:  # a Lead can (round 8)
        html = c.get("/watched-pages").text
        assert 'name="mode" value="own"' in html
        c.post("/watched-pages/mode", data={"token": _token(html), "mode": "own"})
        assert watch_mode(athena.db) == "own"
    with _client(athena, "sam") as c:  # an Engineer watches their products' pages, but the mode is everyone's
        html = c.get("/watched-pages").text
        assert 'name="mode" value="off"' not in html and "Set for every product" in html
        assert c.post("/watched-pages/mode", data={"token": _token(html), "mode": "off"}).status_code == 403
        assert watch_mode(athena.db) == "own"
        engineers_work_cases_only(athena)
        assert c.get("/watched-pages").status_code == 403


def test_the_hand_over_leads_into_the_routines_flow(athena, alex):
    from athena.db import now

    klasio = _pid(athena, "klasio")
    with athena.db.session() as s:
        s.get(Product, klasio).onboarded_at = now()
    html = alex.get(f"/products/{klasio}?notice=Klasio+is+live.").text
    assert 'href="/routines/klasio?flow=setup"' in html and "Set up her routines" in html
    assert 'href="/routines/klasio?flow=setup"' not in alex.get(f"/products/{klasio}").text  # only right after it
