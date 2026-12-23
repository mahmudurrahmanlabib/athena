"""Settings → People, Invite people and Teams (the people slice of the redesign), and the C4 API.

Covers: the list and its filters, one person's access (role, projects and inboxes, per-project levels, auto-send
permission, password reset shown once, two-factor, disable), the invite flow (paste many, skip what can't be made,
show each temporary password once with the sign-in link copied separately), the audit trail, Teams as a shortcut,
and POST /api/users/{id}/projects, POST /api/users/{id}/inboxes, PUT /api/users/{id}/auto-send-permission.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena import access as access_mod
from athena.config import ConnectorConfig
from athena.db import AuditEvent
from athena.db_accounts import User
from athena.identity import CLI
from athena.profile import get_profile, update_profile
from athena.runtime import Athena
from athena.scope import scope_for
from athena.web import people as people_mod
from athena.web.app import create_app
from athena.web.people import Inbox, inbox_selection, name_from_email, parse_emails

from conftest import FakeClient, make_config

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PW = "correct horse battery staple"
FETCH = {"X-Requested-With": "fetch"}


def _athena(tmp_path, monkeypatch, **features) -> Athena:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    monkeypatch.setitem(people_mod.INBOX_TYPES, "fake", ("Help desk", "email"))  # the test connector counts as an inbox
    cfg = make_config(tmp_path, features={"accounts": True, **features}, products=["Klasio", "Dokan"],
                      connectors=[ConnectorConfig(type="fake", name="klasio-chat", product="klasio"),
                                  ConnectorConfig(type="fake", name="klasio-mail", product="Klasio", url="https://help.example.com/x"),
                                  ConnectorConfig(type="fake", name="dokan-mail", product="dokan"),
                                  ConnectorConfig(type="fake", name="loose")])
    a = Athena(cfg, client=FakeClient([]))
    a.accounts.hasher = FAST
    for email, role, name in (("ada@example.com", "admin", "Ada Lovelace"), ("sam@example.com", "engineer", "Sam Rivera"),
                              ("tom@example.com", "viewer", "Tom Becker"), ("kim@example.com", "lead", "Kim Park")):
        user, temp = a.accounts.create(email=email, role=role, name=name, by=CLI)
        a.accounts.change_password(user.id, temp, PW)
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
        return list(s.scalars(select(AuditEvent).where(AuditEvent.action == action)))


# ----- small pieces --------------------------------------------------------------------------------------------------


def test_parse_emails_and_name_guess():
    assert parse_emails("Priya.Das@Example.com, <omar@example.com>;\nmailto:lee@example.com priya.das@example.com") == [
        "priya.das@example.com", "omar@example.com", "lee@example.com"]
    assert name_from_email("priya.das@example.com") == "Priya Das" and name_from_email("sam+x@example.com") == "Sam"


def test_inbox_selection_stores_all_or_exactly_the_ticked_ones():
    cat = [Inbox("a1", "fake", "A", "email", "", "pa"), Inbox("a2", "fake", "A", "email", "", "pa"),
           Inbox("b1", "fake", "B", "email", "", "pb"), Inbox("x", "fake", "X", "email", "", None)]
    assert inbox_selection({"pa"}, ["a1", "a2", "x"], cat) == []  # everything reachable: "every inbox"
    assert inbox_selection({"pa"}, ["a1", "x"], cat) == ["a1", "x"]
    assert inbox_selection({"pa"}, ["a1", "b1"], cat) == ["a1"]  # b1's project isn't theirs
    assert inbox_selection({"pa", "pb"}, ["a1"], cat) == ["a1", "b1"]  # a project with nothing ticked counts as all of it


def test_inbox_catalog_maps_connectors_to_projects(athena):
    cat = {i.name: i for i in people_mod.inbox_catalog(athena)}
    assert cat["klasio-chat"].product_id == cat["klasio-mail"].product_id == _pid(athena, "klasio")
    assert cat["dokan-mail"].product_id == _pid(athena, "dokan") and cat["loose"].product_id is None
    assert cat["klasio-mail"].detail == "help.example.com · klasio-mail" and "desk" not in cat  # conftest's desk isn't mapped


def test_working_inboxes_resolve_every_inbox_of_their_projects(athena):
    klasio = _pid(athena, "klasio")
    assert people_mod.working_inboxes(athena, "sam") == []
    access_mod.set_user_projects(athena.db, "sam", [klasio], by="ada")
    assert [i.name for i in people_mod.working_inboxes(athena, "sam")] == ["klasio-chat", "klasio-mail"]
    access_mod.set_user_inboxes(athena.db, "sam", ["klasio-mail"], by="ada")
    assert [i.name for i in people_mod.working_inboxes(athena, "sam")] == ["klasio-mail"]


# ----- the list ----------------------------------------------------------------------------------------------------


def test_people_list_filters_and_search(athena, ada):
    athena.accounts.create(email="priya@example.com", role="engineer", name="Priya Das", by="ada")
    athena.accounts.update("tom", by="ada", disabled=True)
    page = ada.get("/settings/users").text
    assert "Invite people" in page and "Priya Das" in page and "Invited" in page and "Disabled" in page
    assert "Never signed in · password under an hour old" in page and "No products" in page and "Every product" in page
    assert 'class="seg" aria-label="Show"' in page and "Needs a password" in page
    needs = ada.get("/settings/users?show=needs").text
    assert "Priya Das" in needs and "Sam Rivera" not in needs and "No password yet" in needs  # yaml reviewers have none
    admins = ada.get("/settings/users?show=admins").text
    assert "Ada Lovelace" in admins and "Priya Das" not in admins
    disabled = ada.get("/settings/users?show=disabled").text
    assert "Tom Becker" in disabled and "Sam Rivera" not in disabled
    assert "Sam Rivera" in ada.get("/settings/users?q=rivera").text and "Kim Park" not in ada.get("/settings/users?q=rivera").text
    assert "Nobody matches this filter" in ada.get("/settings/users?q=nobody-at-all").text
    assert ada.get("/settings/users/nobody").status_code == 404


def test_people_pages_are_for_admins_and_leads(athena):
    c = _client(athena, "sam")  # an Engineer
    try:
        for path in ("/settings/users", "/settings/users/sam", "/settings/users/invite", "/api/users/sam/access"):
            assert c.get(path).status_code == 403, path
        assert c.post("/api/users/sam/projects", json={"product_ids": []}).status_code == 403
        assert c.put("/api/users/sam/auto-send-permission", json={"permitted": False}).status_code == 403
    finally:
        c.__exit__(None, None, None)
    c = _client(athena, "kim")  # a Lead (round 8)
    try:
        for path in ("/settings/users", "/settings/users/sam", "/settings/users/invite", "/api/users/sam/access"):
            assert c.get(path).status_code == 200, path
        assert c.post("/api/users/sam/projects", json={"product_ids": []}).status_code == 200
    finally:
        c.__exit__(None, None, None)


def test_status_words_and_temporary_password_age(athena, ada):
    priya, _ = athena.accounts.create(email="priya@example.com", role="engineer", name="Priya Das", by="ada")
    page = ada.get("/settings/users/priya").text
    assert "Invited" in page and "Temporary, made under an hour ago by Ada Lovelace" in page and "more if unused" in page
    with athena.db.session() as s:
        s.get(User, "priya").temp_password_at -= timedelta(hours=73)
    page = ada.get("/settings/users/priya").text
    assert "Password expired" in page and "It expired" in page and "Make a new one" in page
    assert "Never signed in · password expired 1 hour ago" in ada.get("/settings/users").text
    athena.accounts.reset_password("sam", by="ada")
    with athena.db.session() as s:
        s.get(User, "sam").last_login_at = s.get(User, "sam").created_at
    assert "Must change password" in ada.get("/settings/users/sam").text
    # a reviewer copied from athena.yaml: no email, no password
    page = ada.get("/settings/users/lead").text
    assert "No password yet" in page and "Copied from athena.yaml" in page and "Set a temporary password" in page


# ----- one person ----------------------------------------------------------------------------------------------------


def test_admin_sees_their_own_page_without_account_actions(ada):
    page = ada.get("/settings/users/ada").text
    assert "This is you" in page and 'href="/account"' in page and "/settings/users/ada/reset-password" not in page
    assert "Admins see every product and inbox" in page and "/settings/users/ada/disable" not in page
    # their own role can change (round 6), with a warning first: tests/test_roles_r6.py
    assert "This is you. Only another Admin can make you an Admin again" in page


def test_person_page_shows_projects_inboxes_levels_and_replies(athena, ada):
    klasio = _pid(athena, "klasio")
    access_mod.set_user_projects(athena.db, "sam", [klasio], by="ada")
    page = ada.get("/settings/users/sam").text
    assert "Switches save as you click, a role when you press Save; Delete, Disable and password resets ask first." in page
    assert "Products and inboxes" in page and "1 product · 2 inboxes" in page and "2 of 2 inboxes · up to L3" in page
    assert f'name="level:{klasio}" value="4"' in page and 'value="4" disabled' in page  # above an Engineer's cap
    assert "No access. Dokan doesn’t appear for Sam." in page and "Inboxes not tied to a product" in page
    assert "May let Athena send their replies" in page and "Refunds, restarts and deletes (L4 and up) always wait" in page
    assert "Auto-send is off for this whole install" in page and "features: {auto_send: true}" in page
    tom = ada.get("/settings/users/tom").text
    assert "never approves customer replies, so there is nothing for Athena to send" in tom and "pp-lv" not in tom


def test_projects_form_saves_projects_inboxes_and_levels_and_audits_them(athena, ada):
    klasio, dokan = _pid(athena, "klasio"), _pid(athena, "dokan")
    token = _token(ada)
    r = ada.post("/settings/users/sam/projects", headers=FETCH,
                 data={"token": token, "project": [klasio], "inbox": ["klasio-chat"], f"level:{klasio}": "2"})
    assert r.status_code == 200 and r.json()["ok"] and set(r.json()["changed"]) == {"projects", "inboxes", f"level:{klasio}"}
    assert access_mod.user_projects(athena.db, "sam") == [klasio]
    assert access_mod.user_inboxes(athena.db, "sam") == ["klasio-chat"]  # klasio-mail and loose unticked
    assert scope_for(athena.identity.get("sam")).level_for(klasio) == 2
    # the same again changes nothing, so nothing new is audited
    n = len(_audit(athena, "access.product_level_set"))
    r = ada.post("/settings/users/sam/projects", headers=FETCH,
                 data={"token": token, "project": [klasio], "inbox": ["klasio-chat"], f"level:{klasio}": "2"})
    assert r.json()["changed"] == [] and len(_audit(athena, "access.product_level_set")) == n
    # every reachable inbox ticked means "every inbox"; a level above the cap is refused
    r = ada.post("/settings/users/sam/projects", headers=FETCH,
                 data={"token": token, "project": [klasio, dokan], "inbox": ["klasio-chat", "klasio-mail", "dokan-mail", "loose"]})
    assert r.json()["ok"] and access_mod.user_inboxes(athena.db, "sam") == []
    r = ada.post("/settings/users/sam/projects", headers=FETCH, data={"token": token, "project": [klasio], f"level:{klasio}": "4"})
    assert r.status_code == 422 and "up to L3" in r.json()["error"]
    # without the script: a redirect back to the person, and the history says what happened in words
    r = ada.post("/settings/users/sam/projects", data={"token": token, "project": [dokan]}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/settings/users/sam?done=projects"
    page = ada.get("/settings/users/sam").text
    assert "gave them Dokan" in page and "set their approvals on Klasio to L2" in page and "History and sign-ins" in page
    assert ada.post("/settings/users/ada/projects", headers=FETCH, data={"token": token}).status_code == 422  # Admins: nothing to assign


def test_role_change_resets_the_level_to_the_roles_cap(athena, ada):
    token = _token(ada)
    r = ada.post("/settings/users/sam/role", headers=FETCH, data={"token": token, "role": "lead"})
    assert r.status_code == 409 and athena.identity.get("sam").role == "engineer"  # it asks first (round 6)
    r = ada.post("/settings/users/sam/role", headers=FETCH, data={"token": token, "role": "lead", "confirm": "yes"})
    assert r.json()["ok"] and athena.identity.get("sam").role == "lead" and athena.identity.get("sam").max_level == 4
    assert [e.detail.get("role") for e in _audit(athena, "user.updated")][-1] == "lead"
    assert "promoted them from Engineer to Lead" in ada.get("/settings/users/sam").text
    r = ada.post("/settings/users/sam/role", headers=FETCH, data={"token": token, "role": "boss", "confirm": "yes"})
    assert r.status_code == 422
    athena.accounts.update("kim", by="ada", role="admin", max_level=5)
    r = ada.post("/settings/users/kim/role", data={"token": token, "role": "admin", "confirm": "yes"}, follow_redirects=False)
    assert r.headers["location"] == "/settings/users/kim?done=role"  # unchanged is fine


def test_auto_send_permission_is_admin_only_and_audited(athena, ada):
    token = _token(ada)
    r = ada.post("/settings/users/sam/auto-send", headers=FETCH, data={"token": token})  # the switch posts nothing when off
    assert r.json()["ok"] and get_profile(athena.db, "sam").auto_send_permitted is False
    assert _audit(athena, "user.auto_send_permission")[-1].detail == {"user_id": "sam", "permitted": False}
    page = ada.get("/settings/users/sam").text
    assert "and Sam doesn’t see the option" in page and "stopped Athena sending their replies" in page
    r = ada.post("/settings/users/sam/auto-send", headers=FETCH, data={"token": token, "permitted": "on"})
    assert r.json()["ok"] and get_profile(athena.db, "sam").auto_send_permitted is True
    update_profile(athena.db, "sam", by="sam", auto_send="routine")
    page = ada.get("/settings/users/sam").text
    assert "Sam’s own choice right now. Only Sam can change it." in page and 'aria-label="Sam chose: Routine replies only"' in page
    r = ada.post("/settings/users/tom/auto-send", headers=FETCH, data={"token": token, "permitted": "on"})
    assert r.status_code == 422 and "nothing for Athena to send" in r.json()["error"]


def test_reset_password_is_shown_once_and_signs_them_out(athena, ada):
    sam = _client(athena, "sam")
    try:
        token = _token(ada)
        r = ada.post("/settings/users/sam/reset-password", data={"token": token})
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        temp = r.text.split('<code class="secret">')[1].split("<")[0]
        assert "New temporary password for Sam. Shown only now." in r.text and "Copy password" in r.text
        assert "There is no self-service reset anywhere" in r.text and 'data-replace-url="/settings/users/sam"' in r.text
        assert sam.get("/api/auth/session").status_code == 401  # signed out everywhere
        assert athena.accounts.login("sam@example.com", temp).ok
        assert temp not in ada.get("/settings/users/sam").text  # never shown again
        r = ada.post("/settings/users/ada/reset-password", data={"token": token}, follow_redirects=False)
        assert "error=" in r.headers["location"] and "Your%20account" in r.headers["location"]
    finally:
        sam.__exit__(None, None, None)


def test_two_factor_disable_and_details(athena, ada):
    token = _token(ada)
    r = ada.post("/settings/users/sam/reset-2fa", data={"token": token}, follow_redirects=False)
    assert "error=" in r.headers["location"]  # not on
    with athena.db.session() as s:
        s.get(User, "sam").totp_enabled = True
    assert "On, with an authenticator app" in ada.get("/settings/users/sam").text
    r = ada.post("/settings/users/sam/reset-2fa", data={"token": token}, follow_redirects=False)
    assert r.headers["location"] == "/settings/users/sam?done=reset-2fa" and not athena.accounts.get("sam").totp_enabled
    assert ada.post("/settings/users/sam/disable", data={"token": token}).status_code == 200
    assert athena.accounts.get("sam").disabled and "Account is disabled" in ada.get("/settings/users/sam").text
    assert "turned the account off" in ada.get("/settings/users/sam").text
    ada.post("/settings/users/sam/enable", data={"token": token})
    assert not athena.accounts.get("sam").disabled
    r = ada.post("/settings/users/sam", data={"token": token, "name": "Sam R. Rivera", "email": "sam.rivera@example.com",
                                              "slack_user_id": "U9"}, follow_redirects=False)
    assert r.headers["location"] == "/settings/users/sam?done=details"
    u = athena.accounts.get("sam")
    assert u.name == "Sam R. Rivera" and u.email == "sam.rivera@example.com" and u.slack_user_id == "U9"
    assert ada.post("/settings/users/sam/nonsense", data={"token": token}).status_code == 404
    assert ada.post("/settings/users/sam/disable", data={"token": "forged"}).status_code == 403


# ----- inviting --------------------------------------------------------------------------------------------------------


def test_invite_reviews_the_pasted_emails_and_skips_what_cant_be_made(athena, ada):
    athena.accounts.update_settings({"allowed_email_domains": ["example.com"]}, by="ada")
    assert ada.get("/settings/users/new").url.path == "/settings/users/invite"
    page = ada.get("/settings/users/invite").text
    assert "Paste at least one email on example.com to make an account." in page and "Create accounts" in page
    assert "People and access" in page and "Share passwords" in page
    token = _token(ada, "/settings/users/invite")
    r = ada.post("/settings/users/invite", data={"token": token, "action": "review",
                                                 "emails": "priya.das@example.com, jordan@gmail.com sam@example.com nope"})
    assert r.status_code == 200
    assert "jordan@gmail.com isn’t on an allowed domain (example.com), so no account will be made for it." in r.text
    assert "sam@example.com already has an account" in r.text and "nope isn’t an email address" in r.text
    assert 'name="person" value="priya.das@example.com"' in r.text and 'value="Priya Das"' in r.text
    assert "Create 1 account" in r.text and "will be skipped" in r.text and "No products yet" in r.text
    # removing a chip keeps everything else (and the card's settings)
    r = ada.post("/settings/users/invite", data={"token": token, "person": "priya.das@example.com", "skipped": ["jordan@gmail.com"],
                                                 "name:priya.das@example.com": "Priya D.", "role:priya.das@example.com": "lead",
                                                 "remove": "jordan@gmail.com"})
    assert "jordan@gmail.com" not in r.text and 'value="Priya D."' in r.text and '<option value="lead" data-label="Lead"' in r.text
    r = ada.post("/settings/users/invite", data={"token": token, "action": "create", "emails": "jordan@gmail.com"})
    assert r.status_code == 422 and "Paste at least one email on example.com" in r.text


def test_invite_creates_accounts_with_access_and_shows_each_password_once(athena, ada):
    klasio, dokan = _pid(athena, "klasio"), _pid(athena, "dokan")
    token = _token(ada, "/settings/users/invite")
    r = ada.post("/settings/users/invite", data={
        "token": token, "action": "create", "person": ["priya.das@example.com", "omar@example.com", "eli@example.com"],
        "name:priya.das@example.com": "Priya Das", "role:priya.das@example.com": "engineer",
        "project:priya.das@example.com": [klasio], "inbox:priya.das@example.com": ["klasio-chat"],
        "name:omar@example.com": "Omar Haddad", "role:omar@example.com": "viewer", "project:omar@example.com": [dokan],
        "inbox:omar@example.com": ["loose"],
        "name:eli@example.com": "Eli", "role:eli@example.com": "engineer", "project:eli@example.com": [klasio]})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert "3 accounts created: Priya Das, Omar Haddad and Eli" in r.text and "just now, by Ada Lovelace" in r.text
    assert "Athena never emails passwords. Share each one yourself; it’s shown only now." in r.text
    temps = [x.split("<")[0] for x in r.text.split('<code class="secret">')[1:]]
    assert len(temps) == 3 and all(athena.accounts.login(e, t).reason == "ok" for e, t in
                                   zip(("priya.das@example.com", "omar@example.com", "eli@example.com"), temps, strict=True))
    # the sign-in link and the password are copied separately: the message never holds the password
    assert r.text.count("Copy sign-in link") == 3 and r.text.count("Copy password") == 3
    for i, temp in enumerate(temps, 1):
        message = r.text.split(f'id="msg-{i}"')[1].split("</div>\n        <div class=\"actions")[0]
        assert temp not in message and "/login" in message and "separate message" in message
    assert "(72 hours)" in r.text and "0 of 3 shared" in r.text and "I’ve shared it" in r.text
    assert "Engineer · Klasio · 1 inbox" in r.text and "Viewer · Every product" in r.text
    assert "Engineer · Klasio · 2 inboxes" in r.text
    assert access_mod.user_projects(athena.db, "priya.das") == [klasio]
    assert access_mod.user_inboxes(athena.db, "priya.das") == ["klasio-chat"]
    # a Viewer sees every product, so what was ticked for Omar isn't recorded (round 8)
    assert access_mod.user_projects(athena.db, "omar") == [] and access_mod.user_inboxes(athena.db, "omar") == []
    # Eli ticked Klasio but none of its inboxes: that counts as all of Klasio's
    assert access_mod.user_projects(athena.db, "eli") == [klasio]
    assert access_mod.user_inboxes(athena.db, "eli") == ["klasio-chat", "klasio-mail"]
    assert athena.accounts.get("omar").role == "viewer" and athena.accounts.get("priya.das").created_by == "ada"
    # creating the same people again (a re-posted form) makes nothing new
    r = ada.post("/settings/users/invite", data={"token": token, "action": "create", "person": ["omar@example.com"]})
    assert r.status_code == 422


def test_the_older_single_person_form_still_works(athena, ada):
    token = _token(ada, "/settings/users/invite")
    r = ada.post("/settings/users", data={"token": token, "email": "lee@example.com", "name": "Lee", "role": "lead", "max_level": "3"})
    assert r.status_code == 200 and "shown only now" in r.text and "1 account created: Lee" in r.text
    assert athena.identity.get("lee").max_level == 3
    r = ada.post("/settings/users", data={"token": token, "email": "lee@example.com", "role": "lead"})
    assert r.status_code == 422 and "already exists" in r.text


# ----- C4: the JSON API ------------------------------------------------------------------------------------------------


def test_c4_projects_inboxes_and_auto_send_permission(athena, ada):
    klasio = _pid(athena, "klasio")
    r = ada.post("/api/users/sam/projects", json={"product_ids": [klasio]})
    assert r.status_code == 200 and r.json() == {"id": "sam", "product_ids": [klasio]}
    assert ada.post("/api/users/sam/projects", json={"product_ids": ["prd_nope"]}).status_code == 422
    assert ada.post("/api/users/sam/projects", json={"product_ids": "x"}).status_code == 422
    assert ada.post("/api/users/nobody/projects", json={"product_ids": []}).status_code == 404
    r = ada.post("/api/users/sam/inboxes", json={"connectors": ["klasio-chat", " ", "klasio-chat"]})
    assert r.json() == {"id": "sam", "connectors": ["klasio-chat"]}
    assert ada.post("/api/users/sam/inboxes", json={}).status_code == 422
    r = ada.put("/api/users/sam/auto-send-permission", json={"permitted": False})
    assert r.json() == {"id": "sam", "auto_send_permitted": False}
    assert ada.put("/api/users/sam/auto-send-permission", json={"permitted": "yes"}).status_code == 422
    assert ada.put("/api/users/tom/auto-send-permission", json={"permitted": True}).status_code == 422
    body = ada.get("/api/users/sam/access").json()
    assert body["product_ids"] == [klasio] and body["connectors"] == ["klasio-chat"] and body["auto_send_permitted"] is False
    assert body["enforced"] is True and body["role"] == "engineer"
    # the scope follows: Sam now sees only Klasio's chat inbox
    scope = scope_for(athena.identity.get("sam"))
    assert scope.products == {klasio} and scope.inboxes == {"klasio-chat"}
    assert {e.action for e in _audit(athena, "access.user_projects_set")} == {"access.user_projects_set"}
    assert ada.post("/api/users/sam/projects", json={"product_ids": []}, headers={"Origin": "https://evil.example"}).status_code == 403


# ----- Teams ---------------------------------------------------------------------------------------------------------------


def test_teams_page_is_a_shortcut_with_who_sees_what(athena, ada):
    klasio = _pid(athena, "klasio")
    page = ada.get("/settings/teams").text
    assert "A team is a shortcut for giving many people the same products." in page and "No teams yet" in page
    assert "Nobody works Dokan, Klasio yet" in page and "Who sees what" in page and "How access is enforced" in page
    team = ada.post("/api/teams", json={"name": "Klasio crew", "members": ["sam", "kim"], "products": [klasio]}).json()
    athena.access.set_level(klasio, max_level=2, by="ada", team_id=team["id"])
    page = ada.get("/settings/teams").text
    assert "Klasio crew" in page and "klasio-crew" in page and "L2 on Klasio" in page and "Add someone" in page
    assert "Nobody works Dokan yet" in page
    # the team gives Sam Klasio: his page says so, and the switch can't take it away
    sam = ada.get("/settings/users/sam").text
    assert "through Klasio crew" in sam and "Given by Klasio crew" in sam and "disabled aria-label=\"Give Sam access to Klasio\"" in sam
    team_page = ada.get(f"/settings/teams/{team['id']}").text
    assert "What each person approves right now" in team_page and "Klasio: L2, from a team" in team_page
    assert "Each person’s usual level" in team_page


def test_unassigned_cases_toggle_and_user_teams_answer_json(athena, ada):
    token = _token(ada, "/settings/teams")
    r = ada.post("/settings/teams/unassigned", data={"token": token}, headers=FETCH)
    assert r.json()["ok"] and athena.accounts.settings().unassigned_cases_visible is False
    assert "plus cases with no product yet" not in ada.get("/settings/teams").text
    r = ada.post("/settings/teams/unassigned", data={"token": token, "visible": "on"}, follow_redirects=False)
    assert r.status_code == 303 and athena.accounts.settings().unassigned_cases_visible is True
    team = athena.access.create_team("Night owls", by="ada")
    r = ada.post("/settings/users/sam/access", data={"token": token, "teams": [team.id]}, headers=FETCH)
    assert r.json()["ok"] and [t.id for t in athena.access.teams_of("sam")] == [team.id]
    assert ada.post("/settings/users/nobody/access", data={"token": token}, headers=FETCH).status_code == 422


def test_personal_connectors_can_be_shared_with_a_team(tmp_path, monkeypatch):
    athena = _athena(tmp_path, monkeypatch, team_scope=True, connector_store=True)
    athena.connector_store.create(type="fake", name="sam-inbox", settings={"url": "https://desk.example.com"}, by="ada",
                                  owner_user_id="sam")
    team = athena.access.create_team("Dokan crew", by="ada")
    c = _client(athena)
    try:
        page = c.get("/settings/teams").text
        assert "Personal connectors" in page and "sam-inbox" in page and "Owner Sam Rivera" in page and "Private: Sam and Admins" in page
        token = _token(c, "/settings/teams")
        r = c.post("/settings/teams/connectors/sam-inbox", data={"token": token, "team": team.id}, headers=FETCH)
        assert r.json()["ok"] and athena.connector_store.get("sam-inbox").record.shared_with_team_id == team.id
        assert c.post("/settings/teams/connectors/nope", data={"token": token, "team": ""}, headers=FETCH).status_code == 422
        assert c.post("/settings/teams/connectors/sam-inbox", data={"token": token, "team": "team_nope"}, headers=FETCH).status_code == 422
    finally:
        c.__exit__(None, None, None)


# ----- without per-person access --------------------------------------------------------------------------------------------


def test_without_team_scope_access_is_recorded_and_says_so(tmp_path, monkeypatch):
    athena = _athena(tmp_path, monkeypatch)
    assert athena.access is None
    c = _client(athena)
    try:
        page = c.get("/settings/users/sam").text
        assert "Access is recorded, not yet enforced" in page and "features: {team_scope: true}" in page
        klasio = _pid(athena, "klasio")
        token = _token(c)
        r = c.post("/settings/users/sam/projects", headers=FETCH, data={"token": token, "project": [klasio], f"level:{klasio}": "1"})
        assert r.json()["ok"] and access_mod.user_projects(athena.db, "sam") == [klasio]
        assert c.get("/api/users/sam/access").json()["levels"] == {klasio: 1}
        assert c.get("/settings/teams").status_code == 404 and 'href="/settings/teams"' not in c.get("/settings/users").text
        assert "Teams ·" not in page  # no Teams fold on the person without team_scope
    finally:
        c.__exit__(None, None, None)


# ----- Settings → Access: the people settings ----------------------------------------------------------------------------------


def test_access_page_sets_temporary_password_hours_and_gravatar(athena, ada):
    page = ada.get("/settings/access").text
    assert 'name="temp_password_hours"' in page and 'name="gravatar_lookup"' in page
    token = _token(ada, "/settings/access")
    r = ada.post("/settings/access", data={"token": token, "temp_password_hours": "24", "totp_allowed": "on"})
    assert r.status_code == 200
    s = athena.accounts.settings()
    assert s.temp_password_hours == 24 and s.gravatar_lookup is False and s.totp_allowed
    athena.accounts.create(email="new@example.com", role="viewer", by=CLI)
    assert "(24 hours)" in ada.post("/settings/users", data={"token": token, "email": "two@example.com", "role": "viewer"}).text


def test_nobody_lets_athena_send_their_own_replies_without_someone_else_saying_so(athena):
    """A Lead passes the People area, but allowing Athena to send their own replies is someone else's call."""
    update_profile(athena.db, "kim", by="ada", auto_send_permitted=False)  # an Admin stopped it
    kim = _client(athena, "kim")
    try:
        r = kim.put("/api/users/kim/auto-send-permission", json={"permitted": True})
        assert r.status_code == 403 and get_profile(athena.db, "kim").auto_send_permitted is False
        r = kim.post("/settings/users/kim/auto-send", headers=FETCH, data={"token": _token(kim), "permitted": "on"})
        assert r.status_code == 403 and get_profile(athena.db, "kim").auto_send_permitted is False
        assert kim.put("/api/users/sam/auto-send-permission", json={"permitted": True}).status_code == 200  # others still
        update_profile(athena.db, "kim", by="ada", auto_send_permitted=True)
        assert kim.put("/api/users/kim/auto-send-permission", json={"permitted": False}).status_code == 200  # stepping back is fine
        assert get_profile(athena.db, "kim").auto_send_permitted is False
    finally:
        kim.__exit__(None, None, None)


