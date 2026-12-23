"""Athena is on duty: the console home for Admins, Leads and Viewers (design: OnDuty).

Every number here is counted from records (cases, drafts, messages, runs, knowledge, the supervisor's last tick);
the model writes none of it. "Today" starts at local midnight in the person's time zone (their profile, else
`timezone` in athena.yaml). Scope (PRD R18) and the project picked in the switcher narrow the counts the same way the
inbox is narrowed.

    overview(athena, principal, product_id=None) -> dict   # the page, and GET /api/overview
    duty(athena) -> dict                                     # "On duty · next check in 12 s"
    coverage_rows(athena, principal, product_id=None)        # alone mode per product (coverage.py), None when off
    note_tick(athena, stats)                                 # runtime.tick() records each supervisor tick
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, select

from . import model_health, no_reply, permissions
from .db import AgentRun, Case, Customer, Draft, Incident, Knowledge, Message, now
from .helpdesk import brought_in_at
from .identity import SEE_ALL_ROLES
from .knowledge_coverage import coverage
from .scope import Scope, scope_for

if TYPE_CHECKING:
    from .identity import Principal
    from .runtime import Athena

OVERVIEW_ROLES = SEE_ALL_ROLES  # the roles that see every product (a live view of Settings → Roles & permissions)
LEVEL_WORDS = {0: "Runs on its own", 1: "Runs on its own", 2: "Runs by policy", 3: "Needs one approval",
               4: "Needs an L4 reviewer", 5: "Needs two people"}
KIND_WORDS = {"reply": "Reply", "followup": "Follow-up", "ack": "Acknowledgment", "holding": "Holding reply",
              "community_reply": "Community reply",
              "dev_issue": "File an issue", "action": "Action", "notice": "Customer notice", "no_reply": "No reply needed"}
# Hats (the "ten hats" of the PRD) and how each is counted today. Only hats with work show.
HATS = (("triage", "Triage"), ("care", "Customer care"), ("investigation", "Investigation"), ("dev", "Dev liaison"),
        ("monitoring", "Monitoring"), ("knowledge", "Knowledge"), ("community", "Community"), ("web", "Web changes"))


# ----- the supervisor's heartbeat ------------------------------------------------------------------------------------


def note_tick(athena: Athena, stats: dict[str, Any] | None = None) -> None:
    """Remember when the supervisor last ticked (plain code; works without a model)."""
    try:
        athena.db.kv_set("supervisor", "last_tick", {"at": now().isoformat() + "Z",
                                                     "interval": athena.config.proactive.interval_seconds,
                                                     "started": int((stats or {}).get("started") or 0)})
    except Exception:  # a heartbeat must never break the tick
        pass


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.rstrip("Z")).replace(tzinfo=None)
    except ValueError:
        return None


def duty(athena: Athena, at: datetime | None = None) -> dict[str, Any]:
    """Whether the supervisor loop is ticking: state on | late | waiting, the last tick, and seconds to the next one."""
    at = at or now()
    interval = float(athena.config.proactive.interval_seconds)
    row = athena.db.kv_get("supervisor", "last_tick") or {}
    last = _parse(row.get("at"))
    model = bool(model_health.team_model(athena)["available"])
    if last is None:
        return {"state": "waiting", "label": "Waiting for the first check", "last_tick": None, "next_in": None,
                "interval": interval, "model": model}
    since = (at - last).total_seconds()
    if since > max(3 * interval, 120):
        return {"state": "late", "label": f"Last check {ago(last, at)}", "last_tick": last.isoformat() + "Z",
                "next_in": None, "interval": interval, "model": model}
    next_in = max(0, int(round(interval - since)))
    label = f"On duty · next check in {next_in} s" if model else f"On duty without a model · next check in {next_in} s"
    return {"state": "on", "label": label, "last_tick": last.isoformat() + "Z", "next_in": next_in, "interval": interval,
            "model": model}


def ago(when: datetime | None, at: datetime | None = None) -> str:
    """'just now', '40 s ago', '12 min ago', '3 h ago', '2 days ago' for a naive-UTC time."""
    if when is None:
        return "never"
    seconds = ((at or now()) - when.replace(tzinfo=None)).total_seconds()
    if seconds < 10:
        return "just now"
    if seconds < 60:
        return f"{int(seconds)} s ago"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)} h ago"
    days = int(seconds // 86400)
    return f"{days} day{'s' if days != 1 else ''} ago"


def ago_iso(value: str | None, at: datetime | None = None) -> str:
    return ago(_parse(value), at)


# ----- time --------------------------------------------------------------------------------------------------------


def zone_for(athena: Athena, principal: Principal | None) -> ZoneInfo:
    """The person's own time zone when their profile sets one, else athena.yaml's `timezone`."""
    if principal is not None and getattr(athena, "accounts", None) is not None:
        user = athena.accounts.get(principal.id)
        tz = ((user.profile or {}) if user is not None else {}).get("timezone")
        if tz:
            try:
                return ZoneInfo(str(tz))
            except (ZoneInfoNotFoundError, ValueError):
                pass
    try:
        return ZoneInfo(athena.config.timezone or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def start_of_day(zone: ZoneInfo, at: datetime | None = None) -> datetime:
    """Local midnight today, as naive UTC (how the database keeps times)."""
    local = (at or now()).replace(tzinfo=UTC).astimezone(zone)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.astimezone(UTC).replace(tzinfo=None)


def greeting(zone: ZoneInfo, at: datetime | None = None) -> str:
    hour = (at or now()).replace(tzinfo=UTC).astimezone(zone).hour
    return "Good morning" if 4 <= hour < 12 else "Good afternoon" if 12 <= hour < 18 else "Good evening"


# ----- the page ----------------------------------------------------------------------------------------------------


def overview(athena: Athena, principal: Principal, *, product_id: str | None = None, at: datetime | None = None) -> dict[str, Any]:
    at = at or now()
    org = athena.config.organization_id
    scope = scope_for(principal)
    zone = zone_for(athena, principal)
    since = start_of_day(zone, at)
    products = _visible_products(athena, principal)
    product = next((p for p in products if p.id == product_id), None) if product_id else None

    def cases(stmt: Any) -> Any:
        stmt = scope.filter_cases(stmt)
        return stmt.where(Case.product_id == product.id) if product is not None else stmt

    case_ids = cases(select(Case.id).where(Case.org_id == org))
    narrowed = not scope.everything or product is not None
    sla = timedelta(minutes=athena.config.policy.first_response_minutes)
    with athena.db.session() as s:
        created = list(s.scalars(cases(select(Case).where(Case.org_id == org, Case.created_at >= since))))
        drafts_today = list(s.scalars(_only(select(Draft).where(Draft.created_at >= since), Draft.case_id, case_ids, narrowed)))
        inbound = list(s.scalars(_only(select(Message.created_at).where(Message.direction == "inbound", Message.created_at >= since),
                                       Message.case_id, case_ids, narrowed).limit(20000)))
        runs = s.scalar(_only(select(func.count()).select_from(AgentRun).where(AgentRun.started_at >= since),
                              AgentRun.case_id, case_ids, narrowed)) or 0
        incidents_today = s.scalar(select(func.count()).select_from(Incident).where(Incident.org_id == org,
                                                                                      Incident.first_seen >= since)) or 0
        open_incidents = list(s.scalars(select(Incident).where(Incident.org_id == org, Incident.status != "resolved")
                                        .order_by(Incident.last_seen.desc()).limit(5)))
        kq = scope.filter_knowledge(select(func.count()).select_from(Knowledge).where(Knowledge.org_id == org))
        if product is not None:
            kq = kq.where(Knowledge.product_id == product.id)
        verified = s.scalar(kq.where(Knowledge.status == "verified")) or 0
        proposed = s.scalar(kq.where(Knowledge.status == "proposed")) or 0
        knowledge_today = s.scalar(kq.where(Knowledge.created_at >= since)) or 0
    pending = [d for d in athena.dispatcher.pending(scope=scope)
               if product is None or _draft_product(athena, d) == product.id]

    # A ticket brought in from the helpdesk (issue #180) is no new case today, and its wait didn't start at the bring-in
    customer_cases = [c for c in created if c.kind == "customer" and brought_in_at(c) is None]
    due = [c for c in customer_cases if c.first_response_at is not None or at - c.created_at > sla]
    inside = [c for c in due if c.first_response_at is not None and c.first_response_at - c.created_at <= sla]
    hats = {
        "triage": len(customer_cases),
        "care": sum(1 for d in drafts_today if d.kind in ("reply", "followup", "ack", "notice")),
        "investigation": runs,
        "dev": sum(1 for d in drafts_today if d.kind == "dev_issue"),
        "monitoring": incidents_today,
        "knowledge": knowledge_today,
        "community": sum(1 for c in created if c.kind == "community"),
        "web": sum(1 for c in created if c.kind == "web_change"),
    }
    top = max(hats.values()) or 1
    first = (principal.name or principal.id or "").split()[0] if (principal.name or principal.id) else ""
    out: dict[str, Any] = {
        "date": _day_label(at.replace(tzinfo=UTC).astimezone(zone)),
        "greeting": greeting(zone, at), "first_name": first,
        "since": since.isoformat() + "Z", "timezone": str(zone.key),
        "scope_line": _scope_line(athena, products, product, scope),
        "project": {"id": product.id, "name": product.name or product.slug} if product else None,
        "duty": duty(athena, at),
        "stats": {
            "cases_in": len(customer_cases),
            "drafts_written": len(drafts_today), "waiting": len(pending),
            "sla": {"inside": len(inside), "due": len(due), "minutes": athena.config.policy.first_response_minutes,
                    "percent": round(100 * len(inside) / len(due)) if due else None},
            "knowledge_verified": verified, "knowledge_to_review": proposed,
        },
        "by_hour": _by_hour(inbound, zone, since, at),
        "waiting_for_you": [_waiting_row(athena, principal, d) for d in pending[:5]],
        "incidents": [{"id": i.id, "title": i.title, "status": i.status, "severity": i.severity} for i in open_incidents],
        "hats": [{"key": k, "label": label, "count": hats[k], "width": round(100 * hats[k] / top)} for k, label in HATS if hats[k]],
        "checklist": checklist(athena, principal, proposed=proposed),
        "system": system_status(athena, at),
        "team": whos_on_what(athena, principal, product.id if product else None, at),
    }
    rows = coverage_rows(athena, principal, product.id if product else None, at)
    if rows is not None:  # alone mode (features.off_hours): who is on shift per product
        out["coverage"] = rows
    return out


def coverage_rows(athena: Athena, principal: Principal, product_id: str | None = None,
                  at: datetime | None = None) -> list[dict[str, Any]] | None:
    """Alone mode for each product this person sees (or the one picked), alone ones first, labels in their time zone:
    coverage.status() as JSON. None while features.off_hours is off, so the overview stays as it was."""
    from . import coverage

    if not coverage.active(athena):
        return None
    zone = zone_for(athena, principal)
    products: list[Any] = _visible_products(athena, principal)
    if product_id:
        products = [p for p in products if p.id == product_id]
    elif not products and not athena.products.all():
        products = [None]  # no products yet: Athena covers every inbox, so one line for all of them
    rows = [coverage.to_json(coverage.status(athena, p, at, zone=zone)) for p in products]
    return sorted(rows, key=lambda r: (not r["alone"], (r["product"] or "").lower()))


def whos_on_what(athena: Athena, principal: Principal, product_id: str | None, at: datetime) -> dict[str, Any]:
    """Round 10: who has which waiting customers (oldest wait first, nobody's on top), and who replied over the last
    7 days, how fast (reply_stats.py). Only cases the person may see."""
    from .events import OPEN_STATUSES
    from .owner_sla import minutes_words
    from .reply_stats import by_person, replies

    scope = scope_for(principal)
    org = athena.config.organization_id
    with athena.db.session() as s:
        stmt = scope.filter_cases(select(Case).where(Case.org_id == org, Case.kind == "customer",
                                                     Case.status.in_(OPEN_STATUSES), Case.waiting_since.is_not(None)))
        if product_id:
            stmt = stmt.where(Case.product_id == product_id)
        waiting = list(s.scalars(stmt.limit(2000)))
        seen = scope.filter_cases(select(Case.id).where(Case.org_id == org, Case.kind == "customer"))
        if product_id:
            seen = seen.where(Case.product_id == product_id)
        visible = set(s.scalars(seen.limit(50000)))
    owners: dict[str, list[Case]] = {}
    for c in waiting:
        owners.setdefault(c.assignee or "", []).append(c)
    rows = []
    for who, cs in owners.items():
        oldest = min(c.waiting_since for c in cs if c.waiting_since)
        person = athena.identity.get(who) if who else None
        rows.append({"who": who or None, "name": "Nobody" if not who else ((person.name or person.id) if person else who),
                     "waiting": len(cs), "oldest_minutes": round((at - oldest).total_seconds() / 60),
                     "oldest_words": minutes_words((at - oldest).total_seconds() / 60)})
    rows.sort(key=lambda r: (r["who"] is not None, -r["oldest_minutes"]))
    return {"owners": rows, "replies": by_person(athena, replies(athena, at - timedelta(days=7), at, case_ids=visible)),
            "days": 7}


def _day_label(local: datetime) -> str:
    return f"{local:%A}, {local.day} {local:%B}"


def _only(stmt: Any, column: Any, case_ids: Any, narrowed: bool) -> Any:
    return stmt.where(column.in_(case_ids)) if narrowed else stmt


def _visible_products(athena: Athena, principal: Principal) -> list[Any]:
    from .access import projects_for

    try:
        return projects_for(athena.db, principal, team_scope=getattr(athena, "access", None) is not None)
    except Exception:
        return athena.products.all()


def _draft_product(athena: Athena, d: Draft) -> str | None:
    if not d.case_id:
        return None
    with athena.db.session() as s:
        case = s.get(Case, d.case_id)
        return case.product_id if case else None


def _scope_line(athena: Athena, products: list[Any], product: Any, scope: Scope) -> str:
    if product is not None:
        inboxes = sorted({c.name for c in athena.connectors.with_capability("deliver")})
        return f"{product.name or product.slug} only." + (f" Inboxes: {', '.join(inboxes)}." if inboxes else "")
    if not products:
        return "No products yet. Athena works every inbox until you add one."
    if len(products) == 1:
        return f"Today across {products[0].name or products[0].slug}."
    return f"Today across your {len(products)} products."


def _by_hour(times: list[datetime], zone: ZoneInfo, since: datetime, at: datetime) -> dict[str, Any]:
    """Inbound customer messages per local hour today, from midnight to the current hour."""
    hours = max(1, int((at - since).total_seconds() // 3600) + 1)
    counts = [0] * min(hours, 24)
    for t in times:
        i = int((t - since).total_seconds() // 3600)
        if 0 <= i < len(counts):
            counts[i] += 1
    first = next((i for i, n in enumerate(counts) if n), len(counts) - 1)
    first = max(0, min(first, len(counts) - 6))  # show at least six hours
    shown = counts[first:]
    top = max(shown) or 1
    start = since.replace(tzinfo=UTC).astimezone(zone)
    return {"total": sum(counts), "max": max(shown),
            "bars": [{"label": (start + timedelta(hours=first + i)).strftime("%H:00"), "count": n,
                      "height": round(100 * n / top)} for i, n in enumerate(shown)]}


def _waiting_row(athena: Athena, principal: Principal, d: Draft) -> dict[str, Any]:
    case_title, customer = "", None
    if d.case_id:
        with athena.db.session() as s:
            case = s.get(Case, d.case_id)
            if case is not None:
                case_title = case.title
                cust = s.get(Customer, case.customer_id) if case.customer_id else None
                customer = (cust.name or cust.email) if cust else None
    word = KIND_WORDS.get(d.kind, d.kind.replace("_", " ").capitalize())
    if d.kind in ("reply", "followup") and customer:
        title = f"{word} to {customer.split()[0]}"
    elif d.kind == "action" and (d.action or {}).get("tool"):
        title = f"Run {(d.action or {}).get('tool')}"
    elif d.kind == no_reply.KIND:
        title = no_reply.title((d.meta or {}).get("no_reply", {}).get("category"))
    elif d.subject:
        title = f"{word}: {d.subject}"
    else:
        title = word
    level = int(d.required_level or 0)
    return {"id": d.id, "title": title, "meta": case_title or (d.internal_summary or "")[:120], "level": level,
            "level_words": LEVEL_WORDS.get(level, f"Level {level}"), "kind": d.kind, "href": f"/drafts/{d.id}",
            "can_approve": athena.policy.can_approve(principal, level)}


# ----- make Athena better --------------------------------------------------------------------------------------------


def checklist(athena: Athena, principal: Principal, *, proposed: int | None = None) -> dict[str, Any]:
    """What would make Athena better, each item from real state. Admins and Leads see setup items; others see what's
    theirs."""
    items: list[dict[str, Any]] = []
    admin = permissions.allows(principal, "settings")  # setup items: who changes Settings (Admins and Leads by default)
    if proposed is None:
        with athena.db.session() as s:
            proposed = s.scalar(scope_for(principal).filter_knowledge(select(func.count()).select_from(Knowledge)
                                .where(Knowledge.status == "proposed"))) or 0
    with athena.db.session() as s:
        verified = s.scalar(scope_for(principal).filter_knowledge(select(func.count()).select_from(Knowledge)
                            .where(Knowledge.status == "verified"))) or 0
    # The teach page is for whoever adds products' sources, and only while products learn (product_onboarding).
    teacher = permissions.allows(principal, "products") and athena.config.feature("product_onboarding")
    if proposed:
        items.append({"key": "knowledge", "done": False, "href": "/knowledge",
                      "label": f"Verify {proposed} proposed {'entry' if proposed == 1 else 'entries'}"})
    elif not verified:
        items.append({"key": "knowledge", "done": False, "href": "/products/teach" if teacher else "/knowledge",
                      "label": "Athena has no knowledge yet"})
    else:
        items.append({"key": "knowledge", "done": True, "href": "/knowledge", "label": "Proposed knowledge verified"})
    has_products = bool(athena.products.all())
    if teacher and has_products:
        rows = coverage(athena, scope_for(principal))
        untaught = [r for r in rows if r["state"] == "none"]  # busiest first
        if rows:
            items.append({"key": "teach", "done": not untaught, "href": "/products/teach",
                          "label": f"Teach Athena {len(untaught)} of {len(rows)} products (start with {untaught[0]['name']})"
                          if untaught else "Athena knows every product"})
    elif teacher or admin:
        items.append({"key": "project", "done": has_products, "href": "/products",
                      "label": "Your first product is set up" if has_products else "Add your first product"})
    if admin:
        model_ok = bool(model_health.team_model(athena)["available"])
        items.append({"key": "model", "done": model_ok, "href": "/settings/health",
                      "label": "Athena can reach her model" if model_ok else "Give Athena a model"})
        inbox = bool(athena.connectors.with_capability("deliver"))
        items.append({"key": "inbox", "done": inbox, "href": "/settings/connectors",
                      "label": "A customer inbox is connected" if inbox else "Connect a customer inbox"})
        team = bool(athena.connectors.with_capability("notify"))
        items.append({"key": "team", "done": team, "href": "/settings/connectors",
                      "label": "A team channel is connected" if team else "Connect a team channel"})
        accounts = getattr(athena, "accounts", None)
        if accounts is not None:
            users = accounts.list(include_disabled=False)
            unused = [u for u in users if u.must_change_password and accounts.temp_password_age(u) is not None]
            if len(users) <= 1:
                items.append({"key": "invite", "done": False, "href": "/settings/users", "label": "Invite your team"})
            elif unused:
                n = len(unused)
                items.append({"key": "invites", "done": False, "href": "/settings/users",
                              "label": f"Share {n} invite{'s' if n != 1 else ''} not used yet"})
            else:
                items.append({"key": "invite", "done": True, "href": "/settings/users", "label": "Your team has signed in"})
            access = getattr(athena, "access", None)
            if access is not None:
                has_teams = bool(access.teams())
                items.append({"key": "teams", "done": has_teams, "href": "/settings/teams",
                              "label": "People are in teams" if has_teams else "Put people in teams"})
    done = sum(1 for i in items if i["done"])
    items.sort(key=lambda i: i["done"])
    return {"items": items, "done": done, "total": len(items)}


# ----- system status -------------------------------------------------------------------------------------------------


def system_status(athena: Athena, at: datetime | None = None) -> dict[str, Any]:
    """The few things that say Athena can work: model, each connector's last poll or test, MCP servers."""
    at = at or now()
    rows: list[dict[str, Any]] = []
    bad = 0
    model_ok = bool(model_health.team_model(athena)["available"])
    bad += 0 if model_ok else 1
    rows.append({"name": "Model", "brand": _model_brand(athena), "icon": "cpu", "ok": model_ok,
                 "value": "Ready" if model_ok else "No model access"})
    for c in athena.connectors.all():
        poll = athena.db.kv_get("connector_poll", c.name) or {}
        test = athena.db.kv_get("connector_test", c.name) or {}
        failed = poll.get("ok") is False or test.get("ok") is False
        bad += 1 if failed else 0
        when = poll.get("at") or test.get("checked_at")
        value = "Failing" if failed else (ago_iso(when, at) if when else ("Waiting for events" if "webhook" in c.capabilities else "Not checked yet"))
        rows.append({"name": c.name, "brand": _brand(c.type), "icon": "plug", "ok": not failed, "value": value, "type": c.type})
    mcp = getattr(athena, "mcp", None)
    connected = len(getattr(mcp, "connections", []) or []) if mcp is not None else 0
    configured = len(athena.config.mcp_servers)
    if configured:
        down = configured - connected
        bad += 1 if down > 0 else 0
        rows.append({"name": "MCP servers", "brand": None, "icon": "server", "ok": down <= 0,
                     "value": f"{connected} running" + (f" · {down} down" if down > 0 else "")})
    headline = "Everything connected" if not bad else f"{bad} need{'s' if bad == 1 else ''} attention"
    return {"ok": not bad, "bad": bad, "headline": headline, "rows": rows}


def _brand(kind: str) -> str | None:
    from .web.brands import BRANDS

    slug = {"monitoring": "uptime-kuma", "webwatch": None, "fake": None}.get(kind, kind)
    return slug if slug and slug in BRANDS else None


def _model_brand(athena: Athena) -> str | None:
    from .web.brands import BRANDS

    provider = str(getattr(athena.config.model, "provider", "") or "")
    slug = {"anthropic": "claude", "claude-code": "claude", "openai": "openai", "codex": "openai"}.get(provider, provider)
    return slug if slug in BRANDS else None
