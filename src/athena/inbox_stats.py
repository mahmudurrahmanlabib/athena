"""The inbox by channel: where each case came from (a ticket, a live chat or a query), and the inbox header's counts,
medians and 14-day series. Every number is counted from records; the model writes none of it.

Kinds (channel_kind):
- ticket:    helpdesks and email (FreeScout, FreeScout over MCP, email, Gmail, Zendesk, Help Scout, ...)
- live_chat: chat widgets and messengers (Crisp, Chatwoot, Intercom, Telegram customer chats, WhatsApp) and voice calls
- query:     everything else: Slack and Mattermost questions, community and feeds, manual intake, marketplaces,
             internal, monitoring and web-watch cases (tech watch, docs gaps, releases), and anything unknown.

A case records the connector that took it in (Case.source, the inbound event's source) and the one replies go through
(Case.connector). Both are connector *names*; the *type* comes from the running connectors, athena.yaml and Settings →
Connections (the connector store, disabled ones too), so a FreeScout inbox named "help-desk" still counts as tickets.
A name nobody knows any more (a removed connector) is read as a type when it is one ("email", "voice"), or by its first
word ("crisp-klasio" is crisp). The source decides when its type is known; otherwise the reply connector does. Only
customer cases (Case.kind == "customer") can be tickets or live chats.

    channel_kind(case_kind, connector_type) -> 'ticket' | 'live_chat' | 'query'
    kind_of(case, types) -> kind                       # a Case row or a dict with kind, source, connector
    inbox_stats(athena, principal, product_id=None) -> dict   # the inbox header (GET /inbox, GET /api/inbox/stats)
    open_cases(athena, principal, product_id=None, kind=None) -> (rows, counts)   # the case list and its chips

Periods: "this week" is the last 7 days in the person's time zone, today included; it is compared with the 7 days
before. Charts show both weeks (14 days), the earlier one muted. First response: customer cases that came in that day
and have a first response. Time to resolution: cases resolved that day, from when they came in.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from datetime import UTC, date, datetime, timedelta
from statistics import median
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from sqlalchemy import and_, false, func, or_, select
from sqlalchemy import case as sa_case

from .db import Case, Customer, Product, ScheduledJob, now
from .events import OPEN_STATUSES
from .helpdesk import BROUGHT_IN, brought_in_quiet, plain_severity
from .overview import zone_for
from .policy import Policy
from .scope import scope_for

if TYPE_CHECKING:
    from .identity import Principal
    from .runtime import Athena

TICKET, LIVE_CHAT, QUERY = "ticket", "live_chat", "query"
KINDS = (TICKET, LIVE_CHAT, QUERY)
LABEL = {TICKET: "Ticket", LIVE_CHAT: "Live chat", QUERY: "Query"}
PLURAL = {TICKET: "Tickets", LIVE_CHAT: "Live chats", QUERY: "Queries"}
NEW_LABEL = {TICKET: "New tickets", LIVE_CHAT: "New live chats", QUERY: "New queries"}
NOUN = {TICKET: ("ticket", "tickets"), LIVE_CHAT: ("live chat", "live chats"), QUERY: ("query", "queries")}
SLUG = {TICKET: "tickets", LIVE_CHAT: "live-chats", QUERY: "queries"}  # /inbox?kind=<slug>
BY_SLUG = {v: k for k, v in SLUG.items()}
ICON = {TICKET: "mail", LIVE_CHAT: "message-circle", QUERY: "help-circle"}

# Connector types (connectors/*.py `type`, plus helpdesks and chat tools a connector may be added for later).
TICKET_TYPES = frozenset({"freescout", "freescout_mcp", "email", "gmail", "imap", "zendesk", "helpscout", "help_scout",
                          "freshdesk", "zammad", "osticket", "uvdesk", "helpdesk"})
LIVE_CHAT_TYPES = frozenset({"crisp", "chatwoot", "intercom", "tawk", "tawkto", "livechat", "tidio", "drift", "olark",
                             "chat_widget", "web_chat", "webchat", "widget", "telegram", "whatsapp", "messenger",
                             "elevenlabs", "voice"})
_WORD = re.compile(r"[-_.:\s/]+")

PERIOD_DAYS = 7
STATUS_WORDS = {"new": "New", "triaged": "Triaged", "investigating": "Investigating", "awaiting_customer": "Waiting on customer",
                "escalated": "With engineering", "resolved": "Resolved", "closed": "Closed"}
SEVERITY_WORDS = {"sev1": ("Urgent", "bad"), "sev2": ("High", "warn"), "sev3": ("Normal", "muted"), "sev4": ("Low", "muted")}
WAIT_BUCKETS = (("Under 1 h", timedelta(hours=1)), ("1–4 h", timedelta(hours=4)), ("Over 4 h", None))


# ----- kinds ---------------------------------------------------------------------------------------------------------


def channel_kind(case_kind: str | None, connector_type: str | None) -> str:
    """Which kind a case is, from its case kind and the type of the connector it came through."""
    if (case_kind or "customer") != "customer":
        return QUERY
    t = (connector_type or "").lower()
    if t in TICKET_TYPES:
        return TICKET
    if t in LIVE_CHAT_TYPES:
        return LIVE_CHAT
    return QUERY


def connector_types(athena: Athena) -> dict[str, str]:
    """Connector name -> type: the connector store's (disabled ones too), athena.yaml's, then the running ones."""
    types: dict[str, str] = {}
    if getattr(athena, "connector_store", None) is not None:
        from .db_connectors import ConnectorRecord

        try:
            with athena.db.session() as s:
                types.update({n: t for n, t in s.execute(select(ConnectorRecord.name, ConnectorRecord.type))})
        except Exception:  # an old database without the table still has kinds by name
            pass
    for c in athena.config.connectors:
        types[c.name or c.type] = c.type
    for c in athena.connectors.all():
        types[c.name] = c.type
    return types


def _known() -> frozenset[str]:
    from .connectors import REGISTRY

    return TICKET_TYPES | LIVE_CHAT_TYPES | frozenset(REGISTRY)


def type_of(name: str | None, types: dict[str, str]) -> str | None:
    """A connector's type by its name; for a name no connector has, the name itself or its first word when that is a type."""
    if not name:
        return None
    if name in types:
        return types[name]
    known = _known()
    n = name.strip().lower()
    if n in known:
        return n
    first = _WORD.split(n)[0]
    return first if first in known else None


