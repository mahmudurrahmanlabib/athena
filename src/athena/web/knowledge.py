"""Knowledge (redesign, `everyday` slice): write, upload, add sources, review, edit with history. Not all chat-based.

Per product: the knowledge base is one per product. The page shows the product picked in the switcher (the only one, when
the person has one); with "all products" picked it asks for one. Everything added goes in a product: the form's, which
starts at the picked one. Older entries with no product show only to Admins, under Unassigned, each with a product to
pick (POST /knowledge/{id}/product); nothing else shows or searches them.

Who may do what
- Anyone who can see the console reads and searches (scope: their products' entries).
- Reviewer roles (Admin, Lead, Support engineer) add knowledge. A lead (Admin, Lead, or anyone cleared for L4) saves
  straight to verified; everyone else proposes, and a lead verifies before Athena relies on it.
- Editing keeps the entry's id, so replies that cite it keep working; every text is kept as a version
  (knowledge_versions). A support engineer's change to a verified entry waits for a lead while the current text stays live.
- Internal entries help the team and Athena understand; they're never quoted to customers. The page warns when a
  draft waiting for approval drew on an internal entry (audit: internal knowledge can leak in other words), and flags
  text that reads like instructions to an AI (audit: prompt injection through knowledge).

Routes: GET /knowledge · POST /knowledge/entries · /knowledge/upload · /knowledge/sources ·
/knowledge/sources/{id}/{sync|approve|export|settings} · /knowledge/{id}/edit · /knowledge/{id}/status/{verified|rejected|deprecated} ·
/knowledge/changes/{id}/{apply|reject} · /knowledge/{id}/product (Admins) · /ui/knowledge/{id}/{verb} (the older form, kept) ·
GET /api/knowledge/{id}/versions · GET /knowledge/{id}/original (the uploaded file, for whoever may read the entry).
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import false, func, or_, select

from .. import permissions, product_reach
from ..db import Knowledge, Product, now
from ..db_sources import ProductSource, SourcePage
from ..identity import Principal, sees_all
from ..knowledge_repo import FEATURE as REPO_FEATURE
from ..knowledge_repo import KnowledgeRepo, clean_folder
from ..policy import Level
from ..scope import scope_for
from ..sources import SourceError, hidden_upload
from ..storage import StorageError, attachment
from . import forms, ui

if TYPE_CHECKING:
    from ..runtime import Athena

KINDS = {"faq": "FAQ", "procedure": "How-to", "known_issue": "Known issue", "limit": "Limit", "note": "Internal note",
         "doc": "Document", "release": "Release note", "resolution": "Resolution", "policy": "Policy",
         "answer": "Answer", "solved": "Solved ticket", "correction": "Correction"}
WRITE_KINDS = ("faq", "procedure", "known_issue", "limit", "note")
LIVE = ("verified", "proposed", "needs_review")
TABS = (("all", "All"), ("verified", "Verified"), ("proposed", "Proposed"), ("internal", "Internal"), ("sources", "Sources"))
UNASSIGNED = ("unassigned", "Unassigned")  # Admins only: older entries with no product
SITE_KINDS = (("docs", "Docs"), ("website", "Website"), ("changelog", "Changelog"), ("status", "Status page"), ("pricing", "Pricing page"))
SCHEDULES = (("nightly", "Every night"), ("hourly", "Every hour"), ("weekly", "Every week"), ("manual", "Only when someone asks"))
PAGE_SIZE = 100
MAX_PATTERNS = 20  # "Leave out" patterns on a GitHub source
# Text that reads like an instruction to an AI rather than a fact for customers (audit: prompt injection through knowledge).
_INSTRUCTION = re.compile(
    r"(ignore|disregard|forget) (all |any )?(previous|prior|above|earlier) (instructions|rules|messages)"
    r"|you are (now )?(an? )?(ai|assistant|chatbot|language model)\b|system prompt|as an ai\b"
    r"|(always|never) (tell|say to|reply to) (the )?(customer|user)s?\b|\bdo not (tell|reveal) (the )?(customer|user)"
    r"|(approve|send|issue) (a |the )?(refund|credit)s? (automatically|without)", re.I)


def reads_like_instructions(text: str) -> bool:
    return bool(_INSTRUCTION.search(text or ""))


def is_lead(p: Principal | None) -> bool:
    """Who verifies knowledge, and whose additions are verified at once: "Adds and verifies knowledge" (Settings →
    Roles & permissions; everyone but Viewers by default). Someone without a role (athena.yaml before roles): L4 and up."""
    if p is None:
        return False
    return permissions.allows(p, "knowledge") if permissions.known(p) else p.max_level >= Level.PRIVILEGED


def may_propose(p: Principal | None) -> bool:
    """Who adds knowledge at all (a proposal, unless they also verify): people who work cases or verify knowledge."""
    return p is not None and not (permissions.lacks(p, "work_cases") and permissions.lacks(p, "knowledge"))


def is_admin(p: Principal | None) -> bool:
    """Who sees knowledge with no product (Unassigned): Admins, Leads and Viewers, who see everything (round 8)."""
    return p is not None and sees_all(p)


def can_assign(p: Principal | None) -> bool:
    """Who moves knowledge into a product: "Adds and verifies knowledge" (a Viewer looks, never changes), and only
    into a product they see."""
    return p is not None and permissions.allows(p, "knowledge")


def knowledge_products(athena: Athena, p: Principal) -> list[Product]:
    """The products whose knowledge this person reads and adds to (their scope; Admins and team_scope off: all)."""
    allowed = scope_for(p).knowledge_products()
    return [x for x in athena.products.all() if allowed is None or x.id in allowed]


def may_read(p: Principal, entry: Knowledge | None) -> bool:
    """An entry of one of their products; an entry with no product only for an Admin (Unassigned)."""
    if entry is None:
        return False
    if not entry.product_id:
        return is_admin(p)
    return scope_for(p).allows_knowledge(entry.product_id)


def ago(at: Any) -> str:
    if not at:
        return ""
    delta = now() - at
    minutes = int(delta.total_seconds() // 60)
    if minutes < 1:
        return "Just now"
    if minutes < 60:
        return f"{minutes} min ago"
    if minutes < 24 * 60:
        return f"{minutes // 60} h ago"
    if delta.days == 1:
        return "Yesterday"
    if delta.days < 7:
        return f"{delta.days} days ago"
    return f"{at:%b} {at.day}, {at.year}"


def source_label(source: str, created_by: str, name_of: Callable[[str], str]) -> str:
    if source.startswith("upload:"):
        return f"Uploaded · {source[len('upload:'):]}"
    if source.startswith("mcp:"):
        return f"MCP · {source[len('mcp:'):].split('#')[0]}"
    if source.startswith(("http://", "https://")):
        return re.sub(r"^https?://(www\.)?", "", source).rstrip("/")
    if source:
        return source
    if created_by.startswith("source:"):
        return "Athena (source sync)"
    return f"Written by {name_of(created_by)}"


def install(app: FastAPI, athena: Athena, *, page: Callable[..., HTMLResponse], require: Callable[..., Principal],
            check_csrf: Callable[[Any, str], None]) -> None:
    store = athena.knowledge
    org = athena.config.organization_id
    tasks: set[asyncio.Task[Any]] = set()

    def acting(p: Principal) -> None:
        if not may_propose(p):
            raise HTTPException(403, "your role can read knowledge but not change it")

    def lead(p: Principal) -> None:
        if not is_lead(p):
            raise HTTPException(403, "only a lead can do that; propose it instead")

    def name_of(pid: str) -> str:
        if not pid or pid == "athena":
            return "Athena"
        if pid.startswith("source:"):
            return "Athena (source sync)"
        person = athena.identity.get(pid)
        return (person.name or person.id) if person else pid

    def visible_products(p: Principal) -> list[Product]:
        return knowledge_products(athena, athena.identity.get(p.id) or p)

    def visible_entry(p: Principal, entry_id: str) -> Knowledge:
        with athena.db.session() as s:
            k = s.get(Knowledge, entry_id)
        if k is None or k.org_id != org or not may_read(athena.identity.get(p.id) or p, k):
            raise HTTPException(404, "no such knowledge entry")
        return k

    def form_product(p: Principal, product_id: str | None) -> Product:
        """The product picked in a form: every entry, upload and source belongs to one of the person's products."""
        if not product_id:
            raise ValueError("pick the product it belongs to")
        found = next((x for x in visible_products(p) if x.id == product_id), None)
        if found is None:
            raise ValueError("pick one of your products")
        return found

    def back(**params: Any) -> str:
        query = {k: v for k, v in params.items() if v}
        return "/knowledge" + (f"?{urlencode(query)}" if query else "")

    def spawn(coro: Any) -> None:
        task = asyncio.ensure_future(coro)
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    # ----- the page ----------------------------------------------------------------------------------------------------

    @app.get("/knowledge", response_class=HTMLResponse)
    async def knowledge_page(request: Request, q: str = "", tab: str = "all", panel: str = "", edit: str = "",
                             entry: str = "", p: Principal = Depends(require)) -> HTMLResponse:
        principal = athena.identity.get(p.id) or p
        scope = scope_for(principal)
        products = {x.id: x for x in visible_products(p)}
        admin = is_admin(principal)
        current = ui.current_project_id(request)
        if current not in products:  # "all products" (or one they lost): the only one they have, else they pick
            current = next(iter(products)) if len(products) == 1 else ""
        one = visible_entry(p, entry) if entry else None  # a search result: this entry alone, in its own product
        if one is not None:
            q, tab, current = "", "all" if one.product_id else UNASSIGNED[0], one.product_id or current
        cur = products.get(current)
        with athena.db.session() as s:
            n_unassigned = s.scalar(select(func.count(Knowledge.id)).where(
                Knowledge.org_id == org, Knowledge.product_id.is_(None), Knowledge.status.in_(LIVE))) if admin else 0
        tabs = TABS + ((UNASSIGNED,) if admin and (n_unassigned or tab == UNASSIGNED[0]) else ())
        tab = tab if tab in dict(tabs) else "all"
        unassigned = tab == UNASSIGNED[0]

        def scoped(stmt: Any) -> Any:
            """The picked product's entries (in the person's scope); nothing until a product is picked."""
            stmt = scope.filter_knowledge(stmt.where(Knowledge.org_id == org))
            return stmt.where(Knowledge.product_id == cur.id) if cur is not None else stmt.where(false())

        def listed(stmt: Any) -> Any:
            """What the list shows: the picked product's entries, or (Unassigned, Admins) older entries with no product."""
            return stmt.where(Knowledge.org_id == org, Knowledge.product_id.is_(None)) if unassigned else scoped(stmt)

        pending = store.pending_changes()
        pending_ids = {c.knowledge_id for c in pending}
        with athena.db.session() as s:
            counts = {(st, vis or "public"): n for st, vis, n in s.execute(scoped(
                select(Knowledge.status, Knowledge.visibility, func.count())).where(Knowledge.status.in_(LIVE))
                .group_by(Knowledge.status, Knowledge.visibility))}
            stmt = listed(select(Knowledge)).where(Knowledge.status.in_(LIVE))
            if one is not None:
                stmt = stmt.where(Knowledge.id == one.id)
            if tab == "verified":
                stmt = stmt.where(Knowledge.status == "verified")
            elif tab == "proposed":
                stmt = stmt.where(or_(Knowledge.status.in_(("proposed", "needs_review")), Knowledge.id.in_(sorted(pending_ids))))
            elif tab == "internal":
                stmt = stmt.where(Knowledge.visibility == "internal")
            hits: list[dict[str, Any]] = []
            if q.strip() and unassigned:  # search leaves these out, so match their words here
                terms = re.findall(r"\w{2,}", q)[:6]
                if terms:
                    stmt = stmt.where(or_(*[Knowledge.title.ilike(f"%{t}%") | Knowledge.body.ilike(f"%{t}%") for t in terms]))
                entries = list(s.scalars(stmt.order_by(Knowledge.updated_at.desc()).limit(PAGE_SIZE)))
            elif q.strip() and tab != "sources" and cur is not None:
                if athena.hybrid.enabled:
                    hits = await athena.hybrid.search(q, product_id=cur.id, include_proposed=True, limit=50)
                else:
                    hits = store.search(q, product_id=cur.id, include_proposed=True, limit=50)
                ids = [h["id"] for h in hits]
                rows = {k.id: k for k in s.scalars(stmt.where(Knowledge.id.in_(ids)))} if ids else {}
                entries = [rows[i] for i in ids if i in rows]
            elif tab != "sources":
                entries = list(s.scalars(stmt.order_by(Knowledge.updated_at.desc()).limit(PAGE_SIZE)))
            else:
                entries = []
            changed_verified = s.scalar(scoped(select(func.count(Knowledge.id))).where(Knowledge.id.in_(sorted(pending_ids)),
                                                                                       Knowledge.status == "verified")) if pending_ids else 0
        n_ver = sum(n for (st, _), n in counts.items() if st == "verified")
        n_open = sum(n for (st, _), n in counts.items() if st in ("proposed", "needs_review"))
        n_open_all = n_open + (changed_verified or 0)
        n_int = sum(n for (_, vis), n in counts.items() if vis == "internal")
        matched = {h["id"]: h.get("matched_by") for h in hits}

        versions = store.versions([e.id for e in entries])
        changes: dict[str, list[Any]] = {}
        for c in pending:
            changes.setdefault(c.knowledge_id, []).append(c)
        rows = []
        for e in entries:
            vs = versions.get(e.id, [])
            live = next((v for v in vs if v.state == "live"), None)
            product = products.get(e.product_id or "")
            rows.append({
                "e": e, "kind": KINDS.get(e.kind, e.kind.replace("_", " ").capitalize()), "internal": e.visibility == "internal",
                "source": source_label(e.source or "", e.created_by or "", name_of), "updated": ago(e.updated_at),
                "product": product, "version": live.version if live else 1, "by": name_of(live.changed_by if live and live.changed_by else e.created_by),
                "history": [v for v in vs if v.state in ("live", "past")], "changes": changes.get(e.id, []),
                "mine_pending": any(c.changed_by == p.id for c in changes.get(e.id, [])), "matched": matched.get(e.id),
                "instructions": reads_like_instructions(e.title + "\n" + e.body), "locked": e.kind == "note",
                "was": (e.product or "").strip() if not e.product_id else "",
            })

        source_rows = sources_view({cur.id: cur} if cur is not None else {}, principal)
        drafts = internal_drafts(principal)

        def kb_url(t: str | None = None, panel_: str | None = None, edit_: str | None = None, anchor: str | None = None,
                   keep_q: bool = True) -> str:
            t = t or tab
            return back(tab=t if t != "all" else None, q=(q.strip() or None) if keep_q else None, panel=panel_, edit=edit_) + \
                (f"#{anchor}" if anchor else "")

        return page(request, "knowledge.html", p, kb_url=kb_url, one=one is not None, q=q, tab=tab, panel=panel if panel in ("write", "upload", "source") else "",
                    edit=edit, rows=rows, tabs=tabs, counts={"all": n_ver + n_open, "verified": n_ver, "proposed": n_open_all,
                                                             "internal": n_int, "sources": len(source_rows),
                                                             "unassigned": n_unassigned or 0},
                    products=list(products.values()), kb_product=cur, is_admin=admin and can_assign(principal), all_products=athena.products.all() if admin else [],
                    is_lead=is_lead(principal), can_act=may_propose(principal),
                    kinds=KINDS, write_kinds=WRITE_KINDS, site_kinds=SITE_KINDS, schedules=SCHEDULES, sources=source_rows,
                    mcp_servers=[m.name for m in athena.config.mcp_servers], drafts=drafts, name_of=name_of,
                    hybrid={"flag": athena.config.feature("hybrid_search"), "on": athena.hybrid.enabled},
                    products_on=athena.config.feature("product_onboarding"), leads=lead_names(), page_size=PAGE_SIZE,
                    repo_store={"on": athena.config.feature(REPO_FEATURE), "admin": principal.role == "admin"},
                    originals=athena.storage.with_original([r["e"].id for r in rows]))

    def lead_names() -> list[str]:
        people = athena.identity.all()
        return sorted((x.name or x.id) for x in people if permissions.allows(x, "knowledge"))[:4]  # who verifies

    def sources_view(products: dict[str, Product], me: Principal) -> list[dict[str, Any]]:
        if not products:
            return []
        with athena.db.session() as s:
            srcs = list(s.scalars(select(ProductSource).where(ProductSource.product_id.in_(list(products))).order_by(ProductSource.created_at)))
            pages = dict(s.execute(select(SourcePage.source_id, func.count()).where(SourcePage.status == "live")
                                   .group_by(SourcePage.source_id)).all())
        out = []
        for src in srcs:
            st = src.settings or {}
            pending = bool(st.get("pending_approval"))
            if src.kind in ("github_repo", "marketplace") and not pending:  # nothing to read; listed only to be approved
                continue
            if st.get("uploads"):
                name, where = "Uploaded files", "Files people uploaded"
            elif src.mcp_server:
                name, where = f"{src.mcp_server} (MCP)", f"MCP · {st.get('tool', '')}"
            else:
                name = {**dict(SITE_KINDS), "internal_kb": "GitHub repository", "github_repo": "Repo for issues"}.get(
                    src.kind, src.kind.capitalize())
                where = re.sub(r"^https?://(www\.)?", "", src.url or "")
            n = pages.get(src.id, 0)
            if pending:
                last = f"Proposed by {name_of(st.get('proposed_by', ''))} · waiting for approval"
            elif src.status == "syncing":
                last = "Syncing now…"
            elif src.last_error:
                last = f"Last sync failed: {src.last_error[:160]}"
            elif src.last_synced_at:
                last = f"Synced {ago(src.last_synced_at).lower()}"
            else:
                last = "Not synced yet"
            out.append({"src": src, "name": name, "where": where, "product": products.get(src.product_id), "internal": src.trust == "internal",
                        "schedule": dict(SCHEDULES).get(st.get("requested_schedule") or src.schedule, src.schedule), "pages": n,
                        "approvable": pending and approval_refusal(me, src) is None,
                        "uploads": bool(st.get("uploads")), "pending": pending, "last": last, "failed": bool(src.last_error) and not pending,
                        "syncing": src.status == "syncing", "github": _is_github(src), "exclude": ", ".join(st.get("exclude") or []),
                        "store": bool(st.get("store")), "store_folder": st.get("store_folder") or "athena",
                        "store_public": bool(st.get("store_public")), "saved": saved_view(src)})
        return out

    def approval_refusal(me: Principal, src: ProductSource) -> str | None:
        """Why this person can't approve a proposed source, or None: they could have added it to be read at once."""
        return product_reach.source_refusal(athena, me, kind=src.kind, url=src.url, mcp_server=src.mcp_server) or (
            product_reach.REPO_WAITS if product_reach.source_waits(athena, me, kind=src.kind, url=src.url) else None)

    def saved_view(src: ProductSource) -> dict[str, Any] | None:
        """What the last save to GitHub did, for a source that saves knowledge there (feature: knowledge_repo)."""
        if not athena.config.feature(REPO_FEATURE) or not KnowledgeRepo.stores_to(src):
            return None
        last = athena.knowledge_repo.last(src.id)
        if last.get("error"):
            return {"text": f"Couldn't save to GitHub: {last['error']}", "url": "", "failed": True}
        if last.get("pr"):
            n = int(last.get("count") or 0)
            when = ago(_parse_at(last.get("at"))).lower()
            return {"text": f"Saved to GitHub {when}: {n} entr{'y' if n == 1 else 'ies'}", "url": last["pr"], "failed": False}
        return {"text": "Saves new knowledge to GitHub as draft pull requests.", "url": "", "failed": False}

    def internal_drafts(principal: Principal) -> list[dict[str, Any]]:
        """Drafts waiting for approval that cite an internal entry: the reviewer must check the reply says it in its own
        words (the 12-word quote check can't catch a reworded price, limit or hostname)."""
        from ..autosend import citations

        out = []
        drafts = athena.dispatcher.pending(scope=scope_for(principal))
        cited = {d.id: citations(d) for d in drafts}
        ids = sorted({k for ks in cited.values() for k in ks})
        if not ids:
            return []
        with athena.db.session() as s:
            internal = {k.id: k.title for k in s.scalars(select(Knowledge).where(Knowledge.id.in_(ids), Knowledge.visibility == "internal"))}
        for d in drafts:
            hit = [(kid, internal[kid]) for kid in sorted(cited[d.id]) if kid in internal]
            if hit:
                out.append({"id": d.id, "case_id": d.case_id, "entries": hit})
        return out

    # ----- adding --------------------------------------------------------------------------------------------------------

    @app.post("/knowledge/entries")
    async def write_entry(request: Request, p: Principal = Depends(require)) -> Response:
        form = await request.form()
        check_csrf(p, str(form.get("token") or ""))
        acting(p)
        title, body = str(form.get("title") or "").strip(), str(form.get("body") or "").strip()
        kind = str(form.get("kind") or "procedure")
        try:
            if not title:
                raise ValueError("give the entry a title first")
            if not body:
                raise ValueError("write what Athena should know")
            if kind not in WRITE_KINDS:
                raise ValueError("pick a type")
            product = form_product(p, str(form.get("product_id") or ""))
            visibility = "internal" if kind == "note" or form.get("visibility") == "internal" else "public"
            status = "verified" if is_lead(p) else "proposed"
            entry = store.add(title[:500], body, kind=kind, source=str(form.get("source") or "").strip()[:500],
                              product_id=product.id, status=status, created_by=p.id, visibility=visibility)
        except ValueError as e:
            return RedirectResponse(back(panel="write", error=str(e)) + "#panel", status_code=303)
        athena.db.audit(org, p.id, "knowledge.written", knowledge_id=entry.id, status=status, visibility=visibility, product_id=product.id)
        msg = (f"Saved “{title}” to {product.name} as {entry.id}. It's verified, so Athena can cite it now." if status == "verified"
               else f"Proposed “{title}” for {product.name} as {entry.id}. A lead verifies it before Athena relies on it.")
        return RedirectResponse(back(done=msg), status_code=303)

    @app.post("/knowledge/upload")
    async def upload(request: Request, p: Principal = Depends(require)) -> Response:
        form = await request.form()
        check_csrf(p, str(form.get("token") or ""))
        acting(p)
        files = [f for f in form.getlist("files") if not isinstance(f, str) and f.filename and not hidden_upload(f.filename)]
        visibility = "public" if form.get("visibility") == "public" else "internal"
        try:
            if not files:
                raise ValueError("choose at least one file first")
            product = form_product(p, str(form.get("product_id") or ""))
            made = []
            for f in files:
                forms.still_allowed(request)  # reading the file before this one can take minutes
                if not is_lead(p) and _upload_exists(athena, product.id, f.filename or ""):
                    raise ValueError(f"{f.filename} is already there. A lead can replace it; or upload it under a new name.")
                entry = await athena.sources.import_upload(product.id, f.filename or "upload.md", await f.read(), visibility=visibility, actor=p.id)
                if not is_lead(p):
                    store.set_status(entry.id, "proposed", p.id)
                made.append(entry)
        except (ValueError, SourceError) as e:
            return RedirectResponse(back(panel="upload", error=str(e)) + "#panel", status_code=303)
        n = len(made)
        msg = (f"{n} file{'s' if n != 1 else ''} uploaded to {product.name} and verified." if is_lead(p)
               else f"{n} file{'s' if n != 1 else ''} uploaded to {product.name}. Each is a proposed entry a lead will verify.")
        return RedirectResponse(back(done=msg), status_code=303)

    @app.post("/knowledge/sources")
    async def add_source(request: Request, p: Principal = Depends(require)) -> Response:
        form = await request.form()
        check_csrf(p, str(form.get("token") or ""))
        acting(p)
        how = str(form.get("how") or "web")
        schedule = str(form.get("schedule") or "nightly")
        try:
            product = form_product(p, str(form.get("product_id") or ""))
            if schedule not in dict(SCHEDULES):
                raise ValueError("pick how often Athena reads it")
            settings: dict[str, Any] = {}
            if how == "web":
                kind, url, server = str(form.get("what") or "docs"), _source_url(form, how), None
                if kind not in dict(SITE_KINDS):
                    raise ValueError("pick what it is")
            elif how == "github":
                kind, url, server = "internal_kb", _source_url(form, how), None
                exclude = _patterns(str(form.get("exclude") or ""))
                if exclude:
                    settings["exclude"] = exclude
                if athena.config.feature(REPO_FEATURE) and form.get("store"):
                    settings.update({"store": True, "store_folder": "athena"})
            elif how == "mcp":
                kind, url, server = "internal_kb", None, str(form.get("mcp_server") or "")
                tool = str(form.get("tool") or "").strip()
                if not tool:
                    raise ValueError("name the MCP server's read tool that returns the documents")
                settings = {"tool": tool, **({"arguments": {"query": str(form["query"]).strip()}} if str(form.get("query") or "").strip() else {})}
            else:
                raise ValueError("pick a kind of source")
            refused = product_reach.source_refusal(athena, athena.identity.get(p.id) or p, kind=kind, url=url, mcp_server=server)
            if refused and not server:
                raise ValueError(refused)
            waits = product_reach.source_waits(athena, athena.identity.get(p.id) or p, kind=kind, url=url)
            # an MCP server reads for every product, a repository none of theirs uses yet with the company's GitHub access:
            # someone who sees every product approves either
            verified = is_lead(p) and not refused and not waits
            if not verified:
                settings.update(product_reach.proposed(p.id, schedule))
            src = athena.sources.add(product.id, kind=kind, url=url, mcp_server=server, schedule=schedule if verified else "manual",
                                     settings=settings, actor=p.id)
        except (ValueError, SourceError) as e:
            return RedirectResponse(back(panel="source", error=str(e)) + "#panel", status_code=303)
        if verified:
            spawn(athena.sources.sync(src.id, actor=p.id))
            msg = f"Added it to {product.name}. The first sync is running."
        else:
            msg = f"Proposed it for {product.name}. {'Someone who sees every product' if refused or waits else 'A lead'} approves it before the first sync."
        return RedirectResponse(back(tab="sources", done=msg), status_code=303)

    # Registered before source_action, whose "/{verb}" would otherwise take this path.
    @app.post("/knowledge/sources/{source_id}/settings")
    async def source_settings(source_id: str, request: Request, p: Principal = Depends(require)) -> Response:
        """A lead changes which files of a GitHub repository Athena leaves out, and (feature: knowledge_repo) whether Athena saves
        knowledge there and in which folder; only an Admin allows a public repository. The source syncs again at once."""
        form = await request.form()
        check_csrf(p, str(form.get("token") or ""))
        lead(p)
        src = athena.sources.get(source_id)
        if src is None or src.product_id not in {x.id for x in visible_products(p)} or not _is_github(src):
            raise HTTPException(404, "no such source")
        saving: dict[str, Any] = {}
        try:
            exclude = _patterns(str(form.get("exclude") or ""))
            if athena.config.feature(REPO_FEATURE):
                saving = {"store": bool(form.get("store")), "store_folder": clean_folder(form.get("store_folder"))}
                if p.role == "admin":  # internal knowledge in a public repository: an Admin's call alone
                    saving["store_public"] = bool(form.get("store_public"))
        except ValueError as e:
            return RedirectResponse(back(tab="sources", error=str(e)), status_code=303)
        with athena.db.session() as s:
            row = s.get(ProductSource, source_id)
            settings = {k: v for k, v in (row.settings or {}).items() if k != "exclude"}
            settings.update(saving)
            row.settings = {**settings, "exclude": exclude} if exclude else settings
            pending = bool(settings.get("pending_approval"))
        athena.db.audit(org, p.id, "source.settings_changed", source_id=source_id, exclude=exclude, **saving)
        if pending:  # approving it starts the first sync
            return RedirectResponse(back(tab="sources", done="Saved. Approve the source to start its first sync."), status_code=303)
        spawn(athena.sources.sync(source_id, actor=p.id))
        return RedirectResponse(back(tab="sources", done="Saved. A sync is running with the new list."), status_code=303)

    @app.post("/knowledge/sources/{source_id}/{verb}")
    async def source_action(source_id: str, verb: str, token: str = Form(""), p: Principal = Depends(require)) -> Response:
        check_csrf(p, token)
        lead(p)
        src = athena.sources.get(source_id)
        if src is None or src.product_id not in {x.id for x in visible_products(p)}:
            raise HTTPException(404, "no such source")
        if verb == "export":
            return await send_to_github(src, p)
        if verb == "approve":
            refused = approval_refusal(athena.identity.get(p.id) or p, src)
            if refused:
                raise HTTPException(403, refused)
            settings = dict(src.settings or {})
            schedule = settings.pop("requested_schedule", "nightly")
            settings.pop("pending_approval", None)
            with athena.db.session() as s:
                row = s.get(ProductSource, source_id)
                row.settings, row.schedule = settings, schedule
            athena.db.audit(org, p.id, "source.approved", source_id=source_id)
        elif verb != "sync":
            raise HTTPException(404)
        elif (src.settings or {}).get("pending_approval"):
            raise HTTPException(409, "approve it first")
        spawn(athena.sources.sync(source_id, actor=p.id))
        return RedirectResponse(back(tab="sources", done="Sync started. Every entry keeps its id, so citations stay valid."), status_code=303)

    async def send_to_github(src: ProductSource, p: Principal) -> Response:
        """Send to GitHub: one draft pull request with the source's new and changed entries now, instead of with the loop."""
        if not athena.config.feature(REPO_FEATURE) or not KnowledgeRepo.stores_to(src):
            raise HTTPException(404)
        before = athena.knowledge_repo.last(src.id).get("at")
        url = await athena.knowledge_repo.export(src, actor=p.id)
        last = athena.knowledge_repo.last(src.id)
        if url:
            n = int(last.get("count") or 0)
            return RedirectResponse(back(tab="sources", done=f"Opened a draft pull request with {n} entr{'y' if n == 1 else 'ies'}: {url}"),
                                    status_code=303)
        if last.get("at") != before and last.get("error"):
            return RedirectResponse(back(tab="sources", error=f"Couldn't save to GitHub: {last['error']}"), status_code=303)
        return RedirectResponse(back(tab="sources", done="Nothing new to send."), status_code=303)

    # ----- reviewing and editing ---------------------------------------------------------------------------------------

    @app.post("/knowledge/{entry_id}/edit")
    async def edit_entry(entry_id: str, request: Request, p: Principal = Depends(require)) -> Response:
        form = await request.form()
        check_csrf(p, str(form.get("token") or ""))
        acting(p)
        entry = visible_entry(p, entry_id)
        title = str(form.get("title") or "").strip() or entry.title
        body = str(form.get("body") or "").strip()
        visibility = "internal" if entry.kind == "note" or form.get("visibility") == "internal" else "public"
        if not body:
            return RedirectResponse(back(edit=entry_id, error="the text can't be empty") + f"#e-{entry_id}", status_code=303)
        if is_lead(p) or entry.status != "verified":
            store.edit(entry_id, title=title[:500], body=body, visibility=visibility, actor=p.id)
            version = store.version_of(entry_id)
            msg = (f"Saved version {version} of “{title}”. {entry_id} keeps its id, so replies that cite it keep working."
                   if is_lead(p) else "Proposal updated. It still waits for a lead.")
        else:
            store.propose_change(entry_id, title=title[:500], body=body, visibility=visibility, actor=p.id)
            msg = f"Change proposed for {entry_id}. A lead verifies it; the current version stays live until then."
        return RedirectResponse(back(done=msg) + f"#e-{entry_id}", status_code=303)

    @app.post("/knowledge/{entry_id}/status/{verb}")
    async def set_status(entry_id: str, verb: str, token: str = Form(""), p: Principal = Depends(require)) -> Response:
        check_csrf(p, token)
        return decide(entry_id, verb, p)

    @app.post("/ui/knowledge/{entry_id}/{verb}", include_in_schema=False)
    async def ui_knowledge(entry_id: str, verb: str, token: str = Form(""), p: Principal = Depends(require)) -> Response:
        """The older console form (Verify, Reject, Still right, Deprecate); the same rules as the new one."""
        check_csrf(p, token)
        return decide(entry_id, verb, p)

    def decide(entry_id: str, verb: str, p: Principal) -> Response:
        if verb not in ("verified", "rejected", "deprecated"):
            raise HTTPException(404)
        acting(p)
        lead(p)
        entry = visible_entry(p, entry_id)
        was = entry.status
        store.set_status(entry_id, verb, p.id)
        title = entry.title
        msg = {"verified": f"Marked still right. {entry_id} is back in search." if was == "needs_review" else f"Verified “{title}”. Athena can cite {entry_id} now.",
               "rejected": f"Rejected “{title}”. It's kept in history, not deleted.",
               "deprecated": f"Deprecated “{title}”. Athena stops using it; history keeps it."}[verb]
        return RedirectResponse(back(done=msg), status_code=303)

    @app.post("/knowledge/{entry_id}/product")
    async def assign_product(entry_id: str, token: str = Form(""), product_id: str = Form(""), p: Principal = Depends(require)) -> Response:
        """An Admin puts an entry in a product: an older entry with no product (Unassigned), or one filed under the wrong one."""
        check_csrf(p, token)
        if not can_assign(athena.identity.get(p.id) or p):
            raise HTTPException(403, "only an Admin or a Lead can move knowledge between products")
        entry = visible_entry(p, entry_id)
        product = athena.products.get(product_id)
        if product is None or not scope_for(athena.identity.get(p.id) or p).allows_knowledge(product.id):
            return RedirectResponse(back(tab=UNASSIGNED[0], error="pick the product it belongs to") + f"#e-{entry_id}", status_code=303)
        store.assign(entry_id, product.id, p.id)
        return RedirectResponse(back(tab=UNASSIGNED[0] if not entry.product_id else None,
                                     done=f"Moved “{entry.title}” to {product.name}. Athena uses it for {product.name} from now on."),
                                status_code=303)

    @app.post("/knowledge/changes/{change_id}/{verb}")
    async def decide_change(change_id: str, verb: str, token: str = Form(""), p: Principal = Depends(require)) -> Response:
        check_csrf(p, token)
        lead(p)
        if verb not in ("apply", "reject"):
            raise HTTPException(404)
        change = next((c for c in store.pending_changes() if c.id == change_id), None)
        if change is None:
            raise HTTPException(404, "no such change")
        visible_entry(p, change.knowledge_id)
        entry = store.decide_change(change_id, apply=verb == "apply", actor=p.id)
        if entry is None:
            raise HTTPException(404, "no such change")
        msg = (f"Applied the change to “{entry.title}”: version {store.version_of(entry.id)}, credited to {name_of(change.changed_by)}."
               if verb == "apply" else "Rejected the proposed change. The current version stays.")
        return RedirectResponse(back(done=msg) + f"#e-{entry.id}", status_code=303)

    @app.get("/knowledge/{entry_id}/original", tags=["knowledge"])
    async def original(entry_id: str, p: Principal = Depends(require)) -> Response:
        """The file an entry was uploaded from. Asked for by entry, never by storage key, so the entry's own check
        decides; Athena reads the file itself, so a bucket's address or link never reaches the browser."""
        visible_entry(p, entry_id)
        kept = athena.storage.original(entry_id)
        if kept is None:
            raise HTTPException(404, "this entry has no original file")
        try:
            data = await asyncio.to_thread(athena.storage.read, kept)
        except StorageError as e:
            raise HTTPException(502, f"The original can't be read: {e}") from e
        return Response(data, media_type=kept.content_type, headers=attachment(kept.filename))

    @app.get("/api/knowledge/{entry_id}/versions", tags=["knowledge"])
    async def api_versions(entry_id: str, p: Principal = Depends(require)) -> list[dict[str, Any]]:
        entry = visible_entry(p, entry_id)
        rows = store.versions([entry_id]).get(entry_id, [])
        if not rows:
            return [{"version": 1, "state": "live", "title": entry.title, "visibility": entry.visibility, "changed_by": entry.created_by,
                     "at": entry.created_at.isoformat() + "Z"}]
        return [{"id": v.id, "version": v.version or None, "state": v.state, "title": v.title, "body": v.body, "visibility": v.visibility,
                 "changed_by": v.changed_by, "at": v.created_at.isoformat() + "Z"} for v in rows]


