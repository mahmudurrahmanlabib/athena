"""Only Admins and Leads lower the approval level of a destructive tool, whoever else holds `settings` (tool_levels.py):
on the Tools & MCP page, in Configuration, from chat, for one product, and by whatever lowers one indirectly. The same
goes for how many people approve an L5 action."""

from __future__ import annotations

import os
import re
from types import SimpleNamespace

import pytest
import yaml
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from athena import mcp_store
from athena.automation.levels import LevelNotAllowed
from athena.chatsetup import ChatSetup, Refusal
from athena.config import FILE_ENV, McpServerConfig, load_config
from athena.config_layer import NotAllowed
from athena.connectors.mcp import McpConnection
from athena.db import Product
from athena.identity import ATHENA_YAML, CLI
from athena.permissions import GUARDRAILS
from athena.policy import Policy
from athena.runtime import Athena
from athena.tool_levels import FEWER_WORDS, LOWER_WORDS
from athena.tooling import Tool, ToolContext
from athena.web.app import create_app

from conftest import FakeClient

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PW = "correct horse battery staple"
URL = "https://mcp.example.com/mcp"
YAML = """\
organization_id: t
data_dir: {data}
model: {{provider: anthropic, name: claude-opus-5-5}}
mcp_servers:
  - {{name: panel, url: "https://panel.example.com/mcp", level: 5, levels: {{site_status: 1}}}}
features: {{accounts: true, setup_ui: true, product_levels: true}}
"""


def tool(name: str, *, destructive: bool = False, read_only: bool = False) -> SimpleNamespace:
    return SimpleNamespace(name=name, description=name, input_schema={"type": "object", "properties": {}},
                           annotations=SimpleNamespace(readOnlyHint=read_only, destructiveHint=destructive))


TOOLS = [tool("delete_site", destructive=True), tool("purge_cache"), tool("site_status", read_only=True)]


@pytest.fixture(autouse=True)
def _environment_restored():
    saved, loaded = dict(os.environ), set(FILE_ENV)
    yield
    os.environ.clear()
    os.environ.update(saved)
    FILE_ENV.clear()
    FILE_ENV.update(loaded)


@pytest.fixture
def desk(tmp_path, monkeypatch):
    """Ada (Admin), Lee (Lead), and Eli (Engineer) and Vic (Viewer), who were both given `settings`."""
    async def fake_open(self, timeout: float = 30.0) -> None:
        self.tools = list(TOOLS)

    monkeypatch.setattr(McpConnection, "open", fake_open)
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    monkeypatch.delenv("ATHENA_OVERRIDE", raising=False)
    (tmp_path / "athena.yaml").write_text(YAML.format(data=tmp_path / "data"))
    athena = Athena(load_config(tmp_path / "athena.yaml"), client=FakeClient([]))
    athena.accounts.hasher = FAST
    ids = {}
    for name, role in (("ada", "admin"), ("lee", "lead"), ("eli", "engineer"), ("vic", "viewer")):
        athena.accounts.create(email=f"{name}@example.com", name=name, role=role, by=CLI, password=PW, must_change=False)
        ids[name] = athena.accounts.by_email(f"{name}@example.com").id
    athena.permissions.save({"engineer": {"perms": {"settings": True, "products": True}},
                             "viewer": {"perms": {"settings": True, "change": True}}}, actor=athena.identity.get(ids["ada"]))
    open_clients = []

    def sign_in(name: str) -> TestClient:
        c = TestClient(create_app(athena, run_loop=False))
        c.__enter__()
        open_clients.append(c)
        assert c.post("/api/auth/login", json={"email": f"{name}@example.com", "password": PW}).status_code == 200
        c.csrf = c.get("/setup/tools").text.split('name="token" value="')[1].split('"')[0]
        return c

    yield SimpleNamespace(athena=athena, ids=ids, sign_in=sign_in, home=tmp_path)
    for c in open_clients:
        c.__exit__(None, None, None)


def hosting(desk, level: int = 3, **levels: int) -> None:
    """The server `hosting`, added by the operator; delete_site at L5 unless said otherwise."""
    desk.athena.setup.mcp.add(McpServerConfig(name="hosting", url=URL, level=level, allow=[t.name for t in TOOLS], levels={
        "delete_site": 5, "purge_cache": 3, "site_status": 1, **levels}), by=CLI, taken=set())
    desk.athena.apply_setup()


