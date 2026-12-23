"""Round 9: what Leads, Engineers and Viewers may do is configurable by an Admin (Settings → Roles & permissions).

- The defaults are round 8's four roles exactly (tests/test_roles_r8.py runs unchanged against them).
- Toggling a permission or a cap changes access on the next request, without a restart: scope, People, Settings,
  approvals, chat tools, knowledge, the Settings nav and what /api/auth/session tells the chat app.
- Guardrails no setting changes: Admins always have everything, only Admins change permissions, only Admins touch an
  Admin or make one (nobody else acts above their own role), the athena.yaml reviewers stay Admin-only, nothing above
  L5, and the form and the API refuse the same.
- Every change and reset is audited and listed on the page.
"""

from __future__ import annotations

import asyncio

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena import access as access_mod
from athena import permissions
from athena.accounts import ROLE_MAX_LEVEL, NotAllowed
from athena.config import ConnectorConfig
from athena.db import AuditEvent
from athena.identity import CLI, SEE_ALL_ROLES, Principal, read_only, sees_all
from athena.runtime import Athena
from athena.scope import scope_for
from athena.tooling import ToolContext
from athena.web import people as people_mod
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PW = "correct horse battery staple"
WORDS = "Viewers can look but not change anything"
DEFAULT_MATRIX = {
    "lead": {"see_all": True, "work_cases": True, "approve": True, "chat_tools": True, "knowledge": True, "goals": True,
             "products": True, "people": True, "settings": True, "connections": True, "change": True, "cap": 4},
    "engineer": {"see_all": False, "work_cases": True, "approve": True, "chat_tools": True, "knowledge": True,
                 "goals": True, "products": True, "people": False, "settings": False, "connections": False,
                 "change": True, "cap": 3},
    "viewer": {"see_all": True, "work_cases": False, "approve": False, "chat_tools": False, "knowledge": False,
               "goals": False, "products": False, "people": False, "settings": False, "connections": False,
               "change": False, "cap": 0},
}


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
                              ("eve@example.com", "engineer", "Eve Moss")):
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
def clients(athena):
    made: dict[str, TestClient] = {}

    def get(who: str) -> TestClient:
        if who not in made:
            made[who] = _client(athena, who)
        return made[who]

    yield get
    for c in made.values():
        c.__exit__(None, None, None)


def _token(c: TestClient, path: str = "/account") -> str:
    return c.get(path).text.split('name="token" value="')[1].split('"')[0]


def _set(athena: Athena, role: str, **changes) -> None:
    """As an Admin would: switches by name, `cap` for the approval cap."""
    cap = changes.pop("cap", None)
    wanted = {"perms": changes, **({"cap": cap} if cap is not None else {})}
    athena.permissions.save({role: wanted}, actor=athena.identity.get("ada"))


def _form(m: dict, **overrides) -> dict:
    """The page's form as it is, with some switches or caps changed: {"engineer:people": True, "cap:lead": "3"}."""
    data: dict = {"roles": "lead,engineer,viewer"}
    for role in ("lead", "engineer", "viewer"):
        for key, on in m[role]["perms"].items():
            if overrides.get(f"{role}:{key}", on):
                data[f"perm:{role}:{key}"] = "on"
        data[f"cap:{role}"] = str(overrides.get(f"cap:{role}", m[role]["cap"]))
    return data


# ----- the defaults are round 8 -------------------------------------------------------------------------------------


def test_the_defaults_are_round_8s_four_roles(athena):
    for role, want in DEFAULT_MATRIX.items():
        assert permissions.effective(role) == want, role
    assert permissions.effective("admin") == {**{k: True for k in permissions.KEYS}, "cap": 5}
    assert ROLE_MAX_LEVEL == {"admin": 5, "lead": 4, "engineer": 3, "viewer": 0}
    assert set(SEE_ALL_ROLES) == {"admin", "lead", "viewer"}
    assert permissions.holders_words("people") == "Admins and Leads"
    assert permissions.holders_words("see_all") == "Admins, Leads and Viewers"
    assert len(permissions.PERMISSIONS) == 11 and all(p.line for p in permissions.PERMISSIONS)
    assert athena.db.kv_get(permissions.NS, permissions.KEY) is None  # nothing stored until an Admin changes something
    # nobody without a role is read-only, and nobody without a role may do anything that needs a permission
    assert not read_only(None) and not permissions.allows(None, "see_all") and not permissions.lacks(None, "change")


