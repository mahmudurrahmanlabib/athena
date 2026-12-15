"""Every set of tools that acts as one person, for one of their chat runs: their own FreeScout (freescout_people.py)
and their own Slack (slack_people.py). Each module decides for itself which runs get its tools (FreeScout: any run with
a person except background work; Slack: only their own chat in the chat app, ai_connections.CHAT_ORIGINS).

Athena.ask adds these to the run's tools; a person's own Claude Code or Codex reaches them through the run bridge
(run_bridge.py), where confirmation cards work. Close the sessions when the run ends.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any

from . import freescout_people, slack_people

if TYPE_CHECKING:
    from .runtime import Athena
    from .tooling import Tool

MODULES = (freescout_people, slack_people)


def chat_tools(athena: Athena, operator: str | None, origin: str) -> tuple[list[Tool], list[Any]]:
    """The tools that act as `operator` in this run, and the sessions they share (close_all after the run)."""
    tools: list[Tool] = []
    sessions: list[Any] = []
    for module in MODULES:
        found, session = module.chat_tools(athena, operator, origin)
        tools.extend(found)
        if session is not None:
            sessions.append(session)
    return tools, sessions


async def close_all(sessions: list[Any]) -> None:
    for session in sessions:
        with contextlib.suppress(Exception):
            await session.close()
