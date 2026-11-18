"""Who someone is: one Principal per person, however they reach Athena (console, chat, API).

Look people up through an IdentityProvider (`athena.identity`), never `config.reviewer(...)`. Today the only provider
reads the reviewers in athena.yaml. Multi-user accounts (PRD R15) replace it with one backed by the database, and
everything that asks through this interface keeps working.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from .config import Config, Reviewer

# The four roles (round 8). Access is divided by product:
# - admin:    everything, every product and inbox; People, Settings, connections, Health; approves up to L5.
# - lead:     everything an Admin can (every product, People, Settings, connections, goals, routines, knowledge),
#             approves up to L4, but never overrides an Admin: can't change, disable, delete or sign out an Admin's
#             account, and can't make anyone an Admin (accounts.Accounts.check_actor).
# - engineer: only the products (and inboxes) an Admin or Lead assigned them; works their cases, approves up to L3 there.
# - viewer:   sees everything an Admin sees, changes nothing (web/auth.py refuses every write; tools.py every tool
#             that changes anything).
ROLES = ("admin", "lead", "engineer", "viewer")
# The six role names from before round 8, still accepted wherever a role is read (athena.yaml reviewers, the CLI, a
# database not migrated yet): what each one is now. Migration 1003 rewrites the users table the same way.
ROLE_ALIASES = {"support_engineer": "engineer", "operator": "viewer"}
MANAGE_ROLES = frozenset({"admin", "lead"})  # may change People, Settings, connections, goals, routines, knowledge
SEE_ALL_ROLES = frozenset({"admin", "lead", "viewer"})  # see every product and case, and the Admin pages
READ_ONLY_ROLES = frozenset({"viewer"})  # see, never change
READ_ONLY_WORDS = "Viewers can look but not change anything"
CHAT_SURFACES = ("slack", "mattermost", "telegram")


def normalize_role(role: str | None, default: str = "engineer") -> str:
    """A role as it is now: old names become their new role; unknown or empty ones become `default`."""
    role = (role or "").strip().lower()
    role = ROLE_ALIASES.get(role, role)
    return role if role in ROLES else default


def can_manage(p: object | None) -> bool:
    """Admins and Leads: they change settings, people and connections (a Lead never an Admin's account)."""
    return getattr(p, "role", None) in MANAGE_ROLES


def sees_all(p: object | None) -> bool:
    """Admins, Leads and Viewers: every product and case, and the Admin pages (Viewers read-only)."""
    return getattr(p, "role", None) in SEE_ALL_ROLES


def read_only(p: object | None) -> bool:
    """Viewers: they see everything and change nothing."""
    return getattr(p, "role", None) in READ_ONLY_ROLES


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

    def __post_init__(self) -> None:
        if self.role not in ROLES:  # an old role name (athena.yaml, a row not migrated yet) is read as its new role
            object.__setattr__(self, "role", normalize_role(self.role))

    def chat_id(self, surface: str) -> str | None:
        """Their user id on a chat surface (slack, mattermost, telegram), as a string."""
        value = self.telegram_id if surface == "telegram" else getattr(self, f"{surface}_user_id", None)
        return str(value) if value else None

    @property
    def display_name(self) -> str:
        return self.name or self.id


@runtime_checkable
class IdentityProvider(Protocol):
    def get(self, principal_id: str | None) -> Principal | None: ...

    def find_by_chat(self, surface: str, chat_user_id: str | int | None) -> Principal | None: ...

    def find_by_email(self, email: str | None) -> Principal | None: ...

    def all(self) -> list[Principal]: ...


def principal_from_reviewer(r: Reviewer) -> Principal:
    role = normalize_role(r.role) if r.role else ("lead" if r.max_level >= 4 else "engineer")
    return Principal(id=r.id, name=r.name, email=r.email, role=role, max_level=r.max_level,
                     slack_user_id=r.slack_user_id or None, mattermost_user_id=r.mattermost_user_id or None,
                     telegram_id=r.telegram_id or None)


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
