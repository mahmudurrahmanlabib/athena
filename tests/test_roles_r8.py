"""Round 8: four roles, access divided by product.

- Admin: everything; approves up to L5.
- Lead: everything an Admin can (every product, People, Settings), up to L4, but never overrides an Admin: no change to
  an Admin's account, nobody made an Admin; an Admin's row and page are read-only to a Lead.
- Engineer: only the products (and inboxes) an Admin or Lead gave them; up to L3 there.
- Viewer: sees everything an Admin sees, changes nothing: every write is refused centrally (web/auth.py), and so is
  every chat tool and slash command that would change something.
Plus: migration 1003 for existing accounts, old role names in athena.yaml, the People and invite pickers.
"""

from __future__ import annotations

import asyncio
import importlib

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import text

from athena import access as access_mod
from athena.accounts import ROLE_LABELS, ROLE_MAX_LEVEL, NotAllowed
from athena.config import ConnectorConfig, Reviewer
from athena.db import Database
from athena.identity import ATHENA_YAML, CLI, ROLES, ConfigIdentityProvider, Principal, normalize_role
from athena.runtime import Athena
from athena.scope import scope_for
from athena.tooling import ToolContext
from athena.web import people as people_mod
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PW = "correct horse battery staple"
FETCH = {"X-Requested-With": "fetch"}
WORDS = "Viewers can look but not change anything"


@pytest.fixture
def athena(tmp_path, monkeypatch) -> Athena:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    monkeypatch.setitem(people_mod.INBOX_TYPES, "fake", ("Help desk", "email"))
    cfg = make_config(tmp_path, features={"accounts": True, "team_scope": True}, products=["Klasio", "Dokan"],
                      connectors=[ConnectorConfig(type="fake", name="klasio-chat", product="klasio"),
                                  ConnectorConfig(type="fake", name="dokan-mail", product="dokan")])
    a = Athena(cfg, client=FakeClient([]))
    a.accounts.hasher = FAST
    for email, role, name in (("ada@example.com", "admin", "Ada Lovelace"), ("kim@example.com", "lead", "Kim Park"),
                              ("sam@example.com", "engineer", "Sam Rivera"), ("vic@example.com", "viewer", "Vic Stone"),
                              ("lou@example.com", "lead", "Lou Reed")):
        user, temp = a.accounts.create(email=email, role=role, name=name, by=CLI)
        a.accounts.change_password(user.id, temp, PW)
    access_mod.set_user_projects(a.db, "sam", [_pid(a, "klasio")], by="test")
    return a


def _pid(athena: Athena, slug: str) -> str:
    return next(p.id for p in athena.products.all() if p.slug == slug)


def _client(athena: Athena, who: str) -> TestClient:
    c = TestClient(create_app(athena, run_loop=False))
    c.__enter__()
    r = c.post("/login", data={"email": f"{who}@example.com", "password": PW}, follow_redirects=False)
    assert r.status_code == 303, r.text
    return c


@pytest.fixture
def kim(athena):
    c = _client(athena, "kim")
    yield c
    c.__exit__(None, None, None)


@pytest.fixture
def vic(athena):
    c = _client(athena, "vic")
    yield c
    c.__exit__(None, None, None)


def _token(c: TestClient, path: str = "/settings/users") -> str:
    return c.get(path).text.split('name="token" value="')[1].split('"')[0]


def _role(athena: Athena, who: str) -> tuple[str, int]:
    p = athena.identity.get(who)
    return p.role, p.max_level


# ----- the four roles --------------------------------------------------------------------------------------------------


def test_there_are_four_roles_with_their_caps():
    assert ROLES == ("admin", "lead", "engineer", "viewer")
    assert ROLE_LABELS == {"admin": "Admin", "lead": "Lead", "engineer": "Engineer", "viewer": "Viewer"}
    assert ROLE_MAX_LEVEL == {"admin": 5, "lead": 4, "engineer": 3, "viewer": 0}
    assert normalize_role("support_engineer") == "engineer" and normalize_role("operator") == "viewer"
    assert normalize_role("Lead") == "lead" and normalize_role("nonsense") == "engineer"
    assert Principal(id="x", role="operator").role == "viewer"  # an old name, wherever it comes from
    assert Principal(id="x", role="support_engineer").role == "engineer"


