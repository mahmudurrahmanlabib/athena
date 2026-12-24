"""What changed for you: the console's notifications (the bell in the top bar, /notifications, GET /api/me/notifications).

Derived at the moment a person looks, only from records they may see; nothing is stored but how far they have read
(their "seen up to" time, in the kv table: namespace `notifications.seen`, key = their id). The items:
- approval     a draft waiting for their approval: at or under their level on its project, on a case in their scope,
               and not one already scheduled to auto-send for them (that one is an auto_send item)
- new_cases    new tickets, live chats and queries in their scope in the last 24 hours, one item per kind
- assigned     a customer case assigned to them where the customer is waiting on a reply and no draft is pending
- incident     an open or recovering incident (Admins, Leads and Viewers: every one; Engineers: those with cases in their scope)
- auto_send    a reply queued to go out under their name in a few seconds (features.auto_send), or one of theirs that
               was cancelled, skipped or failed in the last day
- send_failed  an approved send that failed in the last 3 days, on a case they may see (reviewers)
- withdrawn    an action draft (a refund, a tool run) that someone else or a check withdrew in the last 3 days, on a case
               assigned to them or one they proposed, so they know it won't run
- knowledge    proposed knowledge waiting to be verified (Leads and Admins)
- password     a temporary password that expires within a day, or already has (Admins, with accounts on)
- freescout    someone lost FreeScout access they had, or their FreeScout sign-in stopped working (that person, and
               every Admin), until a check finds it back (freescout_people.py)
- role         someone changed their role or approval level in the last 14 days (Settings → People, the API, or
               athena.yaml at start), from the audit log: who did it and what they approve now
- own_ai       Athena paused drafting their waiting tickets on their own AI (Background mode "Each owner's own AI")
               because its sign-in stopped working (that person only), until a test or reconnect works
- system       something is down (Admins, and whoever manages connections): a team channel whose notices haven't
               arrived for 10 minutes, the team's AI unreachable for 10 minutes, a background step failing
               (health.down). It stays unread until the condition clears.
An item is unread when it happened after their "seen up to" time.

    for_principal(athena, principal, limit=20) -> [{id, kind, title, detail, href, at, tone, unread}]
    summary(athena, principal, limit=8) -> {"items": [...], "unread": n}   # the bell (Jinja global `notifications`)
    seen_at(athena, principal_id) / mark_seen(athena, principal_id)
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, or_, select

from . import permissions
from .db import Case, Customer, Draft, Incident, Knowledge, Outbound, now
from .events import OPEN_STATUSES
from .helpdesk import BROUGHT_IN, brought_in_quiet
from .inbox_stats import KINDS, NOUN, SLUG, ago_words, classify, connector_types, duration_words
from .overview import KIND_WORDS
from .policy import Policy
from .scope import scope_for
from .timefmt import naive_utc as _naive

if TYPE_CHECKING:
    from .identity import Principal
    from .runtime import Athena

log = logging.getLogger("athena.notifications")

KV_NS = "notifications.seen"
TONES = ("info", "ok", "warn", "bad")
NEW_CASES_WINDOW = timedelta(hours=24)
AUTO_SEND_WINDOW = timedelta(days=1)
FAILED_WINDOW = timedelta(days=3)
PASSWORD_WARNING = timedelta(hours=24)
PER_KIND = 20  # at most this many items of one kind before sorting
ROLE_WINDOW = timedelta(days=14)


def _aware(t: datetime) -> datetime:
    return t.replace(tzinfo=UTC) if t.tzinfo is None else t.astimezone(UTC)


def _item(kind: str, rid: str, title: str, detail: str, href: str, at: datetime, tone: str = "info") -> dict[str, Any]:
    return {"id": f"{kind}:{rid}", "kind": kind, "title": title, "detail": detail, "href": href, "at": _aware(at),
            "tone": tone if tone in TONES else "info", "unread": False}


# ----- seen up to -------------------------------------------------------------------------------------------------


def seen_at(athena: Athena, principal_id: str) -> datetime | None:
    row = athena.db.kv_get(KV_NS, principal_id) or {}
    try:
        return _aware(datetime.fromisoformat(str(row["at"]).replace("Z", "+00:00"))) if row.get("at") else None
    except (ValueError, TypeError):
        return None


def mark_seen(athena: Athena, principal_id: str, at: datetime | None = None) -> datetime:
    """Everything up to `at` (default now; never later than now) counts as read. Never moves backwards."""
    current = now().replace(tzinfo=UTC)
    when = min(_aware(at), current) if at is not None else current
    before = seen_at(athena, principal_id)
    if before is not None and before > when:
        return before
    athena.db.kv_set(KV_NS, principal_id, {"at": when.isoformat().replace("+00:00", "Z")})
    return when


# ----- the items --------------------------------------------------------------------------------------------------


def for_principal(athena: Athena, principal: Principal, *, limit: int = 20, at: datetime | None = None) -> list[dict[str, Any]]:
    """The person's notifications, newest first, each marked unread when it happened after they last looked."""
    return _collect(athena, principal, at=at)[:max(0, limit)]