def test_the_page_shows_the_matrix_to_admins_and_lets_leads_and_viewers_look(athena, clients):
    page = clients("ada").get("/settings/roles").text
    assert "Roles & permissions" in page and 'action="/settings/roles"' in page and "Reset to defaults" in page
    for perm in permissions.PERMISSIONS:
        assert perm.label in page and perm.line.split(".")[0] in page
    for guard in ("Admins always have everything", "Only Admins change these permissions", "make someone an Admin",
                  "athena.yaml", "Nobody approves above L5", "at least one enabled Admin"):
        assert guard in page, guard
    assert page.count('name="perm:engineer:') == 11 and 'name="cap:viewer"' in page and "Always" in page
    assert "project" not in page.split('<div class="page-head">')[1].split("</main>")[0].lower()  # products, never projects
    for who in ("kim", "vic"):
        look = clients(who).get("/settings/roles")
        assert look.status_code == 200 and "Only Admins change these" in look.text
        assert 'class="rp-ro" disabled' in look.text and "Save permissions" not in look.text
    assert clients("sam").get("/settings/roles").status_code == 403
    # the Settings nav has it for whoever may open it
    assert 'href="/settings/roles"' in clients("kim").get("/settings/access").text
    assert 'href="/settings/roles"' in clients("vic").get("/settings/access").text


# ----- toggling changes access, from the next request ----------------------------------------------------------------


def test_giving_engineers_every_product_widens_their_scope_at_once(athena, clients):
    klasio, dokan = _pid(athena, "klasio"), _pid(athena, "dokan")
    assert not scope_for(athena.identity.get("sam")).allows(dokan)
    sam = clients("sam")
    assert sam.get("/settings/users").status_code == 403
    ada = clients("ada")
    m = ada.get("/api/permissions").json()["roles"]
    r = ada.post("/settings/roles", data={"token": _token(ada), **_form(m, **{"engineer:see_all": True})}, follow_redirects=False)
    assert r.status_code == 303 and "done=" in r.headers["location"]
    assert scope_for(athena.identity.get("sam")).allows(dokan) and scope_for(athena.identity.get("sam")).allows(klasio)
    assert sees_all(athena.identity.get("sam")) and "engineer" in SEE_ALL_ROLES
    assert sam.get("/settings/users").status_code == 200  # the same session, its next request: no restart
    assert sam.post("/settings/users/eve", data={"token": _token(sam), "name": "Nope"}).status_code == 403  # look, not change
    assert {p.id for p in access_mod.projects_for(athena.db, athena.identity.get("sam"), team_scope=True)} == {klasio, dokan}


def test_engineers_who_manage_people_never_act_above_their_own_role(athena, clients):
    _set(athena, "engineer", people=True)
    sam = clients("sam")
    assert sam.get("/settings/users").status_code == 200
    token = _token(sam)
    r = sam.post("/api/users", json={"email": "new@example.com", "role": "engineer"})
    assert r.status_code == 201
    for role in ("lead", "admin"):  # never a role above their own
        assert sam.post("/api/users", json={"email": f"{role}x@example.com", "role": role}).status_code == 403
    assert sam.post("/settings/users/eve/role", data={"token": token, "role": "lead", "confirm": "yes"}).status_code == 403
    assert sam.post("/settings/users/eve/role", data={"token": token, "role": "viewer", "confirm": "yes"},
                    follow_redirects=False).status_code == 303
    assert athena.accounts.get("eve").role == "viewer"
    for target in ("kim", "ada"):  # never an account above their own
        assert sam.patch(f"/api/users/{target}", json={"name": "Nope"}).status_code == 403
        assert sam.post(f"/settings/users/{target}/reset-password", data={"token": token}).status_code == 403
    with pytest.raises(NotAllowed):
        athena.accounts.check_actor("sam", athena.accounts.get("sam"), role="lead")  # nor themselves upward
    assert athena.accounts.get("kim").name == "Kim Park" and athena.accounts.get("ada").name == "Ada Lovelace"


def test_a_lead_without_people_still_looks_but_changes_nobody(athena, clients):
    _set(athena, "lead", people=False)
    kim = clients("kim")
    assert kim.get("/settings/users").status_code == 200  # Leads still see every product and the Admin pages
    r = kim.post("/settings/users/sam/role", data={"token": _token(kim), "role": "viewer", "confirm": "yes"})
    assert r.status_code == 403 and "only Admins can do that" in r.json()["detail"]
    assert kim.post("/api/users", json={"email": "x@example.com", "role": "engineer"}).status_code == 403
    assert athena.accounts.get("sam").role == "engineer"
    assert kim.get("/settings/access").status_code == 200  # Settings still theirs
    r = kim.post("/settings/access", data={"token": _token(kim, "/settings/access"), "password_min_length": "14"},
                 follow_redirects=False)
    assert r.status_code == 303 and athena.accounts.settings().password_min_length == 14


def test_turning_off_changes_makes_a_role_read_only_everywhere(athena, clients):
    _set(athena, "lead", change=False)
    kim_p = athena.identity.get("kim")
    assert read_only(kim_p) and not permissions.allows(kim_p, "people") and permissions.allows(kim_p, "see_all")
    assert not athena.policy.is_reviewer(kim_p) and ROLE_MAX_LEVEL["lead"] == 0
    kim = clients("kim")
    r = kim.post("/settings/access", data={"token": _token(kim, "/settings/access"), "password_min_length": "20"})
    assert r.status_code == 403 and r.json()["detail"] == "Leads can look but not change anything"
    assert "You’re a Lead" in kim.get("/settings/access").text  # the Settings nav's read-only note
    case = asyncio.run(athena.ingest(message_event("Klasio quiz broke", thread="t1", key="m1", product="Klasio"))).case_id
    out = asyncio.run(athena.toolbox.call("add_note", {"case_id": case, "note": "hi"}, ToolContext(origin="web", operator="kim")))
    assert out.is_error and "Leads can look but not change anything" in out.content
    # and back: the stored switches were kept
    _set(athena, "lead", change=True)
    assert permissions.allows(athena.identity.get("kim"), "people") and ROLE_MAX_LEVEL["lead"] == 4


