"""Whether Athena is used and whether it helps: drafts written and what became of them, first replies with and without a
draft, products Athena knows nothing about, who used it, and the team's numbers from before Athena (config.baseline).

Read-only, counted from what is already stored (drafts, approvals, the audit log, sign-ins, agent runs); nothing new is
recorded. /api/metrics shows the block to people who see every product or change Settings, and with
`features: {weekly_digest: true}` each Admin gets a short message once a week (Monday from 09:00, config.timezone).

A number with nothing behind it is None, not 0, so the message can say "no data yet".
"""

from __future__ import annotations

import statistics
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from . import owner_sla, permissions
from .ai_connections import AIConnection, allowed
from .autosend import citations
from .db import AgentRun, Approval, AuditEvent, Case, Draft, now
from .db_accounts import LoginEvent, UserSession
from .knowledge_coverage import coverage
from .learning import LEARNED_KINDS
from .owner_sla import minutes_words
from .reply_stats import replies
from .scope import Scope

if TYPE_CHECKING:
    from .identity import Principal
    from .runtime import Athena

FEATURE = "weekly_digest"
NS = "weekly_digest"  # kv: the ISO week last sent
DIGEST_HOUR = 9  # Monday, local time (config.timezone)
IGNORED_AFTER = timedelta(hours=48)  # a draft nobody opened, edited or decided on for this long was never looked at
# Runs a person started (Draft a reply, the chat app, the command line, their own Claude through /mcp). The rest are
# Athena's own background work (the proactive loop, product onboarding).
PERSON_ORIGINS = ("draft", "acp", "cli", "mcp", "voice")
NO_DATA = "no data yet"


def adoption(athena: Athena, since: datetime, until: datetime | None = None, *, scope: Scope | None = None) -> dict[str, Any]:
    """Whether Athena is being used and whether it helps, for one period."""
    until = until or now()
    scope = scope or Scope(None)
    org = athena.config.organization_id
    mine = scope.filter_cases(select(Case.id).where(Case.org_id == org))

    def only(stmt: Any, column: Any) -> Any:
        return stmt if scope.everything else stmt.where(column.in_(mine))

    with athena.db.session() as s:
        tickets = s.scalar(scope.filter_cases(select(func.count()).select_from(Case).where(
            Case.org_id == org, Case.kind == "customer", Case.created_at >= since, Case.created_at < until))) or 0
        written = list(s.scalars(only(select(Draft).where(Draft.kind.in_(LEARNED_KINDS), Draft.created_at >= since,
                                                           Draft.created_at < until), Draft.case_id)))
        threads = {d.thread_key for d in written}
        later = list(s.scalars(select(Draft).where(Draft.thread_key.in_(threads), Draft.created_at >= since))) if threads else []
        # A claim check (origin "verify", verification.py) is part of a draft another run wrote, not AI work of its own.
        runs = list(s.scalars(only(select(AgentRun).where(AgentRun.started_at >= since, AgentRun.started_at < until,
                                                          AgentRun.origin != "verify"), AgentRun.case_id)))
    visible = None
    if not scope.everything:
        with athena.db.session() as s:
            visible = set(s.scalars(mine))
    return {
        "since": since.isoformat(timespec="seconds"),
        "until": until.isoformat(timespec="seconds"),
        "tickets_in": tickets,
        "products": _products(athena, scope, until),
        "drafts": _drafts(athena, written, later, until),
        "replies": _replies(athena, since, until, visible),
        "people": _people(athena, since, until) if scope.everything else None,
        "ai": _ai(runs),
        "baseline": _baseline(athena),
    }


def _by_athena(athena: Athena) -> Any:
    """Whether a draft's author is Athena (any run of hers) rather than a person writing or editing it."""
    known: dict[str, bool] = {}

    def check(created_by: str) -> bool:
        if created_by not in known:
            known[created_by] = athena.identity.get(created_by) is None
        return known[created_by]

    return check


def _share(part: int, whole: int) -> float | None:
    return round(part / whole, 3) if whole else None


def _median(values: list[float]) -> float | None:
    return round(statistics.median(values), 1) if values else None


def _products(athena: Athena, scope: Scope, until: datetime) -> dict[str, Any]:
    rows = coverage(athena, scope, at=until)
    if not rows:
        return {"total": None, "with_knowledge": None, "without_knowledge": None, "without_names": []}
    bare = sorted((r for r in rows if not r["verified_entries"]), key=lambda r: (-r["cases_30d"], r["name"].lower()))
    return {"total": len(rows), "with_knowledge": len(rows) - len(bare), "without_knowledge": len(bare),
            "without_names": [r["name"] for r in bare[:5]]}  # busiest first