def classify(case_kind: str | None, source: str | None, connector: str | None, types: dict[str, str]) -> str:
    t = type_of(source, types)
    if t is None or (source in (None, "", "manual") and connector):
        t = type_of(connector, types) or t
    return channel_kind(case_kind, t)


def kind_of(case: Any, types: dict[str, str]) -> str:
    get = case.get if isinstance(case, dict) else lambda k, d=None: getattr(case, k, d)
    return classify(get("kind"), get("source"), get("connector"), types)


def via_name(case: Any, types: dict[str, str]) -> str:
    """Where it came from, in words: the brand for a known connector type, else the connector's name."""
    from .web.brands import brand

    get = case.get if isinstance(case, dict) else lambda k, d=None: getattr(case, k, d)
    name = get("source") if get("source") not in (None, "", "manual") else (get("connector") or get("source"))
    t = type_of(name, types)
    if t in ("voice", "elevenlabs"):
        return "Voice call"
    b = brand(t.removesuffix("_mcp") if t else None)
    if b:
        return b["name"]
    return (name or "manual").replace("_", " ").replace("-", " ").strip().capitalize() or "Manual"


def kind_clause(athena: Athena, kind: str, types: dict[str, str] | None = None) -> Any:
    """A WHERE clause for cases of one kind, from the (kind, source, connector) combinations the cases table holds."""
    types = connector_types(athena) if types is None else types
    with athena.db.session() as s:
        combos = s.execute(select(Case.kind, Case.source, Case.connector).where(Case.org_id == athena.config.organization_id)
                           .distinct()).all()
    matching = [and_(Case.kind == k, Case.source == src, func.coalesce(Case.connector, "") == (con or ""))
                for k, src, con in combos if classify(k, src, con, types) == kind]
    return or_(*matching) if matching else false()


