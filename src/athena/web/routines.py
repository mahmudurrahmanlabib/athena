"""Athena's routines (design 07 and 07a): what she does on her own for a project, and the daily tech watch.

Pages (admins, and leads for their projects):
- /routines                         → the current (or first) project's routines
- /routines/{slug}                  every routine in code, its level and schedule, switched per project (routines.py)
- /routines/{slug}/tech-watch       the project's stack, advisory sources, owner, run hour and digest (techwatch/)
API: GET/PUT /api/routines/{slug}. The goals step of the same flow lives in web/goals.py.

The three pages share the flow sub-nav "Athena's routines": handed over → on her own → tech watch → goals → on duty.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select

from .. import routines
from ..db import Product, now
from ..db_techwatch import VulnItem
from ..identity import Principal
from ..scope import scope_for
from ..techwatch.advisories import SEVERITY_TO_CASE
from ..techwatch.stack import ECOSYSTEMS, PLATFORM, StackItem, normalize_name
from ..techwatch.versions import minimum_version
from .ui import SettingsLink, add_settings_link, current_project_id

if TYPE_CHECKING:
    from ..runtime import Athena

LEAD_ROLES = ("admin", "lead")
SOURCE_INFO = {
    "osv": ("OSV", "Packagist, npm, PyPI, Go and more", "package"),
    "ghsa": ("GitHub Security Advisories", "Reviewed advisories with affected ranges", "github"),
    "nvd": ("NVD by CPE", "Platforms such as PHP, WordPress and Node.js", "database"),
}
SEVERITY_WORDS = (("critical", "Critical", "Case, alert, top of the digest"), ("high", "High", "Case and alert"),
                  ("medium", "Medium", "Case and alert"), ("low", "Low", "Case and alert"),
                  ("unknown", "Severity not given", "Case and alert"))
SHOW = {"all": "All", "auto": "Run by themselves", "person": "Wait for a person"}
EXACT_VERSION = re.compile(r"v?\d+(\.\d+)*([-+][0-9A-Za-z.-]+)?")

add_settings_link(SettingsLink("routines", "Routines", "/routines", icon="zap", order=20, roles=("admin", "lead")))


def can_manage(p: Principal | None) -> bool:
    return p is not None and p.role in LEAD_ROLES


def projects_for_page(athena: Athena, p: Principal) -> list[Product]:
    scope = scope_for(athena.identity.get(p.id) or p)
    return [x for x in athena.products.all() if scope.allows(x.id)]


def resolve_product(athena: Athena, slug: str, p: Principal) -> Product:
    product = athena.products.resolve(slug) or athena.products.get(slug)
    if product is None or not scope_for(athena.identity.get(p.id) or p).allows(product.id):
        raise HTTPException(404, f"unknown project {slug}")
    return product


def pick_project(athena: Athena, request: Request, p: Principal) -> Product | None:
    """The project in the switcher cookie when this person may see it, else their first."""
    mine = projects_for_page(athena, p)
    current = current_project_id(request)
    return next((x for x in mine if x.id == current), mine[0] if mine else None)


def handover_href(athena: Athena, product: Product) -> str | None:
    return f"/products/{product.slug}" if athena.config.feature("product_onboarding") else None


def watch_started(athena: Athena, product: Product) -> bool:
    if not athena.config.feature("vuln_watch") or not routines.runs(athena.db, "tech_watch", product.id):
        return False
    return bool(athena.techwatch.stack(product) or athena.techwatch.settings(product).get("repos"))


def flow(athena: Athena, product: Product, current: str, *, rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """The wizard variables for the "Athena's routines" sub-nav (and the handed-over pill in the top bar)."""
    from ..goals import goals as goals_of

    name = product.name or product.slug
    rows = rows if rows is not None else routines.state(athena, product)
    count = routines.summary(rows)
    onboarded = product.onboarded_at is not None
    goal_n = sum(1 for g in goals_of(athena, product.id) if g.enabled)
    watching = watch_started(athena, product)
    steps = [
        {"key": "handover", "title": f"{name} handed over" if onboarded else f"Hand over {name}",
         "sub": "Brief and settings approved" if onboarded else "Not handed over yet", "icon": "check-circle",
         "href": handover_href(athena, product), "done": onboarded},
        {"key": "routines", "title": "On her own", "sub": f"{count['on']} of {count['total']} routines on", "icon": "zap",
         "href": f"/routines/{product.slug}", "done": routines.reviewed(athena, product.id)},
        {"key": "techwatch", "title": "Tech watch",
         "sub": f"Daily at {athena.techwatch.run_hour():02d}:00" if watching else "Stack, advisories, digest",
         "icon": "shield-check", "href": f"/routines/{product.slug}/tech-watch", "done": watching},
        {"key": "goals", "title": "Goals and quests", "sub": f"{goal_n} goal{'s' if goal_n != 1 else ''} on" if goal_n else
         "What good looks like", "icon": "target", "href": f"/routines/{product.slug}/goals", "done": goal_n > 0},
        {"key": "duty", "title": "On duty", "sub": "Her first morning", "icon": "sun", "href": "/", "done": False},
    ]
    index = {"routines": 1, "techwatch": 2, "goals": 3}.get(current, 0)
    return {"wizard_steps": steps, "wizard_current": current, "flow_title": f"Athena's routines · {index} of 3",
            "product": product, "project_name": name, "onboarded": onboarded,
            "wizard_title": f"{name} / {({'routines': 'Routines', 'techwatch': 'Tech watch', 'goals': 'Goals'}).get(current, '')}",
            "wizard_badge": "Admin setup" if athena.setup is not None and not athena.setup.complete() else ""}


# Notices these routines post without a case (dispatcher.notify_team(..., kind=...) and no case): chat bots send them
# to their alert channel unless a route names the kind.
NO_CASE_NOTICES = frozenset({"briefing", "voc", "tech_digest", "product_report", "notice"})


def where_they_post(athena: Athena, product: Product, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Which channel each running routine's notices reach, asked of each team chat's own routing (connectors/routing.py),
    so the page shows what the code will do."""
    from ..connectors.chat_bot import ChatBot

    out: list[dict[str, Any]] = []
    case = {"product": product.slug, "product_id": product.id, "kind": "customer"}
    for conn in athena.connectors.all():
        if "notify" not in conn.capabilities or not isinstance(conn, ChatBot):
            continue
        channels: dict[str, list[str]] = {}
        for r in rows:
            if not r["notice"] or not r["on"]:
                continue
            try:
                ch = conn.route(None if r["notice"] in NO_CASE_NOTICES else case, r["notice"])
            except Exception:  # a route that can't be read shows nothing rather than a wrong channel
                continue
            if ch:
                channels.setdefault(str(ch), []).append(r["name"])
        for ch, names in channels.items():
            out.append({"brand": conn.type, "channel": ch, "what": ", ".join(names), "connector": conn.name})
    slack_channel = (product.settings or {}).get("slack_channel")
    if slack_channel:
        out.insert(0, {"brand": "slack", "channel": str(slack_channel),
                       "what": f"{product.name or product.slug}'s own channel, set on the project", "connector": ""})
    return out


