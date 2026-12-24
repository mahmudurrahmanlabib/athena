"""Goals and daily quests (design 07b). Counted, not estimated: every number here comes from records, and the model
writes none of them.

Goals: per project, one per metric (`goals` table, db_goals.py). Each is measured over a calendar window (this week,
month or quarter, in the viewer's time zone) for the whole project or for one person (cases assigned to them), with
the previous window as the baseline. Counts are targeted per week and scaled to longer windows.

Quests: today's short list for one person, generated from real work (drafts they may approve, first responses due on
their cases, follow-ups going out today, knowledge to verify, review and release tasks other routines left for them).
They share the quest_log rows the Slack briefing uses (team.py), with the same keys, so one list exists per person
per day. A quest is done when the record says so; "Done" only confirms what the record already shows.

Points (decision 6, and the audit): only for outcomes the records can prove. Approving a draft earns nothing on its
own, drafts accepted without edits earn nothing, and speed earns nothing. A case that reopens takes its points back.
Scores never change anyone's level. The leaderboard is off by default and per project team only.

`quests_for(athena, user_id)` is the call the morning page uses (contract C1's `quests`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from statistics import median
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError

from . import permissions
from .db import AuditEvent, Case, Customer, DevIssue, Draft, Knowledge, Outbound, QuestLog, ScheduledJob, TeamMember, now
from .db_feedback import CsatResponse
from .db_goals import Goal
from .events import OPEN_STATUSES
from .helpdesk import brought_in_at, brought_in_quiet
from .permissions import triages_unassigned
from .scope import scope_for

if TYPE_CHECKING:
    from .config import Config
    from .identity import Principal
    from .runtime import Athena

PERIODS = ("week", "month", "quarter")
REAL_REPLY_KINDS = ("reply", "info_request", "resolution", "community_reply")  # the auto-acknowledgment is not a reply
LEADERBOARD = "goals_leaderboard"  # kv: (goals_leaderboard, <product id>) -> {"on": bool, "by", "at"}
MAX_QUESTS = 10


class GoalError(ValueError):
    """A refusal the person can act on; the message is safe to show."""


@dataclass(frozen=True)
class Metric:
    key: str
    name: str
    src: str
    unit: str  # min | h | % | score | count
    better: str  # lower | higher
    default: float
    feature: str | None = None


METRICS: dict[str, Metric] = {m.key: m for m in (
    Metric("first_response", "First response time", "Median time to the first real reply; the automatic acknowledgment "
           "doesn't count", "min", "lower", 30),
    Metric("resolution", "Resolution time", "Median time from a new case to its resolution with evidence", "h", "lower", 24),
    Metric("sla_rate", "First responses inside the SLA", "Share of new customer cases answered inside the first-response "
           "target, on the clock the SLA nudges use", "%", "higher", 95),
    Metric("csat", "Customer satisfaction", "Average answer to the one-question survey after a fix (1 to 5)", "score",
           "higher", 4.5, feature="csat_survey"),
    Metric("reopen_rate", "Reopened cases", "Share of resolved cases the customer reopened", "%", "lower", 5),
    Metric("knowledge_verified", "Knowledge verified", "Entries a person checked and marked verified", "count", "higher", 10),
    Metric("issues_verified", "Issues followed to verified", "Engineering issues confirmed fixed after they were deployed",
           "count", "higher", 2),
)}

# Points for outcomes only (decision 6). Each is counted from records for the person whose work it was.
POINTS: tuple[tuple[str, str, int], ...] = (
    ("resolved", "Case resolved with evidence", 20),
    ("issue_verified", "Issue reaches verified", 15),
    ("confirmed", "Customer rates the fix 4 or 5", 10),
    ("knowledge", "Knowledge entry verified", 5),
    ("reopened", "Case reopens after your resolution", -20),
)
NO_POINTS: tuple[str, ...] = ("Approving a draft", "Drafts accepted without edits", "Speed: quick replies or approvals")
POINT_VALUES = {k: v for k, _, v in POINTS}

# What a quest can lead to. Approvals, first responses and follow-ups earn nothing by themselves; the case's outcome
# does, later. Verifying knowledge is itself an outcome a person checked.
QUEST_POINTS: dict[str, int] = {"approval": 0, "sla": 0, "followup": 0, "work": 0, "knowledge": 5, "release": 0}

KIND_WORDS = {"reply": "reply", "info_request": "question", "resolution": "resolution note", "followup": "follow-up",
              "ack": "acknowledgment", "holding": "holding reply", "community_reply": "community reply", "dev_issue": "issue draft", "action": "action",
              "notice": "notice", "survey": "survey", "review_invite": "review invite", "no_reply": "proposal to close without a reply"}


# ----- time --------------------------------------------------------------------------------------------------------


def person_timezone(athena: Athena, user_id: str | None) -> str:
    """Their profile's time zone (accounts), else their Hello Athena time zone, else the install's."""
    if user_id:
        from .db_accounts import User

        with athena.db.session() as s:
            u = s.get(User, user_id)
            if u is not None and (u.profile or {}).get("timezone"):
                return str(u.profile["timezone"])
            member = s.scalars(select(TeamMember).where(TeamMember.principal_id == user_id)).first()
            if member is not None and member.timezone:
                return member.timezone
    return athena.config.timezone


def _zone(tz: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def local_now(tz: str, at: datetime | None = None) -> datetime:
    return (at or now()).replace(tzinfo=ZoneInfo("UTC")).astimezone(_zone(tz))


def _utc(day: date, tz: str) -> datetime:
    """Local midnight at the start of `day`, as naive UTC."""
    return datetime(day.year, day.month, day.day, tzinfo=_zone(tz)).astimezone(ZoneInfo("UTC")).replace(tzinfo=None)


def window(period: str, tz: str, at: datetime | None = None, *, back: int = 0) -> tuple[datetime, datetime, str, int]:
    """(start, end, label, days) of this week/month/quarter in `tz`, or `back` windows earlier. Naive UTC bounds."""
    if period not in PERIODS:
        raise GoalError(f"period is one of {', '.join(PERIODS)}")
    today = local_now(tz, at).date()
    if period == "week":
        start = today - timedelta(days=today.weekday()) - timedelta(weeks=back)
        end = start + timedelta(days=7)
        last = end - timedelta(days=1)
        label = (f"Mon {start.day} to Sun {last.day} {last:%B}" if start.month == last.month else
                 f"Mon {start.day} {start:%B} to Sun {last.day} {last:%B}")
    else:
        months = 1 if period == "month" else 3
        first = today.month if period == "month" else 3 * ((today.month - 1) // 3) + 1
        index = today.year * 12 + first - 1 - back * months
        start = date(index // 12, index % 12 + 1, 1)
        nxt = index + months
        end = date(nxt // 12, nxt % 12 + 1, 1)
        last = end - timedelta(days=1)
        label = f"{start:%B %Y}" if period == "month" else f"{start:%B} to {last:%B %Y}"
    return _utc(start, tz), _utc(end, tz), label, (end - start).days


# ----- measuring -----------------------------------------------------------------------------------------------------


def _cases(athena: Athena, product_id: str, person: str | None) -> Any:
    stmt = select(Case).where(Case.org_id == athena.config.organization_id, Case.product_id == product_id)
    return stmt.where(Case.assignee == person) if person else stmt


def _timed(cases: Any) -> list[Case]:
    """Cases whose reply and resolution times start when Athena made them: not a ticket brought in already open (issue
    #180), whose wait began before Athena saw it. The reports leave them out the same way."""
    return [c for c in cases if brought_in_at(c) is None]


def measure(athena: Athena, metric: str, product_id: str, start: datetime, end: datetime,
            person: str | None = None) -> tuple[float | None, int]:
    """(value, how many records it came from) for one metric over [start, end). None when there's nothing to count."""
    end = min(end, now())
    org = athena.config.organization_id
    with athena.db.session() as s:
        if metric == "first_response":
            cases = _timed(s.scalars(_cases(athena, product_id, person).where(Case.kind == "customer", Case.created_at >= start,
                                                                              Case.created_at < end)))
            ids = [c.id for c in cases]
            first: dict[str, datetime] = dict(s.execute(
                select(Draft.case_id, func.min(Outbound.sent_at)).join(Outbound, Outbound.draft_id == Draft.id)
                .where(Draft.case_id.in_(ids), Draft.kind.in_(REAL_REPLY_KINDS), Outbound.status == "sent")
                .group_by(Draft.case_id)).all()) if ids else {}
            deltas = [(first[c.id] - c.created_at).total_seconds() / 60 for c in cases if first.get(c.id)]
            return (round(median(deltas), 1) if deltas else None), len(deltas)
        if metric == "resolution":
            cases = _timed(s.scalars(_cases(athena, product_id, person).where(Case.resolved_at >= start, Case.resolved_at < end)))
            hours = [(c.resolved_at - c.created_at).total_seconds() / 3600 for c in cases if c.resolved_at]
            return (round(median(hours), 1) if hours else None), len(hours)
        if metric == "sla_rate":
            sla = timedelta(minutes=athena.config.policy.first_response_minutes)
            cases = _timed(s.scalars(_cases(athena, product_id, person).where(Case.kind == "customer", Case.created_at >= start,
                                                                              Case.created_at < end)))
            due = [c for c in cases if c.first_response_at or c.created_at <= now() - sla]
            hit = [c for c in due if c.first_response_at and c.first_response_at - c.created_at <= sla]
            return (round(100 * len(hit) / len(due), 1) if due else None), len(due)
        if metric == "csat":
            stmt = select(CsatResponse.score).where(CsatResponse.org_id == org, CsatResponse.product_id == product_id,
                                                    CsatResponse.score.is_not(None), CsatResponse.answered_at >= start,
                                                    CsatResponse.answered_at < end)
            if person:
                stmt = stmt.join(Case, Case.id == CsatResponse.case_id).where(Case.assignee == person)
            scores = [int(x) for x in s.scalars(stmt)]
            return (round(sum(scores) / len(scores), 2) if scores else None), len(scores)
        if metric == "reopen_rate":
            resolved = s.scalar(select(func.count()).select_from(_cases(athena, product_id, person).where(
                Case.resolved_at >= start, Case.resolved_at < end).subquery())) or 0
            mine = select(Case.id).where(Case.org_id == org, Case.product_id == product_id)
            if person:
                mine = mine.where(Case.assignee == person)
            reopened = s.scalar(select(func.count(func.distinct(AuditEvent.case_id))).where(
                AuditEvent.org_id == org, AuditEvent.action == "case.reopened", AuditEvent.created_at >= start,
                AuditEvent.created_at < end, AuditEvent.case_id.in_(mine))) or 0
            return (round(100 * reopened / resolved, 1) if resolved else None), resolved
        if metric == "knowledge_verified":
            return float(_verified_knowledge(s, org, start, end, person=person, product_id=product_id)), 0
        if metric == "issues_verified":
            n = _verified_issues(s, org, start, end, person=person, product_id=product_id)
            return float(n), n
    raise GoalError(f"unknown metric '{metric}'")


def _verified_knowledge(s: Any, org: str, start: datetime, end: datetime, *, person: str | None,
                        product_id: str | None) -> int:
    stmt = select(AuditEvent).where(AuditEvent.org_id == org, AuditEvent.action == "knowledge.verified",
                                    AuditEvent.created_at >= start, AuditEvent.created_at < end)
    if person:
        stmt = stmt.where(AuditEvent.actor == person)
    ids = {str((e.detail or {}).get("knowledge_id")) for e in s.scalars(stmt)}
    if not product_id or not ids:
        return len(ids)
    return s.scalar(select(func.count()).select_from(Knowledge).where(Knowledge.id.in_(ids), Knowledge.product_id == product_id)) or 0


def _verified_issues(s: Any, org: str, start: datetime, end: datetime, *, person: str | None, product_id: str | None) -> int:
    stmt = select(func.count()).select_from(DevIssue).join(Case, Case.id == DevIssue.case_id).where(
        Case.org_id == org, DevIssue.state == "verified", DevIssue.updated_at >= start, DevIssue.updated_at < end)
    if product_id:
        stmt = stmt.where(Case.product_id == product_id)
    if person:
        stmt = stmt.where(or_(Case.assignee == person, DevIssue.owner == person))
    return s.scalar(stmt) or 0


def scaled_target(metric: Metric, target: float, days: int) -> float:
    """Counts are targeted per week; a month or quarter scales them by its length."""
    return round(target * days / 7) if metric.unit == "count" and days != 7 else target


def fmt(metric: Metric, value: float | None) -> str:
    if value is None:
        return "-"
    if metric.unit == "min":
        if value >= 90:
            return f"{value / 60:.1f} h".replace(".0 h", " h")
        return f"{value:g} min"
    if metric.unit == "h":
        return f"{value:g} h"
    if metric.unit == "%":
        return f"{value:g}%"
    if metric.unit == "score":
        return f"{value:g} of 5"
    return f"{int(value)}"


def target_text(metric: Metric, target: float, period: str, days: int) -> str:
    t = scaled_target(metric, target, days)
    if metric.unit == "count":
        return f"{int(t)} this {period}"
    return f"{fmt(metric, t)} or {'less' if metric.better == 'lower' else 'more'}"


def progress(metric: Metric, value: float | None, target: float) -> int:
    if value is None or target <= 0:
        return 0
    if metric.better == "lower":
        return 100 if value <= target else max(0, min(100, round(100 * target / value)))
    return max(0, min(100, round(100 * value / target)))


# ----- goals --------------------------------------------------------------------------------------------------------


def available_metrics(config: Config) -> list[Metric]:
    return [m for m in METRICS.values() if not m.feature or config.feature(m.feature)]


def goals(athena: Athena, product_id: str) -> list[Goal]:
    with athena.db.session() as s:
        rows = list(s.scalars(select(Goal).where(Goal.org_id == athena.config.organization_id, Goal.product_id == product_id)))
    order = list(METRICS)
    return sorted(rows, key=lambda g: order.index(g.metric) if g.metric in order else 99)


def _target(metric: Metric, raw: Any) -> float:
    try:
        value = float(str(raw).strip().replace(",", ""))
    except ValueError:
        raise GoalError("the target is a number") from None
    if value <= 0 or (metric.unit == "%" and value > 100) or (metric.unit == "score" and value > 5):
        raise GoalError(f"{metric.name}: that target is out of range")
    return value


def add_goal(athena: Athena, product_id: str, metric: str, target: Any = None, *, by: str) -> Goal:
    m = METRICS.get(metric)
    if m is None:
        raise GoalError(f"unknown metric '{metric}'")
    if m.feature and not athena.config.feature(m.feature):
        raise GoalError(f"{m.name} needs features.{m.feature} in athena.yaml")
    if athena.products.get(product_id) is None:
        raise GoalError("unknown product")
    default = athena.config.policy.first_response_minutes if metric == "first_response" else m.default
    value = _target(m, target if target not in (None, "") else default)
    try:
        with athena.db.session() as s:
            goal = Goal(org_id=athena.config.organization_id, product_id=product_id, metric=metric, target=value,
                        created_by=by, updated_by=by)
            s.add(goal)
    except IntegrityError:
        raise GoalError(f"{m.name} is already a goal for this product") from None
    athena.db.audit(athena.config.organization_id, by, "goal.added", product_id=product_id, metric=metric, target=value)
    return goal


def update_goal(athena: Athena, goal_id: str, *, by: str, target: Any = None, enabled: bool | None = None) -> Goal:
    with athena.db.session() as s:
        goal = s.get(Goal, goal_id)
        if goal is None or goal.org_id != athena.config.organization_id:
            raise GoalError("no such goal")
        if target not in (None, ""):
            goal.target = _target(METRICS[goal.metric], target)
        if enabled is not None:
            goal.enabled = bool(enabled)
        goal.updated_by = by
    athena.db.audit(athena.config.organization_id, by, "goal.updated", goal_id=goal_id, target=goal.target, enabled=goal.enabled)
    return goal


def remove_goal(athena: Athena, goal_id: str, *, by: str) -> None:
    with athena.db.session() as s:
        goal = s.get(Goal, goal_id)
        if goal is None or goal.org_id != athena.config.organization_id:
            raise GoalError("no such goal")
        metric, product_id = goal.metric, goal.product_id
        s.delete(goal)
    athena.db.audit(athena.config.organization_id, by, "goal.removed", product_id=product_id, metric=metric)


def goal_rows(athena: Athena, product_id: str, *, period: str, tz: str, person: str | None = None,
              at: datetime | None = None) -> list[dict[str, Any]]:
    """Each goal measured now and over the previous window, for the project or one person."""
    start, end, _, days = window(period, tz, at)
    pstart, pend, _, _ = window(period, tz, at, back=1)
    out = []
    for g in goals(athena, product_id):
        m = METRICS.get(g.metric)
        if m is None:
            continue
        available = not m.feature or athena.config.feature(m.feature)
        value, n = measure(athena, g.metric, product_id, start, end, person) if available else (None, 0)
        base, _ = measure(athena, g.metric, product_id, pstart, pend, person) if available else (None, 0)
        target = scaled_target(m, g.target, days)
        pct = progress(m, value, target)
        if not available:
            now_text = f"Needs features.{m.feature}"
        elif value is None:
            now_text = "No cases yet" if m.unit != "count" else "None yet"
        else:
            now_text = f"{fmt(m, value)} {'so far' if m.unit == 'count' else 'now'}"
        out.append({"id": g.id, "metric": g.metric, "name": m.name, "src": m.src, "unit": m.unit, "better": m.better,
                    "enabled": g.enabled, "target": g.target, "target_text": target_text(m, g.target, period, days),
                    "value": value, "count": n, "now_text": now_text, "pct": pct if g.enabled else 0, "good": pct >= 80,
                    "base_text": fmt(m, base) if base is not None else "no earlier data", "available": available})
    return out


# ----- points -------------------------------------------------------------------------------------------------------


def points_for(athena: Athena, person: str, start: datetime, end: datetime, *, product_id: str | None = None) -> dict[str, Any]:
    """Outcome points one person earned in [start, end), each line counted from records."""
    org = athena.config.organization_id
    counts: dict[str, int] = {}
    with athena.db.session() as s:
        mine = select(Case).where(Case.org_id == org, Case.assignee == person)
        if product_id:
            mine = mine.where(Case.product_id == product_id)
        counts["resolved"] = s.scalar(select(func.count()).select_from(
            mine.where(Case.resolved_at >= start, Case.resolved_at < end).subquery())) or 0
        counts["issue_verified"] = _verified_issues(s, org, start, end, person=person, product_id=product_id)
        if athena.config.feature("csat_survey"):
            stmt = select(func.count()).select_from(CsatResponse).join(Case, Case.id == CsatResponse.case_id).where(
                Case.assignee == person, CsatResponse.score >= 4, CsatResponse.answered_at >= start,
                CsatResponse.answered_at < end)
            counts["confirmed"] = s.scalar(stmt.where(Case.product_id == product_id) if product_id else stmt) or 0
        else:
            counts["confirmed"] = 0
        counts["knowledge"] = _verified_knowledge(s, org, start, end, person=person, product_id=product_id)
        ids = select(Case.id).where(Case.org_id == org, Case.assignee == person)
        if product_id:
            ids = ids.where(Case.product_id == product_id)
        counts["reopened"] = s.scalar(select(func.count()).select_from(AuditEvent).where(
            AuditEvent.org_id == org, AuditEvent.action == "case.reopened", AuditEvent.created_at >= start,
            AuditEvent.created_at < end, AuditEvent.case_id.in_(ids))) or 0
    items = [{"key": k, "label": label, "each": pts, "count": counts.get(k, 0), "points": pts * counts.get(k, 0)}
             for k, label, pts in POINTS]
    return {"total": sum(i["points"] for i in items), "items": items}


def badges(athena: Athena, person: str) -> list[dict[str, Any]]:
    """A few milestones, counted from all of a person's records."""
    org = athena.config.organization_id
    start, end = datetime(2000, 1, 1), now() + timedelta(seconds=1)
    with athena.db.session() as s:
        resolved = s.scalar(select(func.count()).select_from(Case).where(Case.org_id == org, Case.assignee == person,
                                                                          Case.resolved_at.is_not(None))) or 0
        issues = _verified_issues(s, org, start, end, person=person, product_id=None)
        knowledge = _verified_knowledge(s, org, start, end, person=person, product_id=None)
    out = []
    for title, have, need in (("10 cases resolved with evidence", resolved, 10), ("First issue followed to verified", issues, 1),
                              ("25 knowledge entries verified", knowledge, 25)):
        out.append({"title": title, "earned": have >= need, "have": min(have, need), "need": need,
                    "text": "Earned" if have >= need else f"{have} of {need}"})
    return out


# ----- quests -------------------------------------------------------------------------------------------------------


def _mine(who: Principal) -> Any:
    """Cases that are someone's to answer: assigned to them, and for leads and admins also the unassigned ones."""
    if triages_unassigned(who):
        return or_(Case.assignee == who.id, Case.assignee.is_(None))
    return Case.assignee == who.id


def _candidates(athena: Athena, who: Principal, at: datetime, tz: str) -> list[tuple[str, str, str, str]]:
    """(key, kind, ref, title) for today's work, from the records. Keys match team.py's, so Slack and the console share
    one list."""
    org, policy = athena.config.organization_id, athena.config.policy
    scope = scope_for(who)
    day_end = _utc(local_now(tz, at).date() + timedelta(days=1), tz)
    out: list[tuple[str, str, str, str]] = []
    with athena.db.session() as s:
        # The oldest 50 pending drafts, as ever; a brought-in ticket's held draft (issue #180) gets no card anywhere (the
        # day's one notice counts it), so it doesn't take one of the 50 either. Read in pages, so a big bring-in stays cheap.
        examined = 0
        for d in s.scalars(select(Draft).where(Draft.status == "pending").order_by(Draft.created_at)
                           .execution_options(yield_per=50)):
            if athena.dispatcher.card_held(d):
                continue
            examined += 1
            if examined > 50:
                break
            case = s.get(Case, d.case_id) if d.case_id else None
            if d.case_id and not scope.allows_case(case):
                continue
            if not athena.policy.can_approve(who, d.required_level, case.product_id if case else None):
                continue
            out.append((f"approval:{d.id}", "approval", d.id, ""))
            if len([o for o in out if o[1] == "approval"]) >= 5:
                break
        due = 0
        for c in s.scalars(scope.filter_cases(select(Case).where(
                Case.org_id == org, Case.kind == "customer", Case.status.in_(OPEN_STATUSES), Case.first_response_at.is_(None),
                Case.created_at <= at - timedelta(minutes=policy.first_response_minutes / 2), _mine(who)))
                .order_by(Case.created_at)):
            if brought_in_quiet(c):
                continue  # issue #180: the customer waits from before the bring-in, and a person answers that wait
            out.append((f"sla:{c.id}", "sla", c.id, ""))
            due += 1
            if due >= 5:
                break
        for job, _case in s.execute(scope.filter_cases(select(ScheduledJob, Case).join(Case, Case.id == ScheduledJob.case_id).where(
                ScheduledJob.status == "pending", ScheduledJob.kind.in_(("followup_1", "followup_2")), ScheduledJob.due_at < day_end,
                _mine(who))).order_by(ScheduledJob.due_at).limit(5)):
            out.append((f"followup:{job.id}", "followup", job.id, ""))
        if who.max_level >= 3 and athena.policy.is_reviewer(who):
            for k in s.scalars(scope.filter_knowledge(select(Knowledge).where(Knowledge.org_id == org, Knowledge.status == "proposed"))
                               .order_by(Knowledge.created_at).limit(3)):
                out.append((f"knowledge:{k.id}", "knowledge", k.id, ""))
    return out[:MAX_QUESTS]


def _still_open(s: Any, row: QuestLog) -> bool:
    """Whether the work behind a quest is still waiting, from the record (team.py's rule, plus review and release tasks)."""
    if row.kind == "approval":
        d = s.get(Draft, row.ref)
        return d is not None and d.status == "pending"
    if row.kind in ("sla", "work"):
        c = s.get(Case, row.ref)
        if c is None:
            return False
        return c.first_response_at is None and c.status in OPEN_STATUSES if row.kind == "sla" else bool(c.needs_attention)
    if row.kind == "followup":
        j = s.get(ScheduledJob, row.ref)
        return j is not None and j.status == "pending"
    if row.kind == "knowledge":
        k = s.get(Knowledge, row.ref)
        return k is not None and k.status in ("proposed", "needs_review")
    if row.kind == "release":
        from .db_releases import ReleaseChecklistItem

        key = row.quest_key.rsplit(":", 1)[-1]
        item = s.scalars(select(ReleaseChecklistItem).where(ReleaseChecklistItem.release_id == row.ref,
                                                            ReleaseChecklistItem.key == key)).first()
        return item is not None and not item.done
    return row.status == "open"


def _describe(s: Any, athena: Athena, row: QuestLog, tz: str) -> dict[str, Any]:
    """Words first: what to do, about what, and when; the id is only in the link."""
    title, meta, href, due, urgent = row.title, "", None, "today", False
    if row.kind == "approval" and (d := s.get(Draft, row.ref)) is not None:
        case = s.get(Case, d.case_id) if d.case_id else None
        customer = s.get(Customer, case.customer_id) if case and case.customer_id else None
        first = (customer.name or "").split(" ")[0] if customer and customer.name else ""
        what = KIND_WORDS.get(d.kind, d.kind.replace("_", " "))
        title = f"Review the {what} to {first}" if first else f"Review the {what}" + (f" on \"{case.title[:70]}\"" if case else "")
        meta = (f"\"{case.title[:70]}\" · " if case and first else "") + f"needs {'two approvals' if d.required_level >= 5 else 'one approval'} · L{d.required_level}"
        href = f"/drafts/{d.id}"
    elif row.kind in ("sla", "work") and (c := s.get(Case, row.ref)) is not None:
        if row.kind == "sla":
            title = f"First response due on \"{c.title[:70]}\""
            when = c.created_at + timedelta(minutes=athena.config.policy.first_response_minutes)
            due, urgent = f"by {local_now(tz, when):%H:%M}", True
            meta = "No points for speed; the outcome counts"
        else:
            title = f"Work \"{c.title[:70]}\" in your own Claude"
            meta = "Athena is waiting for a person"
        href = f"/cases/{c.id}"
    elif row.kind == "followup" and (j := s.get(ScheduledJob, row.ref)) is not None:
        c = s.get(Case, j.case_id) if j.case_id else None
        title = f"Follow-up on \"{(c.title if c else '')[:70]}\" goes out today"
        due = local_now(tz, j.due_at).strftime("%H:%M")
        meta = "A reviewer approves the exact text"
        href = f"/cases/{j.case_id}" if j.case_id else None
    elif row.kind == "knowledge" and (k := s.get(Knowledge, row.ref)) is not None:
        title = f"Verify \"{k.title[:80]}\"" if row.quest_key.startswith("knowledge:") else f"Review \"{k.title[:80]}\""
        meta = "Its source page changed" if k.status == "needs_review" else "Proposed knowledge"
        href = "/knowledge"
    elif row.kind == "release":
        meta = "Release readiness"
        href = "/releases"
    return {"title": title, "meta": meta, "href": href, "due": due, "urgent": urgent}


def log_quest(db: Any, user_id: str, day: str, key: str, kind: str, ref: str, title: str, points: int) -> None:
    """Put one quest on a person's list for a day, once: the console, the Slack briefing and upkeep share the rows."""
    try:
        with db.session() as s:
            s.add(QuestLog(principal_id=user_id, day=day, quest_key=key, kind=kind, title=title[:500], ref=ref, points=points))
    except IntegrityError:
        pass  # already on today's list


def _log(athena: Athena, user_id: str, day: str, candidates: list[tuple[str, str, str, str]]) -> None:
    for key, kind, ref, title in candidates:
        log_quest(athena.db, user_id, day, key, kind, ref, title, QUEST_POINTS.get(kind, 0))


def quests_for(athena: Athena, user_id: str, *, at: datetime | None = None) -> list[dict[str, Any]]:
    """Today's quests for one person: [{id, title, done, points, kind, status, meta, due, urgent, href, when}].

    Generated from the records (and logged once per day in quest_log, shared with the Slack briefing). `done` comes
    from the record behind each quest; `points` is what its outcome can earn (0 for approvals, first responses and
    follow-ups, which earn nothing on their own). Safe to call on every page load."""
    who = athena.identity.get(user_id)
    if who is None:
        return []
    at = at or now()
    tz = person_timezone(athena, user_id)
    day = local_now(tz, at).date().isoformat()
    _log(athena, who.id, day, _candidates(athena, who, at, tz))
    out = []
    with athena.db.session() as s:
        rows = list(s.scalars(select(QuestLog).where(QuestLog.principal_id == who.id, QuestLog.day == day)
                              .order_by(QuestLog.created_at)))
        for row in rows:
            finished = row.status == "done" or (row.status in ("open", "snoozed") and not _still_open(s, row))
            if finished and row.status != "done":
                row.status, row.done_at = "done", now()
            if row.status == "expired":
                continue
            info = _describe(s, athena, row, tz)
            points = QUEST_POINTS.get(row.kind, 0)
            out.append({"id": row.id, "title": info["title"] or row.title, "done": finished, "points": points,
                        "kind": row.kind, "status": row.status, "meta": info["meta"], "due": info["due"],
                        "urgent": info["urgent"] and not finished, "href": info["href"], "ref": row.ref,
                        "when": "when verified" if points and row.kind == "knowledge" else ""})
    out.sort(key=lambda q: (q["done"], not q["urgent"], q["status"] == "snoozed"))
    return out


def snooze(athena: Athena, quest_id: str, *, by: str, on: bool = True) -> QuestLog:
    with athena.db.session() as s:
        row = s.get(QuestLog, quest_id)
        if row is None or row.principal_id != by:
            raise GoalError("that quest isn't yours")
        if row.status == "done":
            raise GoalError("that quest is already done")
        row.status = "snoozed" if on else "open"
        return row


def confirm_done(athena: Athena, quest_id: str, *, by: str) -> QuestLog:
    """A quest is done when the record says so: this only confirms it, and refuses while the work still waits."""
    with athena.db.session() as s:
        row = s.get(QuestLog, quest_id)
        if row is None or row.principal_id != by:
            raise GoalError("that quest isn't yours")
        if row.status != "done":
            if _still_open(s, row):
                raise GoalError("the record still shows this as waiting; open it and finish the work first")
            row.status, row.done_at = "done", now()
        return row


def streak(athena: Athena, user_id: str, *, at: datetime | None = None) -> dict[str, Any]:
    """Working days in a row with a quest done (days they don't work don't break it), and this week's days."""
    from .profile import DAYS, get_profile

    tz = person_timezone(athena, user_id)
    today = local_now(tz, at).date()
    profile = get_profile(athena.db, user_id)
    work_days = {DAYS.index(d) for d in profile.working_days()} or {0, 1, 2, 3, 4}  # any days (round 6), Mon–Fri when none
    with athena.db.session() as s:
        days = set(s.scalars(select(QuestLog.day).where(QuestLog.principal_id == user_id, QuestLog.status == "done")))
    n = 1 if today.isoformat() in days else 0
    d = today - timedelta(days=1)
    while d > today - timedelta(days=120):
        if d.isoformat() in days:
            n += 1
        elif d.weekday() in work_days:
            break
        d -= timedelta(days=1)
    monday = today - timedelta(days=today.weekday())
    week = [{"label": "Today" if (monday + timedelta(days=i)) == today else (monday + timedelta(days=i)).strftime("%a"),
             "done": (monday + timedelta(days=i)).isoformat() in days, "future": monday + timedelta(days=i) > today,
             "workday": i in work_days} for i in range(7)]
    # Five days (Mon-Fri) or the whole week, so the row is always symmetric: a weekend day worked or done shows both.
    weekend = any(w["workday"] or w["done"] for w in week[5:])
    return {"days": n, "week": week if weekend else week[:5]}


# ----- the leaderboard (off by default, per project team) ---------------------------------------------------------------


def leaderboard_on(athena: Athena, product_id: str) -> bool:
    return bool((athena.db.kv_get(LEADERBOARD, product_id) or {}).get("on"))


def set_leaderboard(athena: Athena, product_id: str, on: bool, *, by: str) -> None:
    athena.db.kv_set(LEADERBOARD, product_id, {"on": bool(on), "by": by, "at": now().isoformat(timespec="seconds")})
    athena.db.audit(athena.config.organization_id, by, "goals.leaderboard", product_id=product_id, on=bool(on))


def project_people(athena: Athena, product_id: str) -> list[Principal]:
    """Everyone who works this project: the people assigned to it directly (project_members) or through a team that
    owns it (team_products), Admins and Leads included when assigned. When nobody is assigned yet, everyone who may see
    the product counts (Admins and Leads, who see every product, aren't listed unless assigned; Viewers never)."""
    from .db_access import TeamProduct, TeamUser
    from .db_accounts import ProjectMember

    with athena.db.session() as s:
        assigned = set(s.scalars(select(ProjectMember.user_id).where(ProjectMember.product_id == product_id)))
        teams = select(TeamProduct.team_id).where(TeamProduct.product_id == product_id)
        assigned |= set(s.scalars(select(TeamUser.user_id).where(TeamUser.team_id.in_(teams))))
    people = []
    for p in athena.identity.all():
        if not permissions.allows(p, "work_cases"):  # Viewers by default: they don't work cases
            continue
        if p.id in assigned:
            people.append(p)
        elif not assigned and not triages_unassigned(p) and scope_for(p).allows(product_id):
            people.append(p)
    return people


def leaderboard(athena: Athena, product_id: str, *, tz: str, at: datetime | None = None) -> list[dict[str, Any]]:
    """This week's outcome points for the product's Engineers, inside the product only. Leads and admins aren't ranked
    against the people they lead (audit)."""
    start, end, _, _ = window("week", tz, at)
    rows = []
    for p in project_people(athena, product_id):
        if p.role != "engineer":
            continue
        rows.append({"id": p.id, "name": p.display_name, "points": points_for(athena, p.id, start, end, product_id=product_id)["total"]})
    rows.sort(key=lambda r: (-r["points"], r["name"].lower()))
    for i, r in enumerate(rows):
        r["rank"] = i + 1
    return rows
