"""Settings → People, round 6: promote, demote or change someone's role, with a confirmation that says exactly what
changes, and the same confirmation for the other one-person actions (disable, reset password, sign out everywhere,
turn off two-factor). Admins and Leads, like the rest of People (Viewers read it); a role change is a deliberate click
here, never a chat tool (skills/athena.md says so). Round 8: four roles (identity.ROLES), and a Lead never overrides an
Admin: an Admin's role and account are read-only to a Lead, and "Admin" isn't offered to them
(accounts.Accounts.check_actor refuses it too).

- GET  /settings/users/{id}/role?role=lead[&level=3][&lv:<project>=2]  the person page with the confirmation open.
                                                                         Nothing changes. The People list's "…" menu
                                                                         (Promote, Demote) links here too.
- POST /settings/users/{id}/role  {role, level, lv:<project>…, confirm=yes, token}  saves. Without confirm=yes it is the
                                                                         review again (JSON: 409 with the words).
- GET  /settings/users/{id}/disable|enable|reset-password|sign-out|reset-2fa  their confirmation; the POSTs are in
                                                                         web/people.py.

The approval level follows the existing model (accounts.effective_level, access.Access._levels): the account level is
the role's cap unless an Admin picks a lower one, and a person's own `product_levels` row on a project beats it there,
never above the role's cap. Per-project levels narrow what people approve only with `team_scope` on; the words say so.

Guards: the last enabled Admin is never demoted or disabled (accounts.update refuses too), a Lead never changes an
Admin or makes anyone one, someone demoting themselves is warned first, and reviewers listed in athena.yaml are read-only here (their role and level are changed
there; accounts.seed_from_reviewers applies them at start). Every change is audited under the Admin who made it, shows
in the person's history, and the person sees it in their notifications (notifications._roles). Sessions don't cache a
role: the console reads the account on every request, so open sessions use the new role from their next click.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .. import permissions
from ..accounts import ROLE_LABELS, ROLE_MAX_LEVEL, AccountError, effective_level, yaml_locked_words
from ..identity import ROLES, SEE_ALL_ROLES, normalize_role, read_only

if TYPE_CHECKING:
    from ..db_accounts import User
    from .people import People

PICKER = ROLES  # admin, lead, engineer, viewer: most power first
# One line each, as the user defined them (round 8); a role an Admin changed in Settings → Roles & permissions is
# described from its permissions instead (permissions.summary).
ROLE_LINES = permissions.RoleWords({
    "admin": "Has all access: every product and inbox, People and Settings. Approves up to L5.",
    "lead": "Has all access, but can’t override an Admin. Approves up to L4.",
    "engineer": "Works only the products an Admin or Lead gives them. Approves up to L3 there.",
    "viewer": "Sees everything an Admin sees, but can’t change anything.",
})
# What each role may do besides approving, in words that finish "Sam …". Since round 9 every check reads Settings →
# Roles & permissions (permissions.py); ROLE_CAN is round 8's words for the defaults, role_can() reads a changed role.
CAN = {
    "every_product": "sees every product and inbox",
    "people": "manages People and Settings",
    "people_not_admins": "manages People and Settings (never an Admin’s account)",
    "connections": "looks after connections and Health",
    "goals": "sets goals, routines and knowledge",
    "admin_pages": "sees the Admin pages (People, Settings, connections, Health)",
    "assigned": "sees only the products an Admin or Lead gives them",
    "cases": "works their products’ cases",
    "read_only": "changes nothing",
}
ROLE_CAN = {
    "admin": ("every_product", "people", "connections", "goals"),
    "lead": ("every_product", "people_not_admins", "connections", "goals"),
    "engineer": ("assigned", "cases"),
    "viewer": ("every_product", "admin_pages", "read_only"),
}
CAN.update({"people_only": "manages People (never an Admin’s account)", "settings": "changes Settings",
            "goals_only": "sets goals and routines", "knowledge": "adds and verifies knowledge",
            "products": "adds and edits products", "cases_all": "works cases on every product"})


def role_can(role: str) -> tuple[str, ...]:
    """What a role may do besides approving (keys of CAN): round 8's words while it keeps its default permissions,
    else read from Settings → Roles & permissions."""
    role = normalize_role(role)
    if role == "admin" or permissions.is_default(role):
        return ROLE_CAN.get(role, ())
    has = lambda k: permissions.allows(role, k)  # noqa: E731
    out = ["every_product" if has("see_all") else "assigned"]
    if read_only(role):
        return (*out, *(["admin_pages"] if has("see_all") else []), "read_only")
    if has("people") and has("settings"):
        out.append("people_not_admins")
    elif has("people"):
        out.append("people_only")
    elif has("settings"):
        out.append("settings")
    if has("connections"):
        out.append("connections")
    if has("goals"):
        out.append("goals" if has("knowledge") else "goals_only")
    elif has("knowledge"):
        out.append("knowledge")
    if has("products"):
        out.append("products")
    if has("work_cases"):
        out.append("cases_all" if has("see_all") else "cases")
    if has("see_all") and len(out) == 1:
        out.append("admin_pages")
    return tuple(out)
# The People list's shortcuts: one step up or down the approval ladder.
PROMOTE_TO = {"viewer": "engineer", "engineer": "lead", "lead": "admin"}
DEMOTE_TO = {"admin": "lead", "lead": "engineer", "engineer": "viewer"}
VERBS = ("disable", "enable", "reset-password", "sign-out", "reset-2fa", "delete")  # the other confirmations


def label(role: str) -> str:
    return ROLE_LABELS.get(role, role)


def a_role(role: str) -> str:
    word = label(role)
    return ("an " if word[:1] in "AEIOU" else "a ") + word


def direction(old: str, new: str) -> str:
    """promote | demote | change: by how much each role may approve (an Admin's L5 down to the roles that never do)."""
    if old == new:
        return "same"
    a, b = ROLE_MAX_LEVEL.get(normalize_role(old), 0), ROLE_MAX_LEVEL.get(normalize_role(new), 0)
    return "promote" if b > a else "demote" if b < a else "change"


VERB_WORDS = {"promote": "Promote", "demote": "Demote", "change": "Change", "same": "Keep"}


def cap_words(role: str) -> str:
    cap = ROLE_MAX_LEVEL.get(role, 0)
    return f"Up to L{cap}" if cap else "Never approves"


def upper1(text: str) -> str:
    """The first letter in capitals, the rest as written ("approves up to L4 on Klasio" → "Approves up to L4 on Klasio")."""
    return text[:1].upper() + text[1:]


def join(words: list[str]) -> str:
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1] if words else ""


