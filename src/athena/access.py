"""Per-product and per-team access (PRD R18), behind `features: {team_scope: true}` (which needs `accounts`).

- Teams own products. An Engineer sees the products their teams own and the ones given to them directly; Admins,
  Leads and Viewers see every product (Viewers read-only).
- Roles (PRD R15, four since round 8, identity.ROLES): Admin and Lead work everything, Viewer reads everything,
  Engineer works the products (and inboxes) an Admin or Lead assigned them.
- Personal connectors: a connector with `owner: <user id>` (and optionally `shared_with_team: <team slug or id>`) is
  private to its owner (and Admins) unless shared. Its cases follow it.
- Per-product levels: `product_levels` rows give a person or a team a different approval level on one product, within
  their role's cap.
- Helpdesk mailboxes: a FreeScout case follows its mailbox, not its product (freescout_mailboxes.py, installed as
  `mailbox_rule`): the mailboxes the person's own FreeScout lists, else the ones mapped to their projects.
- Projects are products. An Admin or Lead assigns each Engineer products directly (`project_members`); teams are a
  shortcut for assigning many people at once, and a person sees the union. An Admin or Lead may also narrow an Engineer
  to some inboxes (`inbox_members`, connectors by name); with none they work every inbox of their products.
  The assignment functions below work without `team_scope` too, so Settings → People can record them; they only
  narrow what people see once `team_scope` is on.

`Access.scope(principal)` builds the scope.Scope every query and the approval gate apply.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from .accounts import ROLE_MAX_LEVEL, AccountError, Accounts, NotAllowed, effective_level, principal_of
from .db import Database, Product
from .db_access import ProductLevel, Team, TeamProduct, TeamUser
from .db_accounts import InboxMember, ProjectMember
from .identity import Operator, normalize_role, sees_all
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
        # (principal, their product ids) -> (mailbox ids they see, connectors whose cases come from mailboxes); the
        # runtime installs freescout_mailboxes.scope_part. None: no mailbox rule.
        self.mailbox_rule: Callable[[Principal, set[str]], tuple[frozenset[str], frozenset[str]]] | None = None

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
        self._acting(by)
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
        self._acting(by)
        with self.db.session() as s:
            team = s.get(Team, team_id)
            if team is None:
                raise AccountError("no such team")
            team.name = name.strip()[:200] or team.name
        self.db.audit(self.org_id, by, "team.renamed", team_id=team_id, name=name)
        return team

    def delete_team(self, team_id: str, *, by: str) -> None:
        self._acting(by)
        if by in self.members(team_id):
            self._no_rise(by, teams=self._team_ids(by) - {team_id})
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

    def set_members(self, team_id: str, user_ids: list[str], *, by: str, dry_run: bool = False, checked: bool = False) -> None:
        """Who is in a team. `dry_run` checks the change and writes nothing; `checked`: the caller checked the whole save
        for a rise in its own level (check_team_save), so this part alone isn't."""
        known = self._known_users(user_ids)
        joining = set(known) - set(self.members(team_id))
        moving = set(known) ^ set(self.members(team_id))
        for uid in moving:  # a team's levels apply to its members: a Lead never moves an Admin
            self._may(by, uid)
        if joining:
            self._products_within_reach(by, self.team_products(team_id))
        if by in moving and not checked:
            self._no_rise(by, teams=(self._team_ids(by) - {team_id}) | ({team_id} if by in known else set()))
        if dry_run:
            return
        self._replace(TeamUser, team_id, "user_id", known)
        self.db.audit(self.org_id, by, "team.members_set", team_id=team_id, users=sorted(set(user_ids)))

    def set_products(self, team_id: str, product_ids: list[str], *, by: str, dry_run: bool = False) -> None:
        with self.db.session() as s:
            known = set(s.scalars(select(Product.id).where(Product.id.in_(product_ids)))) if product_ids else set()
        unknown = set(product_ids) - known
        if unknown:
            raise AccountError(f"unknown product: {', '.join(sorted(unknown))}")
        self._products_within_reach(by, sorted(known - set(self.team_products(team_id))))
        if dry_run:
            return
        self._replace(TeamProduct, team_id, "product_id", sorted(known))
        self.db.audit(self.org_id, by, "team.products_set", team_id=team_id, products=sorted(known))

    def set_user_teams(self, user_id: str, team_ids: list[str], *, by: str, dry_run: bool = False, checked: bool = False) -> None:
        """Which teams one person is in (Settings → Users). `dry_run` checks the change and writes nothing; `checked`: the
        caller checked the whole save (check_user_save)."""
        self._may(by, user_id)
        with self.db.session() as s:
            known = set(s.scalars(select(Team.id).where(Team.id.in_(team_ids)))) if team_ids else set()
            unknown = set(team_ids) - known
            if unknown:
                raise AccountError(f"unknown team: {', '.join(sorted(unknown))}")
            joining = known - set(s.scalars(select(TeamUser.team_id).where(TeamUser.user_id == user_id)))
            given = set(s.scalars(select(TeamProduct.product_id).where(TeamProduct.team_id.in_(joining)))) if joining else set()
            self._products_within_reach(by, sorted(given))
            if user_id == by and not checked:
                self._no_rise(by, teams=known)
            if dry_run:
                return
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

    def _may(self, by: str, user_id: str) -> None:
        """A Lead never changes an Admin's access, a Viewer nobody's (accounts.Accounts.check_actor, NotAllowed)."""
        target = self.accounts.get(user_id)
        if target is not None and target.id != by:
            self.accounts.check_actor(by, target)

    def _acting(self, by: str) -> Any:
        """The account making a change, None for the operator; NotAllowed once it was deleted or disabled."""
        return None if isinstance(by, Operator) else self.accounts.live(by)

    def _known_users(self, user_ids: list[str]) -> list[str]:
        missing = [u for u in user_ids if self.accounts.get(u) is None]
        if missing:
            raise AccountError(f"unknown account: {', '.join(missing)}")
        return list(user_ids)

    def _team_ids(self, user_id: str) -> set[str]:
        return {t.id for t in self.teams_of(user_id)}

    def check_team_save(self, team_id: str, members: list[str], levels: dict[str, int | None], *, by: str) -> None:
        """A team page's save as a whole: joining the team and raising its level in the same save raises nobody's own
        level either. Writes nothing."""
        if by in members or by in self.members(team_id):
            teams = (self._team_ids(by) - {team_id}) | ({team_id} if by in members else set())
            self._no_rise(by, teams=teams, changes=[(pid, f"team:{team_id}", lvl) for pid, lvl in levels.items()])

    def _no_rise(self, by: str, *, teams: set[str] | None = None, change: tuple[str, str, int | None] | None = None,
                 changes: list[tuple[str, str, int | None]] | None = None) -> None:
        """An Admin may have set a level on purpose: nobody else raises their own on any product, whether by a level,
        joining or leaving a team, or deleting one (accounts.update keeps the account level the same way)."""
        actor = self._acting(by)
        if actor is None or normalize_role(actor.role) == "admin":
            return
        current = self._team_ids(by)
        before = self._own_levels(actor, current)
        after = self._own_levels(actor, current if teams is None else teams, [*([change] if change else []), *(changes or [])])
        if any(after[pid] > before[pid] for pid in after):
            raise NotAllowed("only an Admin raises their own approval level: ask an Admin")

    def _own_levels(self, actor: Any, team_ids: set[str], changes: list[tuple[str, str, int | None]] | None = None) -> dict[str, int]:
        """The level `actor` would approve at on every product, in these teams and with `changes` (product, subject,
        level or None) made: like Scope.level_for."""
        role = normalize_role(actor.role)
        cap, base = ROLE_MAX_LEVEL.get(role, 0), effective_level(role, actor.max_level)
        subjects = {f"user:{actor.id}", *(f"team:{t}" for t in team_ids)}
        with self.db.session() as s:
            products = set(s.scalars(select(Product.id)))
            rows = {(r.product_id, r.subject): r.max_level for r in s.scalars(select(ProductLevel).where(ProductLevel.subject.in_(subjects)))}
        for pid, subj, lvl in changes or []:
            if subj in subjects:
                rows.pop((pid, subj), None)
                if lvl is not None:
                    rows[(pid, subj)] = int(lvl)
        mine = {pid: lvl for (pid, subj), lvl in rows.items() if subj.startswith("user:")}
        teams: dict[str, int] = {}
        for (pid, subj), lvl in rows.items():
            if subj.startswith("team:"):
                teams[pid] = max(teams.get(pid, 0), lvl)
        return {pid: min(cap, mine[pid]) if pid in mine else min(cap, teams[pid]) if pid in teams else base for pid in products}

    # ----- per-product levels -----------------------------------------------------------

    def check_user_save(self, user_id: str, teams: list[str], levels: dict[str, int | None], *, by: str) -> None:
        """A person's access page saved as a whole: joining a team and clearing your own level on a product in the same
        save raises nobody's own level either. Writes nothing."""
        if user_id == by:
            self._no_rise(by, teams=set(teams), changes=[(pid, f"user:{by}", lvl) for pid, lvl in levels.items()])

    def set_level(self, product_id: str, *, max_level: int | None, by: str, user_id: str | None = None,
                  team_id: str | None = None, dry_run: bool = False, checked: bool = False) -> None:
        """Set (or with max_level None, remove) a person's or a team's level on one product. `dry_run` checks the
        change and writes nothing; `checked`: the caller checked the whole save (check_team_save, check_user_save)."""
        if (user_id is None) == (team_id is None):
            raise AccountError("a level is for one person or one team")
        if max_level is not None and not 0 <= int(max_level) <= 5:
            raise AccountError("levels go from L0 to L5")
        subject = f"user:{user_id}" if user_id else f"team:{team_id}"
        affected = [user_id] if user_id else (self.members(team_id) if team_id else [])
        for uid in affected:
            self._may(by, uid)
        if by in affected and not checked:
            self._no_rise(by, change=(product_id, subject, max_level))
        self._products_within_reach(by, [product_id])
        with self.db.session() as s:
            if s.get(Product, product_id) is None:
                raise AccountError("no such product")
            if user_id and self.accounts.get(user_id) is None:
                raise AccountError("no such account")
            if team_id and s.get(Team, team_id) is None:
                raise AccountError("no such team")
            if dry_run:
                return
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

    # ----- projects and inboxes per person -------------------------------------------------

    def set_user_projects(self, user_id: str, product_ids: list[str], *, by: str, dry_run: bool = False) -> None:
        self._may(by, user_id)
        self._within_reach(by, user_id, product_ids)
        if dry_run:
            return
        set_user_projects(self.db, user_id, product_ids, by=by, org_id=self.org_id)

    def _within_reach(self, by: str, user_id: str, product_ids: list[str]) -> None:
        """Someone who manages People but doesn't see every product (an Engineer an Admin let manage People) gives
        only products they work themselves, to themselves included: managing People never widens their own reach."""
        self._products_within_reach(by, sorted(set(product_ids) - set(user_projects(self.db, user_id))))

    def _scoped_actor(self, by: str | None) -> Any:
        """The account `by`, when it sees only some products (None for Admins, those who see all, and Athena itself)."""
        actor = self._acting(by)
        if actor is None or sees_all(actor) or normalize_role(actor.role) == "admin":
            return None
        return actor

    def _products_within_reach(self, by: str, added: list[str]) -> None:
        """Products given to someone (directly, through a team, or as a level) are ones `by` works themselves."""
        actor = self._scoped_actor(by)
        if actor is None or not added:
            return
        mine = set(user_projects(self.db, by)) | {p.id for p in projects_for(self.db, principal_of(actor), team_scope=True)}
        if set(added) - mine:
            raise NotAllowed("you can only give products you work yourself: ask an Admin or someone who sees every product")

    def user_projects(self, user_id: str) -> list[str]:
        return user_projects(self.db, user_id)

    def narrowed_inboxes(self, by: str) -> set[str]:
        """The inboxes `by` is narrowed to when they see only some products and some inboxes; empty otherwise."""
        return set(user_inboxes(self.db, by)) if self._scoped_actor(by) is not None else set()

    def set_user_inboxes(self, user_id: str, connectors: list[str], *, by: str, dry_run: bool = False) -> None:
        """Someone narrowed to some inboxes gives only inboxes they work themselves; an inbox the person already has
        stays, and narrowing someone who has every inbox ([]) to a list is always theirs to do."""
        self._may(by, user_id)
        actor = self._scoped_actor(by)
        own = set(user_inboxes(self.db, by)) if actor is not None else set()
        wanted = {c.strip() for c in connectors if c and c.strip()}
        had = set(user_inboxes(self.db, user_id))
        if own and (not wanted or (had and wanted - own - had)):  # [] is every inbox: wider than someone narrowed
            raise NotAllowed("you can only give inboxes you work yourself: ask an Admin or someone who sees every product")
        if dry_run:
            return
        set_user_inboxes(self.db, user_id, connectors, by=by, org_id=self.org_id)

    def user_inboxes(self, user_id: str) -> list[str]:
        return user_inboxes(self.db, user_id)

    def projects_for(self, principal: Principal | None) -> list[Product]:
        return projects_for(self.db, principal, team_scope=True)

    def scope(self, principal: Principal | None) -> Scope:
        if principal is None:
            return Scope(None, everything=False, cases=False)
        team_ids = {t.id for t in self.teams_of(principal.id)}
        everything = sees_all(principal)  # Admins, Leads and Viewers: every product and inbox, personal connectors too
        with self.db.session() as s:
            if everything:
                product_ids = set(s.scalars(select(Product.id)))
            else:
                product_ids = set(s.scalars(select(TeamProduct.product_id).where(TeamProduct.team_id.in_(team_ids)))) if team_ids else set()
                product_ids |= set(s.scalars(select(ProjectMember.product_id).where(ProjectMember.user_id == principal.id)))
            levels = self._levels(s, principal, product_ids, team_ids)
            if everything:
                return Scope(principal, everything=True, levels=levels)
            inboxes = frozenset(s.scalars(select(InboxMember.connector).where(InboxMember.user_id == principal.id)))
            names: set[str] = set()
            for p in s.scalars(select(Product).where(Product.id.in_(product_ids))) if product_ids else []:
                names.update(n for n in (p.slug, p.name, (p.name or "").lower()) if n)
        hidden = frozenset(name for name, (owner, shared) in self.connector_access().items()
                           if owner != principal.id and (shared is None or shared not in team_ids))
        settings = self.accounts.settings()
        mailboxes, mailbox_connectors = self.mailbox_rule(principal, product_ids) if self.mailbox_rule else (None, frozenset())
        return Scope(principal, everything=False, products=frozenset(product_ids), product_names=frozenset(names),
                     unassigned=settings.unassigned_cases_visible, hidden_connectors=hidden, levels=levels,
                     inboxes=inboxes or None, mailboxes=mailboxes, mailbox_connectors=mailbox_connectors)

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


