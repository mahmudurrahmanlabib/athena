"""MCP servers added in the console (Setup → Tools & MCP), kept in the database next to the ones in athena.yaml.

Only remote servers (streamable HTTP, a URL) are added here. A server that runs as a command executes on this machine
with Athena's permissions, so it stays in athena.yaml, where whoever runs the install puts it; the console writes the
snippet for them instead.

- Header values (an Authorization header, say) are encrypted with the server key and never shown again.
- Each server has a default level and, after its tools have been listed, an allowlist and a level per tool. The levels
  start from each tool's own hints: read-only tools low, destructive ones at L5. Tool output stays untrusted data.
- Setup.apply() appends these servers to config.mcp_servers (athena.yaml wins on a name clash), so `athena serve`
  starts them with the rest; the Tools & MCP page also starts or stops one at once.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .config import McpServerConfig
from .connectors.mcp import McpConnection
from .db import now
from .redact import remember
from .secretbox import SecretBoxError

if TYPE_CHECKING:
    from .db import Database
    from .runtime import Athena
    from .secretbox import SecretBox

log = logging.getLogger("athena.mcp")
NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
LEVELS = range(0, 6)


class McpStoreError(ValueError):
    """A refusal the admin can act on; the message is safe to show."""


@dataclass
class ToolInfo:
    """One tool an MCP server offers, as the Tools & MCP page lists it."""

    name: str
    description: str
    hint: str  # read-only | destructive | ""
    suggested: int  # the level its hints suggest, given the server's default


def suggested_level(tool: Any, default: int) -> tuple[str, int]:
    """(hint, level) from a tool's MCP annotations: destructive → L5, read-only → at most L1, else the default."""
    notes = getattr(tool, "annotations", None)
    if notes is not None and getattr(notes, "destructiveHint", None) and not getattr(notes, "readOnlyHint", None):
        return "destructive", 5
    if notes is not None and getattr(notes, "readOnlyHint", None):
        return "read-only", min(default, 1)
    return "", default


def tool_infos(tools: list[Any], default: int) -> list[ToolInfo]:
    out = []
    for t in tools:
        hint, level = suggested_level(t, default)
        out.append(ToolInfo(name=t.name, description=(getattr(t, "description", None) or "").strip()[:300], hint=hint,
                            suggested=level))
    return out


async def probe(cfg: McpServerConfig, timeout: float = 20.0) -> list[Any]:
    """Connect once, list the server's tools, disconnect. Raises McpStoreError with a reason to show."""
    conn = McpConnection(cfg)
    try:
        await conn.open(timeout=timeout)
        return list(conn.tools)
    except TimeoutError:
        raise McpStoreError(f"{cfg.url or cfg.name} didn't answer within {int(timeout)} seconds") from None
    except Exception as e:  # noqa: BLE001  (any failure to connect is shown to the admin)
        cause = e.__cause__ or e
        raise McpStoreError(f"couldn't list its tools: {type(cause).__name__}: {str(cause)[:200]}") from None
    finally:
        await conn.close()