def test_chat_tools_and_case_work_follow_their_permissions(athena):
    case = asyncio.run(athena.ingest(message_event("Klasio quiz broke", thread="t1", key="m1", product="Klasio"))).case_id
    sam = ToolContext(origin="web", operator="sam")
    _set(athena, "engineer", chat_tools=False)
    out = asyncio.run(athena.toolbox.call("add_note", {"case_id": case, "note": "hi"}, sam))
    assert out.is_error and "don't make changes from chat" in out.content
    assert not asyncio.run(athena.toolbox.call("get_case", {"case_id": case}, sam)).is_error  # reading still works
    _set(athena, "engineer", chat_tools=True, work_cases=False)
    out = asyncio.run(athena.toolbox.call("add_note", {"case_id": case, "note": "hi"}, sam))
    assert out.is_error and "don't work cases" in out.content

    from athena.commands import run_command

    said: list[str] = []

    class Listener:
        async def text(self, t: str) -> None:
            said.append(t)

    asyncio.run(run_command(athena, "/work " + case, Listener(), via="web", operator=athena.identity.get("sam")))
    assert said and "doesn't work cases" in said[0]
    _set(athena, "engineer", work_cases=True)
    assert not asyncio.run(athena.toolbox.call("add_note", {"case_id": case, "note": "hi"}, sam)).is_error


def test_viewers_given_changes_and_case_work_can_work_cases(athena):
    case = asyncio.run(athena.ingest(message_event("Klasio quiz broke", thread="t1", key="m1", product="Klasio"))).case_id
    vic = ToolContext(origin="web", operator="vic")
    assert asyncio.run(athena.toolbox.call("add_note", {"case_id": case, "note": "hi"}, vic)).is_error
    _set(athena, "viewer", change=True, work_cases=True, chat_tools=True)
    assert not read_only(athena.identity.get("vic"))
    assert not asyncio.run(athena.toolbox.call("add_note", {"case_id": case, "note": "hi"}, vic)).is_error
    assert not athena.policy.is_reviewer(athena.identity.get("vic"))  # approving is its own switch (and a cap above L0)


def test_the_approval_cap_and_switch_decide_who_approves_what(athena):
    klasio = _pid(athena, "klasio")
    policy = athena.policy
    assert policy.can_approve(athena.identity.get("sam"), 3, klasio) and not policy.can_approve(athena.identity.get("sam"), 4, klasio)
    _set(athena, "engineer", cap=4)
    sam = athena.identity.get("sam")
    assert sam.max_level == 4 and policy.can_approve(sam, 4, klasio)  # people at the old cap moved up with it
    assert athena.accounts.get("sam").max_level == 4
    _set(athena, "engineer", cap=2)
    sam = athena.identity.get("sam")
    assert sam.max_level == 2 and not policy.can_approve(sam, 3, klasio)
    _set(athena, "engineer", cap=3, approve=False)
    sam = athena.identity.get("sam")
    assert not policy.is_reviewer(sam) and not policy.can_approve(sam, 1, klasio) and sam.max_level == 0
    _set(athena, "engineer", approve=True)
    assert athena.identity.get("sam").max_level == 3
    # a narrower level set for one person stays when the cap rises
    athena.accounts.update("eve", by="ada", max_level=1)
    _set(athena, "engineer", cap=5)
    assert athena.identity.get("eve").max_level == 1 and athena.identity.get("sam").max_level == 5


def test_knowledge_follows_its_permission(athena, clients):
    klasio = _pid(athena, "klasio")
    sam = clients("sam")
    r = sam.post("/api/knowledge", json={"title": "Reset a quiz", "body": "Open Quizzes, then Reset.", "product_id": klasio})
    assert r.status_code == 200 and r.json()["status"] == "verified"
    _set(athena, "engineer", knowledge=False)
    r = sam.post("/api/knowledge", json={"title": "Print a quiz", "body": "Quizzes, then Print.", "product_id": klasio})
    assert r.status_code == 200 and r.json()["status"] == "proposed"
    _set(athena, "engineer", knowledge=True)
    r = sam.post("/api/knowledge", json={"title": "Export grades", "body": "Grades, then Export.", "product_id": klasio})
    assert r.json()["status"] == "verified"
    _set(athena, "engineer", knowledge=False, work_cases=False)
    r = sam.post("/api/knowledge", json={"title": "x", "body": "y", "product_id": klasio})
    assert r.status_code == 403