# ----- time ----------------------------------------------------------------------------------------------------------


def _midnight(d: date, zone: ZoneInfo) -> datetime:
    """Local midnight on a date, as naive UTC (how the database keeps times)."""
    return datetime(d.year, d.month, d.day, tzinfo=zone).astimezone(UTC).replace(tzinfo=None)


def day_starts(zone: ZoneInfo, at: datetime, n: int) -> list[tuple[date, datetime]]:
    """The last n local days, today last: (local date, its start as naive UTC)."""
    today = at.replace(tzinfo=UTC).astimezone(zone).date()
    return [(today - timedelta(days=n - 1 - i), _midnight(today - timedelta(days=n - 1 - i), zone)) for i in range(n)]


def duration_words(minutes: float | None) -> str:
    """'<1 min', '12 min', '1.5 h', '2.3 days'; '–' for no data."""
    if minutes is None:
        return "–"
    if minutes < 1:
        return "<1 min"
    if minutes < 90:
        return f"{round(minutes)} min"
    hours = minutes / 60
    if hours < 48:
        return f"{_num(hours)} h"
    return f"{_num(hours / 24)} days"


def _num(x: float) -> str:
    return f"{x:.1f}".removesuffix(".0")


def ago_words(when: datetime | None, at: datetime) -> str:
    if when is None:
        return ""
    minutes = max(0.0, (at - when).total_seconds() / 60)
    if minutes < 1:
        return "under a minute"
    if minutes < 60:
        return f"{int(minutes)} min"
    if minutes < 48 * 60:
        return f"{int(minutes // 60)} h"
    return f"{int(minutes // 1440)} days"


def count_delta(current: int, previous: int, days: int = PERIOD_DAYS) -> dict[str, Any]:
    diff = current - previous
    if diff == 0:
        words = f"Same as the {days} days before"
    else:
        words = f"{'+' if diff > 0 else '−'}{abs(diff)} vs the {days} days before"
    return {"diff": diff, "dir": "up" if diff > 0 else "down" if diff < 0 else "flat", "words": words}


def duration_delta(current: float | None, previous: float | None, days: int = PERIOD_DAYS) -> dict[str, Any]:
    if current is None:
        return {"diff": None, "dir": "flat", "words": "No data this week"}
    if previous is None:
        return {"diff": None, "dir": "flat", "words": f"Nothing to compare in the {days} days before"}
    diff = current - previous
    if abs(diff) < 0.5:
        return {"diff": 0.0, "dir": "flat", "words": f"Same as the {days} days before"}
    return {"diff": round(diff, 1), "dir": "up" if diff > 0 else "down",
            "words": f"{duration_words(abs(diff))} {'slower' if diff > 0 else 'faster'} than the {days} days before"}


def _median(values: list[float]) -> float | None:
    return round(median(values), 1) if values else None


# ----- the header ----------------------------------------------------------------------------------------------------


