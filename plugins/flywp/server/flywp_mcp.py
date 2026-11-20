#!/usr/bin/env python3
"""FlyWP MCP server: manage FlyWP servers and sites from Claude.

A stdio MCP server over the FlyWP public API (https://api-doc.flywp.com).
It uses the Python standard library only, so any python3 >= 3.9 runs it.

Configuration (environment):
  FLYWP_API_TOKEN   A personal access token: FlyWP dashboard, Team settings, API Tokens.
  FLYWP_TEAM_ID     The numeric id of the team the token was minted for (sent as X-Team-Id).
  FLYWP_READ_ONLY   "true" exposes only the tools that change nothing.
  FLYWP_API_URL     Defaults to https://api.flywp.com.
  FLYWP_TIMEOUT     Seconds per request. Defaults to 60.

The Claude Code plugin passes its own settings as FLYWP_PLUGIN_TOKEN,
FLYWP_PLUGIN_TEAM_ID and FLYWP_PLUGIN_READ_ONLY. Those win when they are set,
so a token exported in the shell keeps working until the plugin is configured.
Read-only mode is on when either source asks for it.

Run `python3 flywp_mcp.py --check` to test the configuration from a terminal.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

NAME = "flywp"
VERSION = "0.1.0"
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_API_URL = "https://api.flywp.com"
MAX_SCAN_PAGES = 20  # a filtered listing reads at most 2,000 records
MAX_TEXT = 200_000  # characters of tool output before it is cut

SETUP_HELP = (
    "Create a token in the FlyWP dashboard under Team settings > API Tokens. "
    "In Claude Code run `/plugin configure flywp@athena` and enter the token and team id, "
    "or export FLYWP_API_TOKEN and FLYWP_TEAM_ID before starting Claude."
)

INSTRUCTIONS = """\
Tools for one FlyWP team: its servers, its sites and what hangs off a site
(backups, domains, SSL certificates, git deploys, .env, web server and
wp-config settings), plus server monitoring, scaling and SSH keys.

- Find ids first: flywp_list_servers and flywp_list_sites (use `search`).
- Anything that reaches a server answers at once (HTTP 202) and runs in the
  background. Poll the matching get/list tool to see it finish.
- The API allows 60 requests a minute. Poll every 15-30 seconds, not faster.
- Creating a server bills the team. Deleting a server or site, restoring a
  backup and scaling a server need the user's explicit confirmation, and the
  tools refuse unless the exact name or domain is passed back.
- Not in the API: PHP version changes, cache purges, server reboots, service
  restarts, WP-CLI and site logs. Those live in the dashboard or the `fly` CLI
  on the server.
