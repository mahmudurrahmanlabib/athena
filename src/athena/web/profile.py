"""Your account: Profile, Working hours and Calendar (redesign, `everyday` slice), and the C3 API.

Installed from web/app.py when accounts are on (a profile lives on the account). Nothing here is set once: every choice
a person made while getting started can be changed again, and every change goes through profile.update_profile, which
validates it and records it in the audit log.

Pages
- GET  /account/profile                    photo, about you, everything you set up, Athena sends my replies, projects
- POST /account/profile                    save one section (a form post, or JSON for static/everyday.js autosave)
- POST /account/profile/photo              where the photo comes from: Gravatar for the sign-in email (when Settings →
                                           Access allows the lookup), a Gravatar profile link, an uploaded photo, initials
- GET  /account/avatar/{user_id}           an uploaded photo, for signed-in people only
- GET  /account/hours, POST                working days and hours, weekends, morning briefing (templates/_hours_form.html)
- GET  /account/calendar                   connect your calendar (calendar.py); POST …/sources, …/sources/{id}/refresh,
                                           …/sources/{id}/delete, …/settings
API
- GET  /api/me/profile, PUT                C3: the fields a person may edit for themselves, plus avatar_url and initials.
                                           auto_send_permitted and daily_send_cap are an Admin's (Settings → People).
- GET  /api/me/meetings?hours=24           the person's meetings (calendar.upcoming)
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlparse
from zoneinfo import ZoneInfo, available_timezones

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy import select

from .. import agent_setup
from .. import calendar as cal
from ..accounts import ROLE_LABELS, AccountError
from ..db import TeamMember, now
from ..identity import Principal
from ..products import auto_send_mode
from ..profile import (
    AUTO_SEND,
    DAYS,
    WEEKDAYS,
    Profile,
    ProfileError,
    avatar_url,
    effective_auto_send,
    get_profile,
    initials,
    update_profile,
)
from .knowledge import ago

if TYPE_CHECKING:
    from ..runtime import Athena

MAX_PHOTO_BYTES = 1_000_000
PHOTO_TYPES = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}
GRAVATAR_TIMEOUT = 4.0
NOTIFY = (("all", "Everything", "Each approval you can give and each SLA risk, as it happens."),
          ("important", "Important only", "Approvals you can give and SLA risk, a few at a time. Nothing outside your hours."),
          ("briefing", "Briefing only", "The morning briefing and your handoff note. Nothing in between."))
SEND = (("off", "Off", "Off", "Every reply waits for you."),
        ("routine", "Routine replies only", "Routine only", "Verified answers with cited knowledge. No refunds, no promises."),
        ("all", "All my customer replies", "All my customer replies", "Athena sends the replies she drafts for your customers."))
# What a person may change about themselves through PUT /api/me/profile. `name` is on the account itself.
SELF_FIELDS = ("name", "timezone", "days", "hours", "weekends", "weekend_days", "weekend_hours", "auto_send", "avatar_source",
               "gravatar_url", "title", "phone", "briefing_at", "briefing_to", "notify", "calendar")
ADMIN_FIELDS = ("auto_send_permitted", "daily_send_cap")
DAY_LABELS = {"mon": "Mon", "tue": "Tue", "wed": "Wed", "thu": "Thu", "fri": "Fri", "sat": "Sat", "sun": "Sun"}
_GRAVATAR_HASH = re.compile(r"/avatar/([0-9a-f]{32,64})")


# ----- Gravatar ----------------------------------------------------------------------------------------------------------


async def resolve_gravatar(url: str, *, transport: httpx.AsyncBaseTransport | None = None) -> str:
    """The avatar hash behind a pasted Gravatar link, looked up once when it's saved ("" when Gravatar can't say).
    An avatar link carries its hash; a profile link (gravatar.com/name) is looked up at gravatar.com/name.json."""
    found = _GRAVATAR_HASH.search(url)
    if found:
        return found.group(1)
    name = urlparse(url).path.strip("/").split("/")[0]
    if not name:
        return ""
    try:
        async with httpx.AsyncClient(timeout=GRAVATAR_TIMEOUT, follow_redirects=True, transport=transport) as http:
            r = await http.get(f"https://gravatar.com/{quote(name)}.json", headers={"User-Agent": "Athena-Support/0.2"})
        if r.status_code != 200:
            return ""
        entry = (r.json().get("entry") or [{}])[0]
    except (httpx.HTTPError, ValueError, AttributeError, IndexError, TypeError):
        return ""
    digest = str(entry.get("hash") or "").lower()
    if re.fullmatch(r"[0-9a-f]{32,64}", digest):
        return digest
    found = _GRAVATAR_HASH.search(str(entry.get("thumbnailUrl") or ""))
    return found.group(1) if found else ""


def photo_type(data: bytes) -> str | None:
    """png, jpg or webp from the file's own bytes (never its name or the browser's word for it)."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


# ----- summaries -----------------------------------------------------------------------------------------------------------