def test_settings_connections_and_goals_open_with_their_permissions(athena, clients):
    sam = clients("sam")
    for path in ("/settings/access", "/settings/config", "/settings/connections"):
        assert sam.get(path).status_code == 403, path
    _set(athena, "engineer", settings=True)
    assert sam.get("/settings/access").status_code == 200 and sam.get("/settings/connections").status_code == 403
    r = sam.post("/settings/access", data={"token": _token(sam, "/settings/access"), "password_min_length": "15"},
                 follow_redirects=False)
    assert r.status_code == 303 and athena.accounts.settings().password_min_length == 15
    nav = sam.get("/settings/access").text
    assert 'href="/settings/access"' in nav and 'href="/settings/users"' not in nav.split('aria-label="Settings"')[1]
    # the athena.yaml reviewers stay Admin-only, whoever may change Settings
    r = sam.post("/settings/config/item", data={"token": _token(sam, "/settings/access"), "top": "reviewers",
                                                "yaml": "id: me\nrole: admin\ntoken: x"})
    assert r.status_code == 403 and "Only Admins change Reviewers" in r.text
    _set(athena, "engineer", connections=True)
    assert sam.get("/settings/connections").status_code == 200


def test_session_and_me_tell_the_chat_app_what_the_person_may_do(athena, clients):
    sam = clients("sam")
    user = sam.get("/api/auth/session").json()["user"]
    assert user["can"] == DEFAULT_MATRIX["engineer"]
    assert sam.get("/api/me/permissions").json() == {"role": "engineer", "can": DEFAULT_MATRIX["engineer"]}
    assert clients("ada").get("/api/auth/session").json()["user"]["can"]["people"] is True
    _set(athena, "engineer", products=True, see_all=True)
    can = sam.get("/api/auth/session").json()["user"]["can"]
    assert can["products"] and can["see_all"] and not can["people"]


# ----- guardrails ----------------------------------------------------------------------------------------------------


def test_only_admins_change_permissions_by_form_or_api(athena, clients):
    _set(athena, "lead", settings=True, people=True)  # everything a Lead can hold
    for who, words in (("kim", "only Admins can do that"), ("vic", WORDS), ("sam", None)):
        c = clients(who)
        token = _token(c)
        m = permissions.DEFAULTS
        form = _form({r: m[r].as_dict() for r in m}, **{"lead:see_all": False})
        r = c.post("/settings/roles", data={"token": token, **form})
        assert r.status_code == 403, who
        if words:
            assert words in r.json()["detail"], who
        assert c.post("/settings/roles/reset", data={"token": token}).status_code == 403, who
        assert c.put("/api/permissions", json={"engineer": {"perms": {"people": True}}}).status_code == 403, who
        assert c.post("/api/permissions/reset").status_code == 403, who
    assert permissions.is_default("engineer") and permissions.allows("lead", "see_all")
    with pytest.raises(permissions.PermissionsError) as e:
        athena.permissions.save({"engineer": {"perms": {"people": True}}}, actor=athena.identity.get("kim"))
    assert e.value.status == 403


def test_the_admin_column_never_changes_and_nobody_goes_above_l5(athena, clients):
    ada = clients("ada")
    for body, words in (({"admin": {"perms": {"people": False}}}, "An Admin always has everything"),
                        ({"lead": {"cap": 6}}, "nobody approves above L5"), ({"lead": {"cap": -1}}, "L0 to L5"),
                        ({"engineer": {"perms": {"nope": True}}}, "no such permission"),
                        ({"boss": {"perms": {}}}, "no such role"), ({"lead": {"perms": {"people": "yes"}}}, "on or off")):
        r = ada.put("/api/permissions", json=body)
        assert r.status_code == 422 and words in r.json()["detail"], body
    m = ada.get("/api/permissions").json()["roles"]
    r = ada.post("/settings/roles", data={"token": _token(ada), **_form(m, **{"cap:lead": "9"})}, follow_redirects=False)
    assert r.status_code == 303 and "error=" in r.headers["location"] and permissions.cap("lead") == 4
    assert permissions.allows("admin", "people") and permissions.cap("admin") == 5
    # even with every switch off for everyone, an Admin keeps everything (and stays the only one who can undo it)
    off = {k: False for k in permissions.KEYS}
    assert ada.put("/api/permissions", json={r: {"perms": off, "cap": 0} for r in ("lead", "engineer", "viewer")}).status_code == 200
    assert ada.get("/settings/users").status_code == 200 and ada.get("/settings/roles").status_code == 200
    assert clients("kim").get("/settings/users").status_code == 403
    assert ada.post("/api/permissions/reset").status_code == 200 and all(permissions.is_default(r) for r in permissions.CONFIGURABLE)


def test_an_admin_is_never_changed_by_someone_holding_people(athena, clients):
    _set(athena, "viewer", change=True, people=True)
    vic = clients("vic")
    token = _token(vic)
    for path, data in (("/settings/users/ada/disable", {}), ("/settings/users/ada/role", {"role": "viewer", "confirm": "yes"}),
                       ("/settings/users/ada/delete", {}), ("/settings/users/ada/reset-password", {})):
        assert vic.post(path, data={"token": token, **data}).status_code == 403, path
    assert vic.post("/api/users", json={"email": "boss@example.com", "role": "admin"}).status_code == 403
    ada = athena.accounts.get("ada")
    assert ada.role == "admin" and not ada.disabled


