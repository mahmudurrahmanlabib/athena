"""JSON for the chat app's Athena views (redesign round 3, slice "views"). The chat app's Inbox, Overview, Approvals,
Knowledge and Usage & status read these through its /api/athena bridge, signed in as the person.

Every number is counted from records, in the person's scope (PRD R18). `?project=` narrows to one of the person's
projects (an id from GET /api/me/projects); any other project is a 404, the same rule as the console's switcher, which
only offers the person's own.

    GET /api/inbox/stats?kind=&project=&cases=1   the console inbox (web/inbox.py): new tickets, live chats and queries
                                                  with 14-day series, medians to first response (with the target) and to
                                                  resolution, waiting for you, resolved, follow-ups due; and the open
                                                  cases with their kind, source, severity, status and wait, in words.
                                                  kind: tickets | live-chats | queries (or ticket | live_chat | query)
    GET /api/me/now?project=                      Overview: what needs the person now (approvals, cases needing
                                                  attention, incidents, follow-ups, engineering updates overdue), the
                                                  week's channels with their series, today's quests when goals exist,
                                                  and recent activity on cases they may see.
    GET /api/approvals?project=&kind=             drafts waiting, oldest first: words before codes, the project, how long
                                                  each has waited, its sources (cited knowledge and evidence) and whether
                                                  this person may approve it. A project also shows the drafts that belong to
                                                  no project (org-wide, or an unassigned case). Approve, edit and reject stay
                                                  POST /api/drafts/{id}/{approve|edit|reject}.
    GET /api/knowledge/list?status=&product=&q=   one product's knowledge (`product`, or `project`: the chat app's picked
                                                  product; without either, the person's first) with counts per status
                                                  (verified, proposed, needs review) and what the person may do. status: all
                                                  (default) | open | verified | proposed | needs_review. `unassigned=1`
                                                  (Admins): older entries with no product instead. A kb id as `q` finds
                                                  that entry in any of the person's products. Verify and reject stay
                                                  POST /api/knowledge/{id}/status; an Admin places an entry in a product
                                                  with POST /api/knowledge/{id}/product.
    GET /api/usage/month                          this month's model usage (per day, per model) and the background budget.

Installed from web/app.py with one line: app.include_router(views_router(athena, reviewer)).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import false, func, or_, select

from .. import model_health, no_reply, permissions, verification
from ..db import AgentRun, AuditEvent, Case, Customer, DevIssue, Draft, Incident, Knowledge, Product, now
from ..evidence import as_list
from ..identity import Principal, sees_all
from ..inbox_stats import BY_SLUG, KINDS, LABEL, _row, ago_words, classify, connector_types, inbox_stats, open_cases, sla_words, via_name
from ..investigations import evidence_text, evidence_view
from ..knowledge import listed_hint, listed_line
from ..overview import KIND_WORDS, LEVEL_WORDS, whos_on_what
from ..policy import Policy
from ..scope import scope_for
from ..timefmt import iso_z as _iso
from .knowledge import KINDS as KNOWLEDGE_KINDS
from .knowledge import LIVE, can_assign, is_admin, is_lead, knowledge_products, may_propose, may_read, source_label

if TYPE_CHECKING:
    from ..runtime import Athena

KB_ID = re.compile(r"\bkb_[0-9a-f]{12}\b")
URL = re.compile(r"^https?://\S+$", re.I)
STATUS_WORDS = {"verified": "Verified", "proposed": "Proposed", "needs_review": "Needs review"}
KNOWLEDGE_STATUSES = {"open": ("proposed", "needs_review"), "verified": ("verified",), "proposed": ("proposed",),
                      "needs_review": ("needs_review",), "all": LIVE}
# What Overview's "Recent activity" shows from the audit log: work on cases, in words. Anything else stays in the log.
RECENT = ("case.created", "case.reopened", "draft.created", "draft.approved", "draft.rejected", "dispatch.sent",
          "dispatch.failed", "case.resolved", "case.closed", "case.closed_without_reply", "case.work_requested", "autosend.sent", "flag.raised")
LONG_WAIT = timedelta(hours=4)  # a draft waiting longer is amber (the inbox's "over 4 h" bucket)
RECENT_LIMIT = 8
LIST_LIMIT = 5


# A draft's kind as a noun, for sentences ("Athena drafted a follow-up") and the Approvals filter.
NOUNS = {"reply": ("reply", "Replies"), "holding": ("holding reply", "Holding replies"),
         "followup": ("follow-up", "Follow-ups"), "ack": ("acknowledgment", "Acknowledgments"),
         "community_reply": ("community reply", "Community replies"), "dev_issue": ("engineering issue", "Engineering issues"),
         "dev_issue_comment": ("issue comment", "Issue comments"), "action": ("action", "Actions"),
         "notice": ("customer notice", "Customer notices"), "resolution": ("resolution", "Resolutions"),
         "info_request": ("request for details", "Requests for details"),
         "no_reply": ("proposal to close without a reply", "No reply needed")}


def _kind_word(kind: str | None) -> str:
    return KIND_WORDS.get(kind or "", (kind or "draft").replace("_", " ").capitalize())


def _noun(kind: str | None) -> tuple[str, str]:
    word = (kind or "draft").replace("_", " ")
    return NOUNS.get(kind or "", (word, word.capitalize() + "s"))


def views_router(athena: Athena, reviewer: Callable[..., Principal]) -> APIRouter:
    router = APIRouter(tags=["views"])
    org = athena.config.organization_id

    def person(r: Principal) -> Principal:
        return athena.identity.get(r.id) or r

    def projects(p: Principal) -> list[Product]:
        from ..access import projects_for

        return projects_for(athena.db, p, team_scope=athena.access is not None)

    def project_of(p: Principal, project: str) -> Product | None:
        if not project:
            return None
        found = next((x for x in projects(p) if project in (x.id, x.slug)), None)
        if found is None:
            raise HTTPException(404, "no such product")
        return found

    def project_json(product: Product | None) -> dict[str, Any] | None:
        return {"id": product.id, "name": product.name or product.slug} if product is not None else None

    def name_of(actor: str | None) -> str:
        if not actor or actor in ("athena", "supervisor", "system"):
            return "Athena"
        if actor.startswith("source:"):
            return "Athena (source sync)"
        found = athena.identity.get(actor)
        return (found.name or found.id) if found is not None else actor

    def case_rows(cases: list[Case], attention: set[str] | None = None) -> list[dict[str, Any]]:
        """Words-first rows (inbox_stats._row, the console inbox's) for these cases, with their times as ISO."""
        at = now()
        types = connector_types(athena)
        sla = timedelta(minutes=athena.config.policy.first_response_minutes)
        cids = {c.customer_id for c in cases if c.customer_id}
        pids = {c.product_id for c in cases if c.product_id}
        with athena.db.session() as s:
            customers = {c.id: c for c in s.scalars(select(Customer).where(Customer.id.in_(cids)))} if cids else {}
            products = {x.id: x for x in s.scalars(select(Product).where(Product.id.in_(pids)))} if pids else {}
        rows = [_row(c, customers.get(c.customer_id or ""), products.get(c.product_id or ""), types, at, sla) for c in cases]
        sla_words(athena, rows, cases, products, at)  # round 10: the SLA clock, when features.owner_sla is on
        return [row_json(r, attention) for r in rows]

    def row_json(row: dict[str, Any], attention: set[str] | None) -> dict[str, Any]:
        return {**row, "last_activity_at": _iso(row.get("last_activity_at")),
                "needs_attention": row["id"] in attention if attention is not None else False}

    # ----- the inbox -----------------------------------------------------------------------------------------------

    @router.get("/api/inbox/stats")
    async def api_inbox_stats(kind: str = "", project: str = "", cases: bool = True,
                              r: Principal = Depends(reviewer)) -> dict[str, Any]:
        """The console inbox's numbers and charts' series, and (unless cases=false) its open cases and chip counts."""
        p = person(r)
        product = project_of(p, project)
        pid = product.id if product else None
        chosen = None
        if kind and kind != "all":
            chosen = BY_SLUG.get(kind) or (kind if kind in KINDS else None)
            if chosen is None:
                raise HTTPException(422, "kind is tickets, live-chats or queries")
        out: dict[str, Any] = {**inbox_stats(athena, p, product_id=pid), "project": project_json(product), "kind": chosen,
                               "model_available": model_health.team_model(athena)["available"],
                               "model_callout": model_health.callout(athena), "can_see_cases": scope_for(p).cases,
                               "can_approve": Policy.is_reviewer(p), "role": p.role}
        if cases:
            rows, counts = open_cases(athena, p, product_id=pid, kind=chosen)
            attention = {c.id for c in athena.attention_queue()[0]}
            out["cases"] = [row_json(x, attention) for x in rows]
            out["counts"] = counts
        return out

    # ----- overview: what needs the person now ---------------------------------------------------------------------

    @router.get("/api/me/now")
    async def api_now(project: str = "", r: Principal = Depends(reviewer)) -> dict[str, Any]:
        """Right now (approvals, attention, incidents, follow-ups, engineering), this week's channels, today's quests
        when goals exist, and recent activity, in the person's scope and project."""
        p = person(r)
        product = project_of(p, project)
        pid = product.id if product else None
        scope = scope_for(p)
        st = inbox_stats(athena, p, product_id=pid)
        attention_cases, _ = athena.attention_queue()
        attention = [c for c in attention_cases if scope.allows_case(c) and (pid is None or c.product_id == pid)]

        def mine(stmt: Any) -> Any:
            stmt = scope.filter_cases(stmt.where(Case.org_id == org))
            return stmt.where(Case.product_id == pid) if pid else stmt

        at = now()
        with athena.db.session() as s:
            in_scope = mine(select(Case.id))
            incidents = list(s.scalars(select(Incident).where(Incident.org_id == org, Incident.status != "resolved")
                                       .order_by(Incident.last_seen.desc()).limit(50)))
            dev_overdue = s.scalar(select(func.count()).select_from(DevIssue).where(
                DevIssue.next_update_due <= at, DevIssue.state.not_in(("verified", "closed")), DevIssue.case_id.in_(in_scope))) or 0
        pending = len(waiting_drafts(p, pid)[0])
        quests, goals_on = None, False
        try:
            from .. import goals
            from ..db_goals import Goal

            ids = [x.id for x in projects(p)] if not pid else [pid]
            with athena.db.session() as s:
                goals_on = bool(ids) and bool(s.scalar(select(func.count()).select_from(Goal).where(
                    Goal.org_id == org, Goal.enabled.is_(True), Goal.product_id.in_(ids))))
            if goals_on:
                quests = goals.quests_for(athena, p.id)
        except Exception:  # noqa: BLE001 - quests are a nicety; the rest of the overview stands without them
            quests = None
        return {
            "project": project_json(product), "model_available": model_health.team_model(athena)["available"],
            "model_callout": model_health.callout(athena), "role": p.role,
            "can_approve": Policy.is_reviewer(p), "can_see_cases": scope.cases,
            "now": {"approvals": st["waiting"]["count"], "approvals_oldest": st["waiting"]["oldest_words"],
                    "pending": pending, "attention": len(attention), "incidents": len(incidents),
                    "followups": st["followups"]["count"], "followups_overdue": st["followups"]["overdue"],
                    "engineering_overdue": dev_overdue},
            "attention": case_rows(attention[:LIST_LIMIT], {c.id for c in attention}),
            "incidents": [incident_json(i) for i in incidents[:LIST_LIMIT]],
            "channels": st["kinds"], "days": st["days"], "chart_days": st["chart_days"],
            "first_response": {k: st["first_response"][k] for k in ("median", "words", "delta", "target", "target_words")},
            "resolved": {k: st["resolved"][k] for k in ("count", "delta")},
            "goals": goals_on, "quests": quests,
            "recent": recent(p, pid),
            "team": whos_on_what(athena, p, pid, now()) if scope.cases else None,  # round 10: who has which waiting customers
        }

    def incident_json(i: Incident) -> dict[str, Any]:
        words = "Recovering" if i.status == "recovering" else ("Outage" if i.severity in ("sev1", "sev2") else "Incident")
        tone = "warn" if i.status == "recovering" else ("bad" if i.severity in ("sev1", "sev2") else "warn")
        return {"id": i.id, "title": i.title, "status": i.status, "severity": i.severity, "words": words, "tone": tone,
                "severity_code": i.severity.upper().replace("SEV", "Sev "), "last_seen": _iso(i.last_seen),
                "last_seen_words": ago_words(i.last_seen, now())}

    def recent(p: Principal, pid: str | None) -> list[dict[str, Any]]:
        """The newest work on cases this person may see: who did what, in words."""
        scope = scope_for(p)
        if not scope.cases:
            return []
        types = connector_types(athena)
        with athena.db.session() as s:
            ids = scope.filter_cases(select(Case.id).where(Case.org_id == org))
            if pid:
                ids = ids.where(Case.product_id == pid)
            events = list(s.scalars(select(AuditEvent).where(AuditEvent.org_id == org, AuditEvent.action.in_(RECENT),
                                                             AuditEvent.case_id.in_(ids))
                                    .order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc()).limit(RECENT_LIMIT)))
            cases = {c.id: c for c in s.scalars(select(Case).where(Case.id.in_({e.case_id for e in events})))} if events else {}
            draft_ids = {str((e.detail or {}).get("draft_id")) for e in events if (e.detail or {}).get("draft_id")}
            kinds = dict(s.execute(select(Draft.id, Draft.kind).where(Draft.id.in_(draft_ids))).all()) if draft_ids else {}
        out = []
        for e in events:
            c = cases.get(e.case_id or "")
            detail = e.detail or {}
            what = _noun(kinds.get(str(detail.get("draft_id"))) or detail.get("kind"))[0]
            who = name_of(e.actor)
            if e.action == "case.created" and c is not None:
                title = f"New {LABEL[classify(c.kind, c.source, c.connector, types)].lower()} via {via_name(c, types)}"
            else:
                title = {"case.created": "New case", "case.reopened": "The customer reopened it",
                         "draft.created": f"{who} drafted {'an' if what[:1] in 'aeiou' else 'a'} {what}", "draft.approved": f"{who} approved the {what}",
                         "draft.rejected": f"{who} sent the {what} back", "dispatch.sent": f"Sent the {what}",
                         "dispatch.failed": f"Couldn't send the {what}", "case.resolved": f"{who} resolved it",
                         "case.closed": "Closed: no reply after the follow-ups",
                         "case.closed_without_reply": f"{who} closed it without a reply",
                         "case.work_requested": f"{who} asked Athena to work it",
                         "autosend.sent": "Athena sent a routine reply", "flag.raised": "A risk flag was raised",
                         }.get(e.action, e.action.replace(".", " ").replace("_", " ").capitalize())
            out.append({"id": e.id, "action": e.action, "title": title, "at": _iso(e.created_at),
                        "case_id": e.case_id, "case_title": (c.title if c else "") or "Untitled case",
                        "tone": "bad" if e.action == "dispatch.failed" else "warn" if e.action == "flag.raised" else ""})
        return out

    # ----- approvals -----------------------------------------------------------------------------------------------

    def waiting_drafts(p: Principal, pid: str | None) -> tuple[list[Draft], dict[str, Case]]:
        """Drafts waiting in the person's scope, oldest first, and their cases. With a project, its drafts and the ones
        that belong to no project yet (org-wide, or on a case with no project), so nothing waiting is out of sight."""
        drafts = athena.dispatcher.pending(limit=500, scope=scope_for(p))
        case_ids = {d.case_id for d in drafts if d.case_id}
        with athena.db.session() as s:
            cases = {c.id: c for c in s.scalars(select(Case).where(Case.id.in_(case_ids)))} if case_ids else {}
        if pid:
            drafts = [d for d in drafts if (cases[d.case_id].product_id if d.case_id in cases else None) in (None, pid)]
        return drafts, cases

    @router.get("/api/approvals")
    async def api_approvals(project: str = "", kind: str = "", r: Principal = Depends(reviewer)) -> dict[str, Any]:
        """Drafts waiting for a person, oldest first, with what it is in words, its project, how long it has waited, its
        sources, and whether this person may approve it. Counts per kind and per project for the filters."""
        p = person(r)
        product = project_of(p, project)
        drafts, cases = waiting_drafts(p, None)
        at = now()
        with athena.db.session() as s:
            cids = {c.customer_id for c in cases.values() if c.customer_id}
            customers = {c.id: c for c in s.scalars(select(Customer).where(Customer.id.in_(cids)))} if cids else {}
            cited = {m for d in drafts for m in KB_ID.findall(" ".join([d.body or "", d.internal_summary or "",
                                                                         *[evidence_text(e) for e in as_list(d.evidence)]]))}
            entries = {k.id: k for k in s.scalars(select(Knowledge).where(Knowledge.id.in_(cited)))} if cited else {}
        names = {x.id: x.name or x.slug for x in projects(p)}
        if sees_all(p) or scope_for(p).everything:
            names.update({x.id: x.name or x.slug for x in athena.products.all()})
        try:
            scheduled = {x["draft_id"] for x in athena.supervisor.autosend.pending_sends(p.id)} if athena.supervisor else set()
        except Exception:  # noqa: BLE001 - auto-send off or its table missing: nothing is scheduled
            scheduled = set()
        rows = []
        for d in drafts:
            case = cases.get(d.case_id or "")
            pid = case.product_id if case else None
            customer = customers.get(case.customer_id or "") if case else None
            rows.append(draft_json(p, d, case, customer, pid, names.get(pid or ""), entries, at, d.id in scheduled))
        seen = athena.recheck.seen([x["id"] for x in rows])  # when Check again last kept each (recheck.py)
        for x in rows:
            x["checked"] = seen.get(x["id"])
        in_project = [x for x in rows if product is None or (x["project"] or {}).get("id") in (None, product.id)]
        kinds: dict[str, dict[str, Any]] = {}
        for x in in_project:
            kinds.setdefault(x["kind"], {"key": x["kind"], "label": _noun(x["kind"])[1], "count": 0})["count"] += 1
        by_project: dict[str, dict[str, Any]] = {}
        for x in rows:
            key = (x["project"] or {}).get("id") or ""
            by_project.setdefault(key, {"id": key or None, "name": (x["project"] or {}).get("name") or "No product", "count": 0})["count"] += 1
        shown = [x for x in in_project if not kind or x["kind"] == kind]
        return {"drafts": shown, "total": len(rows), "kinds": sorted(kinds.values(), key=lambda k: -k["count"]),
                "projects": sorted(by_project.values(), key=lambda k: (k["id"] is None, k["name"])),
                "project": project_json(product), "kind": kind or None, "can_act": Policy.is_reviewer(p),
                "max_level": p.max_level}

    def draft_json(p: Principal, d: Draft, case: Case | None, customer: Customer | None, pid: str | None,
                   project_name: str | None, entries: dict[str, Knowledge], at: datetime, scheduled: bool) -> dict[str, Any]:
        word = _kind_word(d.kind)
        who = (customer.name or customer.email) if customer else None
        first = (who or "").split()[0] if who else ""
        if d.kind in ("reply", "followup", "info_request", "resolution") and first:
            title = f"{word} to {first}"
        elif d.kind == "action" and (d.action or {}).get("tool"):
            title = f"Run {(d.action or {}).get('tool')}"
        elif d.kind == no_reply.KIND:  # says what Athena thinks it is, and that nothing goes to the customer
            title = no_reply.title((d.meta or {}).get("no_reply", {}).get("category"))
        elif d.subject:
            title = f"{word}: {d.subject}"
        else:
            title = word
        level = int(d.required_level or 0)
        waited = at - d.created_at if d.created_at else timedelta(0)
        text = " ".join([d.body or "", d.internal_summary or "", *[evidence_text(e) for e in as_list(d.evidence)]])
        knowledge = []
        for kid in dict.fromkeys(KB_ID.findall(text)):
            k = entries.get(kid)
            knowledge.append({"id": kid, "title": k.title if k else None, "status": k.status if k else "missing",
                              "status_words": STATUS_WORDS.get(k.status, k.status.replace("_", " ").capitalize()) if k else "Not found",
                              "internal": bool(k and k.visibility == "internal")})
        # Plain lines keep their {text, url}; an external agent's items add where each came from and whether it was checked.
        evidence = [{k: v for k, v in evidence_view(e).items() if k in ("text", "url") or v is not None} for e in as_list(d.evidence)]
        for e in evidence:  # a screenshot opens in the console, which the chat app may reach at another address
            if (e["url"] or "").startswith("/"):
                e["url"] = athena.config.web.public_url.rstrip("/") + e["url"]
        checked = verification.view_for(athena.config, athena.db, d)  # features.draft_verification, held against the rules now
        return {
            "id": d.id, "revision": d.revision, "content_hash": d.content_hash, "kind": d.kind, "kind_words": word,
            "title": title, "status": d.status, "level": level, "level_words": LEVEL_WORDS.get(level, f"Level {level}"),
            "can_approve": athena.policy.can_approve(p, level, pid), "case_id": d.case_id,
            "case_title": case.title if case else "", "case_link": athena.connectors.case_link(case) if case else None,
            "customer": who, "project": {"id": pid, "name": project_name} if pid else None,
            "subject": d.subject, "body": d.body, "connector": d.connector, "destination": d.destination,
            "created_at": _iso(d.created_at), "waiting_words": ago_words(d.created_at, at) if d.created_at else "",
            "waiting_tone": "warn" if waited > LONG_WAIT else "", "internal_summary": d.internal_summary, "confidence": d.confidence,
            "evidence": d.evidence, "action": d.action, "created_by": name_of(d.created_by),
            "sources": {"knowledge": knowledge, "evidence": evidence}, "investigation": (d.meta or {}).get("investigation"),
            "warnings": [w for w, on in (("It cites internal knowledge. Don't let it reach the customer in other words.",
                                          any(k["internal"] for k in knowledge)),
                                         ("It cites knowledge nobody has verified yet.",
                                          any(k["status"] in ("proposed", "needs_review") for k in knowledge)),
                                         ((checked or {}).get("warning") or "", bool((checked or {}).get("warning"))),
                                         ((checked or {}).get("rules_warning") or "", bool((checked or {}).get("rules_warning")))) if on],
            "verification": checked,
            "internal_list": listed_line(d.meta) or None,  # it repeats a list from an internal note (knowledge.reply_check)
            "internal_list_hint": listed_hint(d.meta) or None,  # what to check: a list's labels, or a quote's note
            "scheduled": scheduled,
        }

    # ----- knowledge -----------------------------------------------------------------------------------------------

    @router.get("/api/knowledge/list")
    async def api_knowledge_list(status: str = "all", product: str = "", project: str = "", q: str = "", unassigned: bool = False,
                                 r: Principal = Depends(reviewer)) -> dict[str, Any]:
        """One product's knowledge (each product has its own), newest first or by relevance to `q`, with counts per
        status and what this person may do. `unassigned` (Admins): the older entries with no product, to place."""
        if status not in KNOWLEDGE_STATUSES:
            raise HTTPException(422, f"status is one of {', '.join(KNOWLEDGE_STATUSES)}")
        p = person(r)
        scope = scope_for(p)
        admin = is_admin(p)
        if unassigned and not admin:
            raise HTTPException(403, "only Admins, Leads and Viewers see knowledge with no product")
        readable = {x.id: x for x in knowledge_products(athena, p)}
        mine = [x for x in projects(p) if x.id in readable] or list(readable.values())
        wanted = product or project
        chosen = None if unassigned else (next((x for x in readable.values() if wanted in (x.id, x.slug)), None) if wanted
                                           else (mine[0] if mine else None))
        if wanted and chosen is None and not unassigned:
            raise HTTPException(404, "no such product")

        def scoped(stmt: Any) -> Any:
            if unassigned:
                return stmt.where(Knowledge.org_id == org, Knowledge.product_id.is_(None))
            stmt = scope.filter_knowledge(stmt.where(Knowledge.org_id == org))
            return stmt.where(Knowledge.product_id == chosen.id) if chosen is not None else stmt.where(false())

        with athena.db.session() as s:
            counts = dict.fromkeys(LIVE, 0)
            counts.update(dict(s.execute(scoped(select(Knowledge.status, func.count())).where(Knowledge.status.in_(LIVE))
                                         .group_by(Knowledge.status)).all()))
            n_unassigned = s.scalar(select(func.count(Knowledge.id)).where(
                Knowledge.org_id == org, Knowledge.product_id.is_(None), Knowledge.status.in_(LIVE))) if admin else 0
            stmt = scoped(select(Knowledge)).where(Knowledge.status.in_(KNOWLEDGE_STATUSES[status]))
            matched: dict[str, Any] = {}
            if KB_ID.fullmatch(q.strip()):  # a cited entry's id (Approvals' sources link here), whatever its product or status
                entries = [k for k in s.scalars(select(Knowledge).where(Knowledge.org_id == org, Knowledge.id == q.strip()))
                           if may_read(p, k)]
            elif q.strip() and unassigned:  # search leaves these out: match their words
                terms = re.findall(r"\w{2,}", q)[:6]
                stmt = stmt.where(or_(*[Knowledge.title.ilike(f"%{t}%") | Knowledge.body.ilike(f"%{t}%") for t in terms])) if terms else stmt
                entries = list(s.scalars(stmt.order_by(Knowledge.updated_at.desc()).limit(100)))
            elif q.strip() and chosen is not None:
                if athena.hybrid.enabled:
                    hits = await athena.hybrid.search(q, product_id=chosen.id, include_proposed=True, limit=50)
                else:
                    hits = athena.knowledge.search(q, product_id=chosen.id, include_proposed=True, limit=50)
                ids = [h["id"] for h in hits]
                matched = {h["id"]: h.get("matched_by") for h in hits}
                found = {k.id: k for k in s.scalars(stmt.where(Knowledge.id.in_(ids)))} if ids else {}
                entries = [found[i] for i in ids if i in found]
            else:
                entries = list(s.scalars(stmt.order_by(Knowledge.updated_at.desc()).limit(100)))
        everything = {x.id: x for x in athena.products.all()}

        rows = []
        for k in entries:
            prod = everything.get(k.product_id or "")
            where = {"id": prod.id, "name": prod.name or prod.slug} if prod else None
            rows.append({"id": k.id, "title": k.title or "Untitled", "body": k.body, "kind": k.kind,
                         "kind_words": KNOWLEDGE_KINDS.get(k.kind, k.kind.replace("_", " ").capitalize()),
                         "status": k.status, "status_words": STATUS_WORDS.get(k.status, k.status.capitalize()),
                         "internal": k.visibility == "internal", "source": k.source or "",
                         "source_words": source_label(k.source or "", k.created_by or "", name_of),
                         "source_url": k.source if URL.match(k.source or "") else None,
                         "product": where, "project": where, "was": (k.product or "").strip() if not k.product_id else "",
                         "version": k.version, "by": name_of(k.created_by), "created_at": _iso(k.created_at),
                         "updated_at": _iso(k.updated_at), "case_ids": k.case_ids or [], "matched_by": matched.get(k.id)})
        lead = is_lead(p)
        products = [{"id": x.id, "name": x.name or x.slug} for x in mine]
        return {"entries": rows, "status": status, "q": q.strip(), "product": project_json(chosen), "project": project_json(chosen),
                "unassigned": unassigned, "unassigned_count": n_unassigned or 0, "can_assign": can_assign(p),
                "counts": {"verified": counts["verified"], "proposed": counts["proposed"], "needs_review": counts["needs_review"],
                           "open": counts["proposed"] + counts["needs_review"], "all": sum(counts.values())},
                "can_verify": lead, "can_add": may_propose(p) and bool(mine), "adds_as": "verified" if lead else "proposed",
                "products": products, "projects": products,
                "all_products": [{"id": x.id, "name": x.name or x.slug} for x in everything.values()] if admin else []}

    # ----- usage ---------------------------------------------------------------------------------------------------

    @router.get("/api/usage/month")
    async def api_usage_month(r: Principal = Depends(reviewer)) -> dict[str, Any]:
        """This calendar month (UTC): model runs and tokens per day and per model, and the background budget."""
        at = now()
        start = at.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        with athena.db.session() as s:
            runs = s.execute(select(AgentRun.started_at, AgentRun.model, AgentRun.input_tokens, AgentRun.output_tokens,
                                    AgentRun.error).where(AgentRun.started_at >= start)).all()
        days = [{"day": d, "date": (start + timedelta(days=d - 1)).date().isoformat(), "tokens": 0, "runs": 0, "errors": 0}
                for d in range(1, at.day + 1)]
        models: dict[str, dict[str, Any]] = {}
        tin = tout = errors = 0
        team_in = team_out = 0  # what the team pays for: not people's own plans (personal:…)
        for started, model, i, o, error in runs:
            i, o = int(i or 0), int(o or 0)
            tin, tout, errors = tin + i, tout + o, errors + (1 if error else 0)
            if not str(model or "").startswith("personal:"):
                team_in, team_out = team_in + i, team_out + o
            if started is not None and 1 <= started.day <= len(days):
                day = days[started.day - 1]
                day["tokens"] += i + o
                day["runs"] += 1
                day["errors"] += 1 if error else 0
            m = models.setdefault(model or "", {"model": model or None, "label": model_label(model), "runs": 0, "tokens": 0})
            m["runs"] += 1
            m["tokens"] += i + o
        usage = {"month": start.strftime("%Y-%m"), "runs": len(runs), "errors": errors, "input_tokens": tin,
                 "output_tokens": tout, "tokens": tin + tout, "usd": None}
        background: dict[str, Any] = {"on": False}
        if athena.background is not None:
            from ..background import MODE_CHOICES

            b = athena.background.settings()
            if b.usd_per_million_input is not None and b.usd_per_million_output is not None:
                usage["usd"] = round(team_in / 1e6 * b.usd_per_million_input + team_out / 1e6 * b.usd_per_million_output, 2)
            used = athena.background.budget_used(b, {**usage, "tokens": team_in + team_out})
            labels = {m[0]: (m[1], m[2]) for m in MODE_CHOICES}
            background = {"on": True, "mode": b.mode, "mode_label": labels.get(b.mode, (b.mode, ""))[0],
                          "mode_words": labels.get(b.mode, ("", ""))[1], "token_budget": b.monthly_token_budget,
                          "usd_budget": b.monthly_usd_budget, "used": round(used, 4) if used is not None else None,
                          "pause_when_over": b.pause_when_over, "can_change": p_is_admin(r)}
        return {"month": usage["month"], "month_label": f"{start:%B %Y}", "usage": usage, "days": days,
                "peak": max((d["tokens"] for d in days), default=0),
                "by_model": sorted(models.values(), key=lambda m: -m["tokens"]), "background": background}

    def model_label(model: str | None) -> str:
        if not model:
            return "Not recorded"
        if model.startswith("personal:"):  # people's own Claude Code or Codex (ai_connections.py): their plans pay
            from ..ai_connections import PERSONAL_LABELS

            return f"{PERSONAL_LABELS.get(model[len('personal:'):], model)} (people's own plans)"
        choice = athena.brain.choices.get(model)
        return (choice.label or model) if choice is not None else model

    def p_is_admin(r: Principal) -> bool:
        """Who changes Settings (Background's budget among them): "Changes Settings and Configuration"."""
        return permissions.allows(person(r), "settings")

    return router