def is_last_admin(people: People, u: User) -> bool:
    """Whether this is the only enabled Admin: demoting or disabling them would leave nobody to run Athena."""
    if u.role != "admin" or u.disabled:
        return False
    return not [a for a in people.accounts.admins() if a.id != u.id]


# ----- approval levels, before and after -------------------------------------------------------------------------


def _projects(people: People, u: User, role: str) -> list[tuple[str, str]]:
    """(id, name) of the products whose approvals the account works in this role: every product for an Admin, Lead or
    Viewer, or whenever per-person access isn't on yet (everyone sees everything then); else (an Engineer) their own
    and their teams'."""
    products = people.athena.products.all()
    if role in SEE_ALL_ROLES or not people.enforced:
        return [(p.id, p.name or p.slug) for p in products]
    mine = people.project_ids(u.id)
    return [(p.id, p.name or p.slug) for p in products if p.id in mine]


def levels_on(people: People, u: User, role: str, account_level: int, own: dict[str, int]) -> list[tuple[str, int]]:
    """(project name, highest level they approve there) as access.Access._levels works it out."""
    cap = ROLE_MAX_LEVEL.get(role, 0)
    _, teams = people.levels(u.id)
    out = []
    for pid, name in _projects(people, u, role):
        if people.enforced and (pid in own or pid in teams):
            level = min(cap, own.get(pid, teams.get(pid, 0)))
        else:
            level = min(cap, account_level)
        out.append((name, level))
    return out