def test_the_role_dropdowns_offer_the_four_roles_with_their_lines(athena):
    ada = _client(athena, "ada")
    try:
        page = ada.get("/settings/users/sam").text
        card = page.split('aria-labelledby="pp-role-h"')[1].split("</section>")[0]
        assert card.count("<option") == 4
        for line in ("Has all access: every product and inbox, People and Settings. Approves up to L5.",
                     "Has all access, but can’t override an Admin. Approves up to L4.",
                     "Works only the products an Admin or Lead gives them. Approves up to L3 there.",
                     "Sees everything an Admin sees, but can’t change anything."):
            assert f'data-line="{line}"' in card
        assert "support_engineer" not in page and "operator" not in page.lower().replace("crisp operator", "")
        r = ada.post("/settings/users/invite", data={"token": _token(ada, "/settings/users/invite"), "emails": "new@example.com"})
        picker = r.text.split('name="role:new@example.com"')[1].split("</select>")[0]
        assert [o.split('"')[0] for o in picker.split('<option value="')[1:]] == ["engineer", "lead", "viewer", "admin"]
        assert 'data-note="Has all access: every product and inbox, People and Settings, and approves up to L4.' in picker
    finally:
        ada.__exit__(None, None, None)


# ----- scope: who sees which product --------------------------------------------------------------------------------


def test_admins_leads_and_viewers_see_every_product_engineers_only_theirs(athena):
    klasio, dokan = _pid(athena, "klasio"), _pid(athena, "dokan")
    for who in ("ada", "kim", "vic"):
        scope = scope_for(athena.identity.get(who))
        assert scope.everything and scope.allows(klasio) and scope.allows(dokan), who
        assert {p.id for p in access_mod.projects_for(athena.db, athena.identity.get(who), team_scope=True)} == {klasio, dokan}
    sam = scope_for(athena.identity.get("sam"))
    assert not sam.everything and sam.allows(klasio) and not sam.allows(dokan)
    # approvals: Engineers up to L3 on their products, Leads L4 everywhere, Viewers nothing
    policy = athena.policy
    assert policy.can_approve(athena.identity.get("sam"), 3, klasio) and not policy.can_approve(athena.identity.get("sam"), 4, klasio)
    assert policy.can_approve(athena.identity.get("kim"), 4, dokan) and not policy.can_approve(athena.identity.get("kim"), 5, dokan)
    assert not policy.can_approve(athena.identity.get("vic"), 1, klasio) and not policy.is_reviewer(athena.identity.get("vic"))
    # a per-product level still narrows a Lead within the cap
    athena.access.set_level(dokan, max_level=2, by="ada", user_id="kim")
    assert scope_for(athena.identity.get("kim")).level_for(dokan) == 2


def test_the_person_page_says_who_sees_every_product(athena):
    ada = _client(athena, "ada")
    try:
        assert "Viewers see every product and inbox, read-only, so there is nothing to assign" in ada.get("/settings/users/vic").text
        lead = ada.get("/settings/users/kim").text
        assert "Approvals per product" in lead and "Leads see every product and inbox, so there is nothing to assign" in lead
        assert 'name="project"' not in lead  # no product switches for a Lead: only levels
        assert "Products and inboxes" in ada.get("/settings/users/sam").text
        rows = ada.get("/settings/users").text
        assert rows.count(">Every product<") >= 3
    finally:
        ada.__exit__(None, None, None)


# ----- a Lead: all access, but never over an Admin ------------------------------------------------------------------


