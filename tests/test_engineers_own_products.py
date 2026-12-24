"""Engineers look after the products they work: knowledge, goals, routines, watched pages and the product itself, without
reaching another product or inbox, and without letting Athena send more on her own."""

from __future__ import annotations

import asyncio
import importlib
import re
from typing import Any

import httpx
import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena import access as access_mod
from athena import goals, permissions, product_reach, routines
from athena.accounts import NotAllowed
from athena.automation.levels import LevelNotAllowed
from athena.config import McpServerConfig
from athena.db import AuditEvent, Case, Knowledge, Product
from athena.db_connectors import ConnectorRecord
from athena.db_sources import ProductSource
from athena.events import InboundEvent
from athena.identity import CLI
from athena.permissions import DEFAULTS, PermissionStore
from athena.products import product_for_repo
from athena.runtime import Athena
from athena.scope import scope_for
from athena.techwatch.sources import fetch_manifests
from athena.tooling import ToolContext
from athena.tools import _product_repos
from athena.web import knowledge as knowledge_page
from athena.web.app import create_app

from conftest import FakeClient, make_config

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PW = "correct horse battery staple"
FEATURES = {"accounts": True, "team_scope": True, "connector_store": True, "product_onboarding": True, "product_levels": True,
            "watched_pages": True, "vuln_watch": True, "auto_send": True}
OWN = ("knowledge", "goals", "products")
migration = importlib.import_module("athena.migrations.1801_engineer_permission_choices")


@pytest.fixture
def athena(tmp_path, monkeypatch) -> Athena:
    """Sam works Klasio (klasio-chat), nobody but Admins and Leads works Dokan (dokan-chat); spare-chat is free."""
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    cfg = make_config(tmp_path, features=dict(FEATURES), products=["Klasio", "Dokan"], connectors=[],
                      mcp_servers=[McpServerConfig(name="handbook", url="https://mcp.example.com")])
    a = Athena(cfg, client=FakeClient([]))
    a.accounts.hasher = FAST
    for email, role, name in (("ada@example.com", "admin", "Ada Lovelace"), ("kim@example.com", "lead", "Kim Park"),
                              ("sam@example.com", "engineer", "Sam Rivera"), ("vic@example.com", "viewer", "Vic Stone")):
        user, temp = a.accounts.create(email=email, role=role, name=name, by=CLI)
        a.accounts.change_password(user.id, temp, PW)
    access_mod.set_user_projects(a.db, "sam", [_pid(a, "klasio")], by="test")
    for name, owner in (("klasio-chat", "klasio"), ("dokan-chat", "dokan"), ("spare-chat", None)):
        a.connector_store.create(type="crisp", name=name, settings={"website_id": f"w-{name}"}, by=CLI)
        if owner:
            a.connector_store.update(name, by=CLI, product_id=_pid(a, owner))
    return a


def _pid(athena: Athena, slug: str) -> str:
    return next(p.id for p in athena.products.all() if p.slug == slug)


def _owner(athena: Athena, inbox: str) -> str | None:
    return athena.connector_store.get(inbox).record.product_id


def _settings(athena: Athena, slug: str) -> dict[str, Any]:
    return dict(athena.products.get(_pid(athena, slug)).settings or {})


def _set_auto_send(athena: Athena, slug: str, mode: str) -> None:
    with athena.db.session() as s:
        row = s.get(Product, _pid(athena, slug))
        row.settings = {**(row.settings or {}), "auto_send": mode}


@pytest.fixture
def clients(athena):
    made: dict[str, TestClient] = {}

    def get(who: str) -> TestClient:
        if who not in made:
            c = made[who] = TestClient(create_app(athena, run_loop=False))
            c.__enter__()
            r = c.post("/login", data={"email": f"{who}@example.com", "password": PW}, follow_redirects=False)
            assert r.status_code == 303, r.text
        return made[who]

    yield get
    for c in made.values():
        c.__exit__(None, None, None)


def _token(c: TestClient) -> str:
    return c.get("/account").text.split('name="token" value="')[1].split('"')[0]


def _post(c: TestClient, path: str, **data: Any):
    return c.post(path, data={"token": _token(c), **data}, follow_redirects=False)


def _access(c: TestClient, product_id: str, inboxes: list[str], **more: Any):
    return _post(c, f"/products/{product_id}/access", inbox_list="1", inboxes=inboxes, **more)


def _refused(r) -> bool:
    return r.status_code in (400, 403, 404, 409, 422) or (r.status_code == 303 and "error=" in r.headers["location"])


async def _tool(athena: Athena, who: str, tool_name: str, **tool_input: Any):
    async def yes(tool, tool_input, summary=None):
        return "allow"

    return await athena.toolbox.call(tool_name, tool_input, ToolContext(origin="web", operator=who), permission=yes)


# ----- the defaults, and choices already saved ---------------------------------------------------------------------------


def test_engineers_look_after_their_products_by_default_and_nothing_more(athena):
    sam = athena.identity.get("sam")
    assert all(permissions.allows(sam, k) for k in OWN)
    assert not any(permissions.allows(sam, k) for k in ("see_all", "people", "settings", "connections"))
    assert permissions.cap(sam) == 3 and sam.max_level == 3
    assert not any(permissions.allows(athena.identity.get("vic"), k) for k in OWN)


def test_a_reviewer_without_an_account_gets_nothing_new(tmp_path):
    a = Athena(make_config(tmp_path, products=["Klasio"], features={"product_onboarding": True}), client=FakeClient([]))
    assert not any(permissions.allows(a.identity.get("agent"), k) for k in OWN)
    with TestClient(create_app(a, run_loop=False)) as c:
        r = c.put(f"/api/products/{_pid(a, 'klasio')}/project", json={"auto_send": "off"}, auth=("agent", "agent-token"))
        assert r.status_code == 403


def test_a_choice_an_admin_saved_wins_over_the_new_default(athena, clients):
    stored = DEFAULTS["engineer"].as_dict()
    stored["perms"].update(dict.fromkeys(OWN, False))
    athena.db.kv_set("permissions", "roles", {"engineer": {**stored, "cap": 2}})  # saved before: only the cap was changed
    permissions.invalidate()
    assert not any(permissions.allows("engineer", k) for k in OWN) and permissions.cap("engineer") == 2
    klasio = _pid(athena, "klasio")
    assert _refused(_access(clients("sam"), klasio, ["klasio-chat", "spare-chat"])) and _owner(athena, "spare-chat") is None


