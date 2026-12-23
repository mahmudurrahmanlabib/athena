"""Briefings and reports built from operational records, not from model estimates."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from statistics import median
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select

from .adoption import adoption, shows_adoption
from .db import AgentRun, Case, DevIssue, Draft, Incident, ScheduledJob, now
from .events import OPEN_STATUSES
from .helpdesk import brought_in_at, brought_in_quiet, wants_attention
from .scope import Scope

if TYPE_CHECKING:
    from .runtime import Athena


def engineering_overdue(s: Any, at: datetime, within: Callable[[Any], Any] = lambda stmt: stmt) -> int:
    """Engineering issues past their promised update, among the cases `within` keeps. A ticket brought in already
    waiting (issue #180) is nobody's late engineering update until its customer writes again or the team answers."""
    ids = s.scalars(within(select(DevIssue.case_id).where(DevIssue.next_update_due <= at,
                                                          DevIssue.state.not_in(("verified", "closed"))))).all()
    return sum(1 for cid in ids if cid is None or (c := s.get(Case, cid)) is None or not brought_in_quiet(c))


def metrics(athena: Athena, days: int = 7, *, scope: Scope | None = None) -> dict[str, Any]:
    """With `scope` (PRD R18), case counts and their drafts, issues and follow-ups cover only what that person may see."""
    since = now() - timedelta(days=days)
    org = athena.config.organization_id
    scope = scope or Scope(None)
    mine = scope.filter_cases(select(Case.id).where(Case.org_id == org))

    def only(stmt: Any, column: Any) -> Any:
        return stmt if scope.everything else stmt.where(column.in_(mine))

    with athena.db.session() as s:
        created = s.scalars(scope.filter_cases(select(Case).where(Case.org_id == org, Case.kind == "customer", Case.created_at >= since))).all()
        resolved = s.scalars(scope.filter_cases(select(Case).where(Case.org_id == org, Case.resolved_at.is_not(None),
                                                                   Case.resolved_at >= since))).all()
        open_by_status = dict(s.execute(scope.filter_cases(select(Case.status, func.count()).where(Case.org_id == org, Case.status.in_(OPEN_STATUSES)))
                                        .group_by(Case.status)).all())
        pending = s.scalar(only(select(func.count()).select_from(Draft).where(Draft.status == "pending"), Draft.case_id)) or 0
        incidents = s.scalars(select(Incident).where(Incident.org_id == org, Incident.status != "resolved")).all()
        runs = s.scalars(select(AgentRun).where(AgentRun.started_at >= since)).all()
        dev_overdue = engineering_overdue(s, now(), lambda stmt: only(stmt, DevIssue.case_id))
        followups_due = s.scalar(only(select(func.count()).select_from(ScheduledJob).where(
            ScheduledJob.status == "pending", ScheduledJob.kind.in_(("followup_1", "followup_2")),
            ScheduledJob.due_at <= now() + timedelta(days=1)), ScheduledJob.case_id)) or 0
        reopened = s.scalar(scope.filter_cases(select(func.count()).select_from(Case).where(
            Case.org_id == org, Case.status.in_(OPEN_STATUSES), Case.root_cause != ""))) or 0

    def minutes(deltas: list[timedelta]) -> float | None:
        return round(median(d.total_seconds() / 60 for d in deltas), 1) if deltas else None

    # A ticket brought in from the helpdesk (issue #180) is no new case, and its wait didn't start at the bring-in
    created = [c for c in created if brought_in_at(c) is None]
    ack = [c.first_response_at - c.created_at for c in created if c.first_response_at]
    ttr = [c.resolved_at - c.created_at for c in resolved if c.resolved_at and brought_in_at(c) is None]
    return {
        "window_days": days,
        "new_customer_cases": len(created),
        "resolved": len(resolved),
        "open_by_status": open_by_status,
        "pending_approvals": pending,
        "open_incidents": [{"id": i.id, "title": i.title, "status": i.status} for i in incidents],
        "median_minutes_to_first_response": minutes(ack),
        "median_hours_to_resolution": round(minutes(ttr) / 60, 1) if ttr else None,
        "engineering_updates_overdue": dev_overdue,
        "followups_due_24h": followups_due,
        "reopened_open_cases": reopened,
        "agent_runs": len(runs),
        "agent_errors": sum(1 for r in runs if r.error),
        "agent_tokens": {"input": sum(r.input_tokens for r in runs), "output": sum(r.output_tokens for r in runs)},
        # Round 10 (reply_stats.py): who answered waiting customers, how fast, and how many inside the target
        "replies_by_person": _replies_by_person(athena, since, scope),
        # Phase 2 (R20): customer drafts sent exactly as Athena wrote them, per product and per reviewer
        **({"drafts_accepted_unedited": athena.learning.acceptance(days)}
           if getattr(athena, "learning", None) is not None and athena.learning.enabled else {}),
        # Round 11 (adoption.py): whether Athena is used and whether it helps, for people who see every product or
        # change Settings, within their product scope
        **({"adoption": adoption(athena, since, scope=scope)} if shows_adoption(scope.principal) else {}),
    }


def _replies_by_person(athena: Athena, since: Any, scope: Scope) -> list[dict[str, Any]]:
    from .reply_stats import by_person, replies

    visible = None
    if not scope.everything:
        with athena.db.session() as s:
            visible = set(s.scalars(scope.filter_cases(select(Case.id).where(Case.org_id == athena.config.organization_id))))
    return by_person(athena, replies(athena, since, case_ids=visible))


def daily_briefing(athena: Athena, *, scope: Scope | None = None) -> str:
    """With `scope`, only the cases (and counts) that person may see; without, the whole team's (the team channel)."""
    m = metrics(athena, days=1, scope=scope)
    org = athena.config.organization_id
    scope = scope or Scope(None)
    with athena.db.session() as s:
        urgent = s.scalars(scope.filter_cases(select(Case).where(Case.org_id == org, Case.status.in_(OPEN_STATUSES),
                                                                 Case.severity.in_(("sev1", "sev2"))))).all()
        waiting = s.scalars(scope.filter_cases(select(Case).where(Case.org_id == org, Case.status.in_(OPEN_STATUSES),
                                                                  Case.needs_attention.is_(True)))).all()
    # A ticket brought in already waiting (issue #180) is in the daily notice, not here: it is not urgent until it wakes
    urgent = [c for c in urgent if scope.allows_case(c) and not brought_in_quiet(c)][:10]
    waiting = [c for c in waiting if scope.allows_case(c) and wants_attention(c)][:10]
    lines = [f"Athena daily briefing — {now():%Y-%m-%d}"]
    lines.append(f"New cases (24h): {m['new_customer_cases']} · resolved: {m['resolved']} · "
                 f"pending approvals: {m['pending_approvals']} · follow-ups due: {m['followups_due_24h']}")
    if line := athena.offhours.overnight_line(athena.offhours.overnight(now() - timedelta(days=1), scope)):
        lines.append(line)
    if m["open_incidents"]:
        lines.append("Open incidents: " + "; ".join(f"{i['id']} {i['title']} ({i['status']})" for i in m["open_incidents"]))
    if urgent:
        lines.append("Urgent: " + "; ".join(f"{c.id} [{c.severity}] {c.title} ({c.status})" for c in urgent))
    if m["engineering_updates_overdue"]:
        lines.append(f"Engineering updates overdue: {m['engineering_updates_overdue']}")
    if waiting:
        lines.append("Needs attention: " + "; ".join(f"{c.id} {c.title}" for c in waiting))
    if m["agent_errors"]:
        lines.append(f"Agent errors in the last 24h: {m['agent_errors']}")
    releases = getattr(athena, "releases", None)  # Phase 2: release readiness items still open
    if releases is not None:
        lines += releases.briefing_lines(scope)
    return "\n".join(lines)