def approvals_words(people: People, u: User, role: str, account_level: int, own: dict[str, int]) -> str:
    """'approves up to L4 on Klasio and L2 on Dokan', 'approves up to L5 on every product', 'never approves'."""
    if ROLE_MAX_LEVEL.get(role, 0) == 0:
        return "never approves"
    pairs = levels_on(people, u, role, account_level, own)
    if not pairs:
        return f"approves up to L{account_level} once they have a product (none yet)"
    if not any(level for _, level in pairs):
        return "approves nothing (L0 everywhere)"
    if role in SEE_ALL_ROLES or not people.enforced:
        if len({level for _, level in pairs}) == 1:
            return f"approves up to L{pairs[0][1]} on every product"
    by: dict[int, list[str]] = {}
    for name, level in pairs:
        by.setdefault(level, []).append(name)
    parts = [f"L{level} on {join(names)}" for level, names in sorted(by.items(), reverse=True)]
    return "approves up to " + join(parts)


# ----- the Role card --------------------------------------------------------------------------------------------


def picker_for(people: People, viewer_id: str) -> tuple[str, ...]:
    """The roles someone may give: all four for an Admin; a Lead never makes anyone an Admin."""
    actor = people.accounts.get(viewer_id)
    if actor is not None and normalize_role(actor.role) != "admin":
        return tuple(r for r in PICKER if r != "admin")
    return PICKER


def role_card(people: People, u: User, viewer_id: str) -> dict[str, Any]:
    """The person page's Role card: their role in words, what it may do, and the picker (none when the one looking may
    not change this person: a Viewer, or a Lead looking at an Admin)."""
    role = normalize_role(u.role)
    level = effective_level(role, u.max_level)
    own, _ = people.levels(u.id)
    last = is_last_admin(people, u)
    yaml = people.accounts.yaml_locked(u)
    actor = people.accounts.get(viewer_id)
    locked = (actor is not None and read_only(actor)) or not people.accounts.may_change(viewer_id, u)
    options = []
    for r in picker_for(people, viewer_id):
        way = direction(role, r)
        why = ""
        if last and r != "admin":
            why = "the only enabled Admin"
        options.append({"role": r, "label": label(r), "line": ROLE_LINES[r], "cap": ROLE_MAX_LEVEL[r], "cap_words": cap_words(r),
                        "way": way, "verb": VERB_WORDS[way], "current": r == role, "disabled": bool(why), "why": why})
    projects = [{"id": pid, "name": name, "own": own.get(pid)} for pid, name in _projects(people, u, role)] \
        if people.enforced and role != "admin" else []
    may_promote = PROMOTE_TO.get(role) if not (yaml or locked) else None
    return {
        "role": role, "label": label(role), "a_role": a_role(role), "line": ROLE_LINES.get(role, ""),
        "can": [CAN[k] for k in role_can(role)], "approvals": approvals_words(people, u, role, level, own),
        "level": level, "cap": ROLE_MAX_LEVEL.get(role, 0), "custom_level": level != ROLE_MAX_LEVEL.get(role, 0),
        "options": options, "projects": projects, "last_admin": last, "yaml": yaml, "locked": locked,
        "yaml_words": yaml_locked_words(u.id) if yaml else "", "is_self": u.id == viewer_id,
        "promote": may_promote if may_promote in {o["role"] for o in options} else None,
        "demote": DEMOTE_TO.get(role) if not (yaml or last or locked) else None,
    }


# ----- a role change, in words, before it is saved --------------------------------------------------------------


def _int(raw: Any, what: str) -> int | None:
    text = str(raw if raw is not None else "").strip()
    if text in ("", "default", "same"):
        return None
    try:
        n = int(text.removeprefix("L"))
    except ValueError:
        raise AccountError(f"{what} is a level from L0 to L5") from None
    if not 0 <= n <= 5:
        raise AccountError(f"{what} is a level from L0 to L5")
    return n