def _saved(athena: Athena, action: str = "permissions.updated", role: str = "engineer", **switches: bool) -> None:
    """The audit entry a save from before this version left."""
    athena.db.audit("test", "ada", action, changes=[{"role": role, "permission": k, "from": not v, "to": v} for k, v in switches.items()])


def _after_upgrade(athena: Athena) -> dict[str, bool]:
    migration.upgrade(athena.db.engine)
    migration.upgrade(athena.db.engine)  # two processes may start at once
    permissions.invalidate()
    return {k: permissions.allows("engineer", k) for k in OWN}


def test_a_permission_an_admin_turned_on_and_off_again_stays_off_after_the_upgrade(athena):
    _saved(athena, products=True, goals=True)
    _saved(athena, products=False)
    assert _after_upgrade(athena) == {"knowledge": True, "goals": True, "products": False}
    assert permissions.cap("engineer") == 3 and permissions.allows("engineer", "approve")


def test_a_reset_and_another_roles_choice_dont_hold_the_new_defaults_back(athena):
    _saved(athena, products=False)
    _saved(athena, "permissions.reset", products=False)
    _saved(athena, role="lead", goals=False)
    assert _after_upgrade(athena) == dict.fromkeys(OWN, True)
    assert athena.db.kv_get("permissions", "roles") is None


@pytest.mark.parametrize("stored", [None, [], {"engineer": None}, {"engineer": {}}, {"engineer": {"perms": None, "cap": 2}},
                                    {"engineer": {"perms": {"products": "no"}}}])
def test_the_upgrade_survives_malformed_records_and_keeps_the_choice(athena, stored):
    athena.db.audit("test", "ada", "permissions.updated", changes="?")
    with athena.db.session() as s:
        s.add(AuditEvent(org_id="test", actor="ada", action="permissions.updated", detail=["?"]))
    _saved(athena, products=False)
    athena.db.kv_set("permissions", "roles", stored)
    assert _after_upgrade(athena) == {"knowledge": True, "goals": True, "products": False}
    assert permissions.cap("engineer") == (2 if stored and (stored.get("engineer") or {}).get("cap") else 3)


def test_the_upgrade_leaves_a_stored_engineer_entry_alone(athena):
    before = {"engineer": {**DEFAULTS["engineer"].as_dict(), "cap": 2}}  # as earlier versions saved one: every switch
    athena.db.kv_set("permissions", "roles", before)
    _saved(athena, products=False)
    _after_upgrade(athena)
    assert athena.db.kv_get("permissions", "roles") == before


def test_an_admin_turns_it_off_for_engineers_in_settings(athena, clients):
    athena.permissions.save({"engineer": {"perms": dict.fromkeys(OWN, False)}}, actor=athena.identity.get("ada"))
    klasio, sam = _pid(athena, "klasio"), clients("sam")
    assert _refused(_access(sam, klasio, ["klasio-chat", "spare-chat"])) and _owner(athena, "spare-chat") is None
    assert sam.put(f"/api/products/{klasio}/project", json={"slack_channel": "#x"}).status_code == 403


# ----- inboxes ---------------------------------------------------------------------------------------------------------------


def test_an_engineer_adds_a_free_inbox_and_lets_go_of_their_own(athena, clients):
    klasio, sam = _pid(athena, "klasio"), clients("sam")
    r = _access(sam, klasio, ["klasio-chat", "spare-chat"])
    assert r.status_code == 303 and "error=" not in r.headers["location"]
    assert _owner(athena, "spare-chat") == klasio and _owner(athena, "klasio-chat") == klasio
    assert not _refused(_access(sam, klasio, ["klasio-chat"])) and _owner(athena, "spare-chat") is None


def test_an_engineer_moves_an_inbox_between_two_products_they_work(athena, clients):
    klasio, dokan = _pid(athena, "klasio"), _pid(athena, "dokan")
    access_mod.set_user_projects(athena.db, "sam", [klasio, dokan], by="test")
    assert not _refused(_access(clients("sam"), klasio, ["klasio-chat", "dokan-chat"])) and _owner(athena, "dokan-chat") == klasio


def test_an_engineer_cant_take_another_products_inbox_and_nothing_of_the_form_is_saved(athena, clients):
    klasio, dokan, sam = _pid(athena, "klasio"), _pid(athena, "dokan"), clients("sam")
    r = _access(sam, klasio, ["klasio-chat", "spare-chat", "dokan-chat"], slack_channel="#klasio", auto_send="off")
    assert _refused(r) and "Dokan" not in r.text + r.headers.get("location", "")
    assert _owner(athena, "dokan-chat") == dokan and _owner(athena, "spare-chat") is None
    assert "slack_channel" not in _settings(athena, "klasio")
    # a made-up name reads the same as a taken one, so the form doesn't say which inboxes there are
    other = _access(sam, klasio, ["klasio-chat", "no-such-inbox"])
    assert (other.status_code, other.headers.get("location"), other.text) == (r.status_code, r.headers.get("location"), r.text)


def test_new_cases_keep_going_to_the_inboxs_own_product_after_a_refused_form(athena, clients):
    _access(clients("sam"), _pid(athena, "klasio"), ["klasio-chat", "dokan-chat"])
    event = InboundEvent(event_type="case.message.received", source="dokan-chat", idempotency_key="m1",
                         payload={"thread_ref": "t1", "subject": "Help", "body": "My site is down", "customer": {"email": "p@example.com"}})
    case_id = asyncio.run(athena.ingest(event)).case_id
    with athena.db.session() as s:
        assert s.get(Case, case_id).product_id == _pid(athena, "dokan")
    assert not scope_for(athena.identity.get("sam")).allows(_pid(athena, "dokan"))


def test_an_inbox_whose_connection_names_another_product_isnt_free(athena, clients):
    athena.connector_store.create(type="freescout", name="mail", by=CLI, settings={
        "url": "https://help.example.com", "mailbox_id": 3, "mailbox_products": {"3": "dokan"}})
    assert _refused(_access(clients("sam"), _pid(athena, "klasio"), ["klasio-chat", "mail"])) and _owner(athena, "mail") is None


