"""The inbox by channel and the console's notifications (redesign round 2, slice "inbox").

Installed from web/app.py with one call; returns the inbox handler, which the home page (web/overview.py) falls back to.
- GET  /inbox                       new tickets, live chats and queries with 14-day charts; medians to first response and to
                                    resolution with their trend; waiting for you, resolved, follow-ups due; open incidents;
                                    open cases with All · Tickets · Live chats · Queries chips (?kind=tickets|live-chats|queries).
                                    Narrowed by the person's scope and the project picked in the switcher.
- GET  /notifications               everything in the bell, newest first (templates/notifications.html)
- GET  /api/me/notifications        the same as JSON: {"items": [...], "unread": n, "seen_at": iso | null} (?limit=)
- POST /notifications/seen          mark everything read (form, CSRF token), back to ?next or the page
- POST /api/me/notifications/seen   the same for the chat app; optional {"at": iso} to mark read up to that time
Jinja global `notifications(request, me)` -> {"items", "unread"}, for templates/_notifications_menu.html (the bell).
The numbers come from athena/inbox_stats.py and the items from athena/notifications.py; charts from web/charts.py.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from fastapi import Body, Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select

from .. import model_health
from .. import notifications as notes
from ..db import Incident, now
from ..helpdesk import wants_attention
from ..identity import Principal
from ..inbox_stats import BY_SLUG, KINDS, LABEL, PLURAL, SLUG, ago_words, duration_words, inbox_stats, open_cases
from ..scope import scope_for
from . import charts
from .ui import current_project_id, shell_projects

if TYPE_CHECKING:
    from ..runtime import Athena

ICONS = {"approval": "check-circle", "new_cases": "inbox", "assigned": "user", "incident": "alert-triangle",
         "auto_send": "send", "send_failed": "alert-circle", "withdrawn": "alert-triangle", "knowledge": "book", "password": "key"}


BELL_SECONDS = 20


def _when(at: datetime) -> str:
    words = ago_words(at.astimezone(UTC).replace(tzinfo=None), now())
    return "just now" if words == "under a minute" else f"{words} ago"


def _shell(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{**i, "icon": ICONS.get(i["kind"], "bell"), "when": _when(i["at"])} for i in items]


def install(app: FastAPI, athena: Athena, *, templates: Jinja2Templates, page: Callable[..., HTMLResponse],
            require: Callable[..., Principal], check_csrf: Callable[[Any, str], None]) -> Callable[..., Any]:

    # The bell renders on every page and htmx fragment: each person's is worked out at most every BELL_SECONDS, and
    # afresh once they mark it read (the cached copy remembers which "seen" time it was worked out for).
    bells: dict[str, tuple[float, Any, dict[str, Any]]] = {}

    def bell(request: Request, me: Any) -> dict[str, Any]:
        if me is None:
            return {"items": [], "unread": 0}
        seen = notes.seen_at(athena, me.id)
        held = bells.get(me.id)
        if held is None or held[0] < time.monotonic() or held[1] != seen:
            held = (time.monotonic() + BELL_SECONDS, seen, notes.summary(athena, me, limit=8))
            bells[me.id] = held
        data = held[2]
        return {"items": _shell(data["items"]), "unread": data["unread"]}

    templates.env.globals["notifications"] = bell
    app.state.console_templates = templates  # lets tests render the bell partial on its own
    templates.env.filters["duration"] = duration_words

    def project_for(request: Request, p: Principal) -> dict[str, Any] | None:
        wanted = current_project_id(request)
        return next((x for x in shell_projects(request, p) if x["id"] == wanted), None) if wanted else None

    async def inbox(request: Request, r: Principal = Depends(require)) -> HTMLResponse:
        project = project_for(request, r)
        pid = project["id"] if project else None
        kind = BY_SLUG.get(request.query_params.get("kind", ""))
        st = inbox_stats(athena, r, product_id=pid)
        rows, counts = open_cases(athena, r, product_id=pid, kind=kind)
        with athena.db.session() as s:
            incidents = list(s.scalars(select(Incident).where(Incident.org_id == athena.config.organization_id,
                                                              Incident.status != "resolved")
                                       .order_by(Incident.last_seen.desc()).limit(20)))
        cases, _ = athena.attention_queue()
        figures = {k["key"]: charts.columns(k["series"], title=f"{k['label']}, last {st['chart_days']} days", noun=k["noun"],
                                            uid=f"ch-{k['key']}", empty=f"No {k['plural'].lower()} in {st['chart_days']} days")
                   for k in st["kinds"]}
        fr, tr = st["first_response"], st["resolution"]
        figures["first_response"] = charts.trend(fr["series"], title="Median first response by day", target=fr["target"],
                                                 uid="ch-fr", empty=f"No first responses in {st['chart_days']} days")
        figures["resolution"] = charts.trend(tr["series"], title="Median time to resolution by day", uid="ch-tr",
                                             empty=f"Nothing resolved in {st['chart_days']} days")
        figures["resolved"] = charts.columns(st["resolved"]["series"], title=f"Resolved, last {st['chart_days']} days",
                                             noun=("case", "cases"), uid="ch-res", height=32,
                                             empty=f"Nothing resolved in {st['chart_days']} days")
        w = st["waiting"]
        figures["waiting"] = charts.segments([(b["label"], b["count"], key) for b, key in zip(w["buckets"], ("soft", "accent", "warn"), strict=True)],
                                             title="Drafts waiting for you, by how long", uid="ch-wait", noun=("draft", "drafts"))
        f = st["followups"]
        figures["followups"] = charts.segments([("Overdue", f["overdue"], "bad"), ("Next 24 hours", f["upcoming"], "accent")],
                                               title="Follow-ups due in the next 24 hours", uid="ch-fu", noun=("follow-up", "follow-ups"))
        return page(request, "inbox.html", r, st=st, figures=figures, rows=rows, counts=counts, kind=kind,
                    kinds=[{"key": k, "slug": SLUG[k], "label": PLURAL[k], "one": LABEL[k]} for k in KINDS],
                    project=project, incidents=incidents,
                    attention={c.id for c in cases if wants_attention(c)},  # issue #180: not a quiet brought-in ticket
                    model_callout=model_health.callout(athena), can_see_cases=scope_for(r).cases)

    app.add_api_route("/inbox", inbox, methods=["GET"], response_class=HTMLResponse)

    # ----- notifications ----------------------------------------------------------------------------------------------

    @app.get("/notifications", response_class=HTMLResponse)
    async def notifications_page(request: Request, r: Principal = Depends(require)) -> HTMLResponse:
        items = _shell(notes.for_principal(athena, r, limit=50))
        return page(request, "notifications.html", r, items=items, unread=sum(1 for i in items if i["unread"]),
                    seen_at=notes.seen_at(athena, r.id))

    @app.get("/api/me/notifications", tags=["notifications"])
    async def api_notifications(limit: int = 20, r: Principal = Depends(require)) -> dict[str, Any]:
        """Your notifications, newest first: {items: [{id, kind, title, detail, href, at, tone, unread}], unread, seen_at}."""
        everything = notes.for_principal(athena, r, limit=200)
        seen = notes.seen_at(athena, r.id)
        return {"items": [notes.as_json(i) for i in everything[:max(1, min(limit, 100))]],
                "unread": sum(1 for i in everything if i["unread"]),
                "seen_at": seen.isoformat().replace("+00:00", "Z") if seen else None}

    @app.post("/notifications/seen", include_in_schema=False)
    async def notifications_seen(token: str = Form(""), next: str = Form("/notifications"),
                                 r: Principal = Depends(require)) -> RedirectResponse:
        from .auth import safe_next

        check_csrf(r, token)
        notes.mark_seen(athena, r.id)
        return RedirectResponse(safe_next(next), status_code=303)

    @app.post("/api/me/notifications/seen", tags=["notifications"])
    async def api_notifications_seen(payload: dict[str, Any] | None = Body(None), r: Principal = Depends(require)) -> dict[str, Any]:
        """Mark your notifications read: everything up to now, or up to {"at": "<ISO time>"}."""
        at = None
        if payload and payload.get("at"):
            try:
                at = datetime.fromisoformat(str(payload["at"]).replace("Z", "+00:00"))
            except ValueError as e:
                raise HTTPException(422, "at is an ISO time, like 2026-11-16T09:30:00Z") from e
            at = at if at.tzinfo else at.replace(tzinfo=UTC)
        seen = notes.mark_seen(athena, r.id, at)
        unread = sum(1 for i in notes.for_principal(athena, r, limit=200) if i["unread"])
        return {"seen_at": seen.isoformat().replace("+00:00", "Z"), "unread": unread}

    return inbox
