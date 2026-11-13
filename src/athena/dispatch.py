"""Drafts, approvals, and idempotent delivery. The only path by which anything leaves Athena."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from .connectors.base import ConnectorSet, Delivery
from .db import Approval, Case, Customer, Database, Draft, Message, Outbound, now
from .policy import Level, Policy

if TYPE_CHECKING:
    from .config import Config

log = logging.getLogger("athena.dispatch")

CUSTOMER_KINDS = ("reply", "info_request", "followup", "resolution", "ack", "community_reply")
IN_FLIGHT_GRACE = timedelta(minutes=10)


class DispatchError(Exception):
    pass


def content_hash(*, body: str, subject: str | None, connector: str | None, destination: str | None,
                 action: dict[str, Any] | None) -> str:
    blob = json.dumps({"body": body, "subject": subject, "connector": connector, "destination": destination,
                       "action": action}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()


class Dispatcher:
    def __init__(self, db: Database, config: Config, policy: Policy, connectors: ConnectorSet):
        self.db = db
        self.config = config
        self.policy = policy
        self.connectors = connectors
        self.org_id = config.organization_id
        self.action_executor: Callable[[dict[str, Any], Draft], Awaitable[str]] | None = None
        self.on_sent: list[Callable[[Draft], Awaitable[None]]] = []

    # ----- drafting ---------------------------------------------------------------

    def create_draft(
        self,
        *,
        kind: str,
        body: str,
        case_id: str | None = None,
        incident_id: str | None = None,
        connector: str | None = None,
        destination: str | None = None,
        subject: str | None = None,
        internal_summary: str = "",
        evidence: list[Any] | None = None,
        confidence: float | None = None,
        required_level: int = Level.CUSTOMER,
        action: dict[str, Any] | None = None,
        meta: dict[str, Any] | None = None,
        created_by: str = "athena",
        thread_key: str | None = None,
    ) -> Draft:
        with self.db.session() as s:
            case = s.get(Case, case_id) if case_id else None
            if case_id and case is None:
                raise DispatchError(f"unknown case {case_id}")
            if case is not None and kind in CUSTOMER_KINDS:
                connector = connector or case.connector
                destination = destination or (case.meta or {}).get("destination") or case.thread_ref
            thread_key = thread_key or f"{case_id or incident_id or 'org'}:{kind}"
            previous = s.scalars(select(Draft).where(Draft.thread_key == thread_key, Draft.status == "pending")).all()
            for p in previous:
                p.status = "superseded"
            revision = (s.scalar(select(func.max(Draft.revision)).where(Draft.thread_key == thread_key)) or 0) + 1
            draft = Draft(
                case_id=case_id, incident_id=incident_id, thread_key=thread_key, kind=kind, revision=revision,
                connector=connector, destination=destination, subject=subject, body=body,
                internal_summary=internal_summary, evidence=evidence or [], confidence=confidence, action=action,
                required_level=int(required_level), meta=meta or {}, created_by=created_by,
                content_hash=content_hash(body=body, subject=subject, connector=connector, destination=destination, action=action),
            )
            s.add(draft)
            if case is not None:
                case.last_activity_at = now()
                if kind in ("reply", "info_request", "resolution", "community_reply") and case.status not in ("resolved", "closed"):
                    case.meta = {**(case.meta or {}), "awaiting_approval": True}
        self.db.audit(self.org_id, created_by, "draft.created", case_id, draft_id=draft.id, kind=kind,
                      revision=draft.revision, level=draft.required_level)
        return draft

    async def submit(self, draft: Draft) -> Draft:
        """Auto-execute what policy allows; route the rest to reviewers."""
        if not self.policy.needs_human(draft.required_level):
            try:
                await self.execute(draft.id, actor="policy")
            except DispatchError as e:
                log.warning("auto-dispatch of %s failed: %s", draft.id, e)
        else:
            await self.notify_team(self._headline(draft), draft=self.describe(draft))
        return self.get(draft.id) or draft

    async def acknowledge(self, case_id: str) -> Draft | None:
        with self.db.session() as s:
            case = s.get(Case, case_id)
            if case is None:
                return None
            conn = self.connectors.get(case.connector)
            if conn is None or "deliver" not in conn.capabilities:
                return None
            customer = s.get(Customer, case.customer_id) if case.customer_id else None
            name = (customer.name or "").split(" ")[0] if customer and customer.name else "there"
        body = self.config.policy.acknowledgment_template.format(
            customer_name=name, case_id=case_id, team_name=self.config.policy.team_name)
        draft = self.create_draft(kind="ack", body=body, case_id=case_id, required_level=Level.TEMPLATED,
                                  created_by="policy:auto_acknowledge")
        return await self.submit(draft)

    def edit(self, draft_id: str, *, body: str, editor: str, subject: str | None = None) -> Draft:
        old = self.get(draft_id)
        if old is None or old.status != "pending":
            raise DispatchError("only pending drafts can be edited")
        if self.config.reviewer(editor) is None:
            raise DispatchError(f"'{editor}' is not a reviewer")
        return self.create_draft(
            kind=old.kind, body=body, case_id=old.case_id, incident_id=old.incident_id, connector=old.connector,
            destination=old.destination, subject=subject if subject is not None else old.subject,
            internal_summary=old.internal_summary, evidence=old.evidence, confidence=old.confidence,
            required_level=old.required_level, action=old.action, meta={**old.meta, "edited_from": old.id},
            created_by=editor, thread_key=old.thread_key,
        )

    # ----- decisions --------------------------------------------------------------

    async def approve(self, draft_id: str, approver: str, *, revision: int, content_hash: str | None = None,
                      via: str = "web", note: str = "") -> Draft:
        reviewer = self.config.reviewer(approver)
        with self.db.session() as s:
            d = s.get(Draft, draft_id)
            if d is None:
                raise DispatchError("draft not found")
            if not self.policy.can_approve(reviewer, d.required_level):
                self.db.audit(self.org_id, approver, "approval.denied", d.case_id, draft_id=d.id, reason="not authorized")
                raise DispatchError(f"'{approver}' may not approve L{d.required_level} actions")
            if d.status != "pending":
                raise DispatchError(f"draft is {d.status}; nothing to approve")
            if revision != d.revision or (content_hash and content_hash != d.content_hash):
                raise DispatchError("stale approval: the draft changed since you reviewed it")
            if d.created_by == approver and d.required_level >= Level.RESTRICTED:
                raise DispatchError("restricted actions need a reviewer other than the author")
            s.add(Approval(draft_id=d.id, revision=d.revision, content_hash=d.content_hash, approver=approver,
                           decision="approve", note=note, via=via,
                           expires_at=now() + timedelta(hours=self.config.policy.approval_ttl_hours)))
            try:
                s.flush()
            except IntegrityError:
                raise DispatchError("you already approved this draft") from None
            count = s.scalar(select(func.count(func.distinct(Approval.approver))).where(
                Approval.draft_id == d.id, Approval.decision == "approve", Approval.revision == d.revision))
            ready = count >= self.policy.approvals_required(d.required_level)
            if ready:
                d.status = "approved"
        self.db.audit(self.org_id, approver, "draft.approved", d.case_id, draft_id=d.id, revision=revision, via=via)
        if ready:
            await self.execute(draft_id, actor=approver)
        return self.get(draft_id) or d

    async def reject(self, draft_id: str, approver: str, *, note: str = "", via: str = "web") -> Draft:
        if self.config.reviewer(approver) is None:
            raise DispatchError(f"'{approver}' is not a reviewer")
        with self.db.session() as s:
            d = s.get(Draft, draft_id)
            if d is None or d.status != "pending":
                raise DispatchError("only pending drafts can be rejected")
            d.status = "rejected"
            s.add(Approval(draft_id=d.id, revision=d.revision, content_hash=d.content_hash, approver=approver,
                           decision="reject", note=note, via=via))
            case = s.get(Case, d.case_id) if d.case_id else None
            if case is not None:
                case.needs_attention = True  # Athena should rethink with the reviewer's note
                s.add(Message(case_id=case.id, direction="internal", author=approver,
                              body=f"Rejected draft {d.id} r{d.revision}: {note or '(no reason given)'}"))
        self.db.audit(self.org_id, approver, "draft.rejected", d.case_id, draft_id=d.id, note=note, via=via)
        return d

    # ----- delivery ---------------------------------------------------------------

    async def execute(self, draft_id: str, *, actor: str = "athena") -> Outbound:
        with self.db.session() as s:
            d = s.get(Draft, draft_id)
            if d is None:
                raise DispatchError("draft not found")
            if d.status in ("rejected", "superseded"):
                raise DispatchError(f"draft is {d.status}")
            self._verify_authorization(s, d)
            case = s.get(Case, d.case_id) if d.case_id else None
            if case is not None and case.status == "closed" and d.kind in CUSTOMER_KINDS:
                raise DispatchError("case is closed")
            key = f"{d.id}:r{d.revision}"
            out = s.scalars(select(Outbound).where(Outbound.idempotency_key == key)).first()
            if out is not None and out.status == "sent":
                return out  # already delivered: never send twice
            if out is not None and out.status == "sending" and out.created_at > now() - IN_FLIGHT_GRACE:
                raise DispatchError("delivery already in flight")
            if out is None:
                out = Outbound(draft_id=d.id, idempotency_key=key, connector=d.connector, destination=d.destination)
                s.add(out)
            out.status, out.attempts = "sending", (out.attempts or 0) + 1
            try:
                s.flush()
            except IntegrityError:
                raise DispatchError("delivery already in flight") from None
            delivery = Delivery(draft_id=d.id, kind=d.kind, body=d.body, idempotency_key=key,
                                thread_ref=case.thread_ref if case else None, destination=d.destination,
                                subject=d.subject, action=d.action, meta=dict(d.meta or {}))
            out_id, kind, connector_name = out.id, d.kind, d.connector

        try:
            if kind == "action":
                if self.action_executor is None:
                    raise DispatchError("no action executor configured")
                ref = await self.action_executor(delivery.action or {}, d)
            else:
                conn = self.connectors.get(connector_name)
                if conn is None:
                    raise DispatchError(f"no connector named '{connector_name}' to deliver through")
                ref = await conn.deliver(delivery)
        except Exception as e:
            with self.db.session() as s:
                o = s.get(Outbound, out_id)
                o.status, o.error = "failed", str(e)[:2000]
                s.get(Draft, draft_id).status = "failed"
            self.db.audit(self.org_id, actor, "dispatch.failed", d.case_id, draft_id=draft_id, error=str(e)[:500])
            await self.notify_team(f"Delivery failed for draft {draft_id} ({kind}): {e}")
            raise DispatchError(str(e)) from e

        with self.db.session() as s:
            o = s.get(Outbound, out_id)
            o.status, o.provider_ref, o.sent_at, o.error = "sent", str(ref or "")[:300], now(), ""
            d = s.get(Draft, draft_id)
            d.status = "sent"
            case = s.get(Case, d.case_id) if d.case_id else None
            if case is not None:
                if kind != "action":
                    s.add(Message(case_id=case.id, direction="outbound" if kind in CUSTOMER_KINDS else "internal",
                                  author=f"athena ({actor})", body=d.body, connector=d.connector, external_id=o.provider_ref))
                if kind in CUSTOMER_KINDS:
                    case.last_outbound_at = now()
                    case.first_response_at = case.first_response_at or now()
                    case.meta = {k: v for k, v in (case.meta or {}).items() if k != "awaiting_approval"}
                if kind == "info_request":
                    case.status = "awaiting_customer"
                case.last_activity_at = now()
            out = o
        self.db.audit(self.org_id, actor, "dispatch.sent", d.case_id, draft_id=draft_id, kind=kind, provider_ref=out.provider_ref)
        for cb in self.on_sent:
            try:
                await cb(d)
            except Exception:
                log.exception("on_sent hook failed for %s", draft_id)
        return out

    def _verify_authorization(self, s: Any, d: Draft) -> None:
        if not self.policy.needs_human(d.required_level):
            return
        valid = set()
        for a in s.scalars(select(Approval).where(Approval.draft_id == d.id, Approval.decision == "approve")):
            if a.revision != d.revision or a.content_hash != d.content_hash:
                continue
            if a.expires_at is not None and a.expires_at < now():
                continue
            if self.policy.can_approve(self.config.reviewer(a.approver), d.required_level):
                valid.add(a.approver)
        if len(valid) < self.policy.approvals_required(d.required_level):
            raise DispatchError(f"draft {d.id} r{d.revision} lacks a valid approval for L{d.required_level}")

    # ----- queries and notifications ------------------------------------------------

    def get(self, draft_id: str) -> Draft | None:
        with self.db.session() as s:
            return s.get(Draft, draft_id)

    def pending(self, limit: int = 50) -> list[Draft]:
        with self.db.session() as s:
            return list(s.scalars(select(Draft).where(Draft.status == "pending").order_by(Draft.created_at).limit(limit)))

    def describe(self, d: Draft) -> dict[str, Any]:
        title = ""
        if d.case_id:
            with self.db.session() as s:
                case = s.get(Case, d.case_id)
                title = case.title if case else ""
        return {
            "id": d.id, "revision": d.revision, "content_hash": d.content_hash, "kind": d.kind, "status": d.status,
            "level": d.required_level, "case_id": d.case_id, "case_title": title, "subject": d.subject, "body": d.body,
            "connector": d.connector, "destination": d.destination, "created_at": d.created_at.isoformat() + "Z" if d.created_at else None,
            "internal_summary": d.internal_summary, "confidence": d.confidence, "evidence": d.evidence,
            "action": d.action, "console_url": f"{self.config.web.public_url.rstrip('/')}/drafts/{d.id}",
        }

    def _headline(self, d: Draft) -> str:
        where = f" on {d.case_id}" if d.case_id else ""
        return f"Approval needed (L{d.required_level}): {d.kind}{where}, draft {d.id} r{d.revision}"

    async def notify_team(self, text: str, *, draft: dict[str, Any] | None = None) -> None:
        for conn in self.connectors.with_capability("notify"):
            try:
                await conn.notify(text, draft=draft)
            except Exception:
                log.exception("notify via %s failed", conn.name)