def _drafts(athena: Athena, written: list[Draft], later: list[Draft], until: datetime) -> dict[str, Any]:
    """Each customer draft Athena wrote in the period, followed through a person's edits to where it ended."""
    by_athena = _by_athena(athena)
    edits: dict[str, list[Draft]] = {}
    for d in later:
        parent = (d.meta or {}).get("edited_from")
        if parent:
            edits.setdefault(parent, []).append(d)
    originals = [d for d in written if not (d.meta or {}).get("edited_from") and by_athena(d.created_by)]
    if not originals:
        return {k: None for k in ("created", "approved_unchanged", "approved_edited", "rejected", "pending", "ignored", "replaced",
                                  "grounded", "grounded_share")}
    out = {"created": len(originals), "approved_unchanged": 0, "approved_edited": 0, "rejected": 0, "pending": 0, "ignored": 0,
           "replaced": 0, "grounded": 0}
    for original in originals:
        final, seen = original, {original.id}
        while (nxt := [d for d in edits.get(final.id, []) if d.id not in seen]):
            final = max(nxt, key=lambda d: (d.created_at, d.revision))
            seen.add(final.id)
        if final.status in ("approved", "sent"):
            same = final is original or final.body.strip() == original.body.strip()
            out["approved_unchanged" if same else "approved_edited"] += 1
        elif final.status == "rejected":
            out["rejected"] += 1
        elif final.status == "pending":
            untouched = final is original and until - original.created_at > IGNORED_AFTER
            out["ignored" if untouched else "pending"] += 1
        else:  # superseded: Athena wrote a newer one, or a teammate answered in the helpdesk first
            out["replaced"] += 1
        out["grounded"] += int(bool(citations(original)))
    return {**out, "grounded_share": _share(out["grounded"], out["created"])}


def _replies(athena: Athena, since: datetime, until: datetime, visible: set[str] | None) -> dict[str, Any]:
    """The first reply on each case in the period, split by whether a draft of Athena's was there before it."""
    first: dict[str, Any] = {}
    for r in replies(athena, since, until, case_ids=visible):
        if r.case_id not in first or r.at < first[r.case_id].at:
            first[r.case_id] = r
    empty = {"count": None, "median_wait": None, "within_target_share": None}
    if not first:
        return {"with_draft": dict(empty), "without_draft": dict(empty)}
    by_athena = _by_athena(athena)
    earliest: dict[str, datetime] = {}
    with athena.db.session() as s:
        for case_id, created_by, created_at in s.execute(select(Draft.case_id, Draft.created_by, Draft.created_at).where(
                Draft.case_id.in_(list(first)), Draft.kind.in_(LEARNED_KINDS))):
            if by_athena(created_by) and (case_id not in earliest or created_at < earliest[case_id]):
                earliest[case_id] = created_at
    groups: dict[str, list[Any]] = {"with_draft": [], "without_draft": []}
    for case_id, r in first.items():
        drafted = earliest.get(case_id)
        groups["with_draft" if drafted is not None and drafted <= r.at else "without_draft"].append(r)

    def summary(rs: list[Any]) -> dict[str, Any]:
        judged = [r.within_target for r in rs if r.within_target is not None]
        return {"count": len(rs), "median_wait": _median([r.waited_min for r in rs if r.waited_min is not None]),
                "within_target_share": _share(sum(judged), len(judged))}

    return {k: summary(v) for k, v in groups.items()}


def _people(athena: Athena, since: datetime, until: datetime) -> dict[str, Any]:
    """Counts only: who used Athena is never named in team-wide numbers."""
    org = athena.config.organization_id
    with athena.db.session() as s:
        signed_in = set(s.scalars(select(LoginEvent.user_id).where(
            LoginEvent.success.is_(True), LoginEvent.reason == "ok", LoginEvent.created_at >= since, LoginEvent.created_at < until)))
        signed_in |= set(s.scalars(select(UserSession.user_id).where(UserSession.last_seen_at >= since, UserSession.last_seen_at < until)))
        drafting = set(s.scalars(select(AuditEvent.actor).where(
            AuditEvent.org_id == org, AuditEvent.action == "case.work_requested", AuditEvent.created_at >= since,
            AuditEvent.created_at < until)))
        approving = set(s.scalars(select(Approval.approver).where(
            Approval.decision == "approve", Approval.created_at >= since, Approval.created_at < until)))
        own_ai = set(s.scalars(select(AIConnection.user_id).where(AIConnection.status == "connected",
                                                                  AIConnection.provider.in_(allowed(athena.db)))))
    out = {"signed_in": len(signed_in - {None}), "drafting": len(drafting), "approving": len(approving), "own_ai": len(own_ai)}
    return out if any(out.values()) else {k: None for k in out}


def _ai(runs: list[AgentRun]) -> dict[str, Any]:
    if not runs:
        return {"runs": None, "background": None, "person_started": None, "own_ai": None, "failed": None}
    person = [r for r in runs if r.origin in PERSON_ORIGINS]
    return {"runs": len(runs), "background": len(runs) - len(person), "person_started": len(person),
            "own_ai": sum(1 for r in runs if (r.model or "").startswith("personal:")), "failed": sum(1 for r in runs if r.error)}