def days_text(days: list[str]) -> str:
    """mon,tue,wed,thu,fri → "Mon–Fri"; mon,wed,fri → "Mon, Wed, Fri"."""
    idx = sorted(DAYS.index(d) for d in days if d in DAYS)
    if not idx:
        return "no days"
    if len(idx) > 2 and idx == list(range(idx[0], idx[-1] + 1)):
        return f"{DAY_LABELS[DAYS[idx[0]]]}–{DAY_LABELS[DAYS[idx[-1]]]}"
    return ", ".join(DAY_LABELS[DAYS[i]] for i in idx)


def hours_text(p: Profile, *, briefing: bool = True) -> str:
    weekend = (f"{days_text(p.weekend_days)} {p.weekend_hours.start}–{p.weekend_hours.end}"
               if p.weekends and p.weekend_days else "weekends off")
    text = f"{days_text(p.days)}, {p.hours.start}–{p.hours.end} · {weekend}"
    return text + (f" · briefing at {p.briefing_at}" if briefing else "")


def weekly_text(p: Profile) -> str:
    try:
        total = p.weekly_hours()
    except ProfileError:
        return ""
    shown = f"{total:g}"
    weekend = "weekends on" if p.weekends and p.weekend_days else "weekends off"
    return f"{shown} h a week, {weekend}"