def test_a_lead_manages_people_but_not_admins(athena, kim):
    token = _token(kim)
    # promote an Engineer to Lead, and demote a Lead to Viewer
    r = kim.post("/settings/users/sam/role", data={"token": token, "role": "lead", "confirm": "yes"}, follow_redirects=False)
    assert r.status_code == 303 and _role(athena, "sam") == ("lead", 4)
    kim.post("/settings/users/lou/role", data={"token": token, "role": "viewer", "confirm": "yes"})
    assert _role(athena, "lou") == ("viewer", 0)
    # never make anyone an Admin
    r = kim.post("/settings/users/lou/role", headers=FETCH, data={"token": token, "role": "admin", "confirm": "yes"})
    assert r.status_code == 403 and "make anyone an Admin" in r.json()["detail"] and _role(athena, "lou")[0] == "viewer"
    # never touch an Admin's account
    for path, data in (("/settings/users/ada/role", {"role": "engineer", "confirm": "yes"}), ("/settings/users/ada/delete", {}),
                       ("/settings/users/ada/disable", {}), ("/settings/users/ada/reset-password", {}),
                       ("/settings/users/ada/sign-out", {}), ("/settings/users/ada/reset-2fa", {}),
                       ("/settings/users/ada", {"name": "Not Ada"}), ("/settings/users/ada/projects", {}),
                       ("/settings/users/ada/auto-send", {})):
        r = kim.post(path, data={"token": token, **data}, follow_redirects=False)
        assert r.status_code == 403, path
        assert "Leads can’t" in r.json()["detail"] or "Leads can't" in r.json()["detail"], path
    ada = athena.accounts.get("ada")
    assert ada.role == "admin" and not ada.disabled and ada.name == "Ada Lovelace"
    # the JSON API refuses the same
    assert kim.patch("/api/users/ada", json={"role": "lead"}).status_code == 403
    assert kim.post("/api/users/ada/reset-password").status_code == 403
    assert kim.post("/api/users", json={"email": "boss@example.com", "role": "admin"}).status_code == 403
    assert kim.post("/api/users", json={"email": "eng@example.com", "role": "engineer"}).status_code == 201
    assert kim.put("/api/product-levels", json={"product_id": _pid(athena, "klasio"), "user_id": "ada", "max_level": 1}).status_code == 422
    # the confirmation pages say why instead of offering it
    r = kim.get("/settings/users/ada/delete", follow_redirects=False)
    assert r.status_code == 303 and "error=" in r.headers["location"]


def test_a_lead_sees_admins_read_only(athena, kim):
    rows = kim.get("/settings/users").text
    admin_row = rows.split('data-search="ada lovelace')[1].split('data-person-row')[0]
    assert "data-quick-role" not in admin_row and "/settings/users/ada/delete" not in admin_row
    assert '<span class="pp-role">Admin</span>' in admin_row
    sam_row = rows.split('data-search="sam rivera')[1].split('data-person-row')[0]
    assert "data-quick-role" in sam_row and 'value="admin"' not in sam_row  # "Admin" isn't offered to a Lead
    page = kim.get("/settings/users/ada").text
    assert "Ada is an Admin. Leads can’t change an Admin’s account, so this is read-only to you." in page
    assert "data-quick-role" not in page.split('id="pp-role-h"')[1].split("</section>")[0]
    assert "/settings/users/ada/delete" not in page and "/settings/users/ada/reset-password" not in page
    assert '<fieldset class="pp-ro" disabled>' in page
    invite = kim.post("/settings/users/invite", data={"token": _token(kim), "emails": "new@example.com"}).text
    assert 'value="admin"' not in invite.split('name="role:new@example.com"')[1].split("</select>")[0]


def test_a_lead_opens_settings_but_not_reviewers(athena, kim):
    assert kim.get("/settings/access").status_code == 200
    assert kim.get("/settings/config").status_code == 200
    token = _token(kim, "/settings/access")
    r = kim.post("/settings/access", data={"token": token, "password_min_length": "14"}, follow_redirects=False)
    assert r.status_code == 303 and athena.accounts.settings().password_min_length == 14
    r = kim.post("/settings/config/item", data={"token": token, "top": "reviewers", "yaml": "id: me\nrole: admin\ntoken: x"})
    assert r.status_code == 403 and "Only Admins change Reviewers" in r.json()["detail"]
    r = kim.post("/settings/config/secret", data={"token": token, "path": "reviewers[cto].token", "value": "mine"})
    assert r.status_code == 403


