"""Data and retention (audit finding: personal data had no retention rule). Settings → Data & retention.

- Keep periods per source, stored in kv `retention/periods` (days, or None to keep). Nothing is deleted until an Admin
  sets a period. The supervisor applies them once a day (`tick`), and an Admin can apply them at once.
  - closed_cases: cases closed (or resolved and never closed) longer ago than the period, with everything attached to
    them: messages, drafts, approvals, sends, follow-ups, engineering links, flags, survey answers, Athena's runs and
    the raw events. A customer with no case left is deleted too.
  - events: raw inbound events (webhook and /api/events payloads). A case keeps its own copy of each message.
    Deduplication only remembers what is still stored, so a sender that resends something older than this is seen
    again.
  - agent_runs: Athena's work log (each run's task text, tokens and errors).
- Delete one customer: every case of theirs and everything attached, their customer-specific knowledge, survey answers
  and flags, events that name their email, then the customer record. The audit log keeps who did it, when and how
  much, never who the customer was (a short hash of the email). Audit entries about the deleted cases keep their
  actor, action and time, and lose their details.
- The audit log itself is kept: it is how anyone can tell who approved what.

Deletion goes by the explicit lists below. A table added later with a `case_id`, `customer_id` or `draft_id` column
is left alone until it is put on one of them (a test fails until it is).
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import String, cast, delete, func, or_, select, update

from .accounts import AccountError
from .db import AgentRun, AuditEvent, Base, Case, Customer, Draft, Event, Knowledge, Message, now

if TYPE_CHECKING:
    from .runtime import Athena

KV_NS = "retention"
CHOICES: tuple[int | None, ...] = (None, 30, 90, 180, 365, 730)
SOURCES: dict[str, dict[str, str]] = {
    "closed_cases": {"label": "Closed conversations",
                     "what": "Cases closed longer ago than this, with their messages, drafts, replies sent, follow-ups and survey answers."},
    "events": {"label": "Raw events and webhooks",
               "what": "What helpdesks, monitors and automations sent in. The case keeps its own copy of each message."},
    "agent_runs": {"label": "Athena's work log",
                   "what": "Each run's task, token counts and errors. Usage reports only reach back this far."},
}
# Rows about the customer or their conversation: deleted with the case (or the customer).
DELETE = ("messages", "events", "drafts", "approvals", "outbound", "scheduled_jobs", "dev_issues", "agent_runs", "auto_sends",
          "csat_responses", "review_invites", "case_flags", "webhook_deliveries", "post_queue", "knowledge")
# Rows that point at a case but aren't about the customer: they lose the link instead of being deleted. Draft edits are
# scrubbed of personal data when stored and are the team's learning signal.
UNLINK_ONLY = ("releases", "vuln_items", "product_proposals", "draft_edits")
KEEP = ("audit_events", "cases", "customers")  # handled on their own
BATCH = 500


def choice_label(days: int | None) -> str:
    if days is None:
        return "Keep"
    if days % 365 == 0:
        years = days // 365
        return f"{years} year{'s' if years != 1 else ''}"
    return f"{days} days"


def email_ref(email: str | None) -> str:
    """A short, one-way reference for the audit log: enough to match a later request, never the address itself."""
    return hashlib.sha256((email or "").strip().lower().encode()).hexdigest()[:12]


class Retention:
    def __init__(self, athena: Athena):
        self.athena = athena
        self.db = athena.db
        self.org_id = athena.config.organization_id

    # ----- keep periods -----------------------------------------------------------------------------------------

    def periods(self) -> dict[str, int | None]:
        stored = self.db.kv_get(KV_NS, "periods", {}) or {}
        return {k: (int(stored[k]) if stored.get(k) else None) for k in SOURCES}

    def set_periods(self, changes: dict[str, Any], *, by: str) -> dict[str, int | None]:
        current = self.periods()
        for key, value in changes.items():
            if key not in SOURCES:
                raise AccountError(f"unknown source {key}")
            days = None if value in (None, "", "keep", 0, "0") else _int(value)
            if days not in CHOICES:
                raise AccountError(f"{SOURCES[key]['label']}: keep, or one of {', '.join(str(c) for c in CHOICES if c)} days")
            current[key] = days
        self.db.kv_set(KV_NS, "periods", current)
        self.db.audit(self.org_id, by, "retention.periods_set", **{k: v for k, v in current.items()})
        return current

    def last_run(self) -> dict[str, Any] | None:
        return self.db.kv_get(KV_NS, "last_run")

    # ----- what a period removes ----------------------------------------------------------------------------------

    def _old_cases(self, s: Any, days: int, at: datetime, limit: int | None = None) -> list[str]:
        stmt = select(Case.id).where(Case.org_id == self.org_id, self._expired(at - timedelta(days=days)))
        return list(s.scalars(stmt.limit(limit) if limit else stmt))

    @staticmethod
    def _expired(cutoff: datetime) -> Any:
        # The status decides, never a leftover date: a case resolved (or moved on) after an old close keeps that
        # closed_at, and must not count as expired while it is live.
        return or_((Case.status == "closed") & (Case.closed_at <= cutoff),
                   (Case.status == "closed") & Case.closed_at.is_(None) & (Case.resolved_at <= cutoff),
                   (Case.status == "resolved") & (Case.resolved_at <= cutoff))

    def preview(self, at: datetime | None = None) -> dict[str, int | None]:
        """How many records each period would remove right now (None: kept)."""
        at = at or now()
        periods = self.periods()
        out: dict[str, int | None] = {}
        with self.db.session() as s:
            days = periods["closed_cases"]
            out["closed_cases"] = len(self._old_cases(s, days, at)) if days else None
            days = periods["events"]
            out["events"] = (s.scalar(select(func.count()).select_from(Event).where(
                Event.created_at <= at - timedelta(days=days))) or 0) if days else None
            days = periods["agent_runs"]
            out["agent_runs"] = (s.scalar(select(func.count()).select_from(AgentRun).where(
                AgentRun.started_at <= at - timedelta(days=days))) or 0) if days else None
        return out

    def apply(self, *, by: str, at: datetime | None = None) -> dict[str, int]:
        """Remove what the keep periods say has expired. Nothing happens for a source that is kept."""
        at = at or now()
        periods = self.periods()
        removed = {"cases": 0, "events": 0, "agent_runs": 0, "customers": 0}
        if periods["closed_cases"]:
            while True:
                with self.db.session() as s:
                    ids = self._old_cases(s, periods["closed_cases"], at, limit=BATCH)
                if not ids:
                    break
                got = self.delete_cases(ids, expired_before=at - timedelta(days=periods["closed_cases"]))
                removed["cases"] += got["cases"]
                removed["customers"] += got["customers"]
                if len(ids) < BATCH:
                    break
        with self.db.session() as s:
            if periods["events"]:
                removed["events"] = s.execute(delete(Event).where(
                    Event.created_at <= at - timedelta(days=periods["events"]))).rowcount or 0
            if periods["agent_runs"]:
                removed["agent_runs"] = s.execute(delete(AgentRun).where(
                    AgentRun.started_at <= at - timedelta(days=periods["agent_runs"]))).rowcount or 0
        self.db.kv_set(KV_NS, "last_run", {"at": at.isoformat() + "Z", "by": by, **removed})
        if any(removed.values()):
            self.db.audit(self.org_id, by, "retention.applied", **removed)
        return removed

    def tick(self, at: datetime | None = None) -> dict[str, int] | None:
        """Once a day, from the supervisor's tick (plain code). None when nothing is set or it already ran today."""
        at = at or now()
        return self.apply(by="retention", at=at) if self.due(at) else None

    def due(self, at: datetime | None = None) -> bool:
        """A keep period is set and today's run hasn't happened yet."""
        at = at or now()
        if not any(self.periods().values()):
            return False
        return (self.last_run() or {}).get("at", "")[:10] != at.date().isoformat()

    # ----- deleting -----------------------------------------------------------------------------------------------

    def delete_cases(self, case_ids: Iterable[str], *, expired_before: datetime | None = None) -> dict[str, int]:
        """Delete these cases and everything attached to them. Customers left with no case are deleted too.

        With `expired_before`, only the ones still closed or resolved before then are deleted: the customer may have
        written again, and reopened one, since the day's run picked it."""
        ids = sorted(set(case_ids))
        if not ids:
            return {"cases": 0, "customers": 0, "messages": 0}
        tables = {t.name: t for t in Base.metadata.sorted_tables}
        with self.db.session() as s:
            if expired_before is not None:
                ids = sorted(s.scalars(select(Case.id).where(Case.id.in_(ids), self._expired(expired_before)).with_for_update()))
                if not ids:
                    return {"cases": 0, "customers": 0, "messages": 0}
            customer_ids = {c for c in s.scalars(select(Case.customer_id).where(Case.id.in_(ids))) if c}
            draft_ids = list(s.scalars(select(Draft.id).where(Draft.case_id.in_(ids))))
            messages = s.scalar(select(func.count()).select_from(tables["messages"]).where(tables["messages"].c.case_id.in_(ids))) or 0
            for table in reversed(Base.metadata.sorted_tables):  # children before parents
                if table.name not in DELETE and table.name not in UNLINK_ONLY:
                    continue
                cols = table.c
                unlink = table.name in UNLINK_ONLY
                if "draft_id" in cols and draft_ids:
                    if unlink:
                        if cols.draft_id.nullable:
                            s.execute(update(table).where(cols.draft_id.in_(draft_ids)).values(draft_id=None))
                    elif table.name != "drafts":
                        s.execute(delete(table).where(cols.draft_id.in_(draft_ids)))
                if "case_id" in cols:
                    if unlink:
                        s.execute(update(table).where(cols.case_id.in_(ids)).values(case_id=None))
                    else:
                        s.execute(delete(table).where(cols.case_id.in_(ids)))
            s.execute(update(AuditEvent).where(AuditEvent.case_id.in_(ids)).values(detail={"removed": "retention"}))
            # Only the id and links of entries that cite a case at all; the bodies stay in the database.
            gone = set(ids)
            linked = s.execute(select(Knowledge.id, Knowledge.case_ids).where(
                Knowledge.org_id == self.org_id, Knowledge.case_ids.is_not(None), cast(Knowledge.case_ids, String) != "[]")).all()
            for kid, cited in linked:
                if cited and gone & set(cited):
                    s.execute(update(Knowledge).where(Knowledge.id == kid).values(case_ids=[c for c in cited if c not in gone]))
            s.execute(delete(Case).where(Case.id.in_(ids)))
            orphans = [c for c in customer_ids
                       if not s.scalar(select(func.count()).select_from(Case).where(Case.customer_id == c))]
            if orphans:
                self._delete_customer_rows(s, orphans, tables)
        return {"cases": len(ids), "customers": len(orphans), "messages": messages}

    def _delete_customer_rows(self, s: Any, customer_ids: list[str], tables: dict[str, Any]) -> None:
        for table in reversed(Base.metadata.sorted_tables):
            if table.name in DELETE and "customer_id" in table.c:
                s.execute(delete(table).where(table.c.customer_id.in_(customer_ids)))
        s.execute(delete(Customer).where(Customer.id.in_(customer_ids)))

    # ----- one customer -------------------------------------------------------------------------------------------

    def find_customers(self, query: str) -> list[dict[str, Any]]:
        """Customers whose email is exactly `query` (any case), or whose id it is. No fuzzy search over people."""
        q = (query or "").strip()
        if not q:
            return []
        with self.db.session() as s:
            rows = list(s.scalars(select(Customer).where(Customer.org_id == self.org_id, or_(
                func.lower(Customer.email) == q.lower(), Customer.id == q)).limit(20)))
            return [self.summary(c.id, s=s) for c in rows]

    def summary(self, customer_id: str, *, s: Any = None) -> dict[str, Any]:
        if s is None:
            with self.db.session() as s2:
                return self.summary(customer_id, s=s2)
        c = s.get(Customer, customer_id)
        if c is None or c.org_id != self.org_id:
            raise AccountError("no such customer")
        case_ids = list(s.scalars(select(Case.id).where(Case.customer_id == c.id)))
        tables = {t.name: t for t in Base.metadata.sorted_tables}
        msgs = s.scalar(select(func.count()).select_from(tables["messages"]).where(tables["messages"].c.case_id.in_(case_ids))) if case_ids else 0
        knowledge = s.scalar(select(func.count()).select_from(Knowledge).where(Knowledge.customer_id == c.id)) or 0
        return {"id": c.id, "name": c.name, "email": c.email, "cases": len(case_ids), "messages": msgs or 0,
                "knowledge": knowledge, "created_at": c.created_at.isoformat() + "Z" if c.created_at else None}

    def delete_customer(self, customer_id: str, *, by: str, confirm: str) -> dict[str, int]:
        """Delete one customer's data. `confirm` must be their email (or their id when they have none)."""
        with self.db.session() as s:
            c = s.get(Customer, customer_id)
            if c is None or c.org_id != self.org_id:
                raise AccountError("no such customer")
            expected = (c.email or c.id).strip().lower()
            email = c.email
            case_ids = list(s.scalars(select(Case.id).where(Case.customer_id == c.id)))
        if (confirm or "").strip().lower() != expected:
            raise AccountError("type the customer's email exactly to confirm")
        got = self.delete_cases(case_ids)
        events = 0
        tables = {t.name: t for t in Base.metadata.sorted_tables}
        with self.db.session() as s:
            if email:  # events that never became a case still name them as their customer
                # The LIKE only narrows; the exact customer email decides, so a@b.com never takes anna@b.com's events.
                want = email.strip().lower()
                rows = s.execute(select(Event.id, Event.payload).where(
                    Event.org_id == self.org_id, cast(Event.payload, String).ilike(f"%{_like(email)}%", escape="\\"))).all()
                ids = [eid for eid, payload in rows if want in _event_emails(payload)]
                if ids:
                    events = s.execute(delete(Event).where(Event.id.in_(ids))).rowcount or 0
            if s.get(Customer, customer_id) is not None:
                self._delete_customer_rows(s, [customer_id], tables)
        self.db.audit(self.org_id, by, "customer.deleted", customer_ref=email_ref(email or customer_id), cases=got["cases"],
                      messages=got["messages"], events=events)
        return {"cases": got["cases"], "messages": got["messages"], "events": events}