"""


# --------------------------------------------------------------------------- config


def _setting(env: Any, *names: str) -> str:
    """The first usable value among `names`. Unexpanded `${...}` placeholders count as unset."""
    for name in names:
        value = (env.get(name) or "").strip()
        if value and not value.startswith("${"):
            return value
    return ""


def _truthy(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


class Config:
    def __init__(self, env: Any = None) -> None:
        env = os.environ if env is None else env
        self.token = _setting(env, "FLYWP_PLUGIN_TOKEN", "FLYWP_API_TOKEN")
        self.team_id = _setting(env, "FLYWP_PLUGIN_TEAM_ID", "FLYWP_TEAM_ID")
        self.read_only = _truthy(_setting(env, "FLYWP_PLUGIN_READ_ONLY")) or _truthy(_setting(env, "FLYWP_READ_ONLY"))
        self.api_url = (_setting(env, "FLYWP_API_URL") or DEFAULT_API_URL).rstrip("/")
        try:
            self.timeout = float(_setting(env, "FLYWP_TIMEOUT") or 60)
        except ValueError:
            self.timeout = 60.0

    def problem(self) -> str | None:
        if not self.token:
            return "No FlyWP API token is configured. " + SETUP_HELP
        if not self.team_id.isdigit():
            return "No FlyWP team id is configured (it must be the team's numeric id). " + SETUP_HELP
        return None


# --------------------------------------------------------------------------- HTTP


class FlyWPError(Exception):
    """A failed API call, rendered for the model with a hint on what to do next."""

    HINTS = {
        400: "An unknown filter, sort, include or field was requested.",
        401: "The token is missing, expired or revoked. " + SETUP_HELP,
        402: "The plan has no room for this, or the team could not be billed.",
        403: "The token lacks the permission this needs (sites need site:update for anything under a site), "
        "or the resource refuses it right now (see `code`).",
        404: "No such resource in this team. Check the id, and that FLYWP_TEAM_ID is the token's team.",
        409: "The resource is busy or already in that state. Read it, then retry once the running job ends.",
        422: "The request did not validate. Fix the fields named in `errors`.",
        429: "Rate limited (60 requests a minute). Wait before calling again.",
        503: "The FlyWP public API is switched off right now.",
    }

    def __init__(self, status: int, message: str, details: Any = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.details = details

    def render(self) -> str:
        lines = [f"FlyWP API error {self.status}: {self.message}" if self.status else self.message]
        if isinstance(self.details, dict):
            for key in ("code", "errors"):
                if self.details.get(key):
                    lines.append(f"{key}: {json.dumps(self.details[key], ensure_ascii=False)}")
        hint = self.HINTS.get(self.status)
        if hint:
            lines.append(f"Hint: {hint}")
        return "\n".join(lines)


def _decode(raw: bytes) -> Any:
    if not raw:
        return None
    text = raw.decode("utf-8", errors="replace")
    try:
        return json.loads(text)
    except ValueError:
        return {"message": text[:500]}


def _retry_after(headers: Any) -> float:
    try:
        return min(max(float(headers.get("Retry-After") or 5), 1.0), 30.0)
    except (TypeError, ValueError):
        return 5.0


class FlyWP:
    """A thin client for the FlyWP public API."""

    def __init__(self, config: Config, opener: Callable[..., Any] | None = None, sleep: Callable[[float], None] = time.sleep):
        self.config = config
        self._open = opener or urllib.request.urlopen
        self._sleep = sleep
        self.rate_limit: dict[str, str] = {}

    def request(self, method: str, path: str, *, query: dict | None = None, body: Any = None, auth: bool = True) -> tuple[int, Any]:
        if auth:
            problem = self.config.problem()
            if problem:
                raise FlyWPError(0, problem)
        url = self.config.api_url + path
        params = {k: v for k, v in (query or {}).items() if v is not None and v != ""}
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = None if body is None else json.dumps(body).encode("utf-8")
        headers = {"Accept": "application/json", "User-Agent": f"flywp-mcp/{VERSION}"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if auth:
            headers["Authorization"] = f"Bearer {self.config.token}"
            headers["X-Team-Id"] = self.config.team_id

        for attempt in range(3):
            req = urllib.request.Request(url, data=data, method=method, headers=headers)
            try:
                with self._open(req, timeout=self.config.timeout) as resp:
                    self._note_limits(resp.headers)
                    return resp.status, _decode(resp.read())
            except urllib.error.HTTPError as err:
                self._note_limits(err.headers)
                payload = _decode(err.read())
                if err.code == 429 and attempt < 2:
                    self._sleep(_retry_after(err.headers))
                    continue
                message = payload.get("message") if isinstance(payload, dict) else None
                raise FlyWPError(err.code, message or err.reason or "Request failed", payload) from None
            except (urllib.error.URLError, OSError) as err:
                if method == "GET" and attempt == 0:
                    continue
                reason = getattr(err, "reason", err)
                note = "" if method == "GET" else " The request may still have been applied: read the resource before retrying."
                raise FlyWPError(0, f"Could not reach {self.config.api_url}: {reason}.{note}") from None
        raise FlyWPError(429, "Still rate limited after retrying.")

    def _note_limits(self, headers: Any) -> None:
        if not headers:
            return
        for name in ("X-RateLimit-Limit", "X-RateLimit-Remaining"):
            if headers.get(name) is not None:
                self.rate_limit[name] = headers.get(name)


# --------------------------------------------------------------------------- tool registry


class ToolError(Exception):
    """Bad arguments, or a refusal by a guard. Shown to the model as a tool error."""


class Tool:
    def __init__(self, name: str, title: str, description: str, schema: dict, handler: Callable, read_only: bool, destructive: bool, idempotent: bool):
        self.name = name
        self.title = title
        self.description = description
        self.schema = schema
        self.handler = handler
        self.read_only = read_only
        self.destructive = destructive
        self.idempotent = idempotent

    def definition(self) -> dict:
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": self.schema,
            "annotations": {
                "title": self.title,
                "readOnlyHint": self.read_only,
                "destructiveHint": self.destructive,
                "idempotentHint": self.read_only or self.idempotent,
                "openWorldHint": True,
            },
        }


TOOLS: dict[str, Tool] = {}


def tool(name: str, title: str, description: str, props: dict | None = None, required: tuple = (), *, read_only: bool = False, destructive: bool = False, idempotent: bool = False):
    schema: dict[str, Any] = {"type": "object", "properties": props or {}, "additionalProperties": False}
    if required:
        schema["required"] = list(required)

    def register(fn: Callable) -> Callable:
        TOOLS[name] = Tool(name, title, description, schema, fn, read_only, destructive, idempotent)
        return fn

    return register


# Schema helpers.
def _i(desc: str) -> dict:
    return {"type": "integer", "description": desc}


def _s(desc: str, enum: list | None = None) -> dict:
    out: dict[str, Any] = {"type": "string", "description": desc}
    if enum:
        out["enum"] = enum
    return out


def _b(desc: str) -> dict:
    return {"type": "boolean", "description": desc}


def _nullable_int(desc: str) -> dict:
    return {"type": ["integer", "null"], "description": desc}


SERVER_ID = _i("The FlyWP server id (see flywp_list_servers).")
SITE_ID = _i("The FlyWP site id (see flywp_list_sites).")
PER_PAGE = _i("Page size, 1-100. Default 25.")
CURSOR = _s("The `next_cursor` from the previous page.")
SORT = _s("Comma-separated fields, `-` prefix for descending. Default `-id` (newest first).")
CONFIRM_DOMAIN = _s("The site's primary domain, exactly as the user confirmed it. The tool refuses when it does not match.")
CONFIRM_NAME = _s("The server's name, exactly as the user confirmed it. The tool refuses when it does not match.")


# Argument helpers.
def _id(args: dict, key: str, required: bool = True) -> int | None:
    value = args.get(key)
    if value is None or value == "":
        if required:
            raise ToolError(f"`{key}` is required.")
        return None
    if isinstance(value, bool):
        raise ToolError(f"`{key}` must be a positive integer id.")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ToolError(f"`{key}` must be a positive integer id.") from None
    if number <= 0:
        raise ToolError(f"`{key}` must be a positive integer id.")
    return number


def _need(args: dict, *keys: str) -> None:
    missing = [k for k in keys if args.get(k) in (None, "")]
    if missing:
        raise ToolError("Missing required argument(s): " + ", ".join(f"`{k}`" for k in missing) + ".")


def _body(args: dict, keys: tuple) -> dict:
    """Only the fields the caller sent. An explicit null is kept: on FlyWP it clears a field."""
    return {k: args[k] for k in keys if k in args}


def _per_page(args: dict) -> int:
    try:
        return min(max(int(args.get("per_page") or 25), 1), 100)
    except (TypeError, ValueError):
        return 25


def _data(payload: Any) -> Any:
    if isinstance(payload, dict) and "data" in payload:
        return payload["data"]
    return payload


def _pick(record: Any, fields: tuple) -> Any:
    if not isinstance(record, dict):
        return record
    return {k: record[k] for k in fields if k in record}


def _accepted(payload: Any, next_step: str) -> dict:
    out = dict(payload) if isinstance(payload, dict) else {"data": payload}
    out["next_step"] = next_step
    return out


def _same(given: Any, expected: Any) -> bool:
    return given is not None and expected is not None and str(given).strip().casefold() == str(expected).strip().casefold()


def _page(api: FlyWP, path: str, args: dict, query: dict | None = None) -> tuple[list, str | None]:
    q = {"per_page": _per_page(args), "cursor": args.get("cursor"), "sort": args.get("sort")}
    q.update(query or {})
    _, payload = api.request("GET", path, query=q)
    payload = payload if isinstance(payload, dict) else {}
    return payload.get("data") or [], (payload.get("meta") or {}).get("next_cursor")


def _scan(api: FlyWP, path: str, query: dict, keep: Callable[[dict], bool], limit: int = 200) -> tuple[list, bool]:
    """Walk a listing 100 records at a time and keep the ones that match."""
    found: list = []
    cursor = None
    for _ in range(MAX_SCAN_PAGES):
        _, payload = api.request("GET", path, query={**query, "per_page": 100, "cursor": cursor})
        payload = payload if isinstance(payload, dict) else {}
        found.extend(r for r in payload.get("data") or [] if isinstance(r, dict) and keep(r))
        cursor = (payload.get("meta") or {}).get("next_cursor")
        if not cursor or len(found) >= limit:
            break
    return found[:limit], bool(cursor)


def _get_server(api: FlyWP, server_id: int) -> dict:
    return _data(api.request("GET", f"/v1/servers/{server_id}")[1]) or {}


def _get_site(api: FlyWP, site_id: int) -> dict:
    return _data(api.request("GET", f"/v1/sites/{site_id}")[1]) or {}


def _refuse(what: str, reader: str) -> ToolError:
    return ToolError(
        f"Refused: the confirmation does not match the {what}. Read it with {reader}, show the user exactly what will be "
        f"affected, and pass the {what} they confirm."
    )


SERVER_SUMMARY = ("id", "name", "status", "ip_address", "region", "size", "os", "cpu", "ram", "storage", "is_trial", "trial_stage")
SITE_SUMMARY = (
    "id",
    "domain",
    "status",
    "type",
    "stack",
    "php_version",
    "php_outdated",
    "wp_version",
    "ssl_enabled",
    "server_id",
    "awaiting_first_deploy",
)


# --------------------------------------------------------------------------- connection


@tool(
    "flywp_verify_connection",
    "Check the FlyWP connection",
    "Check that the FlyWP API is up and that the configured token may act on the configured team. "
    "Run this first when a call fails with 401/403/404 or the setup is new.",
    read_only=True,
)
def verify_connection(api: FlyWP, args: dict) -> dict:
    out: dict[str, Any] = {"api_url": api.config.api_url, "team_id": api.config.team_id or None, "read_only": api.config.read_only}
    try:
        api.request("GET", "/v1/ping", auth=False)
        out["api_reachable"] = True
    except FlyWPError as err:
        out["api_reachable"] = False
        out["api_error"] = err.render()
        return out
    problem = api.config.problem()
    if problem:
        raise FlyWPError(0, f"The FlyWP API is reachable, but the server is not set up. {problem}")
    _, payload = api.request("GET", "/v1/verify-api-key")
    out["token"] = "valid for this team"
    out["message"] = payload.get("message") if isinstance(payload, dict) else None
    out["rate_limit"] = api.rate_limit or None
    return out


# --------------------------------------------------------------------------- servers


@tool(
    "flywp_list_servers",
    "List servers",
    "List the team's servers (a compact summary per server unless `full`). `search` matches the name or IP and reads "
    "every page; otherwise page with `cursor`.",
    {
        "search": _s("Case-insensitive part of the server name or IP address."),
        "include_sites": _b("Embed each server's sites (id, domain, status). Needs the site:list permission."),
        "full": _b("Return whole records instead of the summary."),
        "per_page": PER_PAGE,
        "cursor": CURSOR,
        "sort": SORT,
    },
    read_only=True,
)
def list_servers(api: FlyWP, args: dict) -> dict:
    query = {"include": "sites" if args.get("include_sites") else None, "sort": args.get("sort")}

    def view(record: dict) -> dict:
        if args.get("full"):
            return record
        out = _pick(record, SERVER_SUMMARY)
        if "sites" in record:
            out["sites"] = [_pick(s, ("id", "domain", "status", "type")) for s in record.get("sites") or []]
        return out

    search = (args.get("search") or "").strip().casefold()
    if search:
        found, more = _scan(
            api,
            "/v1/servers",
            query,
            lambda r: search in str(r.get("name", "")).casefold() or search in str(r.get("ip_address", "")).casefold(),
        )
        return {"servers": [view(r) for r in found], "count": len(found), "more_unscanned": more}
    data, cursor = _page(api, "/v1/servers", args, query)
    return {"servers": [view(r) for r in data], "next_cursor": cursor}


@tool(
    "flywp_get_server",
    "Show a server",
    "Read one server: status, IP, SSH port and user, size, OS, region, trial state.",
    {"server_id": SERVER_ID, "include_sites": _b("Embed the server's sites.")},
    ("server_id",),
    read_only=True,
)
def get_server(api: FlyWP, args: dict) -> Any:
    sid = _id(args, "server_id")
    _, payload = api.request("GET", f"/v1/servers/{sid}", query={"include": "sites" if args.get("include_sites") else None})
    return _data(payload)


@tool(
    "flywp_create_server",
    "Create a server",
    "Provision a new server at a cloud provider, or register a machine you already own (`type: custom`). "
    "THIS BILLS THE TEAM: confirm provider, region, size and cost with the user first.\n"
    "- custom: needs `ip` and `port` (SSH); cannot be managed.\n"
    "- do, vultr, akamai, hetzner, aws: need `region` and `size` (the provider's slugs), and `credential` "
    "(a provider credential id stored in the dashboard) unless `is_managed` is true. aws also needs `disk`.\n"
    "Answers 202 at once; provisioning takes several minutes. A create lost on the wire is not replayable: "
    "list servers before retrying.",
    {
        "name": _s("Server name: letters, digits, dashes and underscores."),
        "type": _s("Cloud provider, or `custom` for your own machine.", ["do", "vultr", "custom", "aws", "akamai", "hetzner"]),
        "os": _s("Operating system.", ["ubuntu-22", "ubuntu-24", "ubuntu-26"]),
        "is_managed": _b("Provisioned, hosted and billed by FlyWP instead of your own cloud account. Not for `custom`."),
        "credential": _i("Id of one of this team's stored provider credentials. Required unless is_managed."),
        "region": _s("Provider region slug. Required except for custom."),
        "size": _s("Provider plan/size slug. Required except for custom."),
        "disk": _i("EBS volume size in GB. AWS only."),
        "ip": _s("Public IP of your machine. Required for custom."),
        "private_ip": _s("The machine's private-network address, if any."),
        "port": _i("SSH port. Required for custom."),
    },
    ("name", "type", "os"),
)
def create_server(api: FlyWP, args: dict) -> dict:
    _need(args, "name", "type", "os")
    if args["type"] == "custom":
        _need(args, "ip", "port")
    else:
        _need(args, "region", "size")
    body = _body(args, ("name", "type", "os", "is_managed", "credential", "region", "size", "disk", "ip", "private_ip", "port"))
    _, payload = api.request("POST", "/v1/servers", body=body)
    return _accepted(payload, "Provisioning runs in the background. Poll flywp_get_server every 30-60 s until `status` settles.")


@tool(
    "flywp_update_server",
    "Update a server",
    "Change a server's record: name, IP address, private IP, SSH port or region. Omitted fields are left alone; "
    "`private_ip: null` clears it. This edits FlyWP's record only, it does not change the machine.",
    {
        "server_id": SERVER_ID,
        "name": _s("New name: letters, digits, dashes and underscores."),
        "ip_address": _s("Public IP address."),
        "private_ip": {"type": ["string", "null"], "description": "Private-network address; null clears it."},
        "ssh_port": _i("SSH port."),
        "region": {"type": ["string", "null"], "description": "Region label."},
    },
    ("server_id",),
    idempotent=True,
)
def update_server(api: FlyWP, args: dict) -> Any:
    sid = _id(args, "server_id")
    body = _body(args, ("name", "ip_address", "private_ip", "ssh_port", "region"))
    if not body:
        raise ToolError("Pass at least one field to change.")
    return _data(api.request("PATCH", f"/v1/servers/{sid}", body=body)[1])


@tool(
    "flywp_delete_server",
    "Delete a server",
    "DESTROY a server: the machine is deleted at the provider together with every site on it, and billing is settled. "
    "Irreversible. First show the user the server's name, id, IP and its sites, and get an explicit yes. "
    "`confirm_name` must equal the server's name or the tool refuses.",
    {
        "server_id": SERVER_ID,
        "confirm_name": CONFIRM_NAME,
        "force": _b("Delete FlyWP's record even if the provider call or the refund fails. Only when the user asks."),
        "cancellation_reason": _s("Optional reason, passed to billing."),
    },
    ("server_id", "confirm_name"),
    destructive=True,
)
def delete_server(api: FlyWP, args: dict) -> dict:
    sid = _id(args, "server_id")
    server = _get_server(api, sid)
    if not _same(args.get("confirm_name"), server.get("name")):
        raise _refuse("server name", "flywp_get_server")
    body = _body(args, ("force", "cancellation_reason")) or None
    _, payload = api.request("DELETE", f"/v1/servers/{sid}", body=body)
    out = payload if isinstance(payload, dict) else {}
    return {**out, "deleted_server": _pick(server, ("id", "name", "ip_address"))}


@tool(
    "flywp_get_server_metrics",
    "Read server monitoring",
    "CPU, memory, disk and bandwidth charts for a range, the agent's latest report (pending reboot, waiting updates) "
    "and per-site usage. Empty until the monitoring agent is installed (flywp_install_monitoring_agent).",
    {"server_id": SERVER_ID, "range": _s("Chart range. Default 1h.", ["1h", "6h", "24h", "7d"])},
    ("server_id",),
    read_only=True,
)
def get_server_metrics(api: FlyWP, args: dict) -> Any:
    sid = _id(args, "server_id")
    return _data(api.request("GET", f"/v1/servers/{sid}/metrics", query={"range": args.get("range")})[1])


@tool(
    "flywp_install_monitoring_agent",
    "Install the monitoring agent",
    "Install and start the FlyWP monitoring agent on a server. Queued; takes several minutes. "
    "`agent.installed_at` in flywp_get_server_metrics is set when it is done.",
    {"server_id": SERVER_ID},
    ("server_id",),
    idempotent=True,
)
def install_monitoring_agent(api: FlyWP, args: dict) -> dict:
    sid = _id(args, "server_id")
    _, payload = api.request("POST", f"/v1/servers/{sid}/monitoring-agent")
    return _accepted(payload, "Check flywp_get_server_metrics in a few minutes for `agent.installed_at`.")


@tool(
    "flywp_get_alert_thresholds",
    "Read alert limits",
    "The CPU, memory and disk percentages that raise an alert. With `server_id`: the limits that apply to that server "
    "(its own, else the team's). Without: the team's defaults (needs team:manage).",
    {"server_id": SERVER_ID},
    read_only=True,
)
def get_alert_thresholds(api: FlyWP, args: dict) -> Any:
    sid = _id(args, "server_id", required=False)
    path = f"/v1/servers/{sid}/alert-thresholds" if sid else "/v1/team/alert-thresholds"
    return _data(api.request("GET", path)[1])


@tool(
    "flywp_set_alert_thresholds",
    "Set alert limits",
    "Set alert limits in percent (null turns a limit off). With `server_id` the server gets its own limits; without, "
    "the team's defaults change (needs team:manage). `use_team_limits: true` with a server_id removes the server's own "
    "limits instead.",
    {
        "server_id": SERVER_ID,
        "cpu_percent": _nullable_int("CPU alert limit, or null for off."),
        "memory_percent": _nullable_int("Memory alert limit, or null for off."),
        "disk_percent": _nullable_int("Disk warning limit, or null for off."),
        "disk_critical_percent": _nullable_int("Disk critical limit; must be higher than disk_percent."),
        "use_team_limits": _b("Remove the server's own limits so it follows the team's again."),
    },
    idempotent=True,
)
def set_alert_thresholds(api: FlyWP, args: dict) -> Any:
    sid = _id(args, "server_id", required=False)
    if args.get("use_team_limits"):
        if not sid:
            raise ToolError("`use_team_limits` needs a `server_id`.")
        return _data(api.request("DELETE", f"/v1/servers/{sid}/alert-thresholds")[1])
    missing = [k for k in ("cpu_percent", "memory_percent", "disk_percent") if k not in args]
    if missing:
        raise ToolError("Send cpu_percent, memory_percent and disk_percent (null turns one off). Missing: " + ", ".join(missing))
    body = _body(args, ("cpu_percent", "memory_percent", "disk_percent", "disk_critical_percent"))
    path = f"/v1/servers/{sid}/alert-thresholds" if sid else "/v1/team/alert-thresholds"
    return _data(api.request("PUT", path, body=body)[1])


# --------------------------------------------------------------------------- SSH keys


@tool(
    "flywp_list_ssh_keys",
    "List SSH keys",
    "The SSH keys FlyWP installed on a server, with the unix user each belongs to and its status.",
    {"server_id": SERVER_ID, "per_page": PER_PAGE, "cursor": CURSOR},
    ("server_id",),
    read_only=True,
)
def list_ssh_keys(api: FlyWP, args: dict) -> dict:
    sid = _id(args, "server_id")
    data, cursor = _page(api, f"/v1/servers/{sid}/ssh-keys", args)
    return {"ssh_keys": data, "next_cursor": cursor}


@tool(
    "flywp_add_ssh_key",
    "Add an SSH key",
    "Append an OpenSSH public key to a unix user's authorized_keys on the server. This GRANTS SHELL ACCESS: confirm "
    "the key's owner and the user with the person first. Queued; poll flywp_list_ssh_keys until the key is `active`.",
    {
        "server_id": SERVER_ID,
        "name": _s("A label for the key."),
        "user": _s("The unix user on the server, e.g. the server's `username` from flywp_get_server."),
        "key": _s("The OpenSSH public key (ssh-ed25519 ... or ssh-rsa ...). Never a private key."),
    },
    ("server_id", "name", "user", "key"),
)
def add_ssh_key(api: FlyWP, args: dict) -> dict:
    sid = _id(args, "server_id")
    _need(args, "name", "user", "key")
    if "PRIVATE KEY" in str(args["key"]):
        raise ToolError("That is a private key. Pass the public key (the .pub file) only, and tell the user to treat the private key as exposed.")
    _, payload = api.request("POST", f"/v1/servers/{sid}/ssh-keys", body=_body(args, ("name", "user", "key")))
    return _accepted(payload, "Poll flywp_list_ssh_keys until the key's status is `active` (or `failed`).")


@tool(
    "flywp_delete_ssh_key",
    "Remove an SSH key",
    "Remove an SSH key from the server's authorized_keys, then delete FlyWP's record of it.",
    {"server_id": SERVER_ID, "ssh_key_id": _i("The key id from flywp_list_ssh_keys.")},
    ("server_id", "ssh_key_id"),
    destructive=True,
)
def delete_ssh_key(api: FlyWP, args: dict) -> dict:
    sid, kid = _id(args, "server_id"), _id(args, "ssh_key_id")
    _, payload = api.request("DELETE", f"/v1/servers/{sid}/ssh-keys/{kid}")
    return _accepted(payload, "The key is being removed; it stays listed until the server confirms.")


# --------------------------------------------------------------------------- scaling


@tool(
    "flywp_list_scale_options",
    "List scale options",
    "The plans a server can scale to at its provider (DigitalOcean, Vultr, Akamai, Hetzner), by mode, with the current "
    "plan and monthly price.",
    {"server_id": SERVER_ID},
    ("server_id",),
    read_only=True,
)
def list_scale_options(api: FlyWP, args: dict) -> Any:
    sid = _id(args, "server_id")
    return api.request("GET", f"/v1/servers/{sid}/scale-options")[1]


@tool(
    "flywp_scale_server",
    "Scale a server",
    "Resize a server to a plan from flywp_list_scale_options. The SERVER IS POWERED OFF while the provider resizes it, "
    "the bill changes, and `cpu_ram_disk` can never be undone (a disk cannot shrink). Confirm plan, price and downtime "
    "with the user; `confirm_name` must equal the server's name.",
    {
        "server_id": SERVER_ID,
        "mode": _s("`cpu_ram` keeps the disk; `cpu_ram_disk` grows it too (irreversible).", ["cpu_ram", "cpu_ram_disk"]),
        "to_size": _s("A `plans[].size` from flywp_list_scale_options for that mode."),
        "confirm_name": CONFIRM_NAME,
    },
    ("server_id", "mode", "to_size", "confirm_name"),
    destructive=True,
)
def scale_server(api: FlyWP, args: dict) -> dict:
    sid = _id(args, "server_id")
    _need(args, "mode", "to_size")
    server = _get_server(api, sid)
    if not _same(args.get("confirm_name"), server.get("name")):
        raise _refuse("server name", "flywp_get_server")
    _, payload = api.request("POST", f"/v1/servers/{sid}/scales", body=_body(args, ("mode", "to_size")))
    return _accepted(
        payload,
        "Poll flywp_get_server_scale with the scale id every 30-60 s until status is succeeded, failed or needs_attention.",
    )


@tool(
    "flywp_get_server_scale",
    "Get a scale",
    "The step of a scale (pending, powering_off, resizing, powering_on, syncing) and its result. succeeded, failed and "
    "needs_attention are final; needs_attention means contact FlyWP support.",
    {"server_id": SERVER_ID, "scale_id": _i("The scale id returned by flywp_scale_server.")},
    ("server_id", "scale_id"),
    read_only=True,
)
def get_server_scale(api: FlyWP, args: dict) -> Any:
    sid, scale = _id(args, "server_id"), _id(args, "scale_id")
    return _data(api.request("GET", f"/v1/servers/{sid}/scales/{scale}")[1])


# --------------------------------------------------------------------------- sites


@tool(
    "flywp_list_sites",
    "List sites",
    "List the team's sites (a compact summary unless `full`). `server_id` and `search` (part of the primary domain) "
    "filter by reading every page; otherwise page with `cursor`. Use this to turn a domain into a site id.",
    {
        "server_id": _i("Only the sites on this server."),
        "search": _s("Case-insensitive part of the primary domain, e.g. `example.com`."),
        "full": _b("Return whole records instead of the summary."),
        "per_page": PER_PAGE,
        "cursor": CURSOR,
        "sort": SORT,
    },
    read_only=True,
)
def list_sites(api: FlyWP, args: dict) -> dict:
    server_id = _id(args, "server_id", required=False)
    search = (args.get("search") or "").strip().casefold()

    def view(record: dict) -> dict:
        return record if args.get("full") else _pick(record, SITE_SUMMARY)

    if server_id or search:

        def keep(record: dict) -> bool:
            if server_id and record.get("server_id") != server_id:
                return False
            return not search or search in str(record.get("domain", "")).casefold()

        found, more = _scan(api, "/v1/sites", {"sort": args.get("sort")}, keep)
        return {"sites": [view(r) for r in found], "count": len(found), "more_unscanned": more}
    data, cursor = _page(api, "/v1/sites", args)
    return {"sites": [view(r) for r in data], "next_cursor": cursor}


@tool(
    "flywp_get_site",
    "Show a site",
    "Read one site with its server: domain, status, type, stack, PHP and WordPress versions, SSL, and git state.",
    {"site_id": SITE_ID},
    ("site_id",),
    read_only=True,
)
def get_site(api: FlyWP, args: dict) -> Any:
    sid = _id(args, "site_id")
    return _data(api.request("GET", f"/v1/sites/{sid}", query={"include": "server"})[1])


SITE_TYPES = [
    "wp",
    "bedrock",
    "php",
    "laravel",
    "symfony",
    "nextjs",
    "nuxtjs",
    "astro",
    "html",
    "phpmyadmin",
    "n8n",
    "nextcloud",
    "openwebui",
    "mautic",
    "vaultwarden",
    "wireguard",
    "umami",
]
ONE_CLICK = {"phpmyadmin", "n8n", "nextcloud", "openwebui", "mautic", "vaultwarden", "wireguard", "umami"}
CREATE_SITE_FIELDS = (
    "server_id",
    "type",
    "stack",
    "php",
    "cache",
    "site_title",
    "admin_email",
    "admin_username",
    "admin_password",
    "wp_version_to_install",
    "table_prefix",
    "multisite",
    "multisite_subdomain",
    "testdomain",
    "domain",
    "use_letsencrypt",
    "cloudflare",
    "cloudflare_integration_id",
    "use_git",
    "git_provider",
    "repository",
    "branch",
    "push_to_deploy",
    "public_path",
    "package_manager",
    "build_command",
    "node_runtime",
    "start_command",
    "use_external_database",
    "database_host",
    "database_port",
    "database_name",
    "database_username",
    "database_password",
    "blueprint_id",
)


@tool(
    "flywp_create_site",
    "Create a site",
    "Create a site on a server. Most often WordPress: type `wp`, stack `nginx` or `openlitespeed`, a PHP version, "
    "`site_title`, `admin_email` and `admin_username`. Without `domain` the site gets a generated *.flywp.xyz test "
    "domain; add the real domain later with flywp_add_domain. When `admin_password` is omitted for WordPress a strong "
    "one is generated and returned once.\n"
    "Rules by type: wp/bedrock need the admin fields; bedrock, php, laravel, symfony are git-only (`use_git` plus "
    "git_provider, repository, branch); nextjs/nuxtjs/astro are git-only and need package_manager, build_command and "
    "node_runtime; one-click apps (n8n, umami, ...) need only server_id, type, stack and a domain, no php. "
    "openlitespeed is for wp and bedrock only. `multisite` needs `multisite_subdomain`.\n"
    "Answers 202; installing takes a few minutes. Counts against the plan's site limit.",
    {
        "server_id": SERVER_ID,
        "type": _s("Application type.", SITE_TYPES),
        "stack": _s("Web server.", ["nginx", "openlitespeed"]),
        "php": _s("PHP version the stack offers, e.g. `8.3`. Not for one-click apps."),
        "site_title": _s("Site title (WordPress)."),
        "admin_email": _s("WordPress admin email."),
        "admin_username": _s("WordPress admin username."),
        "admin_password": _s("WordPress admin password. Omit to generate a strong one."),
        "domain": _s("The site's domain. Must not already be served on this server. Omit for a test domain."),
        "testdomain": _b("Use a generated *.flywp.xyz domain. Defaults to true when no domain is given."),
        "use_letsencrypt": _b("Issue a Let's Encrypt certificate once the site is up (DNS must already point here)."),
        "cache": _b("Enable FlyWP's page cache."),
        "wp_version_to_install": _s("WordPress version. Default `latest`."),
        "table_prefix": _s("Database table prefix. Default `wp_`."),
        "multisite": _b("Create a multisite network (not for bedrock)."),
        "multisite_subdomain": _b("Required with multisite: true for subdomains (needs wildcard DNS), false for subdirectories."),
        "cloudflare": _b("Write the DNS records through Cloudflare."),
        "cloudflare_integration_id": _i("A Cloudflare integration of this team."),
        "use_git": _b("Deploy from a git repository."),
        "git_provider": _s("Type of one of your connected git accounts, e.g. `github`."),
        "repository": _s("Repository, e.g. `owner/repo`."),
        "branch": _s("Branch to deploy."),
        "push_to_deploy": _b("Deploy on every push."),
        "public_path": _s("Document root inside the repository, e.g. `/public` or `/web`."),
        "package_manager": _s("Node build tool.", ["none", "npm", "yarn", "pnpm"]),
        "build_command": _s("Build command, e.g. `npm run build`."),
        "node_runtime": _s("Node runtime for nextjs/nuxtjs/astro (static or server, per the dashboard)."),
        "start_command": _s("Start command for a server-runtime Node app."),
        "use_external_database": _b("Use a database outside the server."),
        "database_host": _s("External database host."),
        "database_port": _i("External database port."),
        "database_name": _s("External database name."),
        "database_username": _s("External database user."),
        "database_password": _s("External database password."),
        "blueprint_id": _s("A FlyWP blueprint to start from."),
    },
    ("server_id", "type", "stack"),
)
def create_site(api: FlyWP, args: dict) -> dict:
    _id(args, "server_id")
    _need(args, "type", "stack")
    body = _body(args, CREATE_SITE_FIELDS)
    if not body.get("domain") and "testdomain" not in body:
        body["testdomain"] = True
    if body.get("type") not in ONE_CLICK and not body.get("php"):
        raise ToolError("`php` is required for this site type (e.g. `8.3`).")
    generated = None
    if body.get("type") in ("wp", "bedrock"):
        _need(body, "admin_email", "admin_username")
        if not body.get("admin_password"):
            generated = body["admin_password"] = secrets.token_urlsafe(18)
    _, payload = api.request("POST", "/v1/sites", body=body)
    out = _accepted(payload, "Installing in the background. Poll flywp_get_site every 20-30 s until `status` is `active` (or failed).")
    if generated:
        out["generated_admin_password"] = generated
        out["password_note"] = "Shown once. Give it to the user and suggest they store it in a password manager."
    return out


@tool(
    "flywp_delete_site",
    "Delete a site",
    "DELETE a site: its files and database are removed from the server. Irreversible (backups at the destination are "
    "the only way back). Show the user the site's domain, id and server, and get an explicit yes. `confirm_domain` must "
    "equal the site's primary domain or the tool refuses.",
    {"site_id": SITE_ID, "confirm_domain": CONFIRM_DOMAIN},
    ("site_id", "confirm_domain"),
    destructive=True,
)
def delete_site(api: FlyWP, args: dict) -> dict:
    sid = _id(args, "site_id")
    site = _get_site(api, sid)
    if not _same(args.get("confirm_domain"), site.get("domain")):
        raise _refuse("site's primary domain", "flywp_get_site")
    _, payload = api.request("DELETE", f"/v1/sites/{sid}")
    out = _accepted(payload, "Deleting in the background; the site stays listed until the server confirms the files are gone.")
    out["deleted_site"] = _pick(site, ("id", "domain", "server_id"))
    return out


@tool(
    "flywp_clone_site",
    "Clone a site",
    "Copy a WordPress (`wp`) site to a server in this team, e.g. to make a staging copy. Without `domain` the clone "
    "gets a *.flywp.xyz test domain. Not for multisite, sleeping or git-deployed sites.",
    {
        "site_id": SITE_ID,
        "server_id": _i("Destination server id (may be the same server)."),
        "stack": _s("Web server for the clone.", ["nginx", "openlitespeed"]),
        "domain": _s("The clone's domain. Must not already be served on the destination server."),
        "testdomain": _b("Use a generated *.flywp.xyz domain. Defaults to true when no domain is given."),
        "use_letsencrypt": _b("Issue a Let's Encrypt certificate for the clone."),
        "cloudflare": _b("Write the DNS records through Cloudflare."),
        "cloudflare_integration_id": _i("A Cloudflare integration of this team."),
        "migrate_email_settings": _b("Copy the email settings."),
        "migrate_backup_settings": _b("Copy the backup settings."),
        "copy_scope": _s("`standard` copies wp-content; `full` copies the whole docroot.", ["standard", "full"]),
    },
    ("site_id", "server_id", "stack"),
)
def clone_site(api: FlyWP, args: dict) -> dict:
    sid = _id(args, "site_id")
    _id(args, "server_id")
    _need(args, "stack")
    body = _body(
        args,
        (
            "server_id",
            "stack",
            "domain",
            "testdomain",
            "use_letsencrypt",
            "cloudflare",
            "cloudflare_integration_id",
            "migrate_email_settings",
            "migrate_backup_settings",
            "copy_scope",
        ),
    )
    if not body.get("domain") and "testdomain" not in body:
        body["testdomain"] = True
    _, payload = api.request("POST", f"/v1/sites/{sid}/clone", body=body)
    return _accepted(payload, "The clone is created in the background. Find it with flywp_list_sites and poll its status.")


@tool(
    "flywp_sleep_site",
    "Put a site to sleep",
    "Stop a site's containers to save resources. The site is offline until woken.",
    {"site_id": SITE_ID},
    ("site_id",),
    idempotent=True,
)
def sleep_site(api: FlyWP, args: dict) -> dict:
    sid = _id(args, "site_id")
    return _accepted(api.request("POST", f"/v1/sites/{sid}/sleep")[1], "Poll flywp_get_site until the status changes.")


@tool(
    "flywp_wake_site",
    "Wake a site",
    "Start a sleeping site's containers again.",
    {"site_id": SITE_ID},
    ("site_id",),
    idempotent=True,
)
def wake_site(api: FlyWP, args: dict) -> dict:
    sid = _id(args, "site_id")
    return _accepted(api.request("POST", f"/v1/sites/{sid}/wake")[1], "Poll flywp_get_site until the status changes.")


@tool(
    "flywp_toggle_maintenance_mode",
    "Toggle maintenance mode",
    "FLIP a WordPress site's maintenance mode: on if it is off, off if it is on. There is no read of the current state, "
    "so tell the user it is a toggle and ask them to check the site afterwards. WordPress (wp, bedrock) only; not on a "
    "sleeping site.",
    {"site_id": SITE_ID},
    ("site_id",),
)
def toggle_maintenance_mode(api: FlyWP, args: dict) -> dict:
    sid = _id(args, "site_id")
    return _accepted(api.request("POST", f"/v1/sites/{sid}/maintenance-mode")[1], "The switch is applied in the background.")


# --------------------------------------------------------------------------- backups


@tool(
    "flywp_list_backups",
    "List backups",
    "A site's backups (database dump plus files), newest first. Only for wp, bedrock, php, laravel and symfony sites.",
    {"site_id": SITE_ID, "per_page": PER_PAGE, "cursor": CURSOR},
    ("site_id",),
    read_only=True,
)
def list_backups(api: FlyWP, args: dict) -> dict:
    sid = _id(args, "site_id")
    data, cursor = _page(api, f"/v1/sites/{sid}/backups", args)
    return {"backups": data, "next_cursor": cursor}


@tool(
    "flywp_create_backup",
    "Start a backup",
    "Take a manual backup now. Needs a backup destination set up in the dashboard and a paid plan. One backup or "
    "restore per site at a time.",
    {"site_id": SITE_ID},
    ("site_id",),
)
def create_backup(api: FlyWP, args: dict) -> dict:
    sid = _id(args, "site_id")
    _, payload = api.request("POST", f"/v1/sites/{sid}/backups")
    return _accepted(payload, "Poll flywp_list_backups every 30 s until the newest backup's status is final.")


@tool(
    "flywp_restore_backup",
    "Restore a backup",
    "OVERWRITE a site's files and database with a backup; the site is in maintenance mode meanwhile. Anything since "
    "the backup is lost, so offer to take a fresh backup first. Show the user the site and the backup's date and get "
    "an explicit yes. `confirm_domain` must equal the site's primary domain.",
    {"site_id": SITE_ID, "backup_id": _i("The backup id from flywp_list_backups."), "confirm_domain": CONFIRM_DOMAIN},
    ("site_id", "backup_id", "confirm_domain"),
    destructive=True,
)
def restore_backup(api: FlyWP, args: dict) -> dict:
    sid, bid = _id(args, "site_id"), _id(args, "backup_id")
    site = _get_site(api, sid)
    if not _same(args.get("confirm_domain"), site.get("domain")):
        raise _refuse("site's primary domain", "flywp_get_site")
    _, payload = api.request("POST", f"/v1/sites/{sid}/backups/{bid}/restore")
    return _accepted(payload, "Restoring in the background. Poll flywp_list_backups (is_restoring) and flywp_get_site.")


@tool(
    "flywp_delete_backup",
    "Delete a backup",
    "Delete a backup record and its archive at the destination, at once and for good. Also clears a backup stuck in "
    "`creating` that blocks new backups and restores.",
    {"site_id": SITE_ID, "backup_id": _i("The backup id from flywp_list_backups.")},
    ("site_id", "backup_id"),
    destructive=True,
)
def delete_backup(api: FlyWP, args: dict) -> Any:
    sid, bid = _id(args, "site_id"), _id(args, "backup_id")
    return api.request("DELETE", f"/v1/sites/{sid}/backups/{bid}")[1] or {"message": "Deleted."}


# --------------------------------------------------------------------------- domains


DOMAIN_TYPES = ["primary", "redirect", "alias"]


@tool(
    "flywp_list_domains",
    "List domains",
    "A site's domains with their role (primary, alias, redirect), wildcard flag and status.",
    {"site_id": SITE_ID, "per_page": PER_PAGE, "cursor": CURSOR},
    ("site_id",),
    read_only=True,
)
def list_domains(api: FlyWP, args: dict) -> dict:
    sid = _id(args, "site_id")
    data, cursor = _page(api, f"/v1/sites/{sid}/domains", args)
    return {"domains": data, "next_cursor": cursor}


@tool(
    "flywp_add_domain",
    "Add a domain",
    "Attach a domain to a site. The first real domain added to a site that is still on its *.flywp.xyz name becomes the "
    "primary whatever `type` says. Point DNS at the server's IP first. Then issue SSL with flywp_request_certificate. "
    "One domain change per site at a time (409 while one runs).",
    {
        "site_id": SITE_ID,
        "fqdn": _s("The domain, e.g. `www.example.com`."),
        "type": _s("Role of the domain.", DOMAIN_TYPES),
        "is_wildcard": _b("A wildcard domain (needs DNS validation for SSL)."),
        "dns_provider_id": _i("A DNS integration to write the records through."),
        "delete_existing_dns": _b("Delete existing A records at the name first (when a DNS integration is used)."),
    },
    ("site_id", "fqdn", "type"),
)
def add_domain(api: FlyWP, args: dict) -> dict:
    sid = _id(args, "site_id")
    _need(args, "fqdn", "type")
    body = _body(args, ("fqdn", "type", "is_wildcard", "dns_provider_id", "delete_existing_dns"))
    _, payload = api.request("POST", f"/v1/sites/{sid}/domains", body=body)
    return _accepted(payload, "Poll flywp_list_domains until the domain's status settles, then request a certificate.")


@tool(
    "flywp_update_domain",
    "Update a domain",
    "Change a domain's name or role. `type: primary` with a new `fqdn` renames the site; the old primary keeps serving "
    "until the server confirms. A site always keeps one primary.",
    {
        "site_id": SITE_ID,
        "domain_id": _i("The domain id from flywp_list_domains."),
        "fqdn": _s("The domain name (send the current one to change only the role)."),
        "type": _s("Role of the domain.", DOMAIN_TYPES),
        "is_wildcard": _b("A wildcard domain."),
        "dns_provider_id": _i("A DNS integration to write the records through."),
    },
    ("site_id", "domain_id", "fqdn", "type"),
)
def update_domain(api: FlyWP, args: dict) -> dict:
    sid, did = _id(args, "site_id"), _id(args, "domain_id")
    _need(args, "fqdn", "type")
    body = _body(args, ("fqdn", "type", "is_wildcard", "dns_provider_id"))
    _, payload = api.request("PUT", f"/v1/sites/{sid}/domains/{did}", body=body)
    return _accepted(payload, "Poll flywp_list_domains until the change is applied.")


@tool(
    "flywp_delete_domain",
    "Remove a domain",
    "Detach a domain from a site. The primary domain and the last domain cannot be removed: make another domain "
    "primary first.",
    {"site_id": SITE_ID, "domain_id": _i("The domain id from flywp_list_domains.")},
    ("site_id", "domain_id"),
    destructive=True,
)
def delete_domain(api: FlyWP, args: dict) -> dict:
    sid, did = _id(args, "site_id"), _id(args, "domain_id")
    return _accepted(api.request("DELETE", f"/v1/sites/{sid}/domains/{did}")[1], "The domain is being removed.")


# --------------------------------------------------------------------------- certificates


@tool(
    "flywp_list_certificates",
    "List certificates",
    "A site's SSL certificates with their domains, status (issued/installed) and activation status.",
    {"site_id": SITE_ID, "per_page": PER_PAGE, "cursor": CURSOR},
    ("site_id",),
    read_only=True,
)
def list_certificates(api: FlyWP, args: dict) -> dict:
    sid = _id(args, "site_id")
    data, cursor = _page(api, f"/v1/sites/{sid}/certificates", args)
    return {"certificates": data, "next_cursor": cursor}


@tool(
    "flywp_request_certificate",
    "Request an SSL certificate",
    "Issue a Let's Encrypt certificate for domains already attached to the site. DNS must point at the server. Issuing "
    "does not activate it: once it is installed, call flywp_activate_certificate. A wildcard needs `dns_provider`.",
    {
        "site_id": SITE_ID,
        "domain": _s("One domain, or several separated by commas; each must be attached to the site."),
        "skip_domain_check": _b("Skip FlyWP's HTTP pre-check (when a firewall blocks it but lets Let's Encrypt in)."),
        "dns_provider": {
            "type": "object",
            "description": "For a wildcard: DNS validation, e.g. {\"provider\": \"cloudflare\", \"cloudflare_api_token\": \"...\"}.",
            "properties": {"provider": {"type": "string"}, "cloudflare_api_token": {"type": "string"}},
        },
    },
    ("site_id", "domain"),
)
def request_certificate(api: FlyWP, args: dict) -> dict:
    sid = _id(args, "site_id")
    _need(args, "domain")
    body = _body(args, ("domain", "skip_domain_check", "dns_provider"))
    _, payload = api.request("POST", f"/v1/sites/{sid}/certificates", body=body)
    return _accepted(payload, "Poll flywp_list_certificates until the certificate is installed, then activate it.")


@tool(
    "flywp_activate_certificate",
    "Activate a certificate",
    "Point the site's web server at an installed certificate (turns HTTPS on with it).",
    {"site_id": SITE_ID, "certificate_id": _i("The certificate id from flywp_list_certificates.")},
    ("site_id", "certificate_id"),
    idempotent=True,
)
def activate_certificate(api: FlyWP, args: dict) -> dict:
    sid, cid = _id(args, "site_id"), _id(args, "certificate_id")
    _, payload = api.request("POST", f"/v1/sites/{sid}/certificates/{cid}/activate")
    return _accepted(payload, "Poll flywp_list_certificates until activation_status shows it active.")


@tool(
    "flywp_delete_certificate",
    "Delete a certificate",
    "Delete a certificate. If it is the last active one, SSL is turned off for the site.",
    {"site_id": SITE_ID, "certificate_id": _i("The certificate id from flywp_list_certificates.")},
    ("site_id", "certificate_id"),
    destructive=True,
)
def delete_certificate(api: FlyWP, args: dict) -> Any:
    sid, cid = _id(args, "site_id"), _id(args, "certificate_id")
    return api.request("DELETE", f"/v1/sites/{sid}/certificates/{cid}")[1] or {"message": "Deleted."}


# --------------------------------------------------------------------------- git deploys


@tool(
    "flywp_list_deployments",
    "List git deploys",
    "A git site's deploys, newest first. With `deployment_id`, one deploy with its log.",
    {"site_id": SITE_ID, "deployment_id": _i("Read this deploy, with its log."), "per_page": PER_PAGE, "cursor": CURSOR},
    ("site_id",),
    read_only=True,
)
def list_deployments(api: FlyWP, args: dict) -> Any:
    sid = _id(args, "site_id")
    did = _id(args, "deployment_id", required=False)
    if did:
        return _data(api.request("GET", f"/v1/sites/{sid}/deployments/{did}")[1])
    data, cursor = _page(api, f"/v1/sites/{sid}/deployments", args)
    return {"deployments": data, "next_cursor": cursor}


@tool(
    "flywp_deploy_site",
    "Deploy a git site",
    "Deploy a git site now (the dashboard's Deploy Now); also starts a new git site's first deploy. 409 while a deploy "
    "runs; 422 when the deploy key cannot read the repository (see flywp_deploy_key).",
    {"site_id": SITE_ID},
    ("site_id",),
)
def deploy_site(api: FlyWP, args: dict) -> dict:
    sid = _id(args, "site_id")
    _, payload = api.request("POST", f"/v1/sites/{sid}/deployments")
    return _accepted(payload, "Poll flywp_list_deployments with the deployment id until status is finished or failed.")


@tool(
    "flywp_deploy_key",
    "Read or test the deploy key",
    "Show a private git site's deploy key and its state (ready, refused, verified, pending). A `refused` key must be "
    "added by a repository admin under Settings > Deploy keys. `test: true` runs `git ls-remote` from the server.",
    {"site_id": SITE_ID, "test": _b("Test the key from the server instead of only reading it.")},
    ("site_id",),
    read_only=True,
)
def deploy_key(api: FlyWP, args: dict) -> Any:
    sid = _id(args, "site_id")
    if args.get("test"):
        return _data(api.request("POST", f"/v1/sites/{sid}/deploy-key/check")[1])
    return _data(api.request("GET", f"/v1/sites/{sid}/deploy-key")[1])


# --------------------------------------------------------------------------- site settings


@tool(
    "flywp_get_site_env",
    "Read the .env file",
    "Read a site's .env file (Laravel, Node and other app types). It usually holds secrets: summarise it and do not "
    "echo secret values back unless the user asks.",
    {"site_id": SITE_ID},
    ("site_id",),
    read_only=True,
)
def get_site_env(api: FlyWP, args: dict) -> Any:
    sid = _id(args, "site_id")
    return _data(api.request("GET", f"/v1/sites/{sid}/environment")[1])


@tool(
    "flywp_update_site_env",
    "Replace the .env file",
    "REPLACE a site's whole .env file (not a patch): read it first, change only what was asked, and send the full "
    "text back. Laravel can refresh its config cache and restart queues; Node apps can be rebuilt.",
    {
        "site_id": SITE_ID,
        "environment": _s("The complete new .env contents."),
        "refresh_config_cache": _b("Laravel: run config:cache after writing."),
        "restart_queue": _b("Laravel: restart the queue workers."),
        "rebuild_app": _b("Node: rebuild the app."),
    },
    ("site_id", "environment"),
    destructive=True,
    idempotent=True,
)
def update_site_env(api: FlyWP, args: dict) -> Any:
    sid = _id(args, "site_id")
    if "environment" not in args:
        raise ToolError("`environment` is required: the complete .env text.")
    body = _body(args, ("environment", "refresh_config_cache", "restart_queue", "rebuild_app"))
    return _data(api.request("PUT", f"/v1/sites/{sid}/environment", body=body)[1]) or {"message": "Saved."}


OLS_FILES = ["htaccess", "vhost", "httpd"]


def _stack(api: FlyWP, site_id: int) -> str:
    stack = _get_site(api, site_id).get("stack")
    if stack not in ("nginx", "openlitespeed"):
        raise ToolError(f"The site's stack is {stack!r}; only nginx and openlitespeed sites have web server config here.")
    return stack


@tool(
    "flywp_get_web_config",
    "Read web server config",
    "Read the site's web server config as it is on the server: the nginx vhost, or for OpenLiteSpeed one of "
    "`htaccess`, `vhost` (default) or `httpd`. The site must be awake.",
    {"site_id": SITE_ID, "file": _s("OpenLiteSpeed only: which file.", OLS_FILES)},
    ("site_id",),
    read_only=True,
)
def get_web_config(api: FlyWP, args: dict) -> Any:
    sid = _id(args, "site_id")
    if _stack(api, sid) == "nginx":
        return {"stack": "nginx", **(_data(api.request("GET", f"/v1/sites/{sid}/nginx-config")[1]) or {})}
    file = args.get("file") or "vhost"
    return {"stack": "openlitespeed", **(_data(api.request("GET", f"/v1/sites/{sid}/ols-config", query={"file": file})[1]) or {})}


@tool(
    "flywp_update_web_config",
    "Replace web server config",
    "REPLACE the site's nginx vhost, or an OpenLiteSpeed file, with `content`, then reload the web server. A broken "
    "nginx config is refused (422 with nginx's error) and the old file is kept. Read the current file first and change "
    "only what was asked; show the user the diff before writing.",
    {
        "site_id": SITE_ID,
        "content": _s("The complete new file."),
        "file": _s("OpenLiteSpeed only: which file (required for OpenLiteSpeed).", OLS_FILES),
    },
    ("site_id", "content"),
    destructive=True,
    idempotent=True,
)
def update_web_config(api: FlyWP, args: dict) -> Any:
    sid = _id(args, "site_id")
    _need(args, "content")
    if _stack(api, sid) == "nginx":
        return _data(api.request("PUT", f"/v1/sites/{sid}/nginx-config", body={"config": args["content"]})[1])
    _need(args, "file")
    body = {"file": args["file"], "content": args["content"]}
    return _data(api.request("PUT", f"/v1/sites/{sid}/ols-config", body=body)[1])


@tool(
    "flywp_restore_web_config",
    "Restore default web server config",
    "Rebuild the site's nginx vhost, or an OpenLiteSpeed `vhost`/`httpd` file, from FlyWP's template and reload. Custom "
    "rules in that file are lost.",
    {"site_id": SITE_ID, "file": _s("OpenLiteSpeed only: which file (required for OpenLiteSpeed).", ["vhost", "httpd"])},
    ("site_id",),
    destructive=True,
    idempotent=True,
)
def restore_web_config(api: FlyWP, args: dict) -> Any:
    sid = _id(args, "site_id")
    if _stack(api, sid) == "nginx":
        return _data(api.request("POST", f"/v1/sites/{sid}/nginx-config/restore-default")[1]) or {"message": "Restored."}
    _need(args, "file")
    return _data(api.request("POST", f"/v1/sites/{sid}/ols-config/restore-default", body={"file": args["file"]})[1]) or {
        "message": "Restored."
    }


WP_CONFIG_FIELDS = ("wp_debug", "wp_debug_log", "wp_debug_display", "script_debug", "concatenate_scripts", "savequeries", "wp_auto_update_core")


@tool(
    "flywp_get_wp_config",
    "Read wp-config settings",
    "The seven wp-config constants FlyWP manages: WP_DEBUG, WP_DEBUG_LOG, WP_DEBUG_DISPLAY, SCRIPT_DEBUG, "
    "CONCATENATE_SCRIPTS, SAVEQUERIES and WP_AUTO_UPDATE_CORE. WordPress only.",
    {"site_id": SITE_ID},
    ("site_id",),
    read_only=True,
)
def get_wp_config(api: FlyWP, args: dict) -> Any:
    sid = _id(args, "site_id")
    return _data(api.request("GET", f"/v1/sites/{sid}/wp-config")[1])


@tool(
    "flywp_update_wp_config",
    "Change wp-config settings",
    "Change any of the managed wp-config constants; the others keep their current values. Typical use: turn on "
    "wp_debug + wp_debug_log (with wp_debug_display off) to investigate, then turn them off again.",
    {
        "site_id": SITE_ID,
        "wp_debug": _b("WP_DEBUG"),
        "wp_debug_log": _b("WP_DEBUG_LOG"),
        "wp_debug_display": _b("WP_DEBUG_DISPLAY (keep off on production)"),
        "script_debug": _b("SCRIPT_DEBUG"),
        "concatenate_scripts": _b("CONCATENATE_SCRIPTS"),
        "savequeries": _b("SAVEQUERIES"),
        "wp_auto_update_core": {
            "type": ["boolean", "string"],
            "description": "WP_AUTO_UPDATE_CORE: true (all releases), false (none) or `minor`.",
        },
    },
    ("site_id",),
    idempotent=True,
)
def update_wp_config(api: FlyWP, args: dict) -> dict:
    sid = _id(args, "site_id")
    changes = _body(args, WP_CONFIG_FIELDS)
    if not changes:
        raise ToolError("Pass at least one setting to change.")
    current = _data(api.request("GET", f"/v1/sites/{sid}/wp-config")[1]) or {}
    body = {k: current.get(k) for k in WP_CONFIG_FIELDS if k in current}
    body.update(changes)
    missing = [k for k in WP_CONFIG_FIELDS if k not in body]
    if missing:
        raise ToolError("Could not read the current values of: " + ", ".join(missing) + ". Pass them explicitly.")
    _, payload = api.request("PUT", f"/v1/sites/{sid}/wp-config", body=body)
    return _accepted(payload, "Stored; the lines are written to wp-config.php in the background.")


# --------------------------------------------------------------------------- bulk actions


BULK_PROPS = {
    "operation": _s("The operation key. Keys are not documented: preview to check a key, and an unknown key is a 422."),
    "site_ids": {"type": "array", "items": {"type": "integer"}, "minItems": 1, "maxItems": 500, "description": "Site ids to act on."},
    "options": {"type": "object", "description": "The operation's own options.", "additionalProperties": True},
}


@tool(
    "flywp_preview_bulk_action",
    "Preview a bulk action",
    "Dry-run one operation across many sites: how many would run, which are left out and why, whether it is "
    "`sensitive`, and any cost estimate. Writes nothing. Always run this before flywp_start_bulk_action.",
    BULK_PROPS,
    ("operation", "site_ids"),
    read_only=True,
)
def preview_bulk_action(api: FlyWP, args: dict) -> Any:
    _need(args, "operation", "site_ids")
    return api.request("POST", "/v1/bulk-actions/preview", body=_body(args, ("operation", "site_ids", "options")))[1]


@tool(
    "flywp_start_bulk_action",
    "Start a bulk action",
    "Run one operation on many sites. Show the user the preview (count, exclusions, cost) and get a yes first. When the "
    "preview said `sensitive`, pass its `eligible_count` as `confirm`.",
    {**BULK_PROPS, "confirm": _i("The preview's eligible_count; required when the preview is sensitive.")},
    ("operation", "site_ids"),
    destructive=True,
)
def start_bulk_action(api: FlyWP, args: dict) -> dict:
    _need(args, "operation", "site_ids")
    _, payload = api.request("POST", "/v1/bulk-actions", body=_body(args, ("operation", "site_ids", "options", "confirm")))
    return _accepted(payload, "Poll flywp_get_bulk_action until status is completed, completed_with_failures, failed or cancelled.")


@tool(
    "flywp_get_bulk_action",
    "Show a bulk action",
    "A bulk run with live counts and each site's item status and reason.",
    {"bulk_action_id": _i("The run id.")},
    ("bulk_action_id",),
    read_only=True,
)
def get_bulk_action(api: FlyWP, args: dict) -> Any:
    bid = _id(args, "bulk_action_id")
    return _data(api.request("GET", f"/v1/bulk-actions/{bid}")[1])


@tool(
    "flywp_cancel_bulk_action",
    "Cancel a bulk action",
    "Stop the sites of a run that have not started. Sites already running finish; nothing is undone.",
    {"bulk_action_id": _i("The run id.")},
    ("bulk_action_id",),
    idempotent=True,
)
def cancel_bulk_action(api: FlyWP, args: dict) -> Any:
    bid = _id(args, "bulk_action_id")
    return _data(api.request("POST", f"/v1/bulk-actions/{bid}/cancel")[1])


# --------------------------------------------------------------------------- escape hatch


PATH_RE = re.compile(r"^/v1/[A-Za-z0-9_\-./]+$")
GUARDED = (
    ("DELETE", re.compile(r"^/v1/servers/\d+/?$"), "flywp_delete_server"),
    ("DELETE", re.compile(r"^/v1/sites/\d+/?$"), "flywp_delete_site"),
    ("POST", re.compile(r"^/v1/sites/\d+/backups/\d+/restore/?$"), "flywp_restore_backup"),
    ("POST", re.compile(r"^/v1/servers/\d+/scales/?$"), "flywp_scale_server"),
)


@tool(
    "flywp_api_request",
    "Call the FlyWP API",
    "Call any FlyWP public API endpoint not covered by the other tools, e.g. static sites "
    "(/v1/sites/{id}/static-site) or Docker Compose apps (/v1/compose-apps). Reference: https://api-doc.flywp.com. "
    "Prefer the dedicated tools; deleting servers or sites, restoring backups and scaling are refused here. Confirm any "
    "write with the user first.",
    {
        "method": _s("HTTP method.", ["GET", "POST", "PUT", "PATCH", "DELETE"]),
        "path": _s("Path starting with /v1/, e.g. `/v1/sites/12/static-site`. No query string."),
        "query": {"type": "object", "description": "Query parameters.", "additionalProperties": True},
        "body": {"type": "object", "description": "JSON body.", "additionalProperties": True},
    },
    ("method", "path"),
    destructive=True,
)
def api_request(api: FlyWP, args: dict) -> Any:
    _need(args, "method", "path")
    method = str(args["method"]).upper()
    path = str(args["path"]).strip()
    if method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        raise ToolError("`method` must be GET, POST, PUT, PATCH or DELETE.")
    if not PATH_RE.match(path) or ".." in path:
        raise ToolError("`path` must start with /v1/ and hold only the path (put parameters in `query`).")
    if path.startswith("/v1/white-label"):
        raise ToolError("White Label endpoints need a White Label key, not the team token this server holds.")
    if api.config.read_only and method != "GET":
        raise ToolError("Read-only mode is on: only GET requests are allowed.")
    for guarded_method, pattern, replacement in GUARDED:
        if method == guarded_method and pattern.match(path):
            raise ToolError(f"Use {replacement} for this: it checks the user's confirmation first.")
    query = args.get("query") if isinstance(args.get("query"), dict) else None
    body = args.get("body") if isinstance(args.get("body"), dict) else None
    status, payload = api.request(method, path, query=query, body=body)
    return {"status": status, "response": payload}


# --------------------------------------------------------------------------- MCP protocol


class RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _error(rid: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


def _text(text: str, is_error: bool = False) -> dict:
    if len(text) > MAX_TEXT:
        text = text[:MAX_TEXT] + f"\n… cut at {MAX_TEXT} characters."
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _log(message: str) -> None:
    print(f"[flywp-mcp] {message}", file=sys.stderr, flush=True)


class McpServer:
    def __init__(self, config: Config | None = None, api: FlyWP | None = None) -> None:
        self.config = config or Config()
        self.api = api or FlyWP(self.config)

    def available(self) -> list[Tool]:
        return [t for t in TOOLS.values() if t.read_only or not self.config.read_only]

    def handle(self, message: Any) -> dict | None:
        if not isinstance(message, dict):
            return _error(None, -32600, "Invalid request")
        method = message.get("method")
        if not isinstance(method, str) or "id" not in message:
            return None  # a notification, or a response to a request we never send
        rid = message["id"]
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        try:
            if method == "initialize":
                result = self._initialize(params)
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": [t.definition() for t in self.available()]}
            elif method == "tools/call":
                result = self._call(params)
            else:
                return _error(rid, -32601, f"Method not found: {method}")
        except RpcError as err:
            return _error(rid, err.code, err.message)
        return {"jsonrpc": "2.0", "id": rid, "result": result}

    def _initialize(self, params: dict) -> dict:
        asked = params.get("protocolVersion")
        version = asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        instructions = INSTRUCTIONS
        if self.config.read_only:
            instructions += "\nRead-only mode is on: only tools that change nothing are available.\n"
        problem = self.config.problem()
        if problem:
            instructions += f"\nNot configured yet: {problem}\n"
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": NAME, "title": "FlyWP", "version": VERSION},
            "instructions": instructions,
        }

    def _call(self, params: dict) -> dict:
        name = params.get("name")
        args = params.get("arguments") or {}
        tool_ = TOOLS.get(name) if isinstance(name, str) else None
        if tool_ is None:
            raise RpcError(-32602, f"Unknown tool: {name}")
        if self.config.read_only and not tool_.read_only:
            return _text(f"{name} changes things, and read-only mode is on (FLYWP_READ_ONLY).", True)
        if not isinstance(args, dict):
            return _text("`arguments` must be an object.", True)
        try:
            result = tool_.handler(self.api, args)
        except ToolError as err:
            return _text(str(err), True)
        except FlyWPError as err:
            return _text(err.render(), True)
        except Exception as err:  # noqa: BLE001 - a tool must never take the server down
            _log(f"{name} failed:\n{traceback.format_exc()}")
            return _text(f"Unexpected error in {name}: {err.__class__.__name__}: {err}", True)
        return _text(json.dumps(result, indent=2, ensure_ascii=False, default=str))


def serve(stdin: Any = None, stdout: Any = None, server: McpServer | None = None) -> None:
    """Newline-delimited JSON-RPC over stdio, as MCP's stdio transport specifies."""
    stdin = stdin or sys.stdin.buffer
    stdout = stdout or sys.stdout.buffer
    server = server or McpServer()

    def send(reply: Any) -> None:
        stdout.write((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
        stdout.flush()

    for raw in stdin:
        line = raw.decode("utf-8", errors="replace").strip() if isinstance(raw, bytes) else str(raw).strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            send(_error(None, -32700, "Parse error"))
            continue
        if isinstance(message, list):  # a JSON-RPC batch (protocol 2025-03-26)
            replies = [r for r in (server.handle(m) for m in message) if r is not None]
            if replies:
                send(replies)
        else:
            reply = server.handle(message)
            if reply is not None:
                send(reply)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in ("--version", "-V"):
        print(VERSION)
        return 0
    if argv and argv[0] == "--list-tools":
        config = Config()
        for t in McpServer(config).available():
            kind = "read" if t.read_only else ("DESTRUCTIVE" if t.destructive else "write")
            print(f"{t.name:34} {kind:11} {t.title}")
        return 0
    if argv and argv[0] == "--check":
        server = McpServer()
        result = server._call({"name": "flywp_verify_connection", "arguments": {}})
        print(result["content"][0]["text"])
        return 1 if result["isError"] else 0
    if argv:
        print("usage: flywp_mcp.py [--check | --list-tools | --version]", file=sys.stderr)
        return 2

    config = Config()
    _log(
        f"{VERSION} starting: api={config.api_url} team={config.team_id or 'unset'} "
        f"token={'set' if config.token else 'unset'} read_only={config.read_only}"
    )
    try:
        serve(server=McpServer(config))
    except (KeyboardInterrupt, BrokenPipeError):
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
