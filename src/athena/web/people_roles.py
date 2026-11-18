"""Settings → People, round 6: promote, demote or change someone's role, with a confirmation that says exactly what
changes, and the same confirmation for the other one-person actions (disable, reset password, sign out everywhere,
turn off two-factor). Admins only, like the rest of People; a role change is an Admin's deliberate click here, never a
chat tool (skills/athena.md says so).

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

Guards: the last enabled Admin is never demoted or disabled (accounts.update refuses too), an Admin demoting
themselves is warned first, and reviewers listed in athena.yaml are read-only here (their role and level are changed
there; accounts.seed_from_reviewers applies them at start). Every change is audited under the Admin who made it, shows
in the person's history, and the person sees it in their notifications (notifications._roles). Sessions don't cache a
role: the console reads the account on every request, so open sessions use the new role from their next click.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ..accounts import ROLE_LABELS, ROLE_MAX_LEVEL, AccountError, effective_level, yaml_locked_words
from ..identity import ROLES

if TYPE_CHECKING:
    from ..db_accounts import User
    from .people import People

PICKER = ("admin", "lead", "support_engineer", "engineer", "viewer", "operator")  # most power first
ROLE_LINES = {
    "admin": "Everything: every project and inbox, People and Settings.",
    "lead": "Runs their projects: goals, routines, knowledge, and the riskier approvals.",
    "support_engineer": "Works their projects’ cases and approves each customer reply.",
    "engineer": "Sees only the cases assigned to them or whose engineering issue they own.",
    "viewer": "Reads their projects’ work without changing it.",
    "operator": "Looks after connections, Health and backups. Sees no cases.",
}
# What each role may do besides approving, in words that finish "Sam …". Checked against the code that decides:
# scope (access.py), goals and routines (web/routines.py LEAD_ROLES), knowledge (web/knowledge.py), connections and
# Health (web/connections.py MANAGERS, web/overview.py HEALTH_ROLES), People and Settings (auth.require_admin).
CAN = {
    "every_project": "sees every project and inbox",
    "people": "manages People and Settings",
    "connections": "looks after connections, Health and backups",
    "goals": "sets goals and routines for their projects",
    "knowledge": "verifies knowledge",
    "cases": "works their projects’ cases",
    "read_only": "reads their projects’ work without changing it",
    "assigned": "sees only the cases assigned to them or whose engineering issue they own",
    "no_cases": "sees no cases",
}
ROLE_CAN = {
    "admin": ("every_project", "people", "connections", "goals", "knowledge"),
    "lead": ("cases", "goals", "knowledge"),
    "support_engineer": ("cases",),
    "engineer": ("assigned",),
    "viewer": ("read_only",),
    "operator": ("no_cases", "connections"),
}
# The People list's shortcuts: one step up or down the approval ladder.
PROMOTE_TO = {"viewer": "support_engineer", "engineer": "support_engineer", "operator": "support_engineer",
              "support_engineer": "lead", "lead": "admin"}
DEMOTE_TO = {"admin": "lead", "lead": "support_engineer", "support_engineer": "viewer"}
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
    a, b = ROLE_MAX_LEVEL.get(old, 0), ROLE_MAX_LEVEL.get(new, 0)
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
    """(id, name) of the projects whose approvals the account works in this role: every project for an Admin, or
    whenever per-person access isn't on yet (everyone sees everything then); else their own and their teams'."""
    products = people.athena.products.all()
    if role == "admin" or not people.enforced:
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
    """'approves up to L4 on Klasio and L2 on Dokan', 'approves up to L5 on every project', 'never approves'."""
    if ROLE_MAX_LEVEL.get(role, 0) == 0:
        return "never approves"
    pairs = levels_on(people, u, role, account_level, own)
    if not pairs:
        return f"approves up to L{account_level} once they have a project (none yet)"
    if not any(level for _, level in pairs):
        return "approves nothing (L0 everywhere)"
    if role == "admin" or not people.enforced:
        if len({level for _, level in pairs}) == 1:
            return f"approves up to L{pairs[0][1]} on every project"
    by: dict[int, list[str]] = {}
    for name, level in pairs:
        by.setdefault(level, []).append(name)
    parts = [f"L{level} on {join(names)}" for level, names in sorted(by.items(), reverse=True)]
    return "approves up to " + join(parts)


# ----- the Role card --------------------------------------------------------------------------------------------


def role_card(people: People, u: User, viewer_id: str) -> dict[str, Any]:
    """The person page's Role card: their role in words, what it may do, and the picker."""
    role = u.role
    level = effective_level(role, u.max_level)
    own, _ = people.levels(u.id)
    last = is_last_admin(people, u)
    yaml = people.accounts.yaml_locked(u)
    options = []
    for r in PICKER:
        way = direction(role, r)
        why = ""
        if last and r != "admin":
            why = "the only enabled Admin"
        options.append({"role": r, "label": label(r), "line": ROLE_LINES[r], "cap": ROLE_MAX_LEVEL[r], "cap_words": cap_words(r),
                        "way": way, "verb": VERB_WORDS[way], "current": r == role, "disabled": bool(why), "why": why})
    projects = [{"id": pid, "name": name, "own": own.get(pid)} for pid, name in _projects(people, u, role)] \
        if people.enforced and role != "admin" else []
    return {
        "role": role, "label": label(role), "a_role": a_role(role), "line": ROLE_LINES.get(role, ""),
        "can": [CAN[k] for k in ROLE_CAN.get(role, ())], "approvals": approvals_words(people, u, role, level, own),
        "level": level, "cap": ROLE_MAX_LEVEL.get(role, 0), "custom_level": level != ROLE_MAX_LEVEL.get(role, 0),
        "options": options, "projects": projects, "last_admin": last, "yaml": yaml,
        "yaml_words": yaml_locked_words(u.id) if yaml else "", "is_self": u.id == viewer_id,
        "promote": PROMOTE_TO.get(role) if not yaml else None,
        "demote": DEMOTE_TO.get(role) if not (yaml or last) else None,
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
    if new not in ROLES:
        raise AccountError("pick one of the six roles: " + ", ".join(label(r) for r in PICKER))
    if people.accounts.yaml_locked(u):
        raise AccountError(yaml_locked_words(u.id))
    old = u.role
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

    # per-project levels: only for roles that approve on chosen projects (an Admin's own rows are cleared)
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
    gains = [CAN[k] for k in ROLE_CAN[new] if k not in ROLE_CAN.get(old, ())]
    losses = [CAN[k] for k in ROLE_CAN.get(old, ()) if k not in ROLE_CAN[new]]
    if ROLE_MAX_LEVEL.get(old, 0) and not cap:
        losses.insert(0, "approves anything")
    sentence = f"{first} becomes {a_role(new)}: " + join([after, *[CAN[k] for k in ROLE_CAN[new]]]) + "." if new != old else \
        f"{first} stays {a_role(new)} and {after}."
    cleared = [names.get(pid, pid) for pid, value in project_changes if value is None and new == "admin"]
    warnings = []
    if is_self and (way == "demote" or (old == "admin" and new != "admin")):
        warnings.append(f"You are demoting yourself. As {a_role(new)} you lose People and Settings as soon as you save, "
                        f"this page included, and only another Admin can make you an Admin again.")
    elif is_self and new == old and level < old_level:
        warnings.append(f"You are lowering your own approval level to L{level}. Only another Admin can raise it again.")
    if way == "demote" and ROLE_MAX_LEVEL.get(old, 0) > cap and cap:
        warnings.append(f"Drafts already waiting above L{cap} stay waiting for someone cleared for them.")
    if new == "admin" and not is_self:
        warnings.append(f"{first} will see every project and inbox and can change anyone’s access, yours included.")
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
        then.insert(0, f"Their own per-project levels ({join(cleared)}) are cleared: Admins approve on every project.")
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
                            f"Their projects, teams, connected AI and FreeScout sign-ins, calendars and tokens go with it.",
                "then": ["Cases assigned to them become unassigned.",
                         "The audit log keeps what they did, under their name. This can’t be undone; invite them again to "
                         "give them a new account.", f"Recorded in the audit log under {viewer_name}."]}
    raise AccountError("nothing to confirm")


def _first(u: Any) -> str:
    from .people import first_name

    return first_name(u)
