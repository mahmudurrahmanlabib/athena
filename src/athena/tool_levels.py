"""Who may lower the approval level of a destructive tool, or cut how many people approve an L5 action: Admins, Leads and
the operator (owner decisions 2026-12-23).

An Admin can give the `settings` permission to Engineers and Viewers. Without this rule they could take a tool that
deletes things from L5 to no approval at all. A Lead still needs `settings`, as before. Raising a level, turning a tool
off, and a tool that isn't destructive are nobody's concern here. A product's own levels are stricter: whoever holds
`products` raises any of them, and only Admins and Leads lower one.

Every way of saving asks this module:
- Setup → Tools & MCP (mcp_store.McpStore.add and set_tools);
- Settings → Configuration, chat and Team AI (config_layer.ConfigLayer.check, through `config_refusal`);
- a product's own level (automation/levels.py ActionLevels.set).

A tool is destructive when its server says so (connectors/mcp.py `is_destructive`). While Athena hasn't seen a server's
tools, any of them could be, so each one counts. The number of L5 approvers counts with no such tool at all: L5 covers
built-in actions too.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

from sqlalchemy import select

from .config import Config, McpServerConfig
from .connectors.mcp import is_destructive, tool_name
from .policy import Level, Policy

if TYPE_CHECKING:
    from .runtime import Athena

MAY_LOWER = ("admin", "lead")
LOWER_WORDS = "Only Admins and Leads lower the approval level of a destructive tool"
LOWER_PRODUCT_WORDS = "Only Admins and Leads lower a product's approval level"
FEWER_WORDS = "Only Admins and Leads reduce how many people approve an L5 action"
REST = None  # the tools nobody named, on a server that allows them all: no tool can have this name, as "*" could


def may_lower(role: str | None) -> bool:
    """`role` as identity.actor_role gives it: the operator (CLI, athena.yaml) counts as an Admin."""
    return role in MAY_LOWER


def same_server(a: McpServerConfig, b: McpServerConfig) -> bool:
    """Whether both reach the same tools: another address or program behind a name is another server."""
    return (a.url, a.command, a.args) == (b.url, b.command, b.args)


def refusal(before: McpServerConfig | None, after: McpServerConfig, tools: Mapping[str, bool] | None) -> str | None:
    """Why someone who may not lower a destructive tool can't leave a server like this, or None. `tools`: its tools, by
    name, and whether each is destructive; None while Athena hasn't seen them.

    A tool that is off with no level of its own has none to keep, so it starts at L5, like one on a new server. One that
    is off keeps its level, or turning it off, lowering it and turning it on again would get around this."""
    if before is not None and not same_server(before, after):
        before = None
    names: set[str | None] = {*(tools or {}), *after.levels, *(after.allow or [])}
    if tools is None:
        names |= set(before.levels) if before is not None else set()  # a level left out falls back to the default
        if after.allow is None:
            names.add(REST)
    for name in sorted(names, key=str):
        if tools is not None and name is not None and not tools.get(name, True):
            continue
        if not _on(after, name) and name not in after.levels:
            continue
        if _level(after, name) < _had(before, name):
            if tools is None:
                return (f"{LOWER_WORDS}, and Athena hasn't seen which tools on {after.name} are. "
                        "Setup → Tools & MCP lists a server's tools before it's added")
            return f"{LOWER_WORDS} ({name} on {after.name})"
    return None


def _on(cfg: McpServerConfig, name: str | None) -> bool:
    return cfg.allow is None or name in cfg.allow


def _level(cfg: McpServerConfig, name: str | None) -> int:
    return cfg.level if name is None else cfg.levels.get(name, cfg.level)


def _had(before: McpServerConfig | None, name: str | None) -> int:
    """The level this tool has to keep, also while it is off."""
    if before is None or (name not in before.levels and not _on(before, name)):
        return int(Level.RESTRICTED)
    return min(_level(before, name), int(Level.RESTRICTED))


def seen_tools(athena: Athena, cfg: McpServerConfig) -> dict[str, bool] | None:
    """The tools of this server and whether each is destructive, from the connection Athena has to it; None without one,
    or when it listed nothing."""
    conn = next((c for c in athena.mcp.connections if c.cfg.name == cfg.name and same_server(c.cfg, cfg)), None)
    return None if conn is None or not conn.tools else {t.name: is_destructive(t) for t in conn.tools}


def config_refusal(athena: Athena, before: Config, after: Config) -> str | None:
    """Why someone who may not lower a destructive tool, or have fewer people approve an L5 action, can't change the
    settings like this, or None."""
    then, now = _servers(athena, before), _servers(athena, after)
    for name, cfg in now.items():
        if why := refusal(then.get(name), cfg, seen_tools(athena, cfg)):
            return why
    if after.acp_client_mcp_level < min(before.acp_client_mcp_level, int(Level.RESTRICTED)):
        return f"{LOWER_WORDS}, and a chat client's MCP servers may have some (acp_client_mcp_level)"
    return (_line_refusal(athena, before, after) or _product_refusal(athena, before, after)
            or _approvers_refusal(athena, before, after))


def _servers(athena: Athena, cfg: Config) -> dict[str, McpServerConfig]:
    """The servers Athena would run with these settings. One in the settings takes the place of one added in Setup under
    the same name (setup.Setup.apply), so adding or removing it changes that one's levels too."""
    stored = athena.setup.mcp.configs() if athena.setup is not None else []
    return {m.name: m for m in [*stored, *cfg.mcp_servers]}