def install(app: FastAPI, athena: Athena, *, reviewer: Callable[..., Principal], page: Callable[..., HTMLResponse],
            check_csrf: Callable[[Principal, str], None]) -> None:

    def manager(p: Principal) -> None:
        if not can_manage(p):
            raise HTTPException(403, "only an admin or a lead can change a project's routines")

    def back(url: str, error: str | None = None, done: str | None = None) -> RedirectResponse:
        if error:
            url += ("&" if "?" in url else "?") + f"error={quote(error)}"
        elif done:
            url += ("&" if "?" in url else "?") + f"done={quote(done)}"
        return RedirectResponse(url, status_code=303)

    async def form_of(request: Request, p: Principal) -> Any:
        form = await request.form()
        check_csrf(p, str(form.get("token", "")))
        return form

    # ----- routines -----------------------------------------------------------------------------------------------

    @app.get("/routines", include_in_schema=False)
    async def routines_index(request: Request, p: Principal = Depends(reviewer)) -> Response:
        manager(p)
        product = pick_project(athena, request, p)
        if product is None:
            return page(request, "routines_empty.html", p, wizard_title="Routines")
        return RedirectResponse(f"/routines/{product.slug}", status_code=303)

    @app.get("/routines/{slug}", response_class=HTMLResponse, include_in_schema=False)
    async def routines_page(slug: str, request: Request, show: str = "all", p: Principal = Depends(reviewer)) -> HTMLResponse:
        manager(p)
        product = resolve_product(athena, slug, p)
        rows = routines.state(athena, product)
        show = show if show in SHOW else "all"
        keep = [r for r in rows if show == "all" or (r["waits"] if show == "person" else not r["waits"])]
        groups = []
        for gid, gname, gicon in routines.GROUPS:
            all_in = [r for r in rows if r["group"] == gid]
            shown = [r for r in keep if r["group"] == gid]
            if shown:
                groups.append({"id": gid, "name": gname, "icon": gicon, "rows": shown,
                               "count": f"{sum(1 for r in all_in if r['on'])} of {len(all_in)} on"})
        gate = athena.config.policy.human_approval_from
        return page(request, "routines.html", p, rows=rows, groups=groups, show=show, shows=SHOW, summary=routines.summary(rows),
                    gate_from=gate, posts=where_they_post(athena, product, rows), projects=projects_for_page(athena, p),
                    lead=athena.identity.get(athena.upkeep.product_lead(product.id)), **flow(athena, product, "routines", rows=rows))

    @app.post("/routines/{slug}", include_in_schema=False)
    async def routines_save(slug: str, request: Request, p: Principal = Depends(reviewer)) -> Response:
        manager(p)
        product = resolve_product(athena, slug, p)
        form = await form_of(request, p)
        shown, on = set(form.getlist("shown")), set(form.getlist("on"))
        rows = {r["id"]: r for r in routines.state(athena, product)}
        changes = {rid: rid in on for rid in shown if rid in rows and rows[rid]["switchable"]}
        try:
            routines.set_switches(athena, product.id, changes, by=p.id)
        except routines.RoutineError as e:
            return back(f"/routines/{product.slug}", error=str(e))
        routines.mark_reviewed(athena, product.id, by=p.id)
        if form.get("next") == "stay":
            return back(f"/routines/{product.slug}", done="Saved")
        return RedirectResponse(f"/routines/{product.slug}/tech-watch", status_code=303)

    @app.post("/routines/{slug}/all-on", include_in_schema=False)
    async def routines_all_on(slug: str, request: Request, p: Principal = Depends(reviewer)) -> Response:
        manager(p)
        product = resolve_product(athena, slug, p)
        await form_of(request, p)
        changes = {r["id"]: True for r in routines.state(athena, product) if r["switchable"] and not r["switch_on"]}
        routines.set_switches(athena, product.id, changes, by=p.id)
        return back(f"/routines/{product.slug}", done="Every routine that can run here is on")

    @app.get("/api/routines/{slug}", tags=["routines"])
    async def api_routines(slug: str, p: Principal = Depends(reviewer)) -> dict[str, Any]:
        """Every routine for one project: level, schedule, whether it needs a model, and whether it runs (and why not)."""
        product = resolve_product(athena, slug, p)
        rows = routines.state(athena, product)
        return {"product": product.slug, "routines": rows, "summary": routines.summary(rows)}

    @app.put("/api/routines/{slug}", tags=["routines"])
    async def api_set_routines(slug: str, payload: dict[str, Any], p: Principal = Depends(reviewer)) -> dict[str, Any]:
        """Body: {routine_id: true|false, ...}. Admins and leads. Fixed routines and routines whose feature is off refuse."""
        manager(p)
        product = resolve_product(athena, slug, p)
        try:
            rows = routines.set_switches(athena, product.id, payload, by=p.id)
        except routines.RoutineError as e:
            raise HTTPException(400, str(e)) from None
        return {"product": product.slug, "routines": rows, "summary": routines.summary(rows)}

    # ----- tech watch -----------------------------------------------------------------------------------------------

    def watch_view(product: Product) -> dict[str, Any]:
        tw = athena.techwatch
        settings = tw.settings(product)
        stack = tw.stack(product)
        found = (product.settings or {}).get("stack_found") or {}
        off = set(settings.get("sources_off") or [])
        configured = set(athena.config.techwatch.sources)
        adv_sources = [{"id": sid, "name": name, "desc": desc, "icon": icon, "available": sid in configured,
                        "on": sid in configured and sid not in off} for sid, (name, desc, icon) in SOURCE_INFO.items()]
        for feed in athena.config.techwatch.feeds:
            adv_sources.append({"id": "feeds", "name": feed.get("label") or "Advisory feed", "desc": str(feed.get("url", "")),
                                "icon": "rss", "available": True, "on": "feeds" not in off})
        release_sources = []
        if athena.config.feature("release_followups"):
            for repo in settings.get("repos") or []:
                release_sources.append({"name": f"Releases of {repo}", "desc": "Matched to the cases each one fixes",
                                        "brand": "github", "href": "/releases"})
        if athena.config.feature("watched_pages"):
            from ..watch import WatchStore

            for page_row in WatchStore(athena.db, athena.config.organization_id).all(product_ids={product.id}):
                release_sources.append({"name": page_row.label or page_row.url, "desc": f"Checked every {page_row.every_minutes} min"
                                        + ("" if page_row.enabled else " · paused"), "brand": "rss", "href": "/watched-pages"})
        with athena.db.session() as s:
            not_applicable = list(s.scalars(select(VulnItem).where(VulnItem.product_id == product.id,
                                                                  VulnItem.status == "not_applicable")
                                            .order_by(VulnItem.first_seen_at.desc()).limit(30)))
        digest = athena.db.kv_get("techwatch_digest", product.id)
        owner = athena.identity.get(settings.get("security_owner"))
        posts = [x for x in where_they_post(athena, product, [{"notice": "tech_digest", "on": True, "name": "Tech digest"}])]
        return {
            "platforms": [i for i in stack if i.ecosystem == PLATFORM],
            "packages": [i for i in stack if i.ecosystem != PLATFORM],
            "stack_count": len(stack), "unversioned": sum(1 for i in stack if not i.version),
            "found_at": found.get("at"), "found_errors": found.get("errors") or [], "found_any": bool(found.get("items")),
            "repos": settings.get("repos") or [], "manifests": settings.get("manifests") or [],
            "adv_sources": adv_sources, "release_sources": release_sources,
            "source_count": sum(1 for x in adv_sources if x["on"]), "not_applicable": not_applicable,
            "digest": digest, "owner": owner, "people": [x for x in athena.identity.all() if x.role not in ("viewer",)],
            "run_hour": tw.run_hour(), "hours": sorted({6, 7, 8, tw.run_hour()}),
            "weekly": athena.config.techwatch.weekly_report_weekday, "watch_on": athena.config.feature("vuln_watch"),
            "routine_on": routines.runs(athena.db, "tech_watch", product.id), "digest_posts": posts,
            "severities": [(key, words, SEVERITY_TO_CASE[key], what) for key, words, what in SEVERITY_WORDS],
            "ecosystems": ECOSYSTEMS, "last_ok": athena.db.kv_get("techwatch_last_ok", product.id),
            "github_ok": any(c.type == "github" for c in athena.connectors.all()), "tz": athena.config.timezone,
        }

    @app.get("/routines/{slug}/tech-watch", response_class=HTMLResponse, include_in_schema=False)
    async def techwatch_page(slug: str, request: Request, p: Principal = Depends(reviewer)) -> HTMLResponse:
        manager(p)
        product = resolve_product(athena, slug, p)
        return page(request, "techwatch.html", p, projects=projects_for_page(athena, p), **watch_view(product),
                    **flow(athena, product, "techwatch"))

    def tw_url(product: Product) -> str:
        return f"/routines/{product.slug}/tech-watch"

    @app.post("/routines/{slug}/tech-watch/stack", include_in_schema=False)
    async def techwatch_add(slug: str, request: Request, p: Principal = Depends(reviewer)) -> Response:
        """Add (or replace) one declared component: ecosystem, name, a version or a constraint, an optional CPE."""
        manager(p)
        product = resolve_product(athena, slug, p)
        form = await form_of(request, p)
        eco, name = str(form.get("ecosystem", "")).strip(), str(form.get("name", "")).strip()
        raw, cpe = str(form.get("version", "")).strip(), str(form.get("cpe", "")).strip()
        item: dict[str, Any] = {"ecosystem": eco, "name": name}
        if raw:
            if EXACT_VERSION.fullmatch(raw):  # 3.1.2, v20.11.0, 1.0.0-beta.2; anything else (^5.2, 20.x, >=8.1) is a constraint
                item["version"] = raw
            else:
                lowest, pinned = minimum_version(raw)
                item.update({"constraint": raw, "version": lowest, "pinned": pinned} if lowest else {"constraint": raw})
        if cpe:
            item["cpe"] = cpe
        declared = [d for d in (product.settings or {}).get("stack") or []
                    if (d.get("ecosystem"), normalize_name(d.get("ecosystem", ""), d.get("name", ""))) != (eco, normalize_name(eco, name))]
        ignored = [k for k in athena.techwatch.settings(product).get("ignored") or [] if tuple(k) != (eco, normalize_name(eco, name))]
        try:
            athena.techwatch.configure(product.id, stack=[*declared, item], ignored=ignored, actor=p.id)
        except ValueError as e:
            return back(tw_url(product), error=str(e))
        return back(tw_url(product) + "#stack", done=f"Added {name}")

    @app.post("/routines/{slug}/tech-watch/stack/remove", include_in_schema=False)
    async def techwatch_remove(slug: str, request: Request, p: Principal = Depends(reviewer)) -> Response:
        """Remove a component: a declared one is deleted, one read from the repo is ignored from now on."""
        manager(p)
        product = resolve_product(athena, slug, p)
        form = await form_of(request, p)
        eco, name = str(form.get("ecosystem", "")), str(form.get("name", ""))
        key = (eco, normalize_name(eco, name))
        declared = [d for d in (product.settings or {}).get("stack") or []
                    if (d.get("ecosystem"), normalize_name(d.get("ecosystem", ""), d.get("name", ""))) != key]
        found = [StackItem.from_dict(d) for d in ((product.settings or {}).get("stack_found") or {}).get("items") or []]
        ignored = [list(k) for k in athena.techwatch.settings(product).get("ignored") or []]
        if any(i.key == key for i in found) and list(key) not in ignored:
            ignored.append(list(key))
        athena.techwatch.configure(product.id, stack=declared, ignored=ignored, actor=p.id)
        return back(tw_url(product) + "#stack", done=f"Removed {name}")

    @app.post("/routines/{slug}/tech-watch/settings", include_in_schema=False)
    async def techwatch_settings(slug: str, request: Request, p: Principal = Depends(reviewer)) -> Response:
        """Security owner, repos, which advisory sources this project asks, and the daily run hour (every project)."""
        manager(p)
        product = resolve_product(athena, slug, p)
        form = await form_of(request, p)
        changes: dict[str, Any] = {}
        if "security_owner" in form:
            changes["security_owner"] = str(form.get("security_owner") or "")
        if "repos" in form:
            changes["repos"] = [r.strip() for r in str(form.get("repos", "")).replace("\n", ",").split(",") if r.strip()]
        if form.get("sources_form"):
            picked = set(form.getlist("sources"))
            changes["sources_off"] = sorted(sid for sid in ("osv", "ghsa", "nvd", "feeds") if sid not in picked)
        try:
            if changes:
                athena.techwatch.configure(product.id, actor=p.id, **changes)
            if form.get("run_hour") not in (None, ""):
                hour = int(str(form.get("run_hour")))
                if not 0 <= hour <= 23:
                    raise ValueError("the run hour is 0 to 23")
                athena.db.kv_set("techwatch", "run_hour", hour)
                athena.db.audit(athena.config.organization_id, p.id, "techwatch.run_hour", hour=hour)
        except ValueError as e:
            return back(tw_url(product), error=str(e))
        return back(tw_url(product), done="Saved")

    @app.post("/routines/{slug}/tech-watch/read-repo", include_in_schema=False)
    async def techwatch_read_repo(slug: str, request: Request, p: Principal = Depends(reviewer)) -> Response:
        manager(p)
        product = resolve_product(athena, slug, p)
        await form_of(request, p)
        if not athena.techwatch.settings(product).get("repos"):
            return back(tw_url(product), error="Add the project's repository first")
        async with httpx.AsyncClient(timeout=30.0, transport=athena.techwatch.transport,
                                     headers={"User-Agent": "Athena-Support/0.1"}) as http:
            errors = await athena.techwatch.refresh_stack(product, http)
        athena.db.audit(athena.config.organization_id, p.id, "techwatch.stack_read", product_id=product.id, errors=errors)
        if errors:
            return back(tw_url(product), error="Couldn't read: " + "; ".join(errors)[:300])
        return back(tw_url(product) + "#stack", done="Read the repository again")

    @app.post("/routines/{slug}/tech-watch/run", include_in_schema=False)
    async def techwatch_run(slug: str, request: Request, p: Principal = Depends(reviewer)) -> Response:
        manager(p)
        product = resolve_product(athena, slug, p)
        await form_of(request, p)
        if not athena.config.feature("vuln_watch"):
            return back(tw_url(product), error="The tech watch is off for this Athena (features: vuln_watch)")
        [run] = await athena.techwatch.run(product.id)
        await athena.techwatch.post_digest(product)
        athena.db.audit(athena.config.organization_id, p.id, "techwatch.run", product=product.slug)
        if run.errors:
            return back(tw_url(product), error="Checked, with problems: " + "; ".join(run.errors)[:300])
        found = run.new["applies"] + run.new["needs_review"]
        return back(tw_url(product) + "#digest", done=f"checked {run.checked} components; {found} need a look")

    @app.post("/routines/{slug}/tech-watch/start", include_in_schema=False)
    async def techwatch_start(slug: str, request: Request, p: Principal = Depends(reviewer)) -> Response:
        """Start the watch for this project (the routine's switch) and go on to goals."""
        manager(p)
        product = resolve_product(athena, slug, p)
        await form_of(request, p)
        if athena.config.feature("vuln_watch") and not routines.runs(athena.db, "tech_watch", product.id):
            routines.set_switches(athena, product.id, {"tech_watch": True}, by=p.id)
        athena.db.kv_set("techwatch_started", product.id, {"by": p.id, "at": now().isoformat(timespec="seconds")})
        return RedirectResponse(f"/routines/{product.slug}/goals", status_code=303)

    from .goals import install as install_goals  # the flow's last step, and each person's quests

    install_goals(app, athena, reviewer=reviewer, page=page, check_csrf=check_csrf)
