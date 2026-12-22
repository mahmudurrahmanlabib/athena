"""What every model provider implements, plus the tool-execution step they share."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar, Protocol, TypeVar

from ..tooling import Tool, ToolContext

if TYPE_CHECKING:
    from ..config import Config
    from ..tools import PermissionFn, Toolbox, ToolOutcome

T = TypeVar("T")

# A provider marked unavailable (a rejected key, no credits) is tried again after this long: a real failure marks it
# again, and a fixed key or a top-up starts working without a restart.
UNAVAILABLE_FOR = 300.0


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

    def note_queued_draft(self, tool_output: str) -> None:
        """A CLI model's tool answer that queued a draft ("Queued as draft drf_…; …"): keep its id, as the API runs do."""
        if "Queued as draft drf_" in tool_output:
            self.queued_drafts.append(tool_output.split("Queued as draft ")[1].split(";")[0].strip())


class BrainUnavailable(RuntimeError):
    """No usable model access (missing or rejected credentials, CLI not installed). Athena runs supervisor-only."""


class ProviderError(RuntimeError):
    pass


@dataclass
class RunRequest:
    task: str
    ctx: ToolContext
    history: list[Any]
    listener: Listener
    permission: PermissionFn | None
    cancel: asyncio.Event | None
    extra_tools: list[Tool] | None
    # A person's own AI (ai_connections.run_env): their sign-in for this one run; None removes a server variable.
    env: dict[str, str | None] | None = None
    # The model-call ledger (ledger.ledger_for): an API provider calls it once per request to the model. None: not kept.
    ledger: Callable[..., Any] | None = None


class Provider:
    name: ClassVar[str] = ""
    # In-process loops can ask an interactive operator (ACP) before gated tools; CLI providers queue drafts.
    supports_permission: ClassVar[bool] = True
    # Writes one ledger row per request to the model itself (note_call). A provider that can't see its calls (the CLIs)
    # gets one row per run from Brain.run instead.
    ledgers_calls: ClassVar[bool] = False

    def __init__(self, config: Config, toolbox: Toolbox, system_prompt: str):
        self.config = config
        self.toolbox = toolbox
        self.system_prompt = system_prompt
        self._marked: str | None = None
        self._unavailable_at = 0.0

    @property
    def model(self) -> str | None:
        return self.config.model.name

    def check(self) -> None:
        """Raise BrainUnavailable when this provider can't run. Cheap and side-effect free."""

    @property
    def available(self) -> bool:
        try:
            self.check()
            return True
        except BrainUnavailable:
            return False

    @property
    def unavailable_reason(self) -> str | None:
        try:
            self.check()
            return None
        except BrainUnavailable as e:
            return str(e)

    @property
    def _unavailable(self) -> str | None:
        """Why this provider was marked down, until UNAVAILABLE_FOR seconds have passed (then the next run tries again)."""
        if self._marked is not None and time.monotonic() - self._unavailable_at > UNAVAILABLE_FOR:
            self._marked = None
        return self._marked

    @_unavailable.setter
    def _unavailable(self, reason: str | None) -> None:
        self._marked = reason
        self._unavailable_at = time.monotonic()

    def mark_unavailable(self, reason: str) -> None:
        self._unavailable = reason

    def describe(self) -> str:
        return f"{self.name} · {self.model or 'provider default'}"

    async def run(self, req: RunRequest, result: RunResult) -> None:
        raise NotImplementedError

    def seal(self, messages: list[Any]) -> list[Any]:
        """Make a cancelled conversation valid to continue (every tool call answered)."""
        return messages

    def new_history(self) -> list[Any]:
        return []

    # ----- shared helpers -------------------------------------------------------------

    def note_call(self, req: RunRequest, *, started: float, model: str | None = None, input_tokens: int = 0,
                  output_tokens: int = 0, cache_read_tokens: int = 0, cache_write_tokens: int = 0,
                  cost_usd: float | None = None, outcome: str = "ok") -> None:
        """One request to the model, in the ledger (when the run keeps one). `input_tokens` counts every input token;
        without a cost from the reply, the price table prices them (ledger.cost_of)."""
        if req.ledger is None:
            return
        from .. import ledger

        name = model or self.model or ""
        if cost_usd is None and (input_tokens or output_tokens):
            cost_usd = ledger.cost_of(self.config, name, input_tokens=input_tokens, output_tokens=output_tokens,
                                      cache_read_tokens=cache_read_tokens, cache_write_tokens=cache_write_tokens)
        try:
            req.ledger(case_id=req.ctx.case_id, run_id=req.ctx.run_id, provider=self.name, model=name,
                       purpose=ledger.purpose_for(req.ctx), input_tokens=input_tokens, output_tokens=output_tokens,
                       cache_read_tokens=cache_read_tokens, cost_usd=cost_usd,
                       latency_ms=int((time.monotonic() - started) * 1000), outcome=outcome)
        except Exception:  # noqa: BLE001 - the ledger never costs a run
            logging.getLogger("athena.ledger").exception("the model-call ledger failed on a %s call", self.name)

    def lookup(self, name: str, extra: list[Tool] | None) -> Tool | None:
        return self.toolbox.tools.get(name) or next((t for t in extra or [] if t.name == name), None)

    async def call_tool(self, req: RunRequest, result: RunResult, call_id: str, name: str,
                        tool_input: dict[str, Any]) -> ToolOutcome:
        await req.listener.tool_start(call_id, self.lookup(name, req.extra_tools), name, tool_input)
        outcome = await self.toolbox.call(name, tool_input, req.ctx, permission=req.permission, extra=req.extra_tools)
        result.tool_calls += 1
        if outcome.queued_draft:
            result.queued_drafts.append(outcome.queued_draft)
        await req.listener.tool_end(call_id, name, outcome.content, outcome.is_error)
        return outcome


async def race(awaitable: Awaitable[T], cancel: asyncio.Event | None) -> T | None:
    """Await `awaitable` unless `cancel` fires first (then it's cancelled and None is returned)."""
    task = asyncio.ensure_future(awaitable)
    if cancel is None:
        return await task
    waiter = asyncio.ensure_future(cancel.wait())
    done, _ = await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
    if task in done:
        waiter.cancel()
        return task.result()
    task.cancel()
    return None


class NoModelProvider(Provider):
    """`model.provider: none`: no model at all. The supervisor keeps SLAs, follow-ups and reminders going."""

    name = "none"

    @property
    def model(self) -> str | None:
        return None

    def check(self) -> None:
        raise BrainUnavailable("no model is set (supervisor only)")

    def describe(self) -> str:
        return "Supervisor only"

    async def run(self, req: RunRequest, result: RunResult) -> None:
        self.check()
