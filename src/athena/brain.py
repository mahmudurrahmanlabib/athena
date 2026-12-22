"""Athena's brain: one agent, every hat. The model behind it is a pluggable provider."""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import ai_connections as personal_ai
from . import ledger, model_health
from .db import AgentRun, now
from .providers import BrainUnavailable, Listener, NullListener, Provider, RunRequest, RunResult, make_provider
from .redact import redact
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
    if config.feature("customer_technical_level"):  # its rules join the customer-care hat; off, the hat reads as before
        care = next(i for i, p in enumerate(hats, start=2) if p.name == "hat-03-customer-care.md")
        parts[care] = parts[care].rstrip("\n") + "\n\n" + (SKILLS_DIR / "customer-technical-level.md").read_text()
    # Without organization_name Athena names no company, so it never invents one or repeats a placeholder.
    lines = [f"You work for {config.organization_name}."] if config.organization_name else []
    # A case on a helpdesk that adds its own signature says so in its <product_voice> block (product_voice.py), and
    # that rule wins: this line must not read as an instruction to sign there too.
    lines.append(f"Sign customer messages as \"{config.policy.team_name}\", unless the case's sign-off rule says otherwise. "
                 "Where it says the helpdesk adds its own signature, end with the closing line only and write no name.")
    if config.products:
        lines.append(f"Supported products: {', '.join(config.products)}.")
    parts.append(("# Organization" if config.organization_name else "# Your team") + "\n\n" + " ".join(lines))
    return "\n\n".join(parts)