def test_someone_narrowed_to_some_inboxes_changes_only_those(athena, clients):
    klasio = _pid(athena, "klasio")
    athena.connector_store.create(type="crisp", name="klasio-vip", settings={"website_id": "w-vip"}, by=CLI)
    athena.connector_store.update("klasio-vip", by=CLI, product_id=klasio)
    access_mod.set_user_inboxes(athena.db, "sam", ["klasio-chat"], by="test")
    sam = clients("sam")
    assert _refused(_access(sam, klasio, ["klasio-chat", "klasio-vip", "spare-chat"])) and _owner(athena, "spare-chat") is None
    assert _refused(_access(sam, klasio, ["klasio-chat"])) and _owner(athena, "klasio-vip") == klasio


@pytest.mark.parametrize("who", ["ada", "kim"])
def test_people_who_see_every_product_still_move_any_inbox(athena, clients, who):
    klasio = _pid(athena, "klasio")
    assert not _refused(_access(clients(who), klasio, ["klasio-chat", "dokan-chat"])) and _owner(athena, "dokan-chat") == klasio


def test_the_page_shows_a_taken_inbox_as_unavailable_without_naming_the_other_product(athena, clients):
    klasio = _pid(athena, "klasio")
    for path in (f"/products/{klasio}", "/projects/new"):
        page = clients("sam").get(path)
        assert page.status_code == 200 and product_reach.INBOX_TAKEN in page.text, path
        assert "spare-chat" in page.text and "dokan" not in page.text.lower(), path
        assert not re.search(r'name="inboxes" value="dokan-chat"(?![^>]*disabled)', page.text), path
        assert product_reach.INBOX_TAKEN not in clients("kim").get(path).text, path  # as before for someone who sees every product


def _form_values(page: str) -> list[str]:
    """What a browser sends for the inbox list as it opens: ticked boxes that aren't disabled, and hidden ones."""
    found = [re.search(r'value="([^"]*)"', x) for x in re.findall(r'<input [^>]*name="inboxes"[^>]*>', page)
             if 'type="hidden"' in x or (" checked" in x and " disabled" not in x)]
    return [m[1] for m in found if m]


def test_an_inbox_that_also_serves_a_hidden_product_stays_and_the_form_still_saves(athena, clients):
    klasio, sam = _pid(athena, "klasio"), clients("sam")
    athena.connector_store.create(type="freescout", name="dokan-desk", by=CLI, settings={"mailbox_products": {"1": "Klasio", "2": "Dokan"}})
    athena.connector_store.update("dokan-desk", by=CLI, product_id=klasio)
    page = sam.get(f"/products/{klasio}").text
    assert "dokan" not in page.lower() and product_reach.INBOX_SHARED in page
    values = _form_values(page)
    assert len(values) == 2 and "" not in values
    assert not _refused(_access(sam, klasio, [*values, "spare-chat"], slack_channel="#klasio"))
    assert _owner(athena, "dokan-desk") == _owner(athena, "spare-chat") == klasio and _settings(athena, "klasio")["slack_channel"] == "#klasio"
    r = _access(sam, klasio, ["klasio-chat"])  # they couldn't add it back, so they can't take it off
    assert _refused(r) and _owner(athena, "dokan-desk") == klasio and _owner(athena, "spare-chat") == klasio
    with athena.db.session() as s:  # its address says as much as its name
        row = s.get(ConnectorRecord, athena.connector_store.get("dokan-desk").record.id)
        row.settings = {**row.settings, "base_url": "https://help.dokan.example"}
    assert "help.dokan.example" in clients("kim").get("/products").text
    assert "dokan" not in sam.get("/products").text.lower()
    assert not _refused(_access(clients("kim"), klasio, ["klasio-chat"])) and _owner(athena, "dokan-desk") is None


def test_a_marketplace_listing_for_another_product_keeps_its_inbox_and_its_name(athena, clients):
    athena.connector_store.create(type="marketplace", name="appsumo", by=CLI, settings={"listings": [
        {"site": "appsumo", "url": "https://appsumo.com/products/a/", "product": "Dokan"},
        {"site": "appsumo", "url": "https://appsumo.com/products/b/", "product": "Billing Desk"}]})
    assert _refused(_access(clients("sam"), _pid(athena, "klasio"), ["klasio-chat", "appsumo"])) and _owner(athena, "appsumo") is None
    _post(clients("sam"), "/projects/new", name="Billing Desk")
    assert not any(p.name == "Billing Desk" for p in athena.products.all())


@pytest.mark.parametrize("mode", ["off", "routine"])
def test_the_inbox_picker_says_new_tickets_follow_the_products_auto_send(athena, clients, mode):
    _set_auto_send(athena, "klasio", mode)
    page = clients("sam").get(f"/products/{_pid(athena, 'klasio')}").text
    assert ("Tickets from an inbox you add follow this product&#39;s auto-send setting (currently" in page
            or "Tickets from an inbox you add follow this product's auto-send setting (currently" in page) == (mode != "off")


# ----- another product, and who works one --------------------------------------------------------------------------------


def test_another_products_pages_and_forms_are_not_found_for_an_engineer(athena, clients):
    dokan, sam = _pid(athena, "dokan"), clients("sam")
    assert sam.get(f"/products/{dokan}").status_code == 404
    for r in (_access(sam, dokan, ["dokan-chat", "spare-chat"]), _post(sam, f"/products/{dokan}/about", description="mine"),
              sam.put(f"/api/products/{dokan}/project", json={"slack_channel": "#mine"}),
              sam.post(f"/api/products/{dokan}/sources", json={"kind": "docs", "url": "https://docs.example.com"}),
              _post(sam, "/routines/dokan/goals/add", metric="csat", target="4"),
              _post(sam, "/routines/dokan", stalled="on"), _post(sam, "/routines/dokan/tech-watch/settings", owner="sam"),
              sam.put("/api/levels/products/dokan", json={"action": "add_note", "level": 3})):
        assert r.status_code == 404, (r.request.url, r.status_code)
    assert _owner(athena, "spare-chat") is None and goals.goals(athena, dokan) == []


def test_an_engineer_doesnt_choose_who_works_a_product(athena, clients):
    klasio, sam = _pid(athena, "klasio"), clients("sam")
    _access(sam, klasio, ["klasio-chat"], people="1", members=["sam", "vic"])
    assert access_mod.project_members(athena.db, klasio) == ["sam"]
    assert 'name="members"' not in sam.get(f"/products/{klasio}").text
    assert _refused(sam.post("/api/users/sam/projects", json={"product_ids": [klasio, _pid(athena, "dokan")]}))
    assert access_mod.user_projects(athena.db, "sam") == [klasio]