def inbox_stats(athena: Athena, principal: Principal, *, product_id: str | None = None, at: datetime | None = None,
                days: int = PERIOD_DAYS) -> dict[str, Any]:
    """New tickets, live chats and queries; medians to first response and to resolution; resolved; what waits for this
    person; follow-ups due. In the person's scope and, with `product_id`, one project."""
    at = at or now()
    zone = zone_for(athena, principal)
    span = day_starts(zone, at, 2 * days)
    starts = [st for _, st in span]
    since, this_week = starts[0], starts[days]
    org = athena.config.organization_id
    scope = scope_for(principal)
    types = connector_types(athena)
    target = float(athena.config.policy.first_response_minutes)

    def scoped(stmt: Any) -> Any:
        stmt = scope.filter_cases(stmt.where(Case.org_id == org))
        return stmt.where(Case.product_id == product_id) if product_id else stmt

    def slot(t: datetime | None) -> int | None:
        if t is None or t < since or t > at:
            return None
        return bisect_right(starts, t) - 1

    n = len(span)
    counts = {k: [0] * n for k in KINDS}
    first: list[list[float]] = [[] for _ in range(n)]
    resolution: list[list[float]] = [[] for _ in range(n)]
    resolved = [0] * n
    def day_of(col: Any) -> Any:  # which day of the chart a time falls on, worked out by the database
        return sa_case(*[(col < st, i - 1) for i, st in enumerate(starts) if i], else_=n - 1)

    with athena.db.session() as s:
        # Counts are grouped in SQL; only the times the medians need are read row by row, and all of them.
        day = day_of(Case.created_at).label("day")
        # A ticket brought in (#180) is no new ticket: it was open before Athena saw it, as on the overview
        for i, kind, source, connector, many in s.execute(scoped(
                select(day, Case.kind, Case.source, Case.connector, func.count()))
                .where(Case.created_at >= since, Case.created_at <= at, Case.meta[(BROUGHT_IN, "at")].as_string().is_(None))
                .group_by(day, Case.kind, Case.source, Case.connector)):
            counts[classify(kind, source, connector, types)][i] += many
        for created, responded in s.execute(scoped(select(Case.created_at, Case.first_response_at)).where(
                Case.created_at >= since, Case.kind == "customer", Case.first_response_at.is_not(None),
                Case.meta[(BROUGHT_IN, "at")].as_string().is_(None))):  # a ticket brought in (#180) was answered before it came
            i = slot(created)
            if i is not None and responded >= created:
                first[i].append((responded - created).total_seconds() / 60)
        for created, done, brought in s.execute(scoped(select(Case.created_at, Case.resolved_at, Case.meta[(BROUGHT_IN, "at")].as_string()))
                                                .where(Case.resolved_at.is_not(None), Case.resolved_at >= since)):
            i = slot(done)
            if i is None:
                continue
            resolved[i] += 1
            if created is not None and done >= created and brought is None:  # a ticket brought in (#180) waited before it came
                resolution[i].append((done - created).total_seconds() / 60)
        jobs = list(s.scalars(select(ScheduledJob.due_at).where(
            ScheduledJob.status == "pending", ScheduledJob.kind.in_(("followup_1", "followup_2")),
            ScheduledJob.due_at <= at + timedelta(days=1), ScheduledJob.case_id.in_(scoped(select(Case.id))))))

    labels = [{"date": d.isoformat(), "label": f"{d:%a} {d.day} {d:%b}", "short": f"{d.day} {d:%b}",
               "today": i == n - 1, "current": i >= days} for i, (d, _) in enumerate(span)]

    def series(values: list[Any], ns: list[int] | None = None) -> list[dict[str, Any]]:
        return [{**labels[i], "value": v, **({"n": ns[i]} if ns is not None else {})} for i, v in enumerate(values)]

    kinds = []
    for k in KINDS:
        cur, prev = sum(counts[k][days:]), sum(counts[k][:days])
        kinds.append({"key": k, "label": NEW_LABEL[k], "plural": PLURAL[k], "noun": NOUN[k], "slug": SLUG[k], "icon": ICON[k],
                      "count": cur, "previous": prev, "delta": count_delta(cur, prev, days), "series": series(counts[k])})

    def flat(rows: list[list[float]]) -> list[float]:
        return [x for r in rows for x in r]

    fr_now, fr_before = _median(flat(first[days:])), _median(flat(first[:days]))
    tr_now, tr_before = _median(flat(resolution[days:])), _median(flat(resolution[:days]))
    fr_days = [_median(r) for r in first]
    over = sum(1 for v in fr_days[days:] if v is not None and v > target)
    res_now, res_before = sum(resolved[days:]), sum(resolved[:days])
    overdue = sum(1 for d in jobs if d < at)
    return {
        "days": days, "chart_days": n, "timezone": str(zone.key), "since": since.isoformat() + "Z",
        "this_week": this_week.isoformat() + "Z", "project_id": product_id,
        "kinds": kinds,
        "first_response": {"median": fr_now, "previous": fr_before, "words": duration_words(fr_now),
                           "delta": duration_delta(fr_now, fr_before, days), "target": target,
                           "target_words": duration_words(target), "days_over": over,
                           "days_with_data": sum(1 for v in fr_days[days:] if v is not None),
                           "count": len(flat(first[days:])), "series": series(fr_days, [len(r) for r in first])},
        "resolution": {"median": tr_now, "previous": tr_before, "words": duration_words(tr_now),
                       "delta": duration_delta(tr_now, tr_before, days), "count": len(flat(resolution[days:])),
                       "series": series([_median(r) for r in resolution], [len(r) for r in resolution])},
        "resolved": {"count": res_now, "previous": res_before, "delta": count_delta(res_now, res_before, days),
                     "series": series(resolved)},
        "waiting": waiting_for(athena, principal, product_id=product_id, at=at),
        "followups": {"count": len(jobs), "overdue": overdue, "upcoming": len(jobs) - overdue},
    }


