"""Observability (sprint task M, issue #108): the numbers behind GET /metrics and the `observability` block of
/api/metrics, a quality score per draft, and the alerts that go to a product's alert channel.

Off until `features: {observability: true}`. Everything is counted from what Athena already stores; no model is asked and
nothing about a customer or a person is in a metric. Costs and Jev calls come from the model-call ledger, so they read 0
until `features.model_ledger` is on too.

- `snapshot(athena, since=..., scope=...)`: every number for a period, one section per question. Each section is read on
  its own, so one that fails is named in `errors` and the rest still answer.
- `prometheus(athena)`: the last 24 hours and what is true now, as Prometheus text. METRICS lists every name. They are all
  gauges: the rows behind them can be deleted (retention), so none is a counter that only grows. Labels hold only product
  slugs, model names and fixed words, each list capped, so the number of series stays bounded.
- `draft_quality`: for each reply Athena wrote, Jev's check, the claim check and what the reviewer did, each 0 to 1.
- `tick(athena)`: the alerts. Each condition is told once, stays quiet while it lasts, and is told again only after it
  cleared (kv observability/alerts holds what is active).
"""

from __future__ import annotations

import logging
import re
import statistics
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import case as when
from sqlalchemy import func, select
from sqlalchemy.orm import aliased

from . import coverage
from .autosend import VIA as AUTO_SEND
from .db import Approval, AuditEvent, Case, Draft, Outbound, now
from .db_ledger import ModelCall
from .db_pager import Page
from .db_queue import QueuedAction
from .dispatch import held_card
from .learning import LEARNED_KINDS
from .offhours import handled
from .owner_sla import minutes_words, target_minutes
from .queue import OPEN as QUEUE_OPEN
from .scope import Scope

if TYPE_CHECKING:
    from .runtime import Athena

log = logging.getLogger("athena.observability")

FEATURE = "observability"
NS = "observability"  # kv: "alerts" (what is active now), "jev_down" (since when Jev can't be asked: no key, no budget)
HOLDING = "holding"  # Draft.kind of a holding reply
WINDOW = timedelta(hours=24)  # what a `_24h` metric covers
MAX_PRODUCTS, MAX_MODELS = 50, 20  # label values kept by name; the rest are summed as "other"
MAX_ROWS = 2000  # the most drafts, rejects or pages read one by one for one answer, newest first
MAX_DRAFTS_LISTED = 50

ROUTES = ("brain", "kb", "mark", "fallback", "untriaged")
OUTCOMES = {"approved_unedited": 1.0, "approved_edited": 0.5, "rejected": 0.0}  # a reviewer's decision as a score
SCORES = ("jev_check", "verification", "reviewer", "overall")

# Why a draft was rejected, from the reviewer's own words. The words can name a customer, so only the group is counted.
# First match wins; anything else is "other", an empty note is "no_reason".
REJECT_REASONS: dict[str, re.Pattern[str]] = {
    "not_needed": re.compile(r"\b(already (answered|replied|sent|solved|resolved|fixed)|duplicate|no reply needed|not needed|spam)\b", re.I),
    "policy": re.compile(r"\b(polic(y|ies)|refund\w*|promis\w*|legal|gdpr|privacy|discount\w*|not allowed)\b", re.I),
    "wrong_facts": re.compile(r"\b(wrong|incorrect|inaccurate|not true|untrue|false|outdated|hallucinat\w*|made up|invented|"
                              r"doesn'?t exist|does not exist|unsupported|mistake\w*)\b", re.I),
    "incomplete": re.compile(r"\b(incomplete|missing|didn'?t answer|did not answer|doesn'?t answer|does not answer|missed|more detail\w*|"
                             r"vague|too short|investigate)\b", re.I),
    "tone": re.compile(r"\b(tone|rude|cold|robotic|formal|friendl\w*|wording|too long|shorter|rephrase|rewrite|language)\b", re.I),
}
REASONS = (*REJECT_REASONS, "other", "no_reason")

