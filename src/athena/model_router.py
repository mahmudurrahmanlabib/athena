"""Which named model does a job (sprint task B, issue #95): Claude Sonnet 5.5 drafts, Claude Opus 5.5 does heavy work
and deep triage. Jev judges, Claude writes, and the cheaper model goes first.

The rules are here, in code; `routing:` in athena.yaml names the two models (ids from `models:`) and the thresholds.
With `features.model_routing` off or no `routing:`, every caller gets "no choice" (model_id None) and runs on the model
it used before, so an install without the settings behaves exactly as it did.

| task                                  | model                                                                       |
|---------------------------------------|-----------------------------------------------------------------------------|
| holding, adapt                        | `routing.draft` always: a short holding reply or a verified answer reworded |
| draft, reply                          | `routing.draft`; `routing.heavy` when the case is heavy work (below)        |
| heavy, triage                         | `routing.heavy`: heavy work, and the Brain's deep triage                    |

A draft is heavy work when any of these holds: the caller or Jev asked for deep triage (`deep_triage=True`, or
`case.meta.route.model == "deep"` from jev_triage.py, or `case.meta.deep_triage` set by a person); the case is linked to
an incident (`routing.incidents`) or rated one of `routing.heavy_severities`; its thread has `routing.long_thread_messages`
customer and team messages; or its last run used `routing.many_tool_turns` tool calls (or the caller says this run
will, with `tool_turns`).

Never routed over: a person's own AI (`personal:...`) and Background's local model, which someone chose on purpose
(pass it as `current`). A routed model that can't run right now falls back to the model the caller would have used.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select

from .db import AgentRun, Case, Message

if TYPE_CHECKING:
    from .config import Config, ModelConfig
    from .runtime import Athena

# Task names callers use, and the tier each starts on. "light" tasks can become heavy from the case; "draft only" never.
TASKS: dict[str, str] = {
    "draft": "light",  # a customer-facing draft, or a run on a case that may write one (runtime.work_case, draft_for)
    "reply": "light",
    "holding": "draft only",  # a personal holding reply while nobody is on shift (task H)
    "adapt": "draft only",  # a verified knowledge answer adapted to this customer (task L)
    "heavy": "heavy",  # heavy work: an incident run, a long investigation
    "triage": "heavy",  # the Brain's deep triage, when Jev or a person asks for one (Jev's own sorting never comes here)
}

_CLAUDE = re.compile(r"claude-(opus|sonnet|haiku|fable)-(\d+)[-.](\d+)", re.IGNORECASE)


@dataclass(frozen=True)
class Choice:
    """The router's answer. Pass `model_id` straight to Brain.run (None: the model the caller would have used)."""

    model_id: str | None
    tier: str  # "default" (not routed) | "draft" | "heavy"
    label: str = ""  # "Sonnet 5.5": how drafts and cards name the model ("" when not routed)
    why: tuple[str, ...] = field(default_factory=tuple)

    @property
    def routed(self) -> bool:
        return self.tier != "default"


def active(config: Config) -> bool:
    """Whether routing is on: the flag and a `routing:` block. Either missing: every run as before."""
    return config.routing is not None and config.feature("model_routing")


def friendly(model: ModelConfig) -> str:
    """A short name people read on a draft: "Sonnet 5.5" for any Claude Sonnet 5.5 id (claude-sonnet-5-5,
    anthropic/claude-sonnet-5.5), else the model's label, name or id."""
    m = _CLAUDE.search(model.name or "")
    if m:
        return f"{m.group(1).capitalize()} {m.group(2)}.{m.group(3)}"
    return model.label or model.name or model.id


def label_of(config: Config, model_id: str | None) -> str:
    """The friendly name of one of the team's models by id (None: the main model)."""
    mid = model_id or config.model.id
    found = next((m for m in config.model_choices() if m.id == mid), None)
    return friendly(found) if found is not None else mid


def route(athena: Athena, *, task: str, case: Case | str | None = None, deep_triage: bool = False,
          tool_turns: int | None = None, current: str | None = None) -> Choice:
    """The model for one job. `task` is one of TASKS (an unknown name raises, so a typo fails loudly). `case` is the
    case row or id the job is about. `deep_triage`: Jev or a person asked for a deep look. `tool_turns`: how many tool
    calls the caller expects this job to need. `current`: the model the caller would use without routing (a person's
    own AI or Background's local model); it is kept as it is."""
    if task not in TASKS:
        raise ValueError(f"unknown routing task '{task}'. Known: {', '.join(TASKS)}")
    config = athena.config
    if not active(config) or current is not None:
        return Choice(model_id=current, tier="default")
    rules = config.routing
    assert rules is not None  # active() checked it
    why: list[str] = []
    start = TASKS[task]
    if start == "heavy":
        why.append(f"task {task}")
    elif start == "light":
        if deep_triage:
            why.append("deep triage asked")
        if tool_turns is not None and tool_turns >= rules.many_tool_turns:
            why.append(f"{tool_turns} tool turns expected")
        why += heavy_signs(athena, case)
    tier = "heavy" if why else "draft"
    mid = rules.heavy if tier == "heavy" else rules.draft
    provider = athena.brain.provider_for(mid)
    if not provider.available:
        # The named model can't run now (no key for it, marked down): the caller's own model does the job, as before.
        return Choice(model_id=None, tier="default",
                      why=(f"{mid} unavailable: {(provider.unavailable_reason or 'no model access')[:200]}",))
    model = athena.brain.choices[mid]
    if not model.name and getattr(provider, "model", None):  # no name in athena.yaml: the provider's default model
        model = model.model_copy(update={"name": provider.model})
    return Choice(model_id=mid, tier=tier, label=friendly(model), why=tuple(why))


def heavy_signs(athena: Athena, case: Case | str | None) -> list[str]:
    """Why a draft on this case is heavy work, in short phrases (empty: it isn't)."""
    if case is None:
        return []
    rules = athena.config.routing
    if rules is None:
        return []
    case_id = case if isinstance(case, str) else case.id
    why: list[str] = []
    with athena.db.session() as s:
        row = s.get(Case, case_id)
        if row is None:
            return []
        meta: dict[str, Any] = row.meta or {}
        if (meta.get("route") or {}).get("model") == "deep":
            why.append("Jev asked for a deep look")
        if meta.get("deep_triage"):
            why.append("a person asked for deep triage")
        if rules.incidents and row.incident_id:
            why.append(f"linked to incident {row.incident_id}")
        if row.severity in rules.heavy_severities:
            why.append(f"severity {row.severity}")
        messages = s.scalar(select(func.count(Message.id)).where(Message.case_id == case_id, Message.direction != "internal")) or 0
        if messages >= rules.long_thread_messages:
            why.append(f"long thread ({messages} messages)")
        # The last finished run on the case, not a claim check (verification.py runs with no tools)
        last = s.scalars(select(AgentRun.tool_calls).where(AgentRun.case_id == case_id, AgentRun.finished_at.is_not(None),
                                                           AgentRun.origin != "verify")
                         .order_by(AgentRun.started_at.desc()).limit(1)).first()
        if last is not None and last >= rules.many_tool_turns:
            why.append(f"last run used {last} tool calls")
    return why