# ----- auto-send and approval levels -------------------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["routine", "all"])
def test_an_engineer_cant_let_athena_send_more_by_form_or_api(athena, clients, mode):
    klasio, sam = _pid(athena, "klasio"), clients("sam")
    r = sam.put(f"/api/products/{klasio}/project", json={"auto_send": mode, "slack_channel": "#klasio"})
    assert r.status_code == 403 and "Only Admins and Leads let Athena send more on her own" in r.json()["detail"]
    assert _refused(_access(sam, klasio, ["klasio-chat", "spare-chat"], auto_send=mode)) and _owner(athena, "spare-chat") is None
    assert not {"auto_send", "slack_channel"} & set(_settings(athena, "klasio"))


def test_an_engineer_turns_athenas_sending_down_and_saves_the_form_with_it_unchanged(athena, clients):
    klasio, sam = _pid(athena, "klasio"), clients("sam")
    _set_auto_send(athena, "klasio", "all")
    assert not _refused(_access(sam, klasio, ["klasio-chat"], auto_send="all", slack_channel="#klasio"))
    assert _settings(athena, "klasio")["slack_channel"] == "#klasio"
    assert sam.put(f"/api/products/{klasio}/project", json={"auto_send": "routine"}).status_code == 200
    assert sam.put(f"/api/products/{klasio}/project", json={"auto_send": "all"}).status_code == 403  # and not back up
    assert _settings(athena, "klasio")["auto_send"] == "routine"
    assert "Only Admins and Leads" in sam.get(f"/products/{klasio}").text


@pytest.mark.parametrize("who", ["ada", "kim"])
def test_admins_and_leads_still_raise_what_athena_sends(athena, clients, who):
    r = clients(who).put(f"/api/products/{_pid(athena, 'klasio')}/project", json={"auto_send": "all"})
    assert r.status_code == 200 and _settings(athena, "klasio")["auto_send"] == "all"


def test_an_engineer_given_every_product_still_cant_raise_what_athena_sends(athena, clients):
    athena.permissions.save({"engineer": {"perms": {"see_all": True}}}, actor=athena.identity.get("ada"))
    assert clients("sam").put(f"/api/products/{_pid(athena, 'dokan')}/project", json={"auto_send": "all"}).status_code == 403


async def test_an_engineer_raises_a_products_approval_level_but_never_lowers_it(athena, clients):
    klasio, sam = _pid(athena, "klasio"), clients("sam")
    was = athena.levels.catalog()["add_note"]
    assert sam.put("/api/levels/products/klasio", json={"action": "add_note", "level": was + 2}).status_code == 200
    for level in (was + 1, None):
        r = sam.put("/api/levels/products/klasio", json={"action": "add_note", "level": level})
        assert r.status_code == 403 and "Admins and Leads" in r.json()["detail"]
    with pytest.raises(LevelNotAllowed):
        athena.levels.set(klasio, "add_note", was, actor="sam")
    assert clients("kim").put("/api/levels/products/klasio", json={"action": "add_note", "level": None}).status_code == 200


# ----- adding a product --------------------------------------------------------------------------------------------------


def test_an_engineer_adds_a_product_with_a_free_inbox_and_works_it(athena, clients):
    r = _post(clients("sam"), "/projects/new", name="Weather", inboxes=["spare-chat"])
    assert r.status_code == 303, r.text[:400]
    weather = _pid(athena, "weather")
    assert _owner(athena, "spare-chat") == weather and access_mod.project_members(athena.db, weather) == ["sam"]
    assert set(access_mod.user_projects(athena.db, "sam")) == {_pid(athena, "klasio"), weather}


@pytest.mark.parametrize("form", [
    {"inboxes": ["dokan-chat"]}, {"inboxes": ["spare-chat", "dokan-chat"]}, {"members": ["vic"]}, {"start_from": "dokan", "copy": ["sla"]},
    {"name": "Dokan"}, {"name": "dokan!"}, {"internal_kind": "mcp", "internal_mcp": "handbook", "internal_mcp_tool": "read"},
])
def test_a_refused_new_product_isnt_created(athena, clients, form):
    if form.get("start_from"):
        form = {**form, "start_from": _pid(athena, "dokan")}
    before = [(p.id, p.name, dict(p.settings or {})) for p in athena.products.all()]
    r = _post(clients("sam"), "/projects/new", **{"name": "Weather", **form})
    assert r.status_code == 400, form
    assert [(p.id, p.name, dict(p.settings or {})) for p in athena.products.all()] == before
    assert _owner(athena, "spare-chat") is None and _owner(athena, "dokan-chat") == _pid(athena, "dokan")
    assert access_mod.user_projects(athena.db, "sam") == [_pid(athena, "klasio")]


def test_a_new_product_cant_borrow_a_name_a_mailbox_already_goes_by(athena, clients):
    """A FreeScout mailbox finds its product by name: calling a new product that would bring its tickets along."""
    athena.connector_store.create(type="freescout", name="mail", by=CLI, settings={
        "url": "https://help.example.com", "mailbox_id": 3, "mailbox_products": {"3": "Billing Desk"}})
    for name in ("Billing Desk", "billing-desk"):
        r = _post(clients("sam"), "/projects/new", name=name)
        assert r.status_code == 400 and product_reach.NAME_REFUSED.split("'")[0] in r.text
    assert _post(clients("kim"), "/projects/new", name="Billing Desk").status_code == 303


async def test_chat_adds_a_product_by_the_same_rules(athena):
    out = await _tool(athena, "sam", "add_project", name="Dokan", learn=False)
    assert out.is_error and product_reach.NAME_REFUSED in out.content
    out = await _tool(athena, "sam", "add_project", name="Weather", learn=False)
    assert not out.is_error, out.content
    assert access_mod.project_members(athena.db, _pid(athena, "weather")) == ["sam"]


# ----- knowledge and sources ---------------------------------------------------------------------------------------------


def _entry(athena: Athena, product_id: str | None, title: str) -> str:
    with athena.db.session() as s:
        row = Knowledge(org_id=athena.config.organization_id, title=title, body="text", status="proposed", product_id=product_id)
        s.add(row)
        s.flush()
        return row.id


