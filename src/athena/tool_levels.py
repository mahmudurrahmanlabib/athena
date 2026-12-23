"""Who may lower the approval level of a destructive tool: Admins, Leads and the operator (owner decision 2026-12-23).

An Admin can give the `settings` permission to Engineers and Viewers. Without this rule they could take a tool that
deletes things from L5 to no approval at all. A Lead still needs `settings`, as before. Raising a level, turning a tool
off, and a tool that isn't destructive are nobody's concern here.

Every way of saving asks this module:
- Setup → Tools & MCP (mcp_store.McpStore.add and set_tools);
- Settings → Configuration, chat and Team AI (config_layer.ConfigLayer.check, through `config_refusal`);
- a product's own level (automation/levels.py ActionLevels.set).

A tool is destructive when its server says so (connectors/mcp.py `is_destructive`). While Athena hasn't seen a server's
tools, any of them could be, so each one counts.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

from sqlalchemy import select

from .config import Config, McpServerConfig
from .connectors.mcp import is_destructive
from .policy import Level, Policy

if TYPE_CHECKING:
    from .runtime import Athena

MAY_LOWER = ("admin", "lead")
LOWER_WORDS = "Only Admins and Leads lower the approval level of a destructive tool"
ANY = "*"  # a tool of a server that allows them all, while Athena hasn't seen which it has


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
    names = {*(tools or {}), *after.levels, *(after.allow or [])}
    if tools is None and after.allow is None:
        names.add(ANY)
    for name in sorted(names):
        if tools is not None and not tools.get(name, True):
            continue
        if not _on(after, name) and name not in after.levels:
            continue
        if after.levels.get(name, after.level) < _had(before, name):
            if tools is None:
                return (f"{LOWER_WORDS}, and Athena hasn't seen which tools on {after.name} are. "
                        "Setup → Tools & MCP lists a server's tools before it's added")
            return f"{LOWER_WORDS} ({name} on {after.name})"
    return None


def _on(cfg: McpServerConfig, name: str) -> bool:
    return cfg.allow is None or name in cfg.allow


def _had(before: McpServerConfig | None, name: str) -> int:
    """The level this tool has to keep."""
    if before is None or (name not in before.levels and not _on(before, name)):
        return int(Level.RESTRICTED)
    return min(before.levels.get(name, before.level), int(Level.RESTRICTED))


def seen_tools(athena: Athena, cfg: McpServerConfig) -> dict[str, bool] | None:
    """The tools of this server and whether each is destructive, from the connection Athena has to it; None without one."""
    conn = next((c for c in athena.mcp.connections if c.cfg.name == cfg.name and same_server(c.cfg, cfg)), None)
    return None if conn is None else {t.name: is_destructive(t) for t in conn.tools}


def config_refusal(athena: Athena, before: Config, after: Config) -> str | None:
    """Why someone who may not lower a destructive tool can't change the settings like this, or None."""
    then, now = _servers(athena, before), _servers(athena, after)
    for name, cfg in now.items():
        if why := refusal(then.get(name), cfg, seen_tools(athena, cfg)):
            return why
    if after.acp_client_mcp_level < min(before.acp_client_mcp_level, int(Level.RESTRICTED)):
        return f"{LOWER_WORDS}, and a chat client's MCP servers may have some (acp_client_mcp_level)"
    return _line_refusal(athena, before, after, now) or _product_refusal(athena, before, after)


def _servers(athena: Athena, cfg: Config) -> dict[str, McpServerConfig]:
    """The servers Athena would run with these settings. One in the settings takes the place of one added in Setup under
    the same name (setup.Setup.apply), so adding or removing it changes that one's levels too."""
    stored = athena.setup.mcp.configs() if athena.setup is not None else []
    return {m.name: m for m in [*stored, *cfg.mcp_servers]}


def _line_refusal(athena: Athena, before: Config, after: Config, servers: dict[str, McpServerConfig]) -> str | None:
    """Moving the line that says which levels wait for a person takes the approval away without touching a level. L5
    always counts: that is where a destructive tool starts."""
    levels = {int(Level.RESTRICTED), after.acp_client_mcp_level}
    for cfg in servers.values():
        tools = seen_tools(athena, cfg)
        names = {ANY, *cfg.levels, *(cfg.allow or [])} if tools is None else {n for n, bad in tools.items() if bad}
        levels |= {cfg.levels.get(n, cfg.level) for n in names if _on(cfg, n)}
    was, will = Policy(before), Policy(after)
    freed = sorted(n for n in levels if was.needs_human(n) and not will.needs_human(n))
    return f"{LOWER_WORDS}, and one at L{freed[0]} would stop waiting for a person" if freed else None


def _product_refusal(athena: Athena, before: Config, after: Config) -> str | None:
    """Switching per-product levels off drops the ones that raise a destructive tool."""
    from .db_automation import ProductActionLevel

    if not before.feature("product_levels") or after.feature("product_levels"):
        return None
    with athena.db.session() as s:
        rows = [(r.action, int(r.level)) for r in s.scalars(select(ProductActionLevel))]
    for action, level in rows:
        tool = athena.toolbox.tools.get(action)
        if tool is not None and tool.kind == "delete" and level > tool.level:
            return f"{LOWER_WORDS}, and a product has {action} at L{level}"
    return None