# ----- projects and inboxes per person (also used without team_scope) -------------------------


def user_projects(db: Database, user_id: str) -> list[str]:
    with db.session() as s:
        return sorted(s.scalars(select(ProjectMember.product_id).where(ProjectMember.user_id == user_id)))


def set_user_projects(db: Database, user_id: str, product_ids: list[str], *, by: str, org_id: str = "default") -> None:
    """Replace a person's directly assigned products. Unknown product ids are refused."""
    wanted = sorted(set(product_ids))
    with db.session() as s:
        known = set(s.scalars(select(Product.id).where(Product.id.in_(wanted)))) if wanted else set()
        missing = [p for p in wanted if p not in known]
        if missing:
            raise AccountError(f"no such product: {', '.join(missing)}")
        s.execute(delete(ProjectMember).where(ProjectMember.user_id == user_id))
        for pid in wanted:
            s.add(ProjectMember(product_id=pid, user_id=user_id, added_by=by))
    db.audit(org_id, by, "access.user_projects_set", user_id=user_id, product_ids=wanted)


def user_inboxes(db: Database, user_id: str) -> list[str]:
    with db.session() as s:
        return sorted(s.scalars(select(InboxMember.connector).where(InboxMember.user_id == user_id)))


def set_user_inboxes(db: Database, user_id: str, connectors: list[str], *, by: str, org_id: str = "default") -> None:
    """Replace the inboxes (connector names) a person works. An empty list means every inbox of their projects."""
    wanted = sorted({c.strip() for c in connectors if c and c.strip()})
    with db.session() as s:
        s.execute(delete(InboxMember).where(InboxMember.user_id == user_id))
        for name in wanted:
            s.add(InboxMember(user_id=user_id, connector=name[:100], added_by=by))
    db.audit(org_id, by, "access.user_inboxes_set", user_id=user_id, connectors=wanted)