class Brain:
    """Every model Athena may use (`model` plus `models` in athena.yaml), each with its own provider, and each person's
    own AI (ai_connections.py: `personal:claude-code`, `personal:codex`) when an Admin allows it.

    The proactive loop uses the team's models, except in Background mode "Each owner's own AI". Chat clients may pick
    another one per conversation; a person's own AI runs only with that person's own sign-in (`run_env`): their chats
    (Athena.ask), a draft they start, and in that mode background drafts for tickets they own while their switch is on
    (Athena.draft_for).
    A person's chat in the chat app offers only their own AI (`menu(personal=True, team=False)`, acp/server.py).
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
        if personal_ai.is_personal(mid):
            return self._personal(mid)
        if mid not in self.choices:
            raise KeyError(f"unknown model '{mid}'. Choose one of: {', '.join(self.choices)}")
        provider = self._providers.get(mid)
        if provider is None:
            cfg = self.config.model_copy(update={"model": self.choices[mid]})
            provider = make_provider(cfg, self.toolbox, self.system_prompt, client=self._client if mid == self.default_id else None)
            self._providers[mid] = provider
        return provider

    def _personal(self, mid: str) -> Provider:
        """The CLI provider people's own AI runs on: one per CLI, with no sign-in of its own (each run brings one)."""
        provider = self._providers.get(mid)
        if provider is None:
            name = personal_ai.provider_of(mid) or ""
            model = self.config.model.model_copy(update={
                "id": mid, "label": personal_ai.label_for(name), "provider": name, "name": None, "base_url": None,
                "api_key_env": None, "cli_path": personal_ai.BINARIES[name]})
            provider = make_provider(self.config.model_copy(update={"model": model}), self.toolbox, self.system_prompt)
            provider.personal = True  # type: ignore[attr-defined]
            provider.locate = lambda: personal_ai.binary(self.config, name)  # type: ignore[attr-defined]
            self._providers[mid] = provider
        return provider

    def knows(self, model_id: str) -> bool:
        """A model a chat may pick: one of the team's, or a person's own AI while an Admin allows it."""
        if personal_ai.is_personal(model_id):
            return personal_ai.provider_of(model_id) in personal_ai.allowed(self.db)
        return model_id in self.choices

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
        if personal_ai.is_personal(mid):
            return personal_ai.label_for(personal_ai.provider_of(mid) or "")
        return self.choices[mid].label or self.describe(mid)

    def menu(self, *, personal: bool = False, team: bool = True) -> list[dict[str, Any]]:
        """The team's models (`team`), for chat clients and the dashboard; then each person's own AI an Admin allows
        (`personal`)."""
        out = []
        for mid, m in self.choices.items() if team else ():
            p = self.provider_for(mid)
            out.append({"id": mid, "label": self.label(mid), "provider": m.provider, "name": p.model,
                        "available": p.available, "reason": p.unavailable_reason, "default": mid == self.default_id,
                        "approvals_in_chat": p.supports_permission, "personal": False})
        for name in personal_ai.allowed(self.db) if personal else []:
            mid = personal_ai.model_id_for(name)
            p = self.provider_for(mid)
            out.append({"id": mid, "label": self.label(mid), "provider": name, "name": None, "available": p.available,
                        "reason": p.unavailable_reason, "default": False, "approvals_in_chat": p.supports_permission,
                        "personal": True})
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
        run_env: dict[str, str | None] | None = None,
    ) -> RunResult:
        """`run_env` is a person's own sign-in (ai_connections.run_env) for a run on their own AI. Without it a
        personal model refuses to run. Only that person's work passes one: their chats, a draft they start, and, in
        Background mode "Each owner's own AI", background drafts for tickets they own while their switch is on."""
        provider = self.provider_for(model_id)
        own = personal_ai.is_personal(model_id)
        if own and run_env is None:
            raise BrainUnavailable("a person's own AI runs only with that person's own sign-in")
        if not own:
            run_env = None  # a team model never gets a person's sign-in
        result = RunResult(text="", stop_reason="end_turn", messages=list(history or []))
        # A person's own AI is recorded by its id (personal:…): their plan pays for it, not the team's budget.
        clean = redact(task)  # the stored task too: it holds case text and open drafts, which can carry a token
        run = AgentRun(case_id=ctx.case_id, incident_id=ctx.incident_id, origin=ctx.origin, task=clean[:4000],
                       model=(model_id if own else provider.describe())[:160])
        with self.db.session() as s:
            s.add(run)
        ctx.run_id = run.id
        req = RunRequest(task=clean, ctx=ctx, history=list(history or []), listener=listener or NullListener(),
                         permission=permission if provider.supports_permission else None,
                         cancel=cancel, extra_tools=extra_tools, env=run_env, ledger=ledger.ledger_for(self.db, self.config, asker=ledger.asker_of(ctx)))
        started = time.monotonic()
        try:
            await provider.run(req, result)
        except BrainUnavailable as e:
            self._finish(run, result, error=f"{type(e).__name__}: {e}"[:500])
            self._note_run(provider, req, result, started, "error")
            if not own:  # the team's model can't be reached: /healthz and the console say so (model_health.py)
                model_health.note_run(self.db, provider.describe(), str(e))
            raise
        except BaseException as e:
            self._finish(run, result, error=f"{type(e).__name__}: {e}"[:500])
            self._note_run(provider, req, result, started, "cancelled" if isinstance(e, asyncio.CancelledError) else "error")
            raise
        finally:  # however it ended, the run's own browser page closes (browser.py)
            browser = getattr(self.toolbox.athena, "browser", None)
            if browser is not None:
                await browser.finish(run.id)
        self._finish(run, result)
        self._note_run(provider, req, result, started, "cancelled" if result.stop_reason == "cancelled" else "ok")
        if not own:
            model_health.note_run(self.db, provider.describe(), None)
        return result

    def _note_run(self, provider: Provider, req: RunRequest, result: RunResult, started: float, outcome: str) -> None:
        """A CLI model (Claude Code, Codex, Antigravity) can't show Athena its calls: the whole run is one ledger row,
        unpriced (the CLI's own sign-in pays for it). API providers wrote their own rows per call."""
        if req.ledger is None or provider.ledgers_calls or provider.name == "none":
            return
        provider.note_call(req, started=started, input_tokens=result.input_tokens, output_tokens=result.output_tokens,
                           outcome=outcome, cost_usd=0.0 if getattr(provider, "personal", False) else None)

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