def test_a_refused_level_leaves_the_persons_products_and_inboxes_as_they_were(athena, ada):
    klasio, dokan = _pid(athena, "klasio"), _pid(athena, "dokan")
    token = _token(ada)
    r = ada.post("/settings/users/sam/projects", headers=FETCH, data={"token": token, "project": [klasio], "inbox": ["klasio-chat"]})
    assert r.json()["ok"]
    before = access_mod.user_projects(athena.db, "sam"), access_mod.user_inboxes(athena.db, "sam")
    r = ada.post("/settings/users/sam/projects", headers=FETCH,
                 data={"token": token, "project": [klasio, dokan], "inbox": ["dokan-mail"], f"level:{dokan}": "4"})
    assert r.status_code == 422  # an Engineer approves up to L3: the whole save is refused, before any of it is written
    assert (access_mod.user_projects(athena.db, "sam"), access_mod.user_inboxes(athena.db, "sam")) == before


def test_the_products_form_writes_all_of_it_or_nothing(athena, ada, monkeypatch):
    """Products, inboxes and levels are one save: when a later part fails, the first is not left behind."""
    klasio = _pid(athena, "klasio")
    before = access_mod.user_projects(athena.db, "sam")
    audited = len(_audit(athena, "access.user_projects_set"))

    def fails(*args, **kwargs):
        raise access_mod.AccountError("the disk is full")

    monkeypatch.setattr(access_mod, "set_user_inboxes", fails)
    r = ada.post("/settings/users/sam/projects", headers=FETCH,
                 data={"token": _token(ada), "project": [klasio], "inbox": ["klasio-chat"], f"level:{klasio}": "2"})
    assert r.status_code == 422 and "disk is full" in r.json()["error"]
    assert access_mod.user_projects(athena.db, "sam") == before != [klasio]
    assert len(_audit(athena, "access.user_projects_set")) == audited