def _line_refusal(athena: Athena, before: Config, after: Config) -> str | None:
    """Moving the line that says which levels wait for a person takes the approval away without touching a level. The
    line moves at once, while servers' levels wait for a restart, so the levels that run now count as well as the saved
    ones. So do those of a tool that is off, which it is turned on again with, and a product's own. L5 always counts:
    that is where a destructive tool starts."""
    was, will = Policy(before), Policy(after)
    running = athena.config
    levels = {int(Level.RESTRICTED)}
    for cfg, servers in ((before, _servers(athena, before)), (after, _servers(athena, after)),
                         (running, _servers(athena, running))):
        levels |= {cfg.acp_client_mcp_level, *_product_levels(athena, cfg, servers).values()}
        for server in servers.values():
            tools = seen_tools(athena, server)
            names = {REST, *server.levels, *(server.allow or [])} if tools is None else {n for n, bad in tools.items() if bad}
            levels |= {_had(server, n) for n in names}
    freed = sorted(n for n in levels if was.needs_human(n) and not will.needs_human(n))
    return f"{LOWER_WORDS}, and one at L{freed[0]} would stop waiting for a person" if freed else None


def _approvers_refusal(athena: Athena, before: Config, after: Config) -> str | None:
    """Fewer people approving an L5 action, by the number that applies rather than by the setting: unset, it follows
    features.pager (Policy.approvals_required). The number changes at once and the pager at the next start, so both are
    counted: with the saved pager, and with the one that runs until then."""
    def number(cfg: Config) -> int:
        return Policy(cfg).approvals_required(int(Level.RESTRICTED))

    if (now := number(after)) < (was := number(before)):
        return f"{FEWER_WORDS}, and this would take it from {was} to {now}"
    running = {"features": athena.config.features}
    if (now := number(after.model_copy(update=running))) < (was := number(before.model_copy(update=running))):
        return f"{FEWER_WORDS}, and until Athena restarts this would take it from {was} to {now}"
    return None


def _product_refusal(athena: Athena, before: Config, after: Config) -> str | None:
    """Switching per-product levels off drops the ones that raise a destructive tool; on, it brings back any that lower
    one. So does moving the approval line, which holds a product's lower level up (Policy.floor). The line moves at once,
    the feature and the servers at the next start, so both are counted: the saved ones, and those that run until then."""
    running = {"features": athena.config.features, "mcp_servers": athena.config.mcp_servers}
    for was, will, when in ((before, after, ""),
                            (before.model_copy(update=running), after.model_copy(update=running), " until Athena restarts")):
        then = _product_levels(athena, was, _servers(athena, was))
        for key, level in _product_levels(athena, will, _servers(athena, will)).items():
            if level < then.get(key, level):
                return f"{LOWER_WORDS}, and {key[1]} would go from L{then[key]} to L{level} for a product{when}"
    return None


def _product_levels(athena: Athena, cfg: Config, servers: dict[str, McpServerConfig]) -> dict[tuple[str, str], int]:
    """The level each destructive tool with a level of its own for a product runs at there, by product and tool. A tool
    that is off, or on a server Athena isn't connected to, counts too: it comes back with that level."""
    from .db_automation import ProductActionLevel

    with athena.db.session() as s:
        rows = [(r.product_id, r.action, int(r.level)) for r in s.scalars(select(ProductActionLevel))]
    out = {}
    for product_id, action, level in rows:
        default = _default_level(athena, action, servers)
        if default is not None:
            out[product_id, action] = max(level, Policy(cfg).floor(default)) if cfg.feature("product_levels") else default
    return out


def _default_level(athena: Athena, action: str, servers: dict[str, McpServerConfig]) -> int | None:
    """The level of this tool outside any product's own; None when it isn't destructive or no server has it."""
    for server in servers.values():
        tools = seen_tools(athena, server)
        if tools is not None:
            name = next((n for n, bad in tools.items() if bad and tool_name(server.name, n) == action), None)
            if name is not None:
                return _had(server, name)
        elif action.startswith(tool_name(server.name, "")):
            named = (n for n in (*server.levels, *(server.allow or [])) if tool_name(server.name, n) == action)
            return _had(server, next(named, REST))
    tool = athena.toolbox.tools.get(action)
    return int(tool.level) if tool is not None and tool.kind == "delete" and not tool.source.startswith("mcp:") else None