def shown(c: TestClient, query: str, levels: dict[str, int]) -> dict:
    """What the page adds to its form: the mark of what was saved when it was opened, and that the levels were shown."""
    marks = re.findall(r'name="opened" value="([^"]*)"', c.get(f"/setup/tools?{query}").text)
    return {"opened": marks[0] if marks else "", "seen": [f"{n}:{v}" for n, v in levels.items()]}


def save(c: TestClient, allow: tuple[str, ...] = ("delete_site", "purge_cache", "site_status"), **levels: int):
    """Save the tools of `hosting` as the page's form does."""
    form = {"token": c.csrf, "do": "save", "allow": list(allow), **{f"level:{n}": str(v) for n, v in levels.items()},
            **shown(c, "server=hosting", levels)}
    return c.post("/setup/tools/hosting/tools", data=form, follow_redirects=False)


def add(c: TestClient, allow: list[str], **levels: int):
    """Add the server under review as the page's form does."""
    form = {"token": c.csrf, "do": "save", "allow": allow, **{f"level:{n}": str(v) for n, v in levels.items()},
            **shown(c, "review=1", levels)}
    return c.post("/setup/tools/add", data=form, follow_redirects=False)


def started(c: TestClient) -> None:
    assert c.post("/setup/tools/hosting/start", data={"token": c.csrf}, follow_redirects=False).status_code == 303


def refused(r) -> bool:
    return "Only%20Admins%20and%20Leads%20lower" in r.headers["location"]


def level_of(desk, name: str = "delete_site") -> int | None:
    t = desk.athena.toolbox.tools.get(f"mcp__hosting__{name}")
    return None if t is None else t.level


# ----- Setup → Tools & MCP ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["eli", "vic"])
def test_someone_with_settings_who_is_no_lead_cannot_lower_a_destructive_tool(desk, who):
    hosting(desk)
    c = desk.sign_in(who)
    started(c)
    assert refused(save(c, delete_site=0, purge_cache=3, site_status=1))
    assert refused(save(c, delete_site=4, purge_cache=0, site_status=0))  # several at once: refused as a whole
    stored = desk.athena.setup.mcp.get("hosting")
    assert stored["levels"] == {"delete_site": 5, "purge_cache": 3, "site_status": 1} and level_of(desk) == 5


@pytest.mark.parametrize("who", ["ada", "lee"])
def test_an_admin_and_a_lead_lower_a_destructive_tool(desk, who):
    hosting(desk)
    c = desk.sign_in(who)
    started(c)
    assert "done=saved" in save(c, delete_site=2, purge_cache=3, site_status=1).headers["location"] and level_of(desk) == 2


def test_a_lead_without_settings_still_cannot_change_tools(desk):
    hosting(desk)
    c = desk.sign_in("lee")
    started(c)
    desk.athena.permissions.save({"lead": {"perms": {"settings": False}}}, actor=desk.athena.identity.get(desk.ids["ada"]))
    r = save(c, delete_site=0)  # with their own form token
    assert r.status_code == 403 and "CSRF" not in r.text and level_of(desk) == 5


def test_an_engineer_with_settings_still_raises_turns_off_and_changes_other_tools(desk):
    hosting(desk, delete_site=3)
    c = desk.sign_in("eli")
    started(c)
    assert "done=saved" in save(c, delete_site=4, purge_cache=0, site_status=0).headers["location"]
    assert (level_of(desk), level_of(desk, "purge_cache"), level_of(desk, "site_status")) == (4, 0, 0)
    assert "done=saved" in save(c, ("purge_cache",), delete_site=4, purge_cache=0, site_status=0).headers["location"]
    assert level_of(desk) is None
    # Back on at the level it had, never below it.
    assert refused(save(c, delete_site=3, purge_cache=0, site_status=0))
    assert "done=saved" in save(c, delete_site=4, purge_cache=0, site_status=0).headers["location"] and level_of(desk) == 4


