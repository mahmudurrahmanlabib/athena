"""Goals and daily quests (design 07b) for one project, the last step of "Athena's routines".

Pages:
- /goals                              → the current (or first) project's goals
- /routines/{slug}/goals              goals measured from records (project or one person), today's quests, points,
                                      the streak, and the leaderboard switch (off by default, per project team)
Everyone on the project can look and work their own quests; admins and leads set goals and the leaderboard.
API: GET /api/goals/{slug}, GET /api/me/quests, POST /api/me/quests/{id}/snooze and /done.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select

from .. import goals
from ..db import TeamMember
from ..identity import Principal
from .routines import can_manage, flow, pick_project, projects_for_page, resolve_product
from .ui import route_exists

if TYPE_CHECKING:
    from ..db import Product
    from ..runtime import Athena


def install(app: FastAPI, athena: Athena, *, reviewer: Callable[..., Principal], page: Callable[..., HTMLResponse],
            check_csrf: Callable[[Principal, str], None]) -> None:

    def manager(p: Principal) -> None:
        if not can_manage(p):
            raise HTTPException(403, "only an admin or a lead can change a project's goals")

    def url(product: Product, **params: str) -> str:
        query = "&".join(f"{k}={quote(v)}" for k, v in params.items() if v)
        return f"/routines/{product.slug}/goals" + (f"?{query}" if query else "")

    def back(target: str, *, error: str | None = None, done: str | None = None) -> RedirectResponse:
        if error or done:
            target += ("&" if "?" in target else "?") + ("error=" + quote(error) if error else "done=" + quote(done or ""))
        return RedirectResponse(target, status_code=303)

    async def form_of(request: Request, p: Principal) -> Any:
        form = await request.form()
        check_csrf(p, str(form.get("token", "")))
        return form

    def where_quests_go(person: Principal, request: Request) -> str:
        with athena.db.session() as s:
            member = s.scalars(select(TeamMember).where(TeamMember.principal_id == person.id,
                                                        TeamMember.opted_in_at.is_not(None))).first()
        if member is not None and athena.config.feature("hello_athena"):
            return f"Posted at {member.briefing_time} in {person.display_name}'s {member.surface.capitalize()} DM"
        if route_exists(request.app, "/morning"):
            return f"On {person.display_name}'s morning page"
        return "Here, from today's records"

    @app.get("/goals", include_in_schema=False)
    async def goals_index(request: Request, p: Principal = Depends(reviewer)) -> Response:
        product = pick_project(athena, request, p)
        if product is None:
            return page(request, "routines_empty.html", p, wizard_title="Goals")
        return RedirectResponse(f"/routines/{product.slug}/goals", status_code=303)

    @app.get("/routines/{slug}/goals", response_class=HTMLResponse, include_in_schema=False)
    async def goals_page(slug: str, request: Request, who: str = "", period: str = "week",
                         p: Principal = Depends(reviewer)) -> HTMLResponse:
        product = resolve_product(athena, slug, p)
        lead = can_manage(p)
        period = period if period in goals.PERIODS else "week"
        people = goals.project_people(athena, product.id)
        options = [x for x in people if lead or x.id == p.id]
        default = "team" if lead or p.id not in {x.id for x in people} else p.id
        who = who if who == "team" or who in {x.id for x in options} else default
        person = next((x for x in options if x.id == who), None)
        tz = goals.person_timezone(athena, p.id)
        start, end, period_label, _ = goals.window(period, tz)
        rows = goals.goal_rows(athena, product.id, period=period, tz=tz, person=person.id if person else None)
        have = {r["metric"] for r in rows}
        addable = [m for m in goals.available_metrics(athena.config) if m.key not in have]
        quester = person or p
        quests = goals.quests_for(athena, quester.id)
        qtz = goals.person_timezone(athena, quester.id)
        today_start, today_end, _, _ = goals.window("week", qtz)
        day0 = goals._utc(goals.local_now(qtz).date(), qtz)
        earned = goals.points_for(athena, quester.id, day0, goals.now())["total"]
        week_points = goals.points_for(athena, quester.id, today_start, today_end)
        board_on = goals.leaderboard_on(athena, product.id)
        on_project = p.id in {x.id for x in people}
        board = goals.leaderboard(athena, product.id, tz=tz) if board_on and (lead or on_project) else []
        ctx = flow(athena, product, "goals") if lead else {"product": product, "project_name": product.name or product.slug,
                                                            "onboarded": product.onboarded_at is not None,
                                                            "wizard_title": f"{product.name or product.slug} / Goals"}
        return page(request, "goals.html", p, lead=lead, period=period, periods=goals.PERIODS, period_label=period_label,
                    who=who, person=person, people=options, team_count=len(people), rows=rows, addable=addable,
                    metrics=goals.METRICS, suggested=[m for m in goals.available_metrics(athena.config)],
                    default_targets={m.key: (athena.config.policy.first_response_minutes if m.key == "first_response" else m.default)
                                     for m in goals.METRICS.values()},
                    points=goals.POINTS, no_points=goals.NO_POINTS, quests=quests, quester=quester, mine=quester.id == p.id,
                    quests_where=where_quests_go(quester, request), earned=earned, week_points=week_points,
                    offer=sum(q["points"] for q in quests if not q["done"]), left=sum(1 for q in quests if not q["done"]),
                    streak=goals.streak(athena, quester.id), badges=goals.badges(athena, quester.id),
                    board_on=board_on, board=board, projects=projects_for_page(athena, p),
                    csat_on=athena.config.feature("csat_survey"), **ctx)

    @app.post("/routines/{slug}/goals/add", include_in_schema=False)
    async def goals_add(slug: str, request: Request, p: Principal = Depends(reviewer)) -> Response:
        manager(p)
        product = resolve_product(athena, slug, p)
        form = await form_of(request, p)
        try:
            goals.add_goal(athena, product.id, str(form.get("metric", "")), form.get("target"), by=p.id)
        except goals.GoalError as e:
            return back(url(product), error=str(e))
        return back(url(product), done="Goal added")

    @app.post("/routines/{slug}/goals/setup", include_in_schema=False)
    async def goals_setup(slug: str, request: Request, p: Principal = Depends(reviewer)) -> Response:
        """The first save: add each suggested goal that's switched on, with its target, then go on duty."""
        manager(p)
        product = resolve_product(athena, slug, p)
        form = await form_of(request, p)
        try:
            for metric in form.getlist("metric"):
                goals.add_goal(athena, product.id, str(metric), form.get(f"target_{metric}"), by=p.id)
        except goals.GoalError as e:
            return back(url(product), error=str(e))
        return RedirectResponse("/", status_code=303)

    @app.post("/routines/{slug}/goals/leaderboard", include_in_schema=False)
    async def goals_leaderboard(slug: str, request: Request, p: Principal = Depends(reviewer)) -> Response:
        manager(p)
        product = resolve_product(athena, slug, p)
        form = await form_of(request, p)
        goals.set_leaderboard(athena, product.id, form.get("on") == "on", by=p.id)
        return back(url(product) + "#leaderboard")

    @app.post("/routines/{slug}/goals/{goal_id}", include_in_schema=False)
    async def goals_update(slug: str, goal_id: str, request: Request, p: Principal = Depends(reviewer)) -> Response:
        manager(p)
        product = resolve_product(athena, slug, p)
        form = await form_of(request, p)
        if goal_id not in {g.id for g in goals.goals(athena, product.id)}:
            raise HTTPException(404, "no such goal")
        try:
            if form.get("remove"):
                goals.remove_goal(athena, goal_id, by=p.id)
            else:
                enabled = (form.get("enabled") == "on") if form.get("enabled_form") else None
                goals.update_goal(athena, goal_id, by=p.id, target=form.get("target"), enabled=enabled)
        except goals.GoalError as e:
            return back(url(product), error=str(e))
        return back(url(product, who=str(form.get("who", "")), period=str(form.get("period", ""))))

    # ----- quests (each person's own) -----------------------------------------------------------------------------

    def safe_next(value: Any) -> str:
        nxt = str(value or "/goals")
        return nxt if nxt.startswith("/") and not nxt.startswith("//") else "/goals"

    @app.post("/quests/{quest_id}/{verb}", include_in_schema=False)
    async def quest_action(quest_id: str, verb: str, request: Request, p: Principal = Depends(reviewer)) -> Response:
        form = await form_of(request, p)
        nxt = safe_next(form.get("next"))
        try:
            if verb == "snooze":
                goals.snooze(athena, quest_id, by=p.id, on=True)
            elif verb == "unsnooze":
                goals.snooze(athena, quest_id, by=p.id, on=False)
            elif verb == "done":
                goals.confirm_done(athena, quest_id, by=p.id)
            else:
                raise HTTPException(404)
        except goals.GoalError as e:
            return back(nxt, error=str(e))
        return back(nxt + "#quests")

    @app.get("/api/me/quests", tags=["goals"])
    async def api_my_quests(p: Principal = Depends(reviewer)) -> list[dict[str, Any]]:
        """Today's quests, from the records: [{id, title, done, points, kind, status, meta, due, urgent, href, when}]."""
        return goals.quests_for(athena, p.id)

    @app.post("/api/me/quests/{quest_id}/{verb}", tags=["goals"])
    async def api_quest_action(quest_id: str, verb: str, p: Principal = Depends(reviewer)) -> dict[str, Any]:
        """verb: snooze | unsnooze | done (refused while the record still shows the work waiting)."""
        try:
            if verb in ("snooze", "unsnooze"):
                row = goals.snooze(athena, quest_id, by=p.id, on=verb == "snooze")
            elif verb == "done":
                row = goals.confirm_done(athena, quest_id, by=p.id)
            else:
                raise HTTPException(404, "verb is snooze, unsnooze or done")
        except goals.GoalError as e:
            raise HTTPException(409, str(e)) from None
        return {"id": row.id, "status": row.status}

    @app.get("/api/goals/{slug}", tags=["goals"])
    async def api_goals(slug: str, period: str = "week", person: str | None = None, p: Principal = Depends(reviewer)) -> dict[str, Any]:
        """The project's goals measured from records over this week, month or quarter (or for one person: leads and
        admins may ask about anyone on the project, others only about themselves)."""
        product = resolve_product(athena, slug, p)
        if period not in goals.PERIODS:
            raise HTTPException(400, f"period is one of {', '.join(goals.PERIODS)}")
        if person and person != p.id and not can_manage(p):
            raise HTTPException(403, "you can see the project's numbers and your own")
        tz = goals.person_timezone(athena, p.id)
        start, end, label, _ = goals.window(period, tz)
        return {"product": product.slug, "period": period, "label": label, "person": person,
                "goals": goals.goal_rows(athena, product.id, period=period, tz=tz, person=person),
                "leaderboard": goals.leaderboard_on(athena, product.id)}
