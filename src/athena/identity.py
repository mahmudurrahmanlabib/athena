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

ROLES = ("admin", "operator", "lead", "support_engineer", "engineer", "viewer")
CHAT_SURFACES = ("slack", "mattermost", "telegram")


@dataclass(frozen=True)
class Principal:
    id: str
    name: str = ""
    email: str | None = None
    role: str = "support_engineer"
    max_level: int = 3  # the highest autonomy level they may approve (policy.Policy.can_approve)
    slack_user_id: str | None = None
    mattermost_user_id: str | None = None
    telegram_id: int | None = None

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
    role = r.role or ("lead" if r.max_level >= 4 else "support_engineer")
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