class McpStore:
    def __init__(self, db: Database, box: SecretBox, org_id: str):
        self.db = db
        self.box = box
        self.org_id = org_id

    # ----- rows -------------------------------------------------------------------------

    def _rows(self) -> list[dict[str, Any]]:
        return list(self.db.kv_get("mcp", "servers", []) or [])

    def _save(self, rows: list[dict[str, Any]]) -> None:
        self.db.kv_set("mcp", "servers", rows)

    def list(self) -> list[dict[str, Any]]:
        """The stored servers as the page shows them: never a header's value."""
        return [{"name": r["name"], "url": r["url"], "headers": sorted(r.get("headers") or {}), "level": r.get("level", 3),
                 "allow": r.get("allow"), "levels": dict(r.get("levels") or {}), "added_by": r.get("added_by"),
                 "added_at": r.get("added_at")} for r in self._rows()]

    def get(self, name: str) -> dict[str, Any] | None:
        return next((r for r in self.list() if r["name"] == name), None)

    def configs(self) -> list[McpServerConfig]:
        out = []
        for r in self._rows():
            try:
                headers = {k: self.box.decrypt(v) for k, v in (r.get("headers") or {}).items()}
            except SecretBoxError:
                log.warning("MCP server %s: its stored header can't be decrypted with ATHENA_SECRET_KEY; skipped", r["name"])
                continue
            remember(*headers.values())
            out.append(McpServerConfig(name=r["name"], url=r["url"], headers=headers, level=r.get("level", 3),
                                       allow=r.get("allow"), levels=dict(r.get("levels") or {})))
        return out

    def config(self, name: str) -> McpServerConfig | None:
        return next((c for c in self.configs() if c.name == name), None)

    # ----- changes ------------------------------------------------------------------------

    @staticmethod
    def check(*, name: str, url: str, level: int, taken: set[str]) -> None:
        if not NAME.match(name):
            raise McpStoreError("a name is lowercase letters, digits, - and _, such as hosting or crm")
        if name in taken:
            raise McpStoreError(f"there's already an MCP server named {name}")
        if not url.startswith(("https://", "http://")):
            raise McpStoreError("the URL starts with https:// (or http:// on your own network)")
        if level not in LEVELS:
            raise McpStoreError("the level is L0 to L5")

    def add(self, cfg: McpServerConfig, *, by: str, taken: set[str]) -> None:
        self.check(name=cfg.name, url=cfg.url or "", level=cfg.level, taken=taken)
        rows = self._rows()
        remember(*cfg.headers.values())
        rows.append({"name": cfg.name, "url": cfg.url, "headers": {k: self.box.encrypt(v) for k, v in cfg.headers.items()},
                     "level": cfg.level, "allow": cfg.allow, "levels": dict(cfg.levels), "added_by": by,
                     "added_at": now().isoformat() + "Z"})
        self._save(rows)
        self.db.audit(self.org_id, by, "mcp.server_added", server=cfg.name, url=cfg.url, level=cfg.level,
                      tools=None if cfg.allow is None else len(cfg.allow), headers=sorted(cfg.headers))

    def set_tools(self, name: str, *, allow: list[str] | None, levels: dict[str, int], by: str) -> None:
        if any(v not in LEVELS for v in levels.values()):
            raise McpStoreError("a level is L0 to L5")
        rows = self._rows()
        row = next((r for r in rows if r["name"] == name), None)
        if row is None:
            raise McpStoreError(f"no MCP server named {name} was added here")
        row["allow"], row["levels"] = allow, dict(levels)
        self._save(rows)
        self.db.audit(self.org_id, by, "mcp.tools_changed", server=name, allowed=None if allow is None else sorted(allow),
                      levels=dict(levels))

    def remove(self, name: str, *, by: str) -> None:
        rows = self._rows()
        if not any(r["name"] == name for r in rows):
            raise McpStoreError(f"no MCP server named {name} was added here")
        self._save([r for r in rows if r["name"] != name])
        self.db.audit(self.org_id, by, "mcp.server_removed", server=name)

    def rotate_key(self) -> int:
        """Re-encrypt every stored header with the first key in ATHENA_SECRET_KEY. Returns how many."""
        rows, n = self._rows(), 0
        for r in rows:
            r["headers"] = {k: self.box.rotate(v) for k, v in (r.get("headers") or {}).items()}
            n += len(r["headers"])
        self._save(rows)
        return n

    # ----- a server waiting for its tools to be reviewed (between "Find tools" and "Add server") -----

    def stash(self, user_id: str, cfg: McpServerConfig, tools: list[ToolInfo]) -> None:
        self.db.kv_set("mcp", f"pending:{user_id}", {"at": now().isoformat(), "config": self.box.encrypt_json(cfg.model_dump()),
                                                     "tools": [vars(t) for t in tools]})

    def pending(self, user_id: str, max_age_minutes: float = 30) -> tuple[McpServerConfig, list[ToolInfo]] | None:
        """The server found by "Find tools" and not added yet (for half an hour), with its tools."""
        from datetime import datetime, timedelta

        row = self.db.kv_get("mcp", f"pending:{user_id}")
        if not row or now() - datetime.fromisoformat(row["at"]) > timedelta(minutes=max_age_minutes):
            return None
        return McpServerConfig(**self.box.decrypt_json(row["config"])), [ToolInfo(**t) for t in row.get("tools") or []]

    def drop_pending(self, user_id: str) -> None:
        self.db.kv_set("mcp", f"pending:{user_id}", None)


# ----- the running hub ------------------------------------------------------------------------


def connection(athena: Athena, name: str) -> McpConnection | None:
    return next((c for c in athena.mcp.connections if c.cfg.name == name), None)


async def start(athena: Athena, cfg: McpServerConfig) -> int:
    """Connect a server now and register its allowed tools. Returns how many; raises McpStoreError if it won't start."""
    await stop(athena, cfg.name)
    before = len(athena.mcp.connections)
    tools = await athena.mcp.start([cfg])
    if len(athena.mcp.connections) == before:
        raise McpStoreError(f"{cfg.name} didn't start; Settings → Health shows MCP servers that aren't connected")
    for tool in tools:
        athena.toolbox.register(tool)
    return len(tools)


def retool(athena: Athena, cfg: McpServerConfig) -> int:
    """A running server's allowlist or levels changed: register its tools again under the new settings."""
    athena.toolbox.unregister_source(f"mcp:{cfg.name}")
    conn = connection(athena, cfg.name)
    if conn is None:
        return 0
    conn.cfg = cfg
    tools = conn.as_tools()
    for tool in tools:
        athena.toolbox.register(tool)
    return len(tools)


async def stop(athena: Athena, name: str) -> None:
    athena.toolbox.unregister_source(f"mcp:{name}")
    conn = connection(athena, name)
    if conn is not None:
        athena.mcp.connections.remove(conn)
        try:
            await asyncio.wait_for(conn.close(), 15)
        except (TimeoutError, Exception):  # noqa: BLE001  (a server that won't close is dropped anyway)
            pass