def _int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        raise AccountError("a keep period is a number of days") from None


def _event_emails(payload: Any) -> set[str]:
    """The emails intake maps to the customer: `customer`, and `caller` on voice calls (events.py)."""
    if not isinstance(payload, dict):
        return set()
    out = set()
    for key in ("customer", "caller"):
        who = payload.get(key)
        if isinstance(who, dict) and (email := str(who.get("email") or "").strip().lower()):
            out.add(email)
    return out


def _like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# ----- one-off: repeated case.unqueued rows (issue #83) -------------------------------------------------------------


def repeated_unqueued(db: Any) -> tuple[int, list[int]]:
    """Before the fix for issue #83 the loop wrote a `case.unqueued` row for the same idle case on every tick.
    Returns (how many such rows there are, the ids of the repeats). The first row of each idle stretch is kept: a
    stretch ends when the customer writes again. Reads only; `athena prune-unqueued` deletes them after a backup."""
    with db.session() as s:
        rows = s.execute(select(AuditEvent.id, AuditEvent.case_id, AuditEvent.created_at)
                         .where(AuditEvent.action == "case.unqueued", AuditEvent.case_id.is_not(None))
                         .order_by(AuditEvent.case_id, AuditEvent.created_at, AuditEvent.id)).all()
        inbound: dict[str, list[datetime]] = {}
        cases = {case_id for _, case_id, _ in rows}
        for case_id, at in s.execute(select(Message.case_id, Message.created_at).where(Message.direction == "inbound",
                                                                                     Message.case_id.in_(cases))):
            inbound.setdefault(case_id, []).append(at)
        # Ingest is also audited with our own clock and id order (events.py): a message written on the helpdesk just
        # before an earlier row, but polled after it, still starts a new stretch.
        ingested: dict[str, list[int]] = {}
        for row_id, case_id in s.execute(select(AuditEvent.id, AuditEvent.case_id).where(
                AuditEvent.action.in_(("case.message", "case.reopened", "case.created")), AuditEvent.case_id.in_(cases))):
            ingested.setdefault(case_id, []).append(row_id)
    repeats: list[int] = []
    last: tuple[str, datetime, int] | None = None
    for row_id, case_id, at in rows:
        if last is not None and last[0] == case_id \
                and not any(last[1] < t <= at for t in inbound.get(case_id, ())) \
                and not any(last[2] < i < row_id for i in ingested.get(case_id, ())):
            repeats.append(row_id)
        last = (case_id, at, row_id)
    return len(rows), repeats


def delete_audit_rows(db: Any, ids: list[int], *, chunk: int = 500) -> int:
    """Delete these audit rows, a chunk per transaction so a large cleanup doesn't hold the database for long."""
    for i in range(0, len(ids), chunk):
        with db.session() as s:
            s.execute(delete(AuditEvent).where(AuditEvent.id.in_(ids[i:i + chunk])))
    return len(ids)
