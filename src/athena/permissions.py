"""Roles & permissions (round 9): what a Lead, an Engineer and a Viewer may do, set by an Admin in Settings → Roles &
permissions. The defaults:

- Admin:    everything; approves up to L5. Fixed: no setting changes what an Admin may do.
- Lead:     everything but an Admin's account; approves up to L4.
- Engineer: only the products an Admin or Lead assigned; works their cases, looks after those products (knowledge,
  goals, sources, settings, inboxes); approves up to L3 there. Where nobody is limited to some products (team_scope
  off), looking after products starts off instead: it would reach every product (UNSCOPED).
- Viewer:   sees everything, changes nothing.

Every check asks here, never a role name: `allows(person, "people")`, `cap(role)`, `opens(person, path)`.
identity.sees_all/read_only/can_manage and the live role sets (identity.SEE_ALL_ROLES, accounts.ROLE_MAX_LEVEL…) read
from it too, so code that still says `role in SEE_ALL_ROLES` follows the configuration. The callers: web/auth.py (the
central write guard and the Admin pages), access.py and scope.py (who sees which product, per-product levels),
accounts.py (approval caps, who changes whose account), policy.py (who approves), tools.py, commands.py and
remote_mcp.py (chat), chatsetup.py, the console pages (routines, goals, products, knowledge, connections, services,
watched pages, Health, Configuration, People) and the chat app (`can` in /api/auth/session and /api/me).

Guardrails no setting changes (GUARDRAILS, also shown on the page):
- Admins always have everything: `allows` answers yes for an Admin before reading anything.
- Only Admins change permissions: PermissionStore.save and .reset refuse anyone else.
- Only Admins change, disable, delete or reset an Admin, or make someone an Admin; nobody else changes someone above
  their own role or gives a role above their own (accounts.Accounts.check_actor).
- The athena.yaml reviewers block stays Admin-only (web/config_page.py).
- Only Admins and Leads lower the approval level of a destructive tool, or have fewer people approve an L5 action
  (tool_levels.py).
- Only Admins and Leads raise what a product lets Athena send on her own, or lower one of its approval levels, whoever
  holds "products" (web/products.py, automation/levels.py).
- Someone who sees only some products never takes an inbox that works for another one (web/products.py), and never
  changes what counts for every product (web/companions.py, web/routines.py).
- Nobody approves above L5: a cap is L0–L5.
- There is always at least one enabled Admin (accounts.Accounts._keep_an_admin).

Stored in the kv table (namespace "permissions", key "roles") as {role: {"perms": {key: bool}, "cap": int}}; anything
missing reads as its default, anything unknown is ignored. Read through a small cache that every save drops and that
is otherwise at most TTL seconds old (another process, such as the CLI, may have saved), so a change applies on the
next request, without a restart.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Set
from dataclasses import dataclass
from typing import Any

log = logging.getLogger("athena.permissions")

ADMIN = "admin"
CONFIGURABLE = ("lead", "engineer", "viewer")  # the roles an Admin configures (an Admin's own is fixed)
ALL_ROLES = (ADMIN, *CONFIGURABLE)  # identity.ROLES, most power first
RANK = {"admin": 3, "lead": 2, "engineer": 1, "viewer": 0}  # who may change whom (accounts.Accounts.check_actor)
TOP_LEVEL = 5  # nobody approves above L5
NS, KEY = "permissions", "roles"
TTL = 5.0  # seconds a read configuration is trusted before it is read again (a save here drops it at once)


@dataclass(frozen=True)
class Permission:
    key: str
    group: str
    label: str
    line: str  # one line: what it allows, and what "off" means where that isn't obvious
    lead: bool
    engineer: bool
    viewer: bool
    changes: bool = True  # a change: off whenever "Changes anything at all" is off

    def default(self, role: str) -> bool:
        return bool(getattr(self, role))


# The permission list, from the checks the code makes (one row each on the page). Everything an Engineer holds counts on
# their own products only.
PERMISSIONS: tuple[Permission, ...] = (
    Permission("see_all", "Seeing", "Sees every product",
               "Every product, inbox and case, and the Admin pages (People, Settings, Health) to read. Off: only the "
               "products an Admin or Lead assigned them.", True, False, True, changes=False),
    Permission("work_cases", "Daily work", "Works cases",
               "Triages, assigns and takes cases, adds notes, asks Athena to work a case, and proposes knowledge.",
               True, True, False),
    Permission("approve", "Daily work", "Approves customer replies",
               "Approves, edits or rejects drafts and actions, up to the approval cap below (an Admin or Lead may set "
               "it lower per person and product).", True, True, False),
    Permission("chat_tools", "Daily work", "Chats with tools that change things",
               "In chat, Athena makes changes for them (notes, drafts, setup), each after their own OK. Off: their chat "
               "only reads.", True, True, False),
    Permission("knowledge", "Looking after Athena", "Adds and verifies knowledge",
               "What they add is verified at once; they verify, edit, place and retire others’ entries. Off: what they "
               "add waits as a proposal.", True, True, False),
    Permission("goals", "Looking after Athena", "Sets goals, routines and watched pages",
               "A product’s goals, routines and tech watch, and the pages Athena watches. That includes switching on routines "
               "that message customers without a person approving, like the instant acknowledgment and the survey.", True, True, False),
    Permission("products", "Looking after Athena", "Adds and edits products",
               "Adds products and changes their sources, settings and inboxes. Who works them needs Manages People. "
               "Only Admins and Leads let Athena send more on her own; anyone with this can turn it down.", True, True, False),
    Permission("people", "Running the team", "Manages People",
               "Invites people, changes their roles, products and approval levels, resets and disables accounts. Never "
               "an Admin’s account, and never above their own role.", True, False, False),
    Permission("settings", "Running the team", "Changes Settings and Configuration",
               "Access rules, Configuration (never athena.yaml’s reviewers), data retention, Background and the setup "
               "wizard.", True, False, False),
    Permission("connections", "Running the team", "Manages connections, services and Health",
               "Adds, tests and removes connections, the team’s voice and services (n8n, monitoring), and runs Health "
               "checks.", True, False, False),
    Permission("change", "Everything", "Changes anything at all",
               "Off: read-only, like a Viewer by default. Every change is refused, whatever else is on; their own "
               "password, two-factor and chat still work.", True, True, False, changes=False),
)
BY_KEY = {p.key: p for p in PERMISSIONS}
KEYS = tuple(BY_KEY)
DEFAULT_CAPS = {"admin": 5, "lead": 4, "engineer": 3, "viewer": 0}
# Areas of the console: a write under one of these paths needs the permission (web/auth.py WebAuth.require), and an
# Admin page under them opens for people who hold it or who see every product (WebAuth.require_admin, `opens`).
AREAS: dict[str, tuple[str, ...]] = {
    "people": ("/settings/users", "/api/users", "/settings/teams", "/api/teams", "/api/product-levels",
               "/settings/freescout-access", "/settings/sign-ins", "/api/auth/events"),
    "settings": ("/settings/access", "/api/access", "/settings/config", "/settings/retention", "/api/retention",
                 "/settings/background", "/api/background", "/settings/roles", "/api/permissions", "/setup", "/api/setup"),
    "connections": ("/settings/connections", "/settings/connectors", "/api/connectors", "/settings/services",
                    "/api/services", "/settings/health", "/api/health", "/api/n8n-tools", "/settings/webhooks",
                    "/api/webhook-endpoints"),
    "goals": ("/settings/routines", "/routines", "/api/routines", "/watched-pages", "/api/watched-pages"),
    "products": ("/settings/projects",),  # the product pages themselves (/products/…) check "products" per action
}
# The guardrails no setting changes, as the page says them.
GUARDRAILS = (
    "Admins always have everything, and approve up to L5.",
    "Only Admins change these permissions.",
    "Only Admins change, disable, delete or reset an Admin, or make someone an Admin. Nobody else changes someone "
    "above their own role or gives a role above their own.",
    "The reviewers in athena.yaml (Settings → Configuration) stay Admin-only.",
    "Only Admins and Leads lower the approval level of a destructive tool, or reduce how many people approve an L5 action, "
    "whoever may change settings.",
    "Only Admins and Leads raise what a product lets Athena send on her own, or lower one of its approval levels.",
    "Someone who sees only some products never takes an inbox that works for another product.",
    "Nobody approves above L5.",
    "There is always at least one enabled Admin.",
)


class PermissionsError(Exception):
    """A refused or invalid change; the message is safe to show. `status`: 403 (not allowed) or 422 (invalid)."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class RoleConfig:
    perms: Mapping[str, bool]
    cap: int

    def as_dict(self) -> dict[str, Any]:
        return {"perms": {k: bool(self.perms.get(k, False)) for k in KEYS}, "cap": self.cap}


