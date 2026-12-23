"""MCP servers added in the console (Setup → Tools & MCP), kept in the database next to the ones in athena.yaml.

Only remote servers (streamable HTTP, a URL) are added here. A server that runs as a command executes on this machine
with Athena's permissions, so it stays in athena.yaml, where whoever runs the install puts it; the console writes the
snippet for them instead.

- Header values (an Authorization header, say) are encrypted with the server key and never shown again.
- Each server has a default level and, after its tools have been listed, an allowlist and a level per tool. The levels
  start from each tool's own hints: read-only tools low, destructive ones at L5. Tool output stays untrusted data.
- Setup.apply() appends these servers to config.mcp_servers (athena.yaml wins on a name clash), so `athena serve`
  starts them with the rest; the Tools & MCP page also starts or stops one at once.
- Crisp's official MCP server (CRISP_OFFICIAL_HOST) is for Athena's own notes. Its workspace token can also message a
  visitor or delete and block, so those tools stay at L3 or above whatever level is picked here (`guarded`).
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from .config import McpServerConfig
from .connectors.mcp import McpConnection, hint, is_destructive
from .db import now
from .policy import Level
from .redact import remember
from .secretbox import SecretBoxError
from .tool_levels import may_lower, refusal

if TYPE_CHECKING:
    from .db import Database
    from .runtime import Athena
    from .secretbox import SecretBox

log = logging.getLogger("athena.mcp")
NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
LEVELS = range(0, 6)
# The runs the Tools & MCP page can limit a server to (McpServerConfig.origins), in its words.
ORIGIN_CHOICES = {
    "proactive": "Athena's own background work",
    "draft": "Drafts (asked for, or on an owner's own AI)",
    "chat": "Chats (chat app, editor, terminal, Slack, Mattermost)",
    "mcp": "MCP clients connected to Athena",
}

# Crisp's official MCP server: one workspace token, and everything it sends is the workspace's. Athena uses it for its
# own private notes. A message to a visitor, or deleting or blocking, is customer-facing, so it always waits for a person.
CRISP_OFFICIAL_HOST = "api.crisp.chat"
CRISP_NOTE_TOOL = "send_conversation_message_note"
CRISP_RISKY_WORDS = ("delete", "remove", "block", "ban")


class McpStoreError(ValueError):
    """A refusal the admin can act on; the message is safe to show."""


@dataclass
class ToolInfo:
    """One tool an MCP server offers, as the Tools & MCP page lists it."""

    name: str
    description: str
    hint: str  # read-only | destructive | ""
    suggested: int  # the level its hints suggest, given the server's default


def is_crisp_official(url: str | None) -> bool:
    return (urlparse(url or "").hostname or "").rstrip(".") == CRISP_OFFICIAL_HOST


def guarded(url: str | None, tool: str, level: int) -> int:
    """The level a tool may run at on this server: on Crisp's official server, a message to a visitor (any
    send_conversation_message_* but the note) or a delete, remove, block or ban is never below L3."""
    if not is_crisp_official(url):
        return level
    name = tool.lower()
    if (name.startswith("send_conversation_message") and name != CRISP_NOTE_TOOL) or any(w in name for w in CRISP_RISKY_WORDS):
        return max(level, int(Level.CUSTOMER))
    return level


def _guard_levels(url: str | None, level: int, allow: list[str] | None, levels: dict[str, int]) -> tuple[int, dict[str, int]]:
    """(server level, per-tool levels) with the guard applied. A tool with no level of its own runs at the server's,
    so each allowed tool the guard raises gets its own; with every tool allowed, the server's level rises to L3 too."""
    if not is_crisp_official(url):
        return level, dict(levels)
    out = dict(levels)
    for name in {*levels, *(allow or [])}:
        current = out.get(name, level)
        if (raised := guarded(url, name, current)) != current:
            out[name] = raised
    return (max(level, int(Level.CUSTOMER)) if allow is None else level), out


def guard_config(cfg: McpServerConfig) -> McpServerConfig:
    """The server's config with the guard applied, as it is started and registered."""
    level, levels = _guard_levels(cfg.url, cfg.level, cfg.allow, dict(cfg.levels))
    if level == cfg.level and levels == cfg.levels:
        return cfg
    return cfg.model_copy(update={"level": level, "levels": levels})