def summary(athena: Athena, principal: Principal | None, *, limit: int = 8) -> dict[str, Any]:
    """For the bell: the newest items and how many are unread. Never raises: a broken source shows nothing."""
    if principal is None:
        return {"items": [], "unread": 0}
    try:
        items = _collect(athena, principal)
    except Exception:  # the shell must never take a page down
        log.exception("notifications for %s failed", getattr(principal, "id", "?"))
        return {"items": [], "unread": 0}
    return {"items": items[:limit], "unread": sum(1 for i in items if i["unread"])}


def _collect(athena: Athena, principal: Principal, *, at: datetime | None = None) -> list[dict[str, Any]]:
    at = _naive(at or now())
    principal = athena.identity.get(principal.id) or principal
    items: list[dict[str, Any]] = []
    for source in (_approvals, _new_cases, _assigned, _incidents, _auto_sends, _failed_sends, _withdrawn_actions, _knowledge,
                   _passwords, _freescout, _roles, _own_ai, _system):
        try:
            items += source(athena, principal, at)[:PER_KIND]
        except Exception:  # one source failing leaves the others
            log.exception("notification source %s failed", source.__name__)
    seen = seen_at(athena, principal.id)
    for i in items:
        i["unread"] = i.pop("sticky", False) or seen is None or i["at"] > seen
    items.sort(key=lambda i: i["at"], reverse=True)
    return items


def _approvals(athena: Athena, p: Principal, at: datetime) -> list[dict[str, Any]]:
    if not Policy.is_reviewer(p):
        return []
    drafts = athena.dispatcher.pending(limit=200, scope=scope_for(p))
    scheduled = {x["draft_id"] for x in athena.supervisor.autosend.pending_sends(p.id)} if athena.supervisor else set()
    case_ids = {d.case_id for d in drafts if d.case_id}
    with athena.db.session() as s:
        cases = {c.id: c for c in s.scalars(select(Case).where(Case.id.in_(case_ids)))} if case_ids else {}
        cids = {c.customer_id for c in cases.values() if c.customer_id}
        customers = {c.id: c for c in s.scalars(select(Customer).where(Customer.id.in_(cids)))} if cids else {}
    out = []
    for d in reversed(drafts):  # newest first
        case = cases.get(d.case_id or "")
        if d.id in scheduled or not athena.policy.can_approve(p, d.required_level, case.product_id if case else None):
            continue
        customer = customers.get(case.customer_id or "") if case else None
        who = ((customer.name or customer.email or "").split() or [""])[0] if customer else ""
        word = KIND_WORDS.get(d.kind, d.kind.replace("_", " ").capitalize())
        title = f"{word} to {who} waits for your approval" if who and d.kind in ("reply", "followup", "info_request") else f"{word} waits for your approval"
        detail = (f"“{case.title[:90]}”" if case and case.title else (d.subject or d.internal_summary or "")[:90]) or "A draft"
        out.append(_item("approval", d.id, title, f"{detail} · L{d.required_level}", f"/drafts/{d.id}", d.created_at,
                         "warn" if d.required_level >= 4 else "info"))
    return out