def test_a_destructive_tool_cannot_be_lowered_in_two_steps_while_it_is_off(desk):
    hosting(desk)
    c = desk.sign_in("eli")
    started(c)
    assert refused(save(c, ("purge_cache",), delete_site=1, purge_cache=3))
    assert "done=saved" in save(c, ("purge_cache",), purge_cache=3).headers["location"]  # off, its level left out
    page = c.get("/setup/tools?server=hosting").text
    assert 'name="level:delete_site" value="5" form="edit-form" checked' in page  # the page offers L5 for it
    assert refused(save(c, delete_site=3, purge_cache=3))  # on again: not below it
    assert "done=saved" in save(c, purge_cache=3, site_status=1).headers["location"] and level_of(desk) == 5  # left out: L5


def test_leaving_a_level_out_does_not_drop_a_destructive_tool_to_the_servers_default(desk):
    hosting(desk)
    c = desk.sign_in("eli")
    started(c)
    assert "done=saved" in save(c, purge_cache=3, site_status=1).headers["location"] and level_of(desk) == 5


def test_an_engineer_cannot_add_a_server_with_a_destructive_tool_below_l5(desk):
    c = desk.sign_in("eli")
    found = {"token": c.csrf, "name": "hosting", "url": URL, "level": "0"}
    every = [t.name for t in TOOLS]
    assert c.post("/setup/tools/check", data=found, follow_redirects=False).status_code == 303
    page = c.get("/setup/tools?review=1").text
    assert LOWER_WORDS in page  # said before anyone tries
    r = add(c, every, delete_site=4)
    assert refused(r) and "review=1" in r.headers["location"] and desk.athena.setup.mcp.get("hosting") is None
    r = add(c, every, purge_cache=0)  # delete_site's level left out: L5 from its hint, not the server's default
    assert "done=added" in r.headers["location"] and level_of(desk) == 5 and level_of(desk, "purge_cache") == 0
    # Removing it and adding it again is no way around it.
    c.post("/setup/tools/hosting/remove", data={"token": c.csrf})
    c.post("/setup/tools/check", data=found)
    assert refused(add(c, every, delete_site=1))


def test_a_lead_adds_a_server_with_a_destructive_tool_below_l5(desk):
    c = desk.sign_in("lee")
    c.post("/setup/tools/check", data={"token": c.csrf, "name": "hosting", "url": URL, "level": "3"})
    assert LOWER_WORDS not in c.get("/setup/tools?review=1").text
    r = add(c, ["delete_site"], delete_site=3)
    assert "done=added" in r.headers["location"] and level_of(desk) == 3


def test_the_role_someone_has_when_the_change_is_written_counts(desk):
    hosting(desk)
    store, tools = desk.athena.setup.mcp, mcp_store.tool_infos(TOOLS, 3)
    desk.athena.accounts.update(desk.ids["lee"], role="engineer", by=CLI)
    with pytest.raises(mcp_store.McpStoreError, match=LOWER_WORDS):
        store.set_tools("hosting", allow=None, levels={"delete_site": 1}, by=desk.ids["lee"], tools=tools)
    with pytest.raises(mcp_store.McpStoreError, match=LOWER_WORDS):  # nobody told the store what the tools are
        store.set_tools("hosting", allow=None, levels={"delete_site": 5, "purge_cache": 1}, by=desk.ids["eli"])
    store.set_tools("hosting", allow=None, levels={"delete_site": 1}, by=CLI, tools=tools)  # the operator isn't limited
    assert store.get("hosting")["levels"] == {"delete_site": 1}


def test_the_tools_page_and_the_roles_page_say_so_before_anyone_tries(desk):
    hosting(desk)
    c, admin = desk.sign_in("eli"), desk.sign_in("ada")
    started(c)
    assert LOWER_WORDS in c.get("/setup/tools?server=hosting").text
    assert LOWER_WORDS not in admin.get("/setup/tools?server=hosting").text
    assert any(LOWER_WORDS in g for g in GUARDRAILS) and LOWER_WORDS in admin.get("/settings/roles").text


# ----- Settings → Configuration, and chat --------------------------------------------------------------------------------


def config_level(desk, path: str = "mcp_servers[panel].level") -> int:
    return next(m for m in desk.athena.config_layer.effective().mcp_servers if m.name == "panel").level


async def connected(desk) -> None:
    await desk.athena.mcp.start(desk.athena.config.mcp_servers)


LOWERING = {
    "the server's default": {"mcp_servers[panel].level": 3},
    "its own level": {"mcp_servers[panel].levels": {"site_status": 1, "delete_site": 0}},
    "the approval line": {"policy.human_approval_from": 9, "policy.auto_allowed_up_to": 9},
    "chat clients' servers": {"acp_client_mcp_level": 1},
}