# ----- audit, history, reset ------------------------------------------------------------------------------------------


def test_every_change_and_reset_is_audited_and_listed(athena, clients):
    ada = clients("ada")
    m = ada.get("/api/permissions").json()["roles"]
    ada.post("/settings/roles", data={"token": _token(ada), **_form(m, **{"engineer:people": True, "cap:viewer": "1",
                                                                          "viewer:approve": True})})
    with athena.db.session() as s:
        row = s.scalars(select(AuditEvent).where(AuditEvent.action == "permissions.updated")).one()
    assert row.actor == "ada"
    assert sorted((c["role"], c["permission"], c["from"], c["to"]) for c in row.detail["changes"]) == [
        ("engineer", "people", False, True), ("viewer", "approve", False, True), ("viewer", "cap", 0, 1)]
    page = ada.get("/settings/roles").text
    assert "Ada Lovelace" in page and "Engineer: Manages People on" in page and "Viewer: approval cap L0 → L1" in page
    assert "default off" in page  # the switches that differ from the defaults say so
    # nothing changed: nothing audited
    m = ada.get("/api/permissions").json()["roles"]
    ada.post("/settings/roles", data={"token": _token(ada), **_form(m)})
    with athena.db.session() as s:
        assert len(list(s.scalars(select(AuditEvent).where(AuditEvent.action == "permissions.updated")))) == 1
    r = ada.post("/settings/roles/reset", data={"token": _token(ada)}, follow_redirects=False)
    assert r.status_code == 303 and all(permissions.is_default(x) for x in permissions.CONFIGURABLE)
    with athena.db.session() as s:
        reset = s.scalars(select(AuditEvent).where(AuditEvent.action == "permissions.reset")).one()
    assert reset.actor == "ada" and len(reset.detail["changes"]) == 3
    assert "reset every role to the defaults" in ada.get("/settings/roles").text
    assert athena.db.kv_get(permissions.NS, permissions.KEY) == {}


def test_the_configuration_is_read_again_after_a_save_elsewhere(athena, monkeypatch):
    """Cached, dropped on every save here, and read again after TTL (another process, such as the CLI, may save)."""
    assert permissions.allows("viewer", "see_all")
    other = permissions.PermissionStore(athena.db, athena.config.organization_id)
    athena.db.kv_set(permissions.NS, permissions.KEY, {"viewer": {"perms": {"see_all": False}, "cap": 0}})
    assert permissions.allows("viewer", "see_all")  # still the cached copy
    monkeypatch.setattr(permissions, "TTL", 0.0)
    assert not permissions.allows("viewer", "see_all")
    other.reset(actor=Principal(id="ada", role="admin"))
    assert permissions.allows("viewer", "see_all")


def test_people_pages_describe_a_changed_role_from_its_permissions(athena, clients):
    _set(athena, "engineer", see_all=True, cap=4)
    page = clients("ada").get("/settings/users/sam").text
    assert "Engineers see every product and inbox, so there is nothing to assign" in page
    assert ("Sees every product, works cases, chats with tools that change things, adds and verifies knowledge, sets goals, "
            "routines and watched pages and adds and edits products. Approves up to L4.") in page
    # a role still at its defaults keeps round 8's words
    assert "Has all access, but can’t override an Admin. Approves up to L4." in page


def test_managing_people_never_widens_your_own_products(athena, clients):
    """An Engineer an Admin let manage People gives only the products they work, themselves included."""
    klasio, dokan = _pid(athena, "klasio"), _pid(athena, "dokan")
    _set(athena, "engineer", people=True)
    sam = clients("sam")
    assert sam.post("/api/users/eve/projects", json={"product_ids": [klasio]}).status_code == 200
    for target in ("sam", "eve"):
        r = sam.post(f"/api/users/{target}/projects", json={"product_ids": [klasio, dokan]})
        assert r.status_code in (403, 422) and "products you work yourself" in r.json()["detail"], target
    assert access_mod.user_projects(athena.db, "sam") == [klasio] and access_mod.user_projects(athena.db, "eve") == [klasio]
    assert not scope_for(athena.identity.get("sam")).allows(dokan)
    # someone who sees every product (a Lead) gives any product, as before
    assert clients("kim").post("/api/users/eve/projects", json={"product_ids": [klasio, dokan]}).status_code == 200


