"""A person's own setup after their first sign-in (/welcome, web/agent.py): Crisp, their own FreeScout (round 5, when
the team set it up), their own AI, hours, Slack.

The steps (ui.AGENT_SETUP_STEPS, keys from profile.ONBOARDING_STEPS) each save through profile.mark_onboarding and can
be skipped and revisited. What each one changes:

- Crisp (decision 9: no per-operator OAuth). An Admin connects each Crisp website once, as a connector. The person
  confirms which of the Crisp inboxes they were given are theirs and which Crisp operator they are (an email, or the
  operator id). Athena checks the operator against the website's operator list through Crisp's REST API when it can.
  Both are kept per connector in `operator_links` (migrations/0530) and audited; nothing else about access changes:
  which inboxes a person works is still the Admin's assignment (access.set_user_inboxes).
- Your Claude: nothing is stored here; the remote MCP OAuth grant (remote_mcp.py) is the connection.
- Working hours: profile.Profile (days, hours, weekends, weekend days and hours, time zone, briefing time), copied onto
  the person's "Hello Athena" DM settings (team.TeamMember) so the DM briefings, nudges and handoff follow the same shift.
- Slack: the account's `slack_user_id`, found by the sign-in email through the team's Slack app (users.lookupByEmail) or
  typed in; then "Hello Athena" from the console opens the DM and opts them in, exactly as saying it in Slack would.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import JSON, Boolean, DateTime, String, func, select
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, Case, TeamMember, now
from .events import OPEN_STATUSES
from .profile import DAYS, WEEKDAYS, Profile, get_profile

if TYPE_CHECKING:
    from .connectors.base import Connector
    from .db import Database
    from .identity import Principal
    from .runtime import Athena

log = logging.getLogger("athena.agent_setup")

STEPS = ("crisp", "claude", "hours", "slack")  # the steps after the password, in order
# Round 5: "Connect your FreeScout" comes after Crisp once the team's freescout-mcp is set up (freescout_people.py).
WITH_FREESCOUT = ("crisp", "freescout", "claude", "hours", "slack")
NOTIFY_LEVELS = ("all", "important", "briefing")  # team.NOTIFY_LEVELS
NOTIFY_LABELS = {"all": "Everything", "important": "Important only", "briefing": "Briefing only"}
DAY_LABELS = {"mon": "Mon", "tue": "Tue", "wed": "Wed", "thu": "Thu", "fri": "Fri", "sat": "Sat", "sun": "Sun"}
DAY_NAMES = {"mon": "Monday", "tue": "Tuesday", "wed": "Wednesday", "thu": "Thursday", "fri": "Friday", "sat": "Saturday",
             "sun": "Sunday"}


class SetupError(ValueError):
    """A refusal or a failed check the person can act on; the message is safe to show."""


class NoMatch(SetupError):
    """The service answered, and it doesn't know this person (as opposed to not being reachable)."""


class OperatorLink(Base):
    """Who a person is on one connector: their Crisp operator on a Crisp website, their member id in a Slack workspace."""

    __tablename__ = "operator_links"  # created by migrations/0530_operator_links.py
    user_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    connector: Mapped[str] = mapped_column(String(100), primary_key=True, index=True)
    kind: Mapped[str] = mapped_column(String(32), default="crisp")  # the connector's type: crisp | slack
    mine: Mapped[bool] = mapped_column(Boolean, default=True)  # the person confirmed this inbox is theirs
    external_id: Mapped[str] = mapped_column(String(200), default="")  # Crisp operator user_id, Slack member id
    email: Mapped[str] = mapped_column(String(320), default="")
    name: Mapped[str] = mapped_column(String(200), default="")
    role: Mapped[str] = mapped_column(String(64), default="")  # what the service calls them: owner, member, …
    verified_at: Mapped[datetime | None] = mapped_column(DateTime)  # when the service itself confirmed the match
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)  # e.g. the Slack workspace's name and URL
    updated_by: Mapped[str] = mapped_column(String(100), default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)


# ----- the step list -------------------------------------------------------------------------------------------------


def step_state(profile: Profile, step: str) -> str:
    """'done', 'skipped' or '' for one onboarding step."""
    value = str(profile.onboarding.get(step) or "")
    return "skipped" if value.startswith("skipped:") else ("done" if value else "")