def _new_cases(athena: Athena, p: Principal, at: datetime) -> list[dict[str, Any]]:
    scope = scope_for(p)
    if not scope.cases:
        return []
    since = at - NEW_CASES_WINDOW
    seen = seen_at(athena, p.id)
    types = connector_types(athena)
    with athena.db.session() as s:
        rows = list(s.execute(scope.filter_cases(select(Case.created_at, Case.title, Case.kind, Case.source, Case.connector).where(
            Case.org_id == athena.config.organization_id, Case.created_at >= since, Case.created_at <= at,
            Case.meta[(BROUGHT_IN, "at")].as_string().is_(None)))  # tickets brought in from the helpdesk aren't new (#180)
            .order_by(Case.created_at.desc()).limit(5000)))
    by_kind: dict[str, list[Any]] = {k: [] for k in KINDS}
    for row in rows:  # newest first
        by_kind[classify(row.kind, row.source, row.connector, types)].append(row)
    out = []
    for k, found in by_kind.items():
        if not found:
            continue
        one, many = NOUN[k]
        n = len(found)
        fresh = sum(1 for r in found if seen is None or _aware(r.created_at) > seen)
        detail = f"In the last 24 hours. Newest: “{(found[0].title or 'Untitled')[:80]}”"
        if seen is not None and fresh:
            detail += f" · {fresh} since you last looked"
        out.append(_item("new_cases", k, f"{n} new {one if n == 1 else many}", detail, f"/inbox?kind={SLUG[k]}",
                         found[0].created_at))
    return out


def _assigned(athena: Athena, p: Principal, at: datetime) -> list[dict[str, Any]]:
    """Customers waiting on a case they own, with no draft pending. Round 10: "waiting" is cases.waiting_since (a reply
    made in the helpdesk ends it, helpdesk.py), and with features.owner_sla the tone follows the SLA clock (owner_sla.py)."""
    from .owner_sla import FEATURE, clock, queue

    if athena.config.feature(FEATURE):  # round 10: the queue on their inboxes (owner_sla.py)
        out = []
        for r in queue(athena, p, at):
            if r["quiet"] or not (r["mine"] or (not r["holder"] and r["percent"] >= 50)):
                continue  # theirs, or nobody's and getting late; the rest of the queue is on the home page (issue #180: a
                # ticket brought in already waiting rings no bell until the customer writes again)
            title = f"{r['customer']} is waiting on your reply" if r["mine"] else f"Nobody owns this: {r['customer']} is waiting"
            bits = [f"“{r['title'][:80]}”", "assigned to you" if r["mine"] else "take it?", r["words"], r["left_words"]]
            if r["draft_ready"]:
                bits.append("draft ready")
            if r["drafting_by"]:
                bits.append(f"{r['drafting_by']} is drafting in the helpdesk")
            item = _item("assigned", r["id"], title, " · ".join(bits), f"/cases/{r['id']}",
                         r["waiting_since"], r["tone"])
            item["link"], item["sla"] = r["link"], {k: r[k] for k in ("percent", "left_min", "holder", "claimed", "mine")}
            out.append(item)
        return out[:PER_KIND]
    scope = scope_for(p)
    sla = timedelta(minutes=athena.config.policy.first_response_minutes)
    with athena.db.session() as s:
        drafted = select(Draft.case_id).where(Draft.status == "pending", Draft.case_id.is_not(None))
        cases = list(s.scalars(scope.filter_cases(select(Case).where(
            Case.org_id == athena.config.organization_id, Case.assignee == p.id, Case.kind == "customer",
            Case.status.in_(OPEN_STATUSES), Case.status != "awaiting_customer", Case.waiting_since.is_not(None),
            Case.id.not_in(drafted))).order_by(Case.waiting_since.desc()).limit(500)))
        cases = [c for c in cases if not brought_in_quiet(c)][:PER_KIND]  # issue #180: no bell for a quiet brought-in ticket
        cids = {c.customer_id for c in cases if c.customer_id}
        customers = {c.id: c for c in s.scalars(select(Customer).where(Customer.id.in_(cids)))} if cids else {}
    owner_sla = athena.config.feature(FEATURE)
    out = []
    for c in cases:
        cust = customers.get(c.customer_id or "")
        who = (cust.name or cust.email) if cust else "The customer"
        timer = clock(athena, c, at) if owner_sla else None
        if timer is not None:
            tone = "bad" if timer.percent >= 100 else "warn" if timer.percent >= 50 else "info"
            waited = timer.words()
        else:
            overdue = c.first_response_at is None and at - c.created_at > sla
            tone = "bad" if overdue else "warn" if at - c.waiting_since > sla else "info"  # type: ignore[operator]
            waited = f"waiting {ago_words(c.waiting_since, at)}"
        detail = f"“{(c.title or 'Untitled')[:80]}” · assigned to you · {waited}"
        out.append(_item("assigned", c.id, f"{who} is waiting on your reply", detail, f"/cases/{c.id}",
                         c.waiting_since, tone))  # type: ignore[arg-type]
        out[-1]["link"] = athena.connectors.case_link(c)  # round 10: the ticket where it lives
    return out


