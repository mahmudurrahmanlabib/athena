"""Crisp for Athena and for each person (plans/030).

Part A: Crisp's official MCP server, added in Setup → Tools & MCP for Athena's own notes, can never message a visitor,
delete or block without a person's approval (mcp_store.py, CRISP_OFFICIAL_HOST). No test here reaches Crisp: the
server's tools are fakes.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from athena import mcp_store
from athena.config import McpServerConfig
from athena.connectors.mcp import McpConnection
from athena.db import Database
from athena.identity import CLI
from athena.mcp_store import McpStore
from athena.runtime import Athena
from athena.secretbox import SecretBox
from athena.web.app import create_app

from conftest import FakeClient, make_config

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PW = "correct horse battery staple"
CRISP = "https://api.crisp.chat/mcp/"
TOKEN = "Bearer fake-crisp-workspace-token-000"


def tool(name: str, *, read_only: bool = False) -> SimpleNamespace:
    notes = SimpleNamespace(readOnlyHint=read_only, destructiveHint=False)
    return SimpleNamespace(name=name, description=name.replace("_", " "), annotations=notes,
                           input_schema={"type": "object", "properties": {}})


# A few of the official server's tools, as fakes. Crisp's own hints aren't relied on: none of these claims to be destructive.
CRISP_TOOLS = [
    tool("list_conversations", read_only=True),
    tool("send_conversation_message_note"),
    tool("send_conversation_message_text"),
    tool("send_conversation_message_file"),
    tool("remove_conversation"),
    tool("block_visitor"),
]


@pytest.fixture
def fake_crisp_mcp(monkeypatch):
    seen: list[str | None] = []

    async def fake_open(self, timeout: float = 30.0) -> None:
        seen.append(self.cfg.url)
        self.tools = list(CRISP_TOOLS)

    monkeypatch.setattr(McpConnection, "open", fake_open)
    return seen


@pytest.fixture
def admin(tmp_path, monkeypatch):
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    monkeypatch.delenv("ATHENA_SETUP_MODEL_KEY", raising=False)
    athena = Athena(make_config(tmp_path, features={"accounts": True, "setup_ui": True}, reviewers=[]), client=FakeClient([]))
    athena.accounts.hasher = FAST
    athena.accounts.create(email="ada@example.com", name="Ada", role="admin", by=CLI, password=PW, must_change=False)
    c = TestClient(create_app(athena, run_loop=False))
    c.__enter__()
    assert c.post("/api/auth/login", json={"email": "ada@example.com", "password": PW}).status_code == 200
    c.athena = athena
    c.csrf = c.get("/setup/account").text.split('name="token" value="')[1].split('"')[0]
    yield c
    c.__exit__(None, None, None)


def running_levels(athena: Athena, server: str) -> dict[str, int]:
    prefix = f"mcp__{server}__"
    return {n.removeprefix(prefix): t.level for n, t in athena.toolbox.tools.items() if t.source == f"mcp:{server}"}


def mark(page: str) -> str:
    """The tool table's mark of what was saved when the page was opened."""
    return page.split('name="opened" value="', 1)[1].split('"', 1)[0]


