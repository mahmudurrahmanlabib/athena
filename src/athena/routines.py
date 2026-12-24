"""What Athena does on her own (design 07, "Routines"): every proactive routine in code, per project.

Each routine is a real code path (supervisor.py, upkeep.py, docsgap.py, releases.py, learning.py, feedback/, riskflags.py,
team.py, techwatch/, connectors/webwatch.py, dispatch.acknowledge). This module lists them with their autonomy level,
schedule and whether they need a model, and keeps the per-project switches.

How a switch works:
- A routine behind a feature flag runs only when that flag is on in athena.yaml (`features:`). The page says how to
  turn it on; it can't be switched on from the console.
- Most routines can be switched off per project. The switch lives in kv (`routines`, <product id>) as the set of
  routine ids that are off, and the routine's own code path asks `runs(db, routine_id, product_id)` before it starts
  new work for a case or product of that project. Satisfaction surveys and review invites keep the per-product switches
  they already had (`product.settings.feedback.csat` / `.reviews`).
- A few routines can't be switched per project, each with its reason (`fixed`): the daily briefing and the handoff
  note cover everyone's work, incidents aren't tied to one project, and risk flags and the stuck-delivery check keep
  risky work from going out.
Turning a routine off never sends or discards anything already waiting for approval: it only stops new work.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from .db import KV, Database, Product

if TYPE_CHECKING:
    from .config import Config
    from .runtime import Athena

NAMESPACE = "routines"  # kv: (routines, <product id>) -> {"off": [routine ids], "by": ..., "at": ...}
REVIEWED = "routines_reviewed"  # kv: (routines_reviewed, <product id>) -> who saved the page and when (the flow step)

GROUPS = (
    ("follow", "Follow-through", "refresh"),
    ("knowledge", "Knowledge", "book"),
    ("customers", "Customers", "message-circle"),
    ("risk", "Risk", "shield"),
    ("team", "Team", "users"),
    ("watch", "Watching", "eye-watch"),
)

GATE_WORDS = {0: "reads only", 1: "on its own", 2: "by policy", 3: "one reviewer", 4: "cleared for L4", 5: "a paged person"}


def _followup_level(c: Config) -> int:
    return 3 if c.policy.followups_require_approval else 2


def _hours(h: float) -> str:
    return f"{h:g} h"


def _briefing_schedule(c: Config) -> str:
    hour = c.proactive.daily_briefing_hour
    return f"Daily {hour:02d}:00" if hour is not None else "Off"


def _weekday(n: int) -> str:
    return ("Mondays", "Tuesdays", "Wednesdays", "Thursdays", "Fridays", "Saturdays", "Sundays")[n]


@dataclass(frozen=True)
class Routine:
    id: str
    group: str
    name: str
    desc: str | Callable[[Config], str]
    level: int | Callable[[Config], int]
    schedule: str | Callable[[Config], str]
    code: bool = True  # runs as plain code, no model needed
    feature: str | None = None  # the features: flag it needs
    config_on: Callable[[Config], bool] | None = None  # an athena.yaml setting that turns it off install-wide
    config_key: str = ""  # that setting's key, for the "For developers" fold
    fixed: str = ""  # why it can't be switched per project ("" = it can)
    product_setting: str = ""  # an existing product.settings switch it uses instead of kv, e.g. "feedback.csat"
    notice: str = ""  # the notice kind it posts (dispatch.NOTICE_KINDS), for "Where they post"

    def text(self, config: Config) -> str:
        return self.desc(config) if callable(self.desc) else self.desc

    def level_for(self, config: Config) -> int:
        return self.level(config) if callable(self.level) else self.level

    def schedule_for(self, config: Config) -> str:
        return self.schedule(config) if callable(self.schedule) else self.schedule


ROUTINES: tuple[Routine, ...] = (
    # ----- follow-through (supervisor.py) -----
    Routine("followup_24h", "follow", "24-hour follow-up",
            lambda c: f"Checks in {c.policy.first_followup_hours:g} h after a resolution with evidence. "
                      + ("A reviewer approves the exact text." if c.policy.followups_require_approval else
                         "Sent from the template without review (policy.followups_require_approval is off)."),
            _followup_level, lambda c: f"{_hours(c.policy.first_followup_hours)} after the fix", notice="approval"),
    Routine("followup_72h", "follow", "Last follow-up and ready to close",
            lambda c: f"A last check-in {c.policy.second_followup_hours:g} h after the fix; after "
                      f"{c.policy.mark_ready_after_followup_hours:g} h of silence the case is marked Ready to close, and a "
                      "person closes it.",
            _followup_level, lambda c: f"{_hours(c.policy.second_followup_hours)} after the fix", notice="approval"),
    Routine("sla_nudges", "follow", "First-response SLA nudges",
            lambda c: f"Tells the team when a new case has no first response after {c.policy.first_response_minutes:g} minutes.",
            2, lambda c: f"Every {c.proactive.interval_seconds:g} s", notice="sla_risk"),
    Routine("stalled", "follow", "Stalled cases",
            lambda c: f"One alert a day for any open case with no activity for {c.policy.stall_hours:g} h, or whose draft has waited that long.",
            2, lambda c: f"Every {c.proactive.interval_seconds:g} s", notice="stalled"),
    Routine("dev_overdue", "follow", "Overdue engineering updates",
            "Nudges the team when a linked engineering issue misses its next update, then checks again a day later.",
            2, "Daily per issue", notice="dev_overdue"),
    Routine("ack", "follow", "Instant acknowledgment",
            "A templated \"we've got it\" the moment a new case arrives. Cases whose product isn't known yet always get "
            "it while it's on for this Athena.",
            2, "When a case opens", config_on=lambda c: c.policy.auto_acknowledge, config_key="policy.auto_acknowledge"),
    Routine("stuck_deliveries", "follow", "Unconfirmed sends",
            "A send that never confirmed is flagged for a person instead of being retried, so nobody gets a reply twice.",
            2, "After 15 minutes", fixed="It keeps customers from getting the same reply twice, so it always runs.",
            notice="delivery_unknown"),
    # ----- knowledge -----
    Routine("source_sync", "knowledge", "Re-sync product sources",
            "Re-reads the product's docs and internal KB on each source's schedule. Entries that depended on a changed page "
            "go back for review.", 0, "Each source's schedule", feature="product_onboarding", notice="notice"),
    Routine("docs_gaps", "knowledge", "Docs-gap drafts",
            "Opens an internal case when the same question keeps coming back with no docs to cite. Athena drafts the docs "
            "pull request; a person merges it.", 2, "Daily scan", code=False, feature="docs_drafts"),
    Routine("release_followups", "knowledge", "Release follow-ups",
            "Drafts a follow-up for each affected customer once a fix is marked deployed, not just merged.",
            3, "When a release is deployed", feature="release_followups", notice="approval"),
    Routine("edit_learning", "knowledge", "Learn from reviewer edits",
            "Turns reviewers' edits into proposed knowledge fixes and a weekly style profile a lead approves.",
            1, "Each sent draft, weekly profile", feature="edit_learning"),
    # ----- customers (feedback/) -----
    Routine("csat", "customers", "Satisfaction survey",
            lambda c: f"One 1-5 question after each resolution with evidence. A {c.feedback.csat.low_score} or lower opens "
                      "a recovery task for the product lead.",
            2, lambda c: f"{_hours(c.feedback.csat.delay_hours)} after the fix", feature="csat_survey",
            product_setting="feedback.csat"),
    Routine("voc", "customers", "Voice of the customer",
            "Top issues, feature requests, churn signals and the four-week satisfaction trend, counted from cases.",
            2, lambda c: f"{_weekday(c.feedback.voc.weekday)} {c.feedback.voc.hour:02d}:00", feature="voice_of_customer",
            notice="voc"),
    Routine("reviews", "customers", "Review invites",
            lambda c: f"Every closed case is asked the same way, never picked by score, at most once in "
                      f"{c.feedback.reviews.cooldown_days} days.",
            3, "When a case closes", feature="review_prompts", product_setting="feedback.reviews", notice="review_prompt"),
    # ----- risk -----
    Routine("risk_flags", "risk", "VIP and risk flags",
            "Refund, churn, legal and anger signals become internal badges routed to the product lead or on-call.",
            1, "Every tick", feature="risk_flags",
            fixed="Auto-send and approvals rely on these flags to hold risky replies, so they can't be switched off per product.",
            notice="risk_flag"),
    Routine("incident_linking", "risk", "Incident linking",
            lambda c: f"Groups monitor alerts and the cases that arrive within {c.policy.incident_correlation_minutes:g} minutes "
                      "of them into one incident.",
            1, "When an alert arrives", fixed="Outages aren't tied to one product, so incidents are linked for every product."),
    # ----- team -----
    Routine("handoff", "team", "Shift handoff note",
            "What waits, what is at risk, and what Athena does until the next person starts.",
            2, "End of each shift", feature="hello_athena",
            fixed="Each person turns it on or off for themselves with \"Hello Athena\"; it covers all their work.",
            notice="handoff"),
    Routine("briefing", "team", "Daily briefing",
            "New and resolved cases, pending approvals and urgent work, posted to the team channel.",
            2, _briefing_schedule, config_on=lambda c: c.proactive.daily_briefing_hour is not None,
            config_key="proactive.daily_briefing_hour",
            fixed="One briefing covers every product. Set its hour, or turn it off, in athena.yaml.", notice="briefing"),
    Routine("auto_assign", "team", "Owners for unowned tickets",
            lambda c: "Gives each waiting ticket nobody owns an owner: someone on its inbox, on shift, with the fewest waiting "
                      + {"off": "tickets. Off by default for this Athena; a product may turn it on in its settings (auto_assign).",
                         "suggest": "tickets. Suggested on the case for a person to accept; nobody is assigned.",
                         "assign": "tickets, assigned in Athena and the helpdesk."}[c.policy.auto_assign],
            lambda c: 2 if c.policy.auto_assign == "assign" else 1, lambda c: f"Every {c.proactive.interval_seconds:g} s"),
    # ----- watching -----
    Routine("tech_watch", "watch", "Tech and vulnerability watch",
            "Checks the product's stack against advisory databases once a day, opens a case for what applies and posts a digest.",
            1, "Daily", feature="vuln_watch", notice="tech_digest"),
    Routine("page_watch", "watch", "Page watch",
            "Checks the product's watched pages (changelogs, pricing, status) on their own schedules and opens a case when "
            "one changes.", 1, "Each page's schedule", feature="watched_pages"),
)

BY_ID = {r.id: r for r in ROUTINES}


class RoutineError(ValueError):
    """A refusal the person can act on; the message is safe to show."""


# ----- the switches -------------------------------------------------------------------------------------------------


def switched_off(db: Database, product_id: str | None) -> frozenset[str]:
    """The kv-backed routines switched off for one project."""
    if not product_id:
        return frozenset()
    row = db.kv_get(NAMESPACE, product_id) or {}
    return frozenset(row.get("off") or [])


def all_switched_off(db: Database) -> dict[str, frozenset[str]]:
    """Every project's switched-off routines, in one query (for loops over many cases)."""
    with db.session() as s:
        rows = s.scalars(select(KV).where(KV.namespace == NAMESPACE)).all()
        return {r.key: frozenset((r.value or {}).get("off") or []) for r in rows}


