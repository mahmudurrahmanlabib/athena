"""Multi-user accounts (PRD R15): no sign-up, Admin-made accounts with temporary passwords, sessions, optional 2FA.

Everything here is deterministic and audited. The web layer (web/auth.py) only calls these methods.
- Passwords are argon2id. A wrong email costs the same as a wrong password (a dummy hash is checked).
- Sign-in tries are counted in `login_events`: per IP and per account, `login_max_tries` per `login_window_minutes`.
- A session is a random token; only its SHA-256 is stored. Changing or resetting a password ends the other sessions.
- An account with `must_change_password` can do nothing but change it (enforced by the web layer).
"""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select

from . import permissions, totp
from .db import Database, now
from .db_accounts import LoginEvent, User, UserSession
from .db_mcp import OAuthToken as McpToken
from .identity import (
    ATHENA_YAML,
    CHAT_SURFACES,
    GONE_WORDS,
    ROLE_ALIASES,
    ROLES,
    Operator,
    Principal,
    normalize_role,
    read_only,
    read_only_words,
)
from .secretbox import SecretBox

# The most a role may approve (PRD R15, four roles since round 8), as configured in Settings → Roles & permissions
# (round 9; defaults Admin 5, Lead 4, Engineer 3, Viewer 0): a live mapping, so every `ROLE_MAX_LEVEL[role]` reads the
# configuration in force. Roles at 0 are not reviewers at all.
ROLE_MAX_LEVEL = permissions.Caps()
REVIEWER_ROLES = permissions.RolesWith("approve")
ROLE_LABELS = {"admin": "Admin", "lead": "Lead", "engineer": "Engineer", "viewer": "Viewer"}
# Old role names still found in the audit log (a person's history says what they were then).
OLD_ROLE_LABELS = {"support_engineer": "Support engineer", "operator": "Operator"}


def role_label(role: str | None) -> str:
    """A role's name for people, old names included: "Support engineer" in a history from before round 8."""
    return ROLE_LABELS.get(role or "") or OLD_ROLE_LABELS.get(role or "") or (role or "")
_EMAIL = re.compile(r"^[^@\s]{1,64}@[a-z0-9-]+(\.[a-z0-9-]+)+$")
_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_DOMAIN = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$")
TOUCH_EVERY = timedelta(minutes=1)  # how often a session's last_seen_at is written
COUNTED = ("bad_credentials", "disabled", "bad_otp")  # what the sign-in rate limit counts
log = logging.getLogger("athena.accounts")

# What belongs only to one person and goes when their account is deleted: (table, column holding the user id).
_OWN_ROWS = (
    ("user_sessions", "user_id"), ("project_members", "user_id"), ("inbox_members", "user_id"), ("team_users", "user_id"),
    ("ai_connections", "user_id"), ("freescout_people", "user_id"), ("slack_people", "user_id"), ("operator_links", "user_id"),
    ("calendar_events", "user_id"), ("calendar_sources", "user_id"), ("oauth_codes", "user_id"), ("oauth_tokens", "user_id"),
    ("github_links", "principal_id"), ("team_members", "principal_id"), ("quest_log", "principal_id"),
)
_OWN_KV = ("notifications.seen", "ai.preferred", "github_device")  # kv namespaces keyed by user id


class AccountError(Exception):
    """A refusal the person can act on; the message is safe to show."""


class NotAllowed(AccountError):
    """The person asking may not do this (a Lead changing an Admin, a Viewer changing anything): HTTP 403."""


LEAD_ADMIN_WORDS = "Leads can't change an Admin's account: ask an Admin"
LEAD_MAKE_ADMIN_WORDS = "Leads can't make anyone an Admin: ask an Admin"


class AccessSettings(BaseModel):
    """Settings → Access. Stored in the database (kv access/settings), changed by Admins."""

    allowed_email_domains: list[str] = Field(default_factory=list)  # empty: any domain
    password_min_length: int = Field(12, ge=8, le=128)
    password_require_mixed_case: bool = False
    password_require_digit: bool = False
    password_require_symbol: bool = False
    session_hours: float = Field(168, ge=0.25, le=24 * 90)
    login_max_tries: int = Field(8, ge=3, le=100)
    login_window_minutes: float = Field(10, ge=1, le=24 * 60)
    totp_allowed: bool = True  # people may turn on 2FA for their own account
    # With per-team access: cases with no product yet are visible to Engineers too, so someone triages them (Admins,
    # Leads and Viewers see every case anyway). Off: Engineers don't see them until a product is set.
    unassigned_cases_visible: bool = True
    # A temporary password (new account or Admin reset) that hasn't been used to choose a real one stops working after
    # this long; the Admin makes a new one. Admin screens show each one's age.
    temp_password_hours: float = Field(72, ge=1, le=24 * 30)
    # Photos: look up a Gravatar for each sign-in email (only a hash of the address leaves the server). Off: initials,
    # a pasted Gravatar profile URL, or an uploaded photo.
    gravatar_lookup: bool = True

    @field_validator("allowed_email_domains")
    @classmethod
    def _domains(cls, value: list[str]) -> list[str]:
        out = []
        for d in value:
            d = d.strip().lower().lstrip("@")
            if not d:
                continue
            if not _DOMAIN.match(d):
                raise ValueError(f"'{d}' is not a domain")
            if d not in out:
                out.append(d)
        return out


