"""The FlyWP plugin's MCP server (plugins/flywp/server/flywp_mcp.py), against a fake FlyWP API."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import pytest

from athena.config import McpServerConfig
from athena.connectors.mcp import McpHub
from athena.tooling import ToolContext

SERVER_PATH = Path(__file__).resolve().parents[1] / "plugins" / "flywp" / "server" / "flywp_mcp.py"
_spec = importlib.util.spec_from_file_location("flywp_mcp", SERVER_PATH)
flywp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(flywp)

SERVER = {"id": 7, "name": "prod-1", "status": "ready", "ip_address": "203.0.113.7", "region": "nyc3", "username": "fly"}
SITE = {"id": 12, "domain": "shop.example.com", "status": "active", "type": "wp", "stack": "nginx", "server_id": 7}
OTHER_SITE = {"id": 13, "domain": "blog.example.org", "status": "active", "type": "wp", "stack": "openlitespeed", "server_id": 8}


class FakeFlyWP:
    """Records every request and answers from a route table."""

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], tuple[int, Any]] = {}
        self.calls: list[dict[str, Any]] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def _serve(self) -> None:
                parsed = urlsplit(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                fake.calls.append(
                    {
                        "method": self.command,
                        "path": parsed.path,
                        "query": dict(parse_qsl(parsed.query)),
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": body,
                    }
                )
                status, payload = fake.routes.get((self.command, parsed.path), (404, {"message": "No query results."}))
                raw = json.dumps(payload).encode() if payload is not None else b""
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("X-RateLimit-Limit", "60")
                self.send_header("X-RateLimit-Remaining", "59")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _serve

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def route(self, method: str, path: str, status: int = 200, payload: Any = None) -> None:
        self.routes[(method, path)] = (status, payload)

    def writes(self) -> list[tuple[str, str]]:
        return [(c["method"], c["path"]) for c in self.calls if c["method"] != "GET"]


@pytest.fixture
def fake():
    api = FakeFlyWP()
    api.route("GET", "/v1/servers/7", payload={"data": SERVER})
    api.route("GET", "/v1/sites/12", payload={"data": SITE})
    api.route("GET", "/v1/sites/13", payload={"data": OTHER_SITE})
    yield api
    api.httpd.shutdown()
    api.httpd.server_close()


def env_for(fake: FakeFlyWP, **extra: str) -> dict[str, str]:
    return {"FLYWP_API_TOKEN": "tok-123", "FLYWP_TEAM_ID": "42", "FLYWP_API_URL": fake.url, **extra}


@pytest.fixture
def server(fake):
    return flywp.McpServer(flywp.Config(env_for(fake)))


def call(server, name: str, **args: Any) -> tuple[bool, str]:
    reply = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
    result = reply["result"]
    return result["isError"], result["content"][0]["text"]


def test_initialize_and_list_tools(server):
    init = server.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
    assert init["result"]["protocolVersion"] == "2025-06-18"
    assert init["result"]["capabilities"] == {"tools": {"listChanged": False}}

    tools = {t["name"]: t for t in server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]}
    assert {"flywp_list_servers", "flywp_create_site", "flywp_delete_server", "flywp_restore_backup"} <= set(tools)
    assert tools["flywp_list_sites"]["annotations"]["readOnlyHint"] is True
    assert tools["flywp_delete_site"]["annotations"]["destructiveHint"] is True
    assert tools["flywp_delete_site"]["inputSchema"]["required"] == ["site_id", "confirm_domain"]
    assert all(t["name"].startswith("flywp_") and len(t["name"]) <= 64 for t in tools.values())


def test_unknown_methods_and_notifications(server):
    assert server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert server.handle({"jsonrpc": "2.0", "id": 3, "method": "resources/list"})["error"]["code"] == -32601
    bad = server.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "nope"}})
    assert bad["error"]["code"] == -32602


def test_requests_carry_the_token_and_team(server, fake):
    fake.route("GET", "/v1/servers", payload={"data": [{**SERVER, "team_id": 42, "docker_version": "27"}], "meta": {"next_cursor": "abc"}})
    is_error, text = call(server, "flywp_list_servers", per_page=5)
    assert not is_error
    out = json.loads(text)
    assert out["next_cursor"] == "abc"
    assert out["servers"][0]["name"] == "prod-1" and "docker_version" not in out["servers"][0]  # compact summary
    request = fake.calls[-1]
    assert request["headers"]["authorization"] == "Bearer tok-123"
    assert request["headers"]["x-team-id"] == "42"
    assert request["query"]["per_page"] == "5"


def test_site_search_reads_every_page(server, fake):
    fake.route("GET", "/v1/sites", payload={"data": [SITE, OTHER_SITE], "meta": {"next_cursor": None}})
    is_error, text = call(server, "flywp_list_sites", search="SHOP.example")
    assert not is_error
    assert [s["id"] for s in json.loads(text)["sites"]] == [12]
    is_error, text = call(server, "flywp_list_sites", server_id=8)
    assert [s["domain"] for s in json.loads(text)["sites"]] == ["blog.example.org"]


def test_delete_site_needs_the_confirmed_domain(server, fake):
    fake.route("DELETE", "/v1/sites/12", 202, {"data": {**SITE, "status": "deleting"}})

    is_error, text = call(server, "flywp_delete_site", site_id=12, confirm_domain="blog.example.org")
    assert is_error and "Refused" in text and "shop.example.com" not in text
    assert fake.writes() == []

    is_error, text = call(server, "flywp_delete_site", site_id=12, confirm_domain="Shop.Example.com ")
    assert not is_error
    assert fake.writes() == [("DELETE", "/v1/sites/12")]
    assert json.loads(text)["deleted_site"]["domain"] == "shop.example.com"


def test_delete_server_and_scale_need_the_confirmed_name(server, fake):
    fake.route("DELETE", "/v1/servers/7", 200, {"message": "Deleted."})
    assert call(server, "flywp_delete_server", server_id=7, confirm_name="prod-2")[0]
    assert call(server, "flywp_scale_server", server_id=7, mode="cpu_ram", to_size="s-2vcpu-4gb", confirm_name="prod")[0]
    assert fake.writes() == []
    assert not call(server, "flywp_delete_server", server_id=7, confirm_name="prod-1")[0]
    assert fake.writes() == [("DELETE", "/v1/servers/7")]


def test_restore_backup_needs_the_confirmed_domain(server, fake):
    fake.route("POST", "/v1/sites/12/backups/3/restore", 202, {"message": "Queued."})
    assert call(server, "flywp_restore_backup", site_id=12, backup_id=3, confirm_domain="nope.example.com")[0]
    assert not call(server, "flywp_restore_backup", site_id=12, backup_id=3, confirm_domain="shop.example.com")[0]
    assert fake.writes() == [("POST", "/v1/sites/12/backups/3/restore")]


def test_raw_requests_cannot_skip_the_guards(server, fake):
    for method, path in [("DELETE", "/v1/sites/12"), ("DELETE", "/v1/servers/7"), ("POST", "/v1/sites/12/backups/3/restore")]:
        is_error, text = call(server, "flywp_api_request", method=method, path=path)
        assert is_error and "Use flywp_" in text
    assert call(server, "flywp_api_request", method="GET", path="/v1/sites/12/../../admin")[0]
    assert call(server, "flywp_api_request", method="GET", path="/v1/white-label/plans")[0]
    assert fake.writes() == []

    fake.route("GET", "/v1/sites/12/static-site", payload={"data": {"status": "active"}})
    is_error, text = call(server, "flywp_api_request", method="GET", path="/v1/sites/12/static-site")
    assert not is_error and json.loads(text)["status"] == 200


def test_read_only_mode_hides_and_refuses_writes(fake):
    server = flywp.McpServer(flywp.Config(env_for(fake, FLYWP_READ_ONLY="true")))
    names = {t["name"] for t in server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]}
    assert "flywp_list_sites" in names and "flywp_delete_site" not in names and "flywp_create_server" not in names
    is_error, text = call(server, "flywp_sleep_site", site_id=12)
    assert is_error and "read-only" in text
    assert fake.writes() == []


def test_plugin_settings_win_over_the_shell(fake):
    config = flywp.Config(
        {
            "FLYWP_PLUGIN_TOKEN": "${user_config.api_token}",  # unexpanded placeholder: ignored
            "FLYWP_API_TOKEN": "shell-token",
            "FLYWP_PLUGIN_TEAM_ID": "9",
            "FLYWP_TEAM_ID": "42",
            "FLYWP_PLUGIN_READ_ONLY": "false",
            "FLYWP_READ_ONLY": "1",
        }
    )
    assert (config.token, config.team_id, config.read_only) == ("shell-token", "9", True)


def test_missing_configuration_explains_the_setup(fake):
    server = flywp.McpServer(flywp.Config({"FLYWP_API_URL": fake.url}))
    is_error, text = call(server, "flywp_list_sites")
    assert is_error and "API Tokens" in text
    assert fake.calls == []


def test_api_errors_are_explained(server, fake):
    fake.route("POST", "/v1/sites/12/domains", 422, {"message": "The fqdn is invalid.", "errors": {"fqdn": ["Bad domain."]}})
    is_error, text = call(server, "flywp_add_domain", site_id=12, fqdn="bad..example", type="alias")
    assert is_error
    assert "422" in text and "Bad domain." in text and "Hint:" in text


def test_create_wordpress_site_generates_a_password(server, fake):
    fake.route("POST", "/v1/sites", 202, {"data": {**SITE, "id": 20, "status": "installing"}})
    is_error, text = call(
        server, "flywp_create_site", server_id=7, type="wp", stack="nginx", php="8.3", site_title="Shop", admin_email="a@example.com", admin_username="admin"
    )
    assert not is_error
    sent = fake.calls[-1]["body"]
    assert sent["testdomain"] is True and len(sent["admin_password"]) >= 20
    assert json.loads(text)["generated_admin_password"] == sent["admin_password"]
    assert call(server, "flywp_create_site", server_id=7, type="wp", stack="nginx")[0]  # php is required


def test_wp_config_changes_merge_with_the_current_values(server, fake):
    current = {
        "wp_debug": False,
        "wp_debug_log": False,
        "wp_debug_display": False,
        "script_debug": False,
        "concatenate_scripts": True,
        "savequeries": False,
        "wp_auto_update_core": "minor",
    }
    fake.route("GET", "/v1/sites/12/wp-config", payload={"data": current})
    fake.route("PUT", "/v1/sites/12/wp-config", 202, {"data": {**current, "wp_debug": True, "wp_debug_log": True}})
    assert not call(server, "flywp_update_wp_config", site_id=12, wp_debug=True, wp_debug_log=True)[0]
    assert fake.calls[-1]["body"] == {**current, "wp_debug": True, "wp_debug_log": True}


def test_web_config_follows_the_site_stack(server, fake):
    fake.route("GET", "/v1/sites/12/nginx-config", payload={"data": {"config": "server {}"}})
    fake.route("GET", "/v1/sites/13/ols-config", payload={"data": {"file": "htaccess", "content": "# BEGIN", "exists": True}})
    assert json.loads(call(server, "flywp_get_web_config", site_id=12)[1])["config"] == "server {}"
    assert json.loads(call(server, "flywp_get_web_config", site_id=13, file="htaccess")[1])["stack"] == "openlitespeed"
    assert fake.calls[-1]["query"] == {"file": "htaccess"}


def test_stdio_transport(fake):
    lines = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25", "capabilities": {}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    proc = subprocess.run(
        [sys.executable, str(SERVER_PATH)],
        input="\n".join(json.dumps(m) for m in lines) + "\nnot json\n",
        capture_output=True,
        text=True,
        timeout=20,
        env={**os.environ, **env_for(fake)},
    )
    replies = [json.loads(line) for line in proc.stdout.splitlines()]
    assert [r.get("id") for r in replies] == [1, 2, None]
    assert replies[0]["result"]["serverInfo"]["name"] == "flywp"
    assert len(replies[1]["result"]["tools"]) > 40
    assert replies[2]["error"]["code"] == -32700
    assert "tok-123" not in proc.stderr


async def test_athena_can_use_the_flywp_server(fake):
    fake.route("GET", "/v1/sites", payload={"data": [SITE, OTHER_SITE], "meta": {"next_cursor": None}})
    hub = McpHub()
    cfg = McpServerConfig(name="flywp", command=sys.executable, args=[str(SERVER_PATH)], env=env_for(fake, FLYWP_READ_ONLY="1"), level=1)
    tools = await hub.start([cfg])
    try:
        names = {t.name for t in tools}
        assert "mcp__flywp__flywp_list_sites" in names and "mcp__flywp__flywp_delete_site" not in names
        tool = next(t for t in tools if t.name == "mcp__flywp__flywp_list_sites")
        out = await tool.handler({"search": "blog"}, ToolContext())
        assert "blog.example.org" in out and "shop.example.com" not in out
    finally:
        await hub.stop()
