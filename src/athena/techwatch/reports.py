"""The daily tech digest and the product health summary. Every number is counted from records."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select

from ..db import Case, Incident, Product, now
from ..db_techwatch import VulnItem
from ..events import OPEN_STATUSES
from ..helpdesk import brought_in_at, brought_in_quiet
from ..owner_sla import send_private
from ..ownership import owner_now

if TYPE_CHECKING:
    from ..runtime import Athena


def _name(product: Product) -> str:
    return product.name or product.slug


def tech_digest(athena: Athena, product: Product, *, hours: int = 24) -> dict[str, Any]:
    """What changed for this product, what affects it, and what Athena did. `quiet` when there's nothing new."""
    since = now() - timedelta(hours=hours)
    with athena.db.session() as s:
        new = list(s.scalars(select(VulnItem).where(VulnItem.product_id == product.id, VulnItem.first_seen_at >= since)))
        resolved = list(s.scalars(select(VulnItem).where(VulnItem.product_id == product.id, VulnItem.status == "resolved",
                                                         VulnItem.updated_at >= since)))
        still_open = s.scalar(select(func.count()).select_from(VulnItem).where(
            VulnItem.product_id == product.id, VulnItem.status.in_(("applies", "needs_review")))) or 0
        changes = list(s.scalars(select(Case).where(Case.org_id == athena.config.organization_id, Case.product_id == product.id,
                                                    Case.kind.in_(("web_change", "release")), Case.created_at >= since)))
    applies = sorted((r for r in new if r.status == "applies"), key=_rank)
    review = [r for r in new if r.status == "needs_review"]
    not_applicable = [r for r in new if r.status == "not_applicable"]
    stack = athena.techwatch.stack(product)
    found = (product.settings or {}).get("stack_found") or {}

    lines = [f"Tech digest for {_name(product)} — {now():%Y-%m-%d}"]
    lines.append(f"Stack: {len(stack)} packages ({sum(1 for i in stack if not i.version)} without a version, so not checked).")
    if found.get("errors"):
        lines.append("Couldn't read manifests: " + "; ".join(found["errors"])[:500])
    if applies:
        lines.append(f"Affects us ({len(applies)}):")
        lines += [f"  • [{r.severity}] {r.advisory_id} in {r.package} {r.version or ''}"
                  f"{f' (fixed in {r.fixed_version})' if r.fixed_version else ''}, case {r.case_id}" for r in applies]
    if review:
        lines.append(f"Needs a look ({len(review)}):")
        lines += [f"  • {r.title[:120]} ({r.package}), case {r.case_id}" for r in review]
    if not_applicable:
        lines.append(f"Checked, not applicable: {len(not_applicable)} (" +
                     "; ".join(f"{r.advisory_id}: {r.reason}" for r in not_applicable[:3])[:400] + ("…)" if len(not_applicable) > 3 else ")"))
    if resolved:
        lines.append(f"No longer applies ({len(resolved)}): " + "; ".join(f"{r.advisory_id} ({r.reason})" for r in resolved)[:500])
    if changes:
        lines.append("Changes seen: " + "; ".join(f"{c.title} ({c.id})" for c in changes)[:600])
    lines.append(f"Open vulnerability items: {still_open}.")
    quiet = not (applies or review or resolved or changes)
    return {"product": product.slug, "at": now().isoformat(timespec="seconds"), "quiet": quiet, "text": "\n".join(lines),
            "applies": [vuln_row(r) for r in applies], "needs_review": [vuln_row(r) for r in review],
            "not_applicable": len(not_applicable), "resolved": [vuln_row(r) for r in resolved],
            "changes": [{"case_id": c.id, "title": c.title, "kind": c.kind} for c in changes], "open_items": still_open}