@pytest.mark.parametrize("how", LOWERING)
@pytest.mark.parametrize("seen", [True, False])
async def test_configuration_refuses_an_engineer_who_lowers_a_destructive_tool(desk, how, seen):
    if seen:
        await connected(desk)
    layer = desk.athena.config_layer
    for who in ("eli", "vic"):
        with pytest.raises(NotAllowed, match=LOWER_WORDS):
            layer.set_values(LOWERING[how], by=desk.ids[who])
    assert not layer.read_override()
    layer.set_values(LOWERING[how], by=desk.ids["lee"])  # a Lead may, and so may the operator
    assert layer.read_override()
    layer.save_raw("", by=ATHENA_YAML)


def test_every_configuration_form_refuses_it(desk):
    c = desk.sign_in("eli")
    lower = {"mcp_servers[panel].level": "2"}
    for path, form in (("section/mcp_servers", lower), ("raw", {"yaml": "mcp_servers:\n  - {name: panel, level: 2}\n"}),
                       ("item", {"s": "mcp_servers", "top": "mcp_servers", "yaml": f"name: hosting\nurl: {URL}\nlevel: 0"})):
        r = c.post(f"/settings/config/{path}", data={"token": c.csrf, **form}, follow_redirects=False)
        assert r.status_code == 403 and LOWER_WORDS in r.text.replace("&#39;", "'"), path
    assert not desk.athena.config_layer.read_override()
    lead = desk.sign_in("lee")
    r = lead.post("/settings/config/section/mcp_servers", data={"token": lead.csrf, **lower}, follow_redirects=False)
    assert r.status_code == 303 and config_level(desk) == 2


async def test_resetting_a_raised_level_or_moving_a_server_lowers_it_too(desk):
    await connected(desk)
    layer, eli = desk.athena.config_layer, desk.ids["eli"]
    (desk.home / "athena.yaml").write_text(YAML.format(data=desk.home / "data").replace("level: 5", "level: 3"))
    layer.set_values({"mcp_servers[panel].level": 5}, by=desk.ids["ada"])
    for change in (lambda: layer.reset("mcp_servers[panel].level", by=eli), lambda: layer.reset_section("mcp_servers", by=eli),
                   lambda: layer.save_raw("", by=eli)):
        with pytest.raises(NotAllowed, match=LOWER_WORDS):
            change()
    layer.set_values({"mcp_servers[panel].level": 4}, by=desk.ids["ada"])
    with pytest.raises(NotAllowed, match=LOWER_WORDS):  # another address: tools nobody has seen, at L4
        layer.set_values({"mcp_servers[panel].url": URL}, by=eli)
    assert config_level(desk) == 4


def test_a_server_in_configuration_cannot_take_a_stored_servers_place_with_lower_levels(desk):
    hosting(desk)
    layer = desk.athena.config_layer
    entry = {"name": "hosting", "url": URL, "level": 5, "levels": {"purge_cache": 3, "site_status": 1}}
    with pytest.raises(NotAllowed, match=LOWER_WORDS):
        layer.add_item("mcp_servers", {**entry, "levels": {"delete_site": 1}}, by=desk.ids["eli"])
    layer.add_item("mcp_servers", {**entry, "allow": ["delete_site"], "levels": {}}, by=desk.ids["eli"])
    assert [x["name"] for x in layer.read_override()["mcp_servers"]] == ["hosting"]


async def test_configuration_still_takes_an_engineers_other_changes(desk):
    layer, eli = desk.athena.config_layer, desk.ids["eli"]
    layer.set_values({"policy.stall_hours": 12, "policy.human_approval_from": 2}, by=eli)  # nothing connected: no matter
    await connected(desk)
    layer.set_values({"mcp_servers[panel].levels": {"site_status": 0, "purge_cache": 0, "delete_site": 5}}, by=eli)
    layer.set_values({"mcp_servers[panel].allow": ["site_status"]}, by=eli)  # delete_site is off
    layer.set_values({"acp_client_mcp_level": 4}, by=eli)
    layer.remove_item("mcp_servers", "panel", by=eli)
    over = yaml.safe_load(layer.read_override_text())
    assert over["policy"] == {"stall_hours": 12, "human_approval_from": 2} and over["acp_client_mcp_level"] == 4