def _incidents(athena: Athena, p: Principal, at: datetime) -> list[dict[str, Any]]:
    scope = scope_for(p)
    every = scope.everything or permissions.allows(p, "see_all")
    out = []
    with athena.db.session() as s:
        for inc in s.scalars(select(Incident).where(Incident.org_id == athena.config.organization_id, Incident.status != "resolved")
                             .order_by(Incident.first_seen.desc()).limit(PER_KIND)):
            linked = list(s.scalars(scope.filter_cases(select(Case.id).where(Case.incident_id == inc.id)).limit(500)))
            if not every and not linked:
                continue
            words = "Recovering" if inc.status == "recovering" else ("Outage" if inc.severity in ("sev1", "sev2") else "Incident")
            n = len(linked)
            detail = f"{words} · {inc.severity.upper().replace('SEV', 'Sev ')}" + (f" · {n} linked case{'s' if n != 1 else ''}" if n else "")
            tone = "warn" if inc.status == "recovering" else ("bad" if inc.severity in ("sev1", "sev2") else "warn")
            out.append(_item("incident", inc.id, inc.title, detail, f"/cases/{linked[0]}" if linked else "/inbox#incidents",
                             inc.first_seen, tone))
    return out


def _auto_sends(athena: Athena, p: Principal, at: datetime) -> list[dict[str, Any]]:
    if not athena.config.feature("auto_send"):
        return []
    from .db_autosend import AutoSend

    with athena.db.session() as s:
        rows = list(s.execute(select(AutoSend, Case.title).join(Case, Case.id == AutoSend.case_id).where(
            AutoSend.org_id == athena.config.organization_id, AutoSend.user_id == p.id,
            or_(AutoSend.status.in_(("scheduled", "sending")),
                AutoSend.status.in_(("cancelled", "skipped", "failed")) & (AutoSend.done_at >= at - AUTO_SEND_WINDOW)))
            .order_by(AutoSend.created_at.desc()).limit(PER_KIND)))
    out = []
    for row, title in rows:
        case = f"“{(title or 'Untitled')[:80]}”"
        href = f"/drafts/{row.draft_id}"
        if row.status in ("scheduled", "sending"):
            left = max(0, int((row.due_at - at).total_seconds()))
            when = f"sends in {left} s, cancel before then" if left else "sending now"
            out.append(_item("auto_send", row.id, "Athena is sending a reply for you", f"{case} · {when}", href, row.created_at))
        elif row.status == "cancelled":
            by = "you" if row.decided_by == p.id else (row.decided_by or "someone")
            out.append(_item("auto_send", row.id, "A reply Athena was sending for you was cancelled", f"{case} · by {by}; it waits for you",
                             href, row.done_at or row.created_at, "warn"))
        elif row.status == "skipped":
            out.append(_item("auto_send", row.id, "A reply waits for you after all", f"{case} · {(row.reason or 'it no longer qualified')[:100]}",
                             href, row.done_at or row.created_at, "warn"))
        else:
            out.append(_item("auto_send", row.id, "A reply Athena sent for you failed", f"{case} · {(row.reason or 'delivery failed')[:100]}",
                             href, row.done_at or row.created_at, "bad"))
    return out