def product_health(athena: Athena, product: Product, *, days: int = 7) -> dict[str, Any]:
    """The product owner's view: incidents, urgent cases, SLA, open vulnerabilities, backlog."""
    org = athena.config.organization_id
    since = now() - timedelta(days=days)
    sla = timedelta(minutes=athena.config.policy.first_response_minutes)
    with athena.db.session() as s:
        open_cases = list(s.scalars(select(Case).where(Case.org_id == org, Case.product_id == product.id,
                                                       Case.status.in_(OPEN_STATUSES))))
        created = list(s.scalars(select(Case).where(Case.org_id == org, Case.product_id == product.id, Case.kind == "customer",
                                                    Case.created_at >= since)))
        incident_ids = {c.incident_id for c in open_cases if c.incident_id}
        incidents = list(s.scalars(select(Incident).where(Incident.id.in_(incident_ids), Incident.status != "resolved"))) if incident_ids else []
        vulns = list(s.scalars(select(VulnItem).where(VulnItem.product_id == product.id, VulnItem.status.in_(("applies", "needs_review")))))
    # Issue #180: a ticket brought in from the helpdesk is no new case, and its wait didn't start at the bring-in
    created = [c for c in created if brought_in_at(c) is None]
    due = [c for c in created if c.first_response_at or c.created_at <= now() - sla]
    hit = [c for c in due if c.first_response_at and c.first_response_at - c.created_at <= sla]
    backlog: dict[str, int] = {}
    for c in open_cases:
        backlog[c.status] = backlog.get(c.status, 0) + 1
    by_severity: dict[str, int] = {}
    for v in vulns:
        if v.status == "applies":
            by_severity[v.severity] = by_severity.get(v.severity, 0) + 1
    return {
        "product": product.slug,
        "window_days": days,
        "open_incidents": [{"id": i.id, "title": i.title, "status": i.status} for i in incidents],
        "urgent_open_cases": [{"id": c.id, "title": c.title, "severity": c.severity, "status": c.status}
                              for c in open_cases if c.severity in ("sev1", "sev2") and not brought_in_quiet(c)],  # issue #180
        "first_response_sla": {"due": len(due), "met": len(hit), "rate": round(len(hit) / len(due), 3) if due else None},
        "open_vulnerabilities": {"applies": sum(by_severity.values()), "by_severity": by_severity,
                                 "needs_review": sum(1 for v in vulns if v.status == "needs_review")},
        "backlog": backlog,
        # TODO(phase2): release follow-ups (R13) and docs gaps come from Session C's release and docs records.
        "release_followups_pending": None,
        "docs_gaps": None,
    }


def weekly_report(athena: Athena, product: Product) -> str:
    h = product_health(athena, product, days=7)
    sla = h["first_response_sla"]
    v = h["open_vulnerabilities"]
    lines = [f"Weekly report for {_name(product)} — week to {now():%Y-%m-%d}"]
    lines.append(f"First-response SLA: {sla['met']}/{sla['due']} met" + (f" ({sla['rate']:.0%})." if sla["rate"] is not None else "."))
    lines.append(f"Open cases: {sum(h['backlog'].values())}" + (" (" + ", ".join(f"{k} {n}" for k, n in sorted(h["backlog"].items())) + ")"
                                                                  if h["backlog"] else "") + ".")
    if h["urgent_open_cases"]:
        lines.append("Urgent: " + "; ".join(f"{c['id']} [{c['severity']}] {c['title']}" for c in h["urgent_open_cases"])[:600])
    if h["open_incidents"]:
        lines.append("Incidents: " + "; ".join(f"{i['id']} {i['title']} ({i['status']})" for i in h["open_incidents"])[:400])
    lines.append(f"Open vulnerabilities: {v['applies']}" + (" (" + ", ".join(f"{k} {n}" for k, n in sorted(v["by_severity"].items())) + ")"
                                                             if v["by_severity"] else "") + f", {v['needs_review']} to review.")
    return "\n".join(lines)


async def post_weekly_report(athena: Athena, product: Product) -> str:
    text = weekly_report(athena, product)
    athena.db.kv_set("techwatch_weekly", product.id, {"at": now().isoformat(timespec="seconds"), "text": text})
    person, _ = owner_now(athena, product.id)
    if person is not None and await send_private(athena, person.id, text):
        return text  # the product's lead reads it in their own DM
    await athena.dispatcher.notify_team(text, kind="product_report")
    return text


def _rank(r: VulnItem) -> tuple[int, str]:
    return {"critical": 0, "high": 1, "medium": 2, "low": 3}.get(r.severity, 4), r.advisory_id


def vuln_row(r: VulnItem) -> dict[str, Any]:
    return {"id": r.id, "advisory_id": r.advisory_id, "package": r.package, "version": r.version, "severity": r.severity,
            "status": r.status, "reason": r.reason, "fixed_version": r.fixed_version, "case_id": r.case_id, "url": r.url,
            "title": r.title}