def _product_of(athena: Athena, entry_id: str) -> tuple[str | None, str]:
    with athena.db.session() as s:
        row = s.get(Knowledge, entry_id)
        return row.product_id, row.status


def test_an_engineer_verifies_knowledge_only_on_their_products(athena, clients):
    klasio, dokan, sam = _pid(athena, "klasio"), _pid(athena, "dokan"), clients("sam")
    mine, theirs, nobodys = _entry(athena, klasio, "Mine"), _entry(athena, dokan, "Theirs"), _entry(athena, None, "Old")
    assert _post(sam, f"/knowledge/{mine}/status/verified").status_code == 303 and _product_of(athena, mine) == (klasio, "verified")
    for entry in (theirs, nobodys):
        assert _post(sam, f"/knowledge/{entry}/status/verified").status_code == 404
        assert _post(sam, f"/knowledge/{entry}/edit", title="x", body="y").status_code == 404
    assert _refused(_post(sam, "/knowledge/entries", title="x", body="y", product_id=dokan))
    assert sam.post("/api/knowledge", json={"title": "x", "body": "y", "product_id": dokan}).status_code in (403, 404, 422)


def test_an_engineer_cant_move_knowledge_into_another_product(athena, clients):
    klasio, dokan, sam = _pid(athena, "klasio"), _pid(athena, "dokan"), clients("sam")
    mine = _entry(athena, klasio, "Mine")
    assert _refused(_post(sam, f"/knowledge/{mine}/product", product_id=dokan))
    assert sam.post(f"/api/knowledge/{mine}/product", json={"product_id": dokan}).status_code in (404, 422)
    assert _product_of(athena, mine)[0] == klasio
    assert not _refused(_post(clients("kim"), f"/knowledge/{mine}/product", product_id=dokan)) and _product_of(athena, mine)[0] == dokan


def _sources(athena: Athena, slug: str = "klasio") -> list[ProductSource]:
    return athena.sources.list(_pid(athena, slug))


async def test_an_mcp_source_from_an_engineer_waits_for_someone_who_sees_every_product(athena, clients, monkeypatch):
    synced: list[str] = []

    async def sync(source_id: str, **kwargs: Any) -> None:
        synced.append(source_id)

    sam, klasio = clients("sam"), _pid(athena, "klasio")
    assert not _refused(_post(sam, "/knowledge/sources", how="mcp", mcp_server="handbook", tool="read", product_id=klasio))
    (src,) = _sources(athena)
    assert src.settings["pending_approval"] and src.schedule == "manual"
    assert (await athena.sources.sync(src.id)).error == "waiting for approval"  # "Sync sources now" doesn't go around it
    monkeypatch.setattr(athena.sources, "sync", sync)
    assert _post(sam, f"/knowledge/sources/{src.id}/approve").status_code == 403 and synced == []
    assert "Approve and sync" not in sam.get("/knowledge?tab=sources").text
    clients("kim").get("/project", params={"to": klasio})  # Kim sees two products, so the page wants one picked
    assert "Approve and sync" in clients("kim").get("/knowledge?tab=sources").text
    assert _post(clients("kim"), f"/knowledge/sources/{src.id}/approve").status_code == 303
    assert "pending_approval" not in _sources(athena)[0].settings
    r = sam.post(f"/api/products/{klasio}/sources", json={"kind": "internal_kb", "mcp_server": "handbook"})
    assert r.status_code == 403 and r.json()["detail"] == product_reach.MCP_REFUSED


def test_an_engineer_cant_read_another_products_repository_into_their_own(athena, clients):
    athena.sources.add(_pid(athena, "dokan"), kind="github_repo", url="https://github.com/acme/dokan", actor=CLI)
    sam, klasio = clients("sam"), _pid(athena, "klasio")
    for body in ({"kind": "github_repo", "url": "https://github.com/acme/dokan"},
                 {"kind": "github_repo", "url": "https://github.com:443/acme/dokan"},
                 {"kind": "github_repo", "url": "https://me@github.com//acme/dokan.GIT"},
                 {"kind": "internal_kb", "url": "https://github.com/Acme/dokan/tree/main/docs"}):
        assert sam.post(f"/api/products/{klasio}/sources", json=body).status_code == 403
    assert _refused(_post(sam, "/knowledge/sources", how="github", url_github="https://github.com/acme/dokan", product_id=klasio))
    assert _sources(athena) == []


def _repo_source(athena: Athena, slug: str, repo: str, kind: str = "github_repo") -> ProductSource:
    return athena.sources.add(_pid(athena, slug), kind=kind, url=f"https://github.com/{repo}", actor=CLI)


def _waits(src: ProductSource) -> bool:
    return src.settings.get("pending_approval") is True and src.settings["proposed_by"] == "sam" and src.schedule == "manual"


def test_a_repository_one_of_their_products_uses_is_read_at_once(athena, clients):
    _repo_source(athena, "klasio", "acme/klasio")
    r = clients("sam").post(f"/api/products/{_pid(athena, 'klasio')}/sources",
                            json={"kind": "internal_kb", "url": "https://github.com/Acme/Klasio/tree/main/docs"})
    assert r.status_code == 201 and "pending_approval" not in r.json()["settings"] and r.json()["schedule"] == "nightly"


async def test_a_repository_no_product_uses_waits_however_it_is_added(athena, clients, monkeypatch):
    synced: list[str] = []

    async def sync(source_id: str, **kwargs: Any) -> None:
        synced.append(source_id)

    monkeypatch.setattr(athena.onboarding, "start", lambda *a, **k: None)
    monkeypatch.setattr(athena.sources, "sync", sync)
    sam, kim, klasio = clients("sam"), clients("kim"), _pid(athena, "klasio")
    r = sam.post(f"/api/products/{klasio}/sources", json={"kind": "github_repo", "url": "https://github.com/acme/one", "schedule": "weekly"})
    assert r.status_code == 201
    assert not _refused(_post(sam, f"/ui/products/{klasio}/sources", kind="internal_kb", url="https://github.com/acme/two"))
    assert not _refused(_post(sam, "/knowledge/sources", how="github", url_github="https://github.com/acme/three", product_id=klasio))
    assert len(_sources(athena)) == 3 and all(_waits(s) for s in _sources(athena)) and synced == []
    r = _post(sam, "/projects/new", name="Billing", internal_github="https://github.com/acme/four")
    assert r.status_code == 303 and _waits(_sources(athena, "billing")[0])
    # nothing uses a waiting repository, and only someone who sees every product approves it
    assert product_for_repo(athena.db, "acme/one") is None and _product_repos(athena, klasio) == set()
    one = next(s for s in _sources(athena) if s.url.endswith("/one"))
    assert _post(sam, f"/knowledge/sources/{one.id}/approve").status_code == 403
    sam.get("/project", params={"to": klasio})  # Sam works two products now, so the page wants one picked
    page = sam.get("/knowledge?tab=sources").text
    assert "acme/one" in page and "Approve and sync" not in page and "Sync now" not in page
    assert _post(kim, f"/knowledge/sources/{one.id}/approve").status_code == 303
    one = athena.sources.get(one.id)
    assert "pending_approval" not in one.settings and one.schedule == "weekly"
    assert product_for_repo(athena.db, "acme/one").id == klasio


