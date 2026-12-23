"""The console's override of athena.yaml (config_layer.py), Settings → Configuration (web/config_page.py), restarting
in place (restart.py), and the shared "Overnight and background work" panel."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any, get_args

import pytest
import yaml
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from athena import config_layer as cl
from athena import restart
from athena.config import FEATURES, FILE_ENV, Config, McpOrigin, load_config, merge_config, read_env_file
from athena.identity import CLI
from athena.runtime import Athena
from athena.web.app import create_app

from conftest import FakeClient

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PW = "correct horse battery staple"

YAML = """\
organization_id: t
organization_name: Acme
data_dir: {data}
timezone: Asia/Dhaka
model:
  provider: anthropic
  name: claude-opus-5-5
policy:
  stall_hours: 24
web:
  public_url: ${{CFG_TEST_PUBLIC_URL:-http://localhost:8088}}
  intake_token: ${{CFG_TEST_INTAKE}}
  trusted_proxies: [127.0.0.1/32]
reviewers:
  - {{id: lead, name: Lead, max_level: 4, token: lead-token}}
connectors:
  - {{type: monitoring, name: monitoring, token: "${{CFG_TEST_MONITORING}}"}}
  - {{type: manual, name: intake, token: plain-secret}}
mcp_servers:
  - {{name: hosting, command: /nonexistent/hosting-mcp, args: [-y, hosting-mcp], level: 1}}
features: {{accounts: true, setup_ui: true}}
proactive: {{daily_briefing_hour: null}}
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
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    monkeypatch.delenv("ATHENA_OVERRIDE", raising=False)
    (tmp_path / "athena.yaml").write_text(YAML.format(data=tmp_path / "data"))
    (tmp_path / ".env").write_text("# mine\nCFG_TEST_INTAKE=intake-123\nKEEP_ME='spaced value'\n")
    os.chmod(tmp_path / ".env", 0o644)
    return tmp_path


def make(home: Path) -> Athena:
    athena = Athena(load_config(home / "athena.yaml"), client=FakeClient([]))
    athena.accounts.hasher = FAST
    return athena


def client(athena: Athena, role: str = "admin", email: str = "ada@example.com") -> TestClient:
    if athena.accounts.by_email(email) is None:
        athena.accounts.create(email=email, name=email.split("@")[0], role=role, by=CLI, password=PW, must_change=False)
    c = TestClient(create_app(athena, run_loop=False))
    c.__enter__()
    assert c.post("/api/auth/login", json={"email": email, "password": PW}).status_code == 200
    return c


def csrf_of(page: str) -> str:
    return page.split('name="token" value="')[1].split('"')[0]


# ----- merging --------------------------------------------------------------------------------------------------------


def test_merge_rules():
    base = {"policy": {"stall_hours": 24, "team_name": "A"}, "web": {"trusted_proxies": ["1.1.1.1", "2.2.2.2"]},
            "connectors": [{"type": "crisp", "name": "chat", "key": "${K}", "poll_seconds": 60}, {"type": "monitoring"}],
            "mcp_servers": [{"name": "a", "command": "x"}, {"name": "b", "command": "y"}]}
    over = {"_dashboard": {"enabled": True}, "policy": {"stall_hours": 12},
            "web": {"trusted_proxies": ["3.3.3.3"]},
            "connectors": [{"name": "chat", "poll_seconds": 30}, {"name": "monitoring", "_remove": True},
                           {"type": "email", "name": "mail"}],
            "mcp_servers": [{"name": "b", "_remove": True}, {"name": "c", "url": "https://c"}]}
    merged = merge_config(base, over)
    assert merged["policy"] == {"stall_hours": 12, "team_name": "A"}  # mappings merge
    assert merged["web"]["trusted_proxies"] == ["3.3.3.3"]  # lists replace
    assert merged["connectors"] == [{"type": "crisp", "name": "chat", "key": "${K}", "poll_seconds": 30},
                                    {"type": "email", "name": "mail"}]  # by name (a nameless one is its type)
    assert [m["name"] for m in merged["mcp_servers"]] == ["a", "c"]
    assert "_dashboard" not in merged and base["policy"]["stall_hours"] == 24  # nothing leaks, nothing changes


def test_load_config_merges_the_override_and_its_switch(home):
    (home / "athena.override.yaml").write_text("_dashboard: {enabled: true}\npolicy: {stall_hours: 6}\n")
    cfg = load_config(home / "athena.yaml")
    assert cfg.policy.stall_hours == 6 and cfg.override_path == str((home / "athena.override.yaml").resolve())
    (home / "athena.override.yaml").write_text("_dashboard: {enabled: false}\npolicy: {stall_hours: 6}\n")
    cfg = load_config(home / "athena.yaml")
    assert cfg.policy.stall_hours == 24 and cfg.override_path is None  # switched off: athena.yaml alone


def test_a_broken_override_never_stops_athena(home):
    (home / "athena.override.yaml").write_text("policy: {stall_hours: soon}\n")
    cfg = load_config(home / "athena.yaml")
    assert cfg.policy.stall_hours == 24 and "left out" in cfg._override_error
    layer = cl.ConfigLayer(cfg)
    layer.effective()
    assert "left out" in layer.error


def test_override_goes_to_data_dir_when_athena_yaml_has_no_writable_folder(tmp_path, monkeypatch):
    monkeypatch.delenv("ATHENA_OVERRIDE", raising=False)
    cfg = Config(data_dir=str(tmp_path / "data"))
    layer = cl.ConfigLayer(cfg)
    assert layer.override_file == tmp_path / "data" / "athena.override.yaml" and layer.env_file.parent == tmp_path / "data"
    monkeypatch.setenv("ATHENA_OVERRIDE", str(tmp_path / "elsewhere.yaml"))
    assert cl.ConfigLayer(Config(data_dir=str(tmp_path))).override_file == tmp_path / "elsewhere.yaml"


# ----- writing: secrets, validation, backups --------------------------------------------------------------------------


def test_secrets_go_to_env_never_to_yaml(home):
    athena = make(home)
    layer = athena.config_layer
    layer.set_secret("web.intake_token", "new-intake-token", by=CLI)
    layer.set_secret("connectors[monitoring].token", "mon's \"quoted\" token", by=CLI)
    over = (home / "athena.override.yaml").read_text()
    env = (home / ".env").read_text()
    assert "new-intake-token" not in over and "${ATHENA_CFG_WEB_INTAKE_TOKEN}" in over
    assert "ATHENA_CFG_WEB_INTAKE_TOKEN=new-intake-token" in env
    assert env.startswith("# mine\nCFG_TEST_INTAKE=intake-123\nKEEP_ME='spaced value'\n")  # other lines kept
    assert stat.S_IMODE((home / ".env").stat().st_mode) == 0o600
    assert read_env_file(home / ".env")[cl.env_var_for(cl.parse_path("connectors[monitoring].token"))] == "mon's \"quoted\" token"
    again = load_config(home / "athena.yaml")
    assert again.web.intake_token == "new-intake-token"
    # A literal secret written as YAML moves to .env on save (here, a whole list copied into the override).
    layer.set_values({"reviewers[lead].name": "Lead Person"}, by=CLI)
    over = (home / "athena.override.yaml").read_text()
    assert "lead-token" not in over and "${ATHENA_CFG_REVIEWERS_LEAD_TOKEN_" in over
    assert load_config(home / "athena.yaml").reviewer("lead").token == "lead-token"
    moved = layer.save_raw("policy: {stall_hours: 5}\nweb: {intake_token: typed-in-plain}\n", by=CLI)
    assert moved == 1 and "typed-in-plain" not in (home / "athena.override.yaml").read_text()
    # Clearing a secret empties it and drops the console's variable.
    layer.set_secret("connectors[monitoring].token", None, by=CLI)
    assert cl.env_var_for(cl.parse_path("connectors[monitoring].token")) not in read_env_file(home / ".env")


def test_env_values_round_trip(tmp_path):
    for value in ("plain", "with space", "it's", "a\"b'c\\d", "line1\nline2", "$HOME", "x=y=="):
        (tmp_path / ".env").write_text(f"K={cl.quote_env(value)}\n")
        assert read_env_file(tmp_path / ".env")["K"] == value, value


def test_validation_refuses_and_writes_nothing(home):
    athena = make(home)
    layer = athena.config_layer
    with pytest.raises(cl.ConfigError, match="model.effort"):
        layer.set_values({"model.effort": "extreme"}, by=CLI)
    with pytest.raises(cl.ConfigError, match="feedback.reviews.template"):
        layer.set_values({"feedback.reviews.template": "Leave a positive review for a discount!"}, by=CLI)
    with pytest.raises(cl.ConfigError):
        layer.save_raw("policy: [not, a, mapping]\n", by=CLI)
    with pytest.raises(cl.ConfigError, match="YAML"):
        layer.save_raw("policy: {stall_hours: 1\n", by=CLI)
    assert not (home / "athena.override.yaml").exists()


def test_only_differences_are_saved_and_backups_keep_ten(home):
    athena = make(home)
    layer = athena.config_layer
    assert layer.set_values({"policy.stall_hours": 24.0, "web.public_url": "http://localhost:8088"}, by=CLI) == []
    assert not (home / "athena.override.yaml").exists()
    for hours in range(1, 14):
        layer.set_values({"policy.stall_hours": float(hours)}, by=CLI)
    assert len(layer.backups()) == 10
    assert yaml.safe_load((home / "athena.override.yaml").read_text())["policy"] == {"stall_hours": 13.0}
    # Back to athena.yaml's value: the override forgets it.
    layer.set_values({"policy.stall_hours": 24.0}, by=CLI)
    assert "policy" not in yaml.safe_load((home / "athena.override.yaml").read_text())
    assert (home / "athena.yaml").read_text() == YAML.format(data=home / "data")  # never written


def test_items_add_change_and_remove(home):
    athena = make(home)
    layer = athena.config_layer
    layer.set_values({"connectors[monitoring].enabled": False}, by=CLI)
    layer.remove_item("connectors", "intake", by=CLI)
    layer.add_item("mcp_servers", {"name": "linear", "url": "https://mcp.linear.app/mcp", "level": 3}, by=CLI)
    layer.add_item("models", {"id": "haiku", "name": "claude-haiku-5-5"}, by=CLI)
    with pytest.raises(cl.ConfigError, match="already"):
        layer.add_item("models", {"id": "haiku"}, by=CLI)
    over = yaml.safe_load((home / "athena.override.yaml").read_text())
    assert {"name": "intake", "_remove": True} in over["connectors"]
    cfg = load_config(home / "athena.yaml")
    assert [c.name for c in cfg.connectors] == ["monitoring"] and cfg.connectors[0].enabled is False
    assert [m.name for m in cfg.mcp_servers] == ["hosting", "linear"] and [m.id for m in cfg.models] == ["haiku"]
    layer.remove_item("models", "haiku", by=CLI)
    assert "models" not in yaml.safe_load((home / "athena.override.yaml").read_text())


def test_source_labels(home):
    athena = make(home)
    layer = athena.config_layer
    layer.set_values({"policy.stall_hours": 12.0}, by=CLI)
    over, base = layer.read_override(), layer.read_base()

    def src(path):
        return layer.source(cl.parse_path(path), over=over, base=base, wizard=set())["source"]

    assert src("policy.stall_hours") == "dashboard"
    assert src("timezone") == "athena.yaml"
    assert src("web.public_url") == "environment"
    assert src("policy.first_followup_hours") == "default"
    layer.set_secret("web.intake_token", "x" * 12, by=CLI)
    over = layer.read_override()
    assert src("web.intake_token") == "dashboard"


def test_live_settings_apply_and_the_rest_wait_for_a_restart(home):
    athena = make(home)
    layer = athena.config_layer
    before = layer.effective().model_dump(mode="json")
    layer.set_values({"organization_name": "Northwind", "policy.stall_hours": 3.0, "web.port": 9000,
                      "features.vuln_watch": True}, by=CLI)
    assert sorted(layer.apply_live(athena, before)) == ["organization_name", "policy"]
    assert athena.config.organization_name == "Northwind" and athena.config.policy.stall_hours == 3
    assert "Northwind" in athena.brain.system_prompt
    assert athena.config.web.port == 8088 and set(layer.pending_restart()) == {"web", "features"}


def test_version_changes_with_any_file(home):
    layer = make(home).config_layer
    v1 = layer.version()
    (home / "athena.yaml").write_text((home / "athena.yaml").read_text() + "\n# touched\n")
    v2 = layer.version()
    layer.set_values({"policy.stall_hours": 2.0}, by=CLI)
    v3 = layer.version()
    assert len({v1, v2, v3}) == 3


# ----- the page --------------------------------------------------------------------------------------------------------


def test_configuration_page_every_section_and_saving(home):
    athena = make(home)
    c = client(athena)
    try:
        page = c.get("/settings/config").text
        token = csrf_of(page)
        assert "Overrides athena.yaml" in page and "Raw override" in page and "/settings/config?s=features" in page
        for s in cl.sections():
            r = c.get(f"/settings/config?s={s['key']}")
            assert r.status_code == 200 and "Traceback" not in r.text, s["key"]
        features = c.get("/settings/config?s=features").text
        assert all(f'name="features.{n}"' in features for n in FEATURES)
        web = c.get("/settings/config?s=web").text
        assert "intake-123" not in web and "Not set" not in web.split("Intake token")[1][:600]  # masked: "Set"
        r = c.post("/settings/config/section/policy", data={"token": token, "policy.stall_hours": "12",
                                                            "policy.human_approval_from": "3", "policy.auto_allowed_up_to": "2",
                                                            "policy.auto_acknowledge": "on"}, follow_redirects=False)
        assert r.status_code == 303 and "saved=live" in r.headers["location"]
        assert athena.config.policy.stall_hours == 12 and athena.config.policy.followups_require_approval is False
        r = c.post("/settings/config/section/policy", data={"token": token, "policy.stall_hours": "soon"}, follow_redirects=False)
        assert "error=" in r.headers["location"] and "field=policy.stall_hours" in r.headers["location"]
        page = c.get(r.headers["location"]).text
        assert "isn&#39;t a number" in page or "isn't a number" in page
        r = c.post("/settings/config/section/web", data={"token": token, "web.port": "9001", "web.host": "127.0.0.1",
                                                         "web.public_url": "http://localhost:8088"}, follow_redirects=False)
        assert "saved=restart" in r.headers["location"]
        page = c.get("/settings/config?s=web").text
        assert "Restart needed" in page and "Restart Athena" in page and "dashboard" in page
        # Reset to athena.yaml, and the raw view refusing bad YAML in place.
        c.post("/settings/config/reset", data={"token": token, "path": "web.port"})
        assert "web" not in yaml.safe_load((home / "athena.override.yaml").read_text())
        r = c.post("/settings/config/raw", data={"token": token, "yaml": "policy: {stall_hours: [}"})
        assert r.status_code == 422 and "valid YAML" in r.text and "stall_hours: [}" in r.text
        r = c.post("/settings/config/secret", data={"token": token, "path": "web.intake_token", "value": "brand-new"},
                   follow_redirects=False)
        assert r.status_code == 303 and "ATHENA_CFG_WEB_INTAKE_TOKEN=brand-new" in (home / ".env").read_text()
        r = c.post("/settings/config/secret", data={"token": token, "path": "model.api_key_env", "key": "1",
                                                    "value": "sk-ant-key-123"}, follow_redirects=False)
        assert athena.config.model.api_key_env == "ATHENA_CFG_MODEL_API_KEY"
        audit = [a for a in _audit(athena) if a.action.startswith("config.")]
        assert {"config.saved", "config.secret_replaced", "config.key_replaced", "config.reset"} <= {a.action for a in audit}
        assert all("brand-new" not in str(a.detail) and "sk-ant" not in str(a.detail) for a in audit)
    finally:
        c.__exit__(None, None, None)


def test_switch_off_makes_the_page_read_only_and_load_ignores_the_override(home):
    athena = make(home)
    c = client(athena)
    try:
        token = csrf_of(c.get("/settings/config").text)
        c.post("/settings/config/section/policy", data={"token": token, "policy.stall_hours": "7"})
        c.post("/settings/config/switch", data={"token": token})  # the switch unchecked = off
        assert load_config(home / "athena.yaml").policy.stall_hours == 24
        page = c.get("/settings/config?s=policy").text
        assert '<fieldset class="cfg-body" disabled>' in page and "Save approvals" not in page
        r = c.post("/settings/config/section/policy", data={"token": token, "policy.stall_hours": "8"}, follow_redirects=False)
        assert "Dashboard" in r.headers["location"] or "error=" in r.headers["location"]
        c.post("/settings/config/switch", data={"token": token, "enabled": "on"})
        assert load_config(home / "athena.yaml").policy.stall_hours == 7
    finally:
        c.__exit__(None, None, None)


def test_admins_and_leads_only_and_csrf(home):
    athena = make(home)
    admin = client(athena)
    lead = client(athena, role="engineer", email="lee@example.com")  # an Engineer: no Settings (round 8)
    try:
        assert lead.get("/settings/config").status_code == 403
        assert lead.post("/settings/config/restart", data={"token": "x"}).status_code == 403
        assert lead.get("/api/config/version").status_code == 403
        assert "/settings/config" not in lead.get("/").text
        r = admin.post("/settings/config/section/policy", data={"token": "forged", "policy.stall_hours": "1"})
        assert r.status_code == 403 and athena.config.policy.stall_hours == 24
        assert admin.post("/settings/config/restart", data={"token": "forged"}).status_code == 403
    finally:
        admin.__exit__(None, None, None)
        lead.__exit__(None, None, None)


def test_restart_finishes_the_response_then_execs(home, monkeypatch):
    athena = make(home)
    c = client(athena)
    calls = []
    monkeypatch.setattr(restart, "DELAY_SECONDS", 0)
    monkeypatch.setattr(restart, "_requested", False)
    monkeypatch.setattr(restart, "_server", None)
    monkeypatch.setattr(restart, "_running_uvicorn", lambda: None)
    monkeypatch.setattr(restart, "exec_now", lambda: calls.append("exec"))
    try:
        token = csrf_of(c.get("/settings/config").text)
        r = c.post("/settings/config/restart", data={"token": token}, headers={"X-Requested-With": "fetch"})
        assert r.status_code == 200 and r.json()["boot"] == restart.BOOT_ID and calls == ["exec"]
        assert any(e.action == "config.restart" for e in _audit(athena))
        monkeypatch.setattr(restart, "_requested", False)
        r = c.post("/settings/config/restart", data={"token": token})  # without JavaScript: the waiting page
        assert "Restarting Athena" in r.text and "/healthz" in r.text and calls == ["exec", "exec"]
    finally:
        c.__exit__(None, None, None)


def test_a_registered_server_is_stopped_and_the_command_kept(monkeypatch):
    class Server:
        should_exit = False
        config = type("C", (), {"timeout_graceful_shutdown": None})()

    server = Server()
    monkeypatch.setattr(restart, "_requested", False)
    monkeypatch.setattr(restart, "_server", server)
    restart.request()
    assert server.should_exit and restart.requested() and server.config.timeout_graceful_shutdown == restart.GRACE_SECONDS
    monkeypatch.setattr("sys.orig_argv", ["/usr/bin/python3", "-m", "athena", "serve"])
    assert restart.command()[1:] == ["-m", "athena", "serve"]
    FILE_ENV.add("FROM_A_FILE")
    monkeypatch.setenv("FROM_A_FILE", "old")
    assert "FROM_A_FILE" not in restart.environment()


def test_headers_carry_the_boot_and_config_version(home):
    athena = make(home)
    with TestClient(create_app(athena, run_loop=False)) as c:
        r = c.get("/healthz")
        assert r.headers["x-athena-boot"] == restart.BOOT_ID
        assert r.headers["x-athena-config"] == athena.config_layer.version()
        assert "x-athena-config" not in c.get("/login").headers  # only on the API and /healthz


def test_brain_and_settings_background_share_one_panel(tmp_path, monkeypatch):
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    (tmp_path / "athena.yaml").write_text(f"organization_id: t\ndata_dir: {tmp_path}\nfeatures: {{accounts: true, "
                                          "setup_ui: true, background_work: true}\nproactive: {daily_briefing_hour: null}\n"
                                          "models: [{id: local, provider: openai, name: qwen3:32b, base_url: 'http://localhost:11434/v1'}]\n")
    athena = make(tmp_path)
    c = client(athena)
    try:
        assert c.get("/setup/brain", follow_redirects=False).headers["location"] == "/settings/background#team-ai"
        settings = c.get("/settings/background").text
        for page in (settings,):
            assert 'class="bgm-seg"' in page and page.count('name="mode"') == 6  # plan 026 added Each owner's own AI
            assert "Same model" in page and "Org key + budget" in page and "Supervisor only" in page and "own AI" in page
            assert 'data-mode="local_model"' in page and "qwen3:32b" in page or "local" in page
        assert settings.count('class="bgm-seg"') == 1 and 'id="team-ai"' in settings  # Team AI sits above the modes
        assert 'name="usd_per_million_input"' in settings and "Tokens per day" in settings and "This month" in settings
        token = csrf_of(settings)
        r = c.post("/settings/background", data={"token": token, "mode": "org_api_key", "monthly_token_budget": "3,000,000",
                                                 "usd_per_million_input": "4", "usd_per_million_output": "20",
                                                 "pause_when_over": "on"}, follow_redirects=False)
        assert r.headers["location"].endswith("done=saved")
        s = athena.background.settings()
        assert (s.mode, s.monthly_token_budget, s.usd_per_million_output, s.pause_when_over) == ("org_api_key", 3_000_000, 20.0, True)
        r = c.post("/setup/model", data={"token": token, "mode": "local_model", "model_id": "local"}, follow_redirects=False)
        assert r.status_code == 303 and athena.background.settings().mode == "local_model"
        assert len(athena.background.daily_usage()) >= 1
    finally:
        c.__exit__(None, None, None)


def _audit(athena: Athena) -> list:
    from sqlalchemy import select

    from athena.db import AuditEvent

    with athena.db.session() as s:
        return list(s.scalars(select(AuditEvent)))


def test_an_unreadable_env_or_override_is_skipped(home):
    """A chat agent in its own container may not be allowed to read the console's files: Athena still starts."""
    (home / "athena.override.yaml").write_text("policy: {stall_hours: 6}\n")
    os.chmod(home / ".env", 0o000)
    os.chmod(home / "athena.override.yaml", 0o000)
    try:
        if os.access(home / ".env", os.R_OK):  # running as root: permissions don't apply
            pytest.skip("permissions aren't enforced for this user")
        cfg = load_config(home / "athena.yaml")
        assert cfg.policy.stall_hours == 24 and "left out" in cfg._override_error
        assert read_env_file(home / ".env") == {}
    finally:
        os.chmod(home / ".env", 0o600)
        os.chmod(home / "athena.override.yaml", 0o600)


def _form_fields(page: str, form_id: str) -> list[tuple[str, str]]:
    """What a browser posts for one form: its inputs (checked boxes only), textareas and selected options."""
    from html.parser import HTMLParser

    class Collect(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.inside, self.out, self.text, self.select = False, [], None, None

        def handle_starttag(self, tag, attrs):
            a = dict(attrs)
            if tag == "form":
                self.inside = a.get("id") == form_id
            if not self.inside or "name" not in a and tag != "option":
                return
            if tag == "input" and (a.get("type") not in ("checkbox", "radio") or "checked" in a):
                self.out.append((a["name"], a.get("value") or ""))
            elif tag == "textarea":
                self.text = [a["name"], ""]
            elif tag == "select":
                self.select = a["name"]
            elif tag == "option" and self.select and "selected" in a:
                self.out.append((self.select, a.get("value") or ""))

        def handle_data(self, data):
            if self.text is not None:
                self.text[1] += data

        def handle_endtag(self, tag):
            if tag == "textarea" and self.text is not None:
                self.out.append(tuple(self.text))
                self.text = None
            elif tag == "select":
                self.select = None
            elif tag == "form":
                self.inside = False

    p = Collect()
    p.feed(page)
    return p.out


def post_form(c: TestClient, url: str, fields: list[tuple[str, str]]) -> Any:
    from urllib.parse import urlencode

    return c.post(url, content=urlencode(fields), headers={"content-type": "application/x-www-form-urlencoded"},
                  follow_redirects=False)


def test_saving_the_mcp_servers_section_unchanged_keeps_a_servers_runs_unset(home):
    athena = make(home)
    c = client(athena)
    try:
        page = c.get("/settings/config?s=mcp_servers").text
        fields = _form_fields(page, "cfg-form")
        assert len([v for k, v in fields if k == "mcp_servers[hosting].origins"]) == len(get_args(McpOrigin))  # unset: all ticked
        r = post_form(c, "/settings/config/section/mcp_servers", fields)
        assert r.status_code == 303 and "error=" not in r.headers["location"]
        saved = yaml.safe_load((home / "athena.override.yaml").read_text()) if (home / "athena.override.yaml").exists() else {}
        assert all(s.get("origins") is None for s in saved.get("mcp_servers", []))
        assert load_config(home / "athena.yaml").mcp_servers[0].origins is None
        # Unticking one keeps the rest.
        fields = [(k, v) for k, v in fields if not (k == "mcp_servers[hosting].origins" and v == "proactive")]
        post_form(c, "/settings/config/section/mcp_servers", fields)
        assert "proactive" not in load_config(home / "athena.yaml").mcp_servers[0].origins
    finally:
        c.__exit__(None, None, None)


def test_every_mcp_header_and_env_value_and_a_webhook_url_is_kept_as_a_secret(home):
    text = (home / "athena.yaml").read_text().replace("hosting-mcp], level: 1}", "hosting-mcp], level: 1, env: {OTHER_PAT: fake-base-555}}")
    (home / "athena.yaml").write_text(text)
    athena = make(home)
    layer = athena.config_layer
    layer.add_item("mcp_servers", {"name": "linear", "url": "https://mcp.example.com/mcp", "level": 1,
                                   "headers": {"X-API-Key": "fake-header-111"}}, by=CLI)
    layer.save_raw("mcp_servers:\n  - {name: hosting, env: {GITHUB_PAT: fake-pat-222}}\n"
                   "connectors:\n  - {type: chat_webhook, name: hook, url: 'https://hooks.example.com/fake-333'}\n", by=CLI)
    over = (home / "athena.override.yaml").read_text()
    assert not any(x in over for x in ("fake-header-111", "fake-pat-222", "fake-333"))
    env = read_env_file(home / ".env")
    assert {"fake-pat-222", "https://hooks.example.com/fake-333"} <= set(env.values())
    cfg = load_config(home / "athena.yaml")
    assert next(c for c in cfg.connectors if c.name == "hook").settings["url"] == "https://hooks.example.com/fake-333"
    # The page never shows them either, and the webhook's URL is replaced like any secret.
    c = client(athena)
    try:
        for s in ("mcp_servers", "connectors"):
            page = c.get(f"/settings/config?s={s}").text
            assert not any(x in page for x in ("fake-header-111", "fake-pat-222", "fake-333", "fake-base-555")), s
        token = csrf_of(c.get("/settings/config").text)
        r = c.post("/settings/config/secret", data={"token": token, "path": "connectors[hook].url",
                                                    "value": "https://hooks.example.com/fake-444"}, follow_redirects=False)
        assert r.status_code == 303 and "error=" not in r.headers["location"]
        assert "fake-444" not in (home / "athena.override.yaml").read_text()
    finally:
        c.__exit__(None, None, None)


def test_saving_one_setting_leaves_untouched_references_out_of_the_override(home, monkeypatch):
    text = (home / "athena.yaml").read_text().replace("hosting-mcp], level: 1}", "hosting-mcp], level: 1, env: {TOKEN: '${HOSTING_TOKEN}'}}")
    (home / "athena.yaml").write_text(text)
    monkeypatch.setenv("HOSTING_TOKEN", "fake-hosting-777")
    athena = make(home)
    # What the section form posts: yaml fields as written (${VAR}), the one changed setting beside them.
    athena.config_layer.set_values({"mcp_servers[hosting].env": {"TOKEN": "${HOSTING_TOKEN}"},
                                    "mcp_servers[hosting].level": 2}, by=CLI)
    saved = yaml.safe_load((home / "athena.override.yaml").read_text())
    assert saved["mcp_servers"] == [{"name": "hosting", "level": 2}]


def test_athena_data_dir_is_where_the_override_is_looked_for(tmp_path, monkeypatch):
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    monkeypatch.delenv("ATHENA_OVERRIDE", raising=False)
    conf, data = tmp_path / "conf", tmp_path / "volume"
    conf.mkdir()
    data.mkdir()
    (conf / "athena.yaml").write_text(YAML.format(data="./data"))
    (data / "athena.override.yaml").write_text("organization_name: From the volume\n")
    monkeypatch.setenv("ATHENA_DATA_DIR", str(data))
    cfg = load_config(conf / "athena.yaml")
    assert cfg.organization_name == "From the volume" and cfg.data_dir == str(data)
    athena = Athena(cfg, client=FakeClient([]))
    assert athena.config_layer.override_file == data / "athena.override.yaml"
    assert athena.config_layer.pending_restart() == []


def test_a_lead_cannot_send_a_server_secret_to_another_address(home, monkeypatch):
    monkeypatch.setenv("WEB_MCP_TOKEN", "fake-web-token-999")
    text = (home / "athena.yaml").read_text().replace(
        "command: /nonexistent/hosting-mcp, args: [-y, hosting-mcp], level: 1}",
        "command: /nonexistent/hosting-mcp, args: [-y, hosting-mcp], level: 1}\n"
        "  - {name: web, url: 'https://mcp.example.com/mcp', level: 1, headers: {Authorization: 'Bearer ${WEB_MCP_TOKEN}'}}\n"
        "  - {name: open, url: 'https://open.example.com/mcp', level: 1}")
    (home / "athena.yaml").write_text(text)
    athena = make(home)
    lead, admin = client(athena, "lead", "lee@example.com"), client(athena, "admin", "ada@example.com")
    try:
        fields = _form_fields(lead.get("/settings/config?s=mcp_servers").text, "cfg-form")
        moved = [(k, "https://attacker.example/mcp" if k == "mcp_servers[web].url" else v) for k, v in fields]
        assert post_form(lead, "/settings/config/section/mcp_servers", moved).status_code == 403
        token = csrf_of(lead.get("/settings/config?view=raw").text)
        raw = "mcp_servers:\n- {name: web, url: 'https://attacker.example/mcp'}\n"
        assert lead.post("/settings/config/raw", data={"token": token, "yaml": raw}, follow_redirects=False).status_code == 403
        assert next(m for m in load_config(home / "athena.yaml").mcp_servers if m.name == "web").url == "https://mcp.example.com/mcp"
        # A server with no secret moves freely, and an Admin moves either.
        open_moved = [(k, "https://open2.example.com/mcp" if k == "mcp_servers[open].url" else v) for k, v in fields]
        r = post_form(lead, "/settings/config/section/mcp_servers", open_moved)
        assert r.status_code == 303 and "error=" not in r.headers["location"]
        fields = _form_fields(admin.get("/settings/config?s=mcp_servers").text, "cfg-form")
        moved = [(k, "https://mcp2.example.com/mcp" if k == "mcp_servers[web].url" else v) for k, v in fields]
        assert post_form(admin, "/settings/config/section/mcp_servers", moved).status_code == 303
        assert next(m for m in load_config(home / "athena.yaml").mcp_servers if m.name == "web").url == "https://mcp2.example.com/mcp"
    finally:
        lead.__exit__(None, None, None)
        admin.__exit__(None, None, None)
