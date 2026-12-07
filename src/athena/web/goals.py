"""Goals and daily quests (design 07b) for one project.

Pages, in two contexts like the routines (web/routines.py):
- /goals                              the console page (base.html): the project named in ?project=, else the top bar's
                                      project, else the person's first, with an inline project picker when the top bar
                                      says "All projects". Goals measured from records (project or one person), today's
                                      quests, points, the streak, and the leaderboard switch (off by default, per
                                      project team). Forms save and come back here with a callout.
- /routines/{slug}/goals?flow=setup   the same template as the last step of the "Athena's routines" flow (wizard);
                                      without the flow it redirects to /goals?project={slug}.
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

from .. import goals, permissions
from ..db import TeamMember
from ..identity import Principal, sees_all
from .routines import (
    can_manage,
    choose_project,
    console,
    flow,
    form_flow,
    in_flow,
    page_url,
    projects_for_page,
    resolve_product,
    switcher_on,
    with_query,
)
from .ui import route_exists

if TYPE_CHECKING:
    from ..db import Product
    from ..runtime import Athena


def install(app: FastAPI, athena: Athena, *, reviewer: Callable[..., Principal], page: Callable[..., HTMLResponse],
            check_csrf: Callable[[Principal, str], None]) -> None:

    def manager(p: Principal) -> None:
        if not can_manage(p):
            raise HTTPException(403, f"only {permissions.holders_words('goals')} can change a product's goals")

    def url(product: Product, flow_on: bool = False, **params: str) -> str:
        return with_query(page_url(product, "goals", flow_on), **{k: v for k, v in params.items() if v})

    def back(target: str, *, error: str | None = None, done: str | None = None) -> RedirectResponse:
        return RedirectResponse(with_query(target, error=error) if error else with_query(target, done=done), status_code=303)

    async def form_of(request: Request, p: Principal) -> Any:
        form = await request.form()
        check_csrf(p, str(form.get("token", "")))
        return form

    def where_quests_go(person: Principal, request: Request, mine: bool) -> tuple[str, str | None]:
        """Where else this person sees today's quests: their Slack DM (Hello Athena) or their morning page."""
        whose = "your" if mine else f"{person.display_name}'s"
        with athena.db.session() as s:
            member = s.scalars(select(TeamMember).where(TeamMember.principal_id == person.id,
                                                        TeamMember.opted_in_at.is_not(None))).first()
        if member is not None and athena.config.feature("hello_athena"):
            return f"Also posted at {member.briefing_time} in {whose} {member.surface.capitalize()} DM", None
        if route_exists(request.app, "/morning"):
            return f"Also on {whose} morning page", "/morning" if mine else None
        return "From today's records", None

    def goals_view(request: Request, p: Principal, product: Product, who: str, period: str) -> dict[str, Any]:
        lead, look = can_manage(p), sees_all(p)  # Viewers look at everyone's numbers but change nothing
        period = period if period in goals.PERIODS else "week"
        people = goals.project_people(athena, product.id)
        options = [x for x in people if look or x.id == p.id]
        default = "team" if look or p.id not in {x.id for x in people} else p.id
        who = who if who == "team" or who in {x.id for x in options} else default
        person = next((x for x in options if x.id == who), None)
        tz = goals.person_timezone(athena, p.id)
        start, end, period_label, _ = goals.window(period, tz)
        rows = goals.goal_rows(athena, product.id, period=period, tz=tz, person=person.id if person else None)
        have = {r["metric"] for r in rows}
        addable = [m for m in goals.available_metrics(athena.config) if m.key not in have]
        quester = person or p
        mine = quester.id == p.id
        quests = goals.quests_for(athena, quester.id)
        qtz = goals.person_timezone(athena, quester.id)
        today_start, today_end, _, _ = goals.window("week", qtz)
        day0 = goals._utc(goals.local_now(qtz).date(), qtz)
        earned = goals.points_for(athena, quester.id, day0, goals.now())["total"]
        week_points = goals.points_for(athena, quester.id, today_start, today_end)
        board_on = goals.leaderboard_on(athena, product.id)
        on_project = p.id in {x.id for x in people}
        board = goals.leaderboard(athena, product.id, tz=tz) if board_on and (look or on_project) else []
        where, where_href = where_quests_go(quester, request, mine)
        return dict(lead=lead, period=period, periods=goals.PERIODS, period_label=period_label,
                    who=who, person=person, people=options, team_count=len(people), rows=rows, addable=addable,
                    metrics=goals.METRICS, suggested=[m for m in goals.available_metrics(athena.config)],
                    default_targets={m.key: (athena.config.policy.first_response_minutes if m.key == "first_response" else m.default)
                                     for m in goals.METRICS.values()},
                    points=goals.POINTS, no_points=goals.NO_POINTS, quests=quests, quester=quester, mine=mine,
                    quests_where=where, quests_where_href=where_href, earned=earned, week_points=week_points,
                    offer=sum(q["points"] for q in quests if not q["done"]), left=sum(1 for q in quests if not q["done"]),
                    streak=goals.streak(athena, quester.id), badges=goals.badges(athena, quester.id),
                    board_on=board_on, board=board, on_project=on_project, csat_on=athena.config.feature("csat_survey"),
                    goals_base=f"/routines/{quote(product.slug)}/goals")

    @app.get("/goals", response_class=HTMLResponse, include_in_schema=False)
    async def goals_index(request: Request, project: str = "", who: str = "", period: str = "week",
                          p: Principal = Depends(reviewer)) -> Response:
        product, mine = choose_project(athena, request, p, project)
        if product is None:
            return page(request, "routines_empty.html", p, **console(None, "base.html"), empty_of="goals")
        if in_flow(request) and can_manage(p):
            return RedirectResponse(url(product, True), status_code=303)
        return page(request, "goals.html", p, choices=mine, picker=len(mine) > 1 and not switcher_on(request, mine),
                    **goals_view(request, p, product, who, period), **console(product, "base.html"))

    @app.get("/routines/{slug}/goals", response_class=HTMLResponse, include_in_schema=False)
    async def goals_page(slug: str, request: Request, who: str = "", period: str = "week",
                         p: Principal = Depends(reviewer)) -> Response:
        product = resolve_product(athena, slug, p)
        if not (in_flow(request) and can_manage(p)):  # outside the setup flow, Goals is a console page
            return RedirectResponse(url(product, who=who, period=period if period != "week" else ""), status_code=303)
        return page(request, "goals.html", p, choices=projects_for_page(athena, p), picker=False,
                    **goals_view(request, p, product, who, period), **flow(athena, product, "goals"))

    @app.post("/routines/{slug}/goals/add", include_in_schema=False)
    async def goals_add(slug: str, request: Request, p: Principal = Depends(reviewer)) -> Response:
        manager(p)
        product = resolve_product(athena, slug, p)
        form = await form_of(request, p)
        here = url(product, form_flow(form), who=str(form.get("who", "")), period=str(form.get("period", "")))
        try:
            goal = goals.add_goal(athena, product.id, str(form.get("metric", "")), form.get("target"), by=p.id)
        except goals.GoalError as e:
            return back(here + "#goals", error=str(e))
        return back(here + "#goals", done=f"Added the goal: {goals.METRICS[goal.metric].name}")

    @app.post("/routines/{slug}/goals/setup", include_in_schema=False)
    async def goals_setup(slug: str, request: Request, p: Principal = Depends(reviewer)) -> Response:
        """The first save: add each suggested goal that's switched on, with its target. In the flow, then go on duty."""
        manager(p)
        product = resolve_product(athena, slug, p)
        form = await form_of(request, p)
        flow_on = form_flow(form)
        picked = form.getlist("metric")
        try:
            for metric in picked:
                goals.add_goal(athena, product.id, str(metric), form.get(f"target_{metric}"), by=p.id)
        except goals.GoalError as e:
            return back(url(product, flow_on), error=str(e))
        if flow_on:
            return RedirectResponse("/", status_code=303)
        n = len(picked)
        return back(url(product) + "#goals", done=f"Saved {n} goal{'s' if n != 1 else ''}. Athena measures them from today's records.")

    @app.post("/routines/{slug}/goals/leaderboard", include_in_schema=False)
    async def goals_leaderboard(slug: str, request: Request, p: Principal = Depends(reviewer)) -> Response:
        manager(p)
        product = resolve_product(athena, slug, p)
        form = await form_of(request, p)
        on = form.get("on") == "on"
        goals.set_leaderboard(athena, product.id, on, by=p.id)
        here = url(product, form_flow(form), who=str(form.get("who", "")), period=str(form.get("period", "")))
        return back(here + "#leaderboard", done=f"The team leaderboard is {'on' if on else 'off'} for {product.name or product.slug}")

    @app.post("/routines/{slug}/goals/{goal_id}", include_in_schema=False)
    async def goals_update(slug: str, goal_id: str, request: Request, p: Principal = Depends(reviewer)) -> Response:
        manager(p)
        product = resolve_product(athena, slug, p)
        form = await form_of(request, p)
        if goal_id not in {g.id for g in goals.goals(athena, product.id)}:
            raise HTTPException(404, "no such goal")
        here = url(product, form_flow(form), who=str(form.get("who", "")), period=str(form.get("period", ""))) + "#goals"
        try:
            if form.get("remove"):
                goals.remove_goal(athena, goal_id, by=p.id)
                return back(here, done="Goal removed")
            enabled = (form.get("enabled") == "on") if form.get("enabled_form") else None
            goals.update_goal(athena, goal_id, by=p.id, target=form.get("target"), enabled=enabled)
        except goals.GoalError as e:
            return back(here, error=str(e))
        return back(here, done="Saved")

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
        if person and person != p.id and not sees_all(p):
            raise HTTPException(403, "you can see the product's numbers and your own")
        tz = goals.person_timezone(athena, p.id)
        start, end, label, _ = goals.window(period, tz)
        return {"product": product.slug, "period": period, "label": label, "person": person,
                "goals": goals.goal_rows(athena, product.id, period=period, tz=tz, person=person),
                "leaderboard": goals.leaderboard_on(athena, product.id)}