def test_a_leads_chat_can_give_products_but_not_to_admins(athena):
    from athena.chatsetup import ChatSetup, Refusal

    setup = ChatSetup(athena)
    ctx = ToolContext(origin="web", operator="kim")
    summary, _ = setup.plan_give({"person": "sam@example.com", "projects": ["Dokan"]}, ctx)
    assert summary.startswith("Give Sam Rivera Dokan")
    with pytest.raises(Refusal, match="Lou Reed is a Lead, and Leads see every product already"):
        setup.plan_give({"person": "lou@example.com", "projects": ["Klasio"]}, ctx)
    with pytest.raises(Refusal, match="see every product already"):
        setup.plan_give({"person": "ada@example.com", "projects": ["Klasio"]}, ctx)


# ----- a Viewer: sees everything, changes nothing --------------------------------------------------------------------


def test_a_viewer_sees_the_admin_pages(athena, vic):
    for path in ("/settings/users", "/settings/users/ada", "/settings/users/kim", "/settings/access", "/settings/sign-ins",
                 "/settings/config", "/api/users", "/api/access"):
        assert vic.get(path).status_code == 200, path
    people = vic.get("/settings/users").text
    assert "You’re a Viewer: you can see everyone’s access here, but not change it." in people
    assert "/settings/users/invite" not in people and "data-quick-role" not in people
    me = vic.get("/settings/users/vic").text
    assert "You’re a Viewer: you can see everything here, but not change it." in me
    assert "You’re a Viewer" in vic.get("/settings/access").text  # the Settings nav's read-only note


def test_a_viewer_changes_nothing(athena, vic):
    token = _token(vic, "/account")
    for method, path, kw in (("post", "/settings/users/sam/role", {"data": {"token": token, "role": "lead", "confirm": "yes"}}),
                             ("post", "/settings/users/sam/delete", {"data": {"token": token}}),
                             ("post", "/settings/users/invite", {"data": {"token": token, "emails": "x@example.com", "action": "create"}}),
                             ("post", "/settings/access", {"data": {"token": token}}),
                             ("post", "/api/users", {"json": {"email": "x@example.com", "role": "engineer"}}),
                             ("patch", "/api/users/sam", {"json": {"name": "Nope"}}),
                             ("put", "/api/access", {"json": {"password_min_length": 20}}),
                             ("put", "/api/me/profile", {"json": {"title": "Boss"}}),
                             ("post", "/account/profile", {"data": {"token": token, "name": "Vicky"}}),
                             ("post", "/api/knowledge", {"json": {"title": "t", "body": "b"}})):
        r = getattr(vic, method)(path, follow_redirects=False, **kw)
        assert r.status_code == 403 and r.json()["detail"] == WORDS, path
    assert _role(athena, "sam")[0] == "engineer" and athena.accounts.by_email("x@example.com") is None
    assert athena.accounts.get("vic").name == "Vic Stone"


def test_a_viewer_still_changes_their_own_password_and_signs_out(athena, vic):
    token = _token(vic, "/account")
    r = vic.post("/account/password", data={"token": token, "current_password": PW, "new_password": PW + "!",
                                            "confirm_password": PW + "!"}, follow_redirects=False)
    assert r.status_code == 303 and "error" not in r.headers["location"]
    assert vic.post("/api/auth/totp/setup", json={}).status_code == 200
    assert vic.post("/logout", follow_redirects=False).status_code == 303


def test_a_viewers_chat_reads_but_never_changes(athena):
    klasio = asyncio.run(athena.ingest(message_event("Klasio quiz broke", thread="t1", key="m1", product="Klasio"))).case_id
    ctx = ToolContext(origin="web", operator="vic")
    assert not asyncio.run(athena.toolbox.call("get_case", {"case_id": klasio}, ctx)).is_error  # reads everything
    out = asyncio.run(athena.toolbox.call("add_note", {"case_id": klasio, "note": "hi"}, ctx))
    assert out.is_error and WORDS in out.content
    out = asyncio.run(athena.toolbox.call("draft_reply", {"case_id": klasio, "body": "Hello"}, ctx))
    assert out.is_error and WORDS in out.content and not athena.dispatcher.pending()
    # the same tool runs for an Engineer on their product
    assert not asyncio.run(athena.toolbox.call("add_note", {"case_id": klasio, "note": "hi"},
                                               ToolContext(origin="web", operator="sam"))).is_error

    from athena.commands import run_command

    said: list[str] = []

    class Listener:
        async def text(self, t: str) -> None:
            said.append(t)

    asyncio.run(run_command(athena, "/work " + klasio, Listener(), via="web", operator=athena.identity.get("vic")))
    assert said and WORDS in said[0]


