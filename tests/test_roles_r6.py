"""Round 6: per-person edits on Settings → People, mainly promotion and demotion (web/people_roles.py).

Covers: the Role card (current role in words, the four roles with their levels, Promote/Demote/Change), the confirmation
that says exactly what changes before anything is saved, approval levels (the role's default, a lower account level,
a level per project), the last-Admin guards (demote, disable), demoting yourself, athena.yaml reviewers read-only (and
applied at start), audit + history + the person's notification, open sessions using the new role on their next
request, CSRF, Engineers refused (round 8: Leads manage People too, never an Admin: tests/test_roles_r8.py), the other small cards (name and title, email, sign out everywhere, the account
actions' confirmations), the People list's "…" menu, and that no chat tool changes roles.
"""

from __future__ import annotations

import re

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena import access as access_mod
from athena import notifications as notes
from athena.accounts import AccountError
from athena.config import ConnectorConfig
from athena.db import AuditEvent
from athena.db_access import ProductLevel
from athena.db_accounts import User
from athena.identity import CLI
from athena.profile import get_profile
from athena.runtime import Athena
from athena.scope import scope_for
from athena.web import people as people_mod
from athena.web.app import create_app

from conftest import FakeClient, make_config

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PW = "correct horse battery staple"
FETCH = {"X-Requested-With": "fetch"}


def _athena(tmp_path, monkeypatch, **features) -> Athena:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    monkeypatch.setitem(people_mod.INBOX_TYPES, "fake", ("Help desk", "email"))
    cfg = make_config(tmp_path, features={"accounts": True, **features}, products=["Klasio", "Dokan"],
                      connectors=[ConnectorConfig(type="fake", name="klasio-chat", product="klasio"),
                                  ConnectorConfig(type="fake", name="dokan-mail", product="dokan")])
    a = Athena(cfg, client=FakeClient([]))
    a.accounts.hasher = FAST
    for email, role, name in (("ada@example.com", "admin", "Ada Lovelace"), ("sam@example.com", "engineer", "Sam Rivera"),
                              ("kim@example.com", "lead", "Kim Park"), ("vic@example.com", "viewer", "Vic Stone")):
        user, temp = a.accounts.create(email=email, role=role, name=name, by=CLI)
        a.accounts.change_password(user.id, temp, PW)
    access_mod.set_user_projects(a.db, "sam", [_pid(a, "klasio")], by="test")
    access_mod.set_user_projects(a.db, "kim", [_pid(a, "klasio"), _pid(a, "dokan")], by="test")
    return a


@pytest.fixture
def athena(tmp_path, monkeypatch) -> Athena:
    return _athena(tmp_path, monkeypatch, team_scope=True)


def _client(athena: Athena, who: str = "ada") -> TestClient:
    c = TestClient(create_app(athena, run_loop=False))
    c.__enter__()
    r = c.post("/login", data={"email": f"{who}@example.com", "password": PW}, follow_redirects=False)
    assert r.status_code == 303, r.text
    return c


@pytest.fixture
def ada(athena):
    c = _client(athena)
    yield c
    c.__exit__(None, None, None)


def _token(c: TestClient, path: str = "/settings/users/invite") -> str:
    return c.get(path).text.split('name="token" value="')[1].split('"')[0]


def _pid(athena: Athena, slug: str) -> str:
    return next(p.id for p in athena.products.all() if p.slug == slug)


def _audit(athena: Athena, action: str) -> list[AuditEvent]:
    with athena.db.session() as s:
        return list(s.scalars(select(AuditEvent).where(AuditEvent.action == action).order_by(AuditEvent.id)))


def _role(athena: Athena, who: str) -> tuple[str, int]:
    p = athena.identity.get(who)
    return p.role, p.max_level


def _only_ada_is_admin(athena: Athena) -> None:
    for yaml_admin in ("cto", "sec"):  # conftest's athena.yaml reviewers at L5 are Admins too
        athena.accounts.update(yaml_admin, by=CLI, disabled=True)


# ----- the Role card and its confirmation ----------------------------------------------------------------------------