def runs(db: Database, routine_id: str, product_id: str | None) -> bool:
    """Whether a routine may start new work for this project. Work with no project always runs (its feature flag and
    athena.yaml still decide). Routine code paths call this; see the module docstring."""
    if routine_id not in BY_ID:
        raise KeyError(f"unknown routine '{routine_id}'")
    return routine_id not in switched_off(db, product_id)


def _product_switch(product: Product, key: str) -> bool:
    section, name = key.split(".", 1)
    return ((product.settings or {}).get(section) or {}).get(name, True) is not False


def state(athena: Athena, product: Product) -> list[dict[str, Any]]:
    """Each routine for one project: what it does, its level and schedule, and whether it runs, and why not."""
    config = athena.config
    off = switched_off(athena.db, product.id)
    out = []
    for r in ROUTINES:
        feature_on = config.feature(r.feature) if r.feature else True
        config_on = r.config_on(config) if r.config_on else True
        if r.fixed:
            switch_on = True
        elif r.product_setting:
            switch_on = _product_switch(product, r.product_setting)
        else:
            switch_on = r.id not in off
        why_not = ""
        if not feature_on:
            why_not = "Off for this Athena"
        elif not config_on:
            why_not = "Off in athena.yaml"
        hint = ""
        if r.id == "reviews" and feature_on and not (((product.settings or {}).get("feedback") or {}).get("invite_url")
                                                     or config.feedback.reviews.invite_url):
            hint = "Needs a review link"
        level = r.level_for(config)
        out.append({
            "id": r.id, "group": r.group, "name": r.name, "desc": r.text(config), "level": level,
            "gate": GATE_WORDS.get(level, ""), "waits": level >= config.policy.human_approval_from,
            "schedule": r.schedule_for(config), "code": r.code, "feature": r.feature, "feature_on": feature_on,
            "config_on": config_on, "config_key": r.config_key, "fixed": r.fixed, "switchable": not r.fixed and feature_on,
            "switch_on": switch_on, "on": feature_on and config_on and switch_on, "why_not": why_not, "hint": hint,
            "product_setting": r.product_setting, "notice": r.notice,
        })
    return out