def test_a_web_page_on_github_doesnt_make_its_repository_theirs(athena, clients):
    api = f"/api/products/{_pid(athena, 'klasio')}/sources"
    assert clients("sam").post(api, json={"kind": "docs", "url": "https://github.com/acme/secret"}).status_code == 201
    r = clients("sam").post(api, json={"kind": "github_repo", "url": "https://github.com/acme/secret"})
    assert r.status_code == 201 and r.json()["settings"]["pending_approval"] is True


@pytest.mark.parametrize("where", ["docs_repo", "connection", "releases"])
def test_a_repository_set_outside_the_sources_counts_as_used(athena, clients, where):
    dokan = _pid(athena, "dokan")
    if where == "docs_repo":
        with athena.db.session() as s:
            row = s.get(Product, dokan)
            row.settings = {**(row.settings or {}), "docs_repo": "acme/hidden"}
    else:
        athena.connector_store.create(type="github", name="gh", by=CLI, settings={
            "repo": "acme/hidden" if where == "connection" else "acme/other", "release_repos": ["acme/hidden"]})
        athena.connector_store.update("gh", by=CLI, product_id=dokan)
    r = clients("sam").post(f"/api/products/{_pid(athena, 'klasio')}/sources", json={"kind": "github_repo", "url": "https://github.com/acme/hidden"})
    assert r.status_code == 403 and r.json()["detail"] == product_reach.REPO_REFUSED


def test_people_who_see_every_product_add_any_repository_at_once(athena, clients):
    for who in ("ada", "kim"):
        r = clients(who).post(f"/api/products/{_pid(athena, 'klasio')}/sources", json={"kind": "github_repo", "url": f"https://github.com/acme/{who}"})
        assert r.status_code == 201 and "pending_approval" not in r.json()["settings"]


def test_an_engineer_cant_send_the_settings_that_skip_approval_or_open_a_public_repository(athena, clients):
    api = f"/api/products/{_pid(athena, 'klasio')}/sources"
    for settings, status in (({"store_public": True}, 403), ({"pending_approval": False}, 400)):
        r = clients("sam").post(api, json={"kind": "internal_kb", "url": "https://github.com/acme/x", "settings": settings})
        assert r.status_code == status and _sources(athena) == []


# ----- goals, routines, watched pages, tech watch -------------------------------------------------------------------------


async def test_an_engineer_sets_goals_and_routines_only_on_their_products(athena, clients):
    out = await _tool(athena, "sam", "set_goal", project="Klasio", metric="first_response", target=30)
    assert not out.is_error and len(goals.goals(athena, _pid(athena, "klasio"))) == 1
    out = await _tool(athena, "sam", "set_goal", project="Dokan", metric="first_response", target=30)
    assert out.is_error and goals.goals(athena, _pid(athena, "dokan")) == []
    sam = clients("sam")
    assert sam.put("/api/routines/klasio", json={"stalled": False}).status_code == 200
    assert sam.put("/api/routines/dokan", json={"stalled": False}).status_code == 404


async def test_an_engineer_watches_pages_only_for_their_products(athena, clients):
    klasio, dokan, sam, kim = _pid(athena, "klasio"), _pid(athena, "dokan"), clients("sam"), clients("kim")
    mine = sam.post("/api/watched-pages", json={"url": "https://klasio.example.com/", "product_id": klasio})
    assert mine.status_code == 201, mine.text
    for body in ({"url": "https://a.example.com/"}, {"url": "https://b.example.com/", "product_id": dokan}):
        assert sam.post("/api/watched-pages", json=body).status_code in (403, 404, 422)
    page = f"/api/watched-pages/{mine.json()['id']}"
    for product_id in (None, "", dokan):
        assert sam.patch(page, json={"product_id": product_id}).status_code in (403, 404, 422)
    shared = kim.post("/api/watched-pages", json={"url": "https://shared.example.com/"}).json()["id"]
    theirs = kim.post("/api/watched-pages", json={"url": "https://dokan.example.com/", "product_id": dokan}).json()["id"]
    for page_id in (shared, theirs):
        assert sam.patch(f"/api/watched-pages/{page_id}", json={"label": "x"}).status_code in (403, 404)
        assert sam.delete(f"/api/watched-pages/{page_id}").status_code in (403, 404)
    assert _post(sam, "/watched-pages/mode", mode="off").status_code == 403
    out = await _tool(athena, "sam", "watch_page", url="https://c.example.com/")
    assert out.is_error and "Which product" in out.content
    assert (await _tool(athena, "sam", "stop_watching_page", page=shared)).is_error
    assert sam.get("/watched-pages").status_code == 200 and "Dokan" not in sam.get("/watched-pages").text


async def test_tech_watch_runs_an_engineers_products_and_keeps_its_hour_for_people_who_see_all(athena, clients, monkeypatch):
    ran: list[str | None] = []

    async def run(product_id: str | None = None):
        ran.append(product_id)
        return []

    async def post_digest(product: Product) -> None:
        return None

    monkeypatch.setattr(athena.techwatch, "run", run)
    monkeypatch.setattr(athena.techwatch, "post_digest", post_digest)
    path = "/api/techwatch/run"
    assert clients("sam").post(path, json={}).status_code == 200 and set(ran) <= {_pid(athena, "klasio")}
    assert clients("sam").post(path, json={"product": "dokan"}).status_code == 404
    ran.clear()
    assert clients("kim").post(path, json={}).status_code == 200 and ran == [None]
    assert _post(clients("sam"), "/routines/klasio/tech-watch/settings", run_hour="3").status_code == 403