def suggested_level(tool: Any, default: int, url: str | None = None) -> tuple[str, int]:
    """(hint, level) from a tool's MCP annotations: destructive → L5, read-only → at most L1, else the default.
    On Crisp's official server, the guard can raise it (`guarded`)."""
    if is_destructive(tool):
        return "destructive", 5
    if hint(tool, "readOnly"):
        return "read-only", guarded(url, tool.name, min(default, 1))
    return "", guarded(url, tool.name, default)


def tool_infos(tools: list[Any], default: int, url: str | None = None) -> list[ToolInfo]:
    out = []
    for t in tools:
        hint, level = suggested_level(t, default, url)
        out.append(ToolInfo(name=t.name, description=(getattr(t, "description", None) or "").strip()[:300], hint=hint,
                            suggested=level))
    return out


def set_by_hand(stored: dict[str, Any], tools: list[ToolInfo]) -> set[str]:
    """The tools whose level a person chose one by one. A server saved before that was kept: the ones whose level is not
    what their hints suggest."""
    if stored.get("by_hand") is not None:
        return set(stored["by_hand"])
    levels = stored.get("levels") or {}
    return {t.name for t in tools if levels.get(t.name, t.suggested) != t.suggested}


async def probe(cfg: McpServerConfig, timeout: float = 20.0) -> list[Any]:
    """Connect once, list the server's tools, disconnect. Raises McpStoreError with a reason to show."""
    conn = McpConnection(cfg)
    try:
        await conn.open(timeout=timeout)
        tools = list(conn.tools)
    except TimeoutError:
        raise McpStoreError(f"{cfg.url or cfg.name} didn't answer within {int(timeout)} seconds") from None
    except Exception as e:  # noqa: BLE001  (any failure to connect is shown to the admin)
        cause = e.__cause__ or e
        raise McpStoreError(f"couldn't list its tools: {type(cause).__name__}: {str(cause)[:200]}") from None
    finally:
        await conn.close()
    names = [t.name for t in tools]
    twice = sorted({n for n in names if names.count(n) > 1})
    if twice:  # one name is one level: with two, nobody could say which of them it is for
        raise McpStoreError(f"it lists more than one tool named {', '.join(twice[:3])}, so Athena can't tell them apart")
    return tools