def test_crisps_official_server_cannot_message_a_visitor_without_approval(admin, fake_crisp_mcp, tmp_path):
    athena = admin.athena
    r = admin.post("/setup/tools/check", data={"token": admin.csrf, "name": "crisp", "url": CRISP, "authorization": TOKEN,
                                               "level": "1"}, follow_redirects=False)
    assert r.status_code == 303 and fake_crisp_mcp == [CRISP]
    # The review starts the visitor-messaging, removing and blocking tools at L3; the note keeps the server's L1.
    page = admin.get("/setup/tools?review=1").text
    assert 'name="level:send_conversation_message_note" value="1" form="add-form" checked' in page
    for name in ("send_conversation_message_text", "send_conversation_message_file", "remove_conversation", "block_visitor"):
        assert f'name="level:{name}" value="3" form="add-form" checked' in page, name
    # The Admin allows every tool and picks L1 for all of them: the guarded ones still wait for a person.
    every = [t.name for t in CRISP_TOOLS]
    opened = mark(page)
    r = admin.post("/setup/tools/add", data={"token": admin.csrf, "opened": opened, "allow": every, **{f"level:{n}": "1" for n in every}},
                   follow_redirects=False)
    assert r.headers["location"] == "/setup/tools?done=added%3Acrisp"
    guarded = {"send_conversation_message_text": 3, "send_conversation_message_file": 3, "remove_conversation": 3, "block_visitor": 3}
    want = {"list_conversations": 1, "send_conversation_message_note": 1, **guarded}
    assert running_levels(athena, "crisp") == want
    assert athena.setup.mcp.get("crisp")["levels"] == want
    assert all(athena.policy.needs_human(level) for name, level in running_levels(athena, "crisp").items() if name in guarded)
    assert not athena.policy.needs_human(running_levels(athena, "crisp")["send_conversation_message_note"])
    # Editing the tools later can't lower them either, and the note keeps whatever level the Admin chooses.
    opened = mark(admin.get("/setup/tools?server=crisp").text)
    r = admin.post("/setup/tools/crisp/tools", data={"token": admin.csrf, "opened": opened,
                                                     "allow": ["send_conversation_message_text", "send_conversation_message_note"],
                                                     "level:send_conversation_message_text": "0",
                                                     "level:send_conversation_message_note": "2"}, follow_redirects=False)
    assert r.headers["location"] == "/setup/tools?done=saved%3Acrisp"
    assert running_levels(athena, "crisp") == {"send_conversation_message_text": 3, "send_conversation_message_note": 2}
    # A restart reads it back through the guard as well.
    again = Athena(make_config(tmp_path, features=dict(athena.config.features), reviewers=[]), client=FakeClient([]))
    cfg = next(m for m in again.config.mcp_servers if m.name == "crisp")
    assert cfg.levels == {**want, "send_conversation_message_note": 2}  # the ones left out are off, at the level they had


def test_a_level_stored_below_the_crisp_guard_is_read_back_raised(tmp_path):
    db = Database(f"sqlite:///{tmp_path / 'a.db'}")
    db.create_all()
    store = McpStore(db, SecretBox(["k" * 40]), "t")
    store.add(McpServerConfig(name="crisp", url=CRISP, level=1, allow=["send_conversation_message_text"]), by="ada", taken=set())
    store.add(McpServerConfig(name="everything", url="https://API.Crisp.Chat./mcp/", level=0), by="ada", taken=set())
    store.add(McpServerConfig(name="other", url="https://mcp.example.com/mcp", level=1, levels={"send_conversation_message_text": 1}),
              by="ada", taken=set())
    # Saved before the guard existed, or changed in the database by hand.
    rows = db.kv_get("mcp", "servers")
    rows[0]["levels"] = {"send_conversation_message_text": 0}
    db.kv_set("mcp", "servers", rows)
    configs = {c.name: c for c in store.configs()}
    assert configs["crisp"].levels == {"send_conversation_message_text": 3} and configs["crisp"].level == 1
    # Every tool allowed: a tool with no level of its own runs at the server's, so that rises to L3.
    assert configs["everything"].level == 3
    # Another server's tools with the same names are left as the Admin set them.
    assert configs["other"].level == 1 and configs["other"].levels == {"send_conversation_message_text": 1}
    assert {s["name"]: s["levels"] for s in store.list()}["crisp"] == {"send_conversation_message_text": 3}
    conn = McpConnection(configs["crisp"])
    conn.tools = [tool("send_conversation_message_text")]
    assert [t.level for t in conn.as_tools()] == [3]


def test_the_guard_names_only_visitor_messages_and_deletes_on_crisps_own_host():
    g = mcp_store.guarded
    assert g(CRISP, "send_conversation_message_text", 0) == 3
    assert g(CRISP, "send_conversation_message_note", 0) == 0
    assert g(CRISP, "delete_people_profile", 1) == 3 and g(CRISP, "ban_visitor", 2) == 3
    assert g(CRISP, "send_conversation_message_text", 5) == 5  # never lowers a level
    assert g(CRISP, "get_conversation", 1) == 1
    assert g("https://crisp.example.com/mcp/", "send_conversation_message_text", 1) == 1
    assert g("https://api.crisp.chat.evil.example/mcp/", "send_conversation_message_text", 1) == 1
    assert mcp_store.suggested_level(tool("send_conversation_message_text", read_only=True), 3, CRISP) == ("read-only", 3)