def summary(rows: list[dict[str, Any]]) -> dict[str, int]:
    on = [r for r in rows if r["on"]]
    return {"total": len(rows), "on": len(on), "auto": sum(1 for r in on if not r["waits"]),
            "person": sum(1 for r in on if r["waits"]), "code": sum(1 for r in on if r["code"])}


def set_switches(athena: Athena, product_id: str, changes: dict[str, bool], *, by: str) -> list[dict[str, Any]]:
    """Switch routines on or off for one project. Validates every change before saving any. Audited."""
    product = athena.products.get(product_id)
    if product is None:
        raise RoutineError(f"unknown product {product_id}")
    for rid, value in changes.items():
        r = BY_ID.get(rid)
        if r is None:
            raise RoutineError(f"unknown routine '{rid}'")
        if not isinstance(value, bool):
            raise RoutineError(f"{rid}: say true or false")
        if r.fixed and value is False:
            raise RoutineError(f"{r.name} can't be switched off per product: {r.fixed}")
        if r.feature and not athena.config.feature(r.feature) and value is True:
            raise RoutineError(f"{r.name} is off for this Athena; turn on features.{r.feature} in athena.yaml first")
    kv_changes = {k: v for k, v in changes.items() if not BY_ID[k].fixed and not BY_ID[k].product_setting}
    setting_changes = {k: v for k, v in changes.items() if BY_ID[k].product_setting}
    if kv_changes:
        current = set(switched_off(athena.db, product_id))
        for rid, value in kv_changes.items():
            (current.discard if value else current.add)(rid)
        from .db import now

        athena.db.kv_set(NAMESPACE, product_id, {"off": sorted(current), "by": by, "at": now().isoformat(timespec="seconds")})
    if setting_changes:
        with athena.db.session() as s:
            p = s.get(Product, product_id)
            settings = dict(p.settings or {})
            for rid, value in setting_changes.items():
                section, name = BY_ID[rid].product_setting.split(".", 1)
                block = dict(settings.get(section) or {})
                block[name] = value
                settings[section] = block
            p.settings = settings
    changed = {k: v for k, v in changes.items() if not BY_ID[k].fixed}
    if changed:
        athena.db.audit(athena.config.organization_id, by, "routines.updated", product_id=product_id,
                        on=sorted(k for k, v in changed.items() if v), off=sorted(k for k, v in changed.items() if not v))
    return state(athena, athena.products.get(product_id))  # type: ignore[arg-type]


