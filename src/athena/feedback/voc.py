"""The weekly voice-of-the-customer report per product. Every count comes from records."""

from __future__ import annotations

import re
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from ..db import Case, DevIssue, Message, Product, now
from ..db_feedback import CsatResponse
from ..signals import detect

if TYPE_CHECKING:
    from ..runtime import Athena

FEATURE_CATEGORY = re.compile(r"feature|enhancement|request", re.I)
WEEKS_OF_TREND = 4


def voice_of_customer(athena: Athena, product: Product, *, days: int = 7) -> dict[str, Any]:
    org = athena.config.organization_id
    at = now()
    since = at - timedelta(days=days)
    with athena.db.session() as s:
        cases = list(s.scalars(select(Case).where(Case.org_id == org, Case.product_id == product.id, Case.kind == "customer",
                                                  Case.created_at >= since)))
        ids = [c.id for c in cases]
        inbound = list(s.scalars(select(Message).where(Message.case_id.in_(ids), Message.direction == "inbound"))) if ids else []
        issues = list(s.scalars(select(DevIssue).where(DevIssue.case_id.in_(ids)))) if ids else []
        trend_since = at - timedelta(days=7 * WEEKS_OF_TREND)
        answers = list(s.scalars(select(CsatResponse).where(CsatResponse.product_id == product.id, CsatResponse.score.is_not(None),
                                                            CsatResponse.answered_at >= trend_since)))

    # Top issues: what triage filed them under.
    groups: dict[str, list[Case]] = {}
    for c in cases:
        groups.setdefault((c.category or "uncategorized").strip().lower(), []).append(c)
    top = sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    top_issues = [{"category": k, "cases": len(v), "customers": len({c.customer_id for c in v if c.customer_id}),
                   "examples": [c.id for c in v[:3]]} for k, v in top[:8]]

    # Feature requests, grouped by the engineering issue they were linked to.
    requests = [c for c in cases if c.category and FEATURE_CATEGORY.search(c.category)]
    by_case = {c.id: c for c in requests}
    linked: dict[str, dict[str, Any]] = {}
    for issue in issues:
        c = by_case.get(issue.case_id)
        if c is None:
            continue
        entry = linked.setdefault(issue.url or issue.id, {"url": issue.url, "title": issue.title, "state": issue.state,
                                                          "customers": set(), "cases": []})
        entry["cases"].append(c.id)
        if c.customer_id:
            entry["customers"].add(c.customer_id)
    feature_requests = sorted(({**e, "customers": len(e["customers"])} for e in linked.values()), key=lambda e: -e["customers"])
    unlinked = [c.id for c in requests if not any(c.id in e["cases"] for e in linked.values())]

    # Churn and refund signals in what customers wrote.
    signal_cases: dict[str, set[str]] = {}
    for m in inbound:
        for name in detect(m.body):
            signal_cases.setdefault(name, set()).add(m.case_id)
    signals = {name: {"cases": len(found), "examples": sorted(found)[:3]} for name, found in sorted(signal_cases.items())}

    # Satisfaction, week by week (oldest first).
    trend = []
    for w in range(WEEKS_OF_TREND, 0, -1):
        start, end = at - timedelta(days=7 * w), at - timedelta(days=7 * (w - 1))
        scores = [a.score for a in answers if start <= a.answered_at < end and a.score is not None]
        trend.append({"week_start": start.date().isoformat(), "responses": len(scores),
                      "average": round(sum(scores) / len(scores), 2) if scores else None,
                      "low": sum(1 for x in scores if x <= athena.config.feedback.csat.low_score)})

    report = {"product": product.slug, "window_days": days, "at": at.isoformat(timespec="seconds"), "cases": len(cases),
              "top_issues": top_issues, "feature_requests": feature_requests, "unlinked_feature_requests": unlinked,
              "signals": signals, "satisfaction": trend,
              "docs_gaps": None}  # TODO(phase2): docs gaps come from Session C's docs records (R13)
    report["text"] = _text(product, report)
    return report


def _text(product: Product, r: dict[str, Any]) -> str:
    lines = [f"Voice of the customer for {product.name or product.slug}, last {r['window_days']} days ({r['cases']} new cases)"]
    if r["top_issues"]:
        lines.append("Top issues: " + "; ".join(f"{t['category']} {t['cases']} ({t['customers']} customers)" for t in r["top_issues"][:5]))
    if r["feature_requests"] or r["unlinked_feature_requests"]:
        parts = [f"{f['title'] or f['url']} ({f['customers']} customers, {f['state']})" for f in r["feature_requests"][:5]]
        if r["unlinked_feature_requests"]:
            parts.append(f"{len(r['unlinked_feature_requests'])} not linked to an issue yet")
        lines.append("Feature requests: " + "; ".join(parts))
    if r["signals"]:
        lines.append("Risk signals: " + ", ".join(f"{k} {v['cases']}" for k, v in r["signals"].items()))
    week = r["satisfaction"][-1]
    if week["responses"]:
        before = [w["average"] for w in r["satisfaction"][:-1] if w["average"] is not None]
        trend = f" (previous weeks {', '.join(f'{a:.1f}' for a in before)})" if before else ""
        lines.append(f"Satisfaction: {week['average']:.1f}/5 from {week['responses']} answers, {week['low']} low{trend}.")
    else:
        lines.append("Satisfaction: no survey answers this week.")
    return "\n".join(lines)