METRICS: dict[str, str] = {
    "athena_cases_24h": "Customer cases in the last 24 h by the level and route of their latest sort (untriaged: Jev never sorted it).",
    "athena_jev_up": "1 while Jev can be asked and its last call answered, else 0 (0 while features.jev is off).",
    "athena_jev_unavailable_seconds": "How long Jev has not answered, in seconds; 0 while it works or is off.",
    "athena_jev_calls_24h": "Jev calls in the last 24 h by outcome (needs features.model_ledger).",
    "athena_jev_fallbacks_24h": "Messages in the last 24 h that Jev couldn't sort, so the Brain decided.",
    "athena_model_calls_24h": "Model calls in the last 24 h by product and model (needs features.model_ledger).",
    "athena_model_cost_usd_24h": "US dollars spent on models in the last 24 h by product and model (needs features.model_ledger).",
    "athena_model_unpriced_calls_24h": "Model calls in the last 24 h whose price isn't known, so the cost leaves them out.",
    "athena_model_cost_today_usd": "US dollars spent on models since 00:00 UTC, by product.",
    "athena_model_cost_budget_usd": "The daily model budget for the whole install (observability.daily_cost_usd); 0 when none is set.",
    "athena_drafts_approved_24h": "Athena's customer drafts a person approved in the last 24 h, by product.",
    "athena_drafts_approved_unedited_24h": "Of those, the ones approved exactly as Athena wrote them.",
    "athena_drafts_approved_unedited_ratio": "Share of approved drafts nobody edited, 0 to 1, last 24 h; absent with no approvals.",
    "athena_drafts_rejected_24h": "Drafts a person rejected in the last 24 h, by the kind of reason they gave.",
    "athena_draft_quality_score": "Average quality score of the drafts written in the last 24 h, 0 to 1, by component.",
    "athena_drafts_scored_24h": "How many drafts each quality average is made of.",
    "athena_cases_answered_24h": "Cases sent an answer in the last 24 h, by where it came from (knowledge: a verified entry was adapted).",
    "athena_holding_replies_24h": "Holding replies sent to customers in the last 24 h, by product.",
    "athena_auto_actions_24h": "Actions Athena took on her own off hours in the last 24 h.",
    "athena_pages_24h": "Pages started in the last 24 h by where they stand now.",
    "athena_pages_open": "Pages nobody has acknowledged yet and that are still going up the ladder.",
    "athena_page_ack_seconds": "Time from a page to its acknowledgment, pages of the last 24 h (stat: median or max).",
    "athena_queue_items": "Queued actions that wait for a person, by product.",
    "athena_queue_oldest_age_seconds": "Age of the oldest queued action that waits for a person, by product.",
    "athena_alerts_active": "Alert conditions that hold now and were told to the team, by alert.",
    "athena_metrics_errors": "Sections of these metrics that couldn't be read this time; their numbers are missing.",
}


def enabled(athena: Athena) -> bool:
    return athena.config.feature(FEATURE)


# ----- the numbers -------------------------------------------------------------------------------------------------------


@dataclass
class Period:
    """What a section is asked for: the time window, and whose cases count."""

    athena: Athena
    since: datetime
    at: datetime
    scope: Scope

    @property
    def org(self) -> str:
        return self.athena.config.organization_id

    def only(self, stmt: Any, column: Any) -> Any:
        """Keep the rows on cases this person may see; someone who sees everything also sees rows on no case."""
        if self.scope.everything:
            return stmt
        return stmt.where(column.in_(self.scope.filter_cases(select(Case.id).where(Case.org_id == self.org))))


def _cases(p: Period) -> list[dict[str, Any]]:
    triaged = (AuditEvent.org_id == p.org, AuditEvent.action == "jev.triage")
    latest = p.only(select(func.max(AuditEvent.id)).where(*triaged, AuditEvent.created_at >= p.since), AuditEvent.case_id)
    kind, level = AuditEvent.detail[("route", "kind")].as_string(), AuditEvent.detail[("route", "level")].as_integer()
    # A case made in the period can only have been sorted in it, so this list is short and read once.
    sorted_ids = select(AuditEvent.case_id).where(*triaged, AuditEvent.created_at >= p.since, AuditEvent.case_id.is_not(None))
    with p.athena.db.session() as s:
        # Grouped outside: PostgreSQL doesn't take two copies of a JSON path with bound values for the same expression.
        sorts = select(kind.label("kind"), level.label("level")).where(AuditEvent.id.in_(latest.group_by(AuditEvent.case_id))).subquery()
        rows = s.execute(select(sorts.c.kind, sorts.c.level, func.count()).group_by(sorts.c.kind, sorts.c.level)).all()
        untriaged = s.scalar(p.scope.filter_cases(select(func.count()).select_from(Case).where(
            Case.org_id == p.org, Case.kind == "customer", Case.created_at >= p.since, Case.id.not_in(sorted_ids)))) or 0
    counts: Counter[tuple[str, int | None]] = Counter()
    for route, lvl, n in rows:
        counts[(route if route in ROUTES else "unknown", lvl if lvl in range(6) else None)] += n
    if untriaged:
        counts[("untriaged", None)] = untriaged
    return [{"route": r, "level": lvl, "cases": n}
            for (r, lvl), n in sorted(counts.items(), key=lambda kv: (kv[0][0], -1 if kv[0][1] is None else kv[0][1]))]