def test_managing_people_never_widens_your_own_reach_through_teams_levels_or_inboxes(athena):
    """Teams, per-product levels and inboxes follow the same rule as products: no self-edit way around it."""
    klasio, dokan = _pid(athena, "klasio"), _pid(athena, "dokan")
    _set(athena, "engineer", people=True)
    access = athena.access
    mine = access.create_team("Sam's", by="sam")
    with pytest.raises(NotAllowed):
        access.set_products(mine.id, [klasio, dokan], by="sam")
    access.set_products(mine.id, [klasio], by="sam")  # a product Sam works: fine
    dokan_team = access.create_team("Dokan", by="ada")
    access.set_products(dokan_team.id, [dokan], by="ada")
    with pytest.raises(NotAllowed):
        access.set_members(dokan_team.id, ["sam"], by="sam")
    with pytest.raises(NotAllowed):
        access.set_user_teams("sam", [dokan_team.id], by="sam")
    with pytest.raises(NotAllowed):
        access.set_user_teams("eve", [dokan_team.id], by="sam")
    assert access.members(dokan_team.id) == [] and not scope_for(athena.identity.get("sam")).allows(dokan)
    # Levels: not on a product out of reach, and nobody but an Admin sets their own (or their team's).
    access.set_level(klasio, max_level=1, by="ada", user_id="sam")
    for kwargs in ({"user_id": "sam"}, {"user_id": "eve", "product_id": dokan}, {"team_id": mine.id}):
        product = kwargs.pop("product_id", klasio)
        if "team_id" in kwargs:  # with no level of their own, a team level is theirs
            access.set_members(mine.id, ["sam"], by="ada")
            access.set_level(klasio, max_level=None, by="ada", user_id="sam")
            athena.accounts.update("sam", by="ada", max_level=1)
        with pytest.raises(NotAllowed):
            access.set_level(product, max_level=3, by="sam", **kwargs)
    # Inboxes: someone narrowed to some inboxes doesn't widen them, or anyone else, past their own.
    access.set_user_inboxes("sam", ["klasio-chat"], by="ada")
    for target, names in (("sam", []), ("sam", ["klasio-chat", "dokan-mail"]), ("eve", [])):
        with pytest.raises(NotAllowed):
            access.set_user_inboxes(target, names, by="sam")
    assert access.user_inboxes("sam") == ["klasio-chat"]
    access.set_user_inboxes("eve", ["klasio-chat"], by="sam")  # within their own: fine


def test_only_an_admin_raises_their_own_approval_level(athena):
    """A Lead, or an Engineer who manages People, can't undo an Admin lowering their approval level."""
    from athena.accounts import NotAllowed
    _set(athena, "engineer", people=True)
    for who in ("kim", "sam"):
        athena.accounts.update(who, by="ada", max_level=1)
        with pytest.raises(NotAllowed, match="only an Admin"):
            athena.accounts.update(who, by=who, max_level=3)
        assert athena.identity.get(who).max_level == 1
        athena.accounts.update(who, by=who, max_level=1, name="Same level")  # an unchanged level is fine
    athena.accounts.update("ada", by="ada", max_level=4)  # an Admin may
    assert athena.identity.get("ada").max_level == 4


def test_joining_leaving_or_deleting_a_team_never_raises_your_own_level(athena):
    """A team's level is the member's level: a non-Admin can't raise their own by setting a level on an empty team and
    joining it, nor by leaving or deleting a team that holds them lower. Lowering their own level stays fine."""
    klasio = _pid(athena, "klasio")
    access = athena.access
    athena.accounts.update("kim", by="ada", max_level=1)
    level = lambda: scope_for(athena.identity.get("kim")).level_for(klasio)  # noqa: E731
    mine = access.create_team("Kim's", by="kim")
    access.set_level(klasio, max_level=4, by="kim", team_id=mine.id)  # nobody in it yet: it raises nobody
    with pytest.raises(NotAllowed, match="only an Admin raises"):
        access.set_members(mine.id, ["kim"], by="kim")
    with pytest.raises(NotAllowed, match="only an Admin raises"):
        access.set_user_teams("kim", [mine.id], by="kim")
    assert level() == 1 and access.members(mine.id) == []
    athena.accounts.update("kim", by="ada", max_level=4)
    juniors = access.create_team("Juniors", by="ada")
    access.set_members(juniors.id, ["kim"], by="ada")
    access.set_level(klasio, max_level=1, by="ada", team_id=juniors.id)
    assert level() == 1
    for attempt in (lambda: access.set_user_teams("kim", [], by="kim"), lambda: access.set_members(juniors.id, [], by="kim"),
                    lambda: access.delete_team(juniors.id, by="kim"), lambda: access.set_level(klasio, max_level=None, by="kim",
                                                                                                team_id=juniors.id)):
        with pytest.raises(NotAllowed, match="only an Admin raises"):
            attempt()
        assert level() == 1 and access.members(juniors.id) == ["kim"]
    access.set_level(klasio, max_level=0, by="kim", user_id="kim")  # lowering your own is fine
    assert level() == 0