def waiting_for(athena: Athena, principal: Principal, *, product_id: str | None = None, at: datetime | None = None) -> dict[str, Any]:
    """Drafts waiting for this person's approval (at or under their level, on cases they may see), by how long."""
    at = at or now()
    if not Policy.is_reviewer(principal):
        return {"count": 0, "buckets": [{"label": b, "count": 0} for b, _ in WAIT_BUCKETS], "oldest": None, "oldest_words": ""}
    drafts = athena.dispatcher.pending(limit=500, scope=scope_for(principal))
    case_ids = {d.case_id for d in drafts if d.case_id}
    with athena.db.session() as s:
        products = {cid: pid for cid, pid in s.execute(select(Case.id, Case.product_id).where(Case.id.in_(case_ids)))} if case_ids else {}
    mine = [d for d in drafts if (not product_id or products.get(d.case_id or "") == product_id)
            and athena.policy.can_approve(principal, d.required_level, products.get(d.case_id or ""))]
    buckets = [0] * len(WAIT_BUCKETS)
    for d in mine:
        age = at - d.created_at
        i = next(i for i, (_, edge) in enumerate(WAIT_BUCKETS) if edge is None or age < edge)
        buckets[i] += 1
    oldest = min((d.created_at for d in mine), default=None)
    return {"count": len(mine), "buckets": [{"label": label, "count": buckets[i]} for i, (label, _) in enumerate(WAIT_BUCKETS)],
            "oldest": oldest.isoformat() + "Z" if oldest else None, "oldest_words": ago_words(oldest, at)}


# ----- the case list -------------------------------------------------------------------------------------------------