@lru_cache(maxsize=1)
def timezone_options() -> tuple[tuple[str, str], ...]:
    at = datetime.now(ZoneInfo("UTC"))
    names = sorted(z for z in available_timezones() if "/" in z and not z.startswith(("Etc/", "SystemV/", "posix/", "right/")))
    out = [("UTC", "UTC · UTC+00:00")]
    for name in names:
        offset = at.astimezone(ZoneInfo(name)).utcoffset() or timedelta(0)
        minutes = int(offset.total_seconds() // 60)
        sign = "+" if minutes >= 0 else "−"
        out.append((name, f"{name} · UTC{sign}{abs(minutes) // 60:02d}:{abs(minutes) % 60:02d}"))
    return tuple(out)


def auto_send_state(athena: Athena, principal: Principal, profile: Profile) -> dict[str, Any]:
    """What the person chose, what their projects allow and what that makes (decision 1): the same rules as morning."""
    from ..access import projects_for

    try:
        products = projects_for(athena.db, principal, team_scope=athena.access is not None)
    except Exception:  # the people contract is optional here
        products = []
    allows = {p.id: auto_send_mode(p.settings) for p in products}
    best = max(allows.values(), key=AUTO_SEND.index) if allows else "off"
    permitted = bool(profile.auto_send_permitted)
    ceiling = best if permitted else "off"
    feature = athena.config.feature("auto_send")
    if not permitted:
        why = "Your admin hasn't allowed Athena to send replies for you. Every reply waits for you."
    elif best == "off":
        why = ("None of your projects lets Athena send on her own yet. An admin allows it per project."
               if products else "You have no projects yet. An admin assigns them.")
    elif not feature:
        why = "Auto-send is turned off for this Athena, so every reply waits for a person until an admin turns it on."
    else:
        why = ""
    names = {p.id: p.name or p.slug for p in products}
    return {"project_allows": allows, "permitted": permitted, "mine": profile.auto_send, "ceiling": ceiling, "feature": feature,
            "effective": {p.id: effective_auto_send(p.settings, profile) for p in products}, "why": why, "names": names,
            "cap": profile.daily_send_cap}


def linked_member(athena: Athena, user_id: str) -> TeamMember | None:
    """Their "Hello Athena" DM, when they set one up: briefings, nudges and reminders arrive there."""
    with athena.db.session() as s:
        return s.scalars(select(TeamMember).where(TeamMember.principal_id == user_id, TeamMember.opted_in_at.is_not(None))
                         .order_by(TeamMember.updated_at.desc())).first()


def sync_team_member(athena: Athena, user_id: str, profile: Profile, *, notify_level: str | None = None) -> int:
    """Keep the DM schedule (team_members) in step with the profile: time zone, days, hours, briefing time, and how much
    they want to hear. The DM has one start and end for every day, so weekend days use the weekday hours there."""
    with athena.db.session() as s:
        members = list(s.scalars(select(TeamMember).where(TeamMember.principal_id == user_id)))
        for m in members:
            m.timezone = profile.timezone
            days = [DAYS.index(d) for d in profile.days] + ([DAYS.index(d) for d in profile.weekend_days] if profile.weekends else [])
            if days:
                m.work_days = sorted(set(days))
            if profile.hours.start < profile.hours.end:
                m.work_start, m.work_end = profile.hours.start, profile.hours.end
            m.briefing_time = profile.briefing_at
            if notify_level:
                m.notify_level = notify_level
    return len(members)


# ----- install ---------------------------------------------------------------------------------------------------------------


def install(app: FastAPI, athena: Athena, *, page: Callable[..., HTMLResponse], require: Callable[..., Principal],
            check_csrf: Callable[[Any, str], None]) -> None:
    accounts = athena.accounts
    if accounts is None:
        return
    org = athena.config.organization_id
    data_dir = Path(athena.config.data_dir).expanduser()

    def wants_json(request: Request) -> bool:
        return "application/json" in request.headers.get("accept", "")

    def user_or_404(user_id: str) -> Any:
        user = accounts.get(user_id)
        if user is None:
            raise HTTPException(404, "no such account")
        return user

    def admin_names() -> list[str]:
        return sorted((u.name or u.email or u.id).strip() for u in accounts.admins())

    async def form_of(request: Request, p: Principal) -> dict[str, Any]:
        form = await request.form()
        check_csrf(p, str(form.get("token") or ""))
        return {k: form.getlist(k) if k in ("days", "weekend_days") else form.get(k) for k in form}

    def done(request: Request, url: str, *, message: str = "", extra: dict[str, Any] | None = None) -> Response:
        if wants_json(request):
            return JSONResponse({"ok": True, "message": message, **(extra or {})})
        return RedirectResponse(url, status_code=303)

    def failed(request: Request, url: str, error: str, status: int = 422) -> Response:
        if wants_json(request):
            return JSONResponse({"ok": False, "error": error}, status_code=status)
        sep = "&" if "?" in url else "?"
        anchor = ""
        if "#" in url:
            url, anchor = url.split("#", 1)
            anchor = "#" + anchor
        return RedirectResponse(f"{url}{sep}error={quote(error)}{anchor}", status_code=303)

    # ----- the profile page ------------------------------------------------------------------------------------------

    def profile_context(request: Request, p: Principal) -> dict[str, Any]:
        user = user_or_404(p.id)
        profile = get_profile(athena.db, p.id)
        settings = accounts.settings()
        member = linked_member(athena, p.id)
        creator = accounts.get(user.created_by) if user.created_by else None
        sources = cal.sources(athena, p.id)
        week = cal.events(athena, p.id, now(), now() + timedelta(days=7))
        state = auto_send_state(athena, p, profile)
        return {"user": user, "profile": profile, "settings": settings, "member": member, "role_label": ROLE_LABELS.get(p.role, p.role),
                "admins": admin_names(), "creator": (creator.name or creator.email) if creator and creator.role == "admin" else None,
                "photo_url": avatar_url(user, profile, settings, size=224),
                "hours_line": hours_text(profile) + (f" in your {member.surface.capitalize()} DM" if member else ""),
                "calendar_sources": sources, "calendar_week": len([e for e in week if e.busy]), "calendar_prefs": cal.prefs(profile),
                "notify_level": (member.notify_level if member else (profile.notify or {}).get("level")) or "important",
                "notify_options": NOTIFY, "notify_seg": [(k, label) for k, label, _ in NOTIFY], "send_options": SEND, "send": state, "timezones": timezone_options(),
                "connections": connections(p, user, member), "my_projects": project_rows(p)}

    def connections(p: Principal, user: Any, member: TeamMember | None) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        chat = [(label, slug, getattr(user, field)) for label, slug, field in
                (("Slack", "slack", "slack_user_id"), ("Mattermost", "mattermost", "mattermost_user_id"), ("Telegram", "telegram", "telegram_id"))]
        dm_surface = member.surface if member else None
        for label, slug, value in chat:
            if not value and dm_surface != slug:
                continue
            meta = f"Linked as {value}" if value else "Linked"
            if dm_surface == slug:
                meta += " · briefings, nudges and reminders in your DM"
            rows.append({"title": label, "brand": slug, "meta": meta, "href": None})
        if not any(r["brand"] in ("slack", "mattermost", "telegram") for r in rows):
            rows.append({"title": "Team chat", "brand": "slack", "meta": "Not linked. Say “Hello Athena” to the bot in a DM, "
                         "or ask an admin to add your Slack ID.", "href": "/welcome/slack" if route_exists("/welcome/slack") else None})
        provider = getattr(athena, "remote_mcp", None)
        if provider is not None:
            try:
                apps = provider.connections(p.id)
            except Exception:  # a summary row must never take the page down
                apps = []
            meta = (", ".join(sorted({a["client_name"] for a in apps})) + " · every call runs as you") if apps else "Not connected yet"
            rows.append({"title": "Athena in your Claude app", "brand": "claude", "meta": meta,
                         "href": "/account/connections" if route_exists("/account/connections") else None})
        from .. import ai_connections

        own_ai = ai_connections.connected(athena.db, p.id)
        if ai_connections.allowed(athena.db) or own_ai:  # their own Claude Code or Codex for their chats (round 4)
            names = " and ".join(ai_connections.PERSONAL_LABELS[x] for x in own_ai)
            rows.append({"title": "Your AI", "brand": own_ai[0] if own_ai else "claude-code",
                         "meta": f"{names} · runs your own chats" if own_ai else "Not connected. Your chats use the team's AI.",
                         "href": ai_connections.PAGE if route_exists(ai_connections.PAGE) else None})
        if user.github_login:
            rows.append({"title": "GitHub", "brand": "github", "meta": f"@{user.github_login}", "href": None})
        try:
            from ..access import user_inboxes

            mine = user_inboxes(athena.db, p.id)
        except Exception:
            mine = []
        crisp = [n for n in mine if (c := athena.connectors.get(n)) is not None and c.type == "crisp"]
        if crisp:
            rows.append({"title": "Crisp", "brand": "crisp", "meta": f"Your {len(crisp)} Crisp inbox{'es' if len(crisp) != 1 else ''}: {', '.join(crisp)}",
                         "href": "/welcome/crisp" if route_exists("/welcome/crisp") else None})
        return rows

    def project_rows(p: Principal) -> list[dict[str, Any]]:
        from ..access import projects_for, user_inboxes

        try:
            products = projects_for(athena.db, p, team_scope=athena.access is not None)
            mine = user_inboxes(athena.db, p.id)
        except Exception:
            return []
        out = []
        for product in products:
            inboxes = []
            for name in mine:
                conn = athena.connectors.get(name)
                product_of = (conn.setting("product") if conn is not None else None) if hasattr(conn, "setting") else None
                if product_of in (None, product.id, product.slug, product.name):
                    inboxes.append({"name": name, "type": conn.type if conn is not None else ""})
            out.append({"product": product, "inboxes": inboxes, "all_inboxes": not mine})
        return out

    def route_exists(path: str) -> bool:
        return any(getattr(r, "path", None) == path for r in app.router.routes)

    @app.get("/account/profile", response_class=HTMLResponse, include_in_schema=False)
    async def profile_page(request: Request, p: Principal = Depends(require)) -> HTMLResponse:
        return page(request, "profile.html", p, account_tab="profile", **profile_context(request, p))

    @app.post("/account/profile", include_in_schema=False)
    async def profile_form(request: Request, p: Principal = Depends(require)) -> Response:
        form = await form_of(request, p)
        section = str(form.get("section") or "about")
        back = {"about": "/account/profile#about", "notify": "/account/profile#notifications", "autosend": "/account/profile#autosend"}
        try:
            if section == "about":
                name = str(form.get("name") or "").strip()
                if not name:
                    raise ProfileError("your name can't be empty")
                if name != (user_or_404(p.id).name or ""):
                    accounts.update(p.id, by=p.id, name=name)
                current = get_profile(athena.db, p.id)
                wanted = {"title": str(form.get("title") or "").strip(), "phone": str(form.get("phone") or "").strip(),
                          "timezone": str(form.get("timezone") or "UTC")}
                changed = {k: v for k, v in wanted.items() if getattr(current, k) != v}
                if changed:  # autosave posts often: only real changes reach the profile and the audit log
                    profile = update_profile(athena.db, p.id, by=p.id, org_id=org, **changed)
                    if "timezone" in changed:
                        sync_team_member(athena, p.id, profile)
            elif section == "notify":
                level = str(form.get("level") or "")
                if level not in {k for k, _, _ in NOTIFY}:
                    raise ProfileError("pick everything, important only or briefing only")
                save_notify(p, level)
            elif section == "autosend":
                save_auto_send(p, str(form.get("auto_send") or ""))
            else:
                raise HTTPException(404)
        except (ProfileError, AccountError) as e:
            return failed(request, back.get(section, "/account/profile"), str(e))
        return done(request, f"/account/profile?done={section}{back[section][len('/account/profile'):]}", message="Saved")

    def save_notify(p: Principal, level: str) -> None:
        notify = dict(get_profile(athena.db, p.id).notify or {})
        notify["level"] = level
        profile = update_profile(athena.db, p.id, by=p.id, org_id=org, notify=notify)
        sync_team_member(athena, p.id, profile, notify_level=level)

    def save_auto_send(p: Principal, mode: str) -> None:
        if mode not in AUTO_SEND:
            raise ProfileError("auto-send is off, routine or all")
        state = auto_send_state(athena, p, get_profile(athena.db, p.id))
        if mode != "off" and not state["permitted"]:
            raise ProfileError("your admin hasn't allowed Athena to send replies for you")
        if AUTO_SEND.index(mode) > AUTO_SEND.index(state["ceiling"]):
            raise ProfileError(f"your projects allow at most “{dict((k, s) for k, _, s, _ in SEND)[state['ceiling']]}”")
        update_profile(athena.db, p.id, by=p.id, org_id=org, auto_send=mode)

    # ----- the photo ------------------------------------------------------------------------------------------------------

    async def set_gravatar_url(p: Principal, url: str) -> str:
        url = (url or "").strip()
        if not url:
            raise ProfileError("paste your Gravatar profile link, like https://gravatar.com/yourname")
        update_profile(athena.db, p.id, by=p.id, org_id=org, gravatar_url=url)  # validates the link before any lookup
        digest = await resolve_gravatar(url)
        update_profile(athena.db, p.id, by=p.id, org_id=org, gravatar_hash=digest, avatar_source="gravatar_url")
        return digest

    def store_photo(user_id: str, data: bytes) -> str:
        if not data:
            raise ProfileError("choose a photo to upload")
        if len(data) > MAX_PHOTO_BYTES:
            raise ProfileError("that photo is larger than 1 MB")
        ext = photo_type(data)
        if ext is None:
            raise ProfileError("upload a PNG, JPG or WebP photo")
        folder = data_dir / "avatars"
        folder.mkdir(parents=True, exist_ok=True)
        stem = hashlib.sha256(user_id.encode()).hexdigest()[:24]
        for old in folder.glob(f"{stem}.*"):
            old.unlink(missing_ok=True)
        (folder / f"{stem}.{ext}").write_bytes(data)
        return f"avatars/{stem}.{ext}"

    @app.post("/account/profile/photo", include_in_schema=False)
    async def photo_form(request: Request, p: Principal = Depends(require)) -> Response:
        form = await request.form()
        check_csrf(p, str(form.get("token") or ""))
        source = str(form.get("avatar_source") or "")
        back = "/account/profile#photo"
        try:
            if source == "gravatar":
                if not accounts.settings().gravatar_lookup:
                    raise ProfileError("your admin turned off Gravatar lookups; paste a Gravatar link or upload a photo instead")
                update_profile(athena.db, p.id, by=p.id, org_id=org, avatar_source="gravatar")
            elif source == "gravatar_url":
                if not await set_gravatar_url(p, str(form.get("gravatar_url") or "")):
                    return done(request, "/account/profile?done=photo-unresolved#photo")
            elif source == "upload":
                upload = form.get("photo")
                data = await upload.read(MAX_PHOTO_BYTES + 1) if upload is not None and not isinstance(upload, str) else b""
                if data:
                    update_profile(athena.db, p.id, by=p.id, org_id=org, avatar_path=store_photo(p.id, data), avatar_source="upload")
                elif get_profile(athena.db, p.id).avatar_path:
                    update_profile(athena.db, p.id, by=p.id, org_id=org, avatar_source="upload")
                else:
                    raise ProfileError("choose a photo to upload")
            elif source == "initials":
                update_profile(athena.db, p.id, by=p.id, org_id=org, avatar_source="initials")
            else:
                raise ProfileError("pick where your photo comes from")
        except ProfileError as e:
            return failed(request, back, str(e))
        return done(request, "/account/profile?done=photo#photo", message="Photo saved")

    @app.get("/account/avatar/{user_id}", include_in_schema=False)
    async def avatar_file(user_id: str, request: Request, p: Principal = Depends(require)) -> Response:
        user = user_or_404(user_id)
        rel = Profile.from_dict(user.profile).avatar_path
        path = (data_dir / rel).resolve() if rel else None
        folder = (data_dir / "avatars").resolve()
        if path is None or folder not in path.parents or not path.is_file():
            raise HTTPException(404, "no uploaded photo")
        stat = path.stat()
        etag = '"' + hashlib.sha256(f"{path.name}:{stat.st_size}:{stat.st_mtime_ns}".encode()).hexdigest()[:20] + '"'
        headers = {"ETag": etag, "Cache-Control": "private, no-cache", "X-Content-Type-Options": "nosniff"}
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers=headers)
        return FileResponse(path, media_type=PHOTO_TYPES.get(path.suffix.lstrip("."), "application/octet-stream"), headers=headers)

    # ----- working hours ----------------------------------------------------------------------------------------------------

    def hours_changes(form: dict[str, Any]) -> dict[str, Any]:
        changes: dict[str, Any] = {
            "timezone": form.get("timezone") or "UTC",
            "days": [d for d in form.get("days") or [] if d in WEEKDAYS],
            "hours": {"start": str(form.get("start") or ""), "end": str(form.get("end") or "")},
            "weekends": form.get("weekends") in ("on", "true", "1", True),
        }
        if not changes["days"]:
            raise ProfileError("pick at least one working day")
        if changes["weekends"]:
            changes["weekend_days"] = [d for d in form.get("weekend_days") or [] if d in DAYS[5:]]
            if not changes["weekend_days"]:
                raise ProfileError("pick Saturday, Sunday or both, or turn weekends off")
            changes["weekend_hours"] = {"start": str(form.get("weekend_start") or ""), "end": str(form.get("weekend_end") or "")}
        if form.get("briefing_at"):
            changes["briefing_at"] = str(form["briefing_at"])
        return changes

    @app.get("/account/hours", response_class=HTMLResponse, include_in_schema=False)
    async def hours_page(request: Request, p: Principal = Depends(require)) -> HTMLResponse:
        from .agent import hours_fields  # the same screen as /welcome/hours (templates/_hours_fields.html)

        profile = get_profile(athena.db, p.id)
        return page(request, "profile_hours.html", p, account_tab="hours", timezones=timezone_options(),
                    weekly=weekly_text(profile), member=linked_member(athena, p.id), admins=admin_names(),
                    **hours_fields(athena, profile))

    def welcome_names(form: dict[str, Any]) -> dict[str, Any]:
        """The shared hours screen posts profile.Profile's names (hours.start, weekend_hours.end, briefing_lead); turn them
        into this form's names. A form already in this shape is returned as it is."""
        if "hours.start" not in form:
            return form
        out = {k: v for k, v in form.items() if "." not in k and k != "briefing_lead"}
        out["start"], out["end"] = form.get("hours.start") or "", form.get("hours.end") or ""
        out["weekend_start"], out["weekend_end"] = form.get("weekend_hours.start") or "", form.get("weekend_hours.end") or ""
        try:
            lead = int(str(form.get("briefing_lead") or 15))
        except ValueError:
            lead = 15
        if lead in (0, 15, 30) and re.fullmatch(r"\d{2}:\d{2}", str(out["start"])):
            try:
                out["briefing_at"] = agent_setup.briefing_at(str(out["start"]), lead)
            except ProfileError:
                pass
        return out

    @app.post("/account/hours", include_in_schema=False)
    async def hours_form(request: Request, p: Principal = Depends(require)) -> Response:
        form = welcome_names(await form_of(request, p))
        try:
            profile = update_profile(athena.db, p.id, by=p.id, org_id=org, **hours_changes(form))
        except ProfileError as e:
            return failed(request, "/account/hours", str(e))
        sync_team_member(athena, p.id, profile)
        return done(request, "/account/hours?done=hours", message="Saved", extra={"summary": weekly_text(profile), "line": hours_text(profile)})

    # ----- calendar ----------------------------------------------------------------------------------------------------------

    @app.get("/account/calendar", response_class=HTMLResponse, include_in_schema=False)
    async def calendar_page(request: Request, p: Principal = Depends(require)) -> HTMLResponse:
        profile = get_profile(athena.db, p.id)
        return page(request, "calendar.html", p, account_tab="calendar", profile=profile, admins=admin_names(),
                    **calendar_view(athena, p.id, profile, linked_member(athena, p.id)))

    @app.post("/account/calendar/sources", include_in_schema=False)
    async def calendar_add(request: Request, p: Principal = Depends(require)) -> Response:
        form = await form_of(request, p)
        try:
            src = cal.add_source(athena, p.id, str(form.get("url") or ""), by=p.id, label=str(form.get("label") or ""))
        except cal.CalendarError as e:
            return failed(request, "/account/calendar#connect", str(e))
        got = await cal.refresh(athena, src.id)
        if not got.ok:
            return failed(request, "/account/calendar", f"Connected, but the first read failed: {got.error}")
        return done(request, "/account/calendar?done=connected", message="Connected")

    @app.post("/account/calendar/sources/{source_id}/{verb}", include_in_schema=False)
    async def calendar_source(source_id: str, verb: str, request: Request, p: Principal = Depends(require)) -> Response:
        await form_of(request, p)
        mine = {s.id for s in cal.sources(athena, p.id)}
        if source_id not in mine:
            raise HTTPException(404, "no such calendar")
        if verb == "delete":
            cal.remove_source(athena, p.id, source_id, by=p.id)
            return done(request, "/account/calendar?done=removed", message="Disconnected")
        if verb == "refresh":
            got = await cal.refresh(athena, source_id)
            if not got.ok:
                return failed(request, "/account/calendar", got.error)
            return done(request, "/account/calendar?done=refreshed", message="Read just now")
        raise HTTPException(404)

    @app.post("/account/calendar/settings", include_in_schema=False)
    async def calendar_settings(request: Request, p: Principal = Depends(require)) -> Response:
        form = await form_of(request, p)
        before = cal.prefs(get_profile(athena.db, p.id))
        try:
            after = cal.save_prefs(athena, p.id, by=p.id, remind_minutes=form.get("remind_minutes") or 0,
                                   block_meetings=form.get("block_meetings") == "on", busy_only=form.get("busy_only") == "on")
        except (cal.CalendarError, ValueError) as e:
            return failed(request, "/account/calendar#settings", str(e))
        if after["busy_only"] != before["busy_only"]:
            for src in cal.sources(athena, p.id):  # drop or bring back the details right away
                await cal.refresh(athena, src.id)
        return done(request, "/account/calendar?done=settings#settings", message="Saved")

    @app.get("/api/me/meetings", tags=["me"])
    async def api_meetings(hours: int = 24, p: Principal = Depends(require)) -> list[dict[str, Any]]:
        return cal.upcoming(athena, p.id, hours=max(1, min(hours, 24 * 7)))

    # ----- C3: GET / PUT /api/me/profile -------------------------------------------------------------------------------

    def profile_body(p: Principal) -> dict[str, Any]:
        user = user_or_404(p.id)
        profile = get_profile(athena.db, p.id)
        body = profile.to_dict()
        body.pop("avatar_path", None)
        body["calendar"] = cal.prefs(profile)
        return {"id": user.id, "name": user.name, "email": user.email, "role": user.role, "role_label": ROLE_LABELS.get(user.role, user.role),
                **body, "has_uploaded_photo": bool(profile.avatar_path),
                "avatar_url": avatar_url(user, profile, accounts.settings()), "initials": initials(user.name or user.email or user.id),
                "weekly_hours": _safe_weekly(profile), "on_shift": profile.on_shift(),
                "auto_send_state": {k: v for k, v in auto_send_state(athena, p, profile).items() if k != "names"},
                "calendar_sources": [{"id": s.id, "kind": s.kind, "label": s.label, "address": s.url_hint,
                                      "last_read_at": cal._iso(s.last_ok_at), "error": s.last_error or None, "events": s.event_count}
                                     for s in cal.sources(athena, p.id)]}

    @app.get("/api/me/profile", tags=["me"])
    async def api_profile(p: Principal = Depends(require)) -> dict[str, Any]:
        return profile_body(p)

    @app.put("/api/me/profile", tags=["me"])
    async def api_update_profile(payload: dict[str, Any], p: Principal = Depends(require)) -> dict[str, Any]:
        admin_only = sorted(set(payload) & set(ADMIN_FIELDS))
        if admin_only:
            raise HTTPException(403, f"only an admin can change {', '.join(admin_only)} (Settings → People)")
        unknown = sorted(set(payload) - set(SELF_FIELDS))
        if unknown:
            raise HTTPException(422, f"you can't change {', '.join(unknown)} here")
        changes = dict(payload)
        try:
            if "name" in changes:
                name = str(changes.pop("name") or "").strip()
                if not name:
                    raise ProfileError("your name can't be empty")
                accounts.update(p.id, by=p.id, name=name)
            if "auto_send" in changes:
                save_auto_send(p, str(changes.pop("auto_send")))
            if "calendar" in changes:
                prefs = changes.pop("calendar")
                if not isinstance(prefs, dict):
                    raise ProfileError("calendar must be a mapping")
                cal.save_prefs(athena, p.id, by=p.id, **{k: v for k, v in prefs.items() if k in ("remind_minutes", "block_meetings", "busy_only")})
            if "notify" in changes:
                notify = changes.pop("notify")
                if not isinstance(notify, dict) or notify.get("level", "important") not in {k for k, _, _ in NOTIFY}:
                    raise ProfileError("notify.level is all, important or briefing")
                merged = {**(get_profile(athena.db, p.id).notify or {}), **notify}
                profile = update_profile(athena.db, p.id, by=p.id, org_id=org, notify=merged)
                sync_team_member(athena, p.id, profile, notify_level=merged.get("level"))
            url = changes.pop("gravatar_url", None)
            source = changes.get("avatar_source")
            if source == "upload" and not get_profile(athena.db, p.id).avatar_path:
                raise ProfileError("upload a photo first (Your profile → Photo)")
            if source == "gravatar" and not accounts.settings().gravatar_lookup:
                raise ProfileError("your admin turned off Gravatar lookups")
            if url is not None:
                if str(url).strip():
                    await set_gravatar_url(p, str(url))
                    changes.setdefault("avatar_source", "gravatar_url")
                else:
                    update_profile(athena.db, p.id, by=p.id, org_id=org, gravatar_url="", gravatar_hash="")
            if changes:
                profile = update_profile(athena.db, p.id, by=p.id, org_id=org, **changes)
                if {"timezone", "days", "hours", "weekends", "weekend_days", "briefing_at"} & set(changes):
                    sync_team_member(athena, p.id, profile)
        except (ProfileError, AccountError, cal.CalendarError, TypeError, ValueError) as e:
            raise HTTPException(422, str(e)) from None
        return profile_body(p)