async def test_chat_refuses_it_before_a_card_is_shown(desk):
    chat = ChatSetup(desk.athena)
    asked = {"path": "acp_client_mcp_level", "value": "1"}
    eli, lee = (ToolContext(origin="web", operator=desk.ids[n]) for n in ("eli", "lee"))
    with pytest.raises(Refusal, match=LOWER_WORDS):
        chat.plan_config(asked, eli)
    with pytest.raises(Refusal, match=f"{LOWER_WORDS}.*Ask an Admin or a Lead"):
        await chat.set_config_value(asked, eli)
    assert "Saved" in await chat.set_config_value(asked, lee)
    assert "Saved" in await chat.set_config_value({**asked, "value": "4"}, eli)  # raising is fine


LINE_UP = {"policy.human_approval_from": 5, "policy.auto_allowed_up_to": 4}  # L5 waits for a person, L3 and L4 don't


def test_the_approval_line_counts_a_destructive_tool_that_is_off(desk):
    """Off with its L3 kept, the line moved, then on again: it would run without anyone."""
    hosting(desk, delete_site=3)
    c, layer = desk.sign_in("eli"), desk.athena.config_layer
    started(c)
    layer.set_values({"mcp_servers[panel].level": 5, "acp_client_mcp_level": 5}, by=desk.ids["ada"])
    desk.athena.config.acp_client_mcp_level = desk.athena.config.mcp_servers[0].level = 5  # as after a restart
    assert "done=saved" in save(c, ("purge_cache",), delete_site=3, purge_cache=3).headers["location"]
    with pytest.raises(NotAllowed, match="one at L3 would stop waiting"):
        layer.set_values(LINE_UP, by=desk.ids["eli"])
    assert "done=saved" in save(c, ("purge_cache",), delete_site=5, purge_cache=3).headers["location"]
    layer.set_values(LINE_UP, by=desk.ids["eli"])  # nothing destructive below L5 any more


async def test_the_approval_line_counts_the_levels_that_run_until_a_restart(desk):
    """Servers' levels wait for a restart and the line doesn't, so raising them first is no way around it."""
    await connected(desk)
    layer, eli = desk.athena.config_layer, desk.ids["eli"]
    raised = {"mcp_servers[panel].level": 5, "acp_client_mcp_level": 5}
    with pytest.raises(NotAllowed, match="one at L3 would stop waiting"):
        layer.set_values({**raised, **LINE_UP}, by=eli)
    layer.set_values(raised, by=eli)
    with pytest.raises(NotAllowed, match="one at L3 would stop waiting"):
        layer.set_values(LINE_UP, by=eli)
    desk.athena.config.acp_client_mcp_level = 5  # as after a restart
    layer.set_values(LINE_UP, by=eli)
    layer.save_raw("", by=CLI)
    # The same for a server's own default: saved at L5, and still running at L3.
    layer.set_values(raised, by=eli)
    running = desk.athena.config.mcp_servers[0]
    running.level = 3
    with pytest.raises(NotAllowed, match="one at L3 would stop waiting"):
        layer.set_values(LINE_UP, by=eli)
    running.level = 5
    layer.set_values(LINE_UP, by=eli)


def test_an_unseen_servers_default_cannot_hide_behind_a_tool_named_star(desk):
    layer, eli = desk.athena.config_layer, desk.ids["eli"]
    layer.set_values({"mcp_servers[panel].levels": {"*": 5, "site_status": 1}}, by=eli)
    with pytest.raises(NotAllowed, match=LOWER_WORDS):
        layer.set_values({"mcp_servers[panel].level": 0}, by=eli)


def test_dropping_an_unseen_tools_own_level_lowers_it_to_the_default(desk):
    layer = desk.athena.config_layer
    layer.set_values({"mcp_servers[panel].level": 3, "mcp_servers[panel].levels": {"delete_site": 5}}, by=desk.ids["ada"])
    with pytest.raises(NotAllowed, match=LOWER_WORDS):
        layer.set_values({"mcp_servers[panel].levels": {}}, by=desk.ids["eli"])


# ----- one product's own level ---------------------------------------------------------------------------------------------