# ----- old names and existing accounts ------------------------------------------------------------------------------


def test_athena_yaml_reviewers_with_old_role_names_still_load(tmp_path, monkeypatch):
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    cfg = make_config(tmp_path, features={"accounts": True})
    cfg.reviewers = [*cfg.reviewers, Reviewer(id="ops", role="operator", max_level=3, token="t1"),
                     Reviewer(id="se", role="support_engineer", max_level=3, token="t2")]
    assert {p.id: p.role for p in ConfigIdentityProvider(cfg).all()}["ops"] == "viewer"
    a = Athena(cfg, client=FakeClient([]))
    a.accounts.seed_from_reviewers(cfg.reviewers)
    assert (a.accounts.get("ops").role, a.accounts.get("se").role) == ("viewer", "engineer")
    assert _role(a, "ops") == ("viewer", 0) and _role(a, "se") == ("engineer", 3)
    # old names through the API and CLI too
    user, _ = a.accounts.create(email="old@example.com", role="support_engineer", by=CLI)
    assert user.role == "engineer"


def test_migration_1003_moves_existing_accounts_to_the_four_roles(tmp_path):
    db = Database(f"sqlite:///{tmp_path / 'old.db'}")
    db.create_all()
    from athena.db_accounts import ProjectMember, User

    with db.session() as s:
        for uid, role, level in (("a", "admin", 5), ("o", "operator", 0), ("s", "support_engineer", 2), ("s3", "support_engineer", 3),
                                 ("e", "engineer", 0), ("l", "lead", 4), ("v", "viewer", 0)):
            s.add(User(id=uid, email=f"{uid}@example.com", role=role, max_level=level))
        s.add(ProjectMember(product_id="p1", user_id="s", added_by="t"))
    importlib.import_module("athena.migrations.1003_four_roles").upgrade(db.engine)
    with db.engine.begin() as conn:
        got = {r[0]: (r[1], r[2]) for r in conn.execute(text("SELECT id, role, max_level FROM users"))}
        members = list(conn.execute(text("SELECT user_id FROM project_members")))
    assert got == {"a": ("admin", 5), "o": ("viewer", 0), "s": ("engineer", 2), "s3": ("engineer", 3), "e": ("engineer", 3),
                   "l": ("lead", 4), "v": ("viewer", 0)}
    assert members == [("s",)]  # their products stay theirs
    importlib.import_module("athena.migrations.1003_four_roles").upgrade(db.engine)  # twice: nothing more changes
    with db.engine.begin() as conn:
        assert {r[0]: (r[1], r[2]) for r in conn.execute(text("SELECT id, role, max_level FROM users"))} == got


def test_check_actor_rules(athena):
    accounts = athena.accounts
    ada, kim, sam, vic = (accounts.get(x) for x in ("ada", "kim", "sam", "vic"))
    accounts.check_actor("ada", kim, role="engineer")  # an Admin changes anyone
    accounts.check_actor("kim", sam, role="lead")  # a Lead promotes to Lead
    accounts.check_actor("kim", kim, role="engineer")  # and may step down
    accounts.check_actor(ATHENA_YAML, ada, role="viewer")  # Athena's own actors aren't accounts
    for by, target, role in (("kim", ada, None), ("kim", sam, "admin"), ("kim", kim, "admin"), ("vic", sam, None),
                             ("sam", vic, None)):
        with pytest.raises(NotAllowed):
            accounts.check_actor(by, target, role=role)