def _baseline(athena: Athena) -> dict[str, Any] | None:
    values = athena.config.baseline.model_dump()
    return values if any(v is not None for v in values.values()) else None


def shows_adoption(principal: Any) -> bool:
    """Who sees the block in /api/metrics: people who see every product or change Settings."""
    return principal is not None and (permissions.allows(principal, "see_all") or permissions.allows(principal, "settings"))


# ----- the weekly message ------------------------------------------------------------------------------------------------


def _pct(share: float | None) -> str:
    return f"{round(share * 100)}%" if share is not None else NO_DATA


def _wait(minutes: float | None) -> str:
    return minutes_words(minutes) if minutes is not None else NO_DATA


def compose(athena: Athena, a: dict[str, Any], week_of: str, needs: str | None) -> str:
    """At most eight short lines. A line whose numbers are all missing is left out."""
    lines = [f"Athena, week of {week_of}"]
    data: list[str] = []
    with_, without = a["replies"]["with_draft"], a["replies"]["without_draft"]
    if a["tickets_in"] or with_["median_wait"] is not None or without["median_wait"] is not None:
        base = (a["baseline"] or {}).get("first_response_median_minutes")
        data.append(f"Tickets in: {a['tickets_in']}. First reply, median: {_wait(with_['median_wait'])} with a draft, "
                    f"{_wait(without['median_wait'])} without" + (f" (before Athena: {minutes_words(base)})" if base is not None else "") + ".")
    d = a["drafts"]
    if d["created"] is not None:
        data.append(f"Drafts: {d['created']} written, {d['approved_unchanged']} approved as written, {d['approved_edited']} edited, "
                    f"{d['ignored']} never looked at.")
    names = a["products"]["without_names"]
    grounded = [f"Grounded in your docs: {_pct(d['grounded_share'])} of drafts."] if d["grounded_share"] is not None else []
    if names:
        grounded.append(f"Products with no knowledge: {', '.join(names)}.")
    if grounded:
        data.append(" ".join(grounded))
    p = a["people"]
    if p is not None and p["signed_in"] is not None:
        data.append(f"People: {p['signed_in']} signed in, {p['drafting']} used Draft a reply, {p['approving']} approved.")
    lines += data or ["No data yet: no tickets, replies or drafts this week."]
    if needs:
        lines.append(f"Needs you: {needs}.")
    return "\n".join(lines)


def _needs(athena: Athena, principal: Principal | None) -> str | None:
    """The first unfinished item on this Admin's "Make Athena better" checklist."""
    if principal is None:
        return None
    from .overview import checklist

    item = next((i for i in checklist(athena, principal)["items"] if not i["done"]), None)
    return item["label"].rstrip(".") if item else None


def week_bounds(athena: Athena, at: datetime) -> tuple[str, datetime, datetime, datetime]:
    """(this ISO week, last week's Monday 00:00 and this Monday 00:00 in UTC, and the local now) for a UTC `at`."""
    local = at.replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo(athena.config.timezone))
    monday = (local - timedelta(days=local.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    start = monday - timedelta(days=7)

    def utc(x: datetime) -> datetime:
        return x.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)

    return local.strftime("%G-W%V"), utc(start), utc(monday), local


async def tick(athena: Athena, at: datetime | None = None) -> dict[str, Any] | None:
    """Once per ISO week, from Monday 09:00 local time: last week's numbers to each Admin in their own DM, or once to the
    team channel when no Admin can be reached that way. The week is marked before sending, so a failure doesn't repeat
    it; the notice outbox retries a team channel that refused it."""
    if not athena.config.feature(FEATURE):
        return None
    at = at or now()
    week, since, until, local = week_bounds(athena, at)
    if (local.weekday() == 0 and local.hour < DIGEST_HOUR) or athena.db.kv_get(NS, "week") == week:
        return None
    numbers = adoption(athena, since, until)
    week_of = (local - timedelta(days=local.weekday() + 7)).date().isoformat()
    admins = [p for p in athena.identity.all() if p.role == "admin"]
    athena.db.kv_set(NS, "week", week)
    told = []
    for person in admins:
        if await owner_sla.send_private(athena, person.id, compose(athena, numbers, week_of, _needs(athena, person))):
            told.append(person.id)
    org = athena.config.organization_id
    if not told:  # nobody has a DM with Athena: once to the team, with counts only
        await athena.dispatcher.notify_team(compose(athena, numbers, week_of, _needs(athena, admins[0] if admins else None)),
                                            kind="weekly_digest")
        athena.db.audit(org, "athena", "digest.sent", None, week=week, to="team")
    else:
        athena.db.audit(org, "athena", "digest.sent", None, week=week, to=told)
    return {"week": week, "admins": len(told), "team": not told}
