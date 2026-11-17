"""A support agent's own setup and their morning (designs A3–A7: AgentCrisp, AgentClaude, AgentHours, AgentSlack,
AgentMorning). Installed by web/app.py.

Pages (signed in; /welcome needs `features: {accounts: true}`, because the choices live on the account):
  GET  /welcome                     the next step not done or skipped yet (all handled: /morning)
  GET  /welcome/crisp               A3: which Crisp inboxes are yours, which Crisp operator you are
  GET  /welcome/claude              A4: add Athena's remote MCP to your own Claude, Claude Code, Codex or Cursor
  GET  /welcome/hours               A5: days, hours, weekends, time zone, briefing time
  GET  /welcome/slack               A6: link your Slack account, say hello, notifications
  POST /welcome/{step}, /welcome/skip/{step}, /welcome/slack/{link,unlink,hello}
  GET  /morning                     A7: today's plan (morning.py), auto-send choice, scheduled sends
  POST /morning/auto-send           save profile.auto_send (capped by the projects and the admin)
  POST /morning/auto-sends/{draft_id}/cancel   stop one scheduled send (C6, the same engine call as the API)
JSON (contracts C1 and C2):
  GET  /api/me/morning?project=<id>   morning.morning(), plus my_setup: the steps above with their state (not for Admins)
  GET  /api/me/projects               morning.my_projects()
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from .. import agent_setup as setup
from .. import morning as mornings
from ..accounts import ROLE_LABELS, AccountError
from ..db import now
from ..profile import AUTO_SEND, DAYS, WEEKDAYS, Profile, ProfileError, mark_onboarding, update_profile
from . import ui

if TYPE_CHECKING:
    from ..identity import Principal
    from ..runtime import Athena

_MEMBER_ID = re.compile(r"^[UW][A-Z0-9]{4,20}$")

# How to add Athena's remote MCP server (/mcp, OAuth against Athena accounts) to each client. {url} is filled in.
CLIENTS: list[dict[str, Any]] = [
    {"id": "web", "name": "claude.ai", "where": "In your browser", "brand": "claude", "steps": [
        ("In claude.ai, open Settings → Connectors and add a custom connector with this URL.", "{url}"),
        ("Press Connect. Athena's own sign-in page opens: use your Athena email and the password you just chose.", ""),
        ("Press Allow, then ask Claude “What's on my queue today?”", "")]},
    {"id": "desktop", "name": "Claude Desktop", "where": "Mac or Windows app", "brand": "claude", "steps": [
        ("In Claude Desktop, open Settings → Connectors → Add custom connector and paste this URL.", "{url}"),
        ("Sign in with your Athena account in the window that opens.", ""),
        ("Press Allow, then ask Claude “What's on my queue today?”", "")]},
    {"id": "code", "name": "Claude Code", "where": "In your terminal", "brand": "claude-code", "steps": [
        ("Add Athena as a remote MCP server from your terminal.", "claude mcp add --transport http athena {url}"),
        ("In Claude Code, run /mcp, choose athena, then Authenticate.", ""),
        ("Sign in with your Athena account and press Allow. Then ask “What's on my queue today?”", "")]},
    {"id": "codex", "name": "Codex", "where": "CLI or IDE extension", "brand": "codex", "steps": [
        ("Add Athena to ~/.codex/config.toml.", '[mcp_servers.athena]\nurl = "{url}"'),
        ("Sign in from your terminal. Athena's sign-in page opens in your browser.", "codex mcp login athena"),
        ("Press Allow, then ask Codex “What's on my queue today?”", "")]},
    {"id": "cursor", "name": "Cursor", "where": "Editor", "brand": "cursor", "steps": [
        ("Add Athena to ~/.cursor/mcp.json (or .cursor/mcp.json in a project).", '{{"mcpServers": {{"athena": {{"url": "{url}"}}}}}}'),
        ("In Cursor Settings → MCP, find athena and press Connect. Athena's sign-in page opens.", ""),
        ("Press Allow, then ask in Cursor's chat “What's on my queue today?”", "")]},
]

TOOL_WORDS = {
    "my_queue": ("Your queue", "What to work on next: your cases, SLA risks, drafts to review and today's quests."),
    "get_case": ("Cases and knowledge, your projects only", "Another team's case comes back as unknown."),
    "draft_reply": ("Drafts that still need approval", "Claude can draft replies and notes in your name. Every reply waits "
                    "for a reviewer's Approve in Athena."),
    "approve_draft": ("Approve as you, up to your level", "Every call passes the L0–L5 gate under your name. You approve up "
                      "to your own level, never higher."),
}


def install(app: FastAPI, athena: Athena, *, page: Callable[..., HTMLResponse], require: Callable[..., Principal],
            check_csrf: Callable[[Any, str], None]) -> None:
    accounts = athena.accounts
    org = athena.config.organization_id

    # ----- JSON: C1 and C2 ------------------------------------------------------------------------------------------

    def my_setup(p: Principal) -> dict[str, Any] | None:
        """A person's own setup steps after the password (/welcome), for the chat app's "Finish your setup" card: None
        for Admins (they have the install's setup), without accounts, or for someone not in the accounts list."""
        user = accounts.get(p.id) if accounts is not None and p.role != "admin" else None
        if user is None:
            return None
        profile = Profile.from_dict(user.profile)
        order = setup.steps_for(athena)
        steps = [{"key": s["key"], "title": s["title"], "sub": s["sub"], "state": setup.step_state(profile, s["key"]),
                  "href": f"/welcome/{s['key']}"} for s in ui.AGENT_SETUP_STEPS if s["key"] in order]
        from .. import ai_connections, freescout_people

        for step in steps:  # Connect your AI is done when one of their own AI is connected (wherever they did it),
            if step["key"] == "claude" and ai_connections.allowed(athena.db):  # and open until then unless skipped
                own = ai_connections.connected(athena.db, p.id)
                step["state"] = "done" if own else ("skipped" if step["state"] == "skipped" else "")
            if step["key"] == "freescout":  # the same for their own FreeScout (round 5)
                own = freescout_people.get(athena, p.id) is not None
                step["state"] = "done" if own else ("skipped" if step["state"] == "skipped" else "")
        left = [s["key"] for s in steps if not s["state"]]
        nxt = setup.next_step(profile, steps=order)
        return {"steps": steps, "left": len(left), "next": nxt if nxt in left else (left[0] if left else None)}

    @app.get("/api/me/morning", tags=["me"])
    async def api_morning(project: str = "", p: Principal = Depends(require)) -> dict[str, Any]:
        """Your day (C1): greeting, shift, projects, what needs you (most urgent first, with time estimates), what Athena
        already did since your last shift, meetings, your auto-send choice, today's quests, the home's glance (counts
        for the chat app's tiles) and, for everyone but Admins, your own setup steps (my_setup, null when none); your own
        FreeScout (my_freescout: state in words, null when the team hasn't set it up or your role doesn't use it)."""
        return {**mornings.morning(athena, p, project_id=project or None), "my_setup": my_setup(p), "my_freescout": my_freescout(p)}

    def my_freescout(p: Principal) -> dict[str, Any] | None:
        """Round 5: their own FreeScout, for the chat home (words, never the sign-in). None when it isn't for them."""
        from .. import freescout_people

        if not freescout_people.available(athena) or p.role not in freescout_people.ROLES:
            return None
        card = freescout_people.status_for(athena, p.id)
        return {key: card[key] for key in ("state", "words", "checked", "page", "chat_link")} | {
            "access_words": card.get("access_words") or ""}

    @app.get("/api/me/projects", tags=["me"])
    async def api_projects(p: Principal = Depends(require)) -> list[dict[str, Any]]:
        """Your projects (C2): the ones you were assigned (Admins: all), each with how many things need you there."""
        return mornings.my_projects(athena, p)

    # ----- the morning ------------------------------------------------------------------------------------------------

    @app.get("/morning", response_class=HTMLResponse, include_in_schema=False)
    async def morning_page(request: Request, project: str = "", p: Principal = Depends(require)) -> HTMLResponse:
        chosen = project or ui.current_project_id(request) or None
        data = mornings.morning(athena, p, project_id=chosen)
        user, profile = mornings.profile_of(athena, p)
        member = setup.slack_member(athena.db, p.id) if accounts is not None else None
        today = data["date"]
        briefing = None
        if member is not None and member.opted_in_at:
            briefing = {"at": member.briefing_time, "sent": athena.db.kv_get("team_briefing", member.id) == today}
        left = [s for s in setup.unfinished(profile, setup.steps_for(athena)) if s != "password"] \
            if user is not None and p.role != "admin" else []
        streak = None
        if data.get("quests"):  # quests are on: show the streak beside them (days they don't work don't break it)
            from .. import goals

            try:
                streak = goals.streak(athena, p.id)
            except Exception:  # noqa: BLE001 - a missing goals table or profile never breaks the morning
                streak = None
        return page(request, "morning.html", p, m=data, profile=profile, pending_sends=athena.supervisor.autosend.pending_sends(p.id),
                    setup_left=left, briefing=briefing, streak=streak, date_label=data["date_label"], since_label=data["since_label"],
                    calendar_route=ui.route_exists(app, "/account/calendar"), can_save=user is not None,
                    est_label=mornings.fmt_minutes(data["est_minutes"]), done=request.query_params.get("done", ""))

    @app.post("/morning/auto-send", include_in_schema=False)
    async def morning_auto_send(request: Request, p: Principal = Depends(require)) -> Response:
        form = await request.form()
        check_csrf(p, str(form.get("token", "")))
        mode = str(form.get("auto_send", ""))
        if mode not in AUTO_SEND:
            raise HTTPException(422, "auto-send is off, routine or all")
        user, profile = mornings.profile_of(athena, p)
        if user is None:
            return _back("/morning", "Your choices are saved on your account; sign in with your email to change this.")
        state = mornings.auto_send_state(athena, profile, mornings.projects_of(athena, p))
        if mode != "off" and not state["permitted"]:
            return _back("/morning", "Your admin hasn't allowed Athena to send replies for you. Every reply waits for you.")
        if AUTO_SEND.index(mode) > AUTO_SEND.index(state["ceiling"]):
            most = {"off": "no automatic sending", "routine": "routine replies only"}.get(state["ceiling"], state["ceiling"])
            return _back("/morning", f"Your projects allow {most}, so that's the most you can choose.")
        update_profile(athena.db, p.id, by=p.id, org_id=org, auto_send=mode)
        return RedirectResponse("/morning?done=auto-send#send-h", status_code=303)

    @app.post("/morning/auto-sends/{draft_id}/cancel", include_in_schema=False)
    async def morning_cancel_send(draft_id: str, request: Request, p: Principal = Depends(require)) -> Response:
        from ..autosend import AutoSendError

        form = await request.form()
        check_csrf(p, str(form.get("token", "")))
        try:
            athena.supervisor.autosend.cancel(draft_id, p.id, note="cancelled from Your morning")
        except AutoSendError as e:
            return _back("/morning", str(e))
        return RedirectResponse("/morning?done=cancelled#send-h", status_code=303)

    if accounts is None:  # the setup steps save on the account (profile); without accounts there is none
        return

    # ----- the onboarding steps -----------------------------------------------------------------------------------

    def person(p: Principal) -> tuple[Any, Profile]:
        """The account and profile, marking the password step done once the person has their own password."""
        user = accounts.get(p.id)
        if user is None:
            raise HTTPException(404, "your account isn't in the accounts list; sign in with your email and password")
        profile = Profile.from_dict(user.profile)
        if not profile.onboarding_done("password") and user.password_hash and not user.must_change_password:
            profile = mark_onboarding(athena.db, p.id, "password", by=p.id, org_id=org)
        return user, profile

    def wizard(request: Request, p: Principal, step: str, template: str, **ctx: Any) -> HTMLResponse:
        user, profile = person(p)
        ctx.setdefault("profile", profile)
        order = setup.steps_for(athena)
        i = order.index(step)
        steps = setup.wizard_steps(profile, [s for s in ui.AGENT_SETUP_STEPS if s["key"] in ("password", *order)])
        from .. import ai_connections, freescout_people

        if ai_connections.connected(athena.db, p.id):  # Connect your AI is done once one of their own AI is connected
            steps = [{**s, "done": True} if s["key"] == "claude" else s for s in steps]
        if freescout_people.get(athena, p.id) is not None:  # and Connect your FreeScout once theirs is (round 5)
            steps = [{**s, "done": True} if s["key"] == "freescout" else s for s in steps]
        return page(request, template, p, user=user, who=setup.setup_by(athena, user),
                    wizard_steps=steps, wizard_current=step,
                    role_label=ROLE_LABELS.get(p.role, p.role), back_url="/account" if i == 0 else f"/welcome/{order[i - 1]}",
                    skip_action=f"/welcome/skip/{step}", done=request.query_params.get("done", ""), **ctx)

    def advance(p: Principal, step: str, *, skipped: bool = False) -> RedirectResponse:
        profile = mark_onboarding(athena.db, p.id, step, by=p.id, skipped=skipped, org_id=org)
        order = setup.steps_for(athena)
        nxt = setup.next_step(profile, after=step, steps=order)
        return RedirectResponse(f"/welcome/{nxt}" if nxt and step != order[-1] else "/morning?done=welcome", status_code=303)

    @app.get("/welcome", include_in_schema=False)
    async def welcome(p: Principal = Depends(require)) -> RedirectResponse:
        _, profile = person(p)
        nxt = setup.next_step(profile, steps=setup.steps_for(athena))
        return RedirectResponse(f"/welcome/{nxt}" if nxt else "/morning", status_code=303)

    @app.post("/welcome/skip/{step}", include_in_schema=False)
    async def skip(step: str, request: Request, p: Principal = Depends(require)) -> RedirectResponse:
        form = await request.form()
        check_csrf(p, str(form.get("token", "")))
        if step not in setup.steps_for(athena):
            raise HTTPException(404)
        person(p)
        return advance(p, step, skipped=True)

    # --- A3 Crisp ---

    @app.get("/welcome/crisp", response_class=HTMLResponse, include_in_schema=False)
    async def crisp_page(request: Request, p: Principal = Depends(require)) -> HTMLResponse:
        return crisp_view(request, p)

    def crisp_view(request: Request, p: Principal, *, error: str = "", email: str | None = None, operator_id: str | None = None,
                   checks: dict[str, str] | None = None) -> HTMLResponse:
        user = accounts.get(p.id)
        inboxes = setup.crisp_inboxes(athena, p)
        linked = [x["link"] for x in inboxes if x["link"] is not None and x["link"].email]
        first = linked[0] if linked else None
        mode = mornings.auto_send_state(athena, Profile.from_dict(user.profile if user else None), mornings.projects_of(athena, p))
        return wizard(request, p, "crisp", "welcome_crisp.html", inboxes=inboxes, error=error, checks=checks or {},
                      email=email if email is not None else (first.email if first else (user.email if user else "")),
                      operator_id=operator_id if operator_id is not None else (first.external_id if first else ""),
                      matched=next((x["link"] for x in inboxes if x["link"] is not None and x["link"].verified_at and x["mine"]), None),
                      others=setup.other_inboxes(athena, p.id), crisp_tools=athena.config.feature("crisp_history"),
                      auto_send=mode, any_crisp=bool(setup.crisp_connectors(athena)),
                      continue_label="Save and continue" if inboxes else "Continue")

    @app.post("/welcome/crisp", include_in_schema=False)
    async def crisp_save(request: Request, p: Principal = Depends(require)) -> Response:
        form = await request.form()
        check_csrf(p, str(form.get("token", "")))
        person(p)
        inboxes = setup.crisp_inboxes(athena, p)
        email = str(form.get("operator_email", "")).strip().lower()
        operator_id = str(form.get("operator_id", "")).strip()
        chosen = {str(x) for x in form.getlist("inboxes")}
        checking = form.get("action") == "check"
        if chosen and not email and not operator_id:
            return crisp_view(request, p, error="Enter the email you use in Crisp, so Athena knows which operator you are.",
                              email=email, operator_id=operator_id)
        checks: dict[str, str] = {}
        definite = False
        for ib in inboxes:
            mine = ib["name"] in chosen
            fields: dict[str, Any] = {"mine": mine, "email": email, "external_id": operator_id, "verified_at": None}
            connector = athena.connectors.get(ib["name"])
            if mine and connector is not None:
                try:
                    fields.update(await setup.find_crisp_operator(connector, email=email, operator_id=operator_id),
                                  verified_at=now())
                    checks[ib["name"]] = "ok"
                except setup.NoMatch as e:
                    checks[ib["name"]] = str(e)
                    definite = True
                except setup.SetupError as e:
                    checks[ib["name"]] = str(e)
            setup.save_link(athena.db, p.id, ib["name"], kind="crisp", by=p.id, org_id=org, **fields)
        if checking or definite:
            problems = [v for v in checks.values() if v != "ok"]
            return crisp_view(request, p, error=problems[0] if definite and problems else "", checks=checks)
        return advance(p, "crisp")

    # --- A4 Your Claude ---

    @app.get("/welcome/claude", response_class=HTMLResponse, include_in_schema=False)
    async def claude_page(request: Request, p: Principal = Depends(require)) -> HTMLResponse:
        provider = getattr(athena, "remote_mcp", None)
        url = athena.config.web.public_url.rstrip("/") + "/mcp"
        clients = [{**c, "steps": [{"n": i + 1, "text": t, "code": code.format(url=url) if code else ""}
                                   for i, (t, code) in enumerate(c["steps"])]} for c in CLIENTS]
        tools: list[str] = []
        if provider is not None:
            from ..remote_mcp import tools_for

            tools = tools_for(p)
        from .personal_ai import view as ai_view  # round 4: the person's own Claude Code or Codex, first

        return wizard(request, p, "claude", "welcome_claude.html", mcp_on=provider is not None, mcp_url=url, clients=clients,
                      connections=provider.connections(p.id) if provider is not None else [], tools=tools,
                      tool_words=TOOL_WORDS, projects=[x.name or x.slug for x in mornings.projects_of(athena, p)],
                      background_on=getattr(athena, "background", None) is not None, continue_label="Continue",
                      ai=ai_view(athena, p), back="/welcome/claude")

    @app.post("/welcome/claude", include_in_schema=False)
    async def claude_save(request: Request, p: Principal = Depends(require)) -> Response:
        form = await request.form()
        check_csrf(p, str(form.get("token", "")))
        person(p)
        return advance(p, "claude")

    # --- Round 5: Connect your FreeScout (only once an Admin set up the team's freescout-mcp) ---

    @app.get("/welcome/freescout", response_class=HTMLResponse, include_in_schema=False)
    async def freescout_page(request: Request, p: Principal = Depends(require)) -> HTMLResponse:
        from .. import freescout_people
        from .freescout_people import card as fs_card

        if not freescout_people.available(athena):
            return RedirectResponse("/welcome", status_code=303)  # type: ignore[return-value]
        return wizard(request, p, "freescout", "welcome_freescout.html", fs=fs_card(athena, p), back="/welcome/freescout",
                      projects=[x.name or x.slug for x in mornings.projects_of(athena, p)],
                      continue_label="Continue", error=request.query_params.get("error", ""))

    @app.post("/welcome/freescout", include_in_schema=False)
    async def freescout_save(request: Request, p: Principal = Depends(require)) -> Response:
        form = await request.form()
        check_csrf(p, str(form.get("token", "")))
        person(p)
        return advance(p, "freescout")

    # --- A5 Working hours ---

    def hours_view(request: Request, p: Principal, *, profile: Profile | None = None, error: str = "") -> HTMLResponse:
        _, saved = person(p)
        return wizard(request, p, "hours", "welcome_hours.html", error=error, continue_label="Save and continue",
                      **hours_fields(athena, saved, profile))

    @app.get("/welcome/hours", response_class=HTMLResponse, include_in_schema=False)
    async def hours_page(request: Request, p: Principal = Depends(require)) -> HTMLResponse:
        return hours_view(request, p)

    @app.post("/welcome/hours", include_in_schema=False)
    async def hours_save(request: Request, p: Principal = Depends(require)) -> Response:
        form = await request.form()
        check_csrf(p, str(form.get("token", "")))
        _, saved = person(p)
        changes = hours_changes(form)
        if not changes["days"] and not (changes["weekends"] and changes.get("weekend_days")):
            return hours_view(request, p, profile=_preview(saved, changes), error="Pick the days you work.")
        try:
            profile = update_profile(athena.db, p.id, by=p.id, org_id=org, **changes)
        except ProfileError as e:
            return hours_view(request, p, profile=_preview(saved, changes), error=_sentence(str(e)))
        setup.sync_team_member(athena.db, p.id, profile)
        return advance(p, "hours")

    # --- A6 Slack ---

    def slack_view(request: Request, p: Principal, *, error: str = "") -> HTMLResponse:
        user, profile = person(p)
        bots = setup.slack_bots(athena)
        bot = bots[0] if bots else None
        link = setup.links(athena.db, p.id, "slack").get(bot.name) if bot is not None else None
        member = setup.slack_member(athena.db, p.id)
        said = member is not None and member.opted_in_at is not None and member.surface == "slack"
        level = (profile.notify or {}).get("level") or (member.notify_level if member is not None else "important")
        gated = [name for name, flag in athena.connectors.gated.items() if flag == "slack_bot"]
        return wizard(request, p, "slack", "welcome_slack.html", bot=bot, link=link, member=member if said else None,
                      linked_id=user.slack_user_id, level=level if level in setup.NOTIFY_LEVELS else "important",
                      levels=setup.NOTIFY_LABELS, hello_on=athena.config.feature("hello_athena"), gated=gated, error=error,
                      week=setup.week_summary(profile), first_name=(p.name or p.id).split()[0],
                      continue_label="Finish setup")

    @app.get("/welcome/slack", response_class=HTMLResponse, include_in_schema=False)
    async def slack_page(request: Request, p: Principal = Depends(require)) -> HTMLResponse:
        return slack_view(request, p)

    @app.post("/welcome/slack/link", include_in_schema=False)
    async def slack_link(request: Request, p: Principal = Depends(require)) -> Response:
        form = await request.form()
        check_csrf(p, str(form.get("token", "")))
        user, _ = person(p)
        bots = setup.slack_bots(athena)
        if not bots:
            return slack_view(request, p, error="Slack isn't connected yet. Ask your admin to install the team's Athena app.")
        bot = bots[0]
        member_id = str(form.get("member_id", "")).strip().upper()
        try:
            if member_id:
                if not _MEMBER_ID.match(member_id):
                    raise setup.SetupError("A Slack member ID looks like U012AB3CD. In Slack: your profile → ⋯ → Copy member ID.")
                found = await _verify_member(bot, member_id, user.email or "")
            else:
                found = await setup.find_slack_member(bot, user.email or "")
            accounts.update(p.id, by=p.id, slack_user_id=found["external_id"])
        except (setup.SetupError, AccountError) as e:
            return slack_view(request, p, error=_sentence(str(e)))
        setup.save_link(athena.db, p.id, bot.name, kind="slack", by=p.id, org_id=org, external_id=found["external_id"],
                        email=found["email"], name=found["name"], detail=found.get("detail") or {}, verified_at=now())
        return RedirectResponse("/welcome/slack?done=linked#link-h", status_code=303)

    @app.post("/welcome/slack/unlink", include_in_schema=False)
    async def slack_unlink(request: Request, p: Principal = Depends(require)) -> Response:
        form = await request.form()
        check_csrf(p, str(form.get("token", "")))
        person(p)
        accounts.update(p.id, by=p.id, slack_user_id=None)
        for name in setup.links(athena.db, p.id, "slack"):
            setup.remove_link(athena.db, p.id, name, by=p.id, org_id=org)
        setup.stop_dms(athena.db, p.id, by=p.id, org_id=org)
        return RedirectResponse("/welcome/slack?done=unlinked#link-h", status_code=303)

    @app.post("/welcome/slack/hello", include_in_schema=False)
    async def slack_hello(request: Request, p: Principal = Depends(require)) -> Response:
        form = await request.form()
        check_csrf(p, str(form.get("token", "")))
        _, profile = person(p)
        bots = setup.slack_bots(athena)
        if not bots or not athena.config.feature("hello_athena"):
            return slack_view(request, p, error="Briefings in Slack are off on this server, so there's no one to say hello to yet.")
        level = str(form.get("notify_level") or (profile.notify or {}).get("level") or "important")
        if level in setup.NOTIFY_LEVELS:
            update_profile(athena.db, p.id, by=p.id, org_id=org, notify={**(profile.notify or {}), "level": level})
        fresh = athena.identity.get(p.id) or p
        try:
            await setup.say_hello(athena, fresh, bots[0], level=level)
        except setup.SetupError as e:
            return slack_view(request, p, error=_sentence(str(e)))
        return RedirectResponse("/welcome/slack?done=hello#hello-h", status_code=303)

    @app.post("/welcome/slack", include_in_schema=False)
    async def slack_save(request: Request, p: Principal = Depends(require)) -> Response:
        form = await request.form()
        check_csrf(p, str(form.get("token", "")))
        _, profile = person(p)
        level = str(form.get("notify_level", ""))
        if level in setup.NOTIFY_LEVELS:
            update_profile(athena.db, p.id, by=p.id, org_id=org, notify={**(profile.notify or {}), "level": level})
            setup.sync_team_member(athena.db, p.id)
        return advance(p, "slack")


# ----- helpers ------------------------------------------------------------------------------------------------------


def _back(path: str, error: str) -> RedirectResponse:
    return RedirectResponse(f"{path}?error={quote(error)}", status_code=303)


def _sentence(text: str) -> str:
    text = text.strip()
    return (text[:1].upper() + text[1:]) if text else text


def hours_changes(form: Any) -> dict[str, Any]:
    """The hours form's fields (named as in profile.Profile) as update_profile changes."""
    def val(key: str) -> str:
        return str(form.get(key, "") or "").strip()

    changes: dict[str, Any] = {
        "days": [d for d in form.getlist("days") if d in WEEKDAYS],
        "hours": {"start": val("hours.start"), "end": val("hours.end")},
        "timezone": val("timezone") or "UTC",
        "weekends": form.get("weekends") == "on",
    }
    if changes["weekends"]:
        changes["weekend_days"] = [d for d in form.getlist("weekend_days") if d in DAYS[5:]]
        changes["weekend_hours"] = {"start": val("weekend_hours.start"), "end": val("weekend_hours.end")}
    try:
        lead = int(val("briefing_lead") or 15)
    except ValueError:
        lead = 15
    if lead in (0, 15, 30) and re.fullmatch(r"\d{2}:\d{2}", changes["hours"]["start"]):
        try:
            changes["briefing_at"] = setup.briefing_at(changes["hours"]["start"], lead)
        except ProfileError:
            pass
    return changes


def hours_fields(athena: Athena, saved: Profile, shown: Profile | None = None) -> dict[str, Any]:
    """The context templates/_hours_fields.html needs: the same working-hours screen on /welcome/hours and
    /account/hours. `shown` is what the person typed when a save was refused."""
    from zoneinfo import available_timezones

    shown = shown or saved
    zones = sorted(z for z in available_timezones() if "/" in z and not z.startswith(("Etc/", "SystemV/", "posix/", "right/")))
    return {"profile": shown, "zones": ["UTC", *zones], "week": _safe_week(shown), "lead": _safe_lead(shown),
            "weekdays": [(d, setup.DAY_LABELS[d], setup.DAY_NAMES[d]) for d in WEEKDAYS],
            "weekend_days": [(d, setup.DAY_LABELS[d], setup.DAY_NAMES[d]) for d in DAYS[5:]],
            "tz_detect": not saved.onboarding_done("hours") and saved.timezone == "UTC",
            "hello_on": athena.config.feature("hello_athena")}


def _preview(saved: Profile, changes: dict[str, Any]) -> Profile:
    """What the person typed, shown back after a refusal (not saved)."""
    return Profile.from_dict({**saved.to_dict(), **changes})


def _safe_week(profile: Profile) -> dict[str, Any] | None:
    try:
        return setup.week_summary(profile)
    except ProfileError:
        return None


def _safe_lead(profile: Profile) -> int:
    try:
        return setup.briefing_lead(profile)
    except ProfileError:
        return 15


async def _verify_member(bot: Any, member_id: str, email: str) -> dict[str, Any]:
    """A typed member ID counts only when Slack says it belongs to the same email as the Athena account; otherwise anyone
    could have Athena take someone else's Slack clicks as theirs."""
    try:
        found = (await bot.lookup_email(member_id) or "").strip().lower()
    except Exception:
        raise setup.SetupError("Athena couldn't ask Slack about that member ID. Ask your admin to add it in Settings → People.") from None
    if not found:
        raise setup.SetupError("Slack doesn't share that member's email with the team's app, so Athena can't confirm it's you. "
                               "Ask your admin to add your member ID in Settings → People.")
    if found != (email or "").strip().lower():
        raise setup.SetupError("That Slack member uses a different email from your Athena account. Ask your admin to link it.")
    return {"external_id": member_id, "email": found, "name": "", "detail": {}}