def _jev(p: Period) -> dict[str, Any]:
    state = jev_state(p.athena, p.at)
    with p.athena.db.session() as s:
        by_outcome = dict(s.execute(p.only(select(ModelCall.outcome, func.count()).where(
            ModelCall.purpose == "jev", ModelCall.created_at >= p.since), ModelCall.case_id).group_by(ModelCall.outcome)).all())
        fallbacks = s.scalar(p.only(select(func.count()).select_from(AuditEvent).where(
            AuditEvent.org_id == p.org, AuditEvent.action == "jev.triage", AuditEvent.created_at >= p.since,
            AuditEvent.detail[("route", "kind")].as_string() == "fallback"), AuditEvent.case_id)) or 0
    ok = by_outcome.pop("ok", 0)
    return {**state, "calls": ok + sum(by_outcome.values()), "answered": ok, "failed": sum(by_outcome.values()), "fallbacks": fallbacks}


def _cost(p: Period) -> dict[str, Any]:
    day = func.date(ModelCall.created_at)
    stmt = p.only(select(day, Case.product_id, ModelCall.model, func.count(), func.sum(ModelCall.cost_usd),
                         func.sum(when((ModelCall.cost_usd.is_(None), 1), else_=0)), func.sum(ModelCall.input_tokens),
                         func.sum(ModelCall.output_tokens))
                  .outerjoin(Case, Case.id == ModelCall.case_id).where(ModelCall.created_at >= p.since), ModelCall.case_id)
    with p.athena.db.session() as s:
        rows = s.execute(stmt.group_by(day, Case.product_id, ModelCall.model)).all()
    slugs = _slugs(p.athena)
    entries = [{"day": str(d), "product": slugs.get(pid), "model": model or "unknown", "calls": n, "cost_usd": round(usd or 0.0, 6),
                "unpriced": int(unpriced or 0), "input_tokens": int(tin or 0), "output_tokens": int(tout or 0)}
               for d, pid, model, n, usd, unpriced, tin, tout in rows]
    entries.sort(key=lambda e: (e["day"], -e["cost_usd"], str(e["product"]), e["model"]))
    today = cost_today(p.athena, p.at, only=p.only)
    return {"by_day": entries, "total_usd": round(sum(e["cost_usd"] for e in entries), 6), "calls": sum(e["calls"] for e in entries),
            "unpriced_calls": sum(e["unpriced"] for e in entries), "today_usd": round(sum(today.values()), 6),
            "today_by_product": [{"product": slugs.get(pid), "cost_usd": round(usd, 6)} for pid, usd in
                                 sorted(today.items(), key=lambda kv: (-kv[1], str(kv[0])))]}


def cost_today(athena: Athena, at: datetime, *, only: Callable[[Any, Any], Any] | None = None) -> dict[str | None, float]:
    """US dollars since 00:00 UTC by products.id (None: calls on no product), the same day Jev's own budget uses."""
    midnight = at.replace(hour=0, minute=0, second=0, microsecond=0)
    stmt = select(Case.product_id, func.sum(ModelCall.cost_usd)).select_from(ModelCall).outerjoin(
        Case, Case.id == ModelCall.case_id).where(ModelCall.created_at >= midnight)
    if only is not None:
        stmt = only(stmt, ModelCall.case_id)
    with athena.db.session() as s:
        return {pid: float(usd or 0.0) for pid, usd in s.execute(stmt.group_by(Case.product_id))}


def _approvals(p: Period) -> dict[str, Any]:
    """Of Athena's customer drafts a person approved, how many went out as she wrote them. An edit keeps the draft's thread,
    so an edited draft is hers when that thread holds a revision no person wrote. Auto-sends are nobody's decision."""
    people = [x.id for x in p.athena.identity.all()]
    first = aliased(Draft)
    edited = Draft.meta["edited_from"].as_string().is_not(None)
    hers = select(first.id).where(first.thread_key == Draft.thread_key, first.created_by.not_in(people)).exists()
    decided = select(Approval.draft_id).where(Approval.decision == "approve", Approval.via != AUTO_SEND, Approval.created_at >= p.since)
    stmt = p.only(select(Case.product_id, func.count(), func.sum(when((edited, 0), else_=1))).select_from(Draft)
                  .outerjoin(Case, Case.id == Draft.case_id)
                  .where(Draft.id.in_(decided), Draft.kind.in_(LEARNED_KINDS), hers), Draft.case_id)
    with p.athena.db.session() as s:
        rows = s.execute(stmt.group_by(Case.product_id)).all()
    slugs = _slugs(p.athena)

    def rate(approved: int, unedited: int) -> dict[str, Any]:
        return {"approved": approved, "unedited": unedited, "rate": round(unedited / approved, 3) if approved else None}

    return {**rate(sum(r[1] for r in rows), sum(int(r[2] or 0) for r in rows)),
            "by_product": [{"product": slugs.get(pid), **rate(n, int(same or 0))} for pid, n, same in sorted(rows, key=lambda r: -r[1])]}


def reject_reason(note: str | None) -> str:
    """The group a reviewer's reject note falls in (REASONS): fixed words, never the note itself."""
    if not (note or "").strip():
        return "no_reason"
    return next((name for name, words in REJECT_REASONS.items() if words.search(note or "")), "other")


