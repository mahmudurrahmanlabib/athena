"""HTTP surface: webhooks in, the approval console, a JSON API, and ElevenLabs voice tools."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from starlette.convertors import Convertor, register_url_convertor

from ..config import Reviewer
from ..db import Case, Customer, Draft, Incident, Knowledge, Message, now
from ..dispatch import DispatchError
from ..events import InboundEvent
from ..reports import metrics
from ..runtime import Athena
from ..tools import case_snapshot
from .chat import ChatPage, WebChat

log = logging.getLogger("athena.web")
HERE = Path(__file__).parent
basic = HTTPBasic(realm="Athena")


class _ChatId(Convertor):
    """The chat UI keeps each conversation at /<21-character nanoid>; nothing else in the console looks like that."""

    regex = "[A-Za-z0-9_-]{21}"

    def convert(self, value: str) -> str:
        return value

    def to_string(self, value: str) -> str:
        return value


register_url_convertor("chatid", _ChatId())


def create_app(athena: Athena, *, run_loop: bool = True) -> FastAPI:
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
    if athena.config.web.cors_origins:
        app.add_middleware(CORSMiddleware, allow_origins=athena.config.web.cors_origins, allow_credentials=True,
                           allow_methods=["GET", "POST"], allow_headers=["authorization", "content-type"])
    chat, chat_page = WebChat(athena), ChatPage(athena.config)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")

    # ----- auth -------------------------------------------------------------------

    def reviewer(creds: HTTPBasicCredentials = Depends(basic)) -> Reviewer:
        r = athena.config.reviewer(creds.username)
        if r is None or not r.token or not hmac.compare_digest(r.token.encode(), creds.password.encode()):
            raise HTTPException(401, "unknown reviewer", headers={"WWW-Authenticate": 'Basic realm="Athena"'})
        return r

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
                                                          "pending_count": len(athena.dispatcher.pending()),
                                                          "chat": chat_page.enabled, **ctx})

    # ----- machine endpoints --------------------------------------------------------

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {"ok": True, "model": athena.brain.describe(), "model_available": athena.brain.available,
                "connectors": [{"name": c.name, "type": c.type} for c in athena.connectors.all()],
                "tools": len(athena.toolbox.tools)}

    @app.post("/webhooks/{name}")
    async def webhook(name: str, request: Request) -> dict[str, Any]:
        conn = athena.connectors.get(name)
        if conn is None or "webhook" not in conn.capabilities:
            raise HTTPException(404, "no such webhook")
        body = await request.body()
        try:
            events = await conn.handle_webhook(body, {k.lower(): v for k, v in request.headers.items()})
        except PermissionError as e:
            raise HTTPException(401, str(e)) from e
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        results = [await athena.ingest(ev) for ev in events]
        return {"accepted": sum(not r.deduped for r in results), "duplicates": sum(r.deduped for r in results),
                "cases": [r.case_id for r in results if r.case_id], "incidents": [r.incident_id for r in results if r.incident_id]}

    @app.post("/api/events", dependencies=[Depends(intake_auth)])
    async def post_event(ev: InboundEvent) -> dict[str, Any]:
        r = await athena.ingest(ev)
        return {"event_id": r.event_id, "deduped": r.deduped, "case_id": r.case_id, "incident_id": r.incident_id}

    # ----- JSON API (reviewers) -----------------------------------------------------

    @app.get("/api/cases")
    async def api_cases(status: str | None = None, r: Reviewer = Depends(reviewer)) -> list[dict[str, Any]]:
        with athena.db.session() as s:
            stmt = select(Case).where(Case.org_id == athena.config.organization_id)
            stmt = stmt.where(Case.status == status) if status else stmt.where(Case.status != "closed")
            return [{"id": c.id, "title": c.title, "kind": c.kind, "status": c.status, "severity": c.severity,
                     "assignee": c.assignee, "needs_attention": c.needs_attention} for c in s.scalars(stmt.limit(200))]

    @app.get("/api/cases/{case_id}")
    async def api_case(case_id: str, r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        try:
            return case_snapshot(athena, case_id, messages=200)
        except ValueError as e:
            raise HTTPException(404, str(e)) from e

    @app.get("/api/drafts")
    async def api_drafts(r: Reviewer = Depends(reviewer)) -> list[dict[str, Any]]:
        return [athena.dispatcher.describe(d) for d in athena.dispatcher.pending()]

    @app.post("/api/drafts/{draft_id}/approve")
    async def api_approve(draft_id: str, payload: dict[str, Any], r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        try:
            d = await athena.dispatcher.approve(draft_id, r.id, revision=int(payload["revision"]),
                                                content_hash=payload.get("content_hash"), note=payload.get("note", ""), via="api")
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
        try:
            d = athena.dispatcher.edit(draft_id, body=payload["body"], subject=payload.get("subject"), editor=r.id)
        except (DispatchError, KeyError) as e:
            raise HTTPException(409, str(e)) from e
        return athena.dispatcher.describe(d)

    @app.get("/api/metrics")
    async def api_metrics(days: int = 7, r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        return metrics(athena, days)

    @app.post("/api/knowledge")
    async def api_add_knowledge(payload: dict[str, Any], r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        k = athena.knowledge.add(payload["title"], payload["body"], kind=payload.get("kind", "doc"), source=payload.get("source", ""),
                                 product=payload.get("product"), version=payload.get("version"), status="verified", created_by=r.id)
        return {"id": k.id}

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
        p = await request.json()
        return await _voice(athena, tool, p)

    # ----- console --------------------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    async def inbox(request: Request, r: Reviewer = Depends(reviewer)) -> HTMLResponse:
        cases, incidents = athena.attention_queue()
        with athena.db.session() as s:
            open_cases = list(s.scalars(select(Case).where(Case.org_id == athena.config.organization_id,
                                                           Case.status.not_in(("closed",))).order_by(Case.last_activity_at.desc()).limit(100)))
            open_incidents = list(s.scalars(select(Incident).where(Incident.status != "resolved").limit(20)))
        return page(request, "inbox.html", r, cases=open_cases, incidents=open_incidents, attention={c.id for c in cases},
                    metrics=metrics(athena, 7), model_available=athena.brain.available)

    @app.get("/cases/{case_id}", response_class=HTMLResponse)
    async def case_page(case_id: str, request: Request, r: Reviewer = Depends(reviewer)) -> HTMLResponse:
        try:
            snap = case_snapshot(athena, case_id, messages=200)
        except ValueError as e:
            raise HTTPException(404, str(e)) from e
        with athena.db.session() as s:
            drafts = list(s.scalars(select(Draft).where(Draft.case_id == case_id).order_by(Draft.created_at.desc()).limit(30)))
        return page(request, "case.html", r, snap=snap, drafts=drafts)

    @app.get("/approvals", response_class=HTMLResponse)
    async def approvals(request: Request, r: Reviewer = Depends(reviewer)) -> HTMLResponse:
        return page(request, "approvals.html", r, drafts=athena.dispatcher.pending())

    @app.get("/drafts/{draft_id}", response_class=HTMLResponse)
    async def draft_page(draft_id: str, request: Request, r: Reviewer = Depends(reviewer)) -> HTMLResponse:
        d = athena.dispatcher.get(draft_id)
        if d is None:
            raise HTTPException(404, "no such draft")
        return page(request, "approvals.html", r, drafts=[d])

    @app.post("/ui/drafts/{draft_id}/{verb}")
    async def ui_decide(draft_id: str, verb: str, request: Request, revision: int = Form(0), body: str = Form(""),
                        note: str = Form(""), token: str = Form(""), r: Reviewer = Depends(reviewer)) -> RedirectResponse:
        check_csrf(r, token)
        d = athena.dispatcher.get(draft_id)
        back = f"/cases/{d.case_id}" if d and d.case_id else "/approvals"
        try:
            if verb == "approve":
                await athena.dispatcher.approve(draft_id, r.id, revision=revision, note=note, via="web")
            elif verb == "reject":
                await athena.dispatcher.reject(draft_id, r.id, note=note, via="web")
            elif verb == "edit":
                athena.dispatcher.edit(draft_id, body=body, editor=r.id)
            else:
                raise HTTPException(404)
        except DispatchError as e:
            return RedirectResponse(f"{back}?error={e}", status_code=303)
        return RedirectResponse(back, status_code=303)

    @app.get("/knowledge", response_class=HTMLResponse)
    async def knowledge_page(request: Request, q: str = "", r: Reviewer = Depends(reviewer)) -> HTMLResponse:
        with athena.db.session() as s:
            proposed = list(s.scalars(select(Knowledge).where(Knowledge.status == "proposed").order_by(Knowledge.created_at.desc()).limit(50)))
        hits = athena.knowledge.search(q, include_proposed=True, limit=20) if q else []
        return page(request, "knowledge.html", r, proposed=proposed, hits=hits, q=q)

    @app.post("/ui/knowledge/{entry_id}/{verb}")
    async def ui_knowledge(entry_id: str, verb: str, token: str = Form(""), r: Reviewer = Depends(reviewer)) -> RedirectResponse:
        check_csrf(r, token)
        if verb not in ("verified", "rejected", "deprecated"):
            raise HTTPException(404)
        athena.knowledge.set_status(entry_id, verb, r.id)
        return RedirectResponse("/knowledge", status_code=303)

    @app.post("/ui/cases/{case_id}/work")
    async def ui_work(case_id: str, token: str = Form(""), r: Reviewer = Depends(reviewer)) -> RedirectResponse:
        check_csrf(r, token)
        with athena.db.session() as s:
            c = s.get(Case, case_id)
            if c is not None:
                c.needs_attention = True
        return RedirectResponse(f"/cases/{case_id}", status_code=303)

    @app.get("/chat")
    async def chat_new(r: Reviewer = Depends(reviewer)) -> RedirectResponse:
        if not chat_page.enabled:
            raise HTTPException(404, "the browser chat is off (web.chat_ui)")
        return RedirectResponse(f"/{secrets.token_urlsafe(16)[:21]}", status_code=303)

    @app.get("/{chat_id:chatid}", response_class=HTMLResponse, include_in_schema=False)
    async def chat_ui(chat_id: str, r: Reviewer = Depends(reviewer)) -> HTMLResponse:
        if not chat_page.enabled:
            raise HTTPException(404)
        return HTMLResponse(await chat_page.html())

    return app


async def _voice(athena: Athena, tool: str, p: dict[str, Any]) -> dict[str, Any]:
    """Short, speakable answers. Case details require the caller's email to match the case."""
    org = athena.config.organization_id

    def verified_case(s: Any) -> Case | None:
        case = s.get(Case, str(p.get("case_id", "")).strip())
        if case is None or case.org_id != org:
            return None
        cust = s.get(Customer, case.customer_id) if case.customer_id else None
        email = str(p.get("email", "")).strip().lower()
        return case if cust and cust.email and email and cust.email == email else None

    with athena.db.session() as s:
        if tool in ("find_customer_case", "get_case_status"):
            case = verified_case(s)
            if case is None:
                return {"result": "I couldn't verify that case with that email address."}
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
            s.add(Message(case_id=case.id, direction="inbound", author="voice caller", body=str(p.get("note", ""))[:4000]))
            case.needs_attention, case.last_inbound_at = True, now()
            return {"result": "I've added that to your case."}
    if tool == "search_product_knowledge":
        hits = athena.knowledge.search(str(p.get("query", "")), product=p.get("product"), limit=3)
        if not hits:
            return {"result": "I don't have verified guidance on that. I can create a case for the team."}
        return {"result": hits[0]["excerpt"][:900], "source": hits[0]["id"]}
    if tool in ("create_support_case", "request_callback", "request_human_transfer"):
        el = next((c for c in athena.connectors.all() if c.type == "elevenlabs"), None)
        label = {"create_support_case": "Voice request", "request_callback": "Callback requested",
                 "request_human_transfer": "Caller asked for a human"}[tool]
        body = f"{label}. {p.get('summary') or p.get('reason') or ''}\nPreferred time: {p.get('preferred_time', '-')}\nPhone: {p.get('phone', '-')}"
        ev = InboundEvent(event_type="case.message.received", source="voice", idempotency_key=f"{tool}:{p.get('conversation_id') or secrets.token_hex(8)}",
                          case_id=p.get("case_id"),
                          payload={"thread_ref": f"voice:{p.get('conversation_id') or p.get('phone') or p.get('email')}", "subject": label,
                                   "body": body, "customer": {"name": p.get("name"), "email": p.get("email"), "external_id": p.get("phone")},
                                   "reply_connector": el.setting("reply_connector") if el else None, "reply_to": p.get("email")})
        result = await athena.ingest(ev)
        if tool != "create_support_case":
            await athena.dispatcher.notify_team(f"{label} on {result.case_id}: {p.get('reason') or p.get('summary') or ''}")
        return {"result": f"Done. Your reference is {result.case_id}.", "case_id": result.case_id}
    raise HTTPException(404, f"unknown voice tool {tool}")