def open_cases(athena: Athena, principal: Principal, *, product_id: str | None = None, kind: str | None = None,
               limit: int = 50, at: datetime | None = None) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Open cases (new, triaged, investigating, waiting on the customer, with engineering) in the person's scope, newest
    activity first, each with its kind and the words the list shows; and how many open cases each kind has (the chips)."""
    at = at or now()
    org = athena.config.organization_id
    scope = scope_for(principal)
    types = connector_types(athena)
    sla = timedelta(minutes=athena.config.policy.first_response_minutes)

    def scoped(stmt: Any) -> Any:
        stmt = scope.filter_cases(stmt.where(Case.org_id == org, Case.status.in_(OPEN_STATUSES)))
        return stmt.where(Case.product_id == product_id) if product_id else stmt

    with athena.db.session() as s:
        counts = dict.fromkeys(KINDS, 0)
        for k, src, con, n in s.execute(scoped(select(Case.kind, Case.source, Case.connector, func.count()))
                                        .group_by(Case.kind, Case.source, Case.connector)):
            counts[classify(k, src, con, types)] += n
        stmt = scoped(select(Case))
        if kind in KINDS:
            stmt = stmt.where(kind_clause(athena, kind, types))
        cases = list(s.scalars(stmt.order_by(Case.last_activity_at.desc()).limit(limit)))
        ids = {c.customer_id for c in cases if c.customer_id}
        customers = {c.id: c for c in s.scalars(select(Customer).where(Customer.id.in_(ids)))} if ids else {}
        pids = {c.product_id for c in cases if c.product_id}
        products = {p.id: p for p in s.scalars(select(Product).where(Product.id.in_(pids)))} if pids else {}
        rows = [_row(c, customers.get(c.customer_id or ""), products.get(c.product_id or ""), types, at, sla) for c in cases]
        for r, c in zip(rows, cases, strict=True):  # round 10: the ticket or chat it is, opened where it lives
            r["number"], r["link"] = c.external_number, athena.connectors.case_link(c)
        sla_words(athena, rows, cases, products, at)
    names: dict[str, str] = {}
    for r in rows:
        if r["assignee"] and r["assignee"] not in names:
            person = athena.identity.get(r["assignee"])
            names[r["assignee"]] = (person.name or person.id) if person is not None else r["assignee"]
        r["assignee_name"] = "you" if r["assignee"] == principal.id else names.get(r["assignee"] or "")
    return rows, {"all": sum(counts.values()), **counts}


def sla_words(athena: Athena, rows: list[dict[str, Any]], cases: list[Case], products: dict[str, Product],
              at: datetime) -> None:
    """Round 10 (features.owner_sla): a waiting customer's row says where they stand against the ticket's target
    ("waiting 2 h of 4 h · 2 h left"), and a ticket nobody has rated says so."""
    from .owner_sla import FEATURE, clock, rated

    if not athena.config.feature(FEATURE):
        return
    for r, c in zip(rows, cases, strict=True):
        if c.kind != "customer":
            continue
        if not rated(c):
            r["severity_words"], r["severity_tone"] = "Unrated", "muted"
        timer = None if brought_in_quiet(c) else clock(athena, c, at, products.get(c.product_id or ""))  # issue #180: no target
        if timer is not None:
            r["wait"] = f"{timer.words().capitalize()} · {timer.left_words()}"
            r["wait_tone"] = {"bad": "bad", "warn": "warn"}.get(timer.tone, "")


def _row(c: Case, customer: Customer | None, product: Product | None, types: dict[str, str], at: datetime,
         sla: timedelta) -> dict[str, Any]:
    k = kind_of(c, types)
    sev_words, sev_tone = SEVERITY_WORDS.get(c.severity, (c.severity, "muted"))
    if plain := plain_severity(c):  # issue #180: a quiet brought-in ticket is nobody's urgent one
        sev_words, sev_tone = plain, "muted"
    open_ = c.status not in ("resolved", "closed")
    their_turn = open_ and c.status != "awaiting_customer" and c.last_inbound_at is not None and (
        c.last_outbound_at is None or c.last_inbound_at > c.last_outbound_at)
    if open_ and brought_in_quiet(c):  # issue #180: brought in already waiting: its real wait, and nothing overdue or late
        wait, wait_tone = f"Waiting {ago_words(c.waiting_since or c.last_inbound_at or c.created_at, at)}", ""
    elif open_ and c.kind == "customer" and c.first_response_at is None and at - c.created_at > sla:
        wait, wait_tone = f"First reply overdue · {ago_words(c.created_at, at)}", "bad"
    elif their_turn:
        waited = at - c.last_inbound_at  # type: ignore[operator]
        wait = f"Waiting {ago_words(c.last_inbound_at, at)}"
        wait_tone = "warn" if waited > sla else ""
    else:
        since = ago_words(c.last_activity_at, at)
        wait, wait_tone = ("Updated just now" if since == "under a minute" else f"Updated {since} ago"), "muted"
    who = (customer.name or customer.email) if customer is not None else None
    return {"id": c.id, "title": c.title or "Untitled case", "kind": k, "kind_label": LABEL[k], "icon": ICON[k],
            "via": via_name(c, types), "mailbox": c.mailbox, "customer": who, "project": (product.name or product.slug) if product else None,
            "status": c.status, "status_words": STATUS_WORDS.get(c.status, c.status.replace("_", " ").capitalize()),
            "status_tone": "warn" if c.status == "escalated" else "ok" if c.status == "resolved" else "info" if c.status == "new" else "muted",
            "severity": c.severity, "severity_words": sev_words, "severity_tone": sev_tone, "severity_code": c.severity.upper().replace("SEV", "Sev "),
            "severity_plain": plain is not None,
            "wait": wait, "wait_tone": wait_tone, "assignee": c.assignee,
            "draft_waiting": bool((c.meta or {}).get("awaiting_approval")), "last_activity_at": c.last_activity_at}