def _safe_weekly(profile: Profile) -> float | None:
    try:
        return profile.weekly_hours()
    except ProfileError:
        return None


# ----- the calendar page's view -----------------------------------------------------------------------------------------------


def calendar_view(athena: Athena, user_id: str, profile: Profile, member: TeamMember | None) -> dict[str, Any]:
    """Today's timeline, the next reminder and the week's counts, all from stored events (never fetched here)."""
    tz = profile.zone()
    at = now()
    local_now = at.replace(tzinfo=ZoneInfo("UTC")).astimezone(tz)
    today = local_now.date()
    day_start, day_end = cal.day_bounds(today, tz)
    todays = [e for e in cal.events(athena, user_id, day_start, day_end)]
    week = cal.events(athena, user_id, at, at + timedelta(days=cal.WINDOW_DAYS))
    prefs = cal.prefs(profile)
    sources = cal.sources(athena, user_id)

    def local(t: datetime) -> datetime:
        return t.replace(tzinfo=ZoneInfo("UTC")).astimezone(tz)

    def minute(t: datetime) -> int:
        lt = local(t)
        if lt.date() < today:
            return 0
        if lt.date() > today:
            return 24 * 60
        return lt.hour * 60 + lt.minute

    def hm(m: int) -> str:
        return f"{m // 60:02d}:{m % 60:02d}"

    working = DAYS[today.weekday()] in (profile.days if today.weekday() < 5 else (profile.weekend_days if profile.weekends else []))
    hours = profile.hours if today.weekday() < 5 else profile.weekend_hours
    s_min = int(hours.start[:2]) * 60 + int(hours.start[3:])
    e_min = int(hours.end[:2]) * 60 + int(hours.end[3:])
    if e_min <= s_min:  # an overnight shift: show the day from its start
        e_min = 24 * 60
    spans = [(minute(e.start_at), minute(e.end_at), e) for e in todays]
    lo = min([s_min if working else 8 * 60] + [a for a, _, _ in spans])
    hi = max([e_min if working else 18 * 60] + [b for _, b, _ in spans])
    lo, hi = (lo // 60) * 60, min(24 * 60, -(-hi // 60) * 60)
    span = max(60, hi - lo)

    def pct(m: int) -> float:
        return round((m - lo) / span * 100, 3)

    blocks = []
    for a, b, e in spans:
        blocks.append({"kind": "meet" if e.busy else "free", "title": e.title, "range": f"{hm(a)}–{hm(b)}",
                       "via": e.booked_via or e.via or "", "top": pct(a), "height": max(2.5, pct(b) - pct(a)), "blocked": prefs["block_meetings"] and e.busy})
    focus = []
    if working:
        cursor = s_min
        for a, b, e in sorted(spans, key=lambda x: x[0]):
            if not e.busy:
                continue
            if a - cursor >= 30 and a > s_min:
                focus.append((max(cursor, s_min), min(a, e_min)))
            cursor = max(cursor, b)
        if e_min - cursor >= 30:
            focus.append((cursor, e_min))
    focus_blocks = [{"range": f"{hm(a)}–{hm(b)}", "top": pct(a), "height": pct(b) - pct(a)} for a, b in focus if b > a]
    meetings = [x for x in spans if x[2].busy]
    meet_min = sum(max(0, b - a) for a, b, _ in meetings)
    focus_min = sum(b - a for a, b in focus)

    def dur(m: int) -> str:
        h, r = divmod(m, 60)
        return f"{h} h {r} min" if h and r else (f"{h} h" if h else f"{r} min")

    if not sources:
        summary = "No calendar connected yet. Focus time comes from your working hours."
    elif not meetings:
        summary = "No meetings today" + (f" · {dur(focus_min)} of focus time" if focus_min else "")
    else:
        summary = (f"{len(meetings)} meeting{'s' if len(meetings) != 1 else ''} · {dur(meet_min)}"
                   f"{' blocked' if prefs['block_meetings'] else ', not blocked'}" + (f" · {dur(focus_min)} of focus time" if focus_min else ""))
    remind_line = None
    if prefs["remind_minutes"]:
        nxt = next((e for e in week if e.busy and e.start_at - timedelta(minutes=prefs["remind_minutes"]) >= at), None)
        if nxt is not None and today == local(nxt.start_at).date():
            remind_line = {"top": pct(minute(nxt.start_at - timedelta(minutes=prefs["remind_minutes"]))),
                           "label": f"{hm(minute(nxt.start_at - timedelta(minutes=prefs['remind_minutes'])))} · Athena reminds you"}
    else:
        nxt = None
    preview = None
    if nxt is not None:
        when = nxt.start_at - timedelta(minutes=prefs["remind_minutes"])
        preview = {"at": local(when).strftime("%a %d %b, %H:%M"), "text": cal.reminder_text(nxt, profile, when),
                   "headline": f"Meeting in {prefs['remind_minutes']} minutes", "join": nxt.join_url, "via": nxt.via, "title": nxt.title,
                   "range": f"{local(nxt.start_at):%H:%M}–{local(nxt.end_at):%H:%M}", "booked_via": nxt.booked_via}
    vias: dict[str, int] = {}
    for e in week:
        if e.via:
            vias[e.via] = vias.get(e.via, 0) + 1
    tidycal = sum(1 for e in week if e.booked_via == "TidyCal")
    return {"sources": sources, "prefs": prefs, "member": member, "today": f"{local_now:%A}, {local_now.day} {local_now:%B}",
            "shift": f"{hours.start}–{hours.end}" if working else "Not a working day",
            "hour_marks": [{"label": hm(m), "top": pct(m)} for m in range(lo, hi + 1, 60)],
            "blocks": blocks, "focus": focus_blocks, "summary": summary, "remind_line": remind_line, "preview": preview,
            "vias": sorted(vias.items(), key=lambda kv: -kv[1]), "tidycal_week": tidycal, "week_count": len([e for e in week if e.busy]),
            "has_google": any(s.kind == "google" for s in sources), "remind_choices": cal.REMIND_CHOICES,
            "read_ago": {s.id: ago(s.last_ok_at) for s in sources},
            "now_top": pct(minute(at)) if lo <= minute(at) <= hi else None}