def _is_github(src: ProductSource) -> bool:
    """An internal source read from a GitHub repository (not an MCP server or the uploads)."""
    return src.kind == "internal_kb" and bool(src.url) and not src.mcp_server and not (src.settings or {}).get("uploads")


def _parse_at(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _patterns(text: str) -> list[str]:
    """The "Leave out" field: patterns separated by commas, at most 20 of at most 200 characters each."""
    patterns = [x.strip() for x in text.split(",") if x.strip()]
    if len(patterns) > MAX_PATTERNS or any(len(x) > 200 for x in patterns):
        raise ValueError("too many or too long 'leave out' patterns")
    return patterns


def _upload_exists(athena: Athena, product_id: str, filename: str) -> bool:
    name = filename.replace("\\", "/").rsplit("/", 1)[-1]
    with athena.db.session() as s:
        ids = [x.id for x in s.scalars(select(ProductSource).where(ProductSource.product_id == product_id)) if (x.settings or {}).get("uploads")]
        return bool(ids) and s.scalars(select(SourcePage.id).where(SourcePage.source_id.in_(ids), SourcePage.url == f"upload:{name}")).first() is not None


def _source_url(form: Any, how: str) -> str:
    """The address for the kind of source picked. The page has one field per kind (url_web, url_github) and a browser sends
    them all, the hidden ones empty, so each kind reads its own. A plain `url` (the API, older pages) still works."""
    own = str(form.get(f"url_{how}") or "").strip()
    return own or next((u for u in (str(v).strip() for v in form.getlist("url")) if u), "")