def _rejects(p: Period) -> dict[str, int]:
    stmt = p.only(select(Approval.note).join(Draft, Draft.id == Approval.draft_id).where(
        Approval.decision == "reject", Approval.created_at >= p.since), Draft.case_id)
    with p.athena.db.session() as s:
        found = Counter(reject_reason(n) for n in s.scalars(stmt.order_by(Approval.created_at.desc()).limit(MAX_ROWS)))
    return {name: found[name] for name in REASONS}


def _knowledge(p: Period) -> dict[str, Any]:
    """The share of answered cases that a verified knowledge entry answered (features.knowledge_answers)."""
    from .knowledge_answers import answered_from_kb

    found = answered_from_kb(p.athena.db, since=p.since, narrow=lambda stmt: p.only(stmt, Draft.case_id))
    return {k: found[k] for k in ("answered", "from_kb", "share")}


def _holding(p: Period) -> dict[str, Any]:
    stmt = p.only(select(Case.product_id, func.count()).select_from(Outbound).join(Draft, Draft.id == Outbound.draft_id)
                  .outerjoin(Case, Case.id == Draft.case_id)
                  .where(Outbound.status == "sent", Outbound.sent_at >= p.since, Draft.kind == HOLDING), Draft.case_id)
    with p.athena.db.session() as s:
        rows = s.execute(stmt.group_by(Case.product_id)).all()
    slugs = _slugs(p.athena)
    return {"sent": sum(n for _, n in rows), "by_product": [{"product": slugs.get(pid), "sent": n} for pid, n in rows]}


def _auto(p: Period) -> int:
    with p.athena.db.session() as s:
        return s.scalar(p.only(select(func.count()).select_from(AuditEvent).where(
            *handled(p.org, p.since)), AuditEvent.case_id)) or 0


def _pages(p: Period) -> dict[str, Any]:
    mine = p.only(select(Page.status, Page.created_at, Page.acked_at).where(Page.org_id == p.org, Page.created_at >= p.since), Page.case_id)
    with p.athena.db.session() as s:
        rows = s.execute(mine.order_by(Page.created_at.desc()).limit(MAX_ROWS)).all()
        still_open = s.scalar(p.only(select(func.count()).select_from(Page).where(Page.org_id == p.org, Page.status == "open"),
                                     Page.case_id)) or 0
    waits = [max(0.0, (acked - started).total_seconds()) for _, started, acked in rows if acked is not None]
    by_status = Counter(status for status, _, _ in rows)
    return {"started": len(rows), "by_status": {k: by_status[k] for k in ("open", "acked", "exhausted", "cancelled")}, "open_now": still_open,
            "median_ack_seconds": round(statistics.median(waits), 1) if waits else None, "max_ack_seconds": max(waits) if waits else None}


def _queue(p: Period) -> dict[str, Any]:
    stmt = p.only(select(QueuedAction.product_id, func.count(), func.min(QueuedAction.created_at)).where(
        QueuedAction.org_id == p.org, QueuedAction.state.in_(QUEUE_OPEN)), QueuedAction.case_id)
    with p.athena.db.session() as s:
        rows = s.execute(stmt.group_by(QueuedAction.product_id)).all()
    slugs = _slugs(p.athena)
    by_product = [{"product": slugs.get(pid), "items": n, "oldest_age_seconds": round(max(0.0, (p.at - oldest).total_seconds()), 1)}
                  for pid, n, oldest in rows]
    by_product.sort(key=lambda e: -e["oldest_age_seconds"])
    return {"items": sum(e["items"] for e in by_product), "oldest_age_seconds": max((e["oldest_age_seconds"] for e in by_product), default=0.0),
            "by_product": by_product}


# ----- a quality score per draft -----------------------------------------------------------------------------------------


def _jev_score(value: Any) -> float | None:
    """Jev's check of a draft, from the draft's meta.jev_check: {"score": 0 to 1} or the number alone."""
    if isinstance(value, dict):
        value = value.get("score")
    if isinstance(value, bool) or not isinstance(value, int | float) or not 0 <= value <= 1:
        return None
    return round(float(value), 3)


def _claims_score(status: Any, counts: Any) -> float | None:
    """The share of a draft's claims its evidence doesn't contradict or leave unsupported; None when it wasn't checked."""
    if status != "verified" or not isinstance(counts, dict):
        return None
    total = sum(int(counts.get(k) or 0) for k in ("supported", "unsupported", "unverifiable"))
    return round(1 - int(counts.get("unsupported") or 0) / total, 3) if total else 1.0


