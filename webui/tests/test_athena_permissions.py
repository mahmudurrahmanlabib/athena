"""Round 9: the chat app shows Athena's tabs and controls by permission (Settings → Roles & permissions), from the
`can` map Athena sends with the session (user.can), never by role name. static/js/athena-can.js, run with node."""
from __future__ import annotations

import json

from .test_athena_home import STATIC, run_node

JS = STATIC / "js"
CAN = JS / "athena-can.js"
VIEWS = ["overview", "inbox", "approvals", "incidents", "knowledge", "projects", "people", "goals", "watched", "usage",
         "settings"]
EVERYONE = ["overview", "inbox", "approvals", "incidents", "knowledge", "goals", "usage"]


def shown(user: dict | None) -> list[str]:
    out = run_node(f"import {{ seesView }} from {json.dumps(CAN.as_uri())};\n"
                   f"const u = {json.dumps(user)};\n"
                   f"console.log(JSON.stringify({json.dumps(VIEWS)}.filter((v) => seesView(u, v))));")
    return json.loads(out)


def checks(user: dict | None, expr: str) -> object:
    return json.loads(run_node(f"import * as c from {json.dumps(CAN.as_uri())};\nconst u = {json.dumps(user)};\n"
                               f"console.log(JSON.stringify({expr}));"))


def can_map(**on: bool) -> dict:
    keys = ("see_all", "work_cases", "approve", "chat_tools", "knowledge", "goals", "products", "people", "settings",
            "connections", "change")
    return {**{k: bool(on.get(k)) for k in keys}, "cap": 0}


def test_the_default_permissions_show_the_round_8_tabs():
    lead = can_map(**{k: True for k in ("see_all", "work_cases", "approve", "chat_tools", "knowledge", "goals", "products",
                                        "people", "settings", "connections", "change")})
    engineer = can_map(work_cases=True, approve=True, chat_tools=True, change=True)
    viewer = can_map(see_all=True)
    assert shown({"role": "admin"}) == VIEWS
    assert shown({"role": "lead", "can": lead}) == VIEWS
    assert shown({"role": "viewer", "can": viewer}) == VIEWS
    assert shown({"role": "engineer", "can": engineer}) == EVERYONE
    # an Engineer looks after their own products by default: Products, Watched pages, and Settings, where both live
    own = {**engineer, "knowledge": True, "goals": True, "products": True}
    assert set(shown({"role": "engineer", "can": own})) == {*EVERYONE, "projects", "watched", "settings"}
    # an older Athena sends no permissions: the role's round-8 defaults stand in
    assert shown({"role": "engineer"}) == EVERYONE and shown({"role": "viewer"}) == VIEWS
    assert shown(None) == VIEWS  # nobody signed in yet (or Athena off): nothing hidden, as before


def test_tabs_follow_the_permissions_not_the_role_name():
    # an Engineer an Admin let manage People sees People (and Settings, where People lives), not Products
    eng = can_map(work_cases=True, change=True, people=True)
    assert shown({"role": "engineer", "can": eng}) == [*EVERYONE[:5], "people", "goals", "usage", "settings"]
    # a Viewer who no longer sees every product loses the Admin pages
    assert shown({"role": "viewer", "can": can_map()}) == EVERYONE
    # an Engineer who sets goals and watched pages gets Watched pages; one who adds products gets Products
    assert "watched" in shown({"role": "engineer", "can": can_map(goals=True)})
    assert "projects" in shown({"role": "engineer", "can": can_map(products=True)})
    # an Admin always sees everything, whatever a stale map says
    assert shown({"role": "admin", "can": can_map()}) == VIEWS


def test_controls_follow_the_permissions():
    lead_without_products = {"role": "lead", "can": can_map(see_all=True, settings=True, work_cases=True)}
    assert checks(lead_without_products, "[c.can(u, 'products'), c.looksAfterAthena(u), c.triagesUnassigned(u)]") == [False, True, True]
    eng_with_products = {"role": "engineer", "can": can_map(products=True)}
    assert checks(eng_with_products, "[c.can(u, 'products'), c.looksAfterAthena(u), c.triagesUnassigned(u)]") == [True, False, False]
    assert checks({"role": "viewer"}, "[c.can(u, 'change'), c.can(u, 'see_all')]") == [False, True]
    assert checks(None, "c.can(u, 'see_all')") is False


def test_the_athena_tab_and_its_controls_read_permissions():
    tab = (JS / "athena.js").read_text()
    assert "seesView(user, v[0])" in tab and "'admin', 'lead', 'viewer'" not in tab and ".includes(role)" not in tab
    product = (JS / "athena-product.js").read_text()
    assert "can(s.athenaUser, 'products')" in product and "role === 'admin'" not in product
    home = (JS / "athena-home.js").read_text()
    assert "triagesUnassigned(s.athenaUser)" in home and "role === 'lead'" not in home