def test_role_card_says_the_role_in_words_and_offers_all_four(athena, ada):
    page = ada.get("/settings/users/sam").text
    line = "Works only the products an Admin or Lead gives them. Approves up to L3 there."
    assert 'id="pp-role-h">Role<' in page and line in page
    # one dropdown with the four roles, the current one picked; Save posts it straight away (confirm=yes)
    card = page[page.index('id="pp-role-h"'):page.index("Products and inboxes")]
    for role, label in (("admin", "Admin"), ("lead", "Lead"), ("engineer", "Engineer"), ("viewer", "Viewer")):
        assert re.search(rf'<option value="{role}" data-line="[^"]+"( selected)?>{label}</option>', card), label
    assert card.count("<option") == 4
    assert f'<option value="engineer" data-line="{line}" selected>' in card
    assert 'action="/settings/users/sam/role" data-quick-role' in page and 'name="confirm" value="yes"' in card


def test_promote_shows_exactly_what_changes_then_saves(athena, ada):
    klasio = _pid(athena, "klasio")
    page = ada.get("/settings/users/sam/role?role=lead")
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    text = page.text
    assert "Promote Sam Rivera to Lead?" in text
    assert ("Sam becomes a Lead: approves up to L4 on every product, sees every product and inbox, manages People and "
            "Settings (never an Admin’s account), looks after connections and Health and sets goals, routines and "
            "knowledge.") in text
    assert "Engineer" in text and "Approves up to L3 on Klasio" in text and "Approves up to L4 on every product" in text
    assert ("<b>Now also</b> sees every product and inbox; manages People and Settings (never an Admin’s account); looks "
            "after connections and Health; sets goals, routines and knowledge.") in text
    assert "Sam will see every product and inbox and can change anyone’s access except an Admin’s." in text
    assert "Sam gets a notification." in text and "Recorded in the audit log under Ada Lovelace" in text
    assert ">Promote Sam</button>" in text and 'name="confirm" value="yes"' in text
    assert _role(athena, "sam") == ("engineer", 3)  # looking changes nothing
    token = _token(ada)
    r = ada.post("/settings/users/sam/role", data={"token": token, "role": "lead", "level": "", "confirm": "yes"},
                 follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/settings/users/sam?done=role"
    assert _role(athena, "sam") == ("lead", 4) and scope_for(athena.identity.get("sam")).level_for(klasio) == 4
    last = _audit(athena, "user.updated")[-1]
    assert last.actor == "ada" and last.detail["from_role"] == "engineer" and last.detail["role"] == "lead"
    assert last.detail["from_level"] == 3 and last.detail["max_level"] == 4
    assert "promoted them from Engineer to Lead" in ada.get("/settings/users/sam").text


def test_demote_and_change_each_way(athena, ada):
    token = _token(ada)
    text = ada.get("/settings/users/kim/role?role=engineer").text
    assert "Demote Kim Park to Engineer?" in text and ">Demote Kim</button>" in text and "pp-confirm danger" in text
    assert ("<b>No longer</b> sees every product and inbox; manages People and Settings (never an Admin’s account); "
            "looks after connections and Health; sets goals, routines and knowledge.") in text
    assert "Drafts already waiting above L3 stay waiting for someone cleared for them." in text
    ada.post("/settings/users/kim/role", data={"token": token, "role": "engineer", "confirm": "yes"})
    assert _role(athena, "kim") == ("engineer", 3)
    # to a role that never approves
    text = ada.get("/settings/users/kim/role?role=viewer").text
    assert ("Kim becomes a Viewer: never approves, sees every product and inbox, sees the Admin pages (People, Settings, "
            "connections, Health) and changes nothing.") in text
    assert ("<b>No longer</b> approves anything; sees only the products an Admin or Lead gives them; works their "
            "products’ cases.") in text
    ada.post("/settings/users/kim/role", data={"token": token, "role": "viewer", "confirm": "yes"})
    assert _role(athena, "kim") == ("viewer", 0)
    # and back up the ladder
    ada.post("/settings/users/vic/role", data={"token": token, "role": "admin", "confirm": "yes"})
    assert _role(athena, "vic") == ("admin", 5)
    history = ada.get("/settings/users/kim").text
    assert "demoted them from Lead to Engineer" in history and "demoted them from Engineer to Viewer" in history
    assert "promoted them from Viewer to Admin" in ada.get("/settings/users/vic").text


def test_without_confirm_nothing_changes(athena, ada):
    token = _token(ada)
    r = ada.post("/settings/users/sam/role", data={"token": token, "role": "lead"})
    assert r.status_code == 200 and "Promote Sam Rivera to Lead?" in r.text and _role(athena, "sam")[0] == "engineer"
    r = ada.post("/settings/users/sam/role", headers=FETCH, data={"token": token, "role": "lead"})
    assert r.status_code == 409 and r.json()["confirm"]["button"] == "Promote Sam"
    assert _role(athena, "sam")[0] == "engineer"
    # the same role and level again: nothing to save, and the button says so
    text = ada.get("/settings/users/sam/role?role=engineer").text
    assert "Nothing would change" in text and "disabled>Save the level</button>" in text


# ----- approval levels ---------------------------------------------------------------------------------------------


def test_levels_default_from_the_role_with_an_override_within_it(athena, ada):
    token = _token(ada)
    klasio, dokan = _pid(athena, "klasio"), _pid(athena, "dokan")
    # a lower account level for a new Lead
    text = ada.get("/settings/users/sam/role?role=lead&level=2").text
    assert "Sam becomes a Lead: approves up to L2 on every product" in text
    ada.post("/settings/users/sam/role", data={"token": token, "role": "lead", "level": "2", "confirm": "yes"})
    assert _role(athena, "sam") == ("lead", 2)
    # above what the role allows is refused, whatever the form says
    r = ada.post("/settings/users/vic/role", headers=FETCH, data={"token": token, "role": "engineer", "level": "4",
                                                                  "confirm": "yes"})
    assert r.status_code == 422 and "approves at most L3" in r.json()["error"] and _role(athena, "vic")[0] == "viewer"
    r = ada.post("/settings/users/vic/role", headers=FETCH, data={"token": token, "role": "viewer", "level": "1", "confirm": "yes"})
    assert r.status_code == 422 and "never approves" in r.json()["error"]
    # per project (the existing product_levels model): Kim stays a Lead, L2 on Dokan only
    text = ada.get(f"/settings/users/kim/role?role=lead&lv:{dokan}=2").text
    assert "Change Kim’s approval level?" in text and "Approves up to L4 on Klasio and L2 on Dokan" in text
    ada.post("/settings/users/kim/role", data={"token": token, "role": "lead", "level": "", f"lv:{dokan}": "2", "confirm": "yes"})
    kim = scope_for(athena.identity.get("kim"))
    assert kim.level_for(klasio) == 4 and kim.level_for(dokan) == 2
    assert "set their approvals on Dokan to L2" in ada.get("/settings/users/kim").text
    # a demotion lowers a project's own level to the new role's most; "" goes back to the account level
    ada.post("/settings/users/kim/role", data={"token": token, "role": "engineer", f"lv:{klasio}": "4",
                                               f"lv:{dokan}": "", "confirm": "yes"})
    kim = scope_for(athena.identity.get("kim"))
    assert kim.level_for(klasio) == 3 and kim.level_for(dokan) == 3
    # an Admin approves on every project: their own per-project rows go
    text = ada.get("/settings/users/kim/role?role=admin").text
    assert "Their own per-product levels (Klasio) are cleared" in text and "approves up to L5 on every product" in text
    ada.post("/settings/users/kim/role", data={"token": token, "role": "admin", "confirm": "yes"})
    with athena.db.session() as s:
        assert not list(s.scalars(select(ProductLevel).where(ProductLevel.subject == "user:kim")))
    assert scope_for(athena.identity.get("kim")).level_for(dokan) == 5


def test_without_team_scope_levels_apply_everywhere_and_say_so(tmp_path, monkeypatch):
    athena = _athena(tmp_path, monkeypatch)
    c = _client(athena)
    try:
        text = c.get("/settings/users/sam/role?role=lead").text
        assert "Sam becomes a Lead: approves up to L4 on every product" in text
        assert 'name="lv:' not in c.get("/settings/users/sam").text  # per-project levels aren't applied yet
    finally:
        c.__exit__(None, None, None)


# ----- guards --------------------------------------------------------------------------------------------------------


def test_the_last_enabled_admin_is_never_demoted_or_disabled(athena, ada):
    _only_ada_is_admin(athena)
    token = _token(ada)
    page = ada.get("/settings/users/ada").text
    assert "You are the only enabled Admin. Make someone else an Admin first." in page
    assert '<select name="role" aria-label="Your role" data-current="admin" disabled>' in page
    r = ada.get("/settings/users/ada/role?role=lead", follow_redirects=False)
    assert r.status_code == 303 and "only%20enabled%20Admin" in r.headers["location"]
    r = ada.post("/settings/users/ada/role", headers=FETCH, data={"token": token, "role": "lead", "confirm": "yes"})
    assert r.status_code == 422 and "only enabled Admin" in r.json()["error"] and _role(athena, "ada")[0] == "admin"
    r = ada.post("/settings/users/ada/disable", headers=FETCH, data={"token": token})
    assert r.status_code == 422 and not athena.accounts.get("ada").disabled
    with pytest.raises(AccountError, match="last Admin"):  # the API and the CLI go through the same check
        athena.accounts.update("ada", by=CLI, role="lead")
    with pytest.raises(AccountError, match="last Admin"):
        athena.accounts.update("ada", by=CLI, disabled=True)
    listing = ada.get("/settings/users").text
    assert 'action="/settings/users/ada/role"' not in listing and "/settings/users/ada/delete" not in listing  # yourself
    assert "/settings/users/ada/disable" not in listing
    # with a second Admin, either may be demoted or disabled
    ada.post("/settings/users/kim/role", data={"token": token, "role": "admin", "confirm": "yes"})
    assert "Disable Kim Park?" in ada.get("/settings/users/kim/disable").text
    ada.post("/settings/users/kim/disable", data={"token": token, "confirm": "yes"})
    assert athena.accounts.get("kim").disabled
    assert ada.get("/settings/users/ada/disable", follow_redirects=False).status_code == 303  # yourself: never


def test_an_admin_demoting_themselves_is_warned_first(athena, ada):
    token = _token(ada)
    page = ada.get("/settings/users/ada").text
    assert "This is you. Only another Admin can make you an Admin again if you pick another role." in page
    text = ada.get("/settings/users/ada/role?role=lead").text
    assert "Demote yourself to Lead?" in text and "You are demoting yourself." in text and ">Demote myself</button>" in text
    assert "As a Lead you keep People and Settings but can’t change an Admin’s account" in text
    assert "only another Admin can make you an Admin again" in text
    r = ada.post("/settings/users/ada/role", data={"token": token, "role": "lead", "confirm": "yes"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/settings/users/ada?done=role"  # a Lead keeps People
    assert _role(athena, "ada") == ("lead", 4)
    assert ada.get("/settings/users").status_code == 200
    assert "demoted themselves from Admin to Lead" in people_mod.People(athena).history(
        athena.accounts.get("ada"), {"ada": "Ada Lovelace"}, {}, people_mod.ZoneInfo("UTC"))[0]["text"]
    # down to Engineer: People goes as soon as it is saved
    text = ada.get("/settings/users/ada/role?role=engineer").text
    assert "As an Engineer you lose People and Settings, this page included" in text
    r = ada.post("/settings/users/ada/role", data={"token": token, "role": "engineer", "confirm": "yes"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/account?done=role"
    assert ada.get("/settings/users").status_code == 403  # the very next request knows


def test_athena_yaml_reviewers_are_read_only_here(athena, ada):
    token = _token(ada)
    page = ada.get("/settings/users/agent").text
    assert "is a reviewer in athena.yaml, so their role is read-only here" in page
    assert "Change it in athena.yaml under <code>reviewers</code>" in page and "/settings/config?s=reviewers" in page
    assert 'action="/settings/users/agent/role"' not in page
    r = ada.get("/settings/users/agent/role?role=lead", follow_redirects=False)
    assert r.status_code == 303 and "athena.yaml" in r.headers["location"]
    r = ada.post("/settings/users/agent/role", headers=FETCH, data={"token": token, "role": "lead", "confirm": "yes"})
    assert r.status_code == 422 and "come from athena.yaml" in r.json()["error"]
    assert ada.patch("/api/users/agent", json={"role": "lead"}).status_code == 422
    assert _role(athena, "agent") == ("engineer", 3)
    listing = ada.get("/settings/users").text
    assert 'action="/settings/users/agent/role"' not in listing and "/settings/users/agent/delete" not in listing
    # what isn't in athena.yaml stays the database's: projects, and the account switch
    ada.post("/settings/users/agent/disable", data={"token": token})
    assert athena.accounts.get("agent").disabled
    # and a change in athena.yaml applies at the next start
    athena.config.reviewer("lead").role = "support_engineer"  # an old name in athena.yaml still loads (round 8)
    athena.accounts.seed_from_reviewers(athena.config.reviewers)
    assert _role(athena, "lead") == ("engineer", 3)
    assert _audit(athena, "user.updated")[-1].actor == "athena.yaml"


def test_athena_yaml_never_demotes_the_last_admin(athena):
    athena.accounts.update("cto", by=CLI, disabled=True)
    with athena.db.session() as s:
        s.get(User, "ada").role = "lead"
    athena.config.reviewer("sec").max_level = 3  # sec would become an Engineer
    athena.accounts.seed_from_reviewers(athena.config.reviewers)
    assert _role(athena, "sec") == ("admin", 5)


# ----- audit, notification, sessions ---------------------------------------------------------------------------------


def test_the_person_is_notified_and_sees_it_in_their_bell(athena, ada):
    token = _token(ada)
    ada.post("/settings/users/sam/role", data={"token": token, "role": "lead", "confirm": "yes"})
    items = [i for i in notes.for_principal(athena, athena.identity.get("sam")) if i["kind"] == "role"]
    assert len(items) == 1 and items[0]["title"] == "You’re now a Lead" and items[0]["tone"] == "ok"
    assert items[0]["detail"] == "Ada Lovelace promoted you from Engineer to Lead. You approve up to L4."
    assert items[0]["href"] == "/account" and items[0]["unread"]
    ada.post("/settings/users/sam/role", data={"token": token, "role": "lead", "level": "2", "confirm": "yes"})
    titles = [i["title"] for i in notes.for_principal(athena, athena.identity.get("sam")) if i["kind"] == "role"]
    assert titles == ["You now approve up to L2", "You’re now a Lead"]
    sam = _client(athena, "sam")
    try:
        got = sam.get("/api/me/notifications").json()["items"]
        assert any(i["kind"] == "role" and i["title"] == "You now approve up to L2" for i in got)
    finally:
        sam.__exit__(None, None, None)
    # Nobody else is told, and what you do to yourself isn't news to you
    assert not [i for i in notes.for_principal(athena, athena.identity.get("kim")) if i["kind"] == "role"]
    athena.accounts.update("ada", by="ada", role="admin", max_level=4)
    assert not [i for i in notes.for_principal(athena, athena.identity.get("ada")) if i["kind"] == "role"]


def test_open_sessions_use_the_new_role_on_their_next_request(athena, ada):
    token = _token(ada)
    kim = _client(athena, "kim")
    try:
        assert kim.get("/api/auth/session").json()["user"]["role"] == "lead"
        assert kim.get("/settings/users").status_code == 200  # Leads manage People too (round 8)
        ada.post("/settings/users/kim/role", data={"token": token, "role": "engineer", "confirm": "yes"})
        assert kim.get("/api/auth/session").json()["user"]["role"] == "engineer"  # same session, no sign-in again
        assert kim.get("/settings/users").status_code == 403
        ada.post("/settings/users/kim/role", data={"token": token, "role": "viewer", "confirm": "yes"})
        user = kim.get("/api/auth/session").json()["user"]
        assert user["role"] == "viewer" and user["max_level"] == 0 and user["reviewer"] is False
        assert kim.get("/settings/users").status_code == 200  # Viewers look
        r = kim.post("/settings/users/sam/disable", data={"token": _token(kim, "/account")})
        assert r.status_code == 403 and r.json()["detail"] == "Viewers can look but not change anything"
    finally:
        kim.__exit__(None, None, None)


def test_csrf_and_engineers_are_refused(athena, ada):
    r = ada.post("/settings/users/sam/role", data={"token": "forged", "role": "lead", "confirm": "yes"})
    assert r.status_code == 403 and _role(athena, "sam")[0] == "engineer"
    assert ada.post("/settings/users/sam/sign-out", data={"token": "forged"}).status_code == 403
    sam = _client(athena, "sam")
    try:
        token = _token(sam, "/account")
        for path in ("/settings/users/kim/role?role=lead", "/settings/users/kim/disable", "/settings/users/kim/sign-out",
                     "/settings/users/kim/reset-password", "/settings/users"):
            assert sam.get(path).status_code == 403, path
        for path in ("/settings/users/kim/role", "/settings/users/kim/sign-out", "/settings/users/kim/disable",
                     "/settings/users/sam/role"):
            assert sam.post(path, data={"token": token, "role": "admin", "confirm": "yes"}).status_code == 403, path
        assert sam.patch("/api/users/sam", json={"role": "admin"}).status_code == 403
    finally:
        sam.__exit__(None, None, None)
    assert _role(athena, "sam")[0] == "engineer" and _role(athena, "kim")[0] == "lead"


# ----- the other cards -----------------------------------------------------------------------------------------------


def test_name_title_and_email_cards(athena, ada):
    token = _token(ada)
    page = ada.get("/settings/users/sam").text
    assert 'id="pp-name-h">Name and title<' in page and 'id="pp-email-h">Email<' in page and 'name="title"' in page
    r = ada.post("/settings/users/sam", data={"token": token, "name": "Sam R. Rivera", "title": "Support engineer, Klasio"},
                 follow_redirects=False)
    assert r.headers["location"] == "/settings/users/sam?done=details"
    assert athena.accounts.get("sam").name == "Sam R. Rivera" and get_profile(athena.db, "sam").title == "Support engineer, Klasio"
    assert athena.accounts.get("sam").email == "sam@example.com"  # a card posts only its own fields
    r = ada.post("/settings/users/sam", data={"token": token, "email": "  Sam.New@Example.COM "}, follow_redirects=False)
    assert athena.accounts.get("sam").email == "sam.new@example.com"
    r = ada.post("/settings/users/sam", headers=FETCH, data={"token": token, "email": "KIM@example.com"})
    assert r.status_code == 422 and "already exists" in r.json()["error"]
    r = ada.post("/settings/users/sam", headers=FETCH, data={"token": token, "email": "not-an-email"})
    assert r.status_code == 422
    # a role sneaked into a details form is ignored: roles change through the Role card only
    ada.post("/settings/users/sam", data={"token": token, "name": "Sam Rivera", "role": "admin", "max_level": "5"})
    assert _role(athena, "sam")[0] == "engineer"
    history = ada.get("/settings/users/sam").text
    assert "changed their title" in history and "changed email" in history


def test_sign_out_everywhere(athena, ada):
    sam = _client(athena, "sam")
    try:
        assert sam.get("/api/auth/session").status_code == 200
        text = ada.get("/settings/users/sam/sign-out").text
        assert "Sign Sam Rivera out everywhere?" in text and "Sam has 1 open session." in text and "Their password stays" in text
        ada.post("/settings/users/sam/sign-out", data={"token": _token(ada), "confirm": "yes"})
        assert sam.get("/api/auth/session").status_code == 401
        assert athena.accounts.login("sam@example.com", PW).ok  # the password still works
        assert _audit(athena, "user.signed_out")[-1].detail["user_id"] == "sam"
        assert "signed them out everywhere" in ada.get("/settings/users/sam").text
    finally:
        sam.__exit__(None, None, None)
    # your own: every other session ends, this one stays
    other = _client(athena, "ada")
    try:
        assert "Sign out your other sessions?" in ada.get("/settings/users/ada/sign-out").text
        ada.post("/settings/users/ada/sign-out", data={"token": _token(ada), "confirm": "yes"})
        assert other.get("/api/auth/session").status_code == 401 and ada.get("/api/auth/session").status_code == 200
    finally:
        other.__exit__(None, None, None)


def test_account_actions_open_their_confirmation(athena, ada):
    token = _token(ada)
    page = ada.get("/settings/users/sam").text
    for href in ("/settings/users/sam/reset-password", "/settings/users/sam/sign-out", "/settings/users/sam/disable"):
        assert f'href="{href}"' in page, href
    text = ada.get("/settings/users/sam/reset-password").text
    assert "Make a new temporary password for Sam Rivera?" in text and "You see the new one once, here" in text
    r = ada.post("/settings/users/sam/reset-password", data={"token": token, "confirm": "yes"})
    assert "New temporary password for Sam. Shown only now." in r.text
    text = ada.get("/settings/users/sam/disable").text
    assert "Disable Sam Rivera?" in text and ">Disable Sam</button>" in text
    assert "/settings/users/sam/enable" not in text
    ada.post("/settings/users/sam/disable", data={"token": token, "confirm": "yes"})
    assert "Turn Sam Rivera’s account back on?" in ada.get("/settings/users/sam/enable").text
    r = ada.get("/settings/users/sam/reset-2fa", follow_redirects=False)
    assert r.status_code == 303 and "two-factor" in r.headers["location"]
    with athena.db.session() as s:
        s.get(User, "kim").totp_enabled = True
    assert "Turn off two-factor sign-in for Kim Park?" in ada.get("/settings/users/kim/reset-2fa").text
    assert ada.get("/settings/users/sam/nonsense").status_code == 404


def test_people_list_changes_a_role_in_one_step(athena, ada):
    listing = ada.get("/settings/users").text
    assert 'aria-label="Role for Sam Rivera" data-current="engineer"' in listing
    assert 'action="/settings/users/kim/role" data-quick-role' in listing and 'name="next" value="list"' in listing
    assert 'href="/settings/users/sam/delete"' in listing and 'aria-label="Delete Sam Rivera"' in listing
    assert 'action="/settings/users/ada/role"' not in listing and "/settings/users/ada/delete" not in listing  # yourself
    r = ada.post("/settings/users/kim/role", data={"token": _token(ada), "role": "engineer", "confirm": "yes",
                                                   "next": "list"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/settings/users?done=role&who=Kim%20Park"
    assert _role(athena, "kim")[0] == "engineer"
    assert "Saved Kim Park’s role." in ada.get(r.headers["location"]).text
    # the older confirmation page still works for links people kept: on Kim's own page (round 9: no list beside it)
    text = ada.get("/settings/users/kim/role?role=viewer").text
    assert "Demote Kim Park to Viewer?" in text and 'class="pp-row-wrap"' not in text and 'href="/settings/users"' in text


def test_an_admin_deletes_an_account_for_good(athena, ada):
    token = _token(ada)
    assert access_mod.user_projects(athena.db, "sam")  # Sam is on a project before
    text = ada.get("/settings/users/sam/delete").text
    assert "Delete Sam Rivera?" in text and "removed for good" in text and ">Delete Sam</button>" in text
    r = ada.post("/settings/users/sam/delete", data={"token": token, "confirm": "yes"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/settings/users?done=deleted")
    assert athena.accounts.get("sam") is None
    assert access_mod.user_projects(athena.db, "sam") == []
    assert "Deleted Sam Rivera’s account." in ada.get(r.headers["location"]).text
    assert ada.get("/settings/users/sam").status_code == 404
    from sqlalchemy import select

    from athena.db import AuditEvent
    with athena.db.session() as s:
        actors = s.scalars(select(AuditEvent.actor).where(AuditEvent.action == "user.deleted")).all()
    assert actors == ["ada"]
    # never yourself, never the last Admin, never an athena.yaml reviewer
    assert ada.get("/settings/users/ada/delete", follow_redirects=False).status_code == 303
    r = ada.post("/settings/users/ada/delete", headers=FETCH, data={"token": token})
    assert r.status_code == 422 and athena.accounts.get("ada") is not None
    r = ada.post("/settings/users/agent/delete", headers=FETCH, data={"token": token})
    assert r.status_code == 422 and "athena.yaml" in r.json()["error"]
    with pytest.raises(AccountError, match="last Admin"):
        _only_ada_is_admin(athena)
        athena.accounts.delete("ada", by=CLI)  # a Lead (kim) is refused before that: tests/test_roles_r8.py


def test_role_changes_stay_out_of_chat(athena):
    names = {t for t in athena.toolbox.tools}
    assert not [n for n in names if any(w in n for w in ("role", "promote", "demote", "level"))], names
    prompt = athena.brain.system_prompt
    assert "You never change anyone's role or approval level" in prompt and "Athena → People → the person → Role" in prompt


def test_inboxes_and_projects_still_save_from_the_same_page(athena, ada):
    klasio, dokan = _pid(athena, "klasio"), _pid(athena, "dokan")
    r = ada.post("/settings/users/sam/projects", headers=FETCH,
                 data={"token": _token(ada), "project": [klasio, dokan], "inbox": ["klasio-chat"]})
    assert r.json()["ok"] and access_mod.user_projects(athena.db, "sam") == sorted([klasio, dokan])
    assert access_mod.user_inboxes(athena.db, "sam") == []  # every inbox of their projects
