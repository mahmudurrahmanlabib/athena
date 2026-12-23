"""Who someone is: one Principal per person, however they reach Athena (console, chat, API).

Look people up through an IdentityProvider (`athena.identity`), never `config.reviewer(...)`. Today the only provider
reads the reviewers in athena.yaml. Multi-user accounts (PRD R15) replace it with one backed by the database, and
everything that asks through this interface keeps working.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from .permissions import RolesWith, allows

if TYPE_CHECKING:
    from .config import Config, Reviewer

# The four roles (round 8). Access is divided by product. What each may do is configurable since round 9 (Settings →
# Roles & permissions, permissions.py); the defaults are:
# - admin:    everything, every product and inbox; People, Settings, connections, Health; approves up to L5. Fixed.
# - lead:     everything an Admin can (every product, People, Settings, connections, goals, routines, knowledge),
#             approves up to L4, but never overrides an Admin: can't change, disable, delete or sign out an Admin's
#             account, and can't make anyone an Admin (accounts.Accounts.check_actor).
# - engineer: only the products (and inboxes) an Admin or Lead assigned them; works their cases, approves up to L3 there.
# - viewer:   sees everything an Admin sees, changes nothing (web/auth.py refuses every write; tools.py every tool
#             that changes anything).
# Ask permissions.allows(person, "<permission>") (or the helpers below), never a role name.
ROLES = ("admin", "lead", "engineer", "viewer")
# The six role names from before round 8, still accepted wherever a role is read (athena.yaml reviewers, the CLI, a
# database not migrated yet): what each one is now. Migration 1003 rewrites the users table the same way.
ROLE_ALIASES = {"support_engineer": "engineer", "operator": "viewer"}
# Live views of the configuration: `role in SEE_ALL_ROLES` follows Settings → Roles & permissions.
MANAGE_ROLES = RolesWith("people")  # may change People (and, by default, Settings, connections, goals, routines…)
SEE_ALL_ROLES = RolesWith("see_all")  # see every product and case, and the Admin pages
READ_ONLY_ROLES = RolesWith("change", holding=False)  # see, never change
READ_ONLY_WORDS = "Viewers can look but not change anything"
CHAT_SURFACES = ("slack", "mattermost", "telegram", "discord")


def normalize_role(role: str | None, default: str = "engineer") -> str:
    """A role as it is now: old names become their new role; unknown or empty ones become `default`."""
    role = (role or "").strip().lower()
    role = ROLE_ALIASES.get(role, role)
    return role if role in ROLES else default


def can_manage(p: object | None) -> bool:
    """Whether they manage People (by default Admins and Leads; a Lead never an Admin's account). Prefer
    permissions.allows(p, "<the permission the check is about>")."""
    return allows(p, "people")


def sees_all(p: object | None) -> bool:
    """Every product and case, and the Admin pages (by default Admins, Leads and Viewers; Viewers read-only)."""
    return allows(p, "see_all")


def read_only(p: object | None) -> bool:
    """They see and change nothing (by default Viewers). Someone without a known role isn't read-only here."""
    role = getattr(p, "role", None) if not isinstance(p, str) else p
    return normalize_role(role, default="") in ("lead", "engineer", "viewer") and not allows(p, "change")


def read_only_words(p: object | None) -> str:
    """Why a change is refused to someone read-only: "Viewers can look but not change anything"."""
    role = normalize_role(getattr(p, "role", None) if not isinstance(p, str) else p, default="viewer")
    return READ_ONLY_WORDS if role == "viewer" else f"{role.capitalize()}s can look but not change anything"


@dataclass(frozen=True)
class Principal:
    id: str
    name: str = ""
    email: str | None = None
    role: str = "engineer"
    max_level: int = 3  # the highest autonomy level they may approve (policy.Policy.can_approve)
    slack_user_id: str | None = None
    mattermost_user_id: str | None = None
    telegram_id: int | None = None
    discord_user_id: str | None = None

    def __post_init__(self) -> None:
        if self.role not in ROLES:  # an old role name (athena.yaml, a row not migrated yet) is read as its new role
            object.__setattr__(self, "role", normalize_role(self.role))

    def chat_id(self, surface: str) -> str | None:
        """Their user id on a chat surface (slack, mattermost, telegram, discord), as a string."""
        value = self.telegram_id if surface == "telegram" else getattr(self, f"{surface}_user_id", None)
        return str(value) if value else None

    @property
    def display_name(self) -> str:
        return self.name or self.id


class Operator(str):
    """Whoever runs the install, acting without an account: the command line, first-run setup and athena.yaml. They may do
    what an Admin may. A kind of name, not a name: an account called "cli", or one that was deleted, is never the operator."""


CLI = Operator("cli")
SETUP = Operator("setup")
ATHENA_YAML = Operator("athena.yaml")
GONE_WORDS = "your account was removed or turned off: ask an Admin"


@runtime_checkable
class IdentityProvider(Protocol):
    def get(self, principal_id: str | None) -> Principal | None: ...

    def find_by_chat(self, surface: str, chat_user_id: str | int | None) -> Principal | None: ...

    def find_by_email(self, email: str | None) -> Principal | None: ...

    def all(self) -> list[Principal]: ...


def actor_role(identity: IdentityProvider, by: str | None) -> str | None:
    """The role someone acts with right now: "admin" for the operator, their live account's role, None for an account that
    was deleted or turned off. Ask at the moment of the change: a page checks who is asking when a request starts, and the
    account may be gone by the time its form has arrived."""
    if isinstance(by, Operator):
        return "admin"
    who = identity.get(by)
    return normalize_role(who.role) if who is not None else None


def is_admin(identity: IdentityProvider, by: str | None) -> bool:
    """Whether a change by `by` may do what only an Admin does. The one answer everywhere."""
    return actor_role(identity, by) == "admin"


def principal_from_reviewer(r: Reviewer) -> Principal:
    role = normalize_role(r.role) if r.role else ("lead" if r.max_level >= 4 else "engineer")
    return Principal(id=r.id, name=r.name, email=r.email, role=role, max_level=r.max_level,
                     slack_user_id=r.slack_user_id or None, mattermost_user_id=r.mattermost_user_id or None,
                     telegram_id=r.telegram_id or None, discord_user_id=r.discord_user_id or None)


class ConfigIdentityProvider:
    """The reviewers in athena.yaml. Read on every call, so a reloaded or edited config takes effect at once."""

    def __init__(self, config: Config):
        self.config = config

    def all(self) -> list[Principal]:
        return [principal_from_reviewer(r) for r in self.config.reviewers]

    def get(self, principal_id: str | None) -> Principal | None:
        if not principal_id:
            return None
        return next((p for p in self.all() if p.id == principal_id), None)

    def find_by_chat(self, surface: str, chat_user_id: str | int | None) -> Principal | None:
        if surface not in CHAT_SURFACES:
            raise ValueError(f"unknown chat surface '{surface}'. Known: {', '.join(CHAT_SURFACES)}")
        if chat_user_id in (None, ""):
            return None
        wanted = str(chat_user_id)
        return next((p for p in self.all() if p.chat_id(surface) == wanted), None)

    def find_by_email(self, email: str | None) -> Principal | None:
        if not email:
            return None
        wanted = email.strip().lower()
        return next((p for p in self.all() if p.email and p.email.strip().lower() == wanted), None)