@dataclass
class LoginResult:
    ok: bool
    reason: str  # ok | bad_credentials | rate_limited | otp_required | bad_otp | temp_expired
    user: User | None = None
    token: str | None = None
    session: UserSession | None = None


def normalize_email(email: str | None) -> str:
    return (email or "").strip().lower()


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def temporary_password() -> str:
    """Easy to read out and type once: four groups of four, no look-alike characters."""
    alphabet = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKMNPQRSTUVWXYZ23456789"
    return "-".join("".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(4))


def principal_of(u: User) -> Principal:
    tg = int(u.telegram_id) if u.telegram_id and u.telegram_id.lstrip("-").isdigit() else None
    role = normalize_role(u.role)
    return Principal(id=u.id, name=u.name, email=u.email, role=role, max_level=effective_level(role, u.max_level),
                     slack_user_id=u.slack_user_id or None, mattermost_user_id=u.mattermost_user_id or None, telegram_id=tg,
                     discord_user_id=u.discord_user_id or None)


def effective_level(role: str, max_level: int) -> int:
    return max(0, min(int(max_level), ROLE_MAX_LEVEL.get(ROLE_ALIASES.get(role, role), 0)))


def user_row(u: User) -> dict[str, Any]:
    """An account as the API and the console show it. Never the hash or the 2FA seed."""
    return {"id": u.id, "email": u.email, "name": u.name, "role": u.role, "role_label": ROLE_LABELS.get(u.role, u.role),
            "max_level": effective_level(u.role, u.max_level), "must_change_password": u.must_change_password,
            "has_password": bool(u.password_hash), "totp_enabled": u.totp_enabled, "disabled": u.disabled,
            "slack_user_id": u.slack_user_id, "mattermost_user_id": u.mattermost_user_id, "telegram_id": u.telegram_id,
            "discord_user_id": u.discord_user_id,
            "github_login": u.github_login, "source": u.source, "created_by": u.created_by,
            "created_at": _iso(u.created_at), "last_login_at": _iso(u.last_login_at),
            "temp_password_at": _iso(u.temp_password_at) if u.must_change_password else None}


def _iso(value: Any) -> str | None:
    return value.isoformat() + "Z" if value else None


