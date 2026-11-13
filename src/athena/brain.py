"""Athena's brain: one agent, every hat. The model behind it is a pluggable provider."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .db import AgentRun, now
from .providers import BrainUnavailable, Listener, NullListener, Provider, RunRequest, RunResult, make_provider
from .tooling import Tool, ToolContext

if TYPE_CHECKING:
    from .config import Config, ModelConfig
    from .tools import PermissionFn, Toolbox

log = logging.getLogger("athena.brain")

SKILLS_DIR = Path(__file__).parent / "skills"

__all__ = ["Brain", "BrainUnavailable", "Listener", "NullListener", "RunResult", "history_text", "load_system_prompt"]


def load_system_prompt(config: Config) -> str:
    parts = [(SKILLS_DIR / "athena.md").read_text()]
    hats = sorted(p for p in SKILLS_DIR.glob("hat-*.md"))
    parts.append("# Your hats\n\nYou are one agent doing every support role. Put on whichever hats a task needs.")
    parts += [p.read_text() for p in hats]
    # Without organization_name Athena names no company, so it never invents one or repeats a placeholder.
    lines = [f"You work for {config.organization_name}."] if config.organization_name else []
    lines.append(f"Sign customer messages as \"{config.policy.team_name}\".")
    if config.products:
        lines.append(f"Supported products: {', '.join(config.products)}.")
    parts.append(("# Organization" if config.organization_name else "# Your team") + "\n\n" + " ".join(lines))
    return "\n\n".join(parts)


class Brain:
    """Every model Athena may use (`model` plus `models` in athena.yaml), each with its own provider.

    The proactive loop always uses the default model. Chat clients may pick another one per conversation.
    """

    def __init__(self, config: Config, toolbox: Toolbox, db: Any, client: Any | None = None):
        self.config = config
        self.toolbox = toolbox
        self.db = db
        self.system_prompt = load_system_prompt(config)
        self.choices: dict[str, ModelConfig] = {m.id: m for m in config.model_choices()}
        self.default_id = config.model.id
        self._client = client  # an injected Anthropic client (tests) is for the default model only
        self._providers: dict[str, Provider] = {}
        self.provider = self.provider_for(self.default_id)

    def provider_for(self, model_id: str | None = None) -> Provider:
        mid = model_id or self.default_id
        if mid not in self.choices:
            raise KeyError(f"unknown model '{mid}'. Choose one of: {', '.join(self.choices)}")
        provider = self._providers.get(mid)
        if provider is None:
            cfg = self.config.model_copy(update={"model": self.choices[mid]})
            provider = make_provider(cfg, self.toolbox, self.system_prompt, client=self._client if mid == self.default_id else None)
            self._providers[mid] = provider
        return provider

    @property
    def available(self) -> bool:
        return self.provider.available

    @property
    def supports_permission(self) -> bool:
        return self.provider.supports_permission

    def describe(self, model_id: str | None = None) -> str:
        return self.provider_for(model_id).describe()

    def label(self, model_id: str | None = None) -> str:
        mid = model_id or self.default_id
        return self.choices[mid].label or self.describe(mid)

    def menu(self) -> list[dict[str, Any]]:
        """Every model, for chat clients and the dashboard."""
        out = []
        for mid, m in self.choices.items():
            p = self.provider_for(mid)
            out.append({"id": mid, "label": self.label(mid), "provider": m.provider, "name": p.model,
                        "available": p.available, "reason": p.unavailable_reason, "default": mid == self.default_id,
                        "approvals_in_chat": p.supports_permission})
        return out

    def seal(self, messages: list[Any], model_id: str | None = None) -> list[Any]:
        return self.provider_for(model_id).seal(messages)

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
        model_id: str | None = None,
    ) -> RunResult:
        provider = self.provider_for(model_id)
        result = RunResult(text="", stop_reason="end_turn", messages=list(history or []))
        run = AgentRun(case_id=ctx.case_id, incident_id=ctx.incident_id, origin=ctx.origin, task=task[:4000],
                       model=provider.describe()[:160])
        with self.db.session() as s:
            s.add(run)
        ctx.run_id = run.id
        req = RunRequest(task=task, ctx=ctx, history=list(history or []), listener=listener or NullListener(),
                         permission=permission if provider.supports_permission else None,
                         cancel=cancel, extra_tools=extra_tools)
        try:
            await provider.run(req, result)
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


def history_text(messages: list[Any]) -> list[tuple[str, str]]:
    """(role, text) for the user and assistant turns of a conversation in any provider's format.

    Tool calls and their results are left out. Used to carry a conversation over to another model.
    """
    out: list[tuple[str, str]] = []
    for m in messages:
        if hasattr(m, "model_dump"):
            m = m.model_dump()
        if not isinstance(m, dict) or m.get("role") not in ("user", "assistant"):
            continue
        content = m.get("content", m.get("text"))
        if isinstance(content, list):
            parts = []
            for block in content:  # dicts, or SDK block objects (Anthropic keeps the response's own)
                kind = block.get("type") if isinstance(block, dict) else getattr(block, "type", None)
                body = block.get("text") if isinstance(block, dict) else getattr(block, "text", None)
                if kind == "text" and isinstance(body, str) and body:
                    parts.append(body)
            content = "\n".join(parts)
        if isinstance(content, str) and content.strip():
            out.append((m["role"], content.strip()))
    return out