def defaults() -> dict[str, RoleConfig]:
    return {r: RoleConfig({p.key: p.default(r) for p in PERMISSIONS}, DEFAULT_CAPS[r]) for r in CONFIGURABLE}


DEFAULTS = defaults()
# Without per-product access (features: accounts and team_scope) an Engineer isn't limited to some products: these three
# would let them change every product. So they are off there until an Admin turns them on.
_OWN_PRODUCTS = ("knowledge", "goals", "products")
UNSCOPED = {**DEFAULTS, "engineer": RoleConfig({**DEFAULTS["engineer"].perms, **dict.fromkeys(_OWN_PRODUCTS, False)},
                                                       DEFAULT_CAPS["engineer"])}


def parse(raw: Any, base: Mapping[str, RoleConfig] | None = None) -> dict[str, RoleConfig]:
    """A stored configuration, with defaults for whatever is missing (or not a role, a permission or a level)."""
    out = dict(base or DEFAULTS)
    if not isinstance(raw, dict):
        return out
    for role in CONFIGURABLE:
        got = raw.get(role)
        if not isinstance(got, dict):
            continue
        perms = dict(out[role].perms)
        for key, value in (got.get("perms") or {}).items() if isinstance(got.get("perms"), dict) else ():
            if key in BY_KEY and isinstance(value, bool):
                perms[key] = value
        cap = got.get("cap", out[role].cap)
        cap = cap if isinstance(cap, int) and not isinstance(cap, bool) and 0 <= cap <= TOP_LEVEL else out[role].cap
        out[role] = RoleConfig(perms, cap)
    return out


