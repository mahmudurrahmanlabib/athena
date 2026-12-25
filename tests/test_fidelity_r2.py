"""Round 2, design fidelity and symmetry: the routes and saved fields this slice added or changed, and the markup the
symmetry fixes rely on (a footer after the form, the rail beside it, one input style, the shared hours screen)."""

from __future__ import annotations

import re

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from athena.config import FEATURES
from athena.db import AuditEvent
from athena.identity import CLI
from athena.profile import get_profile
from athena.runtime import Athena
from athena.web.app import create_app

from conftest import FakeClient, engineers_work_cases_only, make_config

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PW = "correct horse battery staple"


def token(html: str) -> str:
    m = re.search(r'name="token" value="([0-9a-f]+)"', html)
    assert m, "no CSRF token on the page"
    return m.group(1)


@pytest.fixture
def athena(tmp_path, monkeypatch) -> Athena:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    features = {name: True for name in FEATURES}
    features.pop("hybrid_search", None)  # needs an embeddings endpoint
    cfg = make_config(tmp_path, products=["Klasio", "Dokan"], features=features)
    a = Athena(cfg, client=FakeClient([]))
    a.accounts.hasher = FAST  # type: ignore[union-attr]
    for email, role, name in (("ada@example.com", "admin", "Ada Admin"), ("sam@example.com", "engineer", "Sam Rivera"),
                              ("nadia@example.com", "lead", "Nadia Karim")):
        user, temp = a.accounts.create(email=email, role=role, name=name, by=CLI)  # type: ignore[union-attr]
        a.accounts.change_password(user.id, temp, PW)  # type: ignore[union-attr]
    return a


def signed_in(athena: Athena, who: str) -> TestClient:
    c = TestClient(create_app(athena, run_loop=False))
    c.__enter__()
    assert c.post("/api/auth/login", json={"email": f"{who}@example.com", "password": PW}).status_code == 200
    return c


def user_id(athena: Athena, email: str) -> str:
    return next(p.id for p in athena.identity.all() if p.email == email)


# ----- add a product: the matched pair, the rail, the footer, one input style ----------------------------------------------


def test_add_a_product_keeps_name_and_line_together_and_the_footer_after_the_form(athena):
    c = signed_in(athena, "ada")
    html = c.get("/projects/new").text
    pair = html[html.index('class="fx-identity-fields"'):]
    pair = pair[:pair.index("</div>\n        </div>")]
    assert 'name="name"' in pair and 'name="description"' in pair  # stacked in one column, same width
    assert 'class="fx-split-rail"' in html and "Your other products keep running" in html and "Nothing goes live yet" in html
    assert 'class="fx-form-foot"' in html and "pj-foot" not in html  # not sticky over the cards any more
    # every text input has a type, so it gets the one input style (the channel was the browser's grey box)
    assert not re.findall(r"<input(?![^>]*\btype=)[^>]*>", html)
    assert 'type="text" id="f-channel" name="slack_channel"' in html
    assert '<link rel="stylesheet" href="/static/fidelity.css?v=' in html
    c.__exit__(None, None, None)


def test_untyped_inputs_get_the_input_style():
    css = (__import__("pathlib").Path(__file__).parent.parent / "src/athena/web/static/athena.css").read_text()
    assert "r2 fidelity" in css and "input:not([type])" in css


# ----- a project's one line, edited on its page ----------------------------------------------------------------------------