def draft_quality(p: Period) -> dict[str, Any]:
    """Each customer reply Athena wrote in the period with its three scores (0 to 1, None: not known) and their average:
    Jev's check, the claim check (verification.py), and the reviewer (1 sent as written, 0.5 edited, 0 rejected)."""
    check = ("verification", "status"), ("verification", "revision"), ("verification", "counts")
    stmt = p.only(select(Draft.id, Draft.case_id, Draft.kind, Draft.status, Draft.revision, Draft.created_by, Draft.created_at,
                         Draft.meta["edited_from"].as_string().label("edited_from"), Draft.meta["jev_check"].label("jev"),
                         Draft.meta[check[0]].as_string().label("check_status"), Draft.meta[check[1]].as_integer().label("check_revision"),
                         Draft.meta[check[2]].label("counts"))
                  .where(Draft.kind.in_((*LEARNED_KINDS, HOLDING)), Draft.created_at >= p.since), Draft.case_id)
    with p.athena.db.session() as s:
        rows = s.execute(stmt.order_by(Draft.created_at.desc()).limit(MAX_ROWS)).all()
        approved = set(s.scalars(select(Approval.draft_id).where(
            Approval.decision == "approve", Approval.via != AUTO_SEND, Approval.created_at >= p.since)))
    people = {x.id for x in p.athena.identity.all()}
    edits = {r.edited_from: r for r in reversed(rows) if r.edited_from}  # the newest edit of each draft
    drafts = []
    for r in rows:
        if r.edited_from or r.created_by in people:
            continue  # a person's words: theirs, not Athena's to score
        final, seen = r, {r.id}
        while (after := edits.get(final.id)) is not None and after.id not in seen:
            final = after
            seen.add(after.id)
        if final.id in approved:
            outcome = "approved_unedited" if final is r else "approved_edited"
        elif final.status == "rejected":
            outcome = "rejected"
        else:
            outcome = {"pending": "waiting", "sent": "automatic", "approved": "automatic"}.get(final.status, "replaced")
        scores = {"jev_check": _jev_score(r.jev),
                  "verification": _claims_score(r.check_status, r.counts) if r.check_revision == r.revision else None,
                  "reviewer": OUTCOMES.get(outcome)}
        known = [v for v in scores.values() if v is not None]
        drafts.append({"draft_id": r.id, "case_id": r.case_id, "kind": r.kind, "created_at": r.created_at.isoformat(timespec="seconds"),
                       "outcome": outcome, **scores, "overall": round(statistics.fmean(known), 3) if known else None})
    known_of = {k: [d[k] for d in drafts if d[k] is not None] for k in SCORES}
    return {"drafts": len(drafts), "average": {k: round(statistics.fmean(v), 3) if v else None for k, v in known_of.items()},
            "scored": {k: len(v) for k, v in known_of.items()}, "outcomes": dict(Counter(d["outcome"] for d in drafts)),
            "latest": drafts[:MAX_DRAFTS_LISTED]}


SECTIONS: dict[str, Callable[[Period], Any]] = {
    "cases": _cases, "jev": _jev, "cost": _cost, "approvals": _approvals, "reject_reasons": _rejects, "quality": draft_quality,
    "knowledge": _knowledge, "holding_replies": _holding, "automatic_actions": _auto, "pages": _pages, "queue": _queue,
}


def snapshot(athena: Athena, *, since: datetime, at: datetime | None = None, scope: Scope | None = None) -> dict[str, Any]:
    """Every section for one period, within a person's product scope. A section that can't be read is None and named in
    `errors`, so one broken table never hides the rest."""
    p = Period(athena, since, at or now(), scope or Scope(None))
    out: dict[str, Any] = {"since": since.isoformat(timespec="seconds"), "errors": []}
    for name, read in SECTIONS.items():
        try:
            out[name] = read(p)
        except Exception:  # noqa: BLE001 - see the docstring
            log.exception("the %s metrics couldn't be read", name)
            out[name] = None
            out["errors"].append(name)
    if p.scope.everything:
        out["alerts_active"] = [{"alert": v.get("alert"), "since": v.get("since")} for v in _active(athena).values()]
    return out


# ----- Prometheus text ---------------------------------------------------------------------------------------------------


def _slugs(athena: Athena) -> dict[str | None, str]:
    return {x.id: x.slug for x in athena.products.all()}


def _escape(value: str) -> str:
    return value.replace("\\", r"\\").replace('"', r"\"").replace("\n", " ")