def mark_reviewed(athena: Athena, product_id: str, *, by: str) -> None:
    from .db import now

    athena.db.kv_set(REVIEWED, product_id, {"by": by, "at": now().isoformat(timespec="seconds")})


def reviewed(athena: Athena, product_id: str) -> bool:
    return bool(athena.db.kv_get(REVIEWED, product_id))


# ----- when each routine last did something (Settings → Routines) ------------------------------------------------------


def _when(value: Any) -> Any:
    """A kv timestamp ('2026-11-16T07:00:00Z' or '2026-11-16T07:00:00') as a naive UTC datetime, a bare day
    ('2026-11-16') as a date, else None."""
    from datetime import date, datetime

    if isinstance(value, dict):
        value = value.get("at")
    if not isinstance(value, str) or not value:
        return None
    if len(value) == 10:
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    try:
        return datetime.fromisoformat(value.rstrip("Z")).replace(tzinfo=None)
    except ValueError:
        return None


def last_runs(athena: Athena, product: Product) -> dict[str, Any]:
    """When each routine last did something for this project, read from the records it leaves (naive UTC datetimes, or
    a date for the once-a-day ones that only keep the day).
    A routine that leaves a record but hasn't run yet maps to None; routines that leave no record are left out, so the
    page shows nothing for them rather than a guess. The supervisor's checks (SLA nudges, stalled cases, overdue
    updates, unconfirmed sends) run on every tick for every project, so they show the last tick."""
    from sqlalchemy import func

    from .db import Case, Draft, ScheduledJob
    from .db_feedback import CsatResponse
    from .db_sources import ProductSource
    from .db_watch import WatchedPage

    out: dict[str, Any] = {}
    with athena.db.session() as s:
        cases = select(Case.id).where(Case.product_id == product.id)
        for rid, kind in (("followup_24h", "followup_1"), ("followup_72h", "followup_2")):
            out[rid] = s.scalar(select(func.max(ScheduledJob.done_at)).where(
                ScheduledJob.kind == kind, ScheduledJob.status == "done", ScheduledJob.case_id.in_(cases)))
        out["ack"] = s.scalar(select(func.max(Draft.created_at)).where(Draft.kind == "ack", Draft.case_id.in_(cases)))
        out["source_sync"] = s.scalar(select(func.max(ProductSource.last_synced_at)).where(ProductSource.product_id == product.id))
        out["csat"] = s.scalar(select(func.max(CsatResponse.sent_at)).where(CsatResponse.product_id == product.id))
        out["page_watch"] = s.scalar(select(func.max(WatchedPage.last_checked_at)).where(WatchedPage.product_id == product.id))
    tick = _when(athena.db.kv_get("supervisor", "last_tick"))
    for rid in ("sla_nudges", "stalled", "dev_overdue", "stuck_deliveries"):
        out[rid] = tick
    out["tech_watch"] = _when(athena.db.kv_get("techwatch_last_ok", product.id))
    out["briefing"] = _when(athena.db.kv_get("briefing", "last"))
    out["docs_gaps"] = _when(athena.db.kv_get("docs_gaps", "last_scan"))
    return out