# ----- the store --------------------------------------------------------------------------------------------------------


class PermissionStore:
    """The configuration in the database (kv permissions/roles). Saving is an Admin's only, and audited."""

    def __init__(self, db: Any, org_id: str = "default", *, per_product: bool = True):
        self.db = db
        self.org_id = org_id
        self.base = DEFAULTS if per_product else UNSCOPED  # per_product: Engineers see only their products (team_scope)
        # The role someone has right now; the runtime sets it to ask the accounts (identity.actor_role). A page's
        # Principal says what they were when its request started.
        self.role_of: Callable[[Any], str | None] = _role_of

    def _only_admins(self, actor: Any) -> None:
        if self.role_of(actor) != ADMIN:
            raise PermissionsError("Only Admins change permissions", 403)

    def read(self) -> dict[str, RoleConfig]:
        return parse(self.db.kv_get(NS, KEY), self.base)

    def save(self, wanted: Mapping[str, Mapping[str, Any]], *, actor: Any) -> list[dict[str, Any]]:
        """Apply {role: {"perms": {key: bool}, "cap": int}} (only what's given changes). Returns what changed, one
        entry per permission or cap, as audited. People who were at a role's old cap move with a raised one."""
        self._only_admins(actor)
        current = self.read()
        new: dict[str, RoleConfig] = {}
        for role, changes in wanted.items():
            if role == ADMIN:
                raise PermissionsError("An Admin always has everything: that column doesn't change", 422)
            if role not in CONFIGURABLE:
                raise PermissionsError(f"no such role: {role}. Roles: {', '.join(CONFIGURABLE)}", 422)
            if not isinstance(changes, Mapping):
                raise PermissionsError(f"{role}: expected {{perms, cap}}", 422)
            unknown = set(changes) - {"perms", "cap"}
            if unknown:
                raise PermissionsError(f"{role}: unknown field {', '.join(sorted(unknown))}", 422)
            if not isinstance(changes.get("perms") or {}, Mapping):
                raise PermissionsError(f"{role}: perms is {{permission: true|false}}", 422)
            perms = dict(current[role].perms)
            for key, value in (changes.get("perms") or {}).items():
                if key not in BY_KEY:
                    raise PermissionsError(f"no such permission: {key}", 422)
                if not isinstance(value, bool):
                    raise PermissionsError(f"{key}: on or off (true or false)", 422)
                perms[key] = value
            cap = current[role].cap
            if "cap" in changes:
                cap = _level(changes["cap"])
            new[role] = RoleConfig(perms, cap)
        return self._write({**current, **new}, current, actor=actor, action="permissions.updated")

    def reset(self, *, actor: Any) -> list[dict[str, Any]]:
        """Back to the defaults. Audited, with what changed."""
        self._only_admins(actor)
        return self._write(dict(self.base), self.read(), actor=actor, action="permissions.reset")

    def _write(self, after: dict[str, RoleConfig], before: dict[str, RoleConfig], *, actor: Any, action: str) -> list[dict[str, Any]]:
        changed = diff(before, after)
        stored = {r: self._choices(r, after[r]) for r in CONFIGURABLE if after[r] != self.base[r]}
        self.db.kv_set(NS, KEY, stored)
        moved = {}
        for role in CONFIGURABLE:
            if after[role].cap > before[role].cap:
                moved[role] = self._raise_levels(role, before[role].cap, after[role].cap)
        invalidate()
        who = getattr(actor, "id", None) or str(actor)
        if changed or action == "permissions.reset":
            extra = {"moved": {r: n for r, n in moved.items() if n}} if any(moved.values()) else {}
            self.db.audit(self.org_id, who, action, changes=changed, **extra)
        return changed

    def _choices(self, role: str, config: RoleConfig) -> dict[str, Any]:
        """What to store for a role: its cap, and the switches that aren't at their default. One at its default isn't
        written down as an Admin's choice, or it would stay on for every product when team_scope is turned off."""
        return {"perms": {k: on for k, on in config.as_dict()["perms"].items()
                          if on != self.base[role].perms[k] or on != DEFAULTS[role].perms[k]}, "cap": config.cap}

    def _raise_levels(self, role: str, old: int, new: int) -> int:
        """People at the role's old cap move up with it (an Admin's narrower level for one person stays)."""
        from sqlalchemy import inspect, text

        try:
            if "users" not in inspect(self.db.engine).get_table_names():
                return 0
            with self.db.session() as s:
                return s.execute(text("update users set max_level = :new where role = :role and max_level >= :old "
                                      "and max_level < :new"), {"new": new, "old": old, "role": role}).rowcount or 0
        except Exception:  # the cap is saved either way; a person's level can be raised in People
            log.exception("raising %s levels to L%s failed", role, new)
            return 0


