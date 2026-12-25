"""Settings → People (designs AdminPeople and AdminInvite): invite people, see everyone, change anyone's access.

Admins and Leads (auth.require_admin); Viewers see it all read-only. A Lead never changes an Admin: an Admin's row and
page are read-only to them and "Admin" isn't in their role pickers (accounts.Accounts.check_actor refuses it anyway).
Installed by web/auth.py when `features: {accounts: true}` is on. The routes keep their old addresses
(`/settings/users…`) so links and the nav stay put:
- GET  /settings/users                 everyone, with filters (all, admins, needs a password, disabled) and search
- GET  /settings/users/{id}            the same list with one person's access open beside it
- GET  /settings/users/invite          invite one or many people (`/settings/users/new` goes here too)
- POST /settings/users/invite          review the pasted emails, or create the accounts and show each temporary
                                       password once, with the sign-in link and the password copied separately
- POST /settings/users/{id}/projects|auto-send|reset-password|reset-2fa|disable|enable|sign-out, and POST
  /settings/users/{id} for name, title, email and chat ids. Each change saves at once and is recorded in the audit log.
  The page's script posts the switches as you click (`X-Requested-With: fetch` gets JSON back); the text cards have
  their own Save buttons.
- Role changes (promote, demote, change) and the confirmations for disabling, resetting a password, signing someone out
  everywhere and turning off two-factor: web/people_roles.py (GET shows the confirmation, POST saves).
- C4: POST /api/users/{id}/projects {product_ids}, POST /api/users/{id}/inboxes {connectors},
      PUT /api/users/{id}/auto-send-permission {permitted}, and GET /api/users/{id}/access to read them back.

Access model (access.py, round 8): Admins, Leads and Viewers see every product. An Admin or Lead gives each Engineer
products directly; teams are a shortcut and an Engineer works the union. Inside their products an Engineer may be
narrowed to some inboxes (connectors); none recorded means every inbox of their products. Per-product approval levels
are `product_levels` rows, never above the role's cap (Engineers and Leads). All of it is recorded without
`team_scope`, and narrows what people see once `team_scope` is on.
There is no self-service password reset anywhere: only an Admin or Lead makes a new temporary password, here.
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlencode, urlparse
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy import select

from .. import access as access_mod
from .. import permissions
from ..access import Access
from ..accounts import ROLE_LABELS, ROLE_MAX_LEVEL, AccountError, NotAllowed, effective_level, normalize_email, role_label, user_row
from ..connector_store import is_secret
from ..db import AuditEvent, now
from ..db_access import ProductLevel, TeamProduct, TeamUser
from ..freescout_people import available as fs_available
from ..identity import ROLES, SEE_ALL_ROLES, Principal, normalize_role, read_only
from ..products import auto_send_mode
from ..profile import AUTO_SEND, ProfileError, get_profile, update_profile
from . import forms, people_roles
from .hours import person_hours

if TYPE_CHECKING:
    from ..db_accounts import User
    from ..runtime import Athena
    from .auth import WebAuth

# ----- words -----------------------------------------------------------------------------------------------------

ROLE_ORDER = ROLES  # People: most power first (admin, lead, engineer, viewer)
INVITE_ROLE_ORDER = ("engineer", "lead", "viewer", "admin")  # Invite: the usual first
# The words below stand while a role keeps its default permissions; a role an Admin changed in Settings →
# Roles & permissions is described from its permissions instead (permissions.RoleWords).
ROLE_HINTS = permissions.RoleWords(
    {"admin": "all access, up to L5", "lead": "all access but Admins, up to L4", "engineer": "their products, up to L3",
     "viewer": "sees everything, changes nothing"},
    lambda r: ("every product" if permissions.allows(r, "see_all") else "their products")
    + (", changes nothing" if read_only(r) else f", up to L{permissions.cap(r)}" if permissions.cap(r) else ", never approves"))
INVITE_NOTES = permissions.RoleWords({
    "engineer": "Works only the products and inboxes you tick, and approves up to L3 there: one customer reply at a "
                "time. Looks after those products too: knowledge, goals, routines and settings. You can "
                "lower it per product later in People.",
    "lead": "Has all access: every product and inbox, People and Settings, and approves up to L4. Can’t change an "
            "Admin’s account or make anyone an Admin.",
    "viewer": "Sees everything an Admin sees, every product, People and Settings, but can’t change anything. Never "
              "approves.",
    "admin": "Has all access: every product and inbox, People and Settings, and approves up to L5. Give this role "
             "sparingly.",
})
ROLE_NOTES = permissions.RoleWords({
    "admin": "Has all access. Approves up to L5 on every product.",
    "lead": "Has all access, but can’t override an Admin. Approves up to L4 on every product.",
    "viewer": "Never approves. Sees everything an Admin sees but can’t change anything.",
}, lambda r: None if permissions.cap(r) else permissions.summary(r))  # None: "Approves up to L…" (person_view)
LEVEL_MEANS = ("reading only", "notes and drafts", "templated acks, tickets and team notices", "each customer reply",
               "restarts and production config", "deletes and credential rotation, with a second reviewer")
AUTO_SEND_WORDS = {"off": "Off", "routine": "Routine replies only", "all": "All my customer replies"}
PROJECT_AUTO_WORDS = {"off": "none", "routine": "routine replies", "all": "all replies"}
INBOX_ROLES = permissions.RolesWith("see_all", holding=False)  # roles given products and inboxes (the others see every one)
GRID_ROLES = INBOX_ROLES  # roles whose products and inboxes are picked while inviting
SEE_ALL_WORDS = permissions.RoleWords(
    {"admin": "Admins see every product and inbox", "lead": "Leads see every product and inbox",
     "viewer": "Viewers see every product and inbox, read-only"},
    lambda r: (f"{r.capitalize()}s see every product and inbox" + (", read-only" if read_only(r) else ""))
    if permissions.allows(r, "see_all") else None)
FILTERS = (("all", "All"), ("admins", "Admins"), ("needs", "Needs a password"), ("disabled", "Disabled"))
NEEDS = frozenset({"invited", "must_change", "expired", "no_password"})

# Customer inboxes: connector types whose cases people work. type -> (label, brand tile slug)
INBOX_TYPES = {"crisp": ("Crisp chat", "crisp"), "freescout": ("FreeScout", "freescout"),
               "freescout_mcp": ("FreeScout", "freescout"), "chatwoot": ("Chatwoot", "chatwoot"),
               "email": ("Email", "email"), "marketplace": ("Marketplace", "wordpress")}
_PLACE_KEYS = ("base_url", "url", "api_url", "site_url", "website", "domain", "imap_host", "host")
_SPLIT = re.compile(r"[\s,;]+")
_EMAIL = re.compile(r"^[^@\s]{1,64}@[a-z0-9-]+(\.[a-z0-9-]+)+$")
HISTORY_ACTIONS = ("user.created", "user.updated", "user.password_reset", "user.password_changed", "user.totp_enabled",
                   "user.totp_disabled", "user.teams_set", "user.auto_send_permission", "access.user_projects_set",
                   "access.user_inboxes_set", "access.product_level_set", "user.signed_out", "profile.updated")


def wants_json(request: Request) -> bool:
    """The page script posts each change with `X-Requested-With: fetch` and wants a small JSON answer back."""
    return request.headers.get("x-requested-with", "").lower() == "fetch"


# ----- inboxes ---------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Inbox:
    name: str  # the connector's name: what inbox_members stores
    type: str
    label: str
    brand: str
    detail: str
    product_id: str | None


def inbox_catalog(athena: Athena) -> list[Inbox]:
    """Every customer inbox Athena works (running connectors and ones kept in the database), with its project: the
    connector's `product_id` (Settings → Connectors) or a `product:` setting naming one in athena.yaml."""
    products = athena.products.all()
    keys: dict[str, str] = {}
    for p in products:
        for k in (p.id, p.slug, (p.name or "").lower()):
            if k:
                keys[k] = p.id
    stored: dict[str, Any] = {}
    store = getattr(athena, "connector_store", None)
    if store is not None:
        try:
            stored = {c.record.name: c.record for c in store.all()}
        except Exception:  # an unreadable store must not take the People page down
            stored = {}

    def product_of(name: str, settings: dict[str, Any]) -> str | None:
        rec = stored.get(name)
        if rec is not None and rec.product_id:
            return rec.product_id
        value = str(settings.get("product") or "").strip()
        return keys.get(value) or keys.get(value.lower()) or keys.get(re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-"))

    def make(name: str, ctype: str, settings: dict[str, Any]) -> Inbox:
        label, brand = INBOX_TYPES[ctype]
        place = ""
        for key in _PLACE_KEYS:
            value = settings.get(key)
            if isinstance(value, str) and value.strip() and not is_secret(key, ctype):
                place = urlparse(value).netloc or value.strip()
                break
        mailbox = settings.get("mailbox") or settings.get("mailbox_id")
        bits = [b for b in (place, f"mailbox {mailbox}" if mailbox else "", name) if b]
        return Inbox(name, ctype, label, brand, " · ".join(dict.fromkeys(bits)), product_of(name, settings))

    out: dict[str, Inbox] = {}
    for c in athena.connectors.all():
        if c.type in INBOX_TYPES and c.name not in out:
            out[c.name] = make(c.name, c.type, dict(getattr(c, "settings", {}) or {}))
    for name, rec in stored.items():
        if rec.type in INBOX_TYPES and name not in out:
            out[name] = make(name, rec.type, dict(rec.settings or {}))
    return sorted(out.values(), key=lambda i: (i.product_id or "~", i.label, i.name))


def inbox_selection(projects: set[str], checked: list[str], catalog: list[Inbox]) -> list[str]:
    """What to store for a person's inboxes: [] (every inbox of their projects) when every inbox that could reach them
    is ticked, else exactly the ticked ones. Inboxes of projects they don't work are dropped, and a project they work
    with none of its inboxes ticked counts as all of them (ticking a project means working it)."""
    reachable = {i.name for i in catalog if i.product_id in projects or i.product_id is None}
    ticked = {c for c in checked if c in reachable}
    for pid in projects:
        its = {i.name for i in catalog if i.product_id == pid}
        if its and not its & ticked:
            ticked |= its
    return [] if ticked >= reachable else sorted(ticked)


def working_inboxes(athena: Athena, user_id: str) -> list[Inbox]:
    """The inboxes a person works, for other screens ("Sam: Klasio, 2 inboxes"): the ones recorded for them, or, when
    none are (meaning every inbox), every inbox of their projects, their own and their teams'."""
    with athena.db.session() as s:
        teams = select(TeamUser.team_id).where(TeamUser.user_id == user_id)
        projects = set(access_mod.user_projects(athena.db, user_id)) | set(
            s.scalars(select(TeamProduct.product_id).where(TeamProduct.team_id.in_(teams))))
    recorded = set(access_mod.user_inboxes(athena.db, user_id))
    catalog = inbox_catalog(athena)
    if recorded:
        return [i for i in catalog if i.name in recorded]
    return [i for i in catalog if i.product_id in projects]


# ----- small helpers ---------------------------------------------------------------------------------------------


def first_name(user: Any) -> str:
    name = (getattr(user, "name", "") or "").strip()
    if name:
        return name.split()[0]
    email = getattr(user, "email", "") or ""
    return (email.split("@")[0] or getattr(user, "id", "") or "they").split(".")[0].capitalize()


def name_from_email(email: str) -> str:
    """A first guess at someone's name from their address (priya.das@ → Priya Das); the Admin can change it."""
    local = email.split("@")[0].split("+")[0]
    parts = [p for p in re.split(r"[._-]+", local) if p and not p.isdigit()]
    return " ".join(p.capitalize() for p in parts[:3])


def article(word: str) -> str:
    return "an" if word[:1].upper() in "AEIOU" else "a"


def plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def join_names(names: list[str]) -> str:
    if len(names) <= 2:
        return " and ".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt


def when(dt: datetime | None, zone: ZoneInfo, at: datetime | None = None) -> str:
    """'just now', 'today, 08:12', 'yesterday, 17:05', 'Nov 12, 16:30', or 'Mar 3, 2025' in the viewer's time zone."""
    if dt is None:
        return ""
    at = _utc(at or now())
    dt = _utc(dt)
    if timedelta(0) <= at - dt < timedelta(minutes=2):
        return "just now"
    local, today = dt.astimezone(zone), at.astimezone(zone).date()
    clock = local.strftime("%H:%M")
    if local.date() == today:
        return f"today, {clock}"
    if local.date() == today - timedelta(days=1):
        return f"yesterday, {clock}"
    if local.year == today.year:
        return f"{local.strftime('%b')} {local.day}, {clock}"
    return f"{local.strftime('%b')} {local.day}, {local.year}"


def day(dt: datetime | None, zone: ZoneInfo, at: datetime | None = None) -> str:
    if dt is None:
        return ""
    local, today = _utc(dt).astimezone(zone), _utc(at or now()).astimezone(zone).date()
    if local.date() == today:
        return f"today at {local.strftime('%H:%M')}"
    return f"{local.strftime('%b')} {local.day}" + ("" if local.year == today.year else f", {local.year}")


def stamp(dt: datetime, zone: ZoneInfo) -> str:
    """'Nov 18, 10:42' in the viewer's time zone."""
    local = _utc(dt).astimezone(zone)
    return f"{local.strftime('%b')} {local.day}, {local.strftime('%H:%M')}"


def span(td: timedelta) -> str:
    """A rough length of time: 'under an hour', '5 hours', '3 days'."""
    hours = td.total_seconds() / 3600
    if hours < 1:
        return "under an hour"
    if hours < 48:
        return plural(int(hours), "hour")
    return plural(int(hours // 24), "day")


# ----- one person, as the pages show them ------------------------------------------------------------------------


class People:
    """Reads and changes people's access for the pages and the API. Every change goes through accounts, access or
    profile, which write the audit log."""

    def __init__(self, athena: Athena):
        self.athena = athena
        self.accounts = athena.accounts
        assert self.accounts is not None
        self.db = athena.db
        self.org = athena.config.organization_id
        # The Access service, with or without team_scope: assignments are recorded either way.
        self.access = athena.access or Access(athena.db, self.org, self.accounts, lambda: athena.connectors.all())

    @property
    def enforced(self) -> bool:
        """Whether projects, inboxes and per-project levels narrow what people see (features.team_scope)."""
        return self.athena.access is not None

    def user(self, user_id: str) -> User:
        u = self.accounts.get(user_id)
        if u is None:
            raise HTTPException(404, "no such account")
        return u

    def zone(self, viewer: Principal) -> ZoneInfo:
        try:
            return get_profile(self.db, viewer.id).zone()
        except Exception:
            return ZoneInfo("UTC")

    def open_sessions(self, user_id: str) -> int:
        """How many sessions this account has that haven't ended or been signed out."""
        from sqlalchemy import func

        from ..db_accounts import UserSession

        with self.db.session() as s:
            return s.scalar(select(func.count()).select_from(UserSession).where(
                UserSession.user_id == user_id, UserSession.revoked_at.is_(None), UserSession.expires_at > now())) or 0

    # --- status ---

    def status(self, u: User, settings: Any) -> dict[str, str]:
        if u.disabled:
            return {"key": "disabled", "label": "Disabled", "tone": "muted"}
        if not u.password_hash:
            return {"key": "no_password", "label": "No password yet", "tone": "warn"}
        if u.must_change_password:
            if self.accounts.temp_password_expired(u, settings):
                return {"key": "expired", "label": "Password expired", "tone": "bad"}
            if u.last_login_at is None:
                return {"key": "invited", "label": "Invited", "tone": "info"}
            return {"key": "must_change", "label": "Must change password", "tone": "warn"}
        return {"key": "active", "label": "Active", "tone": "ok"}

    # --- projects, levels and inboxes ---

    def team_projects(self, user_id: str) -> dict[str, list[str]]:
        """project id -> names of the teams that give it to this person."""
        out: dict[str, list[str]] = {}
        for t in self.access.teams_of(user_id):
            for pid in self.access.team_products(t.id):
                out.setdefault(pid, []).append(t.name or t.slug)
        return out

    def levels(self, user_id: str) -> tuple[dict[str, int], dict[str, int]]:
        """(this person's own per-project levels, the highest of their teams' per-project levels)."""
        team_ids = {t.id for t in self.access.teams_of(user_id)}
        own: dict[str, int] = {}
        teams: dict[str, int] = {}
        with self.db.session() as s:
            subjects = [f"user:{user_id}", *(f"team:{t}" for t in team_ids)]
            for r in s.scalars(select(ProductLevel).where(ProductLevel.subject.in_(subjects))):
                if r.subject.startswith("user:"):
                    own[r.product_id] = r.max_level
                else:
                    teams[r.product_id] = max(teams.get(r.product_id, 0), r.max_level)
        return own, teams

    def level_on(self, u: User, product_id: str, own: dict[str, int], teams: dict[str, int]) -> tuple[int, str]:
        cap = ROLE_MAX_LEVEL.get(normalize_role(u.role), 0)
        if product_id in own:
            return min(cap, own[product_id]), "own"
        if product_id in teams:
            return min(cap, teams[product_id]), "team"
        return effective_level(u.role, u.max_level), "account"

    def project_ids(self, user_id: str) -> set[str]:
        return set(access_mod.user_projects(self.db, user_id)) | set(self.team_projects(user_id))

    def chips(self, u: User, names: dict[str, str]) -> list[str]:
        if normalize_role(u.role) in SEE_ALL_ROLES:
            return ["Every product"]
        mine = [names[p] for p in sorted(self.project_ids(u.id), key=lambda x: names.get(x, x).lower()) if p in names]
        return mine or ["No products"]

    def projects_view(self, u: User, catalog: list[Inbox]) -> dict[str, Any]:
        """The drawer's "Products and inboxes": one block per product with its switch, level and inboxes. Only an
        Engineer is given products; a Lead sees every product, so their blocks only lower the approval level on one."""
        role, first = normalize_role(u.role), first_name(u)
        cap = ROLE_MAX_LEVEL.get(role, 0)
        levels_only = role in SEE_ALL_ROLES
        direct = set(access_mod.user_projects(self.db, u.id))
        via = self.team_projects(u.id)
        stored = set(access_mod.user_inboxes(self.db, u.id))
        own, teams = self.levels(u.id)
        show_inboxes = role in INBOX_ROLES
        blocks, n_proj, n_inbox = [], 0, 0
        for p in self.athena.products.all():
            name = p.name or p.slug
            on = levels_only or p.id in direct or p.id in via
            level, source = self.level_on(u, p.id, own, teams)
            inboxes = [{"name": i.name, "label": i.label, "detail": i.detail, "brand": i.brand,
                        "checked": not stored or i.name in stored} for i in catalog if i.product_id == p.id]
            n_on = sum(1 for i in inboxes if i["checked"])
            if on:
                n_proj += 1
                n_inbox += n_on if show_inboxes else 0
            if not on:
                summary = f"No access. {name} doesn’t appear for {first}."
            elif levels_only:
                summary = f"Every inbox · up to L{level}" if cap else "Every inbox · read-only"
            elif not inboxes:
                summary = "No inboxes connected yet" + (f" · up to L{level}" if cap else " · read-only")
            else:
                summary = f"{n_on} of {plural(len(inboxes), 'inbox', 'inboxes')}" + (f" · up to L{level}" if cap else " · read-only")
            if on and not levels_only and p.id not in direct:
                summary += f" · through {join_names(via[p.id])}"
            if level >= cap:
                means = f"Approves {LEVEL_MEANS[level]}, the most {article(ROLE_LABELS[role])} {ROLE_LABELS[role]} can."
            else:
                means = f"Approves {LEVEL_MEANS[level]}. Anything above waits for someone cleared for it."
            if source == "team":
                means += " Set by their team; pick a level to give them their own."
            note = {"viewer": f"Viewers never approve. {first} can read the work in these inboxes but not change it."
                    }.get(role, "")
            blocks.append({"id": p.id, "name": name, "product": p, "on": on, "direct": levels_only or p.id in direct,
                           "via": [] if levels_only else via.get(p.id, []), "level": level, "source": source, "cap": cap,
                           "means": means,
                           "note": note, "summary": summary, "inboxes": inboxes if show_inboxes else [],
                           "auto_send": auto_send_mode(p.settings)})
        other = [{"name": i.name, "label": i.label, "detail": i.detail, "brand": i.brand,
                  "checked": not stored or i.name in stored} for i in catalog if i.product_id is None] if show_inboxes else []
        summary = "Every product" if levels_only else \
            plural(n_proj, "product") + ("" if not show_inboxes else " · " + plural(n_inbox, "inbox", "inboxes"))
        return {"blocks": blocks, "other": other, "summary": summary, "show_inboxes": show_inboxes, "cap": cap,
                "restricted": bool(stored), "levels_only": levels_only}

    def save_projects(self, u: User, chosen: list[str], ticked: list[str], levels: dict[str, str], *, by: str) -> list[str]:
        """Apply the drawer's products form; only what changed is written (and audited). Returns what changed. A Lead
        sees every product, so for them only the per-product levels are read."""
        changed: list[str] = []
        writes: list[Callable[[], None]] = []  # everything is checked first, so a refused part writes nothing
        role = normalize_role(u.role)
        known = {p.id for p in self.athena.products.all()}
        if role in SEE_ALL_ROLES:
            chosen = sorted(known)
            projects = set(known)
        else:
            chosen = sorted({c for c in chosen if c})
            missing = [c for c in chosen if c not in known]
            if missing:
                raise AccountError(f"no such product: {', '.join(missing)}")
            if chosen != access_mod.user_projects(self.db, u.id):
                self.access.set_user_projects(u.id, chosen, by=by, dry_run=True)
                writes.append(lambda: self.access.set_user_projects(u.id, chosen, by=by))
                changed.append("projects")
            projects = set(chosen) | set(self.team_projects(u.id))
        if role in INBOX_ROLES:
            catalog = inbox_catalog(self.athena)
            wanted = inbox_selection(projects, ticked, catalog)
            stored = access_mod.user_inboxes(self.db, u.id)
            if not wanted and not stored and "projects" not in changed:
                pass  # every inbox, ticked as the drawer showed it: unchanged, so nobody narrowed rewrites it as a list
            elif not wanted and self.access.narrowed_inboxes(by):  # "every inbox" is wider than someone narrowed: say which
                wanted = sorted(i.name for i in catalog if i.product_id in projects or i.product_id is None)
            if wanted != stored:
                self.access.set_user_inboxes(u.id, wanted, by=by, dry_run=True)
                writes.append(lambda: self.access.set_user_inboxes(u.id, wanted, by=by))
                changed.append("inboxes")
        cap = ROLE_MAX_LEVEL.get(role, 0)
        if cap:
            own, teams = self.levels(u.id)
            for pid in sorted(projects):
                raw = (levels.get(pid) or "").strip()
                if not raw:
                    continue
                try:
                    level = int(raw)
                except ValueError:
                    raise AccountError("levels go from L0 to L5") from None
                if not 0 <= level <= cap:
                    raise AccountError(f"{article(ROLE_LABELS[role]).capitalize()} {ROLE_LABELS[role]} can approve up to L{cap}")
                if level != self.level_on(u, pid, own, teams)[0]:
                    self.access.set_level(pid, max_level=level, by=by, user_id=u.id, dry_run=True)
                    writes.append(lambda pid=pid, level=level: self.access.set_level(pid, max_level=level, by=by, user_id=u.id))
                    changed.append(f"level:{pid}")
        with self.db.transaction():
            for write in writes:
                write()
        return changed

    # --- the drawer ---

    def password_view(self, u: User, settings: Any, zone: ZoneInfo, names: dict[str, str]) -> dict[str, Any]:
        first = first_name(u)
        if not u.password_hash:
            return {"text": "No password yet. Make a temporary one so they can sign in.", "label": "Set a temporary password",
                    "expired": False}
        age = self.accounts.temp_password_age(u)
        if age is not None:
            maker = self.last_actor(u.id, "user.password_reset") or u.created_by
            who = names.get(maker, "") if maker and maker != u.id else ""
            hours = settings.temp_password_hours
            left = timedelta(hours=hours) - age
            made = f"made {span(age)} ago" + (f" by {who}" if who else "")
            if left <= timedelta(0):
                return {"text": f"Temporary, {made}. It expired {span(-left)} ago: make a new one.", "label": "Make a new one",
                        "expired": True}
            return {"text": f"Temporary, {made}. Works for {span(left)} more if unused.", "label": "Reset again", "expired": False}
        changed = u.password_changed_at
        when = day(changed, zone) if changed else ""
        return {"text": f"Chosen by {first}" + ((" " if when.startswith("today") else " on ") + when if when else ""), "label": "Reset password",
                "expired": False}

    def last_actor(self, user_id: str, action: str) -> str | None:
        with self.db.session() as s:
            rows = s.scalars(select(AuditEvent).where(AuditEvent.action == action).order_by(AuditEvent.id.desc()).limit(200))
            for r in rows:
                if (r.detail or {}).get("user_id") == user_id:
                    return r.actor
        return None

    def history(self, u: User, names: dict[str, str], products: dict[str, str], zone: ZoneInfo, limit: int = 12) -> list[dict[str, str]]:
        """This person's recent account and access changes, in words, from the audit log."""
        subject = f"user:{u.id}"
        out: list[dict[str, str]] = []
        with self.db.session() as s:
            rows = list(s.scalars(select(AuditEvent).where(AuditEvent.action.in_(HISTORY_ACTIONS))
                                  .order_by(AuditEvent.id.desc()).limit(600)))
        for r in rows:
            d = r.detail or {}
            if d.get("user_id") != u.id and d.get("subject") != subject:
                continue
            text = self._history_words(r.action, d, u, products)
            if text and r.actor == u.id:  # "Alex demoted themselves from Admin to Lead"
                text = re.sub(r"\bthem\b", "themselves", text)
            if text:
                who = "Athena" if r.actor == "athena" else names.get(r.actor, r.actor)
                out.append({"who": who, "text": text, "when": when(r.created_at, zone)})
            if len(out) >= limit:
                break
        return out

    @staticmethod
    def _history_words(action: str, d: dict[str, Any], u: User, products: dict[str, str]) -> str:
        if action == "user.created":
            return f"created the account as {article(role_label(d.get('role')) or 'person')} " \
                   f"{role_label(d.get('role'))}"
        if action == "user.updated":
            keys = set(d.get("changes") or [])
            if "disabled" in keys and "disabled" in d:
                return "turned the account off" if d["disabled"] else "turned the account back on"
            if "role" in keys and d.get("role") and d.get("from_role") and d["from_role"] != d["role"]:
                way = people_roles.direction(d["from_role"], d["role"])
                verb = {"promote": "promoted", "demote": "demoted"}.get(way, "moved")
                level = d.get("max_level")
                cap = ROLE_MAX_LEVEL.get(d["role"], 0)
                tail = f", approving up to L{level}" if cap and level is not None and level != cap else ""
                return f"{verb} them from {role_label(d['from_role'])} to " \
                       f"{role_label(d['role'])}{tail}"
            if keys & {"role", "max_level"} and d.get("max_level") is not None and d.get("from_level") is not None:
                if d["max_level"] == d["from_level"]:
                    return ""
                return f"set their approval level to L{d['max_level']} (was L{d['from_level']})"
            if "role" in keys and d.get("role"):
                return f"made them {article(role_label(d['role']))} {role_label(d['role'])}"
            words = {"name": "name", "email": "email", "role": "role", "max_level": "approval level", "disabled": "account",
                     "slack_user_id": "Slack id", "mattermost_user_id": "Mattermost id", "telegram_id": "Telegram id",
                     "discord_user_id": "Discord id", "github_login": "GitHub login"}
            return "changed " + join_names([words.get(k, k) for k in sorted(keys)]) if keys else ""
        if action == "user.signed_out":
            return "signed them out everywhere"
        if action == "profile.updated":
            return "changed their title" if "title" in (d.get("changes") or []) else ""
        if action == "user.password_reset":
            return "made a new temporary password"
        if action == "user.password_changed":
            return "chose their own password"
        if action == "user.totp_enabled":
            return "turned on two-factor sign-in"
        if action == "user.totp_disabled":
            return "turned off two-factor sign-in"
        if action == "user.teams_set":
            return "changed their teams"
        if action == "user.auto_send_permission":
            return "allowed Athena to send their replies" if d.get("permitted") else "stopped Athena sending their replies"
        if action == "access.user_projects_set":
            ids = d.get("product_ids") or []
            return "gave them " + join_names([products.get(i, i) for i in ids]) if ids else "took away every product"
        if action == "access.user_inboxes_set":
            conns = d.get("connectors") or []
            return "narrowed their inboxes to " + join_names(conns) if conns else "gave them every inbox of their products"
        if action == "access.product_level_set":
            name = products.get(d.get("product_id", ""), d.get("product_id", ""))
            level = d.get("max_level")
            return f"set their approvals on {name} to L{level}" if level is not None else f"cleared their own level on {name}"
        return ""

    def drawer(self, u: User, viewer: Principal, settings: Any, names: dict[str, str]) -> dict[str, Any]:
        zone = self.zone(viewer)
        catalog = inbox_catalog(self.athena)
        products = {p.id: p.name or p.slug for p in self.athena.products.all()}
        profile = get_profile(self.db, u.id)
        role = normalize_role(u.role)
        cap = ROLE_MAX_LEVEL.get(role, 0)
        first = first_name(u)
        status = self.status(u, settings)
        locked = read_only(viewer) or (u.id != viewer.id and not self.accounts.may_change(viewer.id, u))
        if u.source == "athena.yaml":
            joined = "Copied from athena.yaml"
        elif status["key"] == "invited":
            maker = names.get(u.created_by, "") if u.created_by and u.created_by != u.id else ""
            joined = f"Invited {day(u.created_at, zone)}" + (f" by {maker}" if maker else "")
        else:
            joined = f"Joined {day(u.created_at, zone)}"
        if profile.avatar_source == "upload" and profile.avatar_path:
            photo = "Uploaded photo"
        elif profile.avatar_source == "gravatar_url" and profile.gravatar_url:
            photo = "Photo from a Gravatar link"
        elif profile.avatar_source == "gravatar" and u.email and settings.gravatar_lookup:
            photo = "Photo from Gravatar when there is one, else initials"
        else:
            photo = "Initials"
        can_send = cap > 0 and role != "admin"
        if not can_send:
            auto_note = f"{first} is {article(ROLE_LABELS[role])} {ROLE_LABELS[role]} and never approves customer replies, " \
                        f"so there is nothing for Athena to send."
        elif profile.auto_send_permitted:
            auto_note = f"{first} may turn on “Athena sends my replies” in their own settings. Turn this off and every reply " \
                        f"waits for {first} again."
        else:
            auto_note = f"Off. Every reply Athena drafts for {first} waits for a person, and {first} doesn’t see the option."
        mine = profile.auto_send if profile.auto_send in AUTO_SEND else "off"
        theirs = self.project_ids(u.id)
        allows = [{"name": products[p.id], "mode": PROJECT_AUTO_WORDS[auto_send_mode(p.settings)]}
                  for p in self.athena.products.all() if p.id in theirs]
        teams = None
        if self.enforced:
            mine_t = {t.id for t in self.access.teams_of(u.id)}
            teams = [{"id": t.id, "name": t.name or t.slug, "on": t.id in mine_t} for t in self.access.teams()]
        return {
            "user": user_row(u), "u": u, "first": first, "status": status, "joined": joined, "photo": photo,
            "role": role, "role_label": ROLE_LABELS.get(role, role), "cap": cap, "is_admin": role == "admin",
            "sees_all": role in SEE_ALL_ROLES, "sees_all_words": SEE_ALL_WORDS.get(role, ""),
            "locked": locked, "locked_words": self.locked_words(viewer, u) if locked else "",
            "role_note": ROLE_NOTES.get(role, f"Approves up to L{cap}. You can set a lower level on each product below."),
            "role_options": [(r, ROLE_LABELS[r], ROLE_HINTS[r]) for r in people_roles.picker_for(self, viewer.id)],
            "projects": self.projects_view(u, catalog),
            "auto": {"can": can_send, "permitted": bool(profile.auto_send_permitted) and can_send, "note": auto_note,
                     "mine": mine, "mine_label": AUTO_SEND_WORDS[mine], "choices": AUTO_SEND_WORDS, "allows": allows,
                     "feature": bool(self.athena.config.feature("auto_send")), "cap": profile.daily_send_cap},
            "password": self.password_view(u, settings, zone, names),
            "ai": self.ai_view(u.id),
            "fs": self.fs_view(u.id, role),
            "hours": person_hours(profile),  # their working hours, to read: only they change them (round 6)
            "teams": teams,
            "rolecard": people_roles.role_card(self, u, viewer.id),
            "title": profile.title,
            "sessions": self.open_sessions(u.id),
            "history": self.history(u, names, products, zone),
            "signins": [{**e, "when": when(datetime.fromisoformat(e["created_at"].rstrip("Z")), zone)}
                        for e in self.accounts.login_events(user_id=u.id, limit=8)],
        }

    @staticmethod
    def locked_words(viewer: Principal, u: User) -> str:
        """Why this person's page is read-only to the one looking at it."""
        if read_only(viewer):
            return "You’re a Viewer: you can see everything here, but not change it."
        return f"{first_name(u)} is an Admin. Leads can’t change an Admin’s account, so this is read-only to you."

    def ai_view(self, user_id: str) -> dict[str, Any]:
        """Their own Claude Code or Codex (round 4, ai_connections.py): which they connected and whether it works.
        Never the token: an Admin only sees the state."""
        from .. import ai_connections

        allowed = ai_connections.listed(self.db) or ai_connections.allowed(self.db)  # what an Admin hid isn't suggested
        return {"items": ai_connections.summary(self.db, user_id), "allowed": allowed,
                "allowed_names": " or ".join(ai_connections.PERSONAL_LABELS[x] for x in allowed)}

    def fs_view(self, user_id: str, role: str) -> dict[str, Any] | None:
        """Their own FreeScout (round 5, freescout_people.py): signed in or not, and whether their FreeScout account sees
        the mailboxes of their projects. None when the team's freescout-mcp isn't set up. Never the sign-in."""
        from .. import freescout_people

        if not freescout_people.available(self.athena):
            return None
        return {**freescout_people.summary(self.athena, user_id), "role_ok": role in freescout_people.ROLES}

    # --- the list ---

    def rows(self, viewer: Principal, settings: Any, names: dict[str, str]) -> list[dict[str, Any]]:
        from .. import freescout_people  # each person's own FreeScout: state only (round 5)
        from ..ai_connections import summary as ai_summary  # each person's own AI: state only (round 4)

        fs_on = freescout_people.available(self.athena)

        zone = self.zone(viewer)
        products = {p.id: p.name or p.slug for p in self.athena.products.all()}
        out = []
        admins = [a.id for a in self.accounts.admins()]
        picker = people_roles.picker_for(self, viewer.id)
        for u in self.accounts.list():
            status = self.status(u, settings)
            yaml = self.accounts.yaml_locked(u)
            last = u.role == "admin" and not u.disabled and admins == [u.id]
            # a Viewer changes nobody, and a Lead never an Admin: their rows are read-only
            may = u.id != viewer.id and self.accounts.may_change(viewer.id, u)
            promote = None if (yaml or not may) else people_roles.PROMOTE_TO.get(u.role)
            menu = {"promote": promote if promote in picker else None,
                    "demote": None if (yaml or last or not may) else people_roles.DEMOTE_TO.get(u.role),
                    "disable": may and not u.disabled and not last, "enable": may and u.disabled,
                    "reset": may and bool(u.email), "last": last, "yaml": yaml,
                    # the list's own controls: a role picker and Delete, for everyone but you, athena.yaml reviewers
                    # and the people you may not change
                    "quick": may and not yaml, "delete": may and not yaml and not last}
            menu["promote_label"] = ROLE_LABELS.get(menu["promote"] or "", "")
            menu["demote_label"] = ROLE_LABELS.get(menu["demote"] or "", "")
            last = f"Signed in {when(u.last_login_at, zone)}" if u.last_login_at else "Never signed in"
            age = self.accounts.temp_password_age(u) if u.password_hash else None
            if age is not None:  # every Admin screen shows how old a temporary password is
                left = timedelta(hours=settings.temp_password_hours) - age
                last += f" · password expired {span(-left)} ago" if left <= timedelta(0) else f" · password {span(age)} old"
            out.append({"id": u.id, "name": u.name or u.email or u.id, "email": u.email or "", "user": user_row(u),
                        "role": u.role, "role_label": ROLE_LABELS.get(u.role, u.role), "status": status, "last": last,
                        "chips": self.chips(u, products), "disabled": u.disabled, "yaml": u.source == "athena.yaml",
                        "menu": menu,
                        "ai": [a["name"] + (" ✓" if a["state"] == "connected" else " · problem" if a["state"] == "problem" else "")
                               for a in ai_summary(self.db, u.id) if a["state"] in ("connected", "problem")],
                        "fs": freescout_people.summary(self.athena, u.id) if fs_on else None})
        order = {r: i for i, r in enumerate(ROLE_ORDER)}
        out.sort(key=lambda r: (r["disabled"], order.get(r["role"], 9), r["name"].lower()))
        return out


def filter_rows(rows: list[dict[str, Any]], kind: str, q: str) -> list[dict[str, Any]]:
    q = q.strip().lower()

    def keep(r: dict[str, Any]) -> bool:
        if kind == "admins" and r["role"] != "admin":
            return False
        if kind == "needs" and r["status"]["key"] not in NEEDS:
            return False
        if kind == "disabled" and not r["disabled"]:
            return False
        return not q or q in r["name"].lower() or q in r["email"].lower() or q in r["id"].lower()

    return [r for r in rows if keep(r)]


def filter_counts(rows: list[dict[str, Any]]) -> dict[str, int]:
    return {k: len(filter_rows(rows, k, "")) for k, _ in FILTERS}


# ----- inviting ----------------------------------------------------------------------------------------------------


def parse_emails(text: str) -> list[str]:
    out: list[str] = []
    for raw in _SPLIT.split(text or ""):
        e = normalize_email(raw.strip().strip("<>()[]\"'").removeprefix("mailto:"))
        if e and e not in out:
            out.append(e)
    return out


def invite_people(people: People, form: Any, settings: Any) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """The invite form's people: (valid ones with their role, name, projects and inboxes; skipped ones with why)."""
    kept = [normalize_email(x) for x in form.getlist("person")] + parse_emails(str(form.get("emails") or ""))
    remove = normalize_email(str(form.get("remove") or ""))
    skipped_before = [normalize_email(x) for x in form.getlist("skipped")]
    valid: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    seen: set[str] = set()
    domains = settings.allowed_email_domains
    for e in [*kept, *skipped_before]:
        if not e or e in seen or e == remove:
            continue
        seen.add(e)
        if not _EMAIL.match(e):
            skipped.append({"email": e, "why": f"{e} isn’t an email address, so no account will be made for it."})
        elif not people.accounts.domain_allowed(e, settings):
            skipped.append({"email": e, "why": f"{e} isn’t on an allowed domain ({', '.join(domains)}), so no account will be "
                                               f"made for it. Allowed domains are in Settings → Access."})
        elif people.accounts.by_email(e) is not None:
            skipped.append({"email": e, "why": f"{e} already has an account. Change their access in People."})
        else:
            fresh = f"role:{e}" not in form
            role = normalize_role(str(form.get(f"role:{e}") or "engineer"))
            valid.append({"email": e, "name": str(form.get(f"name:{e}") or "").strip() if not fresh else name_from_email(e),
                          "role": role,
                          "projects": [str(x) for x in form.getlist(f"project:{e}")],
                          "inboxes": [str(x) for x in form.getlist(f"inbox:{e}")], "fresh": fresh})
    return valid, skipped


def invite_cards(people: People, valid: list[dict[str, Any]], catalog: list[Inbox]) -> list[dict[str, Any]]:
    products = people.athena.products.all()
    cards = []
    for i, v in enumerate(valid):
        projects = []
        n_inboxes = 0
        for p in products:
            inboxes = [{"name": ib.name, "label": ib.label, "detail": ib.detail, "brand": ib.brand,
                        "checked": ib.name in v["inboxes"] or (p.id in v["projects"] and v["fresh"])}
                       for ib in catalog if ib.product_id == p.id]
            on = p.id in v["projects"] or any(ib["checked"] for ib in inboxes)
            n_on = sum(1 for ib in inboxes if ib["checked"])
            n_inboxes += n_on
            sub = (f"{n_on} of {plural(len(inboxes), 'inbox', 'inboxes')}" if n_on else "No access") if inboxes else \
                ("Every inbox" if on else "No inboxes connected yet")
            projects.append({"id": p.id, "name": p.name or p.slug, "product": p, "on": on, "inboxes": inboxes, "sub": sub,
                             "all": bool(inboxes) and n_on == len(inboxes)})
        other = [{"name": ib.name, "label": ib.label, "detail": ib.detail, "brand": ib.brand,
                  "checked": v["fresh"] or ib.name in v["inboxes"]} for ib in catalog if ib.product_id is None]
        cards.append({**v, "i": i, "projects": projects, "other": other, "summary": access_summary(v["role"], projects),
                      "grid": v["role"] in GRID_ROLES, "note": INVITE_NOTES[v["role"]], "open": i == 0})
    return cards


def access_summary(role: str, projects: list[dict[str, Any]]) -> str:
    if role not in GRID_ROLES:
        return "Every product"
    got = [p for p in projects if p["on"]]
    n = sum(sum(1 for ib in p["inboxes"] if ib["checked"]) for p in got)
    return join_names([p["name"] for p in got]) + " · " + plural(n, "inbox", "inboxes") if got else "No products yet"


# ----- routes ----------------------------------------------------------------------------------------------------


def install(app: FastAPI, athena: Athena, auth: WebAuth, *, page: Callable[..., HTMLResponse],
            check_csrf: Callable[[Any, str], None]) -> None:
    from .auth import _user_fields

    accounts = athena.accounts
    assert accounts is not None
    people = People(athena)
    admin = auth.require_admin

    def names() -> dict[str, str]:
        return {u.id: (u.name or u.email or u.id) for u in accounts.list()}

    def no_store(response: HTMLResponse) -> HTMLResponse:
        response.headers["Cache-Control"] = "no-store"
        return response

    def signin_url(request: Request) -> str:
        base = (athena.config.web.public_url or str(request.base_url)).rstrip("/")
        return base + "/login"

    form_of = partial(forms.checked, check_csrf=check_csrf)

    def people_page(request: Request, p: Principal, *, user: User | None = None, status: int = 200, **ctx: Any) -> HTMLResponse:
        settings = accounts.settings()
        n = names()
        rows = people.rows(p, settings, n)
        kind = request.query_params.get("show", "all")
        kind = kind if kind in dict(FILTERS) else "all"
        q = request.query_params.get("q", "")
        shown = filter_rows(rows, kind, q)
        d = people.drawer(user, p, settings, n) if user is not None else None
        keep = {k: v for k, v in (("show", "" if kind == "all" else kind), ("q", q)) if v}
        response = page(request, "people.html", p, rows=shown, total=len(rows), counts=filter_counts(rows), filters=FILTERS,
                        show=kind, q=q, qs=("?" + urlencode(keep)) if keep else "", d=d,
                        selected=user.id if user is not None else None, settings=settings, enforced=people.enforced,
                        done=request.query_params.get("done", ""), level_means=LEVEL_MEANS,
                        fs_on=fs_available(athena), read_only=read_only(p),
                        role_choices=[(r, ROLE_LABELS[r], people_roles.ROLE_LINES[r]) for r in people_roles.picker_for(people, p.id)],
                        **ctx)
        response.status_code = status
        return response

    def guard(p: Principal, u: User) -> None:
        """A Viewer changes nobody and a Lead never an Admin (accounts.check_actor): 403 before anything changes. Ask once
        the form is in."""
        if u.id == p.id:
            return
        try:
            accounts.check_actor(p.id, u)
        except NotAllowed as e:
            raise HTTPException(403, str(e)) from None

    def answer(request: Request, user_id: str, done: str = "saved", error: str = "", **extra: Any) -> Response:
        """After a change: JSON for the page script, else back to the person (the shell shows ?error=)."""
        if wants_json(request):
            if error:
                return JSONResponse({"ok": False, "error": error}, status_code=422)
            return JSONResponse({"ok": True, "saved": "Saved", **extra})
        target = f"/settings/users/{quote(user_id)}"
        return RedirectResponse(target + (f"?error={quote(error)}" if error else f"?done={quote(done)}"), status_code=303)

    # --- the list and a person ---

    @app.get("/settings/users", response_class=HTMLResponse, include_in_schema=False)
    async def users_page(request: Request, p: Principal = Depends(admin)) -> HTMLResponse:
        return people_page(request, p)

    # --- inviting (before /settings/users/{user_id}) ---

    def invite_page(request: Request, p: Principal, form: Any = None, *, error: str = "", status: int = 200) -> HTMLResponse:
        settings = accounts.settings()
        valid, skipped = invite_people(people, form, settings) if form is not None else ([], [])
        catalog = inbox_catalog(athena)
        cards = invite_cards(people, valid, catalog)
        allowed = people_roles.picker_for(people, p.id)
        response = page(request, "people_invite.html", p, cards=cards, skipped=skipped, settings=settings, error=error,
                        products=athena.products.all(), read_only=read_only(p),
                        role_options=[(r, ROLE_LABELS[r], ROLE_HINTS[r]) for r in INVITE_ROLE_ORDER if r in allowed],
                        notes=INVITE_NOTES, grid_roles=GRID_ROLES, hours=settings.temp_password_hours)
        response.status_code = status
        return response

    @app.get("/settings/users/new", include_in_schema=False)
    async def new_user_page(p: Principal = Depends(admin)) -> RedirectResponse:
        return RedirectResponse("/settings/users/invite", status_code=303)

    @app.get("/settings/users/invite", response_class=HTMLResponse, include_in_schema=False)
    async def invite_get(request: Request, p: Principal = Depends(admin)) -> HTMLResponse:
        return invite_page(request, p)

    def create_accounts(request: Request, p: Principal, valid: list[dict[str, Any]]) -> HTMLResponse:
        catalog = inbox_catalog(athena)
        made, failed = [], []
        names_of = {x.id: x.name or x.slug for x in athena.products.all()}
        by_inbox = {i.name: i.product_id for i in catalog}
        for v in valid:
            try:
                user, temp = accounts.create(email=v["email"], role=v["role"], name=v["name"], by=p.id, source="console")
            except AccountError as e:
                failed.append({"email": v["email"], "why": str(e)[:1].upper() + str(e)[1:]})
                continue
            projects: list[str] = []
            if v["role"] in GRID_ROLES:
                projects = sorted({x for x in v["projects"] if x in names_of} | {by_inbox[n] for n in v["inboxes"] if by_inbox.get(n)})
                if projects:
                    people.access.set_user_projects(user.id, projects, by=p.id)
                inboxes = inbox_selection(set(projects), v["inboxes"], catalog)
                if inboxes:
                    people.access.set_user_inboxes(user.id, inboxes, by=p.id)
            if v["role"] not in GRID_ROLES:
                reach = "Every product"
            elif projects:
                stored = set(access_mod.user_inboxes(athena.db, user.id))
                n_in = len([i for i in catalog if i.product_id in projects and (not stored or i.name in stored)])
                reach = join_names([names_of[x] for x in projects]) + " · " + plural(n_in, "inbox", "inboxes")
            else:
                reach = "No products yet"
            made.append({"user": user_row(user), "first": first_name(user), "password": temp, "access": reach,
                         "role_label": ROLE_LABELS[user.role]})
        return invited_page(request, p, made, failed)

    def invited_page(request: Request, p: Principal, made: list[dict[str, Any]], failed: list[dict[str, str]]) -> HTMLResponse:
        """Step 2: each temporary password, shown this once (never cached), with the sign-in link copied separately."""
        hours = accounts.settings().temp_password_hours
        response = page(request, "people_invited.html", p, made=made, failed=failed, signin=signin_url(request), hours=hours,
                        expires=stamp(now() + timedelta(hours=hours), people.zone(p)),
                        names=join_names([m["user"]["name"] or m["user"]["email"] for m in made]),
                        roles=", ".join(dict.fromkeys(m["role_label"] for m in made)), me_name=p.name or p.id)
        return no_store(response)

    async def handle_invite(request: Request, p: Principal, form: Any) -> HTMLResponse:
        if form.get("action") != "create":
            return invite_page(request, p, form)
        valid, _ = invite_people(people, form, accounts.settings())
        if not valid:
            domains = accounts.settings().allowed_email_domains
            return invite_page(request, p, form, status=422, error="Paste at least one email" + (
                f" on {' or '.join(domains)}" if domains else "") + " to make an account.")
        return create_accounts(request, p, valid)

    @app.post("/settings/users/invite", response_class=HTMLResponse, include_in_schema=False)
    async def invite_post(request: Request, p: Principal = Depends(admin)) -> HTMLResponse:
        return await handle_invite(request, p, await form_of(request, p))

    @app.post("/settings/users", include_in_schema=False)
    async def create_user_form(request: Request, p: Principal = Depends(admin)) -> Response:
        """One account from a plain form post (email, role, name, level, chat ids): the older single-person form and
        scripts. Shows the same once-only result as the invite flow. Without `email` it is the invite form."""
        form = await form_of(request, p)
        if "email" not in form:
            return await handle_invite(request, p, form)
        fields = {k: v for k, v in form.items() if isinstance(v, str) and k != "token"}
        try:
            user, temp = accounts.create(by=p.id, source="console", **_user_fields(fields))
        except AccountError as e:
            return invite_page(request, p, error=str(e), status=403 if isinstance(e, NotAllowed) else 422)
        made = [{"user": user_row(user), "first": first_name(user), "password": temp, "role_label": ROLE_LABELS[user.role],
                 "access": "No products yet" if user.role in GRID_ROLES else "Every product"}]
        return invited_page(request, p, made, [])

    @app.get("/settings/users/{user_id}", response_class=HTMLResponse, include_in_schema=False)
    async def person_page(user_id: str, request: Request, p: Principal = Depends(admin)) -> HTMLResponse:
        return people_page(request, p, user=people.user(user_id))

    # --- changes to one person (each saves at once) ---

    @app.post("/settings/users/{user_id}", include_in_schema=False)
    async def details_form(user_id: str, request: Request, p: Principal = Depends(admin)) -> Response:
        """Name and title, email, chat ids and GitHub login: each card posts only its own fields. A role or level
        here is ignored: those change through the Role card and its confirmation."""
        form = {k: v for k, v in (await form_of(request, p)).items() if isinstance(v, str) and k not in ("token", "role", "max_level")}
        guard(p, people.user(user_id))  # after the form: they may have been made an Admin while it was arriving
        title = form.pop("title", None)
        try:
            fields = _user_fields(form, editing=True)
            if fields:
                accounts.update(user_id, by=p.id, **fields)
            if title is not None and title.strip()[:200] != get_profile(athena.db, user_id).title:
                update_profile(athena.db, user_id, by=p.id, org_id=athena.config.organization_id, title=title)
        except (AccountError, ProfileError) as e:
            return answer(request, user_id, error=str(e))
        return answer(request, user_id, "details")

    # --- role changes and the other confirmations (web/people_roles.py) ---

    def viewer_name(p: Principal) -> str:
        return p.name or p.email or p.id

    @app.get("/settings/users/{user_id}/role", response_class=HTMLResponse, include_in_schema=False)
    async def role_review(user_id: str, request: Request, p: Principal = Depends(admin)) -> Response:
        """The person page with the role change's confirmation open. Nothing changes until it is confirmed."""
        u = people.user(user_id)
        try:
            c = people_roles.plan(people, u, p.id, viewer_name(p), request.query_params)
        except AccountError as e:
            return answer(request, user_id, error=str(e))
        return no_store(people_page(request, p, user=u, confirm=c))

    @app.post("/settings/users/{user_id}/role", include_in_schema=False)
    async def role_form(user_id: str, request: Request, p: Principal = Depends(admin)) -> Response:
        """Promote, demote or change a role, and the approval level (account and per product), once confirmed."""
        form = await form_of(request, p)
        u = people.user(user_id)
        guard(p, u)
        try:
            c = people_roles.plan(people, u, p.id, viewer_name(p), form)
            if form.get("confirm") != "yes":
                if wants_json(request):
                    return JSONResponse({"ok": False, "confirm": {k: c[k] for k in ("title", "sentence", "button")},
                                         "error": "Confirm the change first."}, status_code=409)
                return no_store(people_page(request, p, user=u, confirm=c))
            changed = [] if c["nothing"] else people_roles.apply(people, u, c, by=p.id)
        except NotAllowed as e:  # a Lead making someone an Admin
            raise HTTPException(403, str(e)) from None
        except AccountError as e:
            return answer(request, user_id, error=str(e))
        if user_id == p.id and c["to"] == "engineer":  # they just left People behind
            if wants_json(request):
                return JSONResponse({"ok": True, "saved": "Saved", "changed": changed, "go": "/account"})
            return RedirectResponse("/account?done=role", status_code=303)
        if form.get("next") == "list" and not wants_json(request):  # the list's role picker: stay on the list
            return RedirectResponse(f"/settings/users?done=role&who={quote(u.name or u.email or user_id)}", status_code=303)
        return answer(request, user_id, "role", reload=True, changed=changed)

    @app.get("/settings/users/{user_id}/{verb}", response_class=HTMLResponse, include_in_schema=False)
    async def action_review(user_id: str, verb: str, request: Request, p: Principal = Depends(admin)) -> Response:
        """Disable, enable, reset password, sign out everywhere, turn off two-factor: the confirmation first."""
        if verb not in people_roles.VERBS:
            raise HTTPException(404)
        u = people.user(user_id)
        try:
            c = people_roles.confirm_other(people, u, verb, p.id, viewer_name(p), accounts.settings())
        except AccountError as e:
            return answer(request, user_id, error=str(e))
        return no_store(people_page(request, p, user=u, confirm=c))

    @app.post("/settings/users/{user_id}/projects", include_in_schema=False)
    async def projects_form(user_id: str, request: Request, p: Principal = Depends(admin)) -> Response:
        form = await form_of(request, p)
        u = people.user(user_id)
        guard(p, u)
        if normalize_role(u.role) == "admin" or (normalize_role(u.role) in SEE_ALL_ROLES and read_only(u)):
            return answer(request, user_id, error=SEE_ALL_WORDS[normalize_role(u.role)] + "; there is nothing to assign")
        levels = {k[6:]: str(v) for k, v in form.items() if k.startswith("level:")}
        try:
            changed = people.save_projects(u, [str(x) for x in form.getlist("project")], [str(x) for x in form.getlist("inbox")],
                                           levels, by=p.id)
        except AccountError as e:
            return answer(request, user_id, error=str(e))
        return answer(request, user_id, "projects", changed=changed)

    @app.post("/settings/users/{user_id}/auto-send", include_in_schema=False)
    async def auto_send_form(user_id: str, request: Request, p: Principal = Depends(admin)) -> Response:
        form = await form_of(request, p)
        u = people.user(user_id)
        guard(p, u)
        self_grant(p, u, form.get("permitted") == "on")
        try:
            set_permission(u, form.get("permitted") == "on", by=p.id)
        except (AccountError, ProfileError) as e:
            return answer(request, user_id, error=str(e))
        return answer(request, user_id, "auto-send")

    def self_grant(p: Principal, u: User, permitted: bool) -> None:
        """Auto-send sends without a per-reply approval, so nobody allows it for their own replies: someone else does."""
        if permitted and u.id == p.id and not get_profile(athena.db, u.id).auto_send_permitted:
            raise HTTPException(403, "someone else allows Athena to send your replies: ask an Admin")

    def set_permission(u: User, permitted: bool, *, by: str) -> bool:
        if permitted and (ROLE_MAX_LEVEL.get(u.role, 0) == 0 or u.role == "admin"):
            raise AccountError(f"{article(ROLE_LABELS[u.role]).capitalize()} {ROLE_LABELS[u.role]} doesn't approve customer replies "
                               f"here, so there is nothing for Athena to send" if u.role != "admin"
                               else "Admins' replies are their own call; nothing to allow here")
        if get_profile(athena.db, u.id).auto_send_permitted == permitted:
            return permitted
        update_profile(athena.db, u.id, by=by, org_id=athena.config.organization_id, auto_send_permitted=permitted)
        athena.db.audit(athena.config.organization_id, by, "user.auto_send_permission", user_id=u.id, permitted=permitted)
        return permitted

    @app.post("/settings/users/{user_id}/{verb}", response_class=HTMLResponse, include_in_schema=False)
    async def user_action_form(user_id: str, verb: str, request: Request, p: Principal = Depends(admin)) -> Response:
        await form_of(request, p)
        u = people.user(user_id)
        guard(p, u)
        try:
            if verb == "reset-password":
                if user_id == p.id:
                    raise AccountError("change your own password in Your account")
                temp = accounts.reset_password(user_id, by=p.id)
                response = people_page(request, p, user=people.user(user_id), new_password=temp, signin=signin_url(request))
                return no_store(response)
            if verb == "reset-2fa":
                if not u.totp_enabled:
                    raise AccountError("two-factor sign-in isn't on for this account")
                accounts.disable_totp(user_id, by=p.id)
            elif verb == "sign-out":  # your own: every session but this one
                who = getattr(request.state, "who", None)
                accounts.sign_out_everywhere(user_id, by=p.id, keep=who.token if who is not None and user_id == p.id else None)
            elif verb in ("disable", "enable"):
                accounts.update(user_id, by=p.id, disabled=verb == "disable")
            elif verb == "delete":
                avatar = get_profile(athena.db, user_id).avatar_path
                accounts.delete(user_id, by=p.id)
                if avatar and ".." not in avatar:
                    with contextlib.suppress(OSError):
                        (Path(athena.config.data_dir) / avatar).unlink(missing_ok=True)
                if wants_json(request):
                    return JSONResponse({"ok": True, "saved": "Deleted", "go": "/settings/users"})
                return RedirectResponse(f"/settings/users?done=deleted&who={quote(u.name or u.email or user_id)}", status_code=303)
            else:
                raise HTTPException(404)
        except AccountError as e:
            return answer(request, user_id, error=str(e))
        return answer(request, user_id, verb, reload=True)

    # --- C4: the same, as JSON (Admins and Leads; Viewers read) ---

    def need(user_id: str, p: Principal | None = None) -> User:
        u = accounts.get(user_id)
        if u is None:
            raise HTTPException(404, "no such account")
        if p is not None:
            guard(p, u)
        return u

    def access_body(u: User) -> dict[str, Any]:
        own, teams = people.levels(u.id)
        profile = get_profile(athena.db, u.id)
        return {"id": u.id, "role": u.role, "product_ids": access_mod.user_projects(athena.db, u.id),
                "team_product_ids": sorted(people.team_projects(u.id)), "connectors": access_mod.user_inboxes(athena.db, u.id),
                "levels": {pid: min(ROLE_MAX_LEVEL.get(u.role, 0), lv) for pid, lv in own.items()},
                "team_levels": teams, "auto_send_permitted": profile.auto_send_permitted, "auto_send": profile.auto_send,
                "enforced": people.enforced}

    @app.get("/api/users/{user_id}/access", tags=["users"])
    async def api_user_access(user_id: str, p: Principal = Depends(admin)) -> dict[str, Any]:
        """A person's projects (direct and through teams), inboxes ([] = every inbox of their projects), per-project levels
        and whether Athena may send their replies."""
        return access_body(need(user_id))

    @app.post("/api/users/{user_id}/projects", tags=["users"])
    async def api_user_projects(user_id: str, payload: dict[str, Any], p: Principal = Depends(admin)) -> dict[str, Any]:
        """{product_ids: [...]}: replace the products given to this person directly (teams add theirs on top)."""
        need(user_id, p)
        ids = payload.get("product_ids")
        if not isinstance(ids, list):
            raise HTTPException(422, "send product_ids as a list")
        try:
            people.access.set_user_projects(user_id, [str(x) for x in ids], by=p.id)
        except AccountError as e:
            raise HTTPException(422, str(e)) from None
        return {"id": user_id, "product_ids": access_mod.user_projects(athena.db, user_id)}

    @app.post("/api/users/{user_id}/inboxes", tags=["users"])
    async def api_user_inboxes(user_id: str, payload: dict[str, Any], p: Principal = Depends(admin)) -> dict[str, Any]:
        """{connectors: [...]}: the inboxes (connector names) this person works; [] means every inbox of their products."""
        need(user_id, p)
        names_ = payload.get("connectors")
        if not isinstance(names_, list):
            raise HTTPException(422, "send connectors as a list")
        people.access.set_user_inboxes(user_id, [str(x) for x in names_], by=p.id)
        return {"id": user_id, "connectors": access_mod.user_inboxes(athena.db, user_id)}

    @app.put("/api/users/{user_id}/auto-send-permission", tags=["users"])
    async def api_auto_send_permission(user_id: str, payload: dict[str, Any], p: Principal = Depends(admin)) -> dict[str, Any]:
        """{permitted: bool}: whether this person may let Athena send their customer replies (their own choice and the
        product's allowance still apply)."""
        u = need(user_id, p)
        if not isinstance(payload.get("permitted"), bool):
            raise HTTPException(422, "send permitted as true or false")
        self_grant(p, u, payload["permitted"])
        try:
            set_permission(u, payload["permitted"], by=p.id)
        except (AccountError, ProfileError) as e:
            raise HTTPException(422, str(e)) from None
        return {"id": user_id, "auto_send_permitted": get_profile(athena.db, user_id).auto_send_permitted}