class Accounts:
    def __init__(self, db: Database, org_id: str, box: SecretBox, *, hasher: PasswordHasher | None = None,
                 timezone: str = "UTC"):
        self.db = db
        self.org_id = org_id
        # The install's time zone (config.timezone): a new account starts in it, so their working hours are local
        # until they choose another (round 11).
        self.timezone = timezone or "UTC"
        self.box = box
        self.hasher = hasher or PasswordHasher()  # argon2id, RFC 9106 low-memory profile
        self._dummy: str | None = None
        # Reviewers still listed in athena.yaml (set by seed_from_reviewers): their role and level come from there.
        self.yaml_ids: frozenset[str] = frozenset()

    @property
    def _dummy_hash(self) -> str:
        """Checked when there's no such account, so a wrong email takes as long as a wrong password."""
        if self._dummy is None:
            self._dummy = self.hasher.hash(secrets.token_urlsafe(16))
        return self._dummy

    # ----- settings ---------------------------------------------------------------------

    def settings(self) -> AccessSettings:
        return AccessSettings.model_validate(self.db.kv_get("access", "settings", {}) or {})

    def update_settings(self, changes: dict[str, Any], *, by: str) -> AccessSettings:
        if not isinstance(by, Operator):
            self.live(by)
        current = self.settings().model_dump()
        unknown = set(changes) - set(current)
        if unknown:
            raise AccountError(f"unknown setting: {', '.join(sorted(unknown))}")
        try:
            new = AccessSettings.model_validate({**current, **changes})
        except ValueError as e:
            raise AccountError(_first_error(e)) from None
        self.db.kv_set("access", "settings", new.model_dump())
        self.db.audit(self.org_id, by, "access.updated", changes=sorted(changes))
        return new

    def password_problem(self, password: str, *, email: str | None = None, settings: AccessSettings | None = None) -> str | None:
        rules = settings or self.settings()
        if len(password) < rules.password_min_length:
            return f"use at least {rules.password_min_length} characters"
        if len(password) > 256:
            return "use at most 256 characters"
        if rules.password_require_mixed_case and not (re.search(r"[a-z]", password) and re.search(r"[A-Z]", password)):
            return "use upper- and lowercase letters"
        if rules.password_require_digit and not re.search(r"\d", password):
            return "include a digit"
        if rules.password_require_symbol and not re.search(r"[^A-Za-z0-9]", password):
            return "include a symbol"
        email = normalize_email(email)
        if email and password.lower() in (email, email.split("@")[0]):
            return "don't use your email address as your password"
        return None

    def domain_allowed(self, email: str, settings: AccessSettings | None = None) -> bool:
        domains = (settings or self.settings()).allowed_email_domains
        return not domains or email.rsplit("@", 1)[-1] in domains

    # ----- people -----------------------------------------------------------------------

    def get(self, user_id: str | None) -> User | None:
        if not user_id:
            return None
        with self.db.session() as s:
            return s.get(User, user_id)

    def by_email(self, email: str | None) -> User | None:
        email = normalize_email(email)
        if not email:
            return None
        with self.db.session() as s:
            return s.scalars(select(User).where(User.email == email)).first()

    def by_chat(self, surface: str, chat_user_id: str | int | None) -> User | None:
        if surface not in CHAT_SURFACES:
            raise ValueError(f"unknown chat surface '{surface}'. Known: {', '.join(CHAT_SURFACES)}")
        if chat_user_id in (None, ""):
            return None
        column = {"slack": User.slack_user_id, "mattermost": User.mattermost_user_id, "telegram": User.telegram_id,
                  "discord": User.discord_user_id}[surface]
        with self.db.session() as s:
            return s.scalars(select(User).where(column == str(chat_user_id), User.disabled.is_(False))).first()

    def list(self, *, include_disabled: bool = True) -> list[User]:
        with self.db.session() as s:
            stmt = select(User).order_by(User.disabled, User.name, User.id)
            if not include_disabled:
                stmt = stmt.where(User.disabled.is_(False))
            return list(s.scalars(stmt))

    def count(self) -> int:
        with self.db.session() as s:
            return s.scalar(select(func.count()).select_from(User)) or 0

    def admins_with_password(self) -> list[User]:
        """Admins who can sign in to the console (copied yaml reviewers can't until they get a password)."""
        return [u for u in self.admins() if u.password_hash and u.email]

    def admins(self) -> list[User]:
        with self.db.session() as s:
            return list(s.scalars(select(User).where(User.role == "admin", User.disabled.is_(False))))

    def create(self, *, email: str, role: str, by: str, name: str = "", max_level: int | None = None,
               password: str | None = None, source: str = "console", must_change: bool = True, **chat: Any) -> tuple[User, str]:
        """A new account with a temporary password (made up unless given), which must be changed at first sign-in.
        Returns the account and that password, which is shown once and never stored."""
        email = normalize_email(email)
        role = ROLE_ALIASES.get(role, role)
        self.check_actor(by, role=role)
        if not _EMAIL.match(email):
            raise AccountError("enter a valid email address")
        settings = self.settings()
        if not self.domain_allowed(email, settings):
            raise AccountError(f"accounts must use an allowed email domain ({', '.join(settings.allowed_email_domains)})")
        level = self._level(role, max_level)
        temp = password or temporary_password()
        if password:
            problem = self.password_problem(password, email=email, settings=settings)
            if problem:
                raise AccountError(f"temporary password: {problem}")
        with self.db.session() as s:
            if s.scalars(select(User.id).where(User.email == email)).first():
                raise AccountError("an account with that email already exists")
            user = User(id=self._new_id(s, email), email=email, name=name.strip()[:200], role=role, max_level=level,
                        password_hash=self.hasher.hash(temp), must_change_password=must_change or not password, source=source,
                        created_by=by, password_changed_at=None if must_change else now(),
                        temp_password_at=now() if (must_change or not password) else None,
                        profile={"timezone": self.timezone}, **self._chat_fields(s, chat))
            s.add(user)
        self.db.audit(self.org_id, by, "user.created", user_id=user.id, email=email, role=role, max_level=level)
        return user, temp

    def update(self, user_id: str, *, by: str, **changes: Any) -> User:
        allowed = {"name", "email", "role", "max_level", "disabled", "github_login", *(f"{c}_user_id" for c in ("slack", "mattermost", "discord")),
                   "telegram_id"}
        unknown = set(changes) - allowed
        if unknown:
            raise AccountError(f"can't change {', '.join(sorted(unknown))} here")
        if "role" in changes:
            changes["role"] = ROLE_ALIASES.get(changes["role"], changes["role"])
        target = self.get(user_id)
        if target is None:
            raise AccountError("no such account")
        self.check_actor(by, target, role=changes.get("role"))
        with self.db.session() as s:
            u = s.get(User, user_id)
            if u is None:
                raise AccountError("no such account")
            role = changes.get("role", u.role)
            from_role, from_level = u.role, effective_level(u.role, u.max_level)
            if by is not ATHENA_YAML and self.yaml_locked(u) and (
                    role != u.role or ("max_level" in changes and changes["max_level"] is not None
                                       and int(changes["max_level"]) != from_level)):
                raise AccountError(yaml_locked_words(u.id))
            # An Admin may have lowered this person's level on purpose; only an Admin raises their own.
            actor = s.get(User, by) if u.id == by else None
            if (actor is not None and normalize_role(actor.role) != "admin" and changes.get("max_level") is not None
                    and effective_level(role, int(changes["max_level"])) > from_level):
                raise NotAllowed("only an Admin raises their own approval level: ask an Admin")
            if "email" in changes:
                email = normalize_email(changes["email"])
                if not _EMAIL.match(email):
                    raise AccountError("enter a valid email address")
                if email != u.email and not self.domain_allowed(email):
                    raise AccountError("that email domain is not allowed (Settings → Access)")
                if s.scalars(select(User.id).where(User.email == email, User.id != u.id)).first():
                    raise AccountError("an account with that email already exists")
                u.email = email
            if "role" in changes or "max_level" in changes:
                level = self._level(role, changes.get("max_level", min(u.max_level, ROLE_MAX_LEVEL.get(role, 0))))
                if u.role == "admin" and role != "admin":
                    self._keep_an_admin(s, u.id)
                u.role, u.max_level = role, level
            if "disabled" in changes:
                disabled = bool(changes["disabled"])
                if disabled and u.id == by:
                    raise AccountError("you can't disable your own account")
                if disabled and u.role == "admin":
                    self._keep_an_admin(s, u.id)
                u.disabled = disabled
            if "name" in changes:
                u.name = str(changes["name"] or "").strip()[:200]
            if "github_login" in changes:
                u.github_login = str(changes["github_login"] or "").strip()[:100] or None
            for key, value in self._chat_fields(s, {k: v for k, v in changes.items() if k.endswith("_id")}, skip=u.id).items():
                setattr(u, key, value)
        if changes.get("disabled"):
            self.revoke_sessions(user_id, by=by)
        extra: dict[str, Any] = {k: (bool(changes[k]) if k == "disabled" else changes[k]) for k in ("role", "disabled") if k in changes}
        if "role" in changes or "max_level" in changes:  # what it was, for the person's history and notification
            after = self.get(user_id)
            extra.update(from_role=from_role, from_level=from_level, max_level=effective_level(after.role, after.max_level))
        self.db.audit(self.org_id, by, "user.updated", user_id=user_id, changes=sorted(changes), **extra)
        return self.get(user_id)  # type: ignore[return-value]

    def check_actor(self, by: str | None, target: User | None = None, *, role: str | None = None) -> None:
        """Whether the account `by` may change `target` (and give it `role`), else NotAllowed. Admins may change anyone.
        Otherwise it takes "Manages People" (Settings → Roles & permissions; Leads by default), and whatever that says,
        nobody but an Admin changes an Admin's account, makes anyone an Admin, changes someone above their own role or
        gives a role above their own. Anyone may change their own account, never their role upward (someone who
        manages People may step down). The operator (identity.Operator: athena.yaml, setup, the CLI) may; an account that
        was deleted or disabled since the request started may not."""
        if isinstance(by, Operator):
            return
        actor = self.live(by)
        mine = normalize_role(actor.role)
        if mine == "admin":
            return
        new = normalize_role(role, default=role) if role is not None else None
        rank = permissions.RANK
        manages = permissions.allows(mine, "people")
        if target is not None and target.id == actor.id and (
                new is None or new == mine or (manages and new in rank and rank[new] < rank[mine])):
            return
        if read_only(mine):
            raise NotAllowed(read_only_words(mine))
        if not manages:
            raise NotAllowed(f"only {permissions.holders_words('people')} change other people's accounts")
        label = ROLE_LABELS.get(mine, mine)
        if target is not None and normalize_role(target.role) == "admin":
            raise NotAllowed(LEAD_ADMIN_WORDS if mine == "lead" else f"{label}s can't change an Admin's account: ask an Admin")
        if new == "admin":
            raise NotAllowed(LEAD_MAKE_ADMIN_WORDS if mine == "lead" else f"{label}s can't make anyone an Admin: ask an Admin")
        if target is not None and rank.get(normalize_role(target.role), 0) > rank[mine]:
            raise NotAllowed(f"{label}s can't change the account of someone above their own role: ask an Admin")
        if new is not None and rank.get(new, 0) > rank[mine]:
            raise NotAllowed(f"{label}s can't give a role above their own: ask an Admin")

    def live(self, by: str | None) -> User:
        """The account `by`, else NotAllowed: one that was deleted or disabled changes nothing any more."""
        actor = self.get(by) if by else None
        if actor is None or actor.disabled:
            raise NotAllowed(GONE_WORDS)
        return actor

    def may_change(self, by: str | None, target: User | None) -> bool:
        """check_actor as a yes or no, for pages that show or hide a control."""
        try:
            self.check_actor(by, target)
        except NotAllowed:
            return False
        return True

    def yaml_locked(self, user: User | None) -> bool:
        """A reviewer copied from athena.yaml and still listed there: their role and level are changed there."""
        return user is not None and user.source == "athena.yaml" and user.id in self.yaml_ids

    def sign_out_everywhere(self, user_id: str, *, by: str, keep: str | None = None) -> int:
        """End every session the account has (but `keep`, the caller's own). Audited; returns how many ended."""
        target = self.get(user_id)
        if target is None:
            raise AccountError("no such account")
        self.check_actor(by, target)
        n = self.revoke_sessions(user_id, keep=keep, by=by)
        self.db.audit(self.org_id, by, "user.signed_out", user_id=user_id, sessions=n)
        return n

    def delete(self, user_id: str, *, by: str) -> dict[str, int]:
        """Delete an account for good: the user row and what belongs only to them (sessions, project and team
        membership, their own AI, FreeScout and Slack sign-ins, calendars, MCP tokens, per-project levels, chat links).
        History keeps their id as written: the audit log, sign-in log, approvals and sent messages. Cases assigned
        to them become unassigned. Returns rows removed per table."""
        from sqlalchemy import inspect, text

        u = self.get(user_id)
        if u is None:
            raise AccountError("no such account")
        if user_id == by:
            raise AccountError("you can't delete your own account")
        self.check_actor(by, u)
        if self.yaml_locked(u):
            raise AccountError(f"{user_id} is a reviewer in athena.yaml: remove them there first")
        tables = set(inspect(self.db.engine).get_table_names())
        removed: dict[str, int] = {}
        with self.db.session() as s:
            if "connectors" in tables:
                owned = [r[0] for r in s.execute(text("select name from connectors where owner_user_id = :u"), {"u": user_id})]
                if owned:
                    raise AccountError(f"{user_id} owns the connection{'s' if len(owned) > 1 else ''} {', '.join(owned)}: "
                                       f"share it with the team or remove it first (Settings → Connections)")
            if "site_logins" in tables:
                owned = [r[0] for r in s.execute(text("select name from site_logins where owner_user_id = :u"), {"u": user_id})]
                if owned:
                    raise AccountError(f"{user_id} owns the site login{'s' if len(owned) > 1 else ''} {', '.join(owned)}: "
                                       f"give it to someone else or delete it first (Settings → Site logins)")
            if u.role == "admin" and not u.disabled:
                self._keep_an_admin(s, u.id)
            for table, column in _OWN_ROWS:
                if table in tables:
                    n = s.execute(text(f'delete from "{table}" where "{column}" = :u'), {"u": user_id}).rowcount
                    if n:
                        removed[table] = n
            if "product_levels" in tables:
                if n := s.execute(text("delete from product_levels where subject = :s"), {"s": f"user:{user_id}"}).rowcount:
                    removed["product_levels"] = n
            for table, column in (("cases", "assignee"), ("knowledge_reviews", "assignee")):
                if table in tables:
                    if n := s.execute(text(f'update "{table}" set "{column}" = null where "{column}" = :u'), {"u": user_id}).rowcount:
                        removed[f"{table}.{column}"] = n
            for ns in _OWN_KV:
                s.execute(text("delete from kv where namespace = :n and key = :u"), {"n": ns, "u": user_id})
            s.execute(text("delete from kv where namespace = 'mcp' and key = :k"), {"k": f"pending:{user_id}"})
            s.delete(s.get(User, user_id))
        self.db.audit(self.org_id, by, "user.deleted", user_id=user_id, email=u.email, role=u.role, removed=removed)
        return removed

    def reset_password(self, user_id: str, *, by: str) -> str:
        """A new temporary password, which must be changed at next sign-in. Ends every session the account has."""
        temp = temporary_password()
        target = self.get(user_id)
        if target is None:
            raise AccountError("no such account")
        self.check_actor(by, target)
        with self.db.session() as s:
            u = s.get(User, user_id)
            if u is None:
                raise AccountError("no such account")
            if not u.email:
                raise AccountError("give the account an email address first: people sign in with it")
            u.password_hash, u.must_change_password, u.temp_password_at = self.hasher.hash(temp), True, now()
        self.revoke_sessions(user_id, by=by)
        self.db.audit(self.org_id, by, "user.password_reset", user_id=user_id)
        return temp

    def temp_password_age(self, user: User) -> timedelta | None:
        """How long ago the account's unused temporary password was made; None when there is none."""
        if not user.must_change_password or not user.temp_password_at:
            return None
        return now() - user.temp_password_at

    def temp_password_expired(self, user: User, settings: AccessSettings | None = None) -> bool:
        age = self.temp_password_age(user)
        return age is not None and age > timedelta(hours=(settings or self.settings()).temp_password_hours)

    def change_password(self, user_id: str, current: str, new: str, *, keep_session: str | None = None) -> None:
        with self.db.session() as s:
            u = s.get(User, user_id)
            if u is None or u.disabled:
                raise AccountError("no such account")
            if not self._verify(u.password_hash, current):
                raise AccountError("your current password is wrong")
            if current == new:
                raise AccountError("choose a password different from the current one")
            problem = self.password_problem(new, email=u.email)
            if problem:
                raise AccountError(problem)
            u.password_hash, u.must_change_password, u.password_changed_at = self.hasher.hash(new), False, now()
            u.temp_password_at = None
        self.revoke_sessions(user_id, keep=keep_session)
        self.db.audit(self.org_id, user_id, "user.password_changed", user_id=user_id)

    def seed_from_reviewers(self, reviewers: list[Any]) -> list[str]:
        """Copy athena.yaml reviewers that aren't accounts yet. They keep their id (so approvals and the audit log still
        name them), level and chat ids, and keep signing in to the API with their yaml token.
        While a reviewer stays listed in athena.yaml, their role and approval level come from there: each start applies
        what athena.yaml says (never taking away the last enabled Admin), and People shows them read-only. Everything
        else (projects, email, password, disabling) is the database's. Returns the ids added."""
        added: list[str] = []
        synced: list[tuple[str, dict[str, Any]]] = []
        with self.db.session() as s:
            have = {u.id: u for u in s.scalars(select(User))}
            emails = {u.email for u in have.values() if u.email}
            for r in reviewers:
                role = _yaml_role(r)
                if r.id in added:
                    continue
                if r.id in have:
                    u = have[r.id]
                    level = effective_level(role, r.max_level)
                    if u.source != "athena.yaml" or (u.role, u.max_level) == (role, level):
                        continue
                    if u.role == "admin" and role != "admin" and not u.disabled and not s.scalar(
                            select(func.count()).select_from(User).where(User.role == "admin", User.disabled.is_(False),
                                                                         User.id != u.id)):
                        log.warning("athena.yaml makes %s a %s, but they are the last enabled Admin: left as they are", u.id, role)
                        continue
                    synced.append((u.id, {"changes": ["max_level", "role"], "role": role, "from_role": u.role,
                                          "from_level": effective_level(u.role, u.max_level), "max_level": level}))
                    u.role, u.max_level = role, level
                    continue
                email = normalize_email(getattr(r, "email", None)) or None
                if email in emails:
                    email = None
                s.add(User(id=r.id, email=email, name=r.name or "", role=role, max_level=effective_level(role, r.max_level),
                           password_hash=None, must_change_password=True, source="athena.yaml", created_by="athena.yaml",
                           telegram_id=str(r.telegram_id) if getattr(r, "telegram_id", None) else None,
                           slack_user_id=getattr(r, "slack_user_id", None) or None,
                           mattermost_user_id=getattr(r, "mattermost_user_id", None) or None,
                           discord_user_id=getattr(r, "discord_user_id", None) or None,
                           profile={"timezone": self.timezone}))
                if email:
                    emails.add(email)
                added.append(r.id)
        for rid in added:
            self.db.audit(self.org_id, ATHENA_YAML, "user.seeded", user_id=rid)
        for uid, detail in synced:
            self.db.audit(self.org_id, ATHENA_YAML, "user.updated", user_id=uid, **detail)
        self.yaml_ids = frozenset(r.id for r in reviewers)
        return added

    # ----- sign-in ----------------------------------------------------------------------

    def login(self, email: str, password: str, *, otp: str | None = None, ip: str = "", user_agent: str = "") -> LoginResult:
        email = normalize_email(email)[:320]
        settings = self.settings()
        if self.rate_limited(ip=ip, email=email, settings=settings):
            self._record(email, None, ip, user_agent, False, "rate_limited")
            return LoginResult(False, "rate_limited")
        user = self.by_email(email) if email else None
        ok = self._verify(user.password_hash if user else None, password)
        if user is None or not ok:
            self._record(email, user.id if user else None, ip, user_agent, False, "bad_credentials")
            return LoginResult(False, "bad_credentials")
        if user.disabled:
            self._record(email, user.id, ip, user_agent, False, "disabled")
            return LoginResult(False, "bad_credentials")  # same answer as a wrong password
        if self.temp_password_expired(user, settings):
            self._record(email, user.id, ip, user_agent, False, "temp_expired")
            return LoginResult(False, "temp_expired", user=user)
        if user.totp_enabled and user.totp_secret:
            if not otp:
                self._record(email, user.id, ip, user_agent, False, "otp_required")
                return LoginResult(False, "otp_required", user=user)
            step = totp.verify(self.box.decrypt(user.totp_secret), otp, after=user.totp_last_step)
            if step is None:
                self._record(email, user.id, ip, user_agent, False, "bad_otp")
                return LoginResult(False, "bad_otp", user=user)
            with self.db.session() as s:
                s.get(User, user.id).totp_last_step = step
        with self.db.session() as s:
            u = s.get(User, user.id)
            u.last_login_at = now()
            if self.hasher.check_needs_rehash(u.password_hash):
                u.password_hash = self.hasher.hash(password)
        token, session = self.start_session(user.id, ip=ip, user_agent=user_agent, settings=settings)
        self._record(email, user.id, ip, user_agent, True, "ok")
        return LoginResult(True, "ok", user=self.get(user.id), token=token, session=session)

    def rate_limited(self, *, ip: str, email: str, settings: AccessSettings | None = None) -> bool:
        rules = settings or self.settings()
        since = now() - timedelta(minutes=rules.login_window_minutes)
        base = select(func.count()).select_from(LoginEvent).where(LoginEvent.created_at >= since, LoginEvent.success.is_(False),
                                                                  LoginEvent.reason.in_(COUNTED))
        with self.db.session() as s:
            by_ip = s.scalar(base.where(LoginEvent.ip == ip)) if ip else 0
            by_email = s.scalar(base.where(LoginEvent.email == email)) if email else 0
        return max(by_ip or 0, by_email or 0) >= rules.login_max_tries

    def start_session(self, user_id: str, *, ip: str = "", user_agent: str = "",
                      settings: AccessSettings | None = None) -> tuple[str, UserSession]:
        token = secrets.token_urlsafe(32)
        hours = (settings or self.settings()).session_hours
        row = UserSession(id=hash_token(token), user_id=user_id, expires_at=now() + timedelta(hours=hours), ip=ip[:64],
                          user_agent=user_agent[:300])
        with self.db.session() as s:
            s.add(row)
        return token, row

    def session(self, token: str | None) -> tuple[User, UserSession] | None:
        """The live account behind a session token, or None (unknown, expired, revoked, or the account is disabled).
        A shorter session length in Settings → Access also shortens sessions already running."""
        if not token or len(token) > 200:
            return None
        hours = self.settings().session_hours
        with self.db.session() as s:
            row = s.get(UserSession, hash_token(token))
            if row is None or row.revoked_at is not None:
                return None
            t = now()
            if t >= min(row.expires_at, row.created_at + timedelta(hours=hours)):
                return None
            user = s.get(User, row.user_id)
            if user is None or user.disabled:
                return None
            if t - row.last_seen_at >= TOUCH_EVERY:
                row.last_seen_at = t
            return user, row

    def logout(self, token: str | None, *, ip: str = "", user_agent: str = "") -> None:
        live = self.session(token)
        if live is None:
            return
        user, row = live
        with self.db.session() as s:
            s.get(UserSession, row.id).revoked_at = now()
        self._record(user.email or "", user.id, ip, user_agent, True, "logout")

    def revoke_sessions(self, user_id: str, *, keep: str | None = None, by: str | None = None) -> int:
        """End the account's sessions (but `keep`). Without `keep` (a reset, a disabled account, someone else signing them
        out) the Claude apps they connected end too, so they don't carry on after the person picks a new password."""
        keep_id = hash_token(keep) if keep else None
        with self.db.session() as s:
            rows = s.scalars(select(UserSession).where(UserSession.user_id == user_id, UserSession.revoked_at.is_(None))).all()
            for row in rows:
                if row.id != keep_id:
                    row.revoked_at = now()
            grants: set[str] = set()
            if keep is None:
                for token in s.scalars(select(McpToken).where(McpToken.user_id == user_id, McpToken.revoked_at.is_(None))):
                    token.revoked_at = now()
                    grants.add(token.grant_id)
            n = sum(1 for r in rows if r.id != keep_id)
        if grants:
            self.db.audit(self.org_id, by or user_id, "user.mcp_grants_revoked", user_id=user_id, grants=len(grants))
        return n

    def login_events(self, *, limit: int = 200, user_id: str | None = None) -> list[dict[str, Any]]:
        with self.db.session() as s:
            stmt = select(LoginEvent).order_by(LoginEvent.id.desc()).limit(max(1, min(limit, 1000)))
            if user_id:
                stmt = stmt.where(LoginEvent.user_id == user_id)
            return [{"id": e.id, "email": e.email, "user_id": e.user_id, "ip": e.ip, "user_agent": e.user_agent,
                     "success": e.success, "reason": e.reason, "created_at": _iso(e.created_at)} for e in s.scalars(stmt)]

    # ----- two-factor -------------------------------------------------------------------

    def begin_totp(self, user_id: str) -> tuple[str, str]:
        """A new secret for an authenticator app. 2FA turns on only after enable_totp() sees a code from it."""
        if not self.settings().totp_allowed:
            raise AccountError("two-factor sign-in is turned off in Settings → Access")
        secret = totp.new_secret()
        with self.db.session() as s:
            u = s.get(User, user_id)
            if u is None:
                raise AccountError("no such account")
            if u.totp_enabled:
                raise AccountError("two-factor sign-in is already on; turn it off first")
            u.totp_secret = self.box.encrypt(secret)
            account = u.email or u.id
        return secret, totp.provisioning_uri(secret, account)

    def enable_totp(self, user_id: str, code: str) -> None:
        with self.db.session() as s:
            u = s.get(User, user_id)
            if u is None or not u.totp_secret or u.totp_enabled:
                raise AccountError("start two-factor setup first")
            step = totp.verify(self.box.decrypt(u.totp_secret), code)
            if step is None:
                raise AccountError("that code didn't match; check your device's clock and try the next one")
            u.totp_enabled, u.totp_last_step = True, step
        self.db.audit(self.org_id, user_id, "user.totp_enabled", user_id=user_id)

    def disable_totp(self, user_id: str, *, by: str, password: str | None = None) -> None:
        """Turn 2FA off: by the person (with their password), or by an Admin or Lead for someone who lost their device
        (a Lead never for an Admin)."""
        if by != user_id:
            target = self.get(user_id)
            if target is None:
                raise AccountError("no such account")
            self.check_actor(by, target)
        with self.db.session() as s:
            u = s.get(User, user_id)
            if u is None:
                raise AccountError("no such account")
            if by == user_id and not self._verify(u.password_hash, password or ""):
                raise AccountError("your password is wrong")
            u.totp_enabled, u.totp_secret, u.totp_last_step = False, None, 0
        self.db.audit(self.org_id, by, "user.totp_disabled", user_id=user_id)

    def rotate_key(self) -> int:
        """Re-encrypt every 2FA seed with the first key in ATHENA_SECRET_KEY."""
        n = 0
        with self.db.session() as s:
            for u in s.scalars(select(User).where(User.totp_secret.is_not(None))):
                u.totp_secret = self.box.rotate(u.totp_secret)
                n += 1
        return n

    # ----- internals --------------------------------------------------------------------

    def _verify(self, password_hash: str | None, password: str) -> bool:
        try:
            return self.hasher.verify(password_hash or self._dummy_hash, password) and password_hash is not None
        except (VerificationError, InvalidHashError):
            return False

    def _record(self, email: str, user_id: str | None, ip: str, user_agent: str, success: bool, reason: str) -> None:
        with self.db.session() as s:
            s.add(LoginEvent(email=email[:320], user_id=user_id, ip=ip[:64], user_agent=user_agent[:300], success=success, reason=reason))

    @staticmethod
    def _level(role: str, max_level: int | None) -> int:
        if role not in ROLES:
            raise AccountError(f"role must be one of: {', '.join(ROLES)}")
        cap = ROLE_MAX_LEVEL[role]
        level = cap if max_level is None else int(max_level)
        if level < 0 or level > cap:
            raise AccountError(f"a {ROLE_LABELS[role]} can approve up to L{cap}" if cap else f"a {ROLE_LABELS[role]} can't approve anything")
        return level

    def _keep_an_admin(self, s: Any, leaving: str) -> None:
        others = s.scalar(select(func.count()).select_from(User).where(User.role == "admin", User.disabled.is_(False), User.id != leaving))
        if not others:
            raise AccountError("this is the last Admin: make someone else an Admin first")

    @staticmethod
    def _new_id(s: Any, email: str) -> str:
        base = re.sub(r"[^a-z0-9._-]+", "-", email.split("@")[0]).strip("-._")[:56] or "user"
        if not _ID.match(base):
            base = "user"
        candidate, n = base, 1
        while s.get(User, candidate) is not None:
            n += 1
            candidate = f"{base}-{n}"
        return candidate

    @staticmethod
    def _chat_fields(s: Any, chat: dict[str, Any], *, skip: str | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {}
        columns = {"slack_user_id": User.slack_user_id, "mattermost_user_id": User.mattermost_user_id, "telegram_id": User.telegram_id,
                   "discord_user_id": User.discord_user_id}
        for key, value in chat.items():
            if key == "github_login":
                out[key] = str(value or "").strip()[:100] or None
                continue
            if key not in columns:
                raise AccountError(f"unknown field {key}")
            text = str(value).strip() if value not in (None, "") else None
            if text and key == "telegram_id" and not text.lstrip("-").isdigit():
                raise AccountError("a Telegram id is a number")
            if text and key == "discord_user_id" and not re.fullmatch(r"[0-9]{17,20}", text):
                raise AccountError("a Discord user id is a number of 17 to 20 digits (in Discord: right-click the person, Copy User ID)")
            if text:
                taken = s.scalars(select(User.id).where(columns[key] == text, User.id != (skip or ""))).first()
                if taken:
                    raise AccountError(f"that {key.replace('_', ' ')} already belongs to {taken}")
            out[key] = text
        return out


def _yaml_role(r: Any) -> str:
    """A reviewer's role in athena.yaml: as written (an old name such as support_engineer or operator is read as its
    role now: identity.ROLE_ALIASES), else from their level."""
    role = getattr(r, "role", None) or ("admin" if r.max_level >= 5 else "lead" if r.max_level >= 4 else "engineer")
    return normalize_role(role)


def yaml_locked_words(user_id: str) -> str:
    return (f"{user_id}'s role and approval level come from athena.yaml (reviewers → id: {user_id}). Change them there, "
            f"or in Settings → Configuration → Reviewers; Athena applies them at its next start")


def _first_error(e: Exception) -> str:
    errors = getattr(e, "errors", None)
    if callable(errors):
        first = errors()[0]
        where = ".".join(str(p) for p in first.get("loc", ()))
        return f"{where}: {first.get('msg', 'invalid')}" if where else str(first.get("msg", "invalid"))
    return str(e)


class DbIdentityProvider:
    """athena.identity backed by the users table. A disabled account is nobody: it can't approve or sign in."""

    def __init__(self, accounts: Accounts):
        self.accounts = accounts

    def get(self, principal_id: str | None) -> Principal | None:
        u = self.accounts.get(principal_id)
        return principal_of(u) if u is not None and not u.disabled else None

    def find_by_chat(self, surface: str, chat_user_id: str | int | None) -> Principal | None:
        u = self.accounts.by_chat(surface, chat_user_id)
        return principal_of(u) if u is not None else None

    def find_by_email(self, email: str | None) -> Principal | None:
        u = self.accounts.by_email(email)
        return principal_of(u) if u is not None and not u.disabled else None

    def all(self) -> list[Principal]:
        return [principal_of(u) for u in self.accounts.list(include_disabled=False)]