async def test_a_products_own_level_for_a_destructive_tool_is_lowered_by_admins_and_leads_only(desk):
    hosting(desk, delete_site=3)
    c = desk.sign_in("eli")
    started(c)
    athena = desk.athena
    with athena.db.session() as s:
        s.add(Product(slug="orbit", name="Orbit"))
        s.commit()
    product, action = athena.products.find("orbit"), "mcp__hosting__delete_site"
    athena.levels.set(product.id, action, 4, actor=desk.ids["eli"])  # raising
    for level in (3, None):  # None: back to the tool's own L3
        with pytest.raises(LevelNotAllowed, match=LOWER_WORDS):
            athena.levels.set(product.id, action, level, actor=desk.ids["eli"])
    r = desk.sign_in("eli").put("/api/levels/products/orbit", json={"action": action, "level": 3})
    assert r.status_code == 403 and LOWER_WORDS in r.text
    with pytest.raises(NotAllowed, match=LOWER_WORDS):  # nor by switching the feature off
        athena.config_layer.set_values({"features.product_levels": False}, by=desk.ids["eli"])
    athena.levels.set(product.id, "mcp__hosting__purge_cache", 5, actor=desk.ids["eli"])
    with pytest.raises(LevelNotAllowed, match="Only Admins and Leads lower a product's approval level"):  # not destructive either
        athena.levels.set(product.id, "mcp__hosting__purge_cache", None, actor=desk.ids["eli"])
    athena.levels.set(product.id, "mcp__hosting__purge_cache", None, actor=desk.ids["lee"])
    athena.levels.set(product.id, action, 3, actor=desk.ids["lee"])
    athena.config_layer.set_values({"features.product_levels": False}, by=desk.ids["eli"])


@pytest.mark.parametrize("how", ["on", "off", "stopped"])
def test_a_products_level_is_kept_while_its_tool_is_off_or_its_server_stopped(desk, how):
    hosting(desk, delete_site=3)
    c, athena, eli = desk.sign_in("eli"), desk.athena, desk.ids["eli"]
    started(c)
    with athena.db.session() as s:
        s.add(Product(slug="orbit", name="Orbit"))
        s.commit()
    athena.levels.set(athena.products.find("orbit").id, "mcp__hosting__delete_site", 5, actor=desk.ids["lee"])
    if how == "off":
        assert "done=saved" in save(c, ("purge_cache",), delete_site=3, purge_cache=3).headers["location"]
    if how == "stopped":
        athena.mcp.connections.clear()
        athena.toolbox.unregister_source("mcp:hosting")
    with pytest.raises(NotAllowed, match="from L5 to L3 for a product"):
        athena.config_layer.set_values({"features.product_levels": False}, by=eli)
    athena.config_layer.set_values({"features.product_levels": False}, by=desk.ids["lee"])


def test_the_approval_line_counts_a_products_own_level(desk):
    hosting(desk, delete_site=2)
    c, athena, layer = desk.sign_in("eli"), desk.athena, desk.athena.config_layer
    started(c)
    layer.set_values({"mcp_servers[panel].level": 5, "acp_client_mcp_level": 5}, by=desk.ids["ada"])
    athena.config.acp_client_mcp_level = athena.config.mcp_servers[0].level = 5  # as after a restart
    with athena.db.session() as s:
        s.add(Product(slug="orbit", name="Orbit"))
        s.commit()
    athena.levels.set(athena.products.find("orbit").id, "mcp__hosting__delete_site", 4, actor=desk.ids["lee"])
    with pytest.raises(NotAllowed, match="one at L4 would stop waiting"):
        layer.set_values(LINE_UP, by=desk.ids["eli"])
    layer.set_values(LINE_UP, by=desk.ids["lee"])