def _level(value: Any) -> int:
    try:
        level = int(str(value).strip().upper().removeprefix("L"))
    except (TypeError, ValueError):
        raise PermissionsError("an approval cap is a level from L0 to L5", 422) from None
    if not 0 <= level <= TOP_LEVEL:
        raise PermissionsError("an approval cap is a level from L0 to L5: nobody approves above L5", 422)
    return level


def diff(before: Mapping[str, RoleConfig], after: Mapping[str, RoleConfig]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for role in CONFIGURABLE:
        for key in KEYS:
            a, b = bool(before[role].perms.get(key)), bool(after[role].perms.get(key))
            if a != b:
                out.append({"role": role, "permission": key, "from": a, "to": b})
        if before[role].cap != after[role].cap:
            out.append({"role": role, "permission": "cap", "from": before[role].cap, "to": after[role].cap})
    return out


# ----- the lookup -------------------------------------------------------------------------------------------------------

_store: PermissionStore | None = None
_cache: tuple[float, dict[str, RoleConfig]] | None = None
_lock = threading.Lock()


def use(store: PermissionStore | None) -> None:
    """Install the store (one Athena per process sets it at startup, as scope.use), or None without accounts (UNSCOPED)."""
    global _store, _cache
    with _lock:
        _store, _cache = store, None


def invalidate() -> None:
    global _cache
    _cache = None


def current() -> dict[str, RoleConfig]:
    """The configuration in force: cached, read again after a save or TTL seconds."""
    global _cache
    store, cached = _store, _cache
    if store is None:
        return UNSCOPED
    if cached is not None and time.monotonic() - cached[0] < TTL:
        return cached[1]
    try:
        config = store.read()
    except Exception:  # never fail a request over it: the last configuration read, else no more than was sure before
        log.exception("reading the permissions failed")
        config = cached[1] if cached is not None else UNSCOPED
    _cache = (time.monotonic(), config)
    return config


def _role_of(who: Any) -> str:
    """The role of a Principal, a users row, a Reviewer or a role name, as it is now (old names mapped); "" if none."""
    role = who if isinstance(who, str) else getattr(who, "role", None)
    if not role:
        return ""
    from .identity import normalize_role

    return normalize_role(role, default="")


def allows(who: Any, key: str) -> bool:
    """Whether this person (a Principal, a users row or a role name) may do `key`. An Admin may do everything; a
    change needs "change" too; approving needs a cap above L0. Anyone without a known role may do nothing."""
    role = _role_of(who)
    if role == ADMIN:
        return True
    if role not in CONFIGURABLE:
        return False
    perm = BY_KEY.get(key)
    if perm is None:
        raise KeyError(f"no such permission: {key}")
    config = current()[role]
    if not config.perms.get(key, False):
        return False
    if perm.changes and not config.perms.get("change", False):
        return False
    return key != "approve" or config.cap > 0


def known(who: Any) -> bool:
    """Whether this person has one of the four roles (a Reviewer from athena.yaml may have none)."""
    return _role_of(who) in ALL_ROLES


def lacks(who: Any, key: str) -> bool:
    """A known role without `key`: for refusals that, as before round 9, leave people without a role alone."""
    return _role_of(who) in CONFIGURABLE and not allows(who, key)


def triages_unassigned(who: Any) -> bool:
    """Who also takes the cases nobody is assigned to (their morning, quests and goals): those who see every product
    and work cases (Admins and Leads by default)."""
    return allows(who, "see_all") and allows(who, "work_cases")


def cap(who: Any) -> int:
    """The most this role (or person's role) may approve: L5 for an Admin, the configured cap for the others, 0 when
    they don't approve at all."""
    role = _role_of(who)
    if role == ADMIN:
        return TOP_LEVEL
    if role not in CONFIGURABLE:
        return 0
    return current()[role].cap if allows(role, "approve") else 0


def base() -> Mapping[str, RoleConfig]:
    """The defaults on this install: DEFAULTS, or UNSCOPED where nobody is limited to some products."""
    return _store.base if _store is not None else UNSCOPED


def is_default(role: str) -> bool:
    """Whether this role is as DEFAULTS has it, which is what the written words about roles describe (an Admin's always is)."""
    role = _role_of(role)
    return role not in CONFIGURABLE or current()[role] == DEFAULTS[role]


def effective(who: Any) -> dict[str, Any]:
    """What a person may do, for the chat app and pages: {key: bool…, "cap": int}."""
    return {**{k: allows(who, k) for k in KEYS}, "cap": cap(who)}


def holders(key: str) -> list[str]:
    return [r for r in ALL_ROLES if allows(r, key)]


def holders_words(key: str) -> str:
    """"Admins and Leads", "Admins, Leads and Viewers": the roles that may do `key`, for refusals."""
    names = [r.capitalize() + "s" for r in holders(key)]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def only_words(key: str) -> str:
    return f"only {holders_words(key)} can do that"


# ----- the console's areas ----------------------------------------------------------------------------------------------


def area_of(path: str) -> str | None:
    """The permission a console path belongs to (AREAS), or None."""
    for key, prefixes in AREAS.items():
        for prefix in prefixes:
            if path == prefix or path.startswith(prefix + "/"):
                return key
    return None


def opens(who: Any, path: str) -> bool:
    """Whether an Admin page opens for them: they see every product (and with it the Admin pages, read-only unless they
    may change them), or they hold the permission of the page's area. A page outside the areas is about the whole
    install, so looking after some products (goals, products) doesn't open it."""
    if allows(who, "see_all"):
        return True
    area = area_of(path)
    if area is not None:
        return allows(who, area)
    return any(allows(who, a) for a in ("people", "settings", "connections"))


ADMIN_PAGE_ROLES = ("admin", "lead", "viewer")  # web/ui.SettingsLink's default `roles`: the Admin pages


def opens_link(who: Any, href: str, roles: tuple[str, ...]) -> bool:
    """A Settings nav entry: the Admin pages' rule (`opens`) for the default roles; a link meant only for those who
    change something (roles without the Viewer, like Rerun setup) needs its area's permission."""
    role = _role_of(who)
    if role == ADMIN:
        return True
    if tuple(roles) == ADMIN_PAGE_ROLES:
        return opens(who, href)
    area = area_of(href)
    return allows(who, area) if area is not None else role in roles


# ----- live role sets ---------------------------------------------------------------------------------------------------


class RolesWith(Set):  # type: ignore[type-arg]
    """The roles that hold a permission right now (Admins always), as a read-only set: `role in SEE_ALL_ROLES` keeps
    working and follows the configuration. `holding=False`: the roles that don't. `readers=True`: the roles that read
    the permission's area, those who hold it or see every product."""

    def __init__(self, key: str, holding: bool = True, *, readers: bool = False):
        self.key, self.holding, self.readers = key, holding, readers

    def _has(self, role: str) -> bool:
        if self.readers and allows(role, "see_all"):
            return True
        return allows(role, self.key) == self.holding

    def __contains__(self, role: object) -> bool:
        name = _role_of(role) if isinstance(role, str) else ""
        return name in ALL_ROLES and self._has(name)

    def __iter__(self) -> Iterator[str]:
        return iter([r for r in ALL_ROLES if self._has(r)])

    def __len__(self) -> int:
        return len(list(iter(self)))

    def __hash__(self) -> int:
        return hash((self.key, self.holding, self.readers))

    def __repr__(self) -> str:
        return f"RolesWith({self.key!r}) = {set(self)}"


class Caps(Mapping):  # type: ignore[type-arg]
    """accounts.ROLE_MAX_LEVEL: the most each role approves right now (Admin 5; the others as configured, 0 when they
    don't approve). Compares equal to a plain dict of the same caps."""

    def __getitem__(self, role: str) -> int:
        if role not in ALL_ROLES:
            raise KeyError(role)
        return cap(role)

    def __iter__(self) -> Iterator[str]:
        return iter(ALL_ROLES)

    def __len__(self) -> int:
        return len(ALL_ROLES)

    def __repr__(self) -> str:
        return repr(dict(self))


# ----- words --------------------------------------------------------------------------------------------------------


class RoleWords(Mapping):  # type: ignore[type-arg]
    """Words about each role (People's pickers and notes): the written text while a role has its default permissions,
    else `custom(role)` (None: no words for it). Reads like the dict it replaces: words[role], words.get(role, "")."""

    def __init__(self, texts: Mapping[str, str], custom: Any = None):
        self.texts, self.custom = dict(texts), custom or summary

    def __getitem__(self, role: str) -> str:
        if role in self.texts and is_default(role):
            return self.texts[role]
        if role not in ALL_ROLES:
            raise KeyError(role)
        out = self.custom(role)
        if out is None:
            raise KeyError(role)
        return out

    def __iter__(self) -> Iterator[str]:
        return iter([r for r in ALL_ROLES if r in self])

    def __contains__(self, role: object) -> bool:
        try:
            self[role]  # type: ignore[index]
        except KeyError:
            return False
        return True

    def __len__(self) -> int:
        return len(list(iter(self)))


def summary(role: str) -> str:
    """One line for a role as configured, in the words of the People pickers: "Sees every product, works cases,
    manages People. Approves up to L4."."""
    role = _role_of(role)
    if role == ADMIN:
        return "Has all access: every product and inbox, People and Settings. Approves up to L5."
    parts = ["Sees every product" if allows(role, "see_all") else "Sees only the products an Admin or Lead gives them"]
    if not allows(role, "change"):
        parts.append("can’t change anything")
    else:
        parts += [BY_KEY[k].label[:1].lower() + BY_KEY[k].label[1:] for k in KEYS
                  if k not in ("see_all", "change", "approve") and allows(role, k)]
    n = cap(role)
    head = ", ".join(parts[:-1]) + " and " + parts[-1] if len(parts) > 1 else parts[0]
    return f"{head}. " + (f"Approves up to L{n}." if n else "Never approves.")