def plan(people: People, u: User, viewer_id: str, viewer_name: str, form: Any) -> dict[str, Any]:
    """What saving this role form would change, in words, or an AccountError saying why it can't be done.
    `form` has role, level ("" = the role's default) and lv:<project id> ("keep", "" = their account level, or a level)."""
    new = str(form.get("role") or "").strip()
    new = normalize_role(new, default="") if new else ""
    if new not in ROLES:
        raise AccountError("pick one of the four roles: " + ", ".join(label(r) for r in PICKER))
    people.accounts.check_actor(viewer_id, u, role=new)  # a Lead never changes an Admin or makes one (NotAllowed)
    if people.accounts.yaml_locked(u):
        raise AccountError(yaml_locked_words(u.id))
    old = normalize_role(u.role)
    cap = ROLE_MAX_LEVEL[new]
    first, name = _first(u), u.name or u.email or u.id
    wanted = _int(form.get("level"), "The approval level")
    if wanted is not None and wanted > cap:
        raise AccountError(f"{upper1(a_role(new))} approves at most L{cap}" if cap else
                           f"{upper1(a_role(new))} never approves, so there is no level to pick")
    level = cap if wanted is None else wanted
    old_level = effective_level(old, u.max_level)
    is_self = u.id == viewer_id
    way = direction(old, new)
    if old == "admin" and new != "admin" and is_last_admin(people, u):
        raise AccountError(f"{first} is the only enabled Admin: make someone else an Admin first, then change "
                           f"{'your' if is_self else 'their'} role")

    # per-product levels: only for roles that approve (an Admin's own rows are cleared)
    own_before, _ = people.levels(u.id)
    own_after = dict(own_before)
    project_changes: list[tuple[str, int | None]] = []
    names = dict(_projects(people, u, new)) if people.enforced else {}
    if new == "admin":
        project_changes = [(pid, None) for pid in own_before]
        own_after = {}
    elif cap and people.enforced:
        for pid in names:
            raw = form.get(f"lv:{pid}")
            if raw is None or str(raw).strip() == "keep":
                continue
            value = _int(raw, f"The level on {names[pid]}")
            value = None if value is None else min(value, cap)
            if value is None and pid in own_before:
                project_changes.append((pid, None))
                own_after.pop(pid)
            elif value is not None and own_before.get(pid) != value:
                project_changes.append((pid, value))
                own_after[pid] = value

    before = approvals_words(people, u, old, old_level, own_before)
    after = approvals_words(people, u, new, level, own_after)
    nothing = new == old and level == old_level and not project_changes
    rows = []
    if new != old:
        rows.append(("Role", label(old), label(new)))
    if before != after:
        rows.append(("Approvals", upper1(before), upper1(after)))
    gains = [CAN[k] for k in role_can(new) if k not in role_can(old)]
    losses = [CAN[k] for k in role_can(old) if k not in role_can(new)]
    if ROLE_MAX_LEVEL.get(old, 0) and not cap:
        losses.insert(0, "approves anything")
    sentence = f"{first} becomes {a_role(new)}: " + join([after, *[CAN[k] for k in role_can(new)]]) + "." if new != old else \
        f"{first} stays {a_role(new)} and {after}."
    cleared = [names.get(pid, pid) for pid, value in project_changes if value is None and new == "admin"]
    warnings = []
    if is_self and (way == "demote" or (old == "admin" and new != "admin")):
        loses = {"lead": "you keep People and Settings but can’t change an Admin’s account",
                 "viewer": "you still see everything but can’t change anything, this page included",
                 "engineer": "you lose People and Settings, this page included"}.get(new, "you lose People and Settings")
        again = "only another Admin can make you an Admin again" if old == "admin" else \
            f"only an Admin or another Lead can make you {a_role(old)} again"
        warnings.append(f"You are demoting yourself. As {a_role(new)} {loses} as soon as you save, and {again}.")
    elif is_self and new == old and level < old_level:
        who_else = "another Admin" if old == "admin" else "an Admin or another Lead"
        warnings.append(f"You are lowering your own approval level to L{level}. Only {who_else} can raise it again.")
    if way == "demote" and ROLE_MAX_LEVEL.get(old, 0) > cap and cap:
        warnings.append(f"Drafts already waiting above L{cap} stay waiting for someone cleared for them.")
    if new == "admin" and not is_self:
        warnings.append(f"{first} will see every product and inbox and can change anyone’s access, yours included.")
    elif new == "lead" and old != "lead" and not is_self:
        warnings.append(f"{first} will see every product and inbox and can change anyone’s access except an Admin’s.")
    if new == old:
        title = f"Change {first}’s approval level?" if not is_self else "Change your approval level?"
        button = "Save the level"
    else:
        title = (f"{VERB_WORDS[way]} {name} to {label(new)}?" if way != "change" else f"Make {name} {a_role(new)}?") \
            if not is_self else f"{VERB_WORDS[way]} yourself to {label(new)}?"
        button = f"{VERB_WORDS[way]} {first}" if not is_self else f"{VERB_WORDS[way]} myself"
    then = [f"{first} gets a notification." if not is_self else "",
            f"{first}’s open sessions use the new role from their next click (the chat app checks within 30 seconds)."
            if not is_self else "Your open sessions use the new role from your next click.",
            f"Recorded in the audit log under {viewer_name}, and in {first}’s history."]
    if cleared:
        then.insert(0, f"Their own per-product levels ({join(cleared)}) are cleared: Admins approve on every product.")
    hidden = [("role", new), ("level", "" if wanted is None else str(wanted))]
    hidden += [(f"lv:{pid}", "" if value is None else str(value)) for pid, value in project_changes if new != "admin"]
    return {"kind": "role", "user": u, "first": first, "name": name, "from": old, "to": new, "way": way,
            "verb": VERB_WORDS[way], "level": level, "wanted": wanted, "project_changes": project_changes,
            "title": title, "sentence": sentence, "rows": rows, "gains": gains if new != old else [],
            "losses": losses if new != old else [], "warnings": warnings, "then": [t for t in then if t],
            "button": button, "danger": way == "demote" or (new == old and level < old_level), "nothing": nothing,
            "action": f"/settings/users/{u.id}/role", "hidden": hidden}


