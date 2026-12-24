"""Your morning: what needs you today, in order, and what Athena already did (/morning, contracts C1 and C2).

GET /api/me/morning (C1) and the /morning page are built by `morning()`; GET /api/me/projects (C2) by `my_projects()`.
Everything is counted from records in code; the model writes none of it. Nothing here changes anything.

Needs you (most urgent first: open incidents, then anything with a deadline, soonest first, then the rest, oldest first)
- draft: a pending draft this person may approve (policy.can_approve on its product), on a case in their scope, that
  isn't already scheduled to go out on its own (auto-send, C6). Each opens on its own page with its text and sources
  before Approve: there is no bulk approve (decision 7).
- case: an open customer case that needs a person's words and has no pending draft: assigned to them with the customer
  waiting on a reply; with no first response close to the SLA (assigned to them, or unassigned for Leads and Admins);
  or one Athena is holding for a person (Settings → Background, "waiting for an engineer").
- incident: an open or recovering incident with cases on their projects (Admins: every one).
- knowledge: proposed knowledge entries to verify (reviewers cleared for L3), as one item.

Time estimates are simple fixed rules, not predictions (EST): reviewing a reply draft 3 min (5 min when it is longer
than LONG_DRAFT characters, or an action / anything above L3); writing a reply yourself 10 min; an incident 15 min;
each knowledge entry 3 min (at most 15 for the group). The headline adds them up.

Athena already did: counted since the end of the person's last shift (their profile hours; the last 16 hours when they
have no shift in the past week): drafts Athena wrote, cases taken in, cases linked to an incident, follow-ups and
reminders scheduled, knowledge proposed, and replies sent for them by auto-send.

The glance (`glance`, the chat app's home tiles): the same needs-you items counted by kind (drafts to approve, cases,
incidents), new tickets, live chats and queries since local midnight, follow-ups due in the next 24 hours and today's
quests left, in the person's scope and, with a project, that project only.

Optional parts from other slices, used only when they exist: meetings from `athena.calendar.upcoming(athena, user_id,
hours=24)`, quests from `athena.goals.quests_for(athena, user_id)` (otherwise today's quest_log rows from the "Hello
Athena" briefing).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, or_, select

from .db import Case, Customer, Draft, Incident, Knowledge, Product, QuestLog, ScheduledJob, now
from .events import OPEN_STATUSES
from .evidence import as_list
from .helpdesk import BROUGHT_IN, brought_in_at, brought_in_quiet
from .permissions import triages_unassigned
from .policy import Policy
from .products import auto_send_mode
from .profile import AUTO_SEND, DAYS, Hours, Profile, effective_auto_send
from .timefmt import aware as _aware

if TYPE_CHECKING:
    from .identity import Principal
    from .runtime import Athena

log = logging.getLogger("athena.morning")

EST = {"draft": 3, "draft_long": 5, "case": 10, "incident": 15, "knowledge": 3}
LONG_DRAFT = 1200
KNOWLEDGE_CAP = 5  # entries counted towards the knowledge estimate
MAX_ITEMS = 30
AWAY_FALLBACK = timedelta(hours=16)
REPLY_KINDS = {"reply": "reply", "info_request": "question", "followup": "follow-up", "ack": "acknowledgement", "holding": "holding reply",
               "resolution": "resolution note", "community_reply": "public reply"}
KIND_RANK = {"incident": 0, "draft": 1, "case": 2, "approval": 2, "release": 3, "vuln": 3, "knowledge": 4}


@dataclass
class Item:
    kind: str
    id: str
    title: str
    why: str
    action: str
    href: str
    product_id: str | None
    est_minutes: int
    due_at: datetime | None = None
    created_at: datetime | None = None
    timer: str = ""  # a short words-first label: "SLA 38 min", "Overdue", "Outage"
    tone: str = ""  # warn | bad | "" (status colours only)
    tag: str = ""  # a small second label, such as the level (decision 4)
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "id": self.id, "title": self.title, "why": self.why, "action": self.action,
                "href": self.href, "product_id": self.product_id, "est_minutes": self.est_minutes,
                "due_at": _iso(self.due_at), "timer": self.timer, "tone": self.tone, "tag": self.tag, **self.extra}


# ----- time -----------------------------------------------------------------------------------------------------------


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        value = value.astimezone(UTC).replace(tzinfo=None)
    return value.isoformat(timespec="seconds") + "Z"


def _naive(at: datetime) -> datetime:
    return at.astimezone(UTC).replace(tzinfo=None)


def hours_on(profile: Profile, day: date) -> list[Hours]:
    """The time ranges a person works that start on a local date, earliest first ([] on a day off)."""
    return profile.ranges_on(DAYS[day.weekday()])


def spans_on(profile: Profile, day: date) -> list[tuple[datetime, datetime]]:
    """(start, end) of each range that starts on a local date, as aware local datetimes; an overnight one ends the next
    day. Wall-clock times, so a 09:00 start is 09:00 on either side of a daylight-saving change."""
    zone = profile.zone()
    out = []
    for hours in hours_on(profile, day):
        (sh, sm), (eh, em) = (map(int, hours.start.split(":")), map(int, hours.end.split(":")))
        start = datetime(day.year, day.month, day.day, sh, sm, tzinfo=zone)
        end = datetime(day.year, day.month, day.day, eh, em, tzinfo=zone)
        if end <= start:
            end += timedelta(days=1)
        out.append((start, end))
    return out


def span_on(profile: Profile, day: date) -> tuple[datetime, datetime] | None:
    """The first range that starts on a local date (see spans_on for all of them)."""
    spans = spans_on(profile, day)
    return spans[0] if spans else None


def shift(profile: Profile, at: datetime) -> dict[str, Any]:
    """Today's shift in the person's own time zone, whether they're on it, and when that next changes. With a split
    shift, start and end are the range they're in, else the next one today, else today's first."""
    local = _aware(at).astimezone(profile.zone())
    spans = [s for d in range(-1, 9) for s in spans_on(profile, local.date() + timedelta(days=d))]
    current = next((s for s in spans if s[0] <= local < s[1]), None)
    todays = [s for s in spans if s[0].date() == local.date()]
    today = current or next((s for s in todays if s[0] > local), None) or (todays[0] if todays else None)
    boundaries = sorted(t for s in spans for t in s if t > local)
    return {"start": today[0].strftime("%H:%M") if today else None, "end": today[1].strftime("%H:%M") if today else None,
            "on_shift": current is not None, "next_change": _iso(boundaries[0]) if boundaries else None,
            "timezone": profile.timezone, "local_time": local.strftime("%H:%M"), "works_today": today is not None,
            "ranges_today": [f"{a:%H:%M}–{b:%H:%M}" for a, b in todays],
            "location": profile.location_on(DAYS[local.weekday()]) if todays else ""}


def last_shift_end(profile: Profile, at: datetime) -> datetime | None:
    """When the person's most recent finished shift ended (naive UTC), within the past week."""
    local = _aware(at).astimezone(profile.zone())
    for back in range(0, 8):  # a day's last range: a split shift's break isn't the end of the shift
        spans = spans_on(profile, local.date() - timedelta(days=back))
        if spans and max(e for _, e in spans) <= local:
            return _naive(max(e for _, e in spans))
    return None


