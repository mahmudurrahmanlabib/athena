"""Athena's brain: one agent, every hat. The model behind it is a pluggable provider."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .db import AgentRun, now
from .providers import BrainUnavailable, Listener, NullListener, RunRequest, RunResult, make_provider
from .tooling import Tool, ToolContext

if TYPE_CHECKING:
    from .config import Config
    from .tools import PermissionFn, Toolbox

log = logging.getLogger("athena.brain")

SKILLS_DIR = Path(__file__).parent / "skills"

__all__ = ["Brain", "BrainUnavailable", "Listener", "NullListener", "RunResult", "load_system_prompt"]


def load_system_prompt(config: Config) -> str:
    parts = [(SKILLS_DIR / "athena.md").read_text()]
    hats = sorted(p for p in SKILLS_DIR.glob("hat-*.md"))
    parts.append("# Your hats\n\nYou are one agent doing every support role. Put on whichever hats a task needs.")
    parts += [p.read_text() for p in hats]
    org = (f"# Organization\n\nYou work for {config.organization_name}. Sign customer messages as "
           f"\"{config.policy.team_name}\".")
    if config.products:
        org += f" Supported products: {', '.join(config.products)}."
    parts.append(org)
    return "\n\n".join(parts)


class Brain:
    def __init__(self, config: Config, toolbox: Toolbox, db: Any, client: Any | None = None):
        self.config = config
        self.toolbox = toolbox
        self.db = db
        self.system_prompt = load_system_prompt(config)
        self.provider = make_provider(config, toolbox, self.system_prompt, client=client)

    @property
    def available(self) -> bool:
        return self.provider.available

    @property
    def supports_permission(self) -> bool:
        return self.provider.supports_permission

    def describe(self) -> str:
        return self.provider.describe()

    def seal(self, messages: list[Any]) -> list[Any]:
        return self.provider.seal(messages)

    async def run(
        self,
        task: str,
        *,
        ctx: ToolContext,
        history: list[Any] | None = None,
        listener: Listener | None = None,
        permission: PermissionFn | None = None,
        cancel: asyncio.Event | None = None,
        extra_tools: list[Tool] | None = None,
    ) -> RunResult:
        result = RunResult(text="", stop_reason="end_turn", messages=list(history or []))
        run = AgentRun(case_id=ctx.case_id, incident_id=ctx.incident_id, origin=ctx.origin, task=task[:4000])
        with self.db.session() as s:
            s.add(run)
        ctx.run_id = run.id
        req = RunRequest(task=task, ctx=ctx, history=list(history or []), listener=listener or NullListener(),
                         permission=permission if self.provider.supports_permission else None,
                         cancel=cancel, extra_tools=extra_tools)
        try:
            await self.provider.run(req, result)
        except BaseException as e:
            self._finish(run, result, error=f"{type(e).__name__}: {e}"[:500])
            raise
        self._finish(run, result)
        return result

    def _finish(self, run: AgentRun, result: RunResult, error: str = "") -> None:
        with self.db.session() as s:
            r = s.get(AgentRun, run.id)
            r.finished_at = now()
            r.stop_reason = "error" if error else result.stop_reason
            r.input_tokens, r.output_tokens, r.tool_calls, r.error = result.input_tokens, result.output_tokens, result.tool_calls, error
