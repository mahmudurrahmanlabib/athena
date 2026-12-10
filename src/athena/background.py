"""Background work (PRD R17): what runs Athena's proactive work.

An Admin picks one mode (`features: {background_work: true}`; Settings → Background or /api/background):
- owner_ai: each waiting ticket is drafted on the own AI (Claude Code or Codex) of the person who owns it: its
  assignee, else the person Athena suggested for it (assign.py), else the owner of its inbox (owner_sla.inbox_owner),
  never someone whose access hides the ticket. A person's AI only ever runs with that person's own
  sign-in, only for tickets they own, only while they allow it, and never more than their daily cap (Connect your AI;
  runtime._dispatch_work, ai_connections.background_ok). Tickets nobody owns wait for a person;
- default: today's behaviour, the configured model (`model:` in athena.yaml) runs proactive work;
- supervisor_only: no model at all; the supervisor still runs SLAs, follow-ups and reminders;
- org_api_key: the configured model on the organization's own key, with a monthly budget (tokens and, given prices,
  dollars). The team hears about it at 80% and at 100%; `pause_when_over` then waits for engineers instead;
- local_model: proactive work runs on one of `models:` (a local or self-hosted model);
- wait_for_engineer: the model doesn't run; cases that need work wait as quests for the next engineer, who works them
  in their own Claude through the remote MCP server (my_queue, my_goals).
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import func, or_, select

from .db import AgentRun, Case, now

if TYPE_CHECKING:
    from .runtime import Athena

Mode = Literal["owner_ai", "default", "supervisor_only", "org_api_key", "local_model", "wait_for_engineer"]
MODES: dict[str, str] = {
    "owner_ai": "Each ticket is drafted on its owner's own AI (Claude Code or Codex); tickets whose owner has none wait for a person",
    "default": "The configured model runs proactive work (as before)",
    "supervisor_only": "No model: the supervisor keeps SLAs, follow-ups and reminders going; people do the work",
    "org_api_key": "The configured model on the organization's API key, with a monthly budget",
    "local_model": "A local or self-hosted model from `models:` runs proactive work",
    "wait_for_engineer": "No model in the background: work waits as quests for the next engineer's Claude session",
}

# The modes as people see them (Setup → Connect AI and Settings → Background), in this order.
MODE_CHOICES: tuple[tuple[str, str, str], ...] = (
    ("owner_ai", "Each owner's own AI", "A waiting ticket is drafted on the AI of the person who owns it, within their daily "
                                        "limit. Nobody's plan is used for someone else's tickets."),
    ("default", "Same model", "Overnight triage and proactive drafts use Athena's model, on the same key."),
    ("org_api_key", "Org key + budget", "Athena's model on the organization's own key, with a monthly budget. "
                                        "The team hears at 80% and at 100%."),
    ("local_model", "Local model", "A local model such as Ollama or vLLM does the overnight work. Nothing leaves your "
                                   "network."),
    ("wait_for_engineer", "Wait for a person", "No model at night. Cases that need work wait as quests for the next "
                                               "engineer who signs in with their own Claude."),
    ("supervisor_only", "Supervisor only", "No model in the background. The supervisor keeps SLAs, follow-ups and "
                                           "reminders going."),
)


class BackgroundSettings(BaseModel):
    mode: Mode = "default"
    model_id: str | None = None  # local_model: one of the ids in `models:`
    monthly_token_budget: int | None = Field(None, ge=1)  # org_api_key: input + output tokens per calendar month (UTC)
    usd_per_million_input: float | None = Field(None, ge=0)
    usd_per_million_output: float | None = Field(None, ge=0)
    monthly_usd_budget: float | None = Field(None, gt=0)
    pause_when_over: bool = False  # org_api_key: over budget, wait for engineers instead of running


class BackgroundError(Exception):
    pass


NUMBERS = ("monthly_token_budget", "usd_per_million_input", "usd_per_million_output", "monthly_usd_budget")


def form_changes(data: dict[str, str], *, full: bool) -> dict[str, Any]:
    """The background form (templates/_background.html) as changes for Background.update. The setup wizard's short
    form (full=False) sends only what the chosen mode uses; Settings → Background sends prices and a dollar budget too."""
    mode = data.get("mode") or "default"
    changes: dict[str, Any] = {"mode": mode, "pause_when_over": data.get("pause_when_over") == "on"}
    keys = NUMBERS if full else (("monthly_token_budget",) if mode == "org_api_key" else ())
    for key in keys:
        raw = (data.get(key) or "").strip().replace(",", "").replace("$", "")
        try:
            changes[key] = (int(float(raw)) if key == "monthly_token_budget" else float(raw)) if raw else None
        except ValueError:
            raise BackgroundError(f"{key.replace('_', ' ')}: {raw!r} isn't a number") from None
    if full or mode == "local_model":
        changes["model_id"] = data.get("model_id") or None
    return changes


class Background:
    def __init__(self, athena: Athena):
        self.athena = athena
        self.db = athena.db

    # ----- the setting --------------------------------------------------------------------

    def settings(self) -> BackgroundSettings:
        return BackgroundSettings.model_validate(self.db.kv_get("background", "settings", {}) or {})

    def update(self, changes: dict[str, Any], *, by: str) -> BackgroundSettings:
        current = self.settings().model_dump()
        unknown = set(changes) - set(current)
        if unknown:
            raise BackgroundError(f"unknown setting: {', '.join(sorted(unknown))}")
        try:
            new = BackgroundSettings.model_validate({**current, **changes})
        except ValidationError as e:
            first = e.errors()[0]
            raise BackgroundError(f"{'.'.join(str(x) for x in first['loc'])}: {first['msg']}") from None
        if new.mode == "local_model":
            if not new.model_id or new.model_id not in self.athena.brain.choices:
                raise BackgroundError(f"local_model needs model_id, one of: {', '.join(self.athena.brain.choices)}")
        if new.mode == "org_api_key" and not (new.monthly_token_budget or new.monthly_usd_budget):
            raise BackgroundError("org_api_key needs a monthly budget (monthly_token_budget or monthly_usd_budget)")
        if new.monthly_usd_budget and (new.usd_per_million_input is None or new.usd_per_million_output is None):
            raise BackgroundError("a dollar budget needs usd_per_million_input and usd_per_million_output")
        self.db.kv_set("background", "settings", new.model_dump())
        self.db.audit(self.athena.config.organization_id, by, "background.updated", mode=new.mode, changes=sorted(changes))
        return new

    # ----- what the proactive loop does ----------------------------------------------------

    def model_id(self) -> str | None:
        """The model proactive work runs on (None: the default model)."""
        s = self.settings()
        return s.model_id if s.mode == "local_model" else None

    async def hold(self, cases: list[Case]) -> str | None:
        """Called before the proactive loop starts runs. A reason means: don't run the model this tick. owner_ai holds
        nothing here: the loop decides per ticket whose AI may draft it."""
        s = self.settings()
        if s.mode == "supervisor_only":
            return "supervisor_only"
        if s.mode == "wait_for_engineer":
            self._wait(cases)
            return "wait_for_engineer"
        if s.mode == "org_api_key":
            over = await self.check_budget(s)
            if over and s.pause_when_over:
                self._wait(cases)
                return "over budget"
        return None

    def _wait(self, cases: list[Case]) -> None:
        self.db.kv_set("background", "waiting", [c.id for c in cases])

    def waiting(self) -> list[str]:
        """Cases waiting for a person (wait_for_engineer, or over budget), still flagged as needing work."""
        ids = list(self.db.kv_get("background", "waiting", []) or [])
        if not ids:
            return []
        with self.db.session() as s:
            live = set(s.scalars(select(Case.id).where(Case.id.in_(ids), Case.needs_attention.is_(True))))
        return [i for i in ids if i in live]

    def claimed(self, case_id: str) -> None:
        """A person worked the case in their own session: it stops waiting until new activity raises it again."""
        if self.settings().mode not in ("wait_for_engineer", "org_api_key"):
            return
        with self.db.session() as s:
            case = s.get(Case, case_id)
            if case is not None:
                case.needs_attention = False
        self.db.kv_set("background", "waiting", [i for i in self.db.kv_get("background", "waiting", []) or [] if i != case_id])

    # ----- the monthly budget ----------------------------------------------------------------

    def month_usage(self, at: datetime | None = None) -> dict[str, Any]:
        at = at or now()
        start = at.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        with self.db.session() as s:
            tin, tout, runs = s.execute(select(func.coalesce(func.sum(AgentRun.input_tokens), 0),
                                               func.coalesce(func.sum(AgentRun.output_tokens), 0), func.count())
                                        .where(AgentRun.started_at >= start, _team_runs())).one()
        s_ = self.settings()
        usd = None
        if s_.usd_per_million_input is not None and s_.usd_per_million_output is not None:
            usd = round(tin / 1e6 * s_.usd_per_million_input + tout / 1e6 * s_.usd_per_million_output, 2)
        return {"month": start.strftime("%Y-%m"), "runs": runs, "input_tokens": int(tin), "output_tokens": int(tout),
                "tokens": int(tin + tout), "usd": usd}

    def daily_usage(self, at: datetime | None = None) -> list[dict[str, Any]]:
        """This month so far, one entry per day (UTC): tokens and runs. Days without runs count zero."""
        at = at or now()
        start = at.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        days = [{"day": d, "tokens": 0, "runs": 0} for d in range(1, at.day + 1)]
        with self.db.session() as s:
            rows = s.execute(select(AgentRun.started_at, AgentRun.input_tokens, AgentRun.output_tokens)
                             .where(AgentRun.started_at >= start, _team_runs())).all()
        for started, tin, tout in rows:
            if started is not None and 1 <= started.day <= len(days):
                days[started.day - 1]["tokens"] += int(tin or 0) + int(tout or 0)
                days[started.day - 1]["runs"] += 1
        return days

    def budget_used(self, s: BackgroundSettings | None = None, usage: dict[str, Any] | None = None) -> float | None:
        """The share of the monthly budget used (1.0 = all of it), the larger of tokens and dollars."""
        s = s or self.settings()
        usage = usage or self.month_usage()
        shares = []
        if s.monthly_token_budget:
            shares.append(usage["tokens"] / s.monthly_token_budget)
        if s.monthly_usd_budget and usage["usd"] is not None:
            shares.append(usage["usd"] / s.monthly_usd_budget)
        return max(shares) if shares else None

    async def check_budget(self, s: BackgroundSettings | None = None) -> bool:
        """Tell the team once at 80% and once at 100% each month. Returns whether the budget is used up."""
        s = s or self.settings()
        usage = self.month_usage()
        used = self.budget_used(s, usage)
        if used is None:
            return False
        for mark in (0.8, 1.0):
            key = f"{usage['month']}:{int(mark * 100)}"
            if used >= mark and not self.db.kv_get("background_alert", key):
                self.db.kv_set("background_alert", key, now().isoformat())
                spent = f"{usage['tokens']:,} tokens" + (f", ${usage['usd']:.2f}" if usage["usd"] is not None else "")
                then = (" Proactive work now waits for engineers." if s.pause_when_over else
                        " Athena keeps working; change it in Settings → Background.") if mark >= 1.0 else ""
                await self.athena.dispatcher.notify_team(
                    f"Athena's background work has used {int(used * 100)}% of this month's budget ({spent}).{then}", kind="notice")
        return used >= 1.0

    def status(self) -> dict[str, Any]:
        s = self.settings()
        usage = self.month_usage()
        return {"settings": s.model_dump(), "modes": MODES, "usage": usage, "budget_used": self.budget_used(s, usage),
                "waiting": self.waiting(), "models": sorted(self.athena.brain.choices),
                "waiting_on": self.db.kv_get("background", "waiting_on") if s.mode == "owner_ai" else None}


def _team_runs() -> Any:
    """Runs the team pays for: not a person's own AI (`personal:…`, ai_connections.py), which their own plan pays for."""
    return or_(AgentRun.model.is_(None), AgentRun.model.not_like("personal:%"))