def project_members(db: Database, product_id: str) -> list[str]:
    """Everyone assigned to a project, directly or through a team that owns it."""
    with db.session() as s:
        direct = set(s.scalars(select(ProjectMember.user_id).where(ProjectMember.product_id == product_id)))
        teams = select(TeamProduct.team_id).where(TeamProduct.product_id == product_id)
        via = set(s.scalars(select(TeamUser.user_id).where(TeamUser.team_id.in_(teams))))
    return sorted(direct | via)


def projects_for(db: Database, principal: Principal | None, *, team_scope: bool) -> list[Product]:
    """The products a person works, for product switchers and their morning. Admins, Leads and Viewers: all.
    Engineers: their direct and team products. Without team_scope, someone with no assignment yet sees every product,
    as they see every case."""
    if principal is None:
        return []
    with db.session() as s:
        everything = list(s.scalars(select(Product).order_by(Product.name)))
        if sees_all(principal):
            return everything
        team_ids = list(s.scalars(select(TeamUser.team_id).where(TeamUser.user_id == principal.id)))
        mine = set(s.scalars(select(ProjectMember.product_id).where(ProjectMember.user_id == principal.id)))
        if team_ids:
            mine |= set(s.scalars(select(TeamProduct.product_id).where(TeamProduct.team_id.in_(team_ids))))
    if not mine and not team_scope:
        return everything
    return [p for p in everything if p.id in mine]
