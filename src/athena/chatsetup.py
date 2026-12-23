"""Set Athena up by chatting (redesign round 3): goals, routines, watched pages, projects, who works which project,
a person's own hours and auto-send, feature flags and settings, and the setup checklist, all from the chat.

Every tool asks who is talking (the person in ToolContext: `ctx.operator`, else the reviewer marked `acp: true`) and
allows exactly what the matching console page allows, through the same services and the same role checks:
- Goals and routines: whoever sets them (Settings → Roles & permissions), on the products they see (web/goals.py and
  web/routines.py: can_manage, scope). Lowering a product's approval level: Admins and Leads (automation/levels.py).
- Watched pages: the same people, each for the products they see; Viewers read them (web/companions.py: page_product).
- Adding a product: whoever adds products (web/products.py: is_lead, product_reach.py), with product_onboarding on.
- Giving an Engineer products, feature flags and settings: Admins and Leads (Settings → People, Settings →
  Configuration). The setup wizard's steps: Admins.
- Viewers read everything and change nothing: tools.Toolbox.call refuses them every tool here that changes something.
- Working hours, time zone and auto-send: each person, for themselves only (Your profile); auto-send stays within what
  their projects and their Admin allow (web/profile.py: auto_send_state).
- The setup checklist: Admins mark the setup wizard's steps; everyone marks their own first-day steps.

Reads are L0. Changes are L3 (L4 for the Admin-only ones) and `confirm`: before anything changes, the person sees an
approval card in the chat with the change in plain words (Tool.preview), and only their own "allow" makes it. A change
never becomes a draft for someone else to approve. Creating accounts, resetting passwords and changing anyone's role or
approval level (promote, demote) stay in Settings → People, an Admin's or Lead's deliberate click with a confirmation (round 6,
web/people_roles.py), and customer replies are approved in Approvals by the person who reads them: no tool here does any
of these, and skills/athena.md tells Athena to say so and where.

Learning a new project takes minutes, so a project added from the chat app (`athena acp`, its own process) is handed to
the server's proactive loop (`tick`), which starts learning it, as the console's own "Add project" does in-process.
"""

from __future__ import annotations

import copy
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from sqlalchemy.exc import IntegrityError

from . import goals as goals_mod
from . import permissions, product_reach
from . import routines as routines_mod
from .accounts import ROLE_LABELS, AccountError
from .automation.levels import LevelError
from .config import FEATURES
from .config_layer import (
    LIVE,
    ConfigError,
    Form,
    NotAllowed,
    parse_path,
    parse_value,
    raw_get,
    spec_for,
)
from .db import Product, now
from .identity import actor_role, normalize_role, sees_all
from .policy import Level
from .products import auto_send_mode, slugify
from .profile import AUTO_SEND, DAY_NAMES, DAYS, Profile, ProfileError, get_profile, mark_onboarding, update_profile
from .scope import scope_for
from .tool_levels import FEWER_WORDS, LOWER_PRODUCT_WORDS, LOWER_WORDS, may_lower
from .tooling import Tool, ToolContext, schema

if TYPE_CHECKING:
    from .identity import Principal
    from .runtime import Athena

log = logging.getLogger("athena.chatsetup")

SOURCE = "setup"  # Tool.source of every tool here
UNSCOPED = ("proactive", "approved", "voice")  # Athena's own work: nobody is talking, so nothing here runs
LEARN = ("chatsetup", "learn")  # kv: {product id: {"by", "at"}}, projects waiting for the server to start learning them
# The kinds of source a chat can give a new project, each with its sync schedule (web/products.py PUBLIC_KINDS).
SOURCES = (("website", "nightly"), ("docs", "nightly"), ("status", "hourly"), ("pricing", "nightly"),
           ("changelog", "nightly"))
# A routine's per-project level is its draft kind's level (automation/levels.py, Settings → Levels). The others run at
# the level written in code.
ROUTINE_DRAFTS = {"followup_24h": "followup", "followup_72h": "followup", "release_followups": "followup",
                  "ack": "ack", "csat": "survey", "reviews": "review_invite"}
SEND_WORDS = {"off": "every reply waits for you", "routine": "routine replies only (verified, cited answers; no refunds, "
              "no promises)", "all": "all your customer replies"}
CHANGE_KINDS = ("toggle", "number", "select", "text", "long", "lines")  # settings a chat may change (no lists, no secrets)
RESTART = "Settings → Configuration → Restart Athena"


class Refusal(ValueError):
    """What the person may not do, or what's wrong with the request, in words they can act on."""


# ----- small helpers ---------------------------------------------------------------------------------------------------


def _names(products: list[Product]) -> str:
    return ", ".join(p.name or p.slug for p in products) or "none yet"


def _every(minutes: int) -> str:
    if minutes % 1440 == 0:
        n = minutes // 1440
        return "every day" if n == 1 else f"every {n} days"
    if minutes % 60 == 0:
        n = minutes // 60
        return "every hour" if n == 1 else f"every {n} hours"
    return f"every {minutes} minutes"


def _hours_text(p: Any) -> str:
    """Their week in words with the time zone: "Tue–Fri 11:00–20:00 · Sat 11:00–20:00 from home (Asia/Dhaka)"."""
    return f"{p.schedule_text()} ({p.timezone})"


def _day_words(p: Any, day: str) -> str:
    """"09:00–13:00 and 14:00–18:00 from home"."""
    from .profile import location_words, ranges_text

    where = location_words(p.location_on(day))
    return ranges_text(p.ranges_on(day)) + (f" {where}" if where else "")


def _day_names(days: list[str]) -> str:
    words = [DAY_NAMES[d] for d in days]
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1]


def _hours_change(before: Any, after: Any) -> str:
    """What changes, in words, after the new week: days that turn off or on, working hours switched, the time zone."""
    notes = []
    if before.hours_enabled != after.hours_enabled:
        notes.append("Working hours turn on" if after.hours_enabled else "Working hours turn off: Athena keeps no shift for you")
    if after.hours_enabled:
        was, now_on = set(before.working_days()), set(after.working_days())
        off = [d for d in DAYS if d in was - now_on]
        on = [d for d in DAYS if d in now_on - was]
        if off:
            notes.append(f"{_day_names(off)} {'becomes a day' if len(off) == 1 else 'become days'} off")
        if on:
            notes.append(f"{_day_names(on)} {'becomes a working day' if len(on) == 1 else 'become working days'}")
    if before.timezone != after.timezone:
        notes.append(f"Time zone {before.timezone} → {after.timezone}")
    return ". ".join(notes)


def _bool(value: str) -> bool:
    text = str(value).strip().lower()
    if text in ("true", "on", "yes", "1"):
        return True
    if text in ("false", "off", "no", "0"):
        return False
    raise Refusal(f"'{value}' isn't on or off: say true or false")