def apply(people: People, u: User, p: dict[str, Any], *, by: str) -> list[str]:
    """Save a plan (accounts.update and access.set_level audit each part). Returns what changed."""
    changed = []
    for pid, value in p["project_changes"]:  # checked first, so a refused level leaves the account as it was
        people.access.set_level(pid, max_level=value, by=by, user_id=u.id, dry_run=True)
    if p["to"] != u.role or p["level"] != effective_level(u.role, u.max_level):
        people.accounts.update(u.id, by=by, role=p["to"], max_level=p["level"])
        changed.append("role" if p["to"] != u.role else "level")
    for pid, value in p["project_changes"]:
        people.access.set_level(pid, max_level=value, by=by, user_id=u.id)
        changed.append(f"level:{pid}")
    return changed


# ----- the other confirmations ----------------------------------------------------------------------------------


def confirm_other(people: People, u: User, verb: str, viewer_id: str, viewer_name: str, settings: Any) -> dict[str, Any]:
    """Disable, enable, reset password, sign out everywhere, turn off two-factor: what happens, or an AccountError."""
    first, name = _first(u), u.name or u.email or u.id
    is_self = u.id == viewer_id
    if not is_self:
        people.accounts.check_actor(viewer_id, u)  # a Lead never changes an Admin's account (NotAllowed)
    logged = f"Recorded in the audit log under {viewer_name}, and in {first}’s history."
    base = {"kind": verb, "user": u, "first": first, "name": name, "rows": [], "gains": [], "losses": [], "warnings": [],
            "action": f"/settings/users/{u.id}/{verb}", "hidden": [], "danger": False, "nothing": False}
    if verb == "disable":
        if is_self:
            raise AccountError("you can't disable your own account")
        if u.disabled:
            raise AccountError(f"{first}’s account is already disabled")
        if is_last_admin(people, u):
            raise AccountError(f"{first} is the only enabled Admin: make someone else an Admin first")
        return {**base, "title": f"Disable {name}?", "button": f"Disable {first}", "danger": True,
                "sentence": f"{first} is signed out everywhere and can’t sign in, use a token or approve until you turn the "
                            f"account back on.",
                "then": ["Approvals they gave that haven’t been sent yet stop counting.",
                         "Turning it back on keeps every earlier record. To remove the account for good, use Delete.", logged]}
    if verb == "enable":
        if not u.disabled:
            raise AccountError(f"{first}’s account is already on")
        return {**base, "title": f"Turn {name}’s account back on?", "button": "Turn it back on",
                "sentence": f"{first} can sign in again with their password, as {a_role(u.role)}, with the access they had.",
                "then": [logged]}
    if verb == "reset-password":
        if is_self:
            raise AccountError("change your own password in Your account")
        if not u.email:
            raise AccountError("give the account an email address first: people sign in with it")
        hours = int(settings.temp_password_hours)
        return {**base, "title": f"Make a new temporary password for {name}?", "button": "Make a temporary password",
                "danger": bool(u.password_hash),
                "sentence": (f"{first}’s current password stops working and they are signed out everywhere. "
                             if u.password_hash else "") + "You see the new one once, here, to share with them yourself.",
                "then": [f"{first} chooses their own password at the next sign-in. Unused, it stops working after {hours} hours.",
                         "There is no self-service reset anywhere: not on the sign-in page, not by email.", logged]}
    if verb == "sign-out":
        n = people.open_sessions(u.id)
        if is_self:
            return {**base, "title": "Sign out your other sessions?", "button": "Sign out the others",
                    "sentence": "Every other browser and chat app where you are signed in is signed out now. This one stays.",
                    "then": [logged]}
        return {**base, "title": f"Sign {name} out everywhere?", "button": f"Sign {first} out", "danger": True,
                "sentence": f"{first} has {n} open session{'' if n == 1 else 's'}. Each one ends now, in the console and "
                            f"the chat app (within 30 seconds there). Their password stays the same.",
                "then": [logged]}
    if verb == "reset-2fa":
        if not u.totp_enabled:
            raise AccountError("two-factor sign-in isn't on for this account")
        return {**base, "title": f"Turn off two-factor sign-in for {name}?", "button": "Turn off two-factor",
                "danger": True, "sentence": f"{first} signs in with their password alone until they set it up again in "
                                            f"Your account. Do this when they lost their phone.",
                "then": [logged]}
    if verb == "delete":
        if is_self:
            raise AccountError("you can't delete your own account")
        if people.accounts.yaml_locked(u):
            raise AccountError(f"{first} is a reviewer in athena.yaml: remove them there first")
        if u.role == "admin" and not u.disabled and is_last_admin(people, u):
            raise AccountError(f"{first} is the only enabled Admin: make someone else an Admin first")
        return {**base, "title": f"Delete {name}?", "button": f"Delete {first}", "danger": True,
                "sentence": f"{first}’s account is removed for good: they are signed out everywhere and can’t sign in again. "
                            f"Their products, teams, connected AI and FreeScout sign-ins, calendars and tokens go with it.",
                "then": ["Cases assigned to them become unassigned.",
                         "The audit log keeps what they did, under their name. This can’t be undone; invite them again to "
                         "give them a new account.", f"Recorded in the audit log under {viewer_name}."]}
    raise AccountError("nothing to confirm")


def _first(u: Any) -> str:
    from .people import first_name

    return first_name(u)
