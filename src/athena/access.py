"""Per-product and per-team access (PRD R18), behind `features: {team_scope: true}` (which needs `accounts`).

- Teams own products. A person sees the products their teams own; Admins see everything.
- Roles (PRD R15): Operators see no cases; Engineers see only cases assigned to them or whose engineering issue they
  own; Viewers see their teams' work read-only. Leads and Support engineers work their teams' cases.
- Personal connectors: a connector with `owner: <user id>` (and optionally `shared_with_team: <team slug or id>`) is
  private to its owner (and Admins) unless shared. Its cases follow it.
- Per-product levels: `product_levels` rows give a person or a team a different approval level on one product, within
  their role's cap.

`Access.scope(principal)` builds the scope.Scope every query and the approval gate apply.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, or_, select
from sqlalchemy.exc import IntegrityError

from .accounts import ROLE_MAX_LEVEL, AccountError, Accounts
from .db import Case, Database, DevIssue, Product
from .db_access import ProductLevel, Team, TeamProduct, TeamUser
from .scope import Scope

if TYPE_CHECKING:
    from .identity import Principal

_SLUG = re.compile(r"[^a-z0-9]+")


def _slug(value: str) -> str:
    return _SLUG.sub("-", value.strip().lower()).strip("-")[:100]


class Access:
    def __init__(self, db: Database, org_id: str, accounts: Accounts, connectors: Callable[[], list[Any]] = list):
        self.db = db
        self.org_id = org_id
        self.accounts = accounts
        self.connectors = connectors  # () -> the live connectors, for personal ownership

    # ----- teams ------------------------------------------------------------------------

    def teams(self) -> list[Team]:
        with self.db.session() as s:
            return list(s.scalars(select(Team).order_by(Team.name, Team.slug)))

    def team(self, ref: str | None) -> Team | None:
        """By id or slug."""
        if not ref:
            return None
        with self.db.session() as s:
            return s.get(Team, ref) or s.scalars(select(Team).where(Team.slug == _slug(ref))).first()

    def create_team(self, name: str, *, by: str) -> Team:
        slug = _slug(name)
        if not slug:
            raise AccountError("give the team a name")
        try:
            with self.db.session() as s:
                team = Team(slug=slug, name=name.strip()[:200], created_by=by)
                s.add(team)
        except IntegrityError:
            raise AccountError(f"a team called '{slug}' already exists") from None
        self.db.audit(self.org_id, by, "team.created", team_id=team.id, slug=slug)
        return team

    def rename_team(self, team_id: str, name: str, *, by: str) -> Team:
        with self.db.session() as s:
            team = s.get(Team, team_id)
            if team is None:
                raise AccountError("no such team")
            team.name = name.strip()[:200] or team.name
        self.db.audit(self.org_id, by, "team.renamed", team_id=team_id, name=name)
        return team

    def delete_team(self, team_id: str, *, by: str) -> None:
        with self.db.session() as s:
            if s.get(Team, team_id) is None:
                raise AccountError("no such team")
            for model in (TeamUser, TeamProduct):
                s.execute(delete(model).where(model.team_id == team_id))
            s.execute(delete(ProductLevel).where(ProductLevel.subject == f"team:{team_id}"))
            s.execute(delete(Team).where(Team.id == team_id))
        self.db.audit(self.org_id, by, "team.deleted", team_id=team_id)

    def members(self, team_id: str) -> list[str]:
        with self.db.session() as s:
            return list(s.scalars(select(TeamUser.user_id).where(TeamUser.team_id == team_id).order_by(TeamUser.user_id)))

    def team_products(self, team_id: str) -> list[str]:
        with self.db.session() as s:
            return list(s.scalars(select(TeamProduct.product_id).where(TeamProduct.team_id == team_id)))

    def teams_of(self, user_id: str) -> list[Team]:
        with self.db.session() as s:
            ids = list(s.scalars(select(TeamUser.team_id).where(TeamUser.user_id == user_id)))
            return list(s.scalars(select(Team).where(Team.id.in_(ids)).order_by(Team.name))) if ids else []

    def set_members(self, team_id: str, user_ids: list[str], *, by: str) -> None:
        self._replace(TeamUser, team_id, "user_id", self._known_users(user_ids))
        self.db.audit(self.org_id, by, "team.members_set", team_id=team_id, users=sorted(set(user_ids)))

    def set_products(self, team_id: str, product_ids: list[str], *, by: str) -> None:
        with self.db.session() as s:
            known = set(s.scalars(select(Product.id).where(Product.id.in_(product_ids)))) if product_ids else set()
        unknown = set(product_ids) - known
        if unknown:
            raise AccountError(f"unknown product: {', '.join(sorted(unknown))}")
        self._replace(TeamProduct, team_id, "product_id", sorted(known))
        self.db.audit(self.org_id, by, "team.products_set", team_id=team_id, products=sorted(known))

    def set_user_teams(self, user_id: str, team_ids: list[str], *, by: str) -> None:
        """Which teams one person is in (Settings → Users)."""
        with self.db.session() as s:
            known = set(s.scalars(select(Team.id).where(Team.id.in_(team_ids)))) if team_ids else set()
            unknown = set(team_ids) - known
            if unknown:
                raise AccountError(f"unknown team: {', '.join(sorted(unknown))}")
            s.execute(delete(TeamUser).where(TeamUser.user_id == user_id))
            for tid in sorted(known):
                s.add(TeamUser(team_id=tid, user_id=user_id))
        self.db.audit(self.org_id, by, "user.teams_set", user_id=user_id, teams=sorted(known))

    def _replace(self, model: Any, team_id: str, column: str, values: list[str]) -> None:
        with self.db.session() as s:
            if s.get(Team, team_id) is None:
                raise AccountError("no such team")
            s.execute(delete(model).where(model.team_id == team_id))
            for v in dict.fromkeys(values):
                s.add(model(team_id=team_id, **{column: v}))

    def _known_users(self, user_ids: list[str]) -> list[str]:
        missing = [u for u in user_ids if self.accounts.get(u) is None]
        if missing:
            raise AccountError(f"unknown account: {', '.join(missing)}")
        return list(user_ids)

    # ----- per-product levels -----------------------------------------------------------

    def set_level(self, product_id: str, *, max_level: int | None, by: str, user_id: str | None = None,
                  team_id: str | None = None) -> None:
        """Set (or with max_level None, remove) a person's or a team's level on one product."""
        if (user_id is None) == (team_id is None):
            raise AccountError("a level is for one person or one team")
        if max_level is not None and not 0 <= int(max_level) <= 5:
            raise AccountError("levels go from L0 to L5")
        subject = f"user:{user_id}" if user_id else f"team:{team_id}"
        with self.db.session() as s:
            if s.get(Product, product_id) is None:
                raise AccountError("no such product")
            if user_id and self.accounts.get(user_id) is None:
                raise AccountError("no such account")
            if team_id and s.get(Team, team_id) is None:
                raise AccountError("no such team")
            s.execute(delete(ProductLevel).where(ProductLevel.product_id == product_id, ProductLevel.subject == subject))
            if max_level is not None:
                s.add(ProductLevel(product_id=product_id, subject=subject, max_level=int(max_level), created_by=by))
        self.db.audit(self.org_id, by, "access.product_level_set", product_id=product_id, subject=subject, max_level=max_level)

    def product_levels(self) -> list[dict[str, Any]]:
        with self.db.session() as s:
            return [{"product_id": r.product_id, "subject": r.subject, "max_level": r.max_level}
                    for r in s.scalars(select(ProductLevel).order_by(ProductLevel.product_id, ProductLevel.subject))]

    # ----- personal connectors ------------------------------------------------------------

    def connector_access(self) -> dict[str, tuple[str | None, str | None]]:
        """name -> (owner user id, team id it is shared with) for every personal connector."""
        out: dict[str, tuple[str | None, str | None]] = {}
        for c in self.connectors():
            settings = getattr(c, "settings", {}) or {}
            owner = settings.get("owner") or getattr(c, "owner_user_id", None)
            if not owner:
                continue
            shared = settings.get("shared_with_team") or getattr(c, "shared_with_team_id", None)
            team = self.team(shared) if shared else None
            out[c.name] = (str(owner), team.id if team else None)
        return out

    # ----- the scope --------------------------------------------------------------------

    def scope(self, principal: Principal | None) -> Scope:
        if principal is None:
            return Scope(None, everything=False, cases=False)
        user = self.accounts.get(principal.id)
        team_ids = {t.id for t in self.teams_of(principal.id)}
        hidden = frozenset(name for name, (owner, shared) in self.connector_access().items()
                           if owner != principal.id and (shared is None or shared not in team_ids))
        with self.db.session() as s:
            if principal.role == "admin":
                product_ids = set(s.scalars(select(Product.id)))
            else:
                product_ids = set(s.scalars(select(TeamProduct.product_id).where(TeamProduct.team_id.in_(team_ids)))) if team_ids else set()
            names: set[str] = set()
            for p in s.scalars(select(Product).where(Product.id.in_(product_ids))) if product_ids else []:
                names.update(n for n in (p.slug, p.name, (p.name or "").lower()) if n)
            levels = self._levels(s, principal, product_ids, team_ids)
            linked: frozenset[str] | None = None
            if principal.role == "engineer":
                owners = [principal.id, *([user.github_login] if user and user.github_login else [])]
                linked = frozenset(s.scalars(select(Case.id).where(or_(
                    Case.assignee == principal.id, Case.id.in_(select(DevIssue.case_id).where(DevIssue.owner.in_(owners)))))))
        if principal.role == "admin":  # everything, personal connectors included
            return Scope(principal, everything=True, levels=levels)
        settings = self.accounts.settings()
        return Scope(principal, everything=False, products=frozenset(product_ids), product_names=frozenset(names),
                     unassigned=settings.unassigned_cases_visible and principal.role in ("lead", "support_engineer", "viewer"),
                     cases=principal.role != "operator", linked=linked, hidden_connectors=hidden, levels=levels)

    @staticmethod
    def _levels(s: Any, principal: Principal, product_ids: set[str], team_ids: set[str]) -> dict[str, int]:
        cap = ROLE_MAX_LEVEL.get(principal.role, 0)
        subjects = [f"user:{principal.id}", *(f"team:{t}" for t in team_ids)]
        rows = list(s.scalars(select(ProductLevel).where(ProductLevel.subject.in_(subjects)))) if product_ids else []
        mine: dict[str, int] = {}
        teams: dict[str, int] = {}
        for r in rows:
            if r.product_id not in product_ids:
                continue
            if r.subject.startswith("user:"):
                mine[r.product_id] = r.max_level
            else:
                teams[r.product_id] = max(teams.get(r.product_id, 0), r.max_level)
        return {pid: min(cap, mine.get(pid, teams.get(pid, 0))) for pid in {*mine, *teams}}
