"""A case's trace (sprint task D, issue #97): one ordered timeline of what happened to a case, step by step, with what
each step cost in model calls and the case's total (GET /api/cases/{id}/trace, the case page). features.model_ledger.

Steps, in the order a message goes through them:

    in -> sort -> route -> draft -> check -> gate -> approval -> send -> mark

Built from tables Athena already keeps: events (in), the audit log (every decision), agent runs (each model run, with
the ledger's calls folded in), and model_calls (ledger.py) for calls outside a run, such as Jev's. Route and gate have
no rows of their own: route is read from Jev's sort (jev.triage) and from assignments, gate from the approval level
each draft was created at (placed after the draft's check, when it had one). Items are ordered by time, then by step,
so a tie still reads in the flow's order.

The total is every ledger row on the case. A run on a CLI model, or one from before the ledger was on, shows with its
tokens and no cost; `unpriced` counts the calls whose price isn't known.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from .db import AgentRun, AuditEvent, Event
from .db_ledger import ModelCall
from .ledger import totals

if TYPE_CHECKING:
    from .runtime import Athena

STEPS = ("in", "sort", "route", "draft", "check", "gate", "approval", "send", "mark", "other")
STEP_LABELS = {"in": "Event in", "sort": "Sort", "route": "Route", "draft": "Draft", "check": "Check", "gate": "Gate",
               "approval": "Approval", "send": "Send", "mark": "Mark", "other": "Other"}

# Audit actions and the step each belongs to. Anything not listed stays in the case's Activity table, not the trace.
ACTIONS = {
    "case.created": "in", "case.message": "in", "case.reopened": "in",
    "jev.triage": "sort", "jev.shadow": "sort",
    "case.auto_assigned": "route", "case.assigned": "route", "case.owner_suggested": "route",
    "case.work_requested": "draft", "case.drafted": "draft", "case.draft_failed": "draft",
    "case.background_draft_failed": "draft", "draft.created": "draft", "draft.redraft_requested": "draft",
    "draft.saved_in_helpdesk": "draft",
    "jev.judged": "check", "draft.verified": "check", "draft.not_verified": "check",
    "approval.denied": "gate", "approval.refused_stale": "gate", "autosend.scheduled": "gate", "autosend.held": "gate",
    "autosend.cancelled": "gate", "dispatch.refused": "gate", "draft.redraft_refused": "gate",
    "draft.approved": "approval", "draft.rejected": "approval", "draft.withdrawn": "approval", "draft.dismissed": "approval",
    "dispatch.sent": "send", "dispatch.failed": "send", "dispatch.unknown": "send", "dispatch.skipped_already_answered": "send",
    "autosend.sent": "send", "case.replied_in_helpdesk": "send",
    "case.marked": "mark", "case.resolved": "mark", "case.closed": "mark", "case.closed_without_reply": "mark",
    "no_reply.proposed": "mark",
    # While nobody is on shift, and what an L4 or L5 step waits for (tasks H, I, J, K, L, P, R)
    "callback.judged": "check", "knowledge.answered": "route", "holding.fallback": "check", "holding.sent": "send",
    "queue.added": "gate", "page.started": "gate", "page.sent": "gate", "page.exhausted": "gate", "page.acked": "approval",
    "auto.done": "send", "dev_issue.linked": "send", "n8n_tool.called": "send", "n8n_tool.result": "send",
    "case.mark_held": "mark", "followup.skipped": "mark", "stall.held": "mark",
}

WORDS = {
    "case.created": "New case", "case.message": "New message", "case.reopened": "The customer wrote again",
    "jev.shadow": "Jev's route next to what the Brain did", "case.auto_assigned": "Assigned by Athena",
    "case.assigned": "Assigned", "case.owner_suggested": "Owner suggested", "case.work_requested": "A person asked for a draft",
    "case.drafted": "Drafted", "case.draft_failed": "The draft failed", "case.background_draft_failed": "The background draft failed",
    "draft.redraft_requested": "Redraft asked for", "draft.saved_in_helpdesk": "Saved as a helpdesk draft",
    "draft.verified": "Claims checked", "draft.not_verified": "Not verified", "approval.denied": "Approval refused",
    "approval.refused_stale": "Approval refused: the draft changed", "autosend.scheduled": "Auto-send scheduled",
    "autosend.held": "Auto-send held", "autosend.cancelled": "Auto-send cancelled", "dispatch.refused": "Sending refused",
    "draft.redraft_refused": "Redraft refused", "draft.approved": "Approved", "draft.rejected": "Sent back",
    "draft.withdrawn": "Withdrawn", "draft.dismissed": "Dismissed", "dispatch.sent": "Sent", "dispatch.failed": "Sending failed",
    "dispatch.unknown": "Sending unknown", "dispatch.skipped_already_answered": "Not sent: already answered",
    "autosend.sent": "Auto-sent", "case.replied_in_helpdesk": "Replied in the helpdesk", "case.marked": "Marked",
    "case.resolved": "Resolved", "case.closed": "Closed by a person", "case.closed_without_reply": "Closed without a reply",
    "no_reply.proposed": "No reply needed, proposed",
    "knowledge.answered": "Answered from verified knowledge", "holding.sent": "Holding reply sent (holding=true)",
    "holding.fallback": "No holding reply passed the check: the fixed acknowledgment instead", "queue.added": "Queued for the next shift",
    "page.started": "A person is being paged", "page.sent": "Page sent", "page.exhausted": "Nobody acknowledged the page",
    "page.acked": "Page acknowledged", "auto.done": "Done automatically while nobody was on shift",
    "dev_issue.linked": "Linked to an issue filed already", "n8n_tool.called": "n8n workflow run", "n8n_tool.result": "n8n workflow answered",
    "case.mark_held": "Ready-to-close mark held", "followup.skipped": "Follow-up not needed", "stall.held": "Stall alert held",
}


@dataclass
class Item:
    at: datetime
    step: str
    what: str
    actor: str = ""
    source: str = ""  # event | audit | run | model_call
    ref: str | None = None  # the event, audit row, run or call it came from
    calls: int = 0
    cost_usd: float | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    unpriced: int = 0
    detail: dict[str, Any] = field(default_factory=dict)


def _step_of_call(call: ModelCall) -> str:
    if call.purpose in ("jev", "triage"):
        return "sort"
    if call.purpose in ("draft", "ask", "holding", "adapt"):
        return "draft"
    if call.purpose == "check":
        return "check"
    return "other"


def _cost(item: Item, calls: list[ModelCall]) -> None:
    t = totals(calls)
    item.calls, item.unpriced = t["calls"], t["unpriced"]
    item.input_tokens, item.output_tokens = t["input_tokens"], t["output_tokens"]
    item.cost_usd = t["cost_usd"] if t["calls"] > t["unpriced"] else None


def _audit_item(a: AuditEvent, athena: Athena) -> list[Item]:
    step = ACTIONS[a.action]
    d = a.detail or {}
    what = WORDS.get(a.action, a.action)
    if a.action == "jev.triage":
        answers = d.get("answers") or {}
        what = "Jev sorted the message" + (": " + "; ".join(f"{k} {v}" for k, v in answers.items()) if answers else " (no answer)")
    elif a.action == "jev.judged":
        what = "Jev judged: " + "; ".join(f"{v.get('text')} {v.get('confidence')}" for v in (d.get("answers") or {}).values())
    elif a.action == "callback.judged":
        what = f"The customer wrote again: {str(d.get('kind') or '').replace('_', ' ')}"
    elif a.action in ("auto.done", "n8n_tool.called", "n8n_tool.result") and d.get("tool"):
        what = f"{what}: {d['tool']}"
    elif a.action == "case.marked":
        what = f"Marked {d.get('kind') or d.get('mark') or ''}".strip()
    elif a.action == "draft.created":
        what = f"Draft {d.get('kind') or ''} written".replace("  ", " ")
    elif a.action in ("case.auto_assigned", "case.assigned") and d.get("to"):
        what = f"{what} to {d['to']}"
    items = [Item(a.created_at, step, what, a.actor, "audit", str(a.id), detail={"action": a.action, **_short(d)})]
    if a.action == "jev.triage" and isinstance(d.get("route"), dict):
        r = d["route"]
        head = {"fallback": "the Brain decides", "mark": f"mark {r.get('mark')}", "kb": f"answer from knowledge {r.get('knowledge_id')}",
                "brain": f"the Brain ({r.get('model') or 'default'} model)"}.get(r.get("kind"), str(r.get("kind")))
        shadow = " (shadow: recorded, not followed)" if d.get("mode") == "shadow" else ""
        items.append(Item(a.created_at, "route", f"Routed to {head}{shadow}", a.actor, "audit", str(a.id),
                          detail={"route": r, "mode": d.get("mode")}))
    if a.action == "draft.created" and d.get("level") is not None:
        level = int(d["level"])
        waits = level >= athena.config.policy.human_approval_from
        items.append(Item(a.created_at, "gate", f"L{level}: " + ("waits for a person's approval" if waits else "within Athena's level"),
                          a.actor, "audit", str(a.id), detail={"level": level, "waits": waits, "draft_id": d.get("draft_id")}))
    return items


def _short(d: dict[str, Any]) -> dict[str, Any]:
    """The audit detail a trace shows: ids and short values, not message bodies."""
    out: dict[str, Any] = {}
    for k, v in d.items():
        if k in ("answers", "route", "jev", "brain"):
            continue
        if isinstance(v, str | int | float | bool) or v is None:
            out[k] = v[:200] if isinstance(v, str) else v
    return out


def build(athena: Athena, case_id: str) -> dict[str, Any]:
    """The case's trace: {case_id, items, steps, total}. Each item: {at, step, label, what, actor, source, ref, calls,
    cost_usd, input_tokens, output_tokens, unpriced, detail}. `steps` sums cost and calls per step, in flow order;
    `total` is every ledger row on the case."""
    db = athena.db
    with db.session() as s:
        events = list(s.scalars(select(Event).where(Event.case_id == case_id)))
        audits = list(s.scalars(select(AuditEvent).where(AuditEvent.case_id == case_id, AuditEvent.action.in_(list(ACTIONS)))))
        runs = list(s.scalars(select(AgentRun).where(AgentRun.case_id == case_id)))
        calls = list(s.scalars(select(ModelCall).where(ModelCall.case_id == case_id)))
        run_ids = {r.id for r in runs}
        if run_ids:  # a run's calls, even one recorded without the case (a run that moved case)
            seen = {c.id for c in calls}
            calls += [c for c in s.scalars(select(ModelCall).where(ModelCall.run_id.in_(run_ids))) if c.id not in seen]
        s.expunge_all()

    items: list[Item] = []
    event_ids = set()
    for e in events:
        event_ids.add(e.id)
        items.append(Item(e.created_at, "in", f"{e.event_type} from {e.source}", e.source, "event", e.id))
    for a in audits:
        if ACTIONS[a.action] == "in" and (a.detail or {}).get("event_id") in event_ids:
            continue  # the event itself is on the trace already
        items.extend(_audit_item(a, athena))
    # A draft meets the gate once it is submitted, after its check: a gate item takes its draft's check time when later.
    checked = {(a.detail or {}).get("draft_id"): a.created_at for a in audits if ACTIONS[a.action] == "check"}
    for i in items:
        when = checked.get(i.detail.get("draft_id")) if i.step == "gate" and i.source == "audit" else None
        if when is not None and when > i.at:
            i.at = when
    by_run: dict[str, list[ModelCall]] = {}
    loose: list[ModelCall] = []
    for c in calls:
        if c.run_id in run_ids:
            by_run.setdefault(c.run_id, []).append(c)
        else:
            loose.append(c)
    for r in runs:
        step = "check" if r.origin == "verify" else ("draft" if r.origin not in ("eval",) else "other")
        item = Item(r.started_at, step, f"{'Check' if step == 'check' else 'Model run'} on {r.model or 'the model'} ({r.origin})",
                    "athena", "run", r.id, detail={"stop_reason": r.stop_reason, "tool_calls": r.tool_calls,
                                                   "error": (r.error or "")[:200]})
        mine = by_run.get(r.id, [])
        if mine:
            _cost(item, mine)
        else:  # no ledger rows: a CLI model, or a run from before the ledger was on
            item.input_tokens, item.output_tokens = r.input_tokens or 0, r.output_tokens or 0
        items.append(item)
    for c in loose:
        what = f"{'Jev' if c.purpose == 'jev' else c.provider} call on {c.model}" + (f" ({c.question_id})" if c.question_id else "")
        item = Item(c.created_at, _step_of_call(c), what, c.provider, "model_call", c.id,
                    detail={"purpose": c.purpose, "outcome": c.outcome, "latency_ms": c.latency_ms})
        _cost(item, [c])
        items.append(item)

    order = {s: i for i, s in enumerate(STEPS)}
    items.sort(key=lambda i: (i.at, order[i.step]))
    steps = []
    for step in STEPS:
        mine = [i for i in items if i.step == step]
        if not mine:
            continue
        priced = [i.cost_usd for i in mine if i.cost_usd is not None]
        steps.append({"step": step, "label": STEP_LABELS[step], "items": len(mine), "calls": sum(i.calls for i in mine),
                      "cost_usd": round(sum(priced), 6) if priced else None,
                      "input_tokens": sum(i.input_tokens for i in mine), "output_tokens": sum(i.output_tokens for i in mine)})
    out_items = []
    for i in items:
        row = asdict(i)
        row["at"] = i.at.isoformat() if i.at else None
        row["label"] = STEP_LABELS[i.step]
        out_items.append(row)
    return {"case_id": case_id, "items": out_items, "steps": steps, "total": totals(calls)}