def test_saving_your_own_team_or_role_card_unchanged_or_lower_works_and_nothing_half_saves(athena, clients):
    """A Lead in a team saves its page as it renders; lowering your own product level saves; a manager narrowed to
    some inboxes saves someone whose ticks cover every inbox they could get; and a refused save writes nothing."""
    import re

    klasio = _pid(athena, "klasio")
    access = athena.access
    team = access.create_team("Support", by="ada")
    access.set_products(team.id, [klasio], by="ada")
    access.set_members(team.id, ["kim", "sam"], by="ada")
    kim = clients("kim")
    tok = re.search(r'name="token" value="([^"]+)"', kim.get(f"/settings/teams/{team.id}").text).group(1)
    r = kim.post(f"/settings/teams/{team.id}", data={"token": tok, "name": "Support desk", "members": ["kim", "sam", "eve"],
                                                     "products": [klasio], f"level:{klasio}": ""}, follow_redirects=False)
    assert "error=" not in r.headers["location"] and access.members(team.id) == ["eve", "kim", "sam"]
    # A refused part of the team page leaves the rest unsaved.
    r = kim.post(f"/settings/teams/{team.id}", data={"token": tok, "name": "Support desk", "members": ["kim", "sam"],
                                                     "products": [klasio], f"level:{klasio}": "9"}, follow_redirects=False)
    assert "error=" in r.headers["location"] and access.members(team.id) == ["eve", "kim", "sam"]
    # Joining a team and raising its level in one save is refused as a whole: neither part is written.
    athena.accounts.update("kim", by="ada", max_level=1)
    other = access.create_team("Seniors", by="ada")
    access.set_products(other.id, [klasio], by="ada")
    r = kim.post(f"/settings/teams/{other.id}", data={"token": tok, "name": "Seniors", "members": ["kim"],
                                                      "products": [klasio], f"level:{klasio}": "4"}, follow_redirects=False)
    assert "error=" in r.headers["location"] and access.members(other.id) == []
    assert not [x for x in access.product_levels() if x["subject"] == f"team:{other.id}"]
    athena.accounts.update("kim", by="ada", max_level=4)
    # The role card: lowering your own product level saves; raising it is refused before the account level changes.
    access.set_level(klasio, max_level=4, by="ada", user_id="kim")
    tok = re.search(r'name="token" value="([^"]+)"', kim.get("/settings/users/kim").text).group(1)
    r = kim.post("/settings/users/kim/role", data={"token": tok, "role": "lead", "level": "2", f"lv:{klasio}": "2",
                                                   "confirm": "yes"}, follow_redirects=False)
    assert r.status_code in (200, 303), r.text
    me = athena.identity.get("kim")
    assert me.max_level == 2 and scope_for(me).level_for(klasio) == 2
    r = kim.post("/settings/users/kim/role", data={"token": tok, "role": "lead", "level": "1", f"lv:{klasio}": "4",
                                                   "confirm": "yes"}, follow_redirects=False)
    me = athena.identity.get("kim")
    assert me.max_level == 2 and scope_for(me).level_for(klasio) == 2
    # Inboxes: a narrowed manager saving someone's every inbox as the drawer shows it leaves it as it was; giving a
    # product with it is written as a list of the inboxes, not "every inbox".
    from athena.web.people import People
    _set(athena, "engineer", people=True)
    access.set_user_inboxes("sam", ["klasio-chat"], by="ada")
    access.set_user_projects("eve", [klasio], by="ada")
    People(athena).save_projects(athena.accounts.get("eve"), [klasio], ["klasio-chat"], {}, by="sam")
    assert access.user_inboxes("eve") == []
    access.set_user_projects("eve", [], by="ada")
    People(athena).save_projects(athena.accounts.get("eve"), [klasio], ["klasio-chat"], {}, by="sam")
    assert access.user_inboxes("eve") == ["klasio-chat"]


def test_a_refused_access_or_team_save_writes_nothing_at_all(athena, clients):
    """The user access page and /api/teams check the save as a whole before writing any part of it."""
    import re

    klasio, dokan = _pid(athena, "klasio"), _pid(athena, "dokan")
    access = athena.access
    # Kim (account L1, her own L1 on Klasio) joins Seniors (L3 there) and clears her own level in one save.
    athena.accounts.update("kim", by="ada", max_level=1)
    access.set_level(klasio, max_level=1, by="ada", user_id="kim")
    seniors = access.create_team("Seniors", by="ada")
    access.set_level(klasio, max_level=3, by="ada", team_id=seniors.id)
    kim = clients("kim")
    tok = re.search(r'name="token" value="([^"]+)"', kim.get("/settings/users/kim").text).group(1)
    r = kim.post("/settings/users/kim/access", data={"token": tok, "teams": [seniors.id], f"level:{klasio}": ""},
                 follow_redirects=False)
    assert "error=" in r.headers["location"]
    assert access.members(seniors.id) == [] and scope_for(athena.identity.get("kim")).level_for(klasio) == 1
    # An Engineer managing People, narrowed to Klasio, renames a team, adds Eve, and gives it Dokan: all refused.
    _set(athena, "engineer", people=True)
    mixed = access.create_team("Mixed", by="ada")
    sam = clients("sam")
    r = sam.patch(f"/api/teams/{mixed.id}", json={"name": "Renamed", "members": ["eve"], "products": [klasio, dokan]})
    assert r.status_code == 422
    assert access.team(mixed.id).name == "Mixed" and access.members(mixed.id) == []
    before = len(access.teams())
    r = sam.post("/api/teams", json={"name": "Sams", "members": ["eve"], "products": [klasio, dokan]})
    assert r.status_code == 422 and len(access.teams()) == before