def test_a_lead_saves_the_line_about_a_project_and_the_name_stays(athena):
    from athena.access import set_user_projects

    k = athena.products.resolve("Klasio")
    set_user_projects(athena.db, user_id(athena, "nadia@example.com"), [k.id], by="test")
    lead = signed_in(athena, "nadia")
    page = lead.get(f"/products/{k.id}").text
    assert f'action="/products/{k.id}/about"' in page and 'name="description"' in page
    r = lead.post(f"/products/{k.id}/about", data={"token": token(page), "description": "  Online   classes for schools "},
                  follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith(f"/products/{k.id}")
    p = athena.products.get(k.id)
    assert p.description == "Online classes for schools" and p.name == "Klasio" and athena.products.resolve("Klasio").id == k.id
    with athena.db.session() as s:
        assert s.query(AuditEvent).filter(AuditEvent.action == "product.description_changed").count() == 1
    assert "Online classes for schools" in lead.get(f"/products/{k.id}").text
    lead.__exit__(None, None, None)


def test_only_those_who_edit_products_save_the_line_and_the_token_is_checked(athena):
    from athena.access import set_user_projects

    k = athena.products.resolve("Klasio")
    set_user_projects(athena.db, user_id(athena, "nadia@example.com"), [k.id], by="test")
    lead = signed_in(athena, "nadia")
    assert lead.post(f"/products/{k.id}/about", data={"token": "nope", "description": "x"}, follow_redirects=False).status_code in (400, 403)
    lead.__exit__(None, None, None)
    set_user_projects(athena.db, user_id(athena, "sam@example.com"), [k.id], by="test")
    sam = signed_in(athena, "sam")
    assert 'action="/products/' + k.id + '/about"' in sam.get(f"/products/{k.id}").text
    engineers_work_cases_only(athena)
    page = sam.get(f"/products/{k.id}").text
    assert 'action="/products/' + k.id + '/about"' not in page
    r = sam.post(f"/products/{k.id}/about", data={"token": token(sam.get("/account/profile").text), "description": "x"},
                 follow_redirects=False)
    assert r.status_code == 403 and (athena.products.get(k.id).description or "") != "x"
    sam.__exit__(None, None, None)


# ----- Settings → Projects: who "What X sees" opens on, and no lone card ---------------------------------------------------


def test_what_someone_sees_opens_on_a_person_with_projects(athena):
    from athena.access import set_user_projects

    k = athena.products.resolve("Klasio")
    set_user_projects(athena.db, user_id(athena, "sam@example.com"), [k.id], by="test")
    c = signed_in(athena, "ada")
    html = c.get("/settings/projects").text
    assert "What Sam sees" in html and "Change their products in People" in html
    assert 'class="pj-grid"' in html and "fx-card-state" in html  # the pill sits under the name in every card
    c.__exit__(None, None, None)


def test_an_engineer_without_projects_is_told_why_the_list_is_empty(athena):
    c = signed_in(athena, "sam")  # a Lead sees every product (round 8); an Engineer only the ones given to them
    html = c.get("/products").text
    assert "No products of yours yet" in html and "An Admin gives each person their products in People" in html
    c.__exit__(None, None, None)


# ----- the same working-hours screen on /welcome/hours and /account/hours -------------------------------------------------


def test_account_hours_is_the_welcome_screen_and_saves_its_fields(athena):
    sam = signed_in(athena, "sam")
    html = sam.get("/account/hours").text
    for piece in ('name="mon.start"', 'name="sun.end"', 'name="briefing_lead"', "Your week", "Why Athena asks",
                  "Enable working hours", 'aria-current="page"'):
        assert piece in html, piece
    r = sam.post("/account/hours", data={"token": token(html), "schedule_form": "1", "hours_enabled": "on", "timezone": "Asia/Dhaka",
                                         "day": ["mon", "tue", "wed", "sat"], **{f"{d}.start": "10:00" for d in ("mon", "tue", "wed", "sat")},
                                         **{f"{d}.end": "18:00" for d in ("mon", "tue", "wed")}, "sat.end": "14:00", "briefing_lead": "30"},
                 follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/account/hours?done=hours"
    p = get_profile(athena.db, user_id(athena, "sam@example.com"))
    assert p.working_days() == ["mon", "tue", "wed", "sat"] and p.ranges_on("sat")[0].end == "14:00" and p.days == ["mon", "tue", "wed"]
    assert p.timezone == "Asia/Dhaka" and p.briefing_at == "09:30"
    assert 'name="mon.start"' in sam.get("/welcome/hours").text  # the setup step renders the same partial
    sam.__exit__(None, None, None)


# ----- Your account → Security and Connected apps on the account chrome ---------------------------------------------------


def test_security_and_connected_apps_have_the_account_nav_and_kit_fields(athena):
    sam = signed_in(athena, "sam")
    sec = sam.get("/account").text
    assert 'aria-label="Your account"' in sec and "Change password" in sec and 'class="pw"' in sec
    assert 'id="f-new_password"' in sec and 'id="f-confirm_password"' in sec and 'class="panel stack"' not in sec
    apps = sam.get("/account/connections").text
    assert 'aria-label="Your account"' in apps and "Nothing connected yet" in apps
    for name in ("claude.ai", "Claude Code", "Codex", "Cursor"):
        assert name in apps, name
    assert 'data-client="code"' in apps and "claude mcp add --transport http athena" in apps
    sam.__exit__(None, None, None)


# ----- Settings → Access on the kit -----------------------------------------------------------------------------------------


def test_access_page_uses_kit_fields_and_still_saves(athena):
    c = signed_in(athena, "ada")
    html = c.get("/settings/access").text
    assert 'class="field-row fx-pair"' in html and 'role="switch"' in html and 'class="panel stack"' not in html
    r = c.post("/settings/access", data={"token": token(html), "password_min_length": "14", "session_hours": "12",
                                         "login_max_tries": "8", "login_window_minutes": "10", "temp_password_hours": "48",
                                         "totp_allowed": "on", "password_require_digit": "on"})
    assert r.status_code == 200
    s = athena.accounts.settings()  # type: ignore[union-attr]
    assert s.password_min_length == 14 and s.session_hours == 12 and s.temp_password_hours == 48
    assert s.password_require_digit and not s.password_require_symbol and not s.gravatar_lookup
    c.__exit__(None, None, None)


def test_case_page_shows_minutes_not_raw_iso_times(athena):
    import asyncio

    from conftest import message_event

    res = asyncio.run(athena.ingest(message_event("Quiz broke", thread="t1", key="m1", product="Klasio")))
    c = signed_in(athena, "ada")
    html = c.get(f"/cases/{res.case_id}").text
    assert not re.search(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", html.split("<main", 1)[1].split("Activity", 1)[-1])
    assert "Draft a reply" in html
    c.__exit__(None, None, None)


@pytest.mark.parametrize("path", ["/", "/approvals", "/knowledge", "/settings/health", "/settings/connections", "/settings/teams",
                                  "/settings/retention", "/settings/services", "/settings/sign-ins"])
def test_changed_pages_render(athena, path: str) -> None:
    c = signed_in(athena, "ada")
    r = c.get(path)
    assert r.status_code == 200 and "Traceback" not in r.text, path
    c.__exit__(None, None, None)