def since_label(profile: Profile, end: datetime | None, at: datetime) -> str:
    if end is None:
        return "In the last 16 hours"
    zone = profile.zone()
    local_end, local_now = _aware(end).astimezone(zone), _aware(at).astimezone(zone)
    days = (local_now.date() - local_end.date()).days
    when = "today" if days == 0 else "yesterday" if days == 1 else f"on {local_end:%A}"
    return f"Since your shift ended at {local_end:%H:%M} {when}"


def greeting(local: datetime) -> str:
    return "Good morning" if local.hour < 12 else "Good afternoon" if local.hour < 18 else "Good evening"


def ago(then: datetime | None, at: datetime) -> str:
    if then is None:
        return ""
    minutes = max(0, int((at - then).total_seconds() // 60))
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes} min ago"
    if minutes < 48 * 60:
        return f"{minutes // 60} h ago"
    return f"{minutes // 1440} days ago"


def left(due: datetime, at: datetime) -> str:
    minutes = int((due - at).total_seconds() // 60)
    if minutes < 0:
        return "Overdue"
    if minutes < 60:
        return f"{minutes} min"
    hours, rest = divmod(minutes, 60)
    return f"{hours} h {rest} min" if rest and hours < 10 else f"{hours} h"


def fmt_minutes(total: int) -> str:
    hours, rest = divmod(int(total), 60)
    if not hours:
        return f"{rest} min"
    return f"{hours} h {rest} min" if rest else f"{hours} h"


# ----- the person ------------------------------------------------------------------------------------------------------


def profile_of(athena: Athena, principal: Principal) -> tuple[Any, Profile]:
    user = athena.accounts.get(principal.id) if athena.accounts is not None else None
    return user, Profile.from_dict(getattr(user, "profile", None))


def projects_of(athena: Athena, principal: Principal) -> list[Any]:
    """The products this person works (access.projects_for; Admins all)."""
    from .access import projects_for

    return projects_for(athena.db, principal, team_scope=athena.access is not None)


def logo_url(product: Any) -> str | None:
    """A project's logo (C5 settings.logo, served by the projects slice at /products/{id}/logo), or None for a letter tile."""
    return f"/products/{product.id}/logo" if (product.settings or {}).get("logo") else None


# ----- needs you ----------------------------------------------------------------------------------------------------


def needs_you(athena: Athena, principal: Principal, at: datetime | None = None) -> list[Item]:
    """Everything that needs this person now, most urgent first (see the module notes for the rules)."""
    from .assign import suggested_to
    from .scope import scope_for

    at = _naive(_aware(at or now()))
    scope = scope_for(principal)
    org = athena.config.organization_id
    sla = timedelta(minutes=athena.config.policy.first_response_minutes)
    reviewer = Policy.is_reviewer(principal)
    scheduled = {x["draft_id"] for x in athena.supervisor.autosend.pending_sends(principal.id)} if athena.supervisor else set()
    items: list[Item] = []
    with athena.db.session() as s:
        # drafts this person may approve
        drafts = athena.dispatcher.pending(limit=200, scope=scope) if reviewer else []
        case_ids = {d.case_id for d in drafts if d.case_id}
        cases = {c.id: c for c in s.scalars(select(Case).where(Case.id.in_(case_ids)))} if case_ids else {}
        customers = _customers(s, cases.values())
        drafted = set(case_ids)
        for d in drafts:
            case = cases.get(d.case_id or "")
            product_id = case.product_id if case is not None else None
            if d.id in scheduled or not athena.policy.can_approve(principal, d.required_level, product_id):
                continue
            if athena.dispatcher.card_held(d):
                continue  # issue #180: a brought-in ticket's draft waits for the customer; the day's one notice counts it
            items.append(_draft_item(d, case, customers.get(case.customer_id or "") if case else None, at, sla))
            if case is not None:  # round 10: the ticket or chat, opened where it lives
                items[-1].extra["link"] = athena.connectors.case_link(case)

        # cases that need a person's own words
        mine = Case.assignee == principal.id
        if triages_unassigned(principal):  # Admins and Leads by default
            mine = or_(mine, Case.assignee.is_(None))
        waiting = set(athena.background.waiting()) if getattr(athena, "background", None) is not None and reviewer else set()
        stmt = scope.filter_cases(select(Case).where(Case.org_id == org, Case.kind == "customer", Case.status.in_(OPEN_STATUSES)))
        suggested = suggested_to(athena, principal.id)  # unowned tickets Athena suggests them for (assign.py)
        candidates = list(s.scalars(stmt.where(or_(
            Case.assignee == principal.id,
            Case.id.in_(sorted(suggested)) if suggested else Case.id.is_(None),
            Case.id.in_(sorted(waiting)) if waiting else Case.id.is_(None),
            (mine & Case.first_response_at.is_(None) & (Case.created_at <= at - sla / 2)),
        )).order_by(Case.created_at).limit(200))) if scope.cases else []
        more = _customers(s, candidates)
        for c in candidates:
            if c.id in drafted or brought_in_quiet(c):
                continue  # issue #180: a ticket brought in already waiting is no one's overdue reply until the customer writes
            item = _case_item(c, more.get(c.customer_id or ""), at, sla, principal.id, waiting, suggested)
            if item is not None:
                item.extra["link"] = athena.connectors.case_link(c)
                items.append(item)

        # incidents on their projects
        for inc in s.scalars(select(Incident).where(Incident.org_id == org, Incident.status != "resolved")
                             .order_by(Incident.first_seen)):
            linked = list(s.scalars(scope.filter_cases(select(Case).where(Case.incident_id == inc.id)).order_by(Case.created_at)))
            if not scope.everything and not linked:
                continue
            items.append(_incident_item(inc, linked, at))

        # knowledge to verify: one item per product, since each product has its own knowledge
        if reviewer and principal.max_level >= 3:
            per_product = s.execute(scope.filter_knowledge(select(Knowledge.product_id, func.count()).where(
                Knowledge.org_id == org, Knowledge.status == "proposed")).group_by(Knowledge.product_id)).all()
            names = {p.id: p.name or p.slug for p in s.scalars(select(Product).where(
                Product.id.in_(sorted(pid for pid, _ in per_product))))} if per_product else {}
            for pid, n in sorted(per_product, key=lambda row: names.get(row[0], "")):
                where = f" for {names[pid]}" if pid in names and len(per_product) > 1 else ""
                items.append(Item("knowledge", f"knowledge:{pid}", f"Verify {n} proposed knowledge entr{'y' if n == 1 else 'ies'}{where}",
                                  "Athena proposed them from resolved cases and your sources. Each opens with its source "
                                  "before you verify or reject it.", "Verify", "/knowledge", pid,
                                  EST["knowledge"] * min(n, KNOWLEDGE_CAP), extra={"count": n}))
    far = datetime.max
    items.sort(key=lambda x: (x.kind != "incident", x.due_at is None, x.due_at or far, KIND_RANK.get(x.kind, 5),
                              x.created_at or far))
    return items


def _customers(s: Any, cases: Any) -> dict[str, Customer]:
    ids = {c.customer_id for c in cases if c is not None and c.customer_id}
    return {c.id: c for c in s.scalars(select(Customer).where(Customer.id.in_(ids)))} if ids else {}


def _who(customer: Customer | None) -> str:
    return (customer.name or customer.email or "the customer") if customer is not None else "the customer"


def _sla(case: Case | None, at: datetime, sla: timedelta) -> tuple[datetime | None, str, str]:
    """(due, timer, tone) for a customer case still waiting for its first response."""
    if case is None or case.kind != "customer" or case.first_response_at is not None or case.status not in OPEN_STATUSES:
        return None, "", ""
    if brought_in_quiet(case):
        return None, "", ""  # issue #180: brought in already waiting, so no first-reply clock until the customer writes
    due = case.created_at + sla
    remaining = due - at
    timer = "First response overdue" if remaining.total_seconds() < 0 else f"SLA {left(due, at)}"
    tone = "bad" if remaining.total_seconds() < 0 else "warn" if remaining <= timedelta(minutes=60) else ""
    return due, timer, tone


def _draft_item(d: Draft, case: Case | None, customer: Customer | None, at: datetime, sla: timedelta) -> Item:
    noun = REPLY_KINDS.get(d.kind)
    if noun:
        title = f"Review the {noun} to {_who(customer)}" if d.kind != "community_reply" else "Review a public reply"
    elif d.kind == "action":
        title = f"Review an action: {str((d.action or {}).get('name') or (d.action or {}).get('tool') or 'action').replace('_', ' ')}"
    elif d.kind == "dev_issue":
        title = "Review an engineering issue before it's filed"
    elif d.kind == "no_reply":
        title = "Review a proposal to close without a reply"
    else:
        title = f"Review a {d.kind.replace('_', ' ')}"
    sources = len(as_list(d.evidence))
    why = f"“{case.title}”. " if case is not None and case.title else ""
    why += f"Athena drafted it {ago(d.created_at, at)}"
    why += f" and cites {sources} source{'s' if sources != 1 else ''}." if sources else ". It cites no sources, so read it closely."
    due, timer, tone = _sla(case, at, sla)
    long = len(d.body or "") > LONG_DRAFT or d.kind == "action" or d.required_level > 3
    return Item("draft", d.id, title, why, "Review", f"/drafts/{d.id}", case.product_id if case else None,
                EST["draft_long" if long else "draft"], due, d.created_at, timer, tone, f"L{d.required_level}",
                extra={"case_id": d.case_id})


def _case_item(c: Case, customer: Customer | None, at: datetime, sla: timedelta, me: str, waiting: set[str],
               suggested: frozenset[str] | set[str] = frozenset()) -> Item | None:
    due, timer, tone = _sla(c, at, sla)
    their_turn = c.status != "awaiting_customer" and c.last_inbound_at is not None and (
        c.last_outbound_at is None or c.last_inbound_at > c.last_outbound_at)
    if c.id in waiting:
        why = "Athena is holding this one for a person (background work waits for an engineer). Work it here or in your Claude."
        title = f"Work “{c.title[:80]}”"
        action = "Open"
    elif c.assignee == me and their_turn:
        title, action = f"Reply to {_who(customer)}", "Reply"
        why = (f"“{c.title[:80]}”. {_who(customer)} wrote {ago(c.last_inbound_at, at)}, and there's no draft for it, "
               "so it needs your words.")
    elif c.id in suggested and not c.assignee:
        title, action = f"Reply to {_who(customer)}", "Open"
        why = (f"“{c.title[:80]}”. Nobody owns it yet, and Athena suggests you: you're on its inbox, on shift, with the "
               "fewest waiting tickets. Take it, or pass it on.")
    elif due is not None:
        title, action = f"First response to {_who(customer)}", "Open"
        why = f"“{c.title[:80]}” came in {ago(c.created_at, at)} and nobody has answered yet."
    else:
        return None
    return Item("case", c.id, title, why, action, f"/cases/{c.id}", c.product_id, EST["case"], due, c.created_at, timer, tone,
                extra={"case_id": c.id})


def _incident_item(inc: Incident, linked: list[Case], at: datetime) -> Item:
    n = len(linked)
    why = (f"{n} linked case{'s' if n != 1 else ''}. " if n else "") + (inc.summary[:160] if inc.summary else
                                                                         f"Seen first {ago(inc.first_seen, at)}.")
    words = "Recovering" if inc.status == "recovering" else ("Outage" if inc.severity in ("sev1", "sev2") else "Incident")
    href = f"/cases/{linked[0].id}" if linked else "/"
    product = next((c.product_id for c in linked if c.product_id), None)
    return Item("incident", inc.id, inc.title, why.strip(), "Open", href, product, EST["incident"], None, inc.first_seen,
                words, "bad" if inc.status == "open" else "warn", inc.severity.upper().replace("SEV", "Sev "),
                extra={"case_count": n})


# ----- what Athena already did ----------------------------------------------------------------------------------------


def already_done(athena: Athena, principal: Principal, since: datetime, *, project_id: str | None = None) -> list[dict[str, Any]]:
    """Counted from records since `since` (naive UTC), in the person's scope (and one project when given)."""
    from .scope import scope_for

    scope = scope_for(principal)
    org = athena.config.organization_id

    def cases_q(stmt: Any) -> Any:
        stmt = scope.filter_cases(stmt)
        return stmt.where(Case.product_id == project_id) if project_id else stmt

    out: list[dict[str, Any]] = []

    def add(kind: str, n: int, one: str, many: str, sub: str, href: str | None, last: datetime | None) -> None:
        if n:
            out.append({"kind": kind, "title": f"{n} {one if n == 1 else many}", "sub": sub, "href": href, "at": _iso(last),
                        "count": n})

    with athena.db.session() as s:
        in_scope = cases_q(select(Case.id).where(Case.org_id == org))
        n, last = s.execute(select(func.count(), func.max(Draft.created_at)).where(
            Draft.created_by == "athena", Draft.created_at >= since, Draft.kind.in_(tuple(REPLY_KINDS)),
            Draft.case_id.in_(in_scope))).one()
        add("draft", n, "reply drafted", "replies drafted", "Each cites its sources and waits for a person's Approve",
            "/approvals", last)
        # Issue #180: tickets brought in from before Athena saw them didn't come in while the person was away (as the overview)
        made = [at for at, meta in s.execute(cases_q(select(Case.created_at, Case.meta).where(
            Case.org_id == org, Case.created_at >= since))) if brought_in_at(SimpleNamespace(meta=meta)) is None]
        n, last = len(made), max(made, default=None)
        add("case", n, "case taken in", "cases taken in", "Read, sorted by severity and routed to the right queue", "/", last)
        n, last = s.execute(cases_q(select(func.count(), func.max(Case.created_at)).where(
            Case.org_id == org, Case.created_at >= since, Case.incident_id.is_not(None)))).one()
        add("incident", n, "case linked to an incident", "cases linked to an incident",
            "Tracked as one problem, so one fix answers them all", "/", last)
        n, last = s.execute(select(func.count(), func.max(ScheduledJob.created_at)).where(
            ScheduledJob.created_at >= since, ScheduledJob.kind.in_(("followup_1", "followup_2", "reminder")),
            ScheduledJob.case_id.in_(in_scope))).one()
        add("followup", n, "follow-up scheduled", "follow-ups scheduled", "Promised updates and check-ins, on the clock", "/", last)
        stmt = scope.filter_knowledge(select(func.count(), func.max(Knowledge.created_at)).where(
            Knowledge.org_id == org, Knowledge.created_by == "athena", Knowledge.created_at >= since))
        n, last = s.execute(stmt.where(Knowledge.product_id == project_id) if project_id else stmt).one()
        add("knowledge", n, "knowledge entry proposed", "knowledge entries proposed", "Waiting for a reviewer to verify",
            "/knowledge", last)
        try:
            from .db_autosend import AutoSend

            stmt = select(func.count(), func.max(AutoSend.done_at)).where(
                AutoSend.org_id == org, AutoSend.user_id == principal.id, AutoSend.status == "sent", AutoSend.done_at >= since)
            n, last = s.execute(stmt.where(AutoSend.product_id == project_id) if project_id else stmt).one()
            add("sent", n, "reply sent for you", "replies sent for you", "By auto-send, logged under your name", None, last)
        except Exception:  # the auto-send table is part of the redesign; older databases may lack it
            log.debug("auto-send counts unavailable", exc_info=True)
    return out


# ----- optional parts from other slices ------------------------------------------------------------------------------


def _call(fn: Any, athena: Athena, user_id: str, **kw: Any) -> Any:
    """Another slice's function, as (athena, user_id, ...) or, if it takes no runtime, (user_id, ...)."""
    try:
        return fn(athena, user_id, **kw)
    except TypeError:
        return fn(user_id, **kw)


def meetings(athena: Athena, user_id: str) -> list[dict[str, Any]]:
    """Meetings in the next 24 hours from the person's calendar (athena.calendar, when it exists)."""
    try:
        from . import calendar as cal  # type: ignore[attr-defined]
    except ImportError:
        return []
    upcoming = getattr(cal, "upcoming", None)
    if upcoming is None:
        return []
    try:
        rows = _call(upcoming, athena, user_id, hours=24) or []
    except Exception:
        log.warning("calendar lookup failed for %s", user_id, exc_info=True)
        return []
    out = []
    for r in rows:
        get = r.get if isinstance(r, dict) else lambda k, d=None, r=r: getattr(r, k, d)
        out.append({k: (_iso(v) if isinstance(v, datetime) else v)
                    for k, v in (("title", get("title") or get("summary") or "Meeting"), ("start", get("start")), ("end", get("end")),
                                 ("source", get("source")), ("remind_at", get("remind_at")), ("href", get("href")))})
    return out


def _local_times(meeting: dict[str, Any], profile: Profile) -> dict[str, str | None]:
    """start_local, end_local and remind_local: HH:MM in the person's own time zone, for the page."""
    out: dict[str, str | None] = {}
    for key in ("start", "end", "remind_at"):
        value, label = meeting.get(key), None
        if isinstance(value, str) and value:
            try:
                label = _aware(datetime.fromisoformat(value.replace("Z", "+00:00"))).astimezone(profile.zone()).strftime("%H:%M")
            except ValueError:
                label = None
        out[f"{key.removesuffix('_at')}_local"] = label
    return out


def quests(athena: Athena, principal: Principal, profile: Profile, at: datetime) -> list[dict[str, Any]]:
    """Today's quests: from goals.quests_for (the routines slice) when it exists, else today's quest_log rows."""
    try:
        from .goals import quests_for  # type: ignore[import-not-found]
    except ImportError:
        quests_for = None
    if quests_for is not None:
        try:
            rows = _call(quests_for, athena, principal.id) or []
            out = []
            for r in rows:
                get = r.get if isinstance(r, dict) else lambda k, d=None, r=r: getattr(r, k, d)
                out.append({"id": str(get("id") or get("key") or ""), "title": str(get("title") or ""),
                            "done": bool(get("done") or get("status") == "done"), "points": int(get("points") or 0)})
            return out
        except Exception:
            log.warning("quests_for failed for %s", principal.id, exc_info=True)
    day = _aware(at).astimezone(profile.zone()).date().isoformat()
    with athena.db.session() as s:
        rows = list(s.scalars(select(QuestLog).where(QuestLog.principal_id == principal.id, QuestLog.day == day,
                                                     QuestLog.status.in_(("open", "done"))).order_by(QuestLog.created_at)))
    return [{"id": r.id, "title": r.title, "done": r.status == "done", "points": r.points} for r in rows]


# ----- auto-send -------------------------------------------------------------------------------------------------------


def auto_send_state(athena: Athena, profile: Profile, products: list[Any]) -> dict[str, Any]:
    """The person's choice next to what their projects and their admin allow (decision 1). `effective` is the most
    Athena may send for them on any of their projects right now; `ceiling` the most any project allows."""
    allows = {p.id: auto_send_mode(p.settings) for p in products}
    feature_on = athena.config.feature("auto_send")
    ceiling = max(allows.values(), key=AUTO_SEND.index, default="off")
    best = max((effective_auto_send(p.settings, profile) for p in products), key=AUTO_SEND.index, default="off")
    mine = profile.auto_send if profile.auto_send in AUTO_SEND else "off"
    return {"project_allows": allows, "permitted": bool(profile.auto_send_permitted), "mine": mine,
            "effective": best if feature_on else "off", "ceiling": ceiling, "feature_on": feature_on,
            "daily_cap": profile.daily_send_cap}


# ----- the glance: the chat app's tiny overviews under its composer ------------------------------------------------

FOLLOWUP_KINDS = ("followup_1", "followup_2")


def glance(athena: Athena, principal: Principal, items: list[Item], profile: Profile, at: datetime, *,
           project_id: str | None = None, quest_list: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Counts for the home's tiles. Drafts, cases and incidents are the needs-you `items` (already narrowed to the
    project); new tickets, live chats and queries are counted since midnight in the person's time zone; follow-ups are
    the pending ones due within 24 hours (overdue ones too). Everything in the person's scope."""
    from .inbox_stats import KINDS, SLUG, ago_words, classify, connector_types
    from .scope import scope_for

    at = _naive(_aware(at))
    zone = profile.zone()
    local = _aware(at).astimezone(zone)
    midnight = _naive(datetime(local.year, local.month, local.day, tzinfo=zone))
    scope = scope_for(principal)
    org = athena.config.organization_id

    def scoped(stmt: Any) -> Any:
        stmt = scope.filter_cases(stmt.where(Case.org_id == org))
        return stmt.where(Case.product_id == project_id) if project_id else stmt

    new = dict.fromkeys(KINDS, 0)
    due: list[datetime] = []
    if scope.cases:
        types = connector_types(athena)
        with athena.db.session() as s:
            # A ticket brought in (issue #180) is no new ticket today, as "cases taken in" and the overview count it
            for kind, source, connector in s.execute(scoped(select(Case.kind, Case.source, Case.connector))
                                                     .where(Case.created_at >= midnight, Case.created_at <= at,
                                                            Case.meta[(BROUGHT_IN, "at")].as_string().is_(None)).limit(50_000)):
                new[classify(kind, source, connector, types)] += 1
            due = list(s.scalars(select(ScheduledJob.due_at).where(
                ScheduledJob.status == "pending", ScheduledJob.kind.in_(FOLLOWUP_KINDS),
                ScheduledJob.due_at <= at + timedelta(days=1), ScheduledJob.case_id.in_(scoped(select(Case.id))))))
    drafts = [it for it in items if it.kind == "draft"]
    cases = [it for it in items if it.kind == "case"]
    incidents = [it for it in items if it.kind == "incident"]
    oldest = min((it.created_at for it in drafts if it.created_at is not None), default=None)
    quest_list = quest_list or []
    return {
        "since": _iso(midnight), "project_id": project_id,
        "approvals": {"count": len(drafts), "oldest": _iso(oldest), "oldest_words": ago_words(oldest, at) if oldest else ""},
        "cases": {"count": len(cases), "overdue": sum(1 for it in cases if it.tone == "bad")},
        "incidents": {"count": len(incidents), "outages": sum(1 for it in incidents if it.timer == "Outage")},
        "followups": {"count": len(due), "overdue": sum(1 for d in due if d < at)},
        "new_today": [{"kind": k, "slug": SLUG[k], "count": new[k]} for k in KINDS],
        "quests": {"left": sum(1 for q in quest_list if not q.get("done")), "total": len(quest_list)},
    }


# ----- the whole morning (C1) and the projects (C2) -----------------------------------------------------------------


def my_projects(athena: Athena, principal: Principal, items: list[Item] | None = None,
                products: list[Any] | None = None) -> list[dict[str, Any]]:
    """C2: the projects this person works (access.projects_for; Admins all), each with how many things need them there."""
    products = products if products is not None else projects_of(athena, principal)
    items = items if items is not None else needs_you(athena, principal)
    counts: dict[str | None, int] = {}
    for it in items:
        counts[it.product_id] = counts.get(it.product_id, 0) + 1
    return [{"id": p.id, "slug": p.slug, "name": p.name or p.slug, "logo": logo_url(p), "needs_you": counts.get(p.id, 0)}
            for p in products]


def morning(athena: Athena, principal: Principal, *, at: datetime | None = None, project_id: str | None = None) -> dict[str, Any]:
    """C1: the person's day. "overnight": what ran, was held and waits since their last shift (offhours.py), or None. `project_id` narrows needs_you and already_done to one of their projects."""
    from .scope import scope_for

    at = _naive(_aware(at or now()))
    user, profile = profile_of(athena, principal)
    local = _aware(at).astimezone(profile.zone())
    products = projects_of(athena, principal)
    if project_id and project_id not in {p.id for p in products}:
        project_id = None
    items = needs_you(athena, principal, at)
    projects = my_projects(athena, principal, items, products)
    everything = len(items)
    if project_id:
        items = [it for it in items if it.product_id == project_id]
    end = last_shift_end(profile, at)
    since = end or at - AWAY_FALLBACK
    name = (principal.name or getattr(user, "name", "") or principal.id or "").strip()
    todays = quests(athena, principal, profile, at)
    return {
        "date": local.date().isoformat(), "date_label": f"{local:%A}, {local.day} {local:%B}",
        "greeting": greeting(local), "first_name": name.split()[0] if name else "",
        "shift": shift(profile, at), "projects": projects, "project_id": project_id,
        "needs_you": [it.as_dict() for it in items[:MAX_ITEMS]], "needs_you_total": len(items),
        "needs_you_all": everything,
        "est_minutes": sum(it.est_minutes for it in items),
        "already_done": already_done(athena, principal, since, project_id=project_id), "since": _iso(since),
        "since_label": since_label(profile, end, at),
        "overnight": athena.offhours.overnight(since, scope_for(principal), project_id),  # features.off_hours
        "meetings": [{**mt, **_local_times(mt, profile)} for mt in meetings(athena, principal.id)],
        "auto_send": auto_send_state(athena, profile, products),
        "quests": todays,
        "glance": glance(athena, principal, items, profile, at, project_id=project_id, quest_list=todays),
        "replies": _my_replies(athena, principal.id, at),
    }


def _my_replies(athena: Athena, user_id: str, at: datetime) -> dict[str, Any]:
    """Round 10: how many customers they answered in the last 24 hours, and how fast (reply_stats.py)."""
    from .reply_stats import for_person

    try:
        return for_person(athena, user_id, at=at)
    except Exception:  # noqa: BLE001 - a number on the morning page never breaks it
        return {"replies": 0, "median_wait": None, "median_words": ""}