@pytest.mark.parametrize("first", [{}, {"features.product_levels": False}, {"mcp_servers[hosting].level": 5}])
def test_moving_the_approval_line_cannot_bring_back_a_products_lower_level(desk, first):
    """A product's L0, saved while the tool was at L2, is held at L3 by the approval line. The line moves at once; the
    feature and the servers wait for a restart, so switching those first is no way around it."""
    athena, layer, eli = desk.athena, desk.athena.config_layer, desk.ids["eli"]
    layer.add_item("mcp_servers", {"name": "hosting", "url": URL, "level": 2}, by=CLI)
    athena.config.mcp_servers = layer.effective().mcp_servers
    athena.config.acp_client_mcp_level = 5
    athena.toolbox.register(Tool("mcp__hosting__delete_site", "Delete a site", {"type": "object"}, lambda i, c: None, level=2,
                                 source="mcp:hosting", kind="delete"))
    with athena.db.session() as s:
        s.add(Product(slug="orbit", name="Orbit"))
        s.commit()
    product, action = athena.products.find("orbit").id, "mcp__hosting__delete_site"
    athena.levels.set(product, action, 0, actor=desk.ids["lee"])
    layer.set_values({"mcp_servers[hosting].level": 3}, by=eli)
    athena.config.mcp_servers = layer.effective().mcp_servers  # as after a restart
    assert athena.levels._effective(action, 3, product) == 3
    if first:
        layer.set_values(first, by=eli)
    with pytest.raises(NotAllowed, match=f"{LOWER_WORDS}.*from L3 to L0 for a product"):
        layer.set_values({"policy.human_approval_from": 4}, by=eli)
    with pytest.raises(NotAllowed, match=f"{LOWER_WORDS}.*from L3 to L0 for a product"):
        layer.set_values({**first, "policy.human_approval_from": 4}, by=eli)
    layer.set_values({"policy.human_approval_from": 4}, by=desk.ids["lee"])
    assert layer.effective().policy.human_approval_from == 4


async def test_chat_sends_nobody_to_an_admin_for_a_value_that_is_wrong(desk):
    chat = ChatSetup(desk.athena)
    with pytest.raises(Refusal) as e:
        chat.plan_config({"path": "off_hours.auto_upto_level", "value": "5"}, ToolContext(origin="web", operator=desk.ids["eli"]))
    assert "Ask an Admin" not in str(e.value)


def test_a_server_that_listed_no_tools_counts_as_unseen(desk):
    store = desk.athena.setup.mcp
    with pytest.raises(mcp_store.McpStoreError, match=LOWER_WORDS):
        store.add(McpServerConfig(name="hosting", url=URL, level=0), by=desk.ids["eli"], taken=set(), tools=[])
    hosting(desk)
    with pytest.raises(mcp_store.McpStoreError, match=LOWER_WORDS):
        store.set_tools("hosting", allow=None, levels={}, by=desk.ids["eli"], tools=[])


def test_a_program_running_under_a_stored_servers_name_says_nothing_about_its_tools(desk):
    """A server with both a program and an address runs the program."""
    hosting(desk)
    c = desk.sign_in("eli")
    started(c)
    conn = mcp_store.connection(desk.athena, "hosting")
    conn.cfg = conn.cfg.model_copy(update={"command": "other-server"})
    conn.tools = [tool("delete_site"), tool("purge_cache"), tool("site_status")]  # none of them destructive there
    assert refused(save(c, delete_site=0, purge_cache=3, site_status=1)) and level_of(desk) == 5


# ----- how many people approve an L5 action -----------------------------------------------------------------------------------

PEOPLE, PAGER = "policy.restricted_reviewers", "features.pager"


def starts_with(desk, values: dict) -> None:
    """These settings saved by the Admin, and running, as after a restart."""
    layer, athena = desk.athena.config_layer, desk.athena
    if values:
        layer.set_values(values, by=desk.ids["ada"])
    saved = layer.effective()
    athena.config.features, athena.config.policy = saved.features, saved.policy


def approvers(desk) -> int:
    return Policy(desk.athena.config_layer.effective()).approvals_required(5)


CUTS = {  # what is saved, and the change that leaves fewer people
    "a lower number": ({PEOPLE: 3}, {PEOPLE: 2}),
    "one person": ({}, {PEOPLE: 1}),
    "the pager on": ({}, {PAGER: True}),
    "the number unset with the pager on": ({PAGER: True, PEOPLE: 2}, {PEOPLE: None}),
    "the number unset with the pager off": ({PEOPLE: 3}, {PEOPLE: None}),
    "both at once": ({PEOPLE: 3}, {PAGER: True, PEOPLE: 2}),
}


@pytest.mark.parametrize("how", CUTS)
def test_only_an_admin_or_a_lead_has_fewer_people_approve_an_l5_action(desk, how):
    """No server is connected here: L5 covers built-in actions too."""
    saved, change = CUTS[how]
    starts_with(desk, saved)
    layer, was = desk.athena.config_layer, approvers(desk)
    before = layer.read_override_text()
    for who in ("eli", "vic"):
        with pytest.raises(NotAllowed, match=FEWER_WORDS):
            layer.set_values(change, by=desk.ids[who])
    assert layer.read_override_text() == before and approvers(desk) == was
    for who in ("lee", "ada", CLI):
        layer.set_values(change, by=desk.ids.get(who, who))
        assert approvers(desk) < was
        layer.save_raw(before, by=CLI)