def test_an_engineer_cant_have_tech_watch_read_another_products_repository(athena, clients):
    athena.sources.add(_pid(athena, "dokan"), kind="github_repo", url="https://github.com/acme/dokan", actor=CLI)
    athena.techwatch.configure(_pid(athena, "dokan"), repos=["acme/dokan-pro"], actor=CLI)
    sam, form, api = clients("sam"), "/routines/klasio/tech-watch/settings", "/api/techwatch/products/klasio"
    for repo in ("acme/dokan", "Acme/Dokan", "acme/dokan-pro"):
        assert _refused(_post(sam, form, repos=f"acme/klasio, {repo}", security_owner="sam"))
        r = sam.put(api, json={"repos": [repo]})
        assert r.status_code == 403 and r.json()["detail"] == product_reach.REPO_REFUSED
    assert not _settings(athena, "klasio").get("techwatch")
    _repo_source(athena, "klasio", "acme/klasio")
    assert not _refused(_post(sam, form, repos="acme/klasio"))
    r = sam.put(api, json={"repos": ["acme/klasio", "acme/unused"]})
    assert r.status_code == 403 and r.json()["detail"] == product_reach.REPO_UNUSED
    assert clients("kim").put(api, json={"repos": ["acme/klasio", "acme/unused"]}).status_code == 200
    assert sam.put(api, json={"repos": ["acme/klasio", "acme/unused"]}).status_code == 200  # already theirs now
    assert clients("kim").put(api, json={"repos": ["acme/dokan"]}).status_code == 200  # a Lead sees both


async def test_an_engineer_switches_on_routines_that_message_customers(athena, clients):
    """The owner allowed this on purpose: `goals` covers every routine, those that send without a person approving included."""
    athena.config.features["csat_survey"] = True
    athena.config.policy.auto_acknowledge, athena.config.policy.followups_require_approval = True, False
    klasio, sam, ids = _pid(athena, "klasio"), clients("sam"), ("ack", "csat", "followup_24h")

    def on() -> set[str]:
        return {r["id"] for r in routines.state(athena, athena.products.get(klasio)) if r["on"]} & set(ids)

    def all_off() -> None:
        assert sam.put("/api/routines/klasio", json=dict.fromkeys(ids, False)).status_code == 200 and on() == set()

    all_off()
    assert sam.put("/api/routines/klasio", json=dict.fromkeys(ids, True)).status_code == 200 and on() == set(ids)
    all_off()
    assert not _refused(_post(sam, "/routines/klasio", shown=list(ids), on=list(ids))) and on() == set(ids)
    all_off()
    assert not _refused(_post(sam, "/routines/klasio/all-on")) and on() == set(ids)
    all_off()
    for rid in ids:
        out = await _tool(athena, "sam", "set_routine", project="Klasio", routine=rid, on=True)
        assert not out.is_error, out.content
    assert on() == set(ids)


# ----- without per-product access ------------------------------------------------------------------------------------------


def test_without_per_product_access_engineers_dont_get_every_product_by_default(tmp_path, monkeypatch):
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    a = Athena(make_config(tmp_path, products=["Klasio", "Dokan"], features={**FEATURES, "team_scope": False}), client=FakeClient([]))
    a.accounts.hasher = FAST
    for email, role in (("ada@example.com", "admin"), ("sam@example.com", "engineer"), ("kim@example.com", "lead")):
        user, temp = a.accounts.create(email=email, role=role, name=email[:3], by=CLI)
        a.accounts.change_password(user.id, temp, PW)
    assert not any(permissions.allows("engineer", k) for k in OWN) and all(permissions.allows("lead", k) for k in OWN)
    with TestClient(create_app(a, run_loop=False)) as c:
        c.post("/login", data={"email": "sam@example.com", "password": PW})
        assert c.put(f"/api/products/{_pid(a, 'dokan')}/project", json={"slack_channel": "#x"}).status_code == 403
    with TestClient(create_app(a, run_loop=False)) as c:
        c.post("/login", data={"email": "ada@example.com", "password": PW})
        page = c.get("/settings/roles").text
        assert "Per-product access is off" in page and "<small>changed</small>" not in page
    a.permissions.save({"engineer": {"perms": {"goals": True}}}, actor=a.identity.get("ada"))  # an Admin still may
    assert permissions.allows("engineer", "goals") and not permissions.allows("engineer", "products")
    a.permissions.reset(actor=a.identity.get("ada"))
    assert not permissions.allows("engineer", "goals")


# ----- what the review found ------------------------------------------------------------------------------------------------


def test_uptime_monitors_need_the_services_permission(tmp_path, monkeypatch):
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    a = Athena(make_config(tmp_path, products=["Klasio"], features={**FEATURES, "companion_services": True}), client=FakeClient([]))
    a.accounts.hasher = FAST
    user, temp = a.accounts.create(email="sam@example.com", role="engineer", name="Sam", by=CLI)
    a.accounts.change_password(user.id, temp, PW)
    access_mod.set_user_projects(a.db, "sam", [_pid(a, "klasio")], by="test")
    path = f"/api/products/{_pid(a, 'klasio')}/monitors"
    with TestClient(create_app(a, run_loop=False)) as c:
        c.post("/login", data={"email": "sam@example.com", "password": PW})
        assert c.get(path).status_code == 403
        assert c.post(path, json={"urls": ["http://n8n:5678/healthz"]}).status_code == 403


def test_an_engineer_without_the_knowledge_permission_cant_verify_from_the_product_page(athena, clients):
    klasio = _pid(athena, "klasio")
    entry = _entry(athena, klasio, "Mine")
    path = f"/products/{klasio}/knowledge/{entry}/verified"
    athena.permissions.save({"engineer": {"perms": {"knowledge": False}}}, actor=athena.identity.get("ada"))
    assert _post(clients("sam"), path).status_code == 403 and _product_of(athena, entry)[1] == "proposed"
    assert _post(clients("kim"), path).status_code == 303 and _product_of(athena, entry)[1] == "verified"


async def test_an_engineers_chat_doesnt_describe_a_product_they_cant_see(athena):
    hidden, missing = await _tool(athena, "sam", "get_product", product="Dokan"), await _tool(athena, "sam", "get_product", product="Nope")
    assert "Known: Klasio." in hidden.content and hidden.content.replace("Dokan", "Nope") == missing.content
    assert "(no brief yet)" in (await _tool(athena, "sam", "get_product", product="Klasio")).content
    assert "(no brief yet)" in (await _tool(athena, "kim", "get_product", product="Dokan")).content