def _failed_sends(athena: Athena, p: Principal, at: datetime) -> list[dict[str, Any]]:
    if not Policy.is_reviewer(p):
        return []
    scope = scope_for(p)
    with athena.db.session() as s:
        stmt = (select(Outbound, Draft).join(Draft, Draft.id == Outbound.draft_id)
                .where(Outbound.status == "failed", Outbound.created_at >= at - FAILED_WINDOW, Draft.status == "failed"))
        if not scope.everything:
            visible = scope.filter_cases(select(Case.id).where(Case.org_id == athena.config.organization_id))
            stmt = stmt.where(or_(Draft.case_id.is_(None), Draft.case_id.in_(visible)))
        rows = list(s.execute(stmt.order_by(Outbound.created_at.desc()).limit(PER_KIND)))
    out = []
    for o, d in rows:
        word = KIND_WORDS.get(d.kind, d.kind.replace("_", " ").capitalize())
        out.append(_item("send_failed", o.id, f"{word} didn't go out", f"{(o.error or 'The connector refused it')[:120]} · via {o.connector or 'no connector'}",
                         f"/cases/{d.case_id}" if d.case_id else f"/drafts/{d.id}", o.created_at, "bad"))
    return out


def _withdrawn_actions(athena: Athena, p: Principal, at: datetime) -> list[dict[str, Any]]:
    """An action that won't run now is easy to miss: the case's owner and whoever proposed it hear about it."""
    from .db import AuditEvent

    with athena.db.session() as s:
        rows = list(s.scalars(select(AuditEvent).where(AuditEvent.action == "draft.withdrawn", AuditEvent.actor != p.id,
                                                       AuditEvent.created_at >= at - FAILED_WINDOW)
                              .order_by(AuditEvent.id.desc()).limit(500)))
        out = []
        for r in rows:
            detail = r.detail or {}
            if detail.get("kind") != "action":
                continue
            d = s.get(Draft, str(detail.get("draft_id") or ""))
            case = s.get(Case, d.case_id) if d is not None and d.case_id else None
            if d is None or p.id not in (d.created_by, case.assignee if case is not None else None):
                continue
            tool = (d.action or {}).get("tool") or "action"
            out.append(_item("withdrawn", str(r.id), f"The {tool} you were waiting on won't run",
                             f"Withdrawn: {str(detail.get('reason') or '')[:160]}", f"/cases/{d.case_id}" if d.case_id
                             else f"/drafts/{d.id}", r.created_at, "warn"))
    return out[:PER_KIND]


def _knowledge(athena: Athena, p: Principal, at: datetime) -> list[dict[str, Any]]:
    if not permissions.allows(p, "knowledge"):  # who verifies knowledge (Admins and Leads by default)
        return []
    with athena.db.session() as s:
        n, newest = s.execute(scope_for(p).filter_knowledge(select(func.count(), func.max(Knowledge.created_at)).where(
            Knowledge.org_id == athena.config.organization_id, Knowledge.status == "proposed"))).one()
    if not n:
        return []
    return [_item("knowledge", "proposed", f"{n} knowledge entr{'y' if n == 1 else 'ies'} to verify",
                  "Athena proposed them from resolved cases and your sources. Each opens with its source.",
                  "/knowledge?tab=proposed", newest or at)]


def _passwords(athena: Athena, p: Principal, at: datetime) -> list[dict[str, Any]]:
    accounts = getattr(athena, "accounts", None)
    if not permissions.allows(p, "people") or accounts is None:  # who resets passwords (Admins and Leads by default)
        return []
    hours = accounts.settings().temp_password_hours
    out = []
    for u in accounts.list(include_disabled=False):
        if not u.must_change_password or not u.temp_password_at:
            continue
        expires = u.temp_password_at + timedelta(hours=hours)
        left = expires - at
        if left > PASSWORD_WARNING:
            continue
        name = u.name or u.email or u.id
        if left.total_seconds() <= 0:
            out.append(_item("password", u.id, f"{name}'s temporary password expired",
                             "They can't sign in until you give them a new one.", f"/settings/users/{u.id}", expires, "bad"))
        else:
            out.append(_item("password", u.id, f"{name}'s temporary password expires in {duration_words(left.total_seconds() / 60)}",
                             "They haven't signed in yet. Remind them, or give them a new one.", f"/settings/users/{u.id}",
                             expires - PASSWORD_WARNING, "warn"))
    return out


