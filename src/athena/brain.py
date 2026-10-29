"""Athena's reasoning loop on Claude: one agent, every hat, tools gated by policy."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import anthropic

from .db import AgentRun, now
from .tooling import Tool, ToolContext

if TYPE_CHECKING:
    from .config import Config
    from .tools import PermissionFn, Toolbox

log = logging.getLogger("athena.brain")

SKILLS_DIR = Path(__file__).parent / "skills"
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class Listener(Protocol):
    async def thought(self, text: str) -> None: ...
    async def text(self, text: str) -> None: ...
    async def tool_start(self, call_id: str, tool: Tool | None, name: str, tool_input: dict[str, Any]) -> None: ...
    async def tool_end(self, call_id: str, name: str, output: str, is_error: bool) -> None: ...


class NullListener:
    async def thought(self, text: str) -> None:
        return None

    async def text(self, text: str) -> None:
        return None

    async def tool_start(self, call_id: str, tool: Tool | None, name: str, tool_input: dict[str, Any]) -> None:
        return None

    async def tool_end(self, call_id: str, name: str, output: str, is_error: bool) -> None:
        return None


@dataclass
class RunResult:
    text: str
    stop_reason: str  # end_turn | max_tokens | max_turn_requests | refusal | cancelled | error
    messages: list[Any] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    tool_calls: int = 0
    queued_drafts: list[str] = field(default_factory=list)


class BrainUnavailable(RuntimeError):
    pass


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
        self._client = client
        self._client_error: str | None = None

    @property
    def client(self) -> Any:
        if self._client is None and self._client_error is None:
            try:
                client = anthropic.AsyncAnthropic()
                # The SDK builds a client without credentials and only fails at request time; check up front.
                if not (client.api_key or client.auth_token or getattr(client, "credentials", None)):
                    raise BrainUnavailable("no Claude credentials: set ANTHROPIC_API_KEY or run `ant auth login`")
                self._client = client
            except Exception as e:  # supervisor-only mode
                self._client_error = str(e)
        if self._client is None:
            raise BrainUnavailable(self._client_error or "no Claude client")
        return self._client

    @property
    def available(self) -> bool:
        try:
            _ = self.client
            return True
        except BrainUnavailable:
            return False

    async def run(
        self,
        task: str | list[dict[str, Any]],
        *,
        ctx: ToolContext,
        history: list[Any] | None = None,
        listener: Listener | None = None,
        permission: PermissionFn | None = None,
        cancel: asyncio.Event | None = None,
        extra_tools: list[Tool] | None = None,
    ) -> RunResult:
        listener = listener or NullListener()
        cfg = self.config.model
        messages: list[Any] = list(history or [])
        messages.append({"role": "user", "content": task})
        result = RunResult(text="", stop_reason="end_turn", messages=messages)
        run = AgentRun(case_id=ctx.case_id, incident_id=ctx.incident_id, origin=ctx.origin,
                       task=task if isinstance(task, str) else str(task)[:4000])
        with self.db.session() as s:
            s.add(run)
        ctx.run_id = run.id

        tools = self.toolbox.definitions(extra_tools)
        request: dict[str, Any] = {
            "model": cfg.name,
            "max_tokens": cfg.max_tokens,
            "system": [{"type": "text", "text": self.system_prompt}],
            "tools": tools,
            "thinking": {"type": "adaptive", "display": "summarized" if cfg.show_thinking else "omitted"},
            "output_config": {"effort": cfg.effort},
            "cache_control": {"type": "ephemeral"},
        }
        if cfg.fallbacks:
            request["betas"] = [FALLBACK_BETA]
            request["fallbacks"] = "default"

        try:
            for _ in range(cfg.max_turns):
                if cancel is not None and cancel.is_set():
                    result.stop_reason = "cancelled"
                    break
                response = await self._create(request | {"messages": messages}, cancel)
                if response is None:
                    result.stop_reason = "cancelled"
                    break
                result.input_tokens += (response.usage.input_tokens or 0) + (getattr(response.usage, "cache_read_input_tokens", 0) or 0)
                result.output_tokens += response.usage.output_tokens or 0
                messages.append({"role": "assistant", "content": response.content})  # full blocks, append-only

                texts = []
                for block in response.content:
                    if block.type == "thinking" and getattr(block, "thinking", ""):
                        await listener.thought(block.thinking)
                    elif block.type == "text" and block.text:
                        texts.append(block.text)
                        await listener.text(block.text)
                if texts:
                    result.text = "\n".join(texts)

                if response.stop_reason == "pause_turn":
                    continue
                if response.stop_reason in ("refusal", "max_tokens"):
                    result.stop_reason = response.stop_reason
                    break
                tool_uses = [b for b in response.content if b.type == "tool_use"]
                if not tool_uses:
                    result.stop_reason = "end_turn"
                    break

                results = []
                for tu in tool_uses:  # sequential: tools touch the same case state
                    tool = self.toolbox.tools.get(tu.name) or next((t for t in extra_tools or [] if t.name == tu.name), None)
                    tool_input = tu.input if isinstance(tu.input, dict) else {}
                    await listener.tool_start(tu.id, tool, tu.name, tool_input)
                    outcome = await self.toolbox.call(tu.name, tool_input, ctx, permission=permission, extra=extra_tools)
                    result.tool_calls += 1
                    if outcome.queued_draft:
                        result.queued_drafts.append(outcome.queued_draft)
                    await listener.tool_end(tu.id, tu.name, outcome.content, outcome.is_error)
                    tool_result: dict[str, Any] = {"type": "tool_result", "tool_use_id": tu.id, "content": outcome.content}
                    if outcome.is_error:
                        tool_result["is_error"] = True
                    results.append(tool_result)
                messages.append({"role": "user", "content": results})  # all results in one message
            else:
                result.stop_reason = "max_turn_requests"
        except anthropic.AuthenticationError as e:
            self._finish(run, result, error=f"authentication failed: {e.message}")
            self._client, self._client_error = None, "Claude credentials were rejected"  # stop retrying every tick
            raise BrainUnavailable(self._client_error) from e
        except anthropic.RateLimitError:
            self._finish(run, result, error="rate limited")
            raise
        except anthropic.APIStatusError as e:
            self._finish(run, result, error=f"API {e.status_code}: {e.message}")
            raise
        except anthropic.APIConnectionError:
            self._finish(run, result, error="connection error")
            raise
        except BaseException as e:
            self._finish(run, result, error=f"{type(e).__name__}: {e}"[:500])
            raise
        self._finish(run, result)
        return result

    async def _create(self, request: dict[str, Any], cancel: asyncio.Event | None) -> Any:
        call = asyncio.ensure_future(self.client.beta.messages.create(**request))
        if cancel is None:
            return await call
        waiter = asyncio.ensure_future(cancel.wait())
        done, _ = await asyncio.wait({call, waiter}, return_when=asyncio.FIRST_COMPLETED)
        if call in done:
            waiter.cancel()
            return call.result()
        call.cancel()
        return None

    def _finish(self, run: AgentRun, result: RunResult, error: str = "") -> None:
        with self.db.session() as s:
            r = s.get(AgentRun, run.id)
            r.finished_at = now()
            r.stop_reason = "error" if error else result.stop_reason
            r.input_tokens, r.output_tokens, r.tool_calls, r.error = result.input_tokens, result.output_tokens, result.tool_calls, error
