"""HTTP surface: webhooks in, the approval console, a JSON API, and ElevenLabs voice tools."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import logging
import os
import secrets
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select

from .. import attachments, model_health, observability, permissions, ticket_changes, verification
from ..connectors.base import WebhookReply
from ..db import AgentRun, Case, Customer, Draft, Incident, IncidentResource, Knowledge, Message, Product, now
from ..dispatch import DispatchError
from ..events import InboundEvent
from ..evidence import confidence_line, rows
from ..identity import Principal, read_only, read_only_words
from ..knowledge import NO_PRODUCT
from ..reports import metrics
from ..runtime import Athena
from ..scope import scope_for
from ..secretbox import SecretBoxError
from ..timefmt import iso_z as _iso
from ..tools import case_snapshot
from . import agent as agent_web
from . import attachments as attachments_web
from . import backups as backups_page
from . import companions, config_page, connections, embed, ui
from . import issues as issues_web
from . import overview as overview_web
from . import posting as posting_web
from . import products as products_web
from . import releases as releases_web
from . import storage as storage_page
from .auth import CheckOnArrival, WebAuth
from .automation_api import automation_router
from .autosend_api import autosend_router
from .chat import WebChat
from .feedback_api import feedback_public_router, feedback_router
from .flags_api import flags_router
from .knowledge import can_assign, is_lead, may_propose, may_read
from .metrics_api import metrics_router
from .recheck_api import recheck_router, withdrawn_on_case
from .search_api import search_router
from .techwatch_api import techwatch_router
from .views_api import views_router

log = logging.getLogger("athena.web")
Reviewer = Principal  # who the console's `reviewer` dependency returns (athena.identity), however they signed in
HERE = Path(__file__).parent


def create_app(athena: Athena, *, run_loop: bool = True) -> FastAPI:
    # From the server key, so a form rendered by one worker (or before a restart) is accepted by another.
    try:
        csrf_secret = athena.secret_box.derive("csrf")
    except (SecretBoxError, OSError):  # no key, or its file can't be read or made
        log.warning("the server key can't be read: form tokens change on every restart")
        csrf_secret = secrets.token_bytes(32)

    @asynccontextmanager
    async def lifespan(app: FastAPI):  # type: ignore[no-untyped-def]
        await athena.start()
        stop = asyncio.Event()
        loop_task = asyncio.create_task(athena.run_forever(stop)) if run_loop else None
        yield
        stop.set()
        if loop_task:
            await loop_task
        await athena.stop()

    app = FastAPI(title="Athena", lifespan=lifespan, docs_url="/api/docs")
    app.add_middleware(CheckOnArrival)  # first, so it is the innermost
    if athena.config.web.cors_origins:
        app.add_middleware(CORSMiddleware, allow_origins=athena.config.web.cors_origins, allow_credentials=True,
                           allow_methods=["GET", "POST"], allow_headers=["authorization", "content-type"])
    chat = WebChat(athena)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.filters["evidence_rows"] = rows  # a draft's evidence is plain lines or {claim, source, link, checked}
    templates.env.filters["confidence_line"] = lambda d: confidence_line(  # the same words as on the chat cards
        {"confidence": d.confidence, "evidence": d.evidence, "verification": verification.view(d)})
    templates.env.filters["verification_view"] = verification.view  # the claim check of a draft's revision, if one ran
    templates.env.filters["ticket_line"] = ticket_changes.line  # issue 178: what a reply does to its helpdesk ticket
    templates.env.globals["sets_ticket"] = lambda name: bool(getattr(athena.connectors.get(name), "sets_ticket", False))
    templates.env.globals["ticket_kinds"], templates.env.globals["close_kinds"] = ticket_changes.TAG_KINDS, ticket_changes.CLOSE_KINDS

    @app.middleware("http")
    async def _revalidate_static(request: Request, call_next: Any) -> Response:
        response = await call_next(request)
        if request.url.path.startswith("/static/") and response.status_code == 200:
            # CSS and JS carry ?v=<version of the static folder>: a change is a new address, so keep them for good.
            # Images and fonts change rarely: an hour, then ask again. On a distant link each check costs a round trip.
            response.headers["Cache-Control"] = ("public, max-age=31536000, immutable" if request.query_params.get("v")
                                                 else "public, max-age=3600")
        elif request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    # ----- auth -------------------------------------------------------------------

    auth = WebAuth(athena, templates)

    def reviewer(request: Request) -> Reviewer:
        """The signed-in person: a session (accounts flag) or HTTP Basic with an athena.yaml reviewer's token."""
        return auth.require(request)

    def acting(r: Reviewer, perm: str = "approve") -> None:
        """Changing cases, drafts and knowledge takes the matching permission (Settings → Roles & permissions):
        working a case `work_cases`, deciding on a draft `approve`, adding knowledge `work_cases` or `knowledge`.
        Viewers (anyone read-only) only look."""
        if read_only(r):
            raise HTTPException(403, read_only_words(r))
        if perm == "knowledge":
            if not may_propose(r):
                raise HTTPException(403, "your role can read knowledge but not change it")
        elif perm == "approve" and not athena.policy.is_reviewer(r):
            raise HTTPException(403, "your role reads drafts but doesn't approve them")
        elif perm != "approve" and permissions.lacks(r, perm):
            raise HTTPException(403, permissions.only_words(perm))

    def visible_case(r: Reviewer, case_id: str) -> None:
        """Another team's case (PRD R18) is "not found", the same as a case that doesn't exist."""
        with athena.db.session() as s:
            if not scope_for(r).allows_case(s.get(Case, case_id)):
                raise HTTPException(404, f"unknown case {case_id}")

    def visible_knowledge(r: Reviewer, entry_id: str) -> Knowledge:
        """One of their products' entries (an entry with no product: Admins only); anything else is "not found"."""
        with athena.db.session() as s:
            k = s.get(Knowledge, entry_id)
        if k is None or k.org_id != athena.config.organization_id or not may_read(athena.identity.get(r.id) or r, k):
            raise HTTPException(404, "no such knowledge entry")
        return k

    def knowledge_product_of(r: Reviewer, value: str | None) -> Product:
        """A product named in a request (its id, slug or name) that this person may read and add knowledge to."""
        found = athena.products.find(value)
        if found is None or not scope_for(athena.identity.get(r.id) or r).allows_knowledge(found.id):
            raise HTTPException(404, "no such product")
        return found

    def csrf(r: Reviewer) -> str:
        return hmac.new(csrf_secret, r.id.encode(), hashlib.sha256).hexdigest()

    def check_csrf(r: Reviewer, token: str) -> None:
        if not hmac.compare_digest(csrf(r), token or ""):
            raise HTTPException(403, "bad CSRF token; reload the page")

    def intake_auth(request: Request) -> None:
        token = athena.config.web.intake_token
        if not token or not hmac.compare_digest(request.headers.get("authorization", ""), f"Bearer {token}"):
            raise HTTPException(401, "bad intake token")

    def page(request: Request, name: str, r: Reviewer, **ctx: Any) -> HTMLResponse:
        return templates.TemplateResponse(request, name, {"me": r, "csrf": csrf(r), "org": athena.config.organization_name,
                                                          "pending_count": len(athena.dispatcher.pending(scope=scope_for(r))),
                                                          "features": athena.config.features,
                                                          "chat": True, "accounts": auth.on,
                                                          "teams_on": athena.access is not None,
                                                          "connectors_on": athena.connector_store is not None,
                                                          "inbound_on": athena.inbound is not None,
                                                          "setup_on": athena.setup is not None,
                                                          "setup_pending": athena.setup is not None and r.role == "admin"
                                                          and not athena.setup.complete(),
                                                          "background_on": athena.background is not None, **ctx})

    embed.install(app, athena)  # the chat app is the front door: framed pages lose the console shell (web/embed.py)
    ui.install(app, athena, templates, require=auth.require, page=page)  # the shell's icons, brands, avatars, projects; GET /project
    auth.install(app, page=page, csrf=csrf, check_csrf=check_csrf)  # sign-in, your account, Settings → Users and Access
    config_page.install(app, athena, auth=auth, page=page, check_csrf=check_csrf)  # Settings → Configuration, restart
    if athena.accounts is not None:  # Settings → Roles & permissions (round 9)
        from .roles_page import install as install_roles

        install_roles(app, athena, auth=auth, page=page, check_csrf=check_csrf)
    if athena.accounts is not None and athena.config.feature("remote_mcp"):  # /mcp and its OAuth routes (PRD R17)
        from .remote_mcp import install as install_remote_mcp

        install_remote_mcp(app, athena, auth=auth, page=page, check_csrf=check_csrf)
    if athena.accounts is not None and athena.background is not None:  # Settings → Background
        from .background import install as install_background

        install_background(app, athena, auth=auth, page=page, check_csrf=check_csrf)
    storage_page.install(app, athena, auth=auth, page=page, check_csrf=check_csrf)  # Settings → Storage (Admins)
    backups_page.install(app, athena, auth=auth, page=page, check_csrf=check_csrf)  # Settings → Backups (Admins)
    companions.install(app, athena, page=page, require=auth.require, check_csrf=check_csrf)  # Phase 3 §4 (flags inside)
    connections.install(app, athena, page=page, require=auth.require, check_csrf=check_csrf)  # Settings → Connections
    agent_web.install(app, athena, page=page, require=auth.require, check_csrf=check_csrf)  # /welcome, /morning, C1, C2

    # ----- machine endpoints --------------------------------------------------------

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        """Anyone may read this (deploy/release.sh, uptime checks), so it says what is down in a few fixed words, never a
        provider's own error text, and counts owners' AI without naming anyone (Settings → Health names them)."""
        team = model_health.team_model(athena)
        out: dict[str, Any] = {
            "ok": True, "model": team["model"], "model_available": team["available"],
            "model_reason": team["words"], "model_down_since": team["since"],
            "connectors": [{"name": c.name, "type": c.type} for c in athena.connectors.all()],
            "tools": len(athena.toolbox.tools)}
        if model_health.owners_in_use(athena):
            out["owner_ai"] = model_health.owner_counts(model_health.owners(athena))
        if athena.config.feature("jev"):  # reachable or not, in fixed words; spend and the provider's text stay on Health
            out["jev"] = model_health.jev(athena, public=True)
        return out

    @app.post("/webhooks/{name}", response_model=None)
    async def webhook(name: str, request: Request) -> Any:
        conn = athena.connectors.get(name)
        if conn is None or "webhook" not in conn.capabilities:
            raise HTTPException(404, "no such webhook")
        body = await request.body()
        try:
            got = await conn.handle_webhook(body, {k.lower(): v for k, v in request.headers.items()})
        except PermissionError as e:
            raise HTTPException(401, str(e)) from e
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        reply = got if isinstance(got, WebhookReply) else None
        results = [await athena.ingest(ev) for ev in (reply.events if reply else got)]
        if reply is not None:  # the caller wants its own answer (Slack challenge, modal close, slash command)
            if reply.body is None:
                return Response(status_code=200)
            return PlainTextResponse(reply.body) if isinstance(reply.body, str) else JSONResponse(reply.body)
        return {"accepted": sum(not r.deduped for r in results), "duplicates": sum(r.deduped for r in results),
                "cases": [r.case_id for r in results if r.case_id], "incidents": [r.incident_id for r in results if r.incident_id]}

    if athena.inbound is not None:  # features.inbound_webhooks: POST /webhooks/in/<id>, /api/webhook-endpoints, Settings → Webhooks
        from .inbound_api import install as install_inbound

        install_inbound(app, athena, page=page, require=auth.require, client_ip=auth.client_ip, check_csrf=check_csrf)

    @app.post("/webhooks/pager/{page_id}/ack", response_model=None)
    async def pager_phone_ack(page_id: str, request: Request) -> Any:
        """Twilio posts here when the paged person presses a key on the call (connectors/pager.py). The URL carries a
        token only that call had, so nobody else can acknowledge for them."""
        from ..connectors.pager import PageError

        person, token = request.query_params.get("person", ""), request.query_params.get("t", "")
        if not athena.pager.enabled or not athena.pager.ack_token_ok(page_id, person, token):
            raise HTTPException(404, "no such page")
        form = await request.form()
        if str(form.get("Digits") or ""):
            try:
                said = await athena.pager.ack(page_id, person, via="phone")
            except PageError as e:
                said = str(e)
        else:
            said = "No key was pressed. Athena will page the next person."
        twiml = f"<Response><Say>{html.escape(said)}</Say></Response>"
        return Response(content=twiml, media_type="application/xml")

    @app.post("/api/pages/{page_id}/ack")
    async def api_ack_page(page_id: str, r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        """A person takes a page from the console or the API: nobody else is paged."""
        from ..connectors.pager import PageError

        try:
            return {"said": await athena.pager.ack(page_id, r.id, via="api")}
        except PageError as e:
            raise HTTPException(404 if "no such" in str(e) else 409, str(e)) from e

    @app.post("/webhooks/n8n/result/{call}")
    async def n8n_result(call: str, request: Request) -> dict[str, Any]:
        """An n8n workflow posts its result back (the callback_url Athena sent with the call): noted on the case."""
        try:
            body = await request.json()
        except ValueError:
            body = (await request.body()).decode("utf-8", "replace")
        try:
            return {"ok": True, "said": athena.n8n.result(call, request.query_params.get("t", ""), body)}
        except PermissionError:
            raise HTTPException(404, "no such call") from None

    @app.post("/api/events", dependencies=[Depends(intake_auth)])
    async def post_event(ev: InboundEvent) -> dict[str, Any]:
        r = await athena.ingest(ev)
        return {"event_id": r.event_id, "deduped": r.deduped, "case_id": r.case_id, "incident_id": r.incident_id}

    app.include_router(metrics_router(athena, auth))  # /metrics: features.observability, its own token (metrics_api.py)

    # ----- JSON API (reviewers) -----------------------------------------------------

    app.include_router(techwatch_router(athena, reviewer))  # /api/techwatch: features.vuln_watch
    app.include_router(feedback_router(athena, reviewer))  # /api/feedback: csat_survey, voice_of_customer, review_prompts
    app.include_router(feedback_public_router(athena))  # /feedback: customers' rating and opt-out pages (no sign-in)
    app.include_router(flags_router(athena, reviewer))  # /api/flags: features.risk_flags
    app.include_router(automation_router(athena, reviewer))  # /api/n8n-tools, /api/levels: n8n_tools, product_levels
    app.include_router(autosend_router(athena, reviewer))  # /api/me/auto-sends: features.auto_send
    app.include_router(recheck_router(athena, reviewer))  # /api/approvals/check and /dismiss (recheck.py)
    app.include_router(views_router(athena, reviewer))  # the chat app's Athena views: /api/inbox/stats, /api/me/now, ...
    app.include_router(search_router(athena, reviewer, page))  # /api/search (search.py) and /incidents/{id}

    @app.get("/api/inbox")
    async def api_inbox(r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        """What needs attention now: the proactive loop's queue, for the dashboard."""
        cases, incidents = athena.attention_queue()
        scope = scope_for(athena.identity.get(r.id))
        cases = [c for c in cases if scope.allows_case(c)]
        with athena.db.session() as s:
            return {"cases": _case_rows(s, cases), "incidents": _incident_rows(s, incidents),
                    "pending_approvals": len(athena.dispatcher.pending(scope=scope)),
                "model_available": model_health.team_model(athena)["available"]}

    @app.get("/api/cases")
    async def api_cases(status: str | None = None, r: Reviewer = Depends(reviewer)) -> list[dict[str, Any]]:
        with athena.db.session() as s:
            stmt = scope_for(athena.identity.get(r.id)).filter_cases(select(Case).where(Case.org_id == athena.config.organization_id))
            stmt = stmt.where(Case.status == status) if status else stmt.where(Case.status != "closed")
            return _case_rows(s, list(s.scalars(stmt.order_by(Case.last_activity_at.desc()).limit(200))))

    @app.get("/api/cases/{case_id}")
    async def api_case(case_id: str, r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        try:
            snap = case_snapshot(athena, case_id, messages=200)
        except ValueError as e:
            raise HTTPException(404, str(e)) from e
        if not scope_for(athena.identity.get(r.id)).allows_case(snap["case"]):
            raise HTTPException(404, f"unknown case {case_id}")
        with athena.db.session() as s:
            pending = s.scalars(select(Draft).where(Draft.case_id == case_id, Draft.status == "pending")
                                .order_by(Draft.created_at.desc()).limit(20)).all()
        snap["drafts_pending"] = [athena.dispatcher.describe(d) for d in pending]
        snap["drafts_withdrawn"] = withdrawn_on_case(athena, case_id)  # who withdrew or dismissed each, when, why
        snap["suggested_owner"] = suggested_owner(r, case_id)
        snap["screenshots"] = [attachments.describe(x) for x in attachments.for_case(athena, case_id)]
        return snap

    @app.get("/api/cases/{case_id}/trace")
    async def api_case_trace(case_id: str, r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        """The case's timeline, step by step, with what each step cost and the total (trace.py, features.model_ledger)."""
        from .. import ledger, trace

        if not ledger.enabled(athena.config):
            raise HTTPException(404, "the trace is off (features.model_ledger)")
        try:
            snap = case_snapshot(athena, case_id, messages=1)
        except ValueError as e:
            raise HTTPException(404, str(e)) from e
        if not scope_for(athena.identity.get(r.id)).allows_case(snap["case"]):
            raise HTTPException(404, f"unknown case {case_id}")
        return trace.build(athena, case_id)

    def suggested_owner(r: Reviewer, case_id: str) -> dict[str, Any] | None:
        """Who Athena suggests for this unowned ticket (assign.py), and whether this person may assign them."""
        from ..assign import suggested_owner as suggested

        with athena.db.session() as s:
            uid = suggested(athena, s.get(Case, case_id))
        person = athena.identity.get(uid) if uid else None
        if person is None:
            return None
        may = not read_only(r) and not permissions.lacks(r, "work_cases")
        return {"id": person.id, "name": person.name or person.id, "you": person.id == r.id, "may_assign": may}

    @app.post("/api/cases/{case_id}/assign")
    async def api_assign_case(case_id: str, request: Request, r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        """Make someone on the ticket's inbox its owner, in Athena and (when Athena knows their FreeScout user) in
        FreeScout, the way their own "Take it" does. Takes `work_cases` and the ticket in this person's products."""
        from .. import owner_sla

        acting(r, "work_cases")
        visible_case(r, case_id)
        try:
            body = await request.json()
        except ValueError:
            body = None
        user_id = str((body if isinstance(body, dict) else {}).get("user") or "").strip()
        person = athena.identity.get(user_id) if user_id else None
        if person is None:
            raise HTTPException(422, "say who: {\"user\": <their id>}")
        try:
            said = await owner_sla.take(athena, case_id, person.id)
        except owner_sla.SlaError as e:
            said = str(e) if person.id == r.id else str(e).replace("your inboxes", "their inboxes")
            raise HTTPException(409, said) from e
        with athena.db.session() as s:
            assignee = s.get(Case, case_id).assignee
        if assignee != person.id:  # someone else already took it: theirs stands
            raise HTTPException(409, said)
        athena.db.audit(athena.config.organization_id, r.id, "case.assigned", case_id, to=person.id)
        if person.id != r.id:
            said = f"{person.name or person.id} owns it now." + (" Assign it to them in FreeScout too." if "FreeScout" in said else "")
        return {"said": said, "assignee": person.id}

    @app.post("/api/cases/{case_id}/work", status_code=202)
    async def api_work_case(case_id: str, r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        acting(r, "work_cases")
        visible_case(r, case_id)
        # "Draft a reply": a run as this person, on the team's AI or else their own Claude Code or Codex (draft_for).
        started = athena.queue_case(case_id, r.id)
        if started.get("reason") == "no such case":
            raise HTTPException(404, "no such case")
        athena.db.audit(athena.config.organization_id, r.id, "case.work_requested", case_id=case_id, via="api",
                        queued=started["queued"], **{"with": started.get("with")})
        return started

    @app.get("/api/incidents")
    async def api_incidents(status: str | None = None, r: Reviewer = Depends(reviewer)) -> list[dict[str, Any]]:
        with athena.db.session() as s:
            stmt = select(Incident).where(Incident.org_id == athena.config.organization_id)
            if status and status != "all":
                stmt = stmt.where(Incident.status == status)
            elif not status:
                stmt = stmt.where(Incident.status != "resolved")
            return _incident_rows(s, list(s.scalars(stmt.order_by(Incident.last_seen.desc()).limit(100))))

    @app.get("/api/incidents/{incident_id}")
    async def api_incident(incident_id: str, r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        with athena.db.session() as s:
            inc = s.get(Incident, incident_id)
            if inc is None or inc.org_id != athena.config.organization_id:
                raise HTTPException(404, "no such incident")
            out = _incident_rows(s, [inc])[0]
            out["resources"] = [{"resource": x.resource, "status": x.status, "last_message": x.last_message,
                                 "updated_at": _iso(x.updated_at)}
                                for x in s.scalars(select(IncidentResource).where(IncidentResource.incident_id == inc.id)
                                                   .order_by(IncidentResource.resource))]
            out["cases"] = _case_rows(s, list(s.scalars(scope_for(r).filter_cases(select(Case).where(Case.incident_id == inc.id))
                                                        .order_by(Case.created_at.desc()).limit(100))))
            return out

    @app.get("/api/drafts")
    async def api_drafts(r: Reviewer = Depends(reviewer)) -> list[dict[str, Any]]:
        return [athena.dispatcher.describe(d) for d in athena.dispatcher.pending(scope=scope_for(r))]

    @app.post("/api/drafts/{draft_id}/approve")
    async def api_approve(draft_id: str, payload: dict[str, Any], r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        try:
            d = await athena.dispatcher.approve(draft_id, r.id, revision=int(payload["revision"]),
                                                content_hash=str(payload.get("content_hash") or ""), note=payload.get("note", ""), via="api")
        except (DispatchError, KeyError) as e:
            raise HTTPException(409, str(e)) from e
        return {"id": d.id, "status": d.status}

    @app.post("/api/drafts/{draft_id}/reject")
    async def api_reject(draft_id: str, payload: dict[str, Any], r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        try:
            d = await athena.dispatcher.reject(draft_id, r.id, note=payload.get("note", ""), via="api")
        except DispatchError as e:
            raise HTTPException(409, str(e)) from e
        return {"id": d.id, "status": d.status}

    @app.post("/api/drafts/{draft_id}/edit")
    async def api_edit(draft_id: str, payload: dict[str, Any], r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        acting(r)
        try:
            body = payload["body"]
            ticket = await ticket_edit(draft_id, payload, r.id)
            d = athena.dispatcher.edit(draft_id, body=body, subject=payload.get("subject"), editor=r.id, ticket=ticket)
        except (DispatchError, KeyError, ValueError) as e:
            raise HTTPException(409, str(e)) from e
        return athena.dispatcher.describe(d)

    async def ticket_edit(draft_id: str, given: dict[str, Any], editor: str) -> tuple[dict[str, Any], list[str]] | None:
        """Issue 178: a reviewer's change to whether the reply closes the ticket and which tags it sets, checked against
        the helpdesk before the new revision is made. The edit's own checks come first (scope, pending, kind), so
        nobody reads a helpdesk's tags through a draft they can't edit. Raises ValueError for a tag the helpdesk
        doesn't have."""
        old = athena.dispatcher.editable(draft_id, editor)
        return await ticket_changes.revise(athena.connectors.get(old.connector), old.kind, old.meta, given)

    @app.get("/api/metrics")
    async def api_metrics(days: int = 7, r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        out = metrics(athena, days, scope=scope_for(r))
        if observability.enabled(athena):
            since = now() - timedelta(days=max(1, min(days, 90)))
            out["observability"] = observability.snapshot(athena, since=since, scope=scope_for(r))
        return out

    @app.get("/api/knowledge")
    async def api_knowledge(request: Request, status: str = "proposed", q: str = "", product: str = "",
                            r: Reviewer = Depends(reviewer)) -> list[dict[str, Any]]:
        """Knowledge of one product: `product` (id, slug or name), else the console's picked product (the top bar's Ask
        Athena), else every product this person may see. Never entries with no product (see /knowledge, Unassigned)."""
        scope = scope_for(athena.identity.get(r.id) or r)
        picked = ui.current_project_id(request)
        chosen = knowledge_product_of(r, product) if product else (
            athena.products.get(picked) if picked and scope.allows_knowledge(picked) else None)
        product_id = chosen.id if chosen else None
        with athena.db.session() as s:
            stmt = scope.filter_knowledge(select(Knowledge).where(Knowledge.org_id == athena.config.organization_id))
            if product_id:
                stmt = stmt.where(Knowledge.product_id == product_id)
            names = {x.id: x.name or x.slug for x in athena.products.all()}
            if q:
                ids = [h["id"] for h in athena.knowledge.search(q, product_id=product_id, products=scope.knowledge_products(),
                                                                include_proposed=True, limit=30)]
                rows = {k.id: k for k in s.scalars(stmt.where(Knowledge.id.in_(ids)))} if ids else {}
                return [_knowledge_row(rows[i], names) for i in ids if i in rows]
            if status != "all":
                stmt = stmt.where(Knowledge.status == status)
            return [_knowledge_row(k, names) for k in s.scalars(stmt.order_by(Knowledge.updated_at.desc()).limit(200))]

    @app.post("/api/knowledge/{entry_id}/status")
    async def api_knowledge_status(entry_id: str, payload: dict[str, Any], r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        status = payload.get("status")
        if status not in ("verified", "rejected", "deprecated"):
            raise HTTPException(422, "status must be verified, rejected or deprecated")
        acting(r, "knowledge")
        if not is_lead(athena.identity.get(r.id) or r):  # the console's rule (web/knowledge.py): a lead decides
            raise HTTPException(403, "only a lead can verify, reject or deprecate knowledge; propose it instead")
        visible_knowledge(r, entry_id)
        entry = athena.knowledge.set_status(entry_id, status, r.id)
        if entry is None:
            raise HTTPException(404, "no such knowledge entry")
        return {"id": entry.id, "status": entry.status}

    @app.get("/api/usage")
    async def api_usage(days: int = 7, r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        """Agent runs and tokens by model, by origin, and per day."""
        days = max(1, min(days, 90))
        since = now() - timedelta(days=days)
        with athena.db.session() as s:
            runs = s.execute(select(AgentRun.model, AgentRun.origin, AgentRun.started_at, AgentRun.input_tokens,
                                    AgentRun.output_tokens, AgentRun.error).where(AgentRun.started_at >= since)).all()

        def bucket(rows: list[Any]) -> dict[str, int]:
            return {"runs": len(rows), "errors": sum(1 for x in rows if x.error),
                    "input_tokens": sum(x.input_tokens for x in rows), "output_tokens": sum(x.output_tokens for x in rows)}

        def grouped(key: Any, name: str) -> list[dict[str, Any]]:
            groups: dict[str, list[Any]] = {}
            for x in runs:
                groups.setdefault(key(x), []).append(x)
            return [{name: k, **bucket(v)} for k, v in sorted(groups.items(), key=lambda kv: -len(kv[1]))]

        return {"window_days": days, "total": bucket(list(runs)),
                "by_model": grouped(lambda x: x.model or "unrecorded", "model"),
                "by_origin": grouped(lambda x: x.origin, "origin"),
                "daily": sorted(grouped(lambda x: x.started_at.date().isoformat(), "date"), key=lambda d: d["date"])}

    @app.get("/api/status")
    async def api_status(r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        menu = athena.brain.menu()
        policy = athena.config.policy
        return {"organization": athena.config.organization_name,
                "model": next(m for m in menu if m["default"]), "models": menu,
                "connectors": [{"name": c.name, "type": c.type, "capabilities": sorted(c.capabilities)} for c in athena.connectors.all()],
                "policy": {"human_approval_from": policy.human_approval_from, "auto_allowed_up_to": policy.auto_allowed_up_to,
                           "auto_acknowledge": policy.auto_acknowledge},
                "proactive": {"interval_seconds": athena.config.proactive.interval_seconds},
                "reviewer": {"id": r.id, "name": r.name, "max_level": r.max_level}}

    @app.post("/api/knowledge")
    async def api_add_knowledge(payload: dict[str, Any], r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        """A new entry in one product: `product_id` or `product` (id, slug or name), else the product of `case_id`.
        Without one it's refused (422): every knowledge entry belongs to a product."""
        acting(r, "knowledge")
        wanted = payload.get("product_id") or payload.get("product")
        if not wanted and payload.get("case_id"):
            visible_case(r, str(payload["case_id"]))
            with athena.db.session() as s:
                case = s.get(Case, str(payload["case_id"]))
                wanted = case.product_id if case else None
        if not wanted:
            raise HTTPException(422, NO_PRODUCT)
        found = athena.products.find(str(wanted))
        if found is None:
            raise HTTPException(422, f"there's no product “{str(wanted)[:100]}”. Pick one of your products.")
        if not scope_for(athena.identity.get(r.id) or r).allows_knowledge(found.id):
            raise HTTPException(403, "that product belongs to another team")
        lead = is_lead(athena.identity.get(r.id) or r)  # a lead's entry is verified; anyone else's waits for a lead
        k = athena.knowledge.add(payload["title"], payload["body"], kind=payload.get("kind", "doc"), source=payload.get("source", ""),
                                 product_id=found.id, version=payload.get("version"),
                                 case_ids=[str(payload["case_id"])] if payload.get("case_id") else None,
                                 status="verified" if lead else "proposed", created_by=r.id)
        return {"id": k.id, "status": k.status, "product_id": found.id, "product": found.name or found.slug}

    @app.post("/api/knowledge/{entry_id}/product")
    async def api_knowledge_product(entry_id: str, payload: dict[str, Any], r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        """An Admin puts an entry in a product: an older entry with no product, or one filed under the wrong one."""
        if not can_assign(athena.identity.get(r.id) or r):
            raise HTTPException(403, "only an Admin or a Lead can move knowledge between products")
        visible_knowledge(r, entry_id)
        found = athena.products.find(str(payload.get("product_id") or payload.get("product") or ""))
        if found is None:
            raise HTTPException(422, "pick the product it belongs to")
        entry = athena.knowledge.assign(entry_id, found.id, r.id)
        if entry is None:
            raise HTTPException(404, "no such knowledge entry")
        return {"id": entry.id, "product_id": found.id, "product": found.name or found.slug}

    # ----- chat: Agent WebUI / Pydantic AI chat UI (Vercel AI SDK) and AG-UI ----------

    @app.get("/api/health")
    async def api_health() -> dict[str, Any]:
        return {"ok": True}

    @app.get("/api/configure")
    async def api_configure(r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        return chat.configure()

    @app.post("/api/chat", response_class=StreamingResponse)
    @app.post("/api/chats/messages", response_class=StreamingResponse, include_in_schema=False)  # Agent WebUI 2.x path
    async def api_chat(request: Request, r: Reviewer = Depends(reviewer)) -> StreamingResponse:
        return await chat.vercel(request, r)

    @app.post("/api/ag-ui", response_class=StreamingResponse)
    async def api_agui(request: Request, r: Reviewer = Depends(reviewer)) -> StreamingResponse:
        return await chat.agui(request, r)

    # ----- ElevenLabs server tools (mid-call) -----------------------------------------

    @app.post("/voice/tools/{tool}")
    async def voice_tool(tool: str, request: Request) -> dict[str, Any]:
        el = next((c for c in athena.connectors.all() if c.type == "elevenlabs"), None)
        secret = el.setting("tool_secret") if el else None
        if not secret or not hmac.compare_digest(request.headers.get("x-athena-voice-secret", ""), secret):
            raise HTTPException(401, "bad voice tool secret")
        if tool in (el.setting("tools_off") or []):  # turned off in Settings → Connections → Voice
            raise HTTPException(404, f"{tool} isn't offered to this voice agent")
        try:
            p = await request.json()
        except ValueError:
            p = None
        if not isinstance(p, dict):
            raise HTTPException(400, "the body must be a JSON object")
        return await _voice(athena, tool, p)

    # ----- console --------------------------------------------------------------------

    from . import inbox as inbox_web  # /inbox by channel with charts, /notifications and the bell (redesign r2)
    inbox = inbox_web.install(app, athena, templates=templates, page=page, require=reviewer, check_csrf=check_csrf)

    overview_web.install(app, athena, page=page, require=reviewer, check_csrf=check_csrf, inbox=inbox)  # / by role, Health actions, retention
    from . import technical_level as technical_level_web  # /api/customers/{id}/technical-level: customer_technical_level

    technical_level_web.install(app, athena, require=reviewer, check_csrf=check_csrf)

    attachments_web.install(app, athena, require=reviewer)  # /attachments/{id}: a case's screenshots, for those who see the case

    @app.get("/cases/{case_id}", response_class=HTMLResponse)
    async def case_page(case_id: str, request: Request, r: Reviewer = Depends(reviewer)) -> HTMLResponse:
        try:
            snap = case_snapshot(athena, case_id, messages=200)
        except ValueError as e:
            raise HTTPException(404, str(e)) from e
        if not scope_for(athena.identity.get(r.id)).allows_case(snap["case"]):
            raise HTTPException(404, f"unknown case {case_id}")
        with athena.db.session() as s:
            drafts = list(s.scalars(select(Draft).where(Draft.case_id == case_id).order_by(Draft.created_at.desc()).limit(30)))
        from .. import jev_supervisor, ledger, trace

        return page(request, "case.html", r, snap=snap, drafts=drafts, screenshots=attachments.for_case(athena, case_id), case_links={case_id: snap["case"].get("link")},
                    sla=sla_row(r, case_id), tech=technical_level_web.case_view(athena, r, (snap["customer"] or {}).get("id")),
                    trace=trace.build(athena, case_id) if ledger.enabled(athena.config) else None,
                    judgments=jev_supervisor.chips(snap["case"]["meta"]) if jev_supervisor.enabled(athena.config) else [])

    def sla_row(r: Reviewer, case_id: str) -> dict[str, Any] | None:
        """Round 10: where this ticket stands on the SLA queue, for this person (owner_sla.queue), or None."""
        from .. import owner_sla

        person = athena.identity.get(r.id)
        if person is None or not athena.config.feature(owner_sla.FEATURE):
            return None
        return next((row for row in owner_sla.queue(athena, person, limit=10_000) if row["id"] == case_id), None)

    async def sla_press(r: Reviewer, case_id: str, verb: str) -> str:
        """Take it, I'm on it, Not me (owner_sla.py), from the console or the chat app."""
        from .. import owner_sla

        acting(r, "work_cases")
        visible_case(r, case_id)
        try:
            if verb == "take":
                return await owner_sla.take(athena, case_id, r.id)
            if verb == "claim":
                return owner_sla.claim(athena, case_id, r.id)
            if verb == "pass":
                return await owner_sla.pass_on(athena, case_id, r.id)
        except owner_sla.SlaError as e:
            raise HTTPException(409, str(e)) from e
        raise HTTPException(404, "unknown action")

    @app.get("/api/sla/queue")
    async def api_sla_queue(r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        """Round 10: "Waiting on us": the waiting tickets in this person's inboxes, least time left first, with the
        start-of-shift numbers. Empty while features.owner_sla is off."""
        from .. import owner_sla

        person = athena.identity.get(r.id)
        if person is None or not athena.config.feature(owner_sla.FEATURE):
            return {"on": False, "rows": [], "counts": {}}
        rows = owner_sla.queue(athena, person)
        block = owner_sla.shift_block(athena, person)
        counts = {k: block[k] for k in ("waiting", "due_soon", "past", "unowned", "mine")}
        for row in rows:
            row["waiting_since"] = row["waiting_since"].isoformat() if row.get("waiting_since") else None
        return {"on": True, "rows": rows, "counts": counts, "words": owner_sla.shift_words(block)}

    @app.post("/api/cases/{case_id}/sla/{verb}")
    async def api_sla_press(case_id: str, verb: str, r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        return {"said": await sla_press(r, case_id, verb)}

    @app.post("/ui/cases/{case_id}/sla/{verb}")
    async def ui_sla_press(case_id: str, verb: str, token: str = Form(""), r: Reviewer = Depends(reviewer)) -> RedirectResponse:
        check_csrf(r, token)
        try:
            said = await sla_press(r, case_id, verb)
        except HTTPException as e:
            said = str(e.detail)
        return RedirectResponse(f"/cases/{case_id}?{urlencode({'msg': said})}", status_code=303)

    def draft_case_links(drafts: list[Draft]) -> dict[str, Any]:
        """Round 10: each draft's case opened where it lives (FreeScout #12345, a Crisp chat), for _draft.html."""
        ids = {d.case_id for d in drafts if d.case_id}
        if not ids:
            return {}
        with athena.db.session() as s:
            return {c.id: athena.connectors.case_link(c) for c in s.scalars(select(Case).where(Case.id.in_(ids)))}

    @app.get("/approvals", response_class=HTMLResponse)
    async def approvals(request: Request, r: Reviewer = Depends(reviewer)) -> HTMLResponse:
        drafts = athena.dispatcher.pending(scope=scope_for(r))
        return page(request, "approvals.html", r, drafts=drafts, case_links=draft_case_links(drafts))

    @app.get("/drafts/{draft_id}", response_class=HTMLResponse)
    async def draft_page(draft_id: str, request: Request, r: Reviewer = Depends(reviewer)) -> HTMLResponse:
        d = athena.dispatcher.get(draft_id)
        if d is None:
            raise HTTPException(404, "no such draft")
        if d.case_id:
            visible_case(r, d.case_id)
        return page(request, "approvals.html", r, drafts=[d], case_links=draft_case_links([d]))

    @app.post("/ui/drafts/{draft_id}/{verb}")
    async def ui_decide(draft_id: str, verb: str, request: Request, revision: int = Form(0), body: str = Form(""),
                        note: str = Form(""), token: str = Form(""), content_hash: str = Form(""),
                        ticket_form: str = Form(""), close_ticket: str = Form(""), tags_add: str = Form(""), tags_remove: str = Form(""),
                        r: Reviewer = Depends(reviewer)) -> RedirectResponse:
        check_csrf(r, token)
        acting(r)
        d = athena.dispatcher.get(draft_id)
        back = f"/cases/{d.case_id}" if d and d.case_id else "/approvals"
        try:
            if verb == "approve":
                await athena.dispatcher.approve(draft_id, r.id, revision=revision, content_hash=content_hash, note=note, via="web")
            elif verb == "reject":
                await athena.dispatcher.reject(draft_id, r.id, note=note, via="web")
            elif verb == "edit":
                # The card's ticket fields come only on a draft whose connection can change the ticket (_draft.html)
                given = {"close_ticket": close_ticket, "tags_add": tags_add, "tags_remove": tags_remove} if ticket_form else {}
                athena.dispatcher.edit(draft_id, body=body, editor=r.id, ticket=await ticket_edit(draft_id, given, r.id))
            else:
                raise HTTPException(404)
        except (DispatchError, ValueError) as e:  # a tag name may hold & or #: the message goes in encoded
            return RedirectResponse(f"{back}?{urlencode({'error': str(e)})}", status_code=303)
        return RedirectResponse(back, status_code=303)

    from . import knowledge as knowledge_web  # everyday slice: /knowledge; /account/profile, hours, calendar
    from . import profile as profile_web

    knowledge_web.install(app, athena, page=page, require=reviewer, check_csrf=check_csrf)
    profile_web.install(app, athena, page=page, require=reviewer, check_csrf=check_csrf)  # with accounts on: C3 /api/me/profile
    from . import personal_ai as personal_ai_web  # round 4: Connect your AI, /account/ai and /api/me/ai

    personal_ai_web.install(app, athena, page=page, require=reviewer, check_csrf=check_csrf)
    from . import freescout_people as freescout_people_web  # round 5: each person's own FreeScout, the team's freescout-mcp

    freescout_people_web.install(app, athena, require=reviewer, check_csrf=check_csrf)
    from . import slack_people as slack_people_web  # plan 031: each person's own Slack, through the team's Slack app

    slack_people_web.install(app, athena, require=reviewer, check_csrf=check_csrf)
    from . import chat_voice as chat_voice_web  # round 6: ElevenLabs for the chat app's read aloud, voice mode, dictation

    chat_voice_web.install(app, athena, require=reviewer, admin=auth.require_admin, check_csrf=check_csrf)

    async def _close(case_id: str, r: Reviewer, via: str) -> str:
        from .. import closing

        acting(r, "work_cases")
        visible_case(r, case_id)
        try:
            return await closing.close_by_person(athena, case_id, r.id, via=via)
        except LookupError as e:
            raise HTTPException(404, "no such case") from e
        except closing.CloseRefused as e:
            raise HTTPException(403, str(e)) from e
        except Exception as e:  # noqa: BLE001 - the helpdesk refused: nothing closed, say why
            raise HTTPException(502, f"Not closed: {type(e).__name__}: {e}") from e

    @app.post("/api/cases/{case_id}/close")
    async def api_close_case(case_id: str, r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        """A person closes a case (AI only marks it ready, closing.py): in the helpdesk too when Athena can."""
        return {"said": await _close(case_id, r, "api")}

    @app.post("/ui/cases/{case_id}/close")
    async def ui_close(case_id: str, token: str = Form(""), r: Reviewer = Depends(reviewer)) -> RedirectResponse:
        check_csrf(r, token)
        try:
            said = await _close(case_id, r, "web")
        except HTTPException as e:
            if e.status_code == 404:
                raise
            return RedirectResponse(f"/cases/{case_id}?{urlencode({'error': e.detail})}", status_code=303)
        return RedirectResponse(f"/cases/{case_id}?{urlencode({'msg': said})}", status_code=303)

    @app.post("/ui/cases/{case_id}/work")
    async def ui_work(case_id: str, token: str = Form(""), r: Reviewer = Depends(reviewer)) -> RedirectResponse:
        check_csrf(r, token)
        acting(r, "work_cases")
        visible_case(r, case_id)
        started = athena.queue_case(case_id, r.id)
        if started.get("reason") == "no such case":
            raise HTTPException(404, "no such case")
        athena.db.audit(athena.config.organization_id, r.id, "case.work_requested", case_id=case_id, via="web",
                        queued=started["queued"], **{"with": started.get("with")})
        if not started["queued"]:
            return RedirectResponse(f"/cases/{case_id}?{urlencode({'error': started['reason']})}", status_code=303)
        msg = f"Drafting on {started['with']}. The draft appears here and in Approvals in a minute or two."
        return RedirectResponse(f"/cases/{case_id}?{urlencode({'msg': msg})}", status_code=303)

    # Products, sources, and onboarding (Phase 2; feature: product_onboarding).
    products_web.register(app, athena, reviewer=reviewer, page=page, check_csrf=check_csrf)
    posting_web.register(app, athena, reviewer=reviewer, page=page, check_csrf=check_csrf)  # feature: marketplace
    issues_web.register(app, athena, reviewer=reviewer, page=page, check_csrf=check_csrf)  # feature: github_drafts
    releases_web.register(app, athena, reviewer=reviewer, page=page, check_csrf=check_csrf)  # feature: release_followups
    from .routines import install as install_routines  # Routines, Tech watch, Goals and quests (redesign 07)
    install_routines(app, athena, reviewer=reviewer, page=page, check_csrf=check_csrf)

    @app.get("/chat", response_class=HTMLResponse)
    async def chat_page(request: Request, ask: str = "", r: Reviewer = Depends(reviewer)) -> HTMLResponse:
        """Athena's chat app (webui/) inside the console. `?ask=` starts a new chat with that question."""
        base = chat_app_url(athena.config)
        frame = ""
        if base:
            frame = base if base.endswith("/") or "#" in base else base + "/"
            if ask.strip():
                frame = frame.split("#")[0] + "#/?ask=" + quote(ask.strip()[:2000], safe="")
        return page(request, "chat.html", r, chat_base=base, chat_frame=frame, ask=ask.strip())

    return app


def chat_app_url(config: Any) -> str:
    """Where people's browsers reach the chat app: web.chat_url, else $ATHENA_CHAT_URL. "" when it isn't set."""
    return (config.web.chat_url or os.environ.get("ATHENA_CHAT_URL", "")).strip()


async def _voice(athena: Athena, tool: str, p: dict[str, Any]) -> dict[str, Any]:
    """Short, speakable answers. Case details require the caller's email to match the case, and then the caller hears the
    status only (an email address isn't a secret) unless the voice connector says `caller_check: email`."""
    org = athena.config.organization_id
    voice = next((c for c in athena.connectors.all() if c.type == "elevenlabs"), None)
    status_only = not (voice and voice.setting("caller_check") == "email")

    def verified_case(s: Any) -> Case | None:
        case = s.get(Case, str(p.get("case_id", "")).strip())
        if case is None or case.org_id != org:
            return None
        cust = s.get(Customer, case.customer_id) if case.customer_id else None
        email = str(p.get("email", "")).strip().lower()
        return case if cust and cust.email and email and cust.email == email else None

    def unverified_note(s: Any, case: Case, text: str) -> None:
        # Knowing the case's email doesn't prove who is calling: the team reads it as a note, nothing asks for a reply,
        # and the AI reads it as untrusted text from outside (a note with a connector), not as the team's own words.
        s.add(Message(case_id=case.id, direction="internal", author="voice caller", connector=voice.name if voice else "voice",
                      body=f"From a caller who gave the case's email (not verified): {text}"))

    with athena.db.session() as s:
        if tool in ("find_customer_case", "get_case_status"):
            case = verified_case(s)
            if case is None:
                return {"result": "I couldn't verify that case with that email address."}
            if status_only:
                return {"result": f"Case {case.id} is {case.status.replace('_', ' ')}. A person can go through the details with you."}
            last = s.scalars(select(Message).where(Message.case_id == case.id, Message.direction == "outbound")
                             .order_by(Message.created_at.desc())).first()
            return {"result": f"Case {case.id}, \"{case.title}\", is {case.status.replace('_', ' ')}.",
                    "summary": case.summary[:600], "last_update": (last.body[:600] if last else None)}
        if tool == "get_known_incidents":
            incs = s.scalars(select(Incident).where(Incident.org_id == org, Incident.status != "resolved")).all()
            if not incs:
                return {"result": "There are no known service incidents right now."}
            return {"result": "; ".join(f"{i.title} ({i.status})" for i in incs)}
        if tool == "append_case_note":
            case = verified_case(s)
            if case is None:
                return {"result": "I couldn't verify that case."}
            note = str(p.get("note", ""))[:4000]
            if status_only:
                unverified_note(s, case, note)
                return {"result": "I've added that to your case for the team."}
            s.add(Message(case_id=case.id, direction="inbound", author="voice caller", body=note))
            case.needs_attention, case.last_inbound_at = True, now()
            return {"result": "I've added that to your case."}
    if tool == "search_product_knowledge":
        named = athena.products.find(str(p.get("product") or "")) if p.get("product") else None
        hits = athena.knowledge.search(str(p.get("query", "")), product_id=named.id if named else None, limit=3, audience="customer")
        if not hits:
            return {"result": "I don't have verified guidance on that. I can create a case for the team."}
        return {"result": hits[0]["excerpt"][:900], "source": hits[0]["id"]}
    if tool in ("create_support_case", "request_callback", "request_human_transfer"):
        el = next((c for c in athena.connectors.all() if c.type == "elevenlabs"), None)
        label = {"create_support_case": "Voice request", "request_callback": "Callback requested",
                 "request_human_transfer": "Caller asked for a human"}[tool]
        body = f"{label}. {p.get('summary') or p.get('reason') or ''}\nPreferred time: {p.get('preferred_time', '-')}\nPhone: {p.get('phone', '-')}"
        # The caller names the case and the email replies go to: join that case only when the email is its customer's,
        # else this is a new case (never someone else's case, with its replies sent to the caller).
        # An email a customer has written from (any channel but a call) can't be claimed on the phone: the case isn't
        # filed under them and replies don't go there. The team sees the address the caller gave and links it by hand.
        claimed = str(p.get("email") or "").strip()
        with athena.db.session() as s:
            known = verified_case(s)
            case_id = known.id if known is not None else None
            noted = known is not None and status_only
            if noted:
                unverified_note(s, known, body)
            # With `caller_check: email`, the case's own customer email is theirs to give, whatever other cases they have.
            taken = known is None and bool(claimed) and s.scalars(select(Case.id).join(Customer, Customer.id == Case.customer_id).where(
                Customer.org_id == org, Customer.email == claimed.lower(), Case.source != "voice")).first() is not None
        if noted:
            if tool != "create_support_case":
                await athena.dispatcher.notify_team(f"{label} on {case_id}: {p.get('reason') or p.get('summary') or ''}")
            return {"result": f"Done. Your reference is {case_id}.", "case_id": case_id}
        email = None if taken else (claimed or None)
        if taken:
            body += f"\nEmail given by the caller (not verified): {claimed}"
        ev = InboundEvent(event_type="case.message.received", source="voice", idempotency_key=f"{tool}:{p.get('conversation_id') or secrets.token_hex(8)}",
                          case_id=case_id,
                          payload={"thread_ref": f"voice:{p.get('conversation_id') or p.get('phone') or email or secrets.token_hex(8)}", "subject": label,
                                   "body": body, "customer": {"name": p.get("name"), "email": email, "external_id": p.get("phone")},
                                   "reply_connector": el.setting("reply_connector") if el else None, "reply_to": email})
        result = await athena.ingest(ev)
        if tool != "create_support_case":
            await athena.dispatcher.notify_team(f"{label} on {result.case_id}: {p.get('reason') or p.get('summary') or ''}")
        return {"result": f"Done. Your reference is {result.case_id}.", "case_id": result.case_id}
    raise HTTPException(404, f"unknown voice tool {tool}")


# ----- dashboard rows ---------------------------------------------------------------


def _case_rows(s: Any, cases: list[Case]) -> list[dict[str, Any]]:
    ids = {c.customer_id for c in cases if c.customer_id}
    customers = {c.id: c for c in s.scalars(select(Customer).where(Customer.id.in_(ids)))} if ids else {}
    rows = []
    for c in cases:
        cust = customers.get(c.customer_id or "")
        rows.append({"id": c.id, "title": c.title, "kind": c.kind, "status": c.status, "severity": c.severity,
                     "assignee": c.assignee, "needs_attention": c.needs_attention, "product": c.product, "mailbox": c.mailbox,
                     "customer_name": cust.name if cust else None, "customer_email": cust.email if cust else None,
                     "incident_id": c.incident_id, "created_at": _iso(c.created_at), "last_activity_at": _iso(c.last_activity_at),
                     "last_inbound_at": _iso(c.last_inbound_at), "first_response_at": _iso(c.first_response_at)})
    return rows


def _incident_rows(s: Any, incidents: list[Incident]) -> list[dict[str, Any]]:
    ids = [i.id for i in incidents]
    down: dict[str, int] = {}
    total: dict[str, int] = {}
    cases: dict[str, int] = {}
    if ids:
        for inc_id, status, n in s.execute(select(IncidentResource.incident_id, IncidentResource.status, func.count())
                                           .where(IncidentResource.incident_id.in_(ids))
                                           .group_by(IncidentResource.incident_id, IncidentResource.status)):
            total[inc_id] = total.get(inc_id, 0) + n
            if status != "up":
                down[inc_id] = down.get(inc_id, 0) + n
        cases = dict(s.execute(select(Case.incident_id, func.count()).where(Case.incident_id.in_(ids)).group_by(Case.incident_id)).all())
    return [{"id": i.id, "title": i.title, "status": i.status, "severity": i.severity, "summary": i.summary,
             "needs_attention": i.needs_attention, "first_seen": _iso(i.first_seen), "last_seen": _iso(i.last_seen),
             "resolved_at": _iso(i.resolved_at), "resources_down": down.get(i.id, 0), "resources_total": total.get(i.id, 0),
             "case_count": cases.get(i.id, 0)} for i in incidents]


def _knowledge_row(k: Knowledge, names: dict[str, str] | None = None) -> dict[str, Any]:
    return {"id": k.id, "title": k.title, "body": k.body, "kind": k.kind, "status": k.status, "source": k.source,
            "product_id": k.product_id, "product": (names or {}).get(k.product_id or ""), "version": k.version, "created_by": k.created_by, "created_at": _iso(k.created_at),
            "updated_at": _iso(k.updated_at), "case_ids": k.case_ids or []}