def test_adding_knowledge_doesnt_tell_whether_a_hidden_product_exists(athena, clients):
    a, b = (clients("sam").post("/api/knowledge", json={"title": "x", "body": "y", "product": name}) for name in ("dokan", "nope!"))
    assert a.status_code == b.status_code == 422 and a.json()["detail"].replace("dokan", "nope!") == b.json()["detail"]


# ----- the pages open ------------------------------------------------------------------------------------------------------


def test_the_pages_an_engineer_now_works_with_open_without_naming_other_products(athena, clients):
    klasio, sam = _pid(athena, "klasio"), clients("sam")
    for path in ("/products", "/settings/projects", f"/products/{klasio}", "/projects/new", "/knowledge", "/goals", "/settings/routines",
                 "/routines/klasio", "/routines/klasio/tech-watch", "/watched-pages"):
        page = sam.get(path)
        assert page.status_code == 200 and "Dokan" not in page.text, path
    for path in ("/settings/users", "/settings/access", "/settings/connections"):
        assert sam.get(path).status_code == 403, path


def test_the_rule_is_checked_against_the_persons_products_now(athena):
    rows = [{"name": "dokan-chat", "product_id": _pid(athena, "dokan")}, {"name": "spare-chat", "product_id": None}]
    assert product_reach.inbox_blocks(athena, athena.identity.get("sam"), rows) == {"dokan-chat": product_reach.INBOX_TAKEN}
    assert product_reach.inbox_blocks(athena, athena.identity.get("kim"), rows) == {}
    assert knowledge_page.is_lead(athena.identity.get("sam")) and not knowledge_page.is_admin(athena.identity.get("sam"))
    with pytest.raises(NotAllowed):
        athena.access.set_user_projects("sam", [_pid(athena, "dokan")], by="sam")
    with athena.db.session() as s:
        assert len(list(s.scalars(select(Product)))) == 2


@pytest.mark.parametrize("path", ["%2e%2e/%2e%2e/dokan/contents/composer.json", "../../dokan/contents/x", "a?ref=x", "a#b", "a\\..\\b", "./a"])
async def test_a_tech_watch_manifest_path_never_leaves_its_repository(athena, clients, path):
    r = clients("sam").put("/api/techwatch/products/klasio", json={"manifests": [path]})
    assert r.status_code == 400 and not _settings(athena, "klasio").get("techwatch")
    asked: list[str] = []

    def github(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return httpx.Response(200, text="{}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(github)) as http:  # one saved before this was checked
        await fetch_manifests(http, "acme/klasio", token="fake", paths=[path, "my app/composer.json"])
    assert asked == ["https://api.github.com/repos/acme/klasio/contents/my%20app/composer.json"]


@pytest.mark.parametrize("manifests", ["composer.json", [5], {"a": 1}])
def test_tech_watch_manifests_must_be_a_list_of_paths(athena, clients, manifests):
    assert clients("sam").put("/api/techwatch/products/klasio", json={"manifests": manifests}).status_code == 400


@pytest.mark.parametrize("wrong", [{"schedule": ["nightly"]}, {"schedule": "bogus"}, {"settings": {"exclude": 5}},
                                   {"settings": {"include": [1]}}])
def test_a_malformed_source_is_refused_when_added_even_if_it_would_wait(athena, clients, wrong):
    klasio = _pid(athena, "klasio")
    r = clients("sam").post(f"/api/products/{klasio}/sources", json={"kind": "github_repo", "url": "https://github.com/acme/new", **wrong},
                            headers={"X-CSRF-Token": _token(clients("sam"))})
    assert r.status_code == 400 and athena.sources.list(klasio) == []
    assert clients("ada").get("/knowledge?tab=sources").status_code == 200


def test_saving_a_proposed_repository_in_connections_approves_it(athena, clients):
    klasio, path = _pid(athena, "klasio"), "/settings/connections/github/projects"
    waits = product_reach.proposed("sam", "weekly")
    athena.sources.add(klasio, kind="github_repo", url="https://github.com/acme/new", schedule="manual", settings=waits, actor="sam")
    assert "error=" not in _post(clients("ada"), path, **{f"repo_{klasio}": "Acme/New"}).headers["location"]
    [src] = athena.sources.list(klasio)
    assert src.schedule == "weekly" and not (src.settings or {}).get("pending_approval")
    # changing the repository to one that waits leaves one source, not two
    athena.sources.add(klasio, kind="github_repo", url="https://github.com/acme/next", schedule="manual", settings=waits, actor="sam")
    _post(clients("ada"), path, **{f"repo_{klasio}": "acme/next"})
    assert [x.url for x in athena.sources.list(klasio)] == ["https://github.com/acme/next"]


def test_an_engineer_who_manages_connections_cant_approve_their_own_repository_there(athena, clients):
    athena.permissions.save({"engineer": {"perms": {"connections": True}}}, actor=athena.identity.get("ada"))
    klasio, path = _pid(athena, "klasio"), "/settings/connections/github/projects"
    athena.sources.add(_pid(athena, "dokan"), kind="github_repo", url="https://github.com/acme/dokan", actor=CLI)
    athena.sources.add(klasio, kind="github_repo", url="https://github.com/acme/new", schedule="manual",
                       settings=product_reach.proposed("sam", "nightly"), actor="sam")
    for repo in ("acme/new", "acme/dokan", "acme/unused"):
        assert _refused(_post(clients("sam"), path, **{f"repo_{klasio}": repo, f"level_{klasio}": "2"})), repo
    [src] = athena.sources.list(klasio)
    assert src.settings["pending_approval"] and "issue_level" not in _settings(athena, "klasio")


def test_changing_only_the_cap_doesnt_give_engineers_every_product_when_team_scope_goes_off(athena):
    ada = athena.identity.get("ada")
    athena.permissions.save({"engineer": {"perms": {"goals": False}, "cap": 2}}, actor=ada)
    unscoped = PermissionStore(athena.db, per_product=False).read()["engineer"]
    assert unscoped.cap == 2 and not any(unscoped.perms[k] for k in OWN)
    assert athena.permissions.read()["engineer"].perms == {**DEFAULTS["engineer"].perms, "goals": False}