class McpStore:
    def __init__(self, db: Database, box: SecretBox, org_id: str):
        self.db = db
        self.box = box
        self.org_id = org_id
        # The role a person acts with right now (identity.actor_role); set by Athena, which knows people. A store used on
        # its own (no Athena) has only its caller to answer to.
        self.role_of: Callable[[str], str | None] = lambda by: "admin"

    # ----- rows -------------------------------------------------------------------------

    def _rows(self) -> list[dict[str, Any]]:
        return list(self.db.kv_get("mcp", "servers", []) or [])

    def _save(self, rows: list[dict[str, Any]]) -> None:
        self.db.kv_set("mcp", "servers", rows)

    def list(self) -> list[dict[str, Any]]:
        """The stored servers as the page shows them: never a header's value."""
        out = []
        for r in self._rows():
            level, levels = _guard_levels(r["url"], r.get("level", 3), r.get("allow"), dict(r.get("levels") or {}))
            out.append({"name": r["name"], "url": r["url"], "headers": sorted(r.get("headers") or {}), "level": level,
                        "allow": r.get("allow"), "levels": levels, "origins": r.get("origins"), "by_hand": r.get("by_hand"),
                        "added_by": r.get("added_by"), "added_at": r.get("added_at")})
        return out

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
            # Read back through the guard: a level saved before it existed, or edited in the database, can't lower it.
            out.append(guard_config(McpServerConfig(name=r["name"], url=r["url"], headers=headers, level=r.get("level", 3),
                                                    allow=r.get("allow"), levels=dict(r.get("levels") or {}),
                                                    origins=r.get("origins"))))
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

    def _may_level(self, before: McpServerConfig | None, after: McpServerConfig, tools: list[ToolInfo] | None, by: str) -> None:
        """Only an Admin or a Lead leaves a destructive tool below the level it had (tool_levels.py). A server that listed
        nothing counts as one whose tools nobody has seen."""
        if may_lower(self.role_of(by)):
            return
        if why := refusal(before, after, {t.name: t.hint == "destructive" for t in tools} if tools else None):
            raise McpStoreError(why)

    def add(self, cfg: McpServerConfig, *, by: str, taken: set[str], tools: list[ToolInfo] | None = None,
            by_hand: list[str] | None = None, lost_reviewer: list[str] | None = None) -> None:
        """`tools`: what the server offers, with each tool's hint; left out, any of them could be destructive.
        `by_hand`: the tools whose level was chosen one by one. `lost_reviewer`: the ones now approved by fewer people
        than their hints suggest, for the audit log."""
        self.check(name=cfg.name, url=cfg.url or "", level=cfg.level, taken=taken)
        cfg = guard_config(cfg)
        self._may_level(None, cfg, tools, by)
        rows = self._rows()
        remember(*cfg.headers.values())
        rows.append({"name": cfg.name, "url": cfg.url, "headers": {k: self.box.encrypt(v) for k, v in cfg.headers.items()},
                     "level": cfg.level, "allow": cfg.allow, "levels": dict(cfg.levels), "by_hand": by_hand, "added_by": by,
                     "added_at": now().isoformat() + "Z"})
        self._save(rows)
        self.db.audit(self.org_id, by, "mcp.server_added", server=cfg.name, url=cfg.url, level=cfg.level,
                      tools=None if cfg.allow is None else len(cfg.allow), headers=sorted(cfg.headers),
                      levels=dict(cfg.levels), lost_reviewer=lost_reviewer or [])

    def set_tools(self, name: str, *, allow: list[str] | None, levels: dict[str, int], by: str,
                  origins: list[str] | None | object = ..., tools: list[ToolInfo] | None = None,
                  by_hand: list[str] | None = None, lost_reviewer: list[str] | None = None, level: int | None = None) -> None:
        """`origins`: the runs offered this server's tools (None: every run). `level`: the server's default, for tools with
        no level of their own. Left out, each stays as it was. `tools`: what the server offers, as for add.
        `by_hand` and `lost_reviewer`: as in `add`; the audit log also gets each level that changed, from and to."""
        if any(v not in LEVELS for v in [*levels.values(), *([] if level is None else [level])]):
            raise McpStoreError("a level is L0 to L5")
        if origins is not ... and origins is not None and not set(origins) <= set(ORIGIN_CHOICES):  # type: ignore[arg-type]
            raise McpStoreError("those aren't runs Athena knows")
        rows = self._rows()
        row = next((r for r in rows if r["name"] == name), None)
        if row is None:
            raise McpStoreError(f"no MCP server named {name} was added here")
        before, was = dict(row.get("levels") or {}), row.get("level", 3)
        saved = guard_config(McpServerConfig(name=name, url=row["url"], level=was, allow=row.get("allow"), levels=before))
        level, levels = _guard_levels(row["url"], was if level is None else level, allow, dict(levels))
        self._may_level(saved, saved.model_copy(update={"level": level, "allow": allow, "levels": levels}), tools, by)
        row["level"], row["allow"], row["levels"] = level, allow, levels
        if by_hand is not None:
            row["by_hand"] = sorted(by_hand)
        if origins is not ...:
            row["origins"] = None if origins is None else sorted(origins)  # type: ignore[arg-type]
        self._save(rows)
        self.db.audit(self.org_id, by, "mcp.tools_changed", server=name, allowed=None if allow is None else sorted(allow),
                      levels=dict(levels), origins=row.get("origins"), lost_reviewer=lost_reviewer or [],
                      default_level=[was, row["level"]] if row["level"] != was else None,
                      changed={t: [before.get(t, was), v] for t, v in sorted(levels.items()) if v != before.get(t, was)})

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
        tools = [ToolInfo(**{**vars(t), "suggested": guarded(cfg.url, t.name, t.suggested)}) for t in tools]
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
    cfg = guard_config(cfg)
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
    conn.cfg = guard_config(cfg)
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