def _number(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else repr(round(float(value), 6))


def prometheus(athena: Athena, at: datetime | None = None) -> str:
    """The whole install's numbers in the Prometheus text format (0.0.4). Every known product has a row for each
    per-product number, 0 when nothing happened, so a panel or a rule never sees a gap."""
    at = at or now()
    snap = snapshot(athena, since=at - WINDOW, at=at)
    slugs = sorted(set(_slugs(athena).values()))
    kept = set(slugs[:MAX_PRODUCTS])
    names = [*slugs[:MAX_PRODUCTS], *(["other"] if len(slugs) > MAX_PRODUCTS else []), "none"]
    samples: dict[str, dict[tuple[tuple[str, str], ...], float]] = {name: {} for name in METRICS}

    def put(metric: str, value: float | None, **labels: Any) -> None:
        if value is not None:
            key = tuple((k, str(v)) for k, v in labels.items())
            samples[metric][key] = samples[metric].get(key, 0) + value

    def product(slug: str | None) -> str:
        return "none" if slug is None else (slug if slug in kept else "other")

    if (cases := snap["cases"]) is not None:
        for route in ROUTES:
            put("athena_cases_24h", 0, level="none", route=route)
        for c in cases:
            put("athena_cases_24h", c["cases"], level="none" if c["level"] is None else c["level"], route=c["route"])
    if (jev := snap["jev"]) is not None:
        put("athena_jev_up", int(jev["up"]))
        put("athena_jev_unavailable_seconds", jev["unavailable_seconds"])
        put("athena_jev_calls_24h", jev["answered"], outcome="ok")
        put("athena_jev_calls_24h", jev["failed"], outcome="error")
        put("athena_jev_fallbacks_24h", jev["fallbacks"])
    if (cost := snap["cost"]) is not None:
        by_model: Counter[str] = Counter()
        for e in cost["by_day"]:
            by_model[e["model"]] += e["calls"]
        top = {m for m, _ in by_model.most_common(MAX_MODELS)}
        for e in cost["by_day"]:
            labels = {"product": product(e["product"]), "model": e["model"] if e["model"] in top else "other"}
            put("athena_model_calls_24h", e["calls"], **labels)
            put("athena_model_cost_usd_24h", e["cost_usd"], **labels)
        put("athena_model_unpriced_calls_24h", cost["unpriced_calls"])
        for name in names:
            put("athena_model_cost_today_usd", 0, product=name)
        for e in cost["today_by_product"]:
            put("athena_model_cost_today_usd", e["cost_usd"], product=product(e["product"]))
    put("athena_model_cost_budget_usd", athena.config.observability.daily_cost_usd or 0)
    if (approvals := snap["approvals"]) is not None:
        for name in names:
            put("athena_drafts_approved_24h", 0, product=name)
            put("athena_drafts_approved_unedited_24h", 0, product=name)
        for e in approvals["by_product"]:
            put("athena_drafts_approved_24h", e["approved"], product=product(e["product"]))
            put("athena_drafts_approved_unedited_24h", e["unedited"], product=product(e["product"]))
        put("athena_drafts_approved_unedited_ratio", approvals["rate"])
    if (rejects := snap["reject_reasons"]) is not None:
        for reason, n in rejects.items():
            put("athena_drafts_rejected_24h", n, reason=reason)
    if (quality := snap["quality"]) is not None:
        for component in SCORES:
            put("athena_draft_quality_score", quality["average"][component], component=component)
            put("athena_drafts_scored_24h", quality["scored"][component], component=component)
    if (kb := snap["knowledge"]) is not None:
        put("athena_cases_answered_24h", kb["from_kb"], source="knowledge")
        put("athena_cases_answered_24h", kb["answered"] - kb["from_kb"], source="run")
    if (holding := snap["holding_replies"]) is not None:
        for name in names:
            put("athena_holding_replies_24h", 0, product=name)
        for e in holding["by_product"]:
            put("athena_holding_replies_24h", e["sent"], product=product(e["product"]))
    put("athena_auto_actions_24h", snap["automatic_actions"])
    if (pages := snap["pages"]) is not None:
        for status, n in pages["by_status"].items():
            put("athena_pages_24h", n, status=status)
        put("athena_pages_open", pages["open_now"])
        put("athena_page_ack_seconds", pages["median_ack_seconds"], stat="median")
        put("athena_page_ack_seconds", pages["max_ack_seconds"], stat="max")
    if (waiting := snap["queue"]) is not None:
        ages: dict[str, float] = dict.fromkeys(names, 0.0)
        for name in names:
            put("athena_queue_items", 0, product=name)
        for e in waiting["by_product"]:
            put("athena_queue_items", e["items"], product=product(e["product"]))
            ages[product(e["product"])] = max(ages[product(e["product"])], e["oldest_age_seconds"])
        for name, age in ages.items():
            put("athena_queue_oldest_age_seconds", age, product=name)
    active = Counter(a["alert"] for a in snap["alerts_active"])
    for alert in ALERTS:
        put("athena_alerts_active", active[alert], alert=alert)
    put("athena_metrics_errors", len(snap["errors"]))

    lines = []
    for name, words in METRICS.items():
        if not samples[name]:
            continue
        lines += [f"# HELP {name} {_escape(words)}", f"# TYPE {name} gauge"]
        for key, value in samples[name].items():
            shown = ",".join(f'{k}="{_escape(v)}"' for k, v in key)
            lines.append(f"{name}{{{shown}}} {_number(value)}" if shown else f"{name} {_number(value)}")
    return "\n".join(lines) + "\n"


# ----- alerts ------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Alert:
    key: str  # one condition: what is told once until it clears
    text: str  # for a team channel: no customer's or person's name
    product_id: str | None = None  # whose alert channel hears it; None: the team's


def _time(value: Any) -> datetime | None:
    """A kv timestamp ("2026-12-10T10:00:00Z") as the database's naive UTC, or None."""
    try:
        return datetime.fromisoformat(str(value).removesuffix("Z")) if value else None
    except ValueError:
        return None


def jev_state(athena: Athena, at: datetime) -> dict[str, Any]:
    """{enabled, up, unavailable_seconds, since}. Jev is unavailable while its last call failed, or while it can't be asked
    at all (no key, today's budget spent), which has no marker of its own: tick() notes when it first saw that."""
    status = athena.jev.status()
    if not status["enabled"] or status["reachable"] is not False:
        return {"enabled": status["enabled"], "up": bool(status["enabled"]), "unavailable_seconds": 0, "since": None}
    since = _time(status["since"]) or _time(athena.db.kv_get(NS, "jev_down"))
    return {"enabled": True, "up": False, "unavailable_seconds": round(max(0.0, (at - since).total_seconds())) if since else 0,
            "since": since.isoformat() if since else None}


def _cost_alerts(athena: Athena, at: datetime) -> list[Alert]:
    cfg = athena.config.observability
    if cfg.daily_cost_usd is None and not cfg.product_daily_cost_usd:
        return []
    spent = cost_today(athena, at)
    day = at.date().isoformat()  # in the key: a new day over budget is a new condition, even if no tick ran at midnight
    out = []
    total = sum(spent.values())
    if cfg.daily_cost_usd is not None and total > cfg.daily_cost_usd:
        out.append(Alert(f"cost:all:{day}", f"Model cost today is ${total:.2f}, over the daily budget of ${cfg.daily_cost_usd:.2f} "
                                            "(all products, since 00:00 UTC)."))
    for product in athena.products.all():
        budget, used = cfg.product_daily_cost_usd.get(product.slug), spent.get(product.id, 0.0)
        if budget is not None and used > budget:
            out.append(Alert(f"cost:{product.id}:{day}", f"Model cost today for {product.name or product.slug} is ${used:.2f}, over its "
                                                         f"daily budget of ${budget:.2f} (since 00:00 UTC).", product.id))
    return out


def _jev_alerts(athena: Athena, at: datetime) -> list[Alert]:
    from .model_health import jev as jev_health

    status = athena.jev.status()
    down = status["enabled"] and status["reachable"] is False
    noted = athena.db.kv_get(NS, "jev_down")
    if down and not noted:
        athena.db.kv_set(NS, "jev_down", at.isoformat() + "Z")
    elif noted and not down:
        athena.db.kv_set(NS, "jev_down", None)
    state = jev_state(athena, at)
    if state["unavailable_seconds"] <= athena.config.observability.jev_down_minutes * 60:
        return []
    words = jev_health(athena, public=True)["words"] or "Jev can't answer"  # fixed words, never the provider's own error
    return [Alert("jev", f"{words}: unavailable for {minutes_words(state['unavailable_seconds'] / 60)}. New messages are sorted by the "
                         "Brain and Athena's own rules until it answers again. Settings → Health says why.")]


async def _probe_jev(athena: Athena, at: datetime) -> None:
    """Nobody asks Jev anything while messages are quiet, so one failed call would look like a long outage. Before saying
    so, and until it recovers, ask it something small: an answer clears its health marker."""
    if athena.jev.unavailable_reason() is None and jev_state(athena, at)["unavailable_seconds"] > \
            athena.config.observability.jev_down_minutes * 60:
        await athena.jev.ask_yes_no("Is this message a health check?", {"message": "health check"}, purpose="health")


def _queue_alerts(athena: Athena, at: datetime) -> list[Alert]:
    """One per product. A queued action is late after `queue_sla_minutes`, or else its own case's first-reply target,
    counted only while somebody is on shift: overnight it waits on purpose, and the shift-start card brings it up."""
    limit = athena.config.observability.queue_sla_minutes
    products = {x.id: x for x in athena.products.all()}
    # The draft and its own case come in the same query, so whether its card is held is known without a lookup per row,
    # judged by the draft's case as the off-hours shift does (offhours._held)
    drafted = aliased(Case)
    stmt = (select(QueuedAction, Case, Draft, drafted).outerjoin(Case, Case.id == QueuedAction.case_id)
            .outerjoin(Draft, Draft.id == QueuedAction.draft_id).outerjoin(drafted, drafted.id == Draft.case_id)
            .where(QueuedAction.org_id == athena.config.organization_id, QueuedAction.state.in_(QUEUE_OPEN)))
    if limit is not None:
        stmt = stmt.where(QueuedAction.created_at < at - timedelta(minutes=limit))
    late: dict[str | None, list[tuple[float, float]]] = defaultdict(list)
    # Issue #180: a draft whose card is held for a brought-in ticket waits for its customer to write again, on purpose.
    # Those don't count in the rows read, so a big bring-in's held drafts can't hide an ordinary late action.
    rows: list[Any] = []
    offset = 0
    while len(rows) < MAX_ROWS:
        with athena.db.session() as s:
            page = list(s.execute(stmt.order_by(QueuedAction.created_at, QueuedAction.id).offset(offset).limit(MAX_ROWS)))
        offset += len(page)
        rows += [(row, case) for row, case, draft, own in page if not held_card(draft, own)][:MAX_ROWS - len(rows)]
        if len(page) < MAX_ROWS:
            break
    for row, case in rows:
        target = limit if limit is not None else (target_minutes(athena, case, products.get(case.product_id)) if case is not None
                                                  else float(athena.config.policy.first_response_minutes))
        age = (at - row.created_at).total_seconds() / 60
        if age > target:
            late[row.product_id].append((age, target))
    out = []
    for product_id, found in late.items():
        if limit is None and coverage.alone(athena, product_id):
            continue
        age, target = found[0]  # oldest first
        name = (products[product_id].name or products[product_id].slug) if product_id in products else "no product"
        out.append(Alert(f"queue:{product_id or 'none'}", f"{len(found)} queued action{'s' if len(found) != 1 else ''} for {name} "
                         f"{'have' if len(found) != 1 else 'has'} waited past target; the oldest {minutes_words(age)} "
                         f"(target {minutes_words(target)}).", product_id))
    return out


def _page_alerts(athena: Athena, at: datetime) -> list[Alert]:
    """One per page. Pages older than a day are left alone: the pager told the whole team when its ladder ran out."""
    stmt = select(Page.id, Page.case_id, Page.product_id, Page.created_at, Page.step).where(
        Page.org_id == athena.config.organization_id, Page.status.in_(("open", "exhausted")), Page.created_at >= at - WINDOW,
        Page.created_at < at - timedelta(minutes=athena.config.observability.page_ack_minutes))
    with athena.db.session() as s:
        rows = s.execute(stmt.order_by(Page.created_at).limit(MAX_ROWS)).all()
    return [Alert(f"page:{r.id}", f"Page {r.id}{f' on {r.case_id}' if r.case_id else ''} is not acknowledged after "
                                  f"{minutes_words((at - r.created_at).total_seconds() / 60)} ({r.step} call-out{'s' if r.step != 1 else ''} "
                                  "so far). Someone please take it.", r.product_id) for r in rows]


ALERTS: dict[str, Callable[[Athena, datetime], list[Alert]]] = {
    "cost_over_budget": _cost_alerts, "jev_unavailable": _jev_alerts, "queue_late": _queue_alerts, "page_unacknowledged": _page_alerts,
}


def _active(athena: Athena) -> dict[str, dict[str, Any]]:
    return dict(athena.db.kv_get(NS, "alerts") or {})


async def tick(athena: Athena, at: datetime | None = None) -> dict[str, int] | None:
    """Tell the team about each condition that started and forget the ones that ended. A condition is noted before it is
    told, so a crash in between can't repeat it every minute; the notice outbox retries a channel that refuses it. A
    check that fails leaves its conditions as they were, and the failure is raised at the end so Health shows it."""
    if not enabled(athena):
        return None
    at = at or now()
    org = athena.config.organization_id
    active, raised, cleared = _active(athena), 0, 0
    failure: Exception | None = None
    await _probe_jev(athena, at)
    for name, check in ALERTS.items():
        try:
            found = {a.key: a for a in check(athena, at)}
        except Exception as e:  # noqa: BLE001 - the other alerts still run
            log.exception("the %s alert couldn't be checked", name)
            failure = e
            continue
        for key in [k for k, v in active.items() if v.get("alert") == name and k not in found]:
            del active[key]
            athena.db.kv_set(NS, "alerts", dict(active))
            athena.db.audit(org, "athena", "alert.cleared", None, alert=name, key=key)
            cleared += 1
        for key, alert in found.items():
            if key in active:
                continue
            active[key] = {"alert": name, "since": at.isoformat(timespec="seconds") + "Z"}
            athena.db.kv_set(NS, "alerts", dict(active))
            try:
                await athena.dispatcher.notify_team(alert.text, kind="ops_alert", product_id=alert.product_id)
            except Exception as e:  # noqa: BLE001 - not even recorded in the outbox: tell it on the next tick
                log.exception("the %s alert couldn't be told", name)
                failure = e
                del active[key]
                athena.db.kv_set(NS, "alerts", dict(active))
                continue
            athena.db.audit(org, "athena", "alert.raised", None, alert=name, key=key, product_id=alert.product_id)
            raised += 1
    if failure is not None:
        raise failure
    return {"raised": raised, "cleared": cleared, "active": len(active)}