def test_a_narrowed_manager_changing_only_a_level_keeps_every_inbox(athena):
    """Eve works every inbox ([]); Sam, who manages People but only the Klasio chat, changes her level and leaves her
    inbox ticks as the drawer showed them: she keeps every inbox, not a list Sam wrote."""
    from athena.web.people import People

    klasio, dokan = _pid(athena, "klasio"), _pid(athena, "dokan")
    _set(athena, "engineer", people=True)
    athena.access.set_user_inboxes("sam", ["klasio-chat"], by="ada")
    athena.access.set_user_projects("eve", [klasio], by="ada")
    team = athena.access.create_team("Dokan", by="ada")
    athena.access.set_products(team.id, [dokan], by="ada")
    athena.access.set_members(team.id, ["eve"], by="ada")
    changed = People(athena).save_projects(athena.accounts.get("eve"), [klasio], ["klasio-chat", "dokan-mail"], {klasio: "1"}, by="sam")
    assert "inboxes" not in changed and athena.access.user_inboxes("eve") == []
    assert scope_for(athena.identity.get("eve")).level_for(klasio) == 1


def test_joining_a_team_and_lowering_a_level_in_the_same_save_works(athena, clients):
    """Kim (account L2) joins a team that approves at L4 on Klasio and, in the same save, lowers that team's level, or
    sets her own, to L1: her own level doesn't rise, so the save goes through."""
    import re

    klasio = _pid(athena, "klasio")
    access = athena.access
    athena.accounts.update("kim", by="ada", max_level=2)
    seniors = access.create_team("Seniors", by="ada")
    access.set_products(seniors.id, [klasio], by="ada")
    access.set_level(klasio, max_level=4, by="ada", team_id=seniors.id)
    kim = clients("kim")
    tok = re.search(r'name="token" value="([^"]+)"', kim.get(f"/settings/teams/{seniors.id}").text).group(1)
    r = kim.post(f"/settings/teams/{seniors.id}", data={"token": tok, "name": "Seniors", "members": ["kim"],
                                                         "products": [klasio], f"level:{klasio}": "1"}, follow_redirects=False)
    assert "error=" not in r.headers["location"], r.headers["location"]
    assert access.members(seniors.id) == ["kim"]
    assert {(lv["subject"], lv["max_level"]) for lv in access.product_levels() if lv["product_id"] == klasio} >= {(f"team:{seniors.id}", 1)}

    # The person's own page: leave, then join again while setting her own level on Klasio to L1.
    access.set_members(seniors.id, [], by="ada")
    access.set_level(klasio, max_level=4, by="ada", team_id=seniors.id)
    tok = re.search(r'name="token" value="([^"]+)"', kim.get("/settings/users/kim").text).group(1)
    r = kim.post("/settings/users/kim/access", data={"token": tok, "teams": [seniors.id], f"level:{klasio}": "1"},
                 follow_redirects=False)
    assert "error=" not in r.headers["location"], r.headers["location"]
    assert access.members(seniors.id) == ["kim"]


def test_a_narrowed_manager_takes_a_product_from_someone_on_every_inbox(athena, monkeypatch):
    """Eve works Klasio and Dokan on every inbox; Sam, who manages People but only the Klasio chat, takes Dokan away and
    leaves the Klasio ticks as the drawer showed them, Klasio's mail included: Eve had it already, so nothing widens."""
    from athena.web.people import Inbox, People

    klasio, dokan = _pid(athena, "klasio"), _pid(athena, "dokan")
    real = people_mod.inbox_catalog
    monkeypatch.setattr(people_mod, "inbox_catalog", lambda a: [*real(a), Inbox("klasio-mail", "fake", "Klasio mail", "", "", klasio)])
    _set(athena, "engineer", people=True)
    athena.access.set_user_inboxes("sam", ["klasio-chat"], by="ada")
    athena.access.set_user_projects("eve", [klasio, dokan], by="ada")
    People(athena).save_projects(athena.accounts.get("eve"), [klasio], ["klasio-chat", "klasio-mail"], {}, by="sam")
    assert access_mod.user_projects(athena.db, "eve") == [klasio]
    assert sorted(access_mod.user_inboxes(athena.db, "eve")) == ["klasio-chat", "klasio-mail"]
    # Giving someone an inbox they don't have and Sam doesn't work is still refused, and nothing of that save is written.
    athena.access.set_user_inboxes("eve", ["klasio-chat"], by="ada")
    with pytest.raises(NotAllowed):
        People(athena).save_projects(athena.accounts.get("eve"), [], ["klasio-chat", "klasio-mail"], {}, by="sam")
    assert access_mod.user_projects(athena.db, "eve") == [klasio]