@pytest.mark.parametrize(("saved", "change"), [
    ({}, {PEOPLE: 3}), ({PEOPLE: 1}, {PEOPLE: 2}), ({PEOPLE: 1}, {PEOPLE: None}), ({PAGER: True}, {PEOPLE: 2}),
    ({PAGER: True}, {PAGER: False}), ({PEOPLE: 2}, {PAGER: True}), ({}, {PAGER: True, PEOPLE: 2}), ({PEOPLE: 1}, {PAGER: True}),
])
def test_anyone_with_settings_keeps_or_raises_how_many_people_approve(desk, saved, change):
    starts_with(desk, saved)
    was = approvers(desk)
    desk.athena.config_layer.set_values(change, by=desk.ids["eli"])
    assert approvers(desk) >= was


def test_every_way_of_saving_refuses_fewer_approvers(desk):
    starts_with(desk, {PEOPLE: 3, "policy.stall_hours": 12})
    layer, eli, c = desk.athena.config_layer, desk.ids["eli"], desk.sign_in("eli")
    before = layer.read_override_text()
    for path, form in (("section/policy", {PEOPLE: "1"}), ("raw", {"yaml": "policy: {restricted_reviewers: 1}\n"}),
                       ("raw", {"yaml": "features: {pager: true}\n"}), ("reset", {"path": PEOPLE}), ("reset", {"section": "policy"})):
        r = c.post(f"/settings/config/{path}", data={"token": c.csrf, **form}, follow_redirects=False)
        assert r.status_code == 403 and FEWER_WORDS in r.text, (path, form)
    for change in (lambda: layer.reset(PEOPLE, by=eli), lambda: layer.reset_section("policy", by=eli)):
        with pytest.raises(NotAllowed, match=FEWER_WORDS):
            change()
    assert layer.read_override_text() == before
    lead = desk.sign_in("lee")
    r = lead.post("/settings/config/reset", data={"token": lead.csrf, "path": PEOPLE}, follow_redirects=False)
    assert r.status_code == 303 and approvers(desk) == 2


async def test_chat_refuses_fewer_approvers_before_a_card_is_shown(desk):
    chat = ChatSetup(desk.athena)
    eli, lee = (ToolContext(origin="web", operator=desk.ids[n]) for n in ("eli", "lee"))
    pager, one = {"feature": "pager", "on": True}, {"path": PEOPLE, "value": "1"}
    for plan, asked in ((chat.plan_feature, pager), (chat.plan_config, one)):
        with pytest.raises(Refusal, match=f"{FEWER_WORDS}.*Ask an Admin or a Lead"):
            plan(asked, eli)
        plan(asked, lee)
    with pytest.raises(Refusal, match=FEWER_WORDS):
        await chat.set_feature(pager, eli)
    assert "Saved" in await chat.set_config_value({**one, "value": "3"}, eli)
    await chat.set_feature(pager, eli)  # three people still approve
    assert approvers(desk) == 3


@pytest.mark.parametrize("together", [True, False])
def test_the_pager_that_runs_until_a_restart_counts(desk, together):
    """The number changes at once and the pager at the next start: switching the pager off is no cover for unsetting it."""
    starts_with(desk, {PAGER: True, PEOPLE: 2})
    layer, eli = desk.athena.config_layer, desk.ids["eli"]
    if not together:
        layer.set_values({PAGER: False}, by=eli)
    with pytest.raises(NotAllowed, match="until Athena restarts this would take it from 2 to 1"):
        layer.set_values({PEOPLE: None, **({PAGER: False} if together else {})}, by=eli)
    desk.athena.config.features["pager"] = False
    layer.set_values({PAGER: False}, by=eli)
    layer.set_values({PEOPLE: None}, by=eli)  # after the restart


def test_the_page_says_who_may_reduce_the_number_of_approvers(desk):
    c = desk.sign_in("eli")
    assert FEWER_WORDS in c.get("/settings/config?s=policy").text
    assert any("reduce how many people approve an L5 action" in g for g in GUARDRAILS)