class ChatSetup:
    def __init__(self, athena: Athena):
        self.athena = athena
        self.org = athena.config.organization_id

    # ----- who is talking, and what they may reach -------------------------------------------------------------------

    def person(self, ctx: ToolContext) -> Principal:
        if ctx.origin in UNSCOPED:
            raise Refusal("Setup changes come from a person in a chat, not from Athena's own work.")
        who = ctx.operator or next((r.id for r in self.athena.config.reviewers if r.acp), None)
        p = self.athena.identity.get(who) if who else None
        if p is None:
            raise Refusal("I can't tell who you are in this conversation. Sign in to Athena's chat app and ask there.")
        return p

    def projects(self, p: Principal) -> list[Product]:
        """The projects this person can see, as the goals and routines pages list them."""
        scope = scope_for(p)
        return [x for x in self.athena.products.all() if scope.allows(x.id)]

    def project(self, p: Principal, ref: str | None) -> Product:
        mine = self.projects(p)
        wanted = (ref or "").strip()
        if not wanted:
            if len(mine) == 1:
                return mine[0]
            raise Refusal(f"Which product? Yours: {_names(mine)}.")
        found = self.athena.products.resolve(wanted) or self.athena.products.get(wanted)
        if found is None:
            low = wanted.lower()
            found = next((x for x in mine if (x.name or "").lower() == low or x.slug == slugify(wanted)), None)
        if found is None or found.id not in {x.id for x in mine}:
            raise Refusal(f"I can't find a product called '{wanted}' that you work. Yours: {_names(mine)}.")
        return found

    @staticmethod
    def manager(p: Principal, what: str) -> None:
        """Goals and routines: "Sets goals, routines and watched pages" (Settings → Roles & permissions)."""
        if not permissions.allows(p, "goals"):
            raise Refusal(f"Only {permissions.holders_words('goals')} change a product's {what}. You can see them with "
                          "show_projects; ask one of them to change them.")

    @staticmethod
    def admin(p: Principal, what: str, *, perm: str | None = "people") -> None:
        """Admins, and whoever holds `perm` (Settings → Roles & permissions: Leads by default). perm=None: Admins only."""
        if p.role == "admin" or (perm and permissions.allows(p, perm)):
            return
        who = permissions.holders_words(perm) if perm else "Admins"
        raise Refusal(f"Only {who} can {what}. Ask {'an Admin or Lead' if perm else 'an Admin'}, or see Settings in "
                      "the Athena tab.")

    def watches(self, p: Principal) -> tuple[Any, set[str] | None]:
        """The watched-pages store and the projects this person's watches may belong to (None: any)."""
        from .web.companions import WATCH_ROLES

        store = getattr(self.athena, "watches", None)
        if store is None:
            raise Refusal("Watched pages are off for this Athena (features.watched_pages). An Admin can turn them on.")
        if p.role not in WATCH_ROLES:  # a live view: who sees every product or sets watched pages
            raise Refusal(f"{permissions.holders_words('goals')} look after watched pages. Ask one of them to watch a page "
                          "for you.")
        scope = scope_for(p)
        return store, None if scope.everything or sees_all(p) else set(scope.products)

    def account(self, what: str) -> Any:
        accounts = getattr(self.athena, "accounts", None)
        if accounts is None:
            raise Refusal(f"{what} live on people's accounts, and accounts are off for this Athena (features.accounts).")
        return accounts

    # ----- reads -----------------------------------------------------------------------------------------------------

    def show_projects(self, i: dict[str, Any], ctx: ToolContext) -> Any:
        from .projects import project_state

        p = self.person(ctx)
        if i.get("project"):
            return self.project_detail(p, self.project(p, i["project"]))
        out = []
        for x in self.projects(p):
            rows = routines_mod.state(self.athena, x)
            gs = goals_mod.goals(self.athena, x.id)
            out.append({"project": x.name or x.slug, "slug": x.slug,
                        "learning": project_state(self.athena, x)["label"],
                        "auto_send_allowed": auto_send_mode(x.settings),
                        "goals": [f"{goals_mod.METRICS[g.metric].name}: {goals_mod.fmt(goals_mod.METRICS[g.metric], g.target)}"
                                  f"{'' if g.enabled else ' (off)'}" for g in gs if g.metric in goals_mod.METRICS],
                        "routines_on": f"{sum(1 for r in rows if r['on'])} of {len(rows)}"})
        if not out:
            return "You don't work any products yet. An Admin assigns them in Settings → People."
        return {"projects": out, "you_can_change": self._can(p)}

    def _can(self, p: Principal) -> str:
        return ("goals and routines of these products" if permissions.allows(p, "goals")
                else f"nothing here: {permissions.holders_words('goals')} change goals and routines")

    def project_detail(self, p: Principal, x: Product) -> dict[str, Any]:
        from .projects import project_state

        tz = goals_mod.person_timezone(self.athena, p.id)
        rows = goals_mod.goal_rows(self.athena, x.id, period="week", tz=tz)
        have = {r["metric"] for r in rows}
        routines = []
        for r in routines_mod.state(self.athena, x):
            level = r["level"]
            kind = ROUTINE_DRAFTS.get(r["id"])
            if kind:
                level = self.athena.levels.for_draft(kind, x.id, level)
            routines.append({"id": r["id"], "name": r["name"], "on": r["on"], "level": f"L{level}",
                             "waits_for_a_person": level >= self.athena.config.policy.human_approval_from,
                             "schedule": r["schedule"], "can_switch": r["switchable"],
                             **({"why_off": r["why_not"]} if r["why_not"] else {}),
                             **({"always_on": r["fixed"]} if r["fixed"] else {}),
                             "level_per_project": bool(kind)})
        watched = getattr(self.athena, "watches", None)
        return {
            "project": x.name or x.slug, "slug": x.slug, "learning": project_state(self.athena, x)["label"],
            "auto_send_allowed": auto_send_mode(x.settings),
            "goals_this_week": [{"metric": r["metric"], "name": r["name"], "target": r["target_text"], "on": r["enabled"],
                                 "now": r["now_text"], "progress_pct": r["pct"]} for r in rows],
            "goals_not_set": [{"metric": m.key, "name": m.name, "suggested_target": goals_mod.fmt(m, m.default)}
                              for m in goals_mod.available_metrics(self.athena.config) if m.key not in have],
            "routines": routines,
            **({"watched_pages": len(watched.all(product_ids={x.id}))} if watched is not None else {}),
            "you_can_change": self._can(p),
        }

    def list_watched_pages(self, i: dict[str, Any], ctx: ToolContext) -> Any:
        p = self.person(ctx)
        store, ids = self.watches(p)
        only = self.project(p, i["project"]).id if i.get("project") else None
        names = {x.id: x.name or x.slug for x in self.athena.products.all()}
        rows = [w for w in store.all(product_ids=ids) if only is None or w.product_id == only]
        if not rows:
            return "No watched pages yet." if only is None else "No watched pages for that product yet."
        return [{"id": w.id, "label": w.label or w.url, "url": w.url, "project": names.get(w.product_id or "", "none"),
                 "checked": _every(int(w.every_minutes or 60)), "on": bool(w.enabled),
                 "last_checked": w.last_checked_at.isoformat(timespec="minutes") if w.last_checked_at else None,
                 "last_changed": w.last_changed_at.isoformat(timespec="minutes") if w.last_changed_at else None,
                 **({"last_error": w.last_error[:200]} if w.last_error else {})} for w in rows]

    def list_people(self, i: dict[str, Any], ctx: ToolContext) -> Any:
        from . import access as access_mod

        p = self.person(ctx)
        if not sees_all(p):
            raise Refusal(f"{permissions.holders_words('see_all')} see who works which product. Your own products are in "
                          "show_projects.")
        names = {x.id: x.name or x.slug for x in self.athena.products.all()}
        accounts = getattr(self.athena, "accounts", None)
        if accounts is None:
            return [{"name": x.display_name, "role": ROLE_LABELS.get(x.role, x.role)} for x in self.athena.identity.all()]
        team_scope = self.athena.access is not None
        people = list(self.athena.identity.all())  # Admins, Leads and Viewers see everyone
        allowed = set(names)
        out = []
        for x in people:
            works = ["every product"] if sees_all(x) else sorted(
                names[pr.id] for pr in access_mod.projects_for(self.athena.db, x, team_scope=team_scope) if pr.id in allowed)
            out.append({"name": x.display_name, "email": x.email, "role": ROLE_LABELS.get(x.role, x.role), "projects": works})
        return out

    def show_my_profile(self, i: dict[str, Any], ctx: ToolContext) -> Any:
        p = self.person(ctx)
        quests = [{"title": q["title"], "done": q["done"], **({"due": q["due"]} if q.get("due") else {}),
                   **({"urgent": True} if q.get("urgent") else {})} for q in goals_mod.quests_for(self.athena, p.id)]
        out: dict[str, Any] = {"name": p.display_name, "role": ROLE_LABELS.get(p.role, p.role)}
        if getattr(self.athena, "accounts", None) is not None:
            from .web.profile import auto_send_state

            prof = get_profile(self.athena.db, p.id)
            state = auto_send_state(self.athena, p, prof)
            out.update({
                "working_hours": _hours_text(prof), "hours_a_week": prof.weekly_hours(), "on_shift_now": prof.on_shift(),
                "hours_by_day": {DAY_NAMES[d]: _day_words(prof, d) for d in prof.working_days()},
                "auto_send": {"your_choice": SEND_WORDS.get(prof.auto_send, prof.auto_send),
                              "most_you_may_choose": state["ceiling"], "permitted_by_admin": state["permitted"],
                              "per_project": {state["names"].get(k, k): v for k, v in state["effective"].items()},
                              **({"note": state["why"]} if state["why"] else {})},
            })
        out["quests_today"] = quests or "Nothing for you today yet."
        return out

    def show_setup_checklist(self, i: dict[str, Any], ctx: ToolContext) -> Any:
        from .agent_setup import STEPS as AGENT_STEPS
        from .agent_setup import step_state
        from .overview import checklist

        p = self.person(ctx)
        out: dict[str, Any] = {}
        setup = getattr(self.athena, "setup", None)
        if p.role == "admin" and setup is not None:
            out["setup_wizard"] = [{"step": w["id"], "title": w["title"], "state": w["state"] or "not started",
                                    "parts": {x["id"]: x["state"] or "not started" for x in w["parts"]}}
                                   for w in setup.wizard()]
        if getattr(self.athena, "accounts", None) is not None:
            prof = get_profile(self.athena.db, p.id)
            out["your_first_day_steps"] = {s: step_state(prof, s) or "not done" for s in AGENT_STEPS}
        items = checklist(self.athena, p)["items"]
        out["what_would_help"] = [{"item": x["label"], "done": x["done"]} for x in items]
        out["left"] = [x["label"] for x in items if not x["done"]]
        return out

    def show_features(self, i: dict[str, Any], ctx: ToolContext) -> Any:
        p = self.person(ctx)
        cfg = self.athena.config
        out: dict[str, Any] = {"features": [{"name": n, "on": bool(cfg.features.get(n)), "what": d}
                                            for n, d in FEATURES.items()]}
        if sees_all(p):
            layer = self.athena.config_layer
            out["dashboard_changes_allowed"] = layer.enabled()
            pending = layer.pending_restart()
            out["waiting_for_a_restart"] = pending or "nothing"
        return out

    # ----- goals and routines ----------------------------------------------------------------------------------------

    def plan_goal(self, i: dict[str, Any], ctx: ToolContext) -> tuple[str, dict[str, Any]]:
        p = self.person(ctx)
        self.manager(p, "goals")
        x = self.project(p, i.get("project"))
        m = goals_mod.METRICS[i["metric"]]
        if m.feature and not self.athena.config.feature(m.feature):
            raise Refusal(f"{m.name} needs features.{m.feature}, which is off. An Admin can turn it on.")
        target = i.get("target")
        if target is not None:
            try:
                goals_mod._target(m, target)
            except goals_mod.GoalError as e:
                raise Refusal(f"{e}. {m.name} is measured in {m.unit}.") from None
        on = i.get("on")
        name = x.name or x.slug
        goal = next((g for g in goals_mod.goals(self.athena, x.id) if g.metric == m.key), None)
        if goal is None:
            if on is False:
                raise Refusal(f"{name} has no {m.name} goal to turn off.")
            value = float(target) if target is not None else (
                self.athena.config.policy.first_response_minutes if m.key == "first_response" else m.default)
            return (f"Add a {m.name} goal for {name}: {goals_mod.target_text(m, value, 'week', 7)}",
                    {"p": p, "product": x, "goal": None, "target": value})
        parts = []
        if target is not None and float(target) != goal.target:
            parts.append(f"target from {goals_mod.target_text(m, goal.target, 'week', 7)} "
                         f"to {goals_mod.target_text(m, float(target), 'week', 7)}")
        if on is not None and bool(on) != goal.enabled:
            parts.append("turned on" if on else "turned off")
        if not parts:
            raise Refusal(f"{name}'s {m.name} goal is already {goals_mod.target_text(m, goal.target, 'week', 7)}"
                          f"{'' if goal.enabled else ', turned off'}. Nothing to change.")
        return f"Change {name}'s {m.name} goal: {' and '.join(parts)}", {"p": p, "product": x, "goal": goal, "target": target}

    async def set_goal(self, i: dict[str, Any], ctx: ToolContext) -> Any:
        summary, plan = self.plan_goal(i, ctx)
        p, x, goal = plan["p"], plan["product"], plan["goal"]
        try:
            if goal is None:
                goal = goals_mod.add_goal(self.athena, x.id, i["metric"], plan["target"], by=p.id)
                if i.get("on") is False:
                    goals_mod.update_goal(self.athena, goal.id, by=p.id, enabled=False)
            else:
                goals_mod.update_goal(self.athena, goal.id, by=p.id, target=plan["target"], enabled=i.get("on"))
        except goals_mod.GoalError as e:
            raise Refusal(str(e)) from None
        return f"Done: {summary[0].lower()}{summary[1:]}. It's on the Goals page."

    def plan_routine(self, i: dict[str, Any], ctx: ToolContext) -> tuple[str, dict[str, Any]]:
        p = self.person(ctx)
        self.manager(p, "routines")
        x = self.project(p, i.get("project"))
        r = routines_mod.BY_ID[i["routine"]]
        name = x.name or x.slug
        row = next(s for s in routines_mod.state(self.athena, x) if s["id"] == r.id)
        on, level = i.get("on"), i.get("level")
        if on is None and level is None:
            raise Refusal("Say whether to turn it on or off, or which level it should run at.")
        parts: list[str] = []
        if on is not None:
            if r.fixed and not on:
                raise Refusal(f"{r.name} can't be switched off per product: {r.fixed}")
            if r.feature and not self.athena.config.feature(r.feature) and on:
                raise Refusal(f"{r.name} is off for this Athena (features.{r.feature}). An Admin can turn it on first.")
            if bool(on) != row["switch_on"]:
                parts.append(f"turn {r.name} {'on' if on else 'off'} for {name}")
        kind = ROUTINE_DRAFTS.get(r.id)
        if level is not None:
            if kind is None:
                raise Refusal(f"{r.name} always runs at L{row['level']} ({routines_mod.GATE_WORDS.get(row['level'], '')}); "
                              "that level is set in code, not per product.")
            if not self.athena.levels.enabled:
                raise Refusal("Per-product levels are off for this Athena (features.product_levels). An Admin can turn "
                              "them on.")
            action = f"draft:{kind}"
            default = self.athena.levels.catalog()[action]
            floor = self.athena.levels.floor(default)
            if not Level.READ <= int(level) <= Level.RESTRICTED:
                raise Refusal("A level is 0 to 5.")
            if int(level) < floor:
                raise Refusal(f"{r.name} can't go below L{floor} for a product: what needs a person by default always "
                              "does.")
            current = self.athena.levels.for_draft(kind, x.id, row["level"])
            if int(level) < current and not may_lower(actor_role(self.athena.identity, p.id)):
                raise Refusal(f"{LOWER_PRODUCT_WORDS}. {r.name} for {name} stays at L{current}.")
            if int(level) != current:
                shared = sorted(n for rid, k in ROUTINE_DRAFTS.items() if k == kind and rid != r.id
                                for n in [routines_mod.BY_ID[rid].name])
                also = f" (the same level covers {', '.join(shared)})" if shared else ""
                parts.append(f"run {r.name} for {name} at L{level}, "
                             f"{routines_mod.GATE_WORDS.get(int(level), '')} (now L{current}){also}")
        if not parts:
            raise Refusal(f"{r.name} for {name} is already like that. Nothing to change.")
        summary = " and ".join(parts)
        return summary[0].upper() + summary[1:], {"p": p, "product": x, "kind": kind}

    async def set_routine(self, i: dict[str, Any], ctx: ToolContext) -> Any:
        summary, plan = self.plan_routine(i, ctx)
        p, x = plan["p"], plan["product"]
        try:
            if i.get("on") is not None:
                routines_mod.set_switches(self.athena, x.id, {i["routine"]: bool(i["on"])}, by=p.id)
            if i.get("level") is not None:
                self.athena.levels.set(x.id, f"draft:{plan['kind']}", int(i["level"]), actor=p.id, note="set from chat")
        except (routines_mod.RoutineError, LevelError) as e:
            raise Refusal(str(e)) from None
        return f"Done: {summary[0].lower()}{summary[1:]}. It's on the Routines page."

    # ----- watched pages ---------------------------------------------------------------------------------------------

    def _page(self, store: Any, ids: set[str] | None, ref: str) -> Any:
        rows = store.all(product_ids=ids)
        wanted = ref.strip()
        hit = [w for w in rows if w.id == wanted or w.url == wanted or w.url.rstrip("/") == wanted.rstrip("/")]
        if not hit:
            hit = [w for w in rows if (w.label or "").strip().lower() == wanted.lower()]
        if len(hit) > 1:
            raise Refusal("More than one watched page matches: " + "; ".join(f"{w.label or w.url} ({w.url})" for w in hit))
        if not hit:
            raise Refusal(f"No watched page you can reach matches '{wanted}'. list_watched_pages shows them.")
        return hit[0]

    def plan_watch(self, i: dict[str, Any], ctx: ToolContext) -> tuple[str, dict[str, Any]]:
        from .watch import validate

        p = self.person(ctx)
        store, ids = self.watches(p)
        url = str(i["url"]).strip()
        product = None
        if i.get("project"):
            product = self.project(p, i["project"]) if not sees_all(p) else (
                self.athena.products.resolve(i["project"]) or self.athena.products.get(i["project"]))
            if product is None or (ids is not None and product.id not in ids):
                raise Refusal(f"I can't find a product called '{i['project']}' that you work.")
        fields: dict[str, Any] = {}
        if i.get("label"):
            fields["label"] = str(i["label"]).strip()[:200]
        if i.get("every_minutes") is not None:
            fields["every_minutes"] = i["every_minutes"]
        if product is not None:
            fields["product_id"] = product.id
        try:
            clean = validate({"url": url, **fields})
        except AccountError as e:
            raise Refusal(str(e)[0].upper() + str(e)[1:] + ".") from None
        existing = next((w for w in store.all() if w.url == clean["url"]), None)
        if existing is not None:
            if ids is not None and existing.product_id not in ids:
                raise Refusal("That page is already watched, and not for a product you work on. Ask an Admin or a Lead.")
            changes = {k: v for k, v in clean.items() if k != "url" and getattr(existing, k) != v}
            if not existing.enabled:
                changes["enabled"] = True
            if not changes:
                raise Refusal(f"{existing.label or existing.url} is already watched like that "
                              f"({_every(int(existing.every_minutes or 60))}). Nothing to change.")
            words = [f"check it {_every(int(changes['every_minutes']))}" if "every_minutes" in changes else "",
                     f"call it “{changes['label']}”" if "label" in changes else "",
                     f"file its changes under {product.name or product.slug}" if product is not None and "product_id" in changes else "",
                     "turn it back on" if changes.get("enabled") else ""]
            return (f"Change how {existing.label or existing.url} is watched: {', '.join(w for w in words if w)}",
                    {"p": p, "store": store, "page": existing, "changes": changes})
        if ids is not None and product is None:
            raise Refusal(f"Which product is it for? Yours: {_names(self.projects(p))}.")
        clean.setdefault("every_minutes", 60)
        clean.setdefault("label", f"{product.name or product.slug} · {urlparse(url).hostname}" if product is not None
                         else urlparse(url).hostname or url)
        where = f" for {product.name or product.slug}" if product is not None else ""
        return (f"Watch {clean['url']}{where} as “{clean['label']}”, checking it {_every(int(clean['every_minutes']))}",
                {"p": p, "store": store, "page": None, "fields": clean})

    async def watch_page(self, i: dict[str, Any], ctx: ToolContext) -> Any:
        summary, plan = self.plan_watch(i, ctx)
        p, store = plan["p"], plan["store"]
        try:
            if plan["page"] is None:
                store.add(by=p.id, source="manual", **plan["fields"])
            else:
                store.update(plan["page"].id, by=p.id, **plan["changes"])
        except AccountError as e:
            raise Refusal(str(e)) from None
        return f"Done: {summary[0].lower()}{summary[1:]}. Athena opens a case when it changes; it's on Watched pages."

    def plan_unwatch(self, i: dict[str, Any], ctx: ToolContext) -> tuple[str, dict[str, Any]]:
        p = self.person(ctx)
        store, ids = self.watches(p)
        page = self._page(store, ids, str(i["page"]))
        if ids is not None and not page.product_id:
            raise Refusal(product_reach.PAGE_FOR_ALL)
        return f"Stop watching {page.label or page.url} ({page.url})", {"p": p, "store": store, "page": page}

    async def stop_watching_page(self, i: dict[str, Any], ctx: ToolContext) -> Any:
        summary, plan = self.plan_unwatch(i, ctx)
        plan["store"].remove(plan["page"].id, by=plan["p"].id)
        return f"Done: stopped watching {plan['page'].label or plan['page'].url}."

    # ----- projects and people ---------------------------------------------------------------------------------------

    def plan_project(self, i: dict[str, Any], ctx: ToolContext) -> tuple[str, dict[str, Any]]:
        p = self.person(ctx)
        if not permissions.allows(p, "products"):  # web/products.py is_lead
            raise Refusal(f"{permissions.holders_words('products')} add products. Ask one of them.")
        if not self.athena.config.feature("product_onboarding"):
            raise Refusal("Learning products is off for this Athena (features.product_onboarding). An Admin can turn "
                          "it on.")
        name = " ".join(str(i["name"]).split())[:200]
        if not slugify(name):
            raise Refusal("Give the product a name.")
        existing = self.athena.products.resolve(name)
        refused = product_reach.name_refusal(self.athena, p, name)
        if refused or (existing is not None and not scope_for(p).allows(existing.id)):
            raise Refusal(refused or product_reach.NAME_REFUSED)
        if existing is not None and (existing.onboarded_at is not None or self.athena.sources.list(existing.id)
                                     or self.athena.onboarding.status(existing.id)):
            raise Refusal(f"There's already a product called {existing.name}. Add sources to it from its page in "
                          "Products.")
        sources = []
        for kind, schedule in SOURCES:
            url = str(i.get(kind) or "").strip()
            if not url:
                continue
            if urlparse(url).scheme not in ("http", "https") or not urlparse(url).hostname:
                raise Refusal(f"{url[:120]} isn't a web address (it starts with https://).")
            sources.append((kind, url, schedule))
        if len({u for _, u, _ in sources}) != len(sources):
            raise Refusal("The same address is listed twice.")
        learn = i.get("learn", True) is not False
        if learn and not sources:
            raise Refusal("Give me at least one address to learn it from: its website, docs, status page, changelog or "
                          "pricing page.")
        where = ", ".join(urlparse(u).hostname + (urlparse(u).path.rstrip("/") or "") for _, u, _ in sources)
        summary = f"Add the product {name}" + (f" and start learning it from {where}" if learn else
                                               (f" with its sources {where}" if sources else ""))
        return summary, {"p": p, "name": name, "existing": existing, "sources": sources, "learn": learn}

    async def add_project(self, i: dict[str, Any], ctx: ToolContext) -> Any:
        from . import access as access_mod

        summary, plan = self.plan_project(i, ctx)
        p, name, existing = plan["p"], plan["name"], plan["existing"]
        athena = self.athena
        description = " ".join(str(i.get("description") or "").split())[:500]
        if existing is not None:  # named in setup or athena.yaml, never learned: fill it in, as the console does
            product_id = existing.id
            with athena.db.session() as s:
                row = s.get(Product, product_id)
                row.name = name
                row.description = description or row.description
        else:
            try:
                with athena.db.session() as s:
                    row = Product(slug=slugify(name), name=name, description=description, settings={})
                    s.add(row)
                    s.flush()
                    product_id = row.id
            except IntegrityError:
                raise Refusal(product_reach.NAME_REFUSED if product_reach.limited(p)
                              else f"There's already a product called {name}.") from None
        athena.db.audit(self.org, p.id, "product.created", product_id=product_id, name=name, via="chat")
        if not sees_all(p) and athena.access is not None and p.id not in access_mod.project_members(athena.db, product_id):
            # someone who adds a product works it (with per-product access on, they'd otherwise not see it)
            access_mod.set_user_projects(athena.db, p.id, [*access_mod.user_projects(athena.db, p.id), product_id],
                                         by=p.id, org_id=self.org)
        notes = []
        from .sources import SourceError

        for kind, url, schedule in plan["sources"]:
            try:
                athena.sources.add(product_id, kind=kind, url=url, schedule=schedule, actor=p.id)
            except SourceError as e:
                notes.append(f"{url[:80]}: {e}")
        said = f"Added {name}."
        if plan["learn"]:
            said += " " + self.learn(product_id, by=p.id, here=ctx.origin == "web")
        if notes:
            said += " Some sources weren't added: " + "; ".join(notes)
        return said + " It's under Products in the Athena tab."

    def learn(self, product_id: str, *, by: str, here: bool) -> str:
        """Start learning a project: now, in the server itself; from anywhere else, on the server's next round."""
        if here:
            try:
                self.athena.onboarding.start(product_id, actor=by)
                return "Athena is learning it now; follow along on its page."
            except RuntimeError as e:
                return f"Learning didn't start: {e}."
        waiting = dict(self.athena.db.kv_get(*LEARN, {}) or {})
        waiting[product_id] = {"by": by, "at": now().isoformat(timespec="seconds")}
        self.athena.db.kv_set(*LEARN, waiting)
        return "Athena starts learning it on her next round, within a few minutes; follow along on its page."

    def tick(self) -> int:
        """The proactive loop: start learning the projects people added from a chat. Returns how many started."""
        waiting = dict(self.athena.db.kv_get(*LEARN, {}) or {})
        if not waiting:
            return 0
        started = 0
        for product_id, req in list(waiting.items()):
            if self.athena.products.get(product_id) is not None and self.athena.config.feature("product_onboarding") \
                    and not self.athena.onboarding.running(product_id):
                try:
                    self.athena.onboarding.start(product_id, actor=str((req or {}).get("by") or "chat"))
                    started += 1
                except RuntimeError:
                    log.exception("couldn't start learning %s", product_id)
            waiting.pop(product_id)
        self.athena.db.kv_set(*LEARN, waiting)
        return started

    def _who(self, ref: str) -> Any:
        accounts = self.account("Products per person")
        wanted = ref.strip().lower()
        people = accounts.list(include_disabled=False)
        hit = [u for u in people if wanted in (u.id.lower(), (u.email or "").lower())]
        if not hit:
            hit = [u for u in people if (u.name or "").strip().lower() == wanted]
        if not hit:
            hit = [u for u in people if wanted and wanted in (u.name or "").lower()]
        if len(hit) > 1:
            raise Refusal("More than one person matches: " + "; ".join(f"{u.name or u.id} ({u.email})" for u in hit))
        if not hit:
            raise Refusal(f"No one called '{ref}' has an account. An Admin adds people in Settings → People.")
        return hit[0]

    def plan_give(self, i: dict[str, Any], ctx: ToolContext) -> tuple[str, dict[str, Any]]:
        from . import access as access_mod

        p = self.person(ctx)
        self.admin(p, "give people products")
        user = self._who(str(i["person"]))
        who = user.name or user.email or user.id
        if sees_all(user):
            label = ROLE_LABELS.get(normalize_role(user.role), user.role)
            raise Refusal(f"{who} is {'an' if label[:1] in 'AEIOU' else 'a'} {label}, and {label}s see every product already.")
        wanted = [self.project(p, ref) for ref in i["projects"]]
        if not wanted:
            raise Refusal("Name the products.")
        current = access_mod.user_projects(self.athena.db, user.id)
        ids = {x.id for x in wanted}
        mode = i.get("mode") or "add"
        after = (sorted(set(current) | ids) if mode == "add" else sorted(set(current) - ids) if mode == "remove"
                 else sorted(ids))
        if after == sorted(current):
            raise Refusal(f"{who}'s products are already like that. Nothing to change.")
        names = {x.id: x.name or x.slug for x in self.athena.products.all()}
        listed = " and ".join(names[x.id] for x in wanted)
        now_text = ", ".join(names.get(c, c) for c in current) or "none"
        verb = {"add": f"Give {who} {listed}", "remove": f"Take {listed} off {who}'s products",
                "set": f"Set {who}'s products to {listed}"}[mode]
        return f"{verb} (now: {now_text})", {"p": p, "user": user, "after": after}

    async def give_projects(self, i: dict[str, Any], ctx: ToolContext) -> Any:
        from . import access as access_mod

        summary, plan = self.plan_give(i, ctx)
        try:
            access_mod.set_user_projects(self.athena.db, plan["user"].id, plan["after"], by=plan["p"].id, org_id=self.org)
        except AccountError as e:
            raise Refusal(str(e)) from None
        return (f"Done: {summary[0].lower()}{summary[1:]}. Teams can add more products; Settings → People shows "
                "everything they work.")

    # ----- your own profile ------------------------------------------------------------------------------------------

    def plan_hours(self, i: dict[str, Any], ctx: ToolContext) -> tuple[str, dict[str, Any]]:
        """Any days of the week, each with its own ranges (a split shift, a night shift) and place. `days` + start/end +
        location say the common case ("Tuesday to Saturday 11 to 8"); `per_day` the exceptions ("Saturday from home")."""
        from .profile import _clean, _day_key, _time, clean_location, clean_schedule

        p = self.person(ctx)
        self.account("Working hours")
        if not any(v is not None and v != "" for v in i.values()):
            raise Refusal("Say what to change: the days you work, their hours, where you work, or your time zone.")
        cur = get_profile(self.athena.db, p.id)
        sched = copy.deepcopy(cur.schedule or {})
        changes: dict[str, Any] = {}
        try:
            if i.get("timezone"):
                changes["timezone"] = _clean("timezone", str(i["timezone"]).strip())
            start = _time(str(i["start"]).strip()) if i.get("start") else None
            end = _time(str(i["end"]).strip()) if i.get("end") else None
            usual = next((copy.deepcopy(sched[d]["ranges"]) for d in DAYS if d in sched), [{"start": "09:00", "end": "17:30"}])

            def ranges_for(current: list[dict[str, str]] | None) -> list[dict[str, str]]:
                if start and end:
                    return [{"start": start, "end": end}]
                ranges = copy.deepcopy(current or usual)
                if start:
                    ranges[0]["start"] = start
                if end:
                    ranges[-1]["end"] = end
                return ranges

            def day(name: Any) -> str:
                d = _day_key(name)
                if d is None:
                    raise Refusal(f"'{name}' isn't a day of the week.")
                return d

            if i.get("days") is not None:
                on = {day(x) for x in i["days"]}
                for d in DAYS:
                    if d not in on:
                        sched.pop(d, None)
                    elif start or end or d not in sched:
                        sched[d] = {"ranges": ranges_for((sched.get(d) or {}).get("ranges")),
                                    "location": (sched.get(d) or {}).get("location", "")}
                targets = sorted(on, key=DAYS.index)
            else:
                targets = [d for d in DAYS if d in sched]
                if start or end:
                    for d in targets:
                        sched[d]["ranges"] = ranges_for(sched[d]["ranges"])
            if i.get("location") is not None:
                for d in targets:
                    sched[d]["location"] = clean_location(i["location"])
            for entry in i.get("per_day") or []:
                d = day(entry.get("day"))
                if entry.get("off"):
                    sched.pop(d, None)
                    continue
                today = sched.get(d) or {"ranges": ranges_for(None), "location": ""}
                if entry.get("ranges"):
                    today["ranges"] = list(entry["ranges"])
                if entry.get("location") is not None:
                    today["location"] = entry["location"]
                sched[d] = today
            if any(i.get(k) is not None for k in ("days", "start", "end", "location", "per_day")):
                changes["schedule"] = clean_schedule(sched)
            if i.get("enabled") is not None:
                changes["hours_enabled"] = bool(i["enabled"])
        except ProfileError as e:
            raise Refusal(str(e)[0].upper() + str(e)[1:] + ".") from None
        after = Profile.from_dict({**cur.to_dict(), **changes})
        if after.hours_enabled and not after.schedule:
            raise Refusal("Keep at least one working day, or turn working hours off.")
        if (_hours_text(after), after.hours_enabled) == (_hours_text(cur), cur.hours_enabled):
            raise Refusal(f"Your hours are already {_hours_text(cur)}. Nothing to change.")
        week = f"{after.weekly_hours():g} h a week" if after.hours_enabled else "no set hours"
        was = f"{cur.weekly_hours():g} h a week" if cur.hours_enabled else "no set hours"
        summary = f"Set your working hours to {_hours_text(after)}, {week} (now {_hours_text(cur)}, {was})"
        change = _hours_change(cur, after)
        return summary + (f". {change}" if change else ""), {"p": p, "changes": changes}

    async def set_my_hours(self, i: dict[str, Any], ctx: ToolContext) -> Any:
        from .web.profile import sync_team_member

        summary, plan = self.plan_hours(i, ctx)
        p = plan["p"]
        prof = update_profile(self.athena.db, p.id, by=p.id, org_id=self.org, **plan["changes"])
        sync_team_member(self.athena, p.id, prof)
        if not prof.hours_enabled:
            return "Done: working hours are off. Athena keeps no shift for you, so she won't brief or nudge you on a schedule."
        return (f"Done: your working hours are {_hours_text(prof)}, {prof.weekly_hours():g} h a week. Briefings, nudges and "
                "urgent approvals follow them.")

    def plan_send(self, i: dict[str, Any], ctx: ToolContext) -> tuple[str, dict[str, Any]]:
        from .web.profile import auto_send_state

        p = self.person(ctx)
        self.account("Auto-send choices")
        mode = i["mode"]
        prof = get_profile(self.athena.db, p.id)
        state = auto_send_state(self.athena, p, prof)
        if mode != "off" and not state["permitted"]:
            raise Refusal("Your Admin hasn't allowed Athena to send replies for you, so every reply waits for you. "
                          "Ask an Admin (Settings → People).")
        if AUTO_SEND.index(mode) > AUTO_SEND.index(state["ceiling"]):
            raise Refusal(f"Your products allow at most: {SEND_WORDS[state['ceiling']]}. An Admin sets what each "
                          "product allows.")
        if mode == prof.auto_send:
            raise Refusal(f"Auto-send is already {SEND_WORDS[mode]}. Nothing to change.")
        if mode == "off":
            summary = "Stop sending your customer replies on her own: every reply waits for you"
        else:
            summary = (f"Send {SEND_WORDS[mode]} for you on her own, each after a 60-second delay you can cancel "
                       "(risky work, refunds and flagged cases still wait for you)")
        return summary, {"p": p, "state": state}

    async def set_my_auto_send(self, i: dict[str, Any], ctx: ToolContext) -> Any:
        summary, plan = self.plan_send(i, ctx)
        p = plan["p"]
        update_profile(self.athena.db, p.id, by=p.id, org_id=self.org, auto_send=i["mode"])
        note = "" if self.athena.config.feature("auto_send") else (
            " Auto-send is off for this Athena, so every reply still waits for a person until an Admin turns it on.")
        return f"Done: your auto-send is now {SEND_WORDS[i['mode']]}.{note}"

    # ----- feature flags and settings (Admins) ------------------------------------------------------------------------

    def _layer(self, p: Principal, what: str) -> Any:
        self.admin(p, what, perm="settings")
        layer = self.athena.config_layer
        if not layer.enabled():
            raise Refusal("Changes from the dashboard are off: turn on “Overrides athena.yaml” in Settings → "
                          "Configuration first.")
        return layer

    @staticmethod
    def _allowed(layer: Any, values: dict[str, Any], p: Principal) -> None:
        """Refuse before a card is shown what saving it would refuse this person (config_layer.lead_refusal)."""
        try:
            layer.plan_values(values, by=p.id)
        except NotAllowed as e:
            lead_may = str(e).startswith((LOWER_WORDS, FEWER_WORDS))
            raise Refusal(f"{e}. Ask an Admin{' or a Lead' if lead_may else ''}.") from None
        except ConfigError as e:  # a wrong value: nobody could save it
            raise Refusal(str(e)) from None

    def plan_feature(self, i: dict[str, Any], ctx: ToolContext) -> tuple[str, dict[str, Any]]:
        p = self.person(ctx)
        layer = self._layer(p, "turn features on or off")
        name, on = i["feature"], bool(i["on"])
        eff = layer.effective()
        if bool(eff.features.get(name)) == on:
            raise Refusal(f"{name} is already {'on' if on else 'off'}"
                          f"{' (it waits for a restart)' if bool(self.athena.config.features.get(name)) != on else ''}.")
        if on and "Needs accounts" in FEATURES[name] and not eff.features.get("accounts"):
            raise Refusal(f"{name} needs accounts: turn on accounts first.")
        self._allowed(layer, {f"features.{name}": on}, p)
        words = name.replace("_", " ")
        return (f"Turn {'on' if on else 'off'} {words} for this Athena (features.{name}); it takes effect after a restart",
                {"p": p, "layer": layer})

    async def set_feature(self, i: dict[str, Any], ctx: ToolContext) -> Any:
        summary, plan = self.plan_feature(i, ctx)
        p, layer = plan["p"], plan["layer"]
        before = layer.effective().model_dump(mode="json")
        try:
            changed = layer.set_values({f"features.{i['feature']}": bool(i["on"])}, by=p.id)
        except ConfigError as e:
            raise Refusal(str(e)) from None
        live = layer.apply_live(self.athena, before) if changed else []
        self.athena.db.audit(self.org, p.id, "config.saved", section="features", paths=changed, live=live, via="chat")
        return (f"Saved: features.{i['feature']} is {'on' if i['on'] else 'off'} in the dashboard's settings. "
                f"Restart Athena for it to take effect ({RESTART}).")

    def _spec(self, path: str) -> Any:
        from .config import Config

        try:
            segs = parse_path(path)
        except Exception:
            raise Refusal(f"'{path}' isn't a setting name like policy.first_response_minutes.") from None
        if not segs or any(not isinstance(s, str) for s in segs) or "*" in path:
            raise Refusal("Settings inside lists (models, connectors, people) change in Settings → Configuration.")
        top = str(segs[0])
        if top not in Config.model_fields:
            raise Refusal(f"There's no setting called {top}.")
        if top == "features":
            raise Refusal("Use set_feature to turn a feature on or off.")
        spec = spec_for(top, top, Config.model_fields[top])
        for seg in segs[1:]:
            child = next((c for c in spec.children if c.name == seg), None) if spec.kind == "model" else None
            if child is None:
                raise Refusal(f"There's no setting called {path}.")
            spec = child
        if spec.kind == "secret" or spec.key_ref:
            raise Refusal("Keys, tokens and passwords never go through chat. Set them in Settings → Configuration, "
                          "which keeps them in .env.")
        if spec.kind not in CHANGE_KINDS:
            raise Refusal(f"{spec.label} is a group or a list; change it in Settings → Configuration.")
        return segs, spec

    def plan_config(self, i: dict[str, Any], ctx: ToolContext) -> tuple[str, dict[str, Any]]:
        p = self.person(ctx)
        layer = self._layer(p, "change Athena's settings")
        path = str(i["path"]).strip()
        segs, spec = self._spec(path)
        raw = str(i["value"])
        if spec.kind == "toggle":
            raw = "on" if _bool(raw) else "off"
        elif spec.kind == "lines":
            raw = "\n".join(x.strip() for x in raw.replace(",", "\n").split("\n"))
        eff = layer.effective().model_dump(mode="json")
        current = raw_get(eff, segs)
        try:
            value = parse_value(spec, Form([(path, raw)]), path, current=current)
        except ConfigError as e:
            raise Refusal(str(e)) from None
        if value == current:
            raise Refusal(f"{spec.label} ({path}) is already {current}. Nothing to change.")
        self._allowed(layer, {path: value}, p)
        when = "it applies at once" if spec.live else "it takes effect after a restart"
        return (f"Set {spec.label} ({path}) to {value} (now {current}); {when}",
                {"p": p, "layer": layer, "value": value, "live": spec.live})

    async def set_config_value(self, i: dict[str, Any], ctx: ToolContext) -> Any:
        summary, plan = self.plan_config(i, ctx)
        p, layer, path = plan["p"], plan["layer"], str(i["path"]).strip()
        before = layer.effective().model_dump(mode="json")
        try:
            changed = layer.set_values({path: plan["value"]}, by=p.id)
        except ConfigError as e:
            raise Refusal(str(e)) from None
        live = layer.apply_live(self.athena, before) if changed else []
        self.athena.db.audit(self.org, p.id, "config.saved", section=path.split(".")[0], paths=changed, live=live,
                             via="chat")
        if path.split(".")[0] in LIVE and ctx.origin == "web":
            return f"Saved: {path} is {plan['value']}. It applies now."
        if path.split(".")[0] in LIVE:
            return (f"Saved: {path} is {plan['value']}. Chats use it now; Athena's background work picks it up after a "
                    f"restart ({RESTART}).")
        return f"Saved: {path} is {plan['value']}. Restart Athena for it to take effect ({RESTART})."

    # ----- the setup checklist ---------------------------------------------------------------------------------------

    def plan_step(self, i: dict[str, Any], ctx: ToolContext) -> tuple[str, dict[str, Any]]:
        from .agent_setup import STEPS as AGENT_STEPS
        from .agent_setup import step_state
        from .setup import STEPS, WIZARD

        p = self.person(ctx)
        step = i["step"]
        wizard = {w[0]: (w[1], w[4]) for w in WIZARD}
        labels = dict(STEPS)
        if step in AGENT_STEPS:
            self.account("First-day steps")
            if step_state(get_profile(self.athena.db, p.id), step) == "done":
                raise Refusal(f"Your “{step}” step is already done.")
            return f"Mark your first-day step “{step}” done", {"p": p, "mine": True}
        if step in ("account", "admin"):
            raise Refusal("The account step is done when an Admin has signed in; it can't be marked from chat.")
        setup = getattr(self.athena, "setup", None)
        if setup is None:
            raise Refusal("The setup wizard is off for this Athena (features.setup_ui).")
        self.admin(p, "mark the setup wizard's steps", perm=None)
        title, parts = wizard[step] if step in wizard else (labels[step], (step,))
        state = setup.state()
        todo = [x for x in parts if state.get(x) != "done"]
        if not todo:
            raise Refusal(f"“{title}” is already done.")
        also = f" ({', '.join(labels[x] for x in parts)})" if len(parts) > 1 else ""
        return f"Mark the setup step “{title}”{also} done", {"p": p, "mine": False, "parts": todo, "setup": setup}

    async def mark_setup_step_done(self, i: dict[str, Any], ctx: ToolContext) -> Any:
        summary, plan = self.plan_step(i, ctx)
        p = plan["p"]
        if plan["mine"]:
            mark_onboarding(self.athena.db, p.id, i["step"], by=p.id, org_id=self.org)
        else:
            for part in plan["parts"]:
                plan["setup"].mark(part, "done")
            self.athena.db.audit(self.org, p.id, "setup.marked_done", parts=plan["parts"], via="chat")
        return f"Done: {summary[0].lower()}{summary[1:]}."

    # ----- the tools -------------------------------------------------------------------------------------------------

    def tools(self) -> list[Tool]:
        S = {"type": "string"}
        project = {"type": "string", "description": "Product name or slug. Optional when you work one product."}

        def read(fn: Callable[[dict[str, Any], ToolContext], Any]) -> Any:
            async def handler(i: dict[str, Any], ctx: ToolContext) -> Any:
                try:
                    return fn(i, ctx)
                except Refusal as e:
                    return f"Not allowed: {e}"
            return handler

        def change(name: str, description: str, props: dict[str, Any], required: list[str], plan: Any, handler: Any,
                   level: int = Level.CUSTOMER, kind: str = "edit") -> Tool:
            return Tool(name, description, schema(props, required), handler, level, kind, source=SOURCE, confirm=True,
                        preview=lambda i, ctx: plan(i, ctx)[0])

        def look(name: str, description: str, props: dict[str, Any], fn: Any) -> Tool:
            return Tool(name, description, schema(props), read(fn), Level.READ, "read", source=SOURCE)

        days = {"type": "array", "items": S}
        return [
            look("show_projects", "The products you work, with their goals, routines and learning state. Name a "
                 "product for its detail: each goal's target and progress this week, metrics not set yet, and every "
                 "routine with its level and whether it can be switched.", {"project": project}, self.show_projects),
            look("list_watched_pages", "Watched pages (changelogs, pricing, status pages Athena checks for changes), "
                 "optionally for one product. Admins, Leads and Viewers.", {"project": project}, self.list_watched_pages),
            look("list_people", "Who works which product. Admins, Leads and Viewers see everyone.",
                 {}, self.list_people),
            look("show_my_profile", "Your own working hours, time zone, auto-send choice (and what your products allow), "
                 "and today's quests.", {}, self.show_my_profile),
            look("show_setup_checklist", "What's set up and what's left: the setup wizard's steps (Admins), your own "
                 "first-day steps, and what would make Athena better.", {}, self.show_setup_checklist),
            look("show_features", "Which features are on for this Athena; for Admins, Leads and Viewers also whether settings can be "
                 "changed from the dashboard and what waits for a restart.", {}, self.show_features),
            change("set_goal", "Add a goal to a product, change its target, or turn it on or off. Admins and Leads. "
                   "Targets: minutes for first_response, hours for resolution, percent for sla_rate and reopen_rate, "
                   "1-5 for csat, a weekly count for knowledge_verified and issues_verified.",
                   {"project": project, "metric": {"type": "string", "enum": list(goals_mod.METRICS)},
                    "target": {"type": "number"}, "on": {"type": "boolean"}}, ["metric"], self.plan_goal, self.set_goal),
            change("set_routine", "Turn one of a product's routines on or off, or set the level its drafts wait at "
                   "(follow-ups, acknowledgments, surveys, review invites). Admins and Leads. show_projects lists them.",
                   {"project": project, "routine": {"type": "string", "enum": list(routines_mod.BY_ID)},
                    "on": {"type": "boolean"}, "level": {"type": "integer", "description": "0-5; it can't go below "
                                                         "what needs a person by default"}},
                   ["routine"], self.plan_routine, self.set_routine),
            change("watch_page", "Watch a web page for changes (or change how an already-watched page is checked). "
                   "Admins and Leads.",
                   {"url": S, "label": S, "project": project,
                    "every_minutes": {"type": "integer", "description": "How often to check it, 5 to 10080; default 60"}},
                   ["url"], self.plan_watch, self.watch_page),
            change("stop_watching_page", "Stop watching a page. Admins and Leads.",
                   {"page": {"type": "string", "description": "The page's URL, label or id"}}, ["page"],
                   self.plan_unwatch, self.stop_watching_page, kind="delete"),
            change("add_project", "Add a product Athena supports from its name and addresses, and start "
                   "learning it. Admins and Leads.",
                   {"name": S, "website": S, "docs": S, "status": S, "changelog": S, "pricing": S,
                    "description": {"type": "string", "description": "One line about the product"},
                    "learn": {"type": "boolean", "description": "Start learning now (default true)"}},
                   ["name"], self.plan_project, self.add_project),
            change("give_projects", "Give an Engineer products to work, take products away, or set their list. Admins and "
                   "Leads. It never creates accounts: an Admin or Lead does that in Settings → People.",
                   {"person": {"type": "string", "description": "Their name or email"},
                    "projects": {"type": "array", "items": S},
                    "mode": {"type": "string", "enum": ["add", "remove", "set"], "description": "Default add"}},
                   ["person", "projects"], self.plan_give, self.give_projects, level=Level.PRIVILEGED),
            change("set_my_hours", "Set your own working hours: any days of the week (weekends too), each with its own "
                   "hours, up to 3 time ranges a day (a split shift; an end before the start runs past midnight), where you "
                   "work each day, and your time zone. Only for yourself. \"Tuesday to Saturday 11 to 8, Saturday from "
                   "home\" is days [tue..sat], start 11:00, end 20:00, per_day [{day: sat, location: home}].",
                   {"timezone": {"type": "string", "description": "IANA name, like Asia/Dhaka"},
                    "days": {**days, "description": "The days you work, any of mon, tue, wed, thu, fri, sat, sun. Days left "
                             "out become days off. Omit to keep your days."},
                    "start": {"type": "string", "description": "HH:MM, for `days` (or every day you work when days is "
                              "omitted)"},
                    "end": {"type": "string", "description": "HH:MM; before the start means the shift runs past midnight"},
                    "location": {"type": "string", "description": "Where you work on `days` (or every day): office, home, "
                                 "or a place's name"},
                    "per_day": {"type": "array", "description": "Exceptions for single days, applied last: their own "
                                "hours or a second range, where you work, or a day off",
                                "items": {"type": "object", "additionalProperties": False, "required": ["day"],
                                          "properties": {
                                              "day": S, "off": {"type": "boolean"},
                                              "ranges": {"type": "array", "maxItems": 3, "description": "1-3 ranges",
                                                         "items": {"type": "object", "additionalProperties": False,
                                                                   "required": ["start", "end"],
                                                                   "properties": {"start": S, "end": S}}},
                                              "location": {"type": "string", "description": "office, home, or a "
                                                           "place's name; empty to clear"}}}},
                    "enabled": {"type": "boolean", "description": "false turns working hours off (Athena keeps no shift "
                                "for you); true turns them back on"}},
                   [], self.plan_hours, self.set_my_hours),
            change("set_my_auto_send", "Choose whether Athena sends your customer replies for you: off, routine (verified, "
                   "cited answers only) or all. Never more than your products and your Admin allow. Only for yourself.",
                   {"mode": {"type": "string", "enum": list(AUTO_SEND)}}, ["mode"], self.plan_send, self.set_my_auto_send),
            change("set_feature", "Turn a feature on or off for this Athena (needs a restart). Admins and Leads.",
                   {"feature": {"type": "string", "enum": list(FEATURES)}, "on": {"type": "boolean"}},
                   ["feature", "on"], self.plan_feature, self.set_feature, level=Level.PRIVILEGED),
            change("set_config_value", "Change one of Athena's settings (athena.yaml, through the dashboard's override), "
                   "like policy.first_response_minutes or proactive.daily_briefing_hour. Says when a restart is needed. "
                   "Never keys or passwords. Admins and Leads.",
                   {"path": {"type": "string", "description": "The setting, like policy.first_response_minutes"},
                    "value": {"type": "string", "description": "The new value: a number, true/false, or text"}},
                   ["path", "value"], self.plan_config, self.set_config_value, level=Level.PRIVILEGED),
            change("mark_setup_step_done", "Mark a setup step done: a setup wizard step (Admins: brain, workspace, "
                   "connections, tools, product, or one part like team_channel) or one of your own first-day steps "
                   "(crisp, claude, hours, slack).",
                   {"step": {"type": "string", "enum": [*SETUP_STEPS]}}, ["step"], self.plan_step,
                   self.mark_setup_step_done),
        ]


def _setup_steps() -> tuple[str, ...]:
    from .agent_setup import STEPS as AGENT_STEPS
    from .setup import STEPS, WIZARD

    ids = [w[0] for w in WIZARD if w[0] != "account"] + [s for s, _ in STEPS if s != "admin"]
    return tuple(dict.fromkeys([*ids, *AGENT_STEPS]))


SETUP_STEPS = _setup_steps()