def _freescout(athena: Athena, p: Principal, at: datetime) -> list[dict[str, Any]]:
    from .freescout_people import notifications as lost

    return [_item(i["kind"], i["id"], i["title"], i["detail"], i["href"], i["at"], i["tone"]) for i in lost(athena, p, at)]


def _roles(athena: Athena, p: Principal, at: datetime) -> list[dict[str, Any]]:
    """Their role or approval level changed (round 6). Changes they made to themselves aren't news to them."""
    if getattr(athena, "accounts", None) is None:
        return []
    from .accounts import ROLE_MAX_LEVEL, role_label
    from .db import AuditEvent

    with athena.db.session() as s:
        rows = list(s.scalars(select(AuditEvent).where(AuditEvent.action == "user.updated", AuditEvent.created_at >= at - ROLE_WINDOW)
                              .order_by(AuditEvent.id.desc()).limit(500)))
    out = []
    for r in rows:
        d = r.detail or {}
        if d.get("user_id") != p.id or r.actor == p.id or "from_role" not in d:
            continue
        who = "athena.yaml" if r.actor == "athena.yaml" else getattr(athena.identity.get(r.actor), "display_name", r.actor)
        new, old, level = d.get("role") or d["from_role"], d["from_role"], d.get("max_level")
        label = role_label(new)
        if new != old:
            a, b = ROLE_MAX_LEVEL.get(old, 0), ROLE_MAX_LEVEL.get(new, 0)
            verb, tone = ("promoted", "ok") if b > a else ("demoted", "warn") if b < a else ("moved", "info")
            approves = f"You approve up to L{level}." if b and level is not None else "You don't approve anything in this role."
            out.append(_item("role", str(r.id), f"You’re now {'an' if label[:1] in 'AEIOU' else 'a'} {label}",
                             f"{who} {verb} you from {role_label(old)} to {label}. {approves}", "/account",
                             r.created_at, tone))
        elif level is not None and level != d.get("from_level"):
            out.append(_item("role", str(r.id), f"You now approve up to L{level}",
                             f"{who} changed your approval level from L{d.get('from_level')} to L{level}.", "/account",
                             r.created_at, "ok" if level > (d.get("from_level") or 0) else "warn"))
    return out[:5]


def _own_ai(athena: Athena, p: Principal, at: datetime) -> list[dict[str, Any]]:
    """Their background drafts are paused (ai_connections.pause_background): theirs alone, unread while it lasts."""
    from .ai_connections import PAGE, background_paused

    row = background_paused(athena, p.id)
    if not row:
        return []
    try:
        since = _naive(datetime.fromisoformat(str(row.get("since") or "").replace("Z", "+00:00")))
    except ValueError:
        since = at
    item = _item("own_ai", p.id, "Athena paused drafting your tickets on your AI",
                 f"{str(row.get('why') or '')[:160]} Test or reconnect it in Connect your AI.", PAGE, since, "warn")
    item["sticky"] = True
    return [item]


def _system(athena: Athena, p: Principal, at: datetime) -> list[dict[str, Any]]:
    """Something is down. Only for the people who can fix it; unread for as long as it stays down."""
    if p.role != "admin" and not permissions.allows(p, "connections"):
        return []
    from .health import down

    out = []
    for d in down(athena, at=at, bell=True):
        item = _item("system", d["key"], d["title"], d["detail"][:200], "/settings/health", d["since"], "bad")
        item["sticky"] = True
        out.append(item)
    return out


def as_json(item: dict[str, Any]) -> dict[str, Any]:
    return {**item, "at": item["at"].isoformat().replace("+00:00", "Z")}