def wizard_steps(profile: Profile, base: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """ui.AGENT_SETUP_STEPS with each step's link and whether it's done (a skipped step says so and stays open)."""
    out = []
    for s in base:
        state = step_state(profile, s["key"])
        sub = s.get("sub")
        if s["key"] == "password" and state == "done":
            sub = "Signed in, password set"
        elif state == "skipped":
            sub = "Skipped · come back any time"
        out.append({**s, "sub": sub, "done": state == "done", "href": None if s["key"] == "password" else f"/welcome/{s['key']}"})
    return out


def steps_for(athena: Athena) -> tuple[str, ...]:
    """The steps this team's people see: Connect your FreeScout only once an Admin set up the team's freescout-mcp."""
    from .freescout_people import available

    return WITH_FREESCOUT if available(athena) else STEPS


def next_step(profile: Profile, after: str | None = None, steps: tuple[str, ...] = STEPS) -> str | None:
    """The next step to show: after `after` if given, else the first one not done or skipped yet."""
    if after is not None:
        later = steps[steps.index(after) + 1:] if after in steps else steps
        return next((s for s in later if not step_state(profile, s)), later[0] if later else None)
    return next((s for s in steps if not step_state(profile, s)), None)


def unfinished(profile: Profile, steps: tuple[str, ...] = STEPS) -> list[str]:
    """The agent steps neither done nor skipped (the redirect after the first password and the morning nudge use it)."""
    return [s for s in ("password", *steps) if not step_state(profile, s)]


def setup_by(athena: Athena, user: Any) -> dict[str, Any]:
    """"Set up by your admin": who created the account, which projects they work and how many inboxes. Every part is
    optional; an account copied from athena.yaml has no creator."""
    out: dict[str, Any] = {"creator": None, "projects": [], "project_names": "", "inbox_count": 0}
    accounts = athena.accounts
    if user is None or accounts is None:
        return out
    creator = accounts.get(user.created_by) if user.created_by else None
    if creator is not None and (creator.name or "").strip():
        out["creator"] = {"id": creator.id, "name": creator.name.strip()}
    from .access import projects_for, user_inboxes
    from .accounts import principal_of

    names = [p.name or p.slug for p in projects_for(athena.db, principal_of(user), team_scope=athena.access is not None)]
    out["projects"] = names
    out["project_names"] = names[0] if len(names) == 1 else (", ".join(names[:-1]) + " and " + names[-1]) if names else ""
    out["inbox_count"] = len(user_inboxes(athena.db, user.id))
    return out


# ----- links ---------------------------------------------------------------------------------------------------------


def links(db: Database, user_id: str, kind: str | None = None) -> dict[str, OperatorLink]:
    with db.session() as s:
        stmt = select(OperatorLink).where(OperatorLink.user_id == user_id)
        if kind:
            stmt = stmt.where(OperatorLink.kind == kind)
        return {row.connector: row for row in s.scalars(stmt)}


def save_link(db: Database, user_id: str, connector: str, *, kind: str, by: str, org_id: str = "default", **fields: Any) -> OperatorLink:
    allowed = {"mine", "external_id", "email", "name", "role", "verified_at", "detail"}
    unknown = set(fields) - allowed
    if unknown:
        raise SetupError(f"unknown field: {', '.join(sorted(unknown))}")
    with db.session() as s:
        row = s.get(OperatorLink, (user_id, connector))
        if row is None:
            row = OperatorLink(user_id=user_id, connector=connector, kind=kind)
            s.add(row)
        for k, v in fields.items():
            if isinstance(v, str):
                v = v.strip()[:320]
            setattr(row, k, v)
        row.kind, row.updated_by = kind, by
    db.audit(org_id, by, f"{kind}.operator_linked", user_id=user_id, connector=connector,
             changes=sorted(fields), verified=bool(fields.get("verified_at")))
    return links(db, user_id)[connector]


def remove_link(db: Database, user_id: str, connector: str, *, by: str, org_id: str = "default") -> None:
    with db.session() as s:
        row = s.get(OperatorLink, (user_id, connector))
        if row is None:
            return
        kind = row.kind
        s.delete(row)
    db.audit(org_id, by, f"{kind}.operator_unlinked", user_id=user_id, connector=connector)


# ----- Crisp -------------------------------------------------------------------------------------------------------


def crisp_connectors(athena: Athena) -> list[Connector]:
    return [c for c in athena.connectors.all() if c.type == "crisp"]


def other_inboxes(athena: Athena, user_id: str) -> list[dict[str, Any]]:
    """The non-Crisp inboxes an Admin assigned to this person (for "already connected, nothing to do here")."""
    from .access import user_inboxes

    out = []
    for name in user_inboxes(athena.db, user_id):
        c = athena.connectors.get(name)
        if c is not None and c.type != "crisp":
            out.append({"name": name, "type": c.type})
    return out


def crisp_inboxes(athena: Athena, principal: Principal) -> list[dict[str, Any]]:
    """The Crisp inboxes this person was given: the ones an Admin assigned them (access.user_inboxes), or, with no
    assignment, every Crisp website on their projects. Each with its open chats and whether they confirmed it."""
    from .access import projects_for, user_inboxes
    from .scope import scope_for

    assigned = set(user_inboxes(athena.db, principal.id))
    scope = scope_for(principal)
    theirs = {p.id for p in projects_for(athena.db, principal, team_scope=athena.access is not None)}
    mine = links(athena.db, principal.id, "crisp")
    products = {p.id: p for p in athena.products.all()}
    rows = []
    for c in crisp_connectors(athena):
        if assigned and c.name not in assigned:
            continue
        if c.name in scope.hidden_connectors:
            continue
        product = athena.products.resolve(c.setting("product")) if c.setting("product") else None
        if product is not None and (product.id not in theirs or not scope.allows(product.id)):
            continue
        with athena.db.session() as s:
            open_chats = s.scalar(scope.filter_cases(select(func.count()).select_from(Case).where(
                Case.connector == c.name, Case.status.in_(OPEN_STATUSES)))) or 0
        link = mine.get(c.name)
        rows.append({"name": c.name, "website_id": str(c.setting("website_id") or ""), "open_chats": open_chats,
                     "product": products[product.id].name if product is not None and product.id in products else None,
                     "mine": link.mine if link is not None else True, "link": link})
    return rows


async def find_crisp_operator(connector: Any, *, email: str = "", operator_id: str = "") -> dict[str, Any]:
    """Look a person up in one Crisp website's operator list, by operator id or email. Raises SetupError when Crisp
    can't be asked or doesn't know them."""
    email, operator_id = (email or "").strip().lower(), (operator_id or "").strip()
    if not email and not operator_id:
        raise SetupError("enter the email you use in Crisp")
    try:
        operators = await connector.api.operators()
    except Exception as e:  # network, a token without the operators scope, a website id typo
        log.warning("Crisp operator lookup on %s failed: %s", connector.name, e)
        raise SetupError(f"Athena couldn't read the operators of {connector.name} from Crisp ({_short(e)}). "
                         "Your answer is saved; ask your admin to check the Crisp connection.") from None
    for op in operators:
        oid, mail = str(op.get("user_id") or ""), str(op.get("email") or "").lower()
        if (operator_id and oid == operator_id) or (email and mail == email):
            name = " ".join(x for x in (op.get("first_name"), op.get("last_name")) if x) or op.get("nickname") or mail
            return {"external_id": oid, "email": mail, "name": str(name or "")[:200], "role": str(op.get("role") or "")[:64]}
    raise NoMatch(f"{connector.name} has no Crisp operator with that {'id' if operator_id and not email else 'email'}. "
                     "Use the email you sign in to Crisp with, or ask your admin to invite you there.")


def _short(e: Exception) -> str:
    text = str(e).strip() or type(e).__name__
    return text if len(text) <= 120 else text[:117] + "…"


# ----- working hours ----------------------------------------------------------------------------------------------


def _hhmm(minutes: float) -> str:
    return f"{int(minutes) // 60:02d}:{int(minutes) % 60:02d}"


def fmt_hours(value: float) -> str:
    """37.5 -> "37.5", 40.0 -> "40"."""
    text = f"{round(value, 1):.1f}"
    return text[:-2] if text.endswith(".0") else text


def days_label(days: list[str]) -> str:
    picked = [d for d in DAYS if d in days]
    if picked == list(WEEKDAYS):
        return "Mon–Fri"
    if len(picked) >= 3 and DAYS.index(picked[-1]) - DAYS.index(picked[0]) == len(picked) - 1:
        return f"{DAY_LABELS[picked[0]]}–{DAY_LABELS[picked[-1]]}"
    return ", ".join(DAY_LABELS[d] for d in picked) or "None"


def week_summary(profile: Profile) -> dict[str, Any]:
    """The "Your week" numbers: committed hours, a line for workdays and one for weekends."""
    from .profile import _span

    day_h = _span(profile.hours)
    weekdays = [d for d in profile.days if d in WEEKDAYS]
    weekend = [d for d in profile.weekend_days if d in DAYS[5:]] if profile.weekends else []
    we_day_h = _span(profile.weekend_hours)
    total = profile.weekly_hours()
    week_h, we_h = day_h * len(weekdays), we_day_h * len(weekend)
    note = (f"{fmt_hours(week_h)} h on weekdays + {fmt_hours(we_h)} h on weekends" if weekend
            else f"{fmt_hours(day_h)} h a day, {len(weekdays)} day{'s' if len(weekdays) != 1 else ''} a week")
    return {
        "total": fmt_hours(total), "note": note,
        "workdays": f"{days_label(weekdays)} · {profile.hours.start}–{profile.hours.end}" if weekdays else "None picked",
        "weekends": f"{days_label(weekend)} · {profile.weekend_hours.start}–{profile.weekend_hours.end}" if weekend else "Off",
        "weekday_line": f"{fmt_hours(day_h)} h a day · {fmt_hours(week_h)} h a week",
        "weekend_line": (f"{fmt_hours(we_day_h)} h a day · {fmt_hours(we_h)} h a weekend" if weekend
                         else "Pick Saturday, Sunday or both"),
        "short": f"{fmt_hours(total)} h a week, " + ("weekends " + days_label(weekend) if weekend else "weekends off"),
    }


def briefing_lead(profile: Profile) -> int:
    """How many minutes before the shift the briefing comes (30, 15 or 0), from briefing_at; 15 when it's elsewhere."""
    from .profile import _t

    start, brief = _t(profile.hours.start), _t(profile.briefing_at)
    lead = (start.hour * 60 + start.minute) - (brief.hour * 60 + brief.minute)
    return lead if lead in (0, 15, 30) else 15


def briefing_at(start: str, lead: int) -> str:
    from .profile import _t

    t = _t(start)
    return _hhmm(((t.hour * 60 + t.minute) - max(0, lead)) % (24 * 60))


def sync_team_member(db: Database, user_id: str, profile: Profile | None = None) -> int:
    """Copy a person's hours onto their "Hello Athena" DM settings, so briefings, nudges and the handoff note follow the
    shift they set here. Weekend days join the working days with their own hours (team.py reads setup.weekend_hours)."""
    profile = profile or get_profile(db, user_id)
    days = [DAYS.index(d) for d in profile.days if d in WEEKDAYS]
    weekend = [DAYS.index(d) for d in profile.weekend_days if d in DAYS[5:]] if profile.weekends else []
    with db.session() as s:
        members = list(s.scalars(select(TeamMember).where(TeamMember.principal_id == user_id)))
        for m in members:
            m.timezone = profile.timezone
            m.work_days = sorted(set(days + weekend))
            m.work_start, m.work_end = profile.hours.start, profile.hours.end
            m.briefing_time = profile.briefing_at
            setup = {k: v for k, v in (m.setup or {}).items() if k != "weekend_hours"}
            if weekend:
                setup["weekend_hours"] = {"start": profile.weekend_hours.start, "end": profile.weekend_hours.end}
            m.setup = setup
            level = (profile.notify or {}).get("level")
            if level in NOTIFY_LEVELS:
                m.notify_level = level
    return len(members)


# ----- Slack ----------------------------------------------------------------------------------------------------------


def slack_bots(athena: Athena) -> list[Any]:
    return [c for c in athena.connectors.all() if c.type == "slack"]


def slack_member(db: Database, user_id: str) -> TeamMember | None:
    """This person's Slack DM with Athena, if they said hello."""
    with db.session() as s:
        return s.scalars(select(TeamMember).where(TeamMember.principal_id == user_id, TeamMember.surface == "slack")
                         .order_by(TeamMember.opted_in_at.desc())).first()


async def find_slack_member(bot: Any, email: str) -> dict[str, Any]:
    """The Slack member with this email (users.lookupByEmail, which needs the users:read.email scope)."""
    if not email:
        raise SetupError("your account has no email to look up; enter your Slack member ID instead")
    try:
        data = await bot.read("users.lookupByEmail", email=email)
    except Exception as e:
        reason = str(e)
        if "users_not_found" in reason:
            raise SetupError(f"Slack has nobody with {email}. Enter your Slack member ID instead "
                             "(in Slack: your profile → ⋯ → Copy member ID).") from None
        if "missing_scope" in reason:
            raise SetupError("The team's Slack app can't look people up by email (it needs the users:read.email scope). "
                             "Enter your Slack member ID instead, or ask your admin to add the scope.") from None
        log.warning("Slack lookup on %s failed: %s", bot.name, e)
        raise SetupError(f"Athena couldn't ask Slack ({_short(e)}). Enter your Slack member ID instead.") from None
    user = data.get("user") or {}
    profile = user.get("profile") or {}
    detail: dict[str, Any] = {}
    try:  # the workspace's name, for "Athena for <team>"; a nicety
        team = await bot.read("auth.test")
        detail = {"team": team.get("team"), "url": team.get("url")}
    except Exception:
        pass
    return {"external_id": str(user.get("id") or ""), "email": str(profile.get("email") or email).lower(),
            "name": str(profile.get("display_name") or user.get("name") or profile.get("real_name") or "")[:200],
            "detail": detail}


def hello_text(athena: Athena, principal: Principal, profile: Profile, *, level: str, bot: Any) -> str:
    """What Athena says when someone says hello from the console: what was set up for them, in plain words."""
    user = athena.accounts.get(principal.id) if athena.accounts is not None else None
    who = setup_by(athena, user)
    esc = bot.escape
    first = (principal.name or principal.id).split()[0]
    week = week_summary(profile)
    lines = [f"Hi {esc(first)}, I'm Athena. You're linked as <@{principal.slack_user_id}>, so the Approve buttons I send you "
             "will work for you." if principal.slack_user_id else f"Hi {esc(first)}, I'm Athena.",
             "Here's what " + (esc(who["creator"]["name"]) if who["creator"] else "your admin") + " set up and what you told me:",
             f"• **Projects:** {esc(who['project_names'] or 'none yet')}"]
    if who["inbox_count"]:
        lines.append(f"• **Inboxes:** {who['inbox_count']}")
    lines += [f"• **Hours:** {esc(week['workdays'])} ({esc(profile.timezone)})",
              f"• **Weekends:** {esc(week['weekends'])}",
              f"• **Briefing:** {profile.briefing_at} on the days you work",
              f"• **Notifications:** {NOTIFY_LABELS.get(level, level)}",
              "Say `settings` to change these here, `quiet` to hold everything for your briefing, or `stop` to opt out."]
    return "\n".join(lines)


async def say_hello(athena: Athena, principal: Principal, bot: Any, *, level: str) -> TeamMember:
    """"Hello Athena" from the console: open the DM, opt the person in (they asked, by pressing the button), copy their
    hours and notification level, and post the welcome there."""
    if not principal.slack_user_id:
        raise SetupError("link your Slack account first")
    if level not in NOTIFY_LEVELS:
        level = "important"
    try:
        opened = await bot.call("conversations.open", users=principal.slack_user_id)
    except Exception as e:
        log.warning("opening a Slack DM on %s failed: %s", bot.name, e)
        raise SetupError(f"Slack didn't open a DM ({_short(e)}). Open one with Athena in Slack and type Hello Athena.") from None
    channel = str((opened.get("channel") or {}).get("id") or "")
    if not channel:
        raise SetupError("Slack didn't open a DM. Open one with Athena in Slack and type Hello Athena.")
    stamp = now()
    with athena.db.session() as s:
        m = s.scalars(select(TeamMember).where(TeamMember.surface == "slack", TeamMember.chat_user_id == principal.slack_user_id)).first()
        if m is None:
            m = TeamMember(surface="slack", connector=bot.name, chat_user_id=principal.slack_user_id)
            s.add(m)
        m.principal_id, m.connector, m.dm_channel = principal.id, bot.name, channel
        m.notify_level, m.opted_in_at, m.paused_until = level, m.opted_in_at or stamp, None
        m.setup = {**(m.setup or {}), "step": "done", "linked_by": "console", "hello_at": stamp.isoformat() + "Z"}
    profile = get_profile(athena.db, principal.id)
    sync_team_member(athena.db, principal.id, profile)
    athena.db.audit(athena.config.organization_id, principal.id, "team.opted_in", surface="slack", via="console")
    await bot.post(channel, bot.markup(hello_text(athena, principal, profile, level=level, bot=bot)))
    member = slack_member(athena.db, principal.id)
    assert member is not None
    return member


def stop_dms(db: Database, user_id: str, *, by: str, org_id: str = "default") -> int:
    """Unlinking Slack also ends the DM opt-in: Athena won't message them first until they say hello again."""
    with db.session() as s:
        rows = list(s.scalars(select(TeamMember).where(TeamMember.principal_id == user_id, TeamMember.surface == "slack")))
        for m in rows:
            m.opted_in_at, m.principal_id = None, None
    if rows:
        db.audit(org_id, by, "team.opted_out", user_id=user_id, surface="slack", via="console")
    return len(rows)
