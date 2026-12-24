"""The common event contract, and intake: dedupe, link to cases and incidents, wake Athena up."""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from . import closing, jev_supervisor
from .db import Case, Customer, Database, DevIssue, Draft, Event, Incident, IncidentResource, Message, Product, ScheduledJob, new_id, now
from .followups import note_inbound
from .helpdesk import (
    BROUGHT_IN,
    HELD,
    WROTE_AFTER,
    brought_in_at,
    clear_resolved_unseen,
    display_name,
    held_for_owner,
    note_wrote_after,
    parse_time,
    person_for,
    read_in_before,
    status_after,
)
from .products import ProductStore, product_for_repo
from .redact import forget_known, redact

if TYPE_CHECKING:
    from .config import Config
    from .dispatch import Dispatcher
    from .knowledge import KnowledgeStore

log = logging.getLogger("athena.intake")

# An event whose handling failed is tried again on later ticks, once it is a minute old (so a retry never races the
# first attempt), up to five times in all. After that Health shows it and a person decides.
MAX_ATTEMPTS = 5
RETRY_AFTER = timedelta(seconds=60)
NEW_MESSAGE_AGE = timedelta(hours=24)  # an older message, met while catching up on a backlog, is no news
# Only an email address is guarded against a silent change (a marketplace reply goes to the post it answers).
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class InboundEvent(BaseModel):
    """Every source (ticket, chat, call, alert, page change, forum post) is normalized to this."""

    event_type: str
    source: str  # connector name
    idempotency_key: str
    payload: dict[str, Any] = Field(default_factory=dict)
    event_id: str = Field(default_factory=lambda: new_id("evt"))
    schema_version: int = 1
    organization_id: str | None = None
    case_id: str | None = None
    correlation_id: str | None = None
    timestamp: datetime = Field(default_factory=now)


@dataclass
class IngestResult:
    event_id: str
    deduped: bool = False
    case_id: str | None = None
    incident_id: str | None = None
    created: bool = False
    recorded_before: bool = False  # an earlier run of this event already recorded its message: no new notices
    failed: bool = False  # handling failed: the event is kept and tried again (Intake.retry_unprocessed)
    # What a handler does outside the database (an acknowledgment, a team notice). It runs once the event is recorded as
    # handled, so a retry can never send it twice.
    then: list[Callable[[], Awaitable[Any]]] = field(default_factory=list, repr=False, compare=False)


# An incident names each monitor that goes down or comes back while it has this many resources or fewer; a bigger
# outage gets one notice when it opens and one when everything is back, not one per site.
NOTICE_EACH_RESOURCE_UP_TO = 5

OPEN_STATUSES = ("new", "triaged", "investigating", "awaiting_customer", "escalated")
# "no_reply" (closing without a reply, no_reply.py) sends nothing, but like a reply it is set aside when the conversation moves on.
CUSTOMER_FACING_KINDS = ("reply", "info_request", "followup", "resolution", "community_reply", "survey", "review_invite", "no_reply")


UNJUDGED = "unjudged"  # case.meta: [{"id", "at"}], customer messages the callback (callback.py) has not judged yet
SET_ASIDE = "set_aside_by"  # draft.meta: the customer message that took this draft out of review
MAX_UNJUDGED = 20


def note_unjudged(case: Case, message_id: str) -> None:
    waiting = list((case.meta or {}).get(UNJUDGED) or [])[-(MAX_UNJUDGED - 1):]
    case.meta = {**(case.meta or {}), UNJUDGED: [*waiting, {"id": message_id, "at": now().isoformat()}]}


def normalize_signature(text: str) -> str:
    """Collapse per-resource noise (hosts, ids, numbers) so one root cause correlates across sites."""
    text = text.lower()
    text = re.sub(r"https?://\S+", "<url>", text)
    text = re.sub(r"\b[\w.-]+\.(com|net|org|io|dev|app|site|cloud|co)\b", "<host>", text)
    text = re.sub(r"\b[0-9a-f]{8,}\b", "<id>", text)
    text = re.sub(r"\b\d+(\.\d+)*\b", "<n>", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:200]


class Intake:
    def __init__(self, db: Database, config: Config, dispatcher: Dispatcher, knowledge: KnowledgeStore):
        self.db = db
        self.config = config
        self.org_id = config.organization_id
        self.dispatcher = dispatcher
        self.knowledge = knowledge
        self.interceptors: list[Callable[[InboundEvent], Awaitable[IngestResult | None]]] = []
        # Whether a new case is acknowledged at once even with the SLA clock on (offhours.py: nobody is on shift)
        self.acknowledge_now: Callable[[str | None], bool] = lambda product_id: False
        self._in_flight: set[str] = set()  # events being handled right now, by idempotency key

    async def ingest(self, ev: InboundEvent) -> IngestResult:
        """Record an incoming event and handle it. Never raises: a failure is kept on the event and retried later, so one
        bad event can't stop the rest of a batch. The same event again is a duplicate only once it was handled."""
        key = f"{ev.source}:{ev.idempotency_key}"
        if key in self._in_flight:
            return IngestResult(event_id=ev.event_id, deduped=True)  # the same event, still being handled
        try:
            todo = self._record(ev, key)
        except Exception:
            log.exception("could not record %s event %s", ev.source, key)
            return IngestResult(event_id=ev.event_id, failed=True)
        if todo is None:
            return IngestResult(event_id=ev.event_id, deduped=True)
        return await self._handle(todo)

    def _record(self, ev: InboundEvent, key: str) -> InboundEvent | None:
        """Store the event. None when it was stored and handled before; the stored one when an earlier attempt never
        finished (it failed, or Athena stopped half way), so this delivery handles it."""
        try:
            with self.db.session() as s:
                s.add(Event(
                    id=ev.event_id, event_type=ev.event_type, org_id=ev.organization_id or self.org_id,
                    source=ev.source, idempotency_key=key,
                    correlation_id=ev.correlation_id, case_id=ev.case_id, payload=ev.payload,
                ))
            return ev
        except IntegrityError:
            pass
        with self.db.session() as s:
            row = s.scalars(select(Event).where(Event.idempotency_key == key)).first()
            if row is None or row.processed_at is not None:
                return None
            return ev.model_copy(update={"event_id": row.id})

    async def retry_unprocessed(self, limit: int = 50) -> list[tuple[InboundEvent, IngestResult]]:
        """Handle again the events that didn't finish: at least a minute old, fewer than five attempts, oldest first."""
        with self.db.session() as s:
            rows = s.scalars(select(Event).where(
                Event.processed_at.is_(None), func.coalesce(Event.attempts, 0) < MAX_ATTEMPTS,
                Event.created_at <= now() - RETRY_AFTER).order_by(Event.created_at).limit(limit)).all()
            todo = [InboundEvent(event_id=r.id, event_type=r.event_type, source=r.source,
                                 idempotency_key=r.idempotency_key.removeprefix(f"{r.source}:"), organization_id=r.org_id,
                                 correlation_id=r.correlation_id, case_id=r.case_id, payload=r.payload or {}) for r in rows]
        done: list[tuple[InboundEvent, IngestResult]] = []
        for ev in todo:
            if f"{ev.source}:{ev.idempotency_key}" not in self._in_flight:
                done.append((ev, await self._handle(ev)))
        return done

    async def _handle(self, ev: InboundEvent) -> IngestResult:
        """Run the event's handler. The event is done (processed_at) only once it finished; handlers are safe to run
        again on the same event, because a failure part way is retried."""
        key = f"{ev.source}:{ev.idempotency_key}"
        self._in_flight.add(key)
        try:
            result = await self._dispatch(ev)
            with self.db.session() as s:
                row = s.get(Event, ev.event_id)
                if row:
                    row.processed_at = now()
                    if result.case_id:
                        row.case_id = result.case_id
        except Exception as e:
            log.exception("handling %s event %s failed", ev.source, ev.event_id)
            return self._failed(ev, e)
        finally:
            self._in_flight.discard(key)
        for step in result.then:
            try:
                await step()
            except Exception:
                log.exception("a follow-up to %s event %s failed", ev.source, ev.event_id)
        return result

    def _failed(self, ev: InboundEvent, e: Exception) -> IngestResult:
        """Keep the failure on the event for the next try; after the last one, say so in the audit log (and on Health)."""
        error = forget_known(f"{type(e).__name__}: {e}")[:500]
        try:
            with self.db.session() as s:
                row = s.get(Event, ev.event_id)
                attempts = 0
                if row is not None:
                    row.attempts = attempts = (row.attempts or 0) + 1
                    row.last_error = error
            if attempts == MAX_ATTEMPTS:
                self.db.audit(self.org_id, "intake", "intake.gave_up", ev.case_id, event_id=ev.event_id, source=ev.source,
                              event_type=ev.event_type, error=error)
        except Exception:
            log.exception("could not record the failure of %s event %s", ev.source, ev.event_id)
        return IngestResult(event_id=ev.event_id, failed=True)

    async def _dispatch(self, ev: InboundEvent) -> IngestResult:
        # A feature can claim an event before the usual handling (a "4" answering a survey shouldn't reopen the case).
        claimed = None
        for intercept in self.interceptors:
            if (claimed := await intercept(ev)) is not None:
                break

        handler = {
            "case.message.received": self._on_message,
            "voice.call.completed": self._on_voice_call,
            "monitor.alert": self._on_alert,
            "community.item": self._on_community,
            "web.changed": self._on_web_change,
            "release.published": self._on_release,
            "dev.issue.updated": self._on_dev_issue,
            # Round 10 (helpdesk.py): what happened in the helpdesk, without its text. Neither opens a case.
            "case.reply.sent": self._on_team_reply,
            "case.status.changed": self._on_status,
            "case.note.added": self._on_note,  # issue #87: a helpdesk's internal note, kept on the case it belongs to
        }.get(ev.event_type, self._on_generic)
        return claimed if claimed is not None else await handler(ev)

    # ----- customer conversations -------------------------------------------------

    async def _on_message(self, ev: InboundEvent, acknowledge: bool = True) -> IngestResult:
        p = ev.payload
        body = str(p.get("body", "")).strip()
        thread_ref = p.get("thread_ref")
        # A helpdesk's mailbox (FreeScout: {"id", "name"}) decides who sees the case (freescout_mailboxes.py).
        box = p.get("mailbox") if isinstance(p.get("mailbox"), dict) and p["mailbox"].get("id") not in (None, "") else None
        mailbox_id = str(box["id"])[:40] if box else None
        mailbox_name = (str(box.get("name") or "").strip() or f"Mailbox {mailbox_id}")[:200] if box else None
        # The message's own id at the source, or this event's: a second run of the same event finds it recorded.
        message_key = str(p.get("external_message_id") or "").strip() or ev.event_id
        reopened = False
        kept_closed: str | None = None  # issue #180: the status a case keeps for a message the bring-in had read
        held: tuple[str, str] | None = None  # (the address it came from, the one replies still go to)
        with self.db.session() as s:
            case = s.get(Case, ev.case_id) if ev.case_id else None
            if case is None and thread_ref:
                lookup = select(Case).where(Case.org_id == self.org_id, Case.source == ev.source, Case.thread_ref == thread_ref)
                # A managed webhook endpoint (inbound.py) bound to a product joins only that product's cases. One with no
                # product, or a Crisp or Chatwoot one (their thread is the real conversation), matches the thread whatever
                # product the case was given later, so the thread doesn't split.
                if p.get("scope_bound") and p.get("product_id") and not p.get("native_thread"):
                    lookup = lookup.where(Case.product_id == p["product_id"])
                case = s.scalars(lookup.order_by(Case.created_at.desc())).first()
            if (seen := self._recorded(s, ev, message_key, case, thread_ref)) is not None:
                return IngestResult(event_id=ev.event_id, case_id=seen, recorded_before=True)  # handled before, all but the bookkeeping
            customer = self._customer(s, p.get("customer") or {}, ev.source)
            if case and case.status == "closed" and case.closed_at and case.closed_at < now() - timedelta(days=self.config.policy.reopen_window_days):
                related, case = case.id, None
            else:
                related = None

            created = case is None
            if created:
                case = Case(
                    org_id=self.org_id, kind="customer", title=(p.get("subject") or body[:90] or "New request").strip(),
                    status="new", customer_id=customer.id if customer else None, source=ev.source,
                    connector=p.get("reply_connector") or ev.source,
                    thread_ref=thread_ref, product=p.get("product"), meta={"destination": p.get("reply_to"), "related_case": related},
                    mailbox_id=mailbox_id, mailbox=mailbox_name,
                )
                # A connector may know more than the message says (a marketplace review's rating, PRD R4).
                if p.get("severity") in ("sev1", "sev2", "sev3", "sev4"):
                    case.severity, case.severity_set_by = p["severity"], ev.source[:100]
                if isinstance(p.get("case_meta"), dict):
                    case.meta = {**p["case_meta"], **case.meta}
                if p.get("scope_bound"):  # the endpoint already resolved the product it is bound to
                    case.product_id = p.get("product_id")
                elif case.product:
                    product = ProductStore(self.db).resolve(case.product)
                    case.product_id = product.id if product else None
                if case.product_id and (named := s.get(Product, case.product_id)) is not None and named.name:
                    case.product = named.name[:100]  # a FreeScout mailbox maps to a slug: keep the product's own name, as Crisp does
                if not case.product_id and not p.get("scope_bound"):  # an inbox attached to one product (Settings → Projects) tags its new cases
                    from .db_connectors import ConnectorRecord

                    attached = s.scalars(select(ConnectorRecord.product_id).where(
                        ConnectorRecord.name.in_({case.connector, ev.source}), ConnectorRecord.product_id.is_not(None))).first()
                    if attached and (owner := s.get(Product, attached)) is not None:
                        case.product_id, case.product = owner.id, owner.name or case.product
                s.add(case)
                s.flush()
            else:
                if p.get("bring_in") and read_in_before(case, parse_time(p.get("at")), message_key):
                    # Issue #180: a message the bring-in read in (an intake retry of one, or a pass that finishes the
                    # case) is not the customer writing again, whatever the case's status. The message is kept and
                    # nothing else changes: a case a person closed stays closed, a draft stays, the wait stays. A
                    # message the bring-in never read, and any message a poll or the webhook brings, is new, as any
                    # customer message is (helpdesk.read_in_before decides by the message's id first).
                    kept_closed = case.status
                elif case.status in ("resolved", "closed"):
                    case.status, case.resolved_at, case.closed_at = "investigating", None, None
                    reopened = True
                elif case.status == "awaiting_customer":
                    case.status = "investigating"
                if p.get("reply_to"):
                    if (kept := self._kept_destination(s, case, str(p["reply_to"]))) is None:
                        case.meta = {**(case.meta or {}), "destination": p["reply_to"]}
                    else:  # someone wrote from another address: replies don't follow it until a person says so
                        held = (str(p["reply_to"]), kept)
                        case.meta = {**(case.meta or {}), "destination_requested": held[0]}
                if mailbox_id and (case.mailbox_id, case.mailbox) != (mailbox_id, mailbox_name):
                    case.mailbox_id, case.mailbox = mailbox_id, mailbox_name  # moved, renamed, or from before round 6
                if not case.product_id and p.get("product"):  # its mailbox was mapped to a project since
                    product = ProductStore(self.db).resolve(p["product"])
                    if product is not None:
                        case.product_id, case.product = product.id, product.name or case.product
            # Round 10: the helpdesk's own time for the message when it gives one, so replies sort around it truly.
            written = min(parse_time(p.get("at")) or now(), now())
            wrote = Message(case_id=case.id, direction="inbound", author=(customer.name or customer.email) if customer else "customer",
                            body=body, connector=ev.source, external_id=message_key, created_at=written)
            s.add(wrote)
            s.flush()
            spoke_up = False  # issue #180: the customer's first word after the bring-in, which the team hasn't heard of yet
            if not created:  # issue #180: a message newer than anything the bring-in read in is the customer writing again
                quiet = isinstance(mark := (case.meta or {}).get(BROUGHT_IN), dict) and not mark.get(WROTE_AFTER)
                note_wrote_after(case, parse_time(p.get("at")), written, bring_in=bool(p.get("bring_in")), external_id=message_key)
                spoke_up = quiet and bool(((case.meta or {}).get(BROUGHT_IN) or {}).get(WROTE_AFTER))
            case_id, product_id = case.id, case.product_id
            title, product_name = case.title, case.product
            waits_again = False
            if kept_closed is None:
                if not created and self.config.feature("off_hours") and self.config.off_hours.enabled:
                    note_unjudged(case, wrote.id)  # callback.py judges every message since the last judgment, never only the newest
                if held is not None:
                    s.add(Message(case_id=case.id, direction="internal", author="athena",
                                  body=f"The customer wrote from a different address: {held[0]}. Replies still go to {held[1]}. "
                                       "Change it on the case if this is really them."))
                case.last_inbound_at = case.last_activity_at = now()
                case.needs_attention = True
                for kind in closing.MARKS:  # the customer wrote again: nothing marked before this still stands
                    closing.unmark(case, kind)
                jev_supervisor.clear(case)  # and no judgment about the conversation before it is current
                # An autoresponder, a mailing list or a no-reply sender gets no follow-up once resolved (followups.py, #86).
                # A message from an address not yet confirmed as the customer's (held) can't vouch that a person writes.
                note_inbound(case, p.get("headers") if isinstance(p.get("headers"), dict) else None,
                             str((p.get("customer") or {}).get("email") or "") or None, person_counts=held is None)
                # The customer waits from their first message after the team's last reply (helpdesk.py).
                if case.kind == "customer" and case.waiting_since is None and (
                        case.last_outbound_at is None or written > case.last_outbound_at):
                    case.waiting_since = written
                    waits_again = True
                    if created and p.get("bring_in") and (mark_at := brought_in_at(case)) is not None and written > mark_at:
                        # Issue #180: the bring-in read this before its mark, though intake's retry stores it later (no
                        # time from the helpdesk, or a helpdesk clock ahead of Athena's): the wait began before the mark.
                        case.waiting_since = mark_at
                if created and p.get("bring_in") and held_for_owner(s, ev.source, thread_ref, case):
                    # Issue #180: before intake's retry made this case, the bring-in left its ticket to an owner the
                    # connection's `assignees` leaves out. It stays off the queue, as the bring-in left it, and no draft
                    # is run for it; it is finished if the ticket comes back to someone on the list.
                    case.waiting_since, case.needs_attention = None, False
                    case.meta = {**(case.meta or {}), BROUGHT_IN: {**((case.meta or {}).get(BROUGHT_IN) or {}), HELD: True}}
                if p.get("number") not in (None, ""):
                    case.external_number = str(p["number"])[:40]
                if not created and held is None:
                    # The customer spoke; anything scheduled or drafted before now may no longer fit.
                    for job in s.scalars(select(ScheduledJob).where(ScheduledJob.case_id == case_id, ScheduledJob.status == "pending")):
                        if job.kind in ("followup_1", "followup_2", "auto_close", "mark_ready"):
                            job.status = "cancelled"
                    for d in s.scalars(select(Draft).where(Draft.case_id == case_id, Draft.status == "pending", Draft.kind.in_(CUSTOMER_FACING_KINDS))):
                        d.status = "superseded"
                        d.meta = {**(d.meta or {}), SET_ASIDE: wrote.id}  # by the customer, not by a teammate's answer (callback.py)
                    if reopened and case.kind == "customer" and jev_supervisor.enabled(self.config):
                        # The next tick asks Jev whether this says the fix worked (supervisor.py), so intake never waits for it.
                        s.add(ScheduledJob(kind=jev_supervisor.JUDGE_REPLY, case_id=case_id, due_at=now(), payload={},
                                           dedupe_key=f"{case_id}:{jev_supervisor.JUDGE_REPLY}:{ev.event_id}"))
        if kept_closed is not None:
            self.db.audit(self.org_id, ev.source, "case.message_kept", case_id, event_id=ev.event_id, status=kept_closed,
                          why="read in by the bring-in before, not the customer writing again")
            return IngestResult(event_id=ev.event_id, case_id=case_id)
        self.db.audit(self.org_id, ev.source, "case.reopened" if reopened else ("case.created" if created else "case.message"), case_id, event_id=ev.event_id)
        if held is not None:
            self.db.audit(self.org_id, ev.source, "case.reply_address_held", case_id, event_id=ev.event_id, requested=held[0], kept=held[1])
        result = IngestResult(event_id=ev.event_id, case_id=case_id, created=created)
        # Round 10 (D11): with the SLA clock on, the acknowledgment waits for the ticket's target (owner_sla.py), and
        # goes only if nobody has replied by then. Without it, as before: right away (once the event is recorded).
        # A managed inbound webhook (scope_bound) never sends: not even the templated ack, whose destination is a thread the sender named
        at_once = not self.config.feature("owner_sla") or self.acknowledge_now(product_id)  # alone mode: nobody to answer first
        # A ticket brought in from the helpdesk after the fact (issue #180, helpdesk_sync.bring_in) is never acknowledged:
        # the customer wrote long before Athena saw it, and the team may have answered already.
        brought_in = isinstance(p.get("case_meta"), dict) and bool(p["case_meta"].get(BROUGHT_IN))
        if created and acknowledge and self.config.policy.auto_acknowledge and at_once and not p.get("scope_bound") and not brought_in:
            result.then.append(lambda: self.dispatcher.acknowledge(case_id))
        meta = p.get("case_meta") if isinstance(p.get("case_meta"), dict) else {}
        if meta.get("marketplace"):  # a question, a customer's reply, or a review on a listing (AppSumo)
            where = f"{meta['marketplace']}" + (f" · {p.get('product')}" if p.get("product") else "")
            self._community_notice(result, where=where, title=str(p.get("subject") or "new activity"),
                                   author=str((p.get("customer") or {}).get("name") or ""), url=str(p.get("reply_to") or ""),
                                   body=body.rsplit("\n\n[", 1)[0])
        elif self.config.proactive.new_message_alerts and now() - written <= NEW_MESSAGE_AGE and (created or reopened or waits_again or spoke_up) \
                and (not p.get("bring_in") or spoke_up):
            # Issue #180: what the bring-in reads is old news, however recently it was stored, unless it is the
            # customer's first word after the bring-in (a pass finishing a case can read it before the poll does).
            what = "New" if created else ("Customer came back" if reopened else "Customer replied")
            excerpt = " ".join(body.split())
            excerpt = excerpt[:300] + ("…" if len(excerpt) > 300 else "")
            text = f"📩 {what} · {product_name or 'no product yet'}: {title}" + (f"\n> {excerpt}" if excerpt else "")
            result.then.append(lambda: self.dispatcher.notify_team(text, case=case_id, kind="new_message"))
        return result

    async def _on_voice_call(self, ev: InboundEvent) -> IngestResult:
        p = ev.payload
        transcript = p.get("transcript", "")
        payload = {
            "body": f"[Voice call {p.get('conversation_id', '')}]\n{p.get('summary') or ''}\n\nTranscript:\n{transcript}".strip(),
            "subject": p.get("subject") or "Voice call",
            "customer": p.get("caller") or {},
            "thread_ref": p.get("thread_ref") or f"voice:{p.get('conversation_id')}",
            "external_message_id": p.get("conversation_id"),
            "reply_connector": p.get("reply_connector"),
            "reply_to": (p.get("caller") or {}).get("email"),
        }
        msg = ev.model_copy(update={"payload": payload, "case_id": p.get("case_id") or ev.case_id})
        return await self._on_message(msg, acknowledge=False)  # the caller already heard from us

    def _recorded(self, s: Any, ev: InboundEvent, key: str, case: Case | None, thread_ref: str | None) -> str | None:
        """The case this event's message is on already, when an earlier run of the same event got that far."""
        stmt = select(Message.case_id).where(Message.direction == "inbound", Message.external_id == key)
        if case is not None:
            stmt = stmt.where(Message.case_id == case.id)
        elif thread_ref or ev.case_id:
            return None  # no case for its conversation yet, so nothing of it is recorded
        else:
            stmt = stmt.where(Message.connector == ev.source)
        return s.scalars(stmt.limit(1)).first()

    def _kept_destination(self, s: Any, case: Case, reply_to: str) -> str | None:
        """Where replies keep going when a message on the case came from another email address, or None when the new
        address may take over: the case has no address yet, it is the same one, or it is the customer's own."""
        old = str((case.meta or {}).get("destination") or "").strip()
        new = reply_to.strip().lower()
        if not old or not _EMAIL.match(old) or old.lower() == new:
            return None
        customer = s.get(Customer, case.customer_id) if case.customer_id else None
        if customer is not None and (customer.email or "").strip().lower() == new:
            return None
        return old

    def _customer(self, s: Any, info: dict[str, Any], source: str) -> Customer | None:
        email = (info.get("email") or "").strip().lower() or None
        ext = info.get("external_id")
        if not email and not ext and not info.get("name"):
            return None
        found = None
        if email:
            found = s.scalars(select(Customer).where(Customer.org_id == self.org_id, Customer.email == email)).first()
        if found is None and ext:
            for c in s.scalars(select(Customer).where(Customer.org_id == self.org_id)):
                if (c.external_ids or {}).get(source) == str(ext):
                    found = c
                    break
        if found is None:
            found = Customer(org_id=self.org_id, name=info.get("name") or "", email=email,
                             external_ids={source: str(ext)} if ext else {})
            s.add(found)
            s.flush()
        elif ext and (found.external_ids or {}).get(source) != str(ext):
            found.external_ids = {**(found.external_ids or {}), source: str(ext)}
        return found

    # ----- infrastructure ----------------------------------------------------------

    async def _on_alert(self, ev: InboundEvent) -> IngestResult:
        p = ev.payload
        resource = str(p.get("resource") or "unknown")
        message = str(p.get("message") or "")
        signature = p.get("signature") or normalize_signature(f"{p.get('group') or ''} {message}") or "alert"
        window = now() - timedelta(minutes=self.config.policy.incident_correlation_minutes)
        down = str(p.get("status", "down")).lower() in ("down", "firing", "critical", "0", "false")
        with self.db.session() as s:
            if not down:
                rows = s.scalars(
                    select(IncidentResource).join(Incident, Incident.id == IncidentResource.incident_id)
                    .where(Incident.org_id == self.org_id, Incident.status != "resolved", IncidentResource.resource == resource)
                ).all()
                incident_id, says = None, []
                for r in rows:
                    was_down = r.status != "up"
                    r.status, r.last_message, r.updated_at = "up", message, now()
                    incident_id = r.incident_id
                    inc = s.get(Incident, r.incident_id)
                    remaining = s.scalars(select(IncidentResource).where(
                        IncidentResource.incident_id == inc.id, IncidentResource.status != "up")).first()
                    size = len(s.scalars(select(IncidentResource.id).where(IncidentResource.incident_id == inc.id)).all())
                    if was_down and size <= NOTICE_EACH_RESOURCE_UP_TO:  # the team hears each monitor come back
                        name = str(p.get("title") or resource).removesuffix(" is up")
                        says.append(f"✅ Back up: {name} ({resource})" + (f". {message}" if message else "") + f" · incident {inc.id}")
                    if remaining is None:
                        if size > NOTICE_EACH_RESOURCE_UP_TO and inc.status != "recovering":
                            says.append(f"✅ Everything in incident {inc.id} is back up ({size} resources). Athena checks before resolving it.")
                        inc.status, inc.needs_attention = "recovering", True  # Athena verifies before calling it resolved
                result = IngestResult(event_id=ev.event_id, incident_id=incident_id)
                for text in says:
                    result.then.append(lambda text=text: self.dispatcher.notify_team(text, kind="incident"))
                return result

            inc = s.scalars(
                select(Incident).where(Incident.org_id == self.org_id, Incident.signature == signature,
                                       Incident.status != "resolved", Incident.last_seen >= window)
            ).first()
            created = inc is None
            if created:
                inc = Incident(org_id=self.org_id, title=(p.get("title") or message or f"{resource} is down")[:480],
                               severity=p.get("severity") or "sev2", signature=signature)
                s.add(inc)
                s.flush()
            inc.last_seen = now()
            if inc.status == "recovering":
                inc.status = "open"
            inc.needs_attention = True
            res = s.scalars(select(IncidentResource).where(IncidentResource.incident_id == inc.id, IncidentResource.resource == resource)).first()
            newly_down = res is None or res.status != "down"
            size = len(s.scalars(select(IncidentResource.id).where(IncidentResource.incident_id == inc.id)).all()) + (res is None)
            if res:
                res.status, res.last_message, res.updated_at = "down", message, now()
            else:
                s.add(IncidentResource(incident_id=inc.id, resource=resource, status="down", last_message=message))
            incident_id = inc.id
        self.db.audit(self.org_id, ev.source, "incident.created" if created else "incident.correlated", incident_id=incident_id, resource=resource)
        result = IngestResult(event_id=ev.event_id, incident_id=incident_id, created=created)
        what = str(p.get("title") or f"{resource} is down")
        if created:
            text = f"🔴 Incident {incident_id}: {what}. {message or 'No detail'} ({resource}). Athena is investigating."
            result.then.append(lambda: self.dispatcher.notify_team(text, kind="incident"))
        elif newly_down and size <= NOTICE_EACH_RESOURCE_UP_TO:  # a second monitor down with the same error: named too
            text = f"🔴 {what}. {message or 'No detail'} ({resource}). Grouped with open incident {incident_id}."
            result.then.append(lambda: self.dispatcher.notify_team(text, kind="incident"))
        return result

    # ----- community, web, releases, engineering -----------------------------------

    async def _on_community(self, ev: InboundEvent) -> IngestResult:
        p = ev.payload
        title = p.get("title") or f"{p.get('platform', 'Community')} post by {p.get('author', 'someone')}"
        result = self._internal_case(
            ev, kind="community", title=title,
            body=f"Platform: {p.get('platform')}\nURL: {p.get('url')}\nAuthor: {p.get('author')}\n\n{p.get('body', '')}",
            thread_ref=p.get("thread_ref") or p.get("url"), connector=p.get("reply_connector") or ev.source,
        )
        if result.case_id and not result.recorded_before:
            self._community_notice(result, where=str(p.get("platform") or "community"), title=str(title),
                                   author=str(p.get("author") or ""), url=str(p.get("url") or ""), body=str(p.get("body") or ""))
        return result

    def _community_notice(self, result: IngestResult, *, where: str, title: str, author: str, url: str, body: str) -> None:
        """A new public post, question, reply or review (forums, marketplaces): the team hears it as kind `community`,
        in the case's thread, so chat routes can send these (and only these) to a watch channel."""
        excerpt = " ".join(body.split())
        excerpt = excerpt[:300] + ("…" if len(excerpt) > 300 else "")
        text = (f"💬 New on {where}: {title}" + (f" (by {author})" if author else "")
                + (f"\n> {excerpt}" if excerpt else "") + (f"\n{url}" if url else "")
                + "\nAthena drafts the answer; approve it here or in the console, then post it where it was asked.")
        case_id = result.case_id
        result.then.append(lambda: self.dispatcher.notify_team(text, case=case_id, kind="community"))

    async def _on_web_change(self, ev: InboundEvent) -> IngestResult:
        p = ev.payload
        return self._internal_case(
            ev, kind="web_change", title=f"Page changed: {p.get('title') or p.get('url')}",
            body=f"URL: {p.get('url')}\nWatch: {p.get('label', '')}\n\nDiff:\n{p.get('diff', '')}", thread_ref=p.get("url"),
        )

    async def _on_release(self, ev: InboundEvent) -> IngestResult:
        p = ev.payload
        title = f"Release {p.get('repo', '')} {p.get('tag', '')}".strip()
        with self.db.session() as s:
            if (seen := self._recorded(s, ev, ev.event_id, None, None)) is not None:
                return IngestResult(event_id=ev.event_id, case_id=seen)  # a retry: its notes and case are in already
        product = ProductStore(self.db).find(p.get("product")) or product_for_repo(self.db, str(p.get("repo") or ""))
        if product is not None:  # release notes are knowledge of the product they ship; without one, the case still opens
            self.knowledge.add(title, p.get("body") or "", kind="release", source=p.get("url") or ev.source,
                               product_id=product.id, version=p.get("tag"), status="verified", created_by=ev.source)
        else:
            log.info("release %s names no known product: no knowledge entry", title)
        return self._internal_case(ev, kind="release", title=title, body=f"{p.get('url', '')}\n\n{p.get('body', '')}", thread_ref=p.get("url"))

    async def _on_dev_issue(self, ev: InboundEvent) -> IngestResult:
        p = ev.payload
        case_ids: list[str] = []
        with self.db.session() as s:
            for issue in s.scalars(select(DevIssue).where(DevIssue.url == p.get("url"))):
                if p.get("state") and p["state"] != issue.state:
                    issue.state, issue.updated_at = p["state"], now()
                    case = s.get(Case, issue.case_id)
                    if case and case.status not in ("closed",):
                        case.needs_attention = True
                        case.last_activity_at = now()
                        s.add(Message(case_id=case.id, direction="internal", author=ev.source,
                                      body=f"Engineering issue {issue.url} is now '{issue.state}'."))
                    case_ids.append(issue.case_id)
        return IngestResult(event_id=ev.event_id, case_id=case_ids[0] if case_ids else None)

    # ----- the helpdesk's own record: team replies and status (round 10, helpdesk.py) --------------------------------

    def _helpdesk_case(self, s: Any, ev: InboundEvent) -> Case | None:
        """The case a helpdesk conversation belongs to, or None. These events never open one: a conversation Athena
        doesn't have (old history, a mailbox not brought in) is none of its business."""
        thread_ref = ev.payload.get("thread_ref")
        if ev.case_id:
            return s.get(Case, ev.case_id)
        if not thread_ref:
            return None
        return s.scalars(select(Case).where(Case.org_id == self.org_id, Case.source == ev.source,
                                            Case.thread_ref == str(thread_ref)).order_by(Case.created_at.desc())).first()

    def _without_case(self, s: Any, ev: InboundEvent) -> IngestResult:
        """A reply or note for a conversation Athena has no case for. When the conversation's first message is still
        waiting for a retry, this waits too (it raises, so intake keeps it for after the message). Otherwise the event's
        own record is dropped, so it leaves no mark that would stop a later poll or sync from bringing it in (issue #87)."""
        ref = str(ev.payload.get("thread_ref") or "")
        pending = s.scalars(select(Event).where(Event.source == ev.source, Event.event_type == "case.message.received",
                                                Event.processed_at.is_(None),
                                                func.coalesce(Event.attempts, 0) < MAX_ATTEMPTS)).all()
        if ref and any(str((e.payload or {}).get("thread_ref") or "") == ref for e in pending):
            raise RuntimeError("waiting for the conversation's first message")
        row = s.get(Event, ev.event_id)
        if row is not None:
            s.delete(row)
        return IngestResult(event_id=ev.event_id)

    async def _on_team_reply(self, ev: InboundEvent) -> IngestResult:
        """A teammate replied in the helpdesk. Recorded without its text: who, when, and that the customer isn't waiting
        any more. Athena's own drafts for what was just answered are set aside, so the customer never gets two answers."""
        p = ev.payload
        ext = str(p.get("external_message_id") or "").strip() or None
        timed = parse_time(p.get("at"))
        at = timed or now()
        by = p.get("by") if isinstance(p.get("by"), dict) else {}
        identity = getattr(self.dispatcher, "identity", None)
        person = person_for(self.db, identity, ev.source, by)
        name = display_name(self.db, ev.source, by)
        superseded: list[str] = []
        with self.db.session() as s:
            case = self._helpdesk_case(s, ev)
            if case is None:
                return self._without_case(s, ev)
            if ext and s.scalars(select(Message.id).where(Message.case_id == case.id, Message.external_id == ext)).first():
                return IngestResult(event_id=ev.event_id, case_id=case.id)  # Athena sent it, or it's recorded already
            case_id = case.id
            # A reply made before Athena first saw the conversation counts from then (no negative response times).
            counted = max(at, case.created_at) if case.created_at else at
            if case.first_response_at is None:
                case.first_response_at = counted
            case.last_outbound_at = max(filter(None, (case.last_outbound_at, at)))
            case.last_activity_at = max(filter(None, (case.last_activity_at, at)))
            case.last_reply_by = (person or name)[:200]
            # Issue #180: a teammate answered after the bring-in, so a person has acted. A reply whose time couldn't be read
            # is dated now, which says nothing about when it was written, so it doesn't count.
            if timed is not None and (since := brought_in_at(case)) is not None and timed > since:
                clear_resolved_unseen(case)
            s.add(Message(case_id=case.id, direction="outbound", author=name, body="", connector=ev.source,
                          external_id=ext, created_at=at))
            answered = case.waiting_since is None or at >= case.waiting_since
            waited = round((at - case.waiting_since).total_seconds() / 60, 1) if case.waiting_since and answered else None
            if answered:  # this reply answers what the customer was waiting on
                case.waiting_since = None
                case.needs_attention = False
                for d in s.scalars(select(Draft).where(Draft.case_id == case.id, Draft.status == "pending",
                                                       Draft.kind.in_(CUSTOMER_FACING_KINDS))):
                    d.status = "superseded"
                    superseded.append(d.id)
                    if (d.meta or {}).get("helpdesk_draft"):  # it also waited in the helpdesk (features.helpdesk_drafts)
                        d.meta = {**d.meta, "helpdesk_outcome": "sent"}
                for job in s.scalars(select(ScheduledJob).where(ScheduledJob.case_id == case.id, ScheduledJob.status == "pending")):
                    if job.kind in ("followup_1", "followup_2", "auto_close"):
                        job.status = "cancelled"  # the teammate who answered owns what happens next
        self.db.audit(self.org_id, ev.source, "case.replied_in_helpdesk", case_id, event_id=ev.event_id, by=person or name,
                      name=name, at=at.isoformat(), waited_min=waited, drafts_set_aside=superseded)
        return IngestResult(event_id=ev.event_id, case_id=case_id)

    async def _on_note(self, ev: InboundEvent) -> IngestResult:
        """An internal note in the helpdesk (issue #87), kept on the case as an internal message with its text, at the
        helpdesk's own time, so the model and reviewers see what a dashboard form said (the site, the plan). A note is
        never the customer speaking and never the team's reply: it doesn't open, reopen or wake a case, and leaves the
        customer's wait alone. A "Technical Experience:" line (or the product's own field) is kept on the case and,
        with features.customer_technical_level, becomes a suggestion for a person to confirm."""
        from . import technical_level

        p = ev.payload
        ext = str(p.get("external_message_id") or "").strip() or None
        body = str(p.get("body") or "").strip()
        by = p.get("by") if isinstance(p.get("by"), dict) else {}
        suggested: str | None = None
        with self.db.session() as s:
            case = self._helpdesk_case(s, ev)
            if case is None:
                return self._without_case(s, ev)
            if not body:
                return IngestResult(event_id=ev.event_id, case_id=case.id)
            case_id = case.id
            if ext and s.scalars(select(Message.id).where(Message.case_id == case.id, Message.external_id == ext)).first():
                return IngestResult(event_id=ev.event_id, case_id=case_id)  # recorded by an earlier poll or sync
            written = min(parse_time(p.get("at")) or now(), now())
            s.add(Message(case_id=case.id, direction="internal", author=(by.get("name") or by.get("email") or "helpdesk note")[:200],
                          body=body, connector=ev.source, external_id=ext, created_at=written))
            product = s.get(Product, case.product_id) if case.product_id else None
            label = str(((product.settings if product else None) or {}).get("technical_level_label") or "")
            answer = technical_level.stated_on_form(body, label)
            # The first note's answer stands. It is the customer's own words: redacted, and marked as data for the model.
            if answer and case.kind == "customer" and technical_level.STATED not in (case.meta or {}):
                answer = redact(answer)
                case.meta = {**(case.meta or {}), technical_level.STATED: {
                    "answer": answer, "level": technical_level.level_from_form(answer), "untrusted": True}}
                customer = s.get(Customer, case.customer_id) if case.customer_id else None
                if customer is not None and self.config.feature(technical_level.FEATURE):
                    suggested = technical_level.suggest_from_form(customer, answer, actor=ev.source, case_id=case_id)
                    customer_id = customer.id
        self.db.audit(self.org_id, ev.source, "case.note_from_helpdesk", case_id, event_id=ev.event_id, external_id=ext,
                      by=by.get("name") or by.get("email"))
        if suggested:
            self.db.audit(self.org_id, ev.source, "customer.technical_level_suggested", case_id, customer_id=customer_id,
                          level=suggested, reason="from the helpdesk form")
        return IngestResult(event_id=ev.event_id, case_id=case_id)

    def _works_owner(self, source: str, who: Any) -> bool:
        """Whether the connection works tickets of the owner a status report names (its `assignees` setting); False
        when the report doesn't say who it is."""
        conn = self.dispatcher.connectors.get(source) if getattr(self.dispatcher, "connectors", None) is not None else None
        if conn is None or not hasattr(conn, "takes"):
            return False
        ext = str(who.get("external_user_id") or "") if isinstance(who, dict) else None
        owner = -1 if who is None else int(ext) if ext and re.fullmatch(r"-?\d+", ext) else None  # -1: nobody's
        return owner is not None and bool(conn.takes(owner))

    async def _on_status(self, ev: InboundEvent) -> IngestResult:
        """The helpdesk changed the conversation's status, owner or number. The helpdesk is the record (D1): closed there
        is closed here, its assignee is the case's owner when Athena knows that person."""
        p = ev.payload
        status = str(p.get("status") or "").strip().lower()
        identity = getattr(self.dispatcher, "identity", None)
        assignee_known = "assignee" in p
        assignee = person_for(self.db, identity, ev.source, p["assignee"]) if isinstance(p.get("assignee"), dict) else None
        changes: dict[str, Any] = {}
        with self.db.session() as s:
            case = self._helpdesk_case(s, ev)
            if case is None:
                return IngestResult(event_id=ev.event_id)
            case_id = case.id
            if p.get("number") not in (None, "") and case.external_number != str(p["number"]):
                case.external_number = changes["number"] = str(p["number"])[:40]
            target = status_after(case.status, status)
            mark = (case.meta or {}).get(BROUGHT_IN)
            waits = parse_time(p.get("waiting_since"))
            untimed = "waiting_since" not in p  # a wait whose message has no readable time (status_event's keep_untimed)
            mark_at = parse_time(mark.get("at")) if isinstance(mark, dict) else None
            # Issue #180: the customer still waits from before the bring-in and hasn't written since. FreeScout's time
            # for that wait can be later than the mark when its clock runs ahead of Athena's; it is the same wait. A
            # later check or poll keeps it; the bring-in's own passes settle the wait and the mark themselves.
            old_wait = isinstance(mark, dict) and mark_at is not None and not mark.get(WROTE_AFTER) and not p.get("bring_in") \
                and case.waiting_since is not None and case.waiting_since <= mark_at
            # Held for an owner the connection leaves out (below): the same wait from before, only cleared for now.
            held_before = isinstance(mark, dict) and bool(mark.get(HELD)) and not mark.get(WROTE_AFTER) and not p.get("bring_in") \
                and case.waiting_since is None
            if target == "awaiting_customer" and (waits is not None or untimed) and isinstance(mark, dict) \
                    and (waits is None or mark_at is None or waits <= mark_at or old_wait or held_before):
                # A ticket brought in (issue #180) that the helpdesk keeps as pending while the customer still waits
                # from before: the customer spoke last, so the team owes the answer, as the bring-in decided. A wait
                # that began after the bring-in is an ordinary one: pending means what it always does.
                target = None
            if target == "closed":
                # The helpdesk is the record, and a person closed it there (closing.py: a helpdesk close is a person's).
                closing.close(case, actor=f"{closing.HELPDESK}{ev.source}", identity=None, at=parse_time(p.get("closed_at")) or now())
                changes["status"] = "closed"
                case.waiting_since, case.needs_attention = None, False
                for d in s.scalars(select(Draft).where(Draft.case_id == case.id, Draft.status == "pending",
                                                       Draft.kind.in_(CUSTOMER_FACING_KINDS))):
                    d.status = "superseded"
                for job in s.scalars(select(ScheduledJob).where(ScheduledJob.case_id == case.id, ScheduledJob.status == "pending")):
                    job.status = "cancelled"
            elif target == "investigating":
                case.status, case.resolved_at, case.closed_at = "investigating", None, None
                changes["status"] = "investigating"
            elif target is not None:
                case.status = changes["status"] = target
            # Issue #180: a case the bring-in left to an owner the connection leaves out had its wait cleared then
            # (HELD). The customer still waits from before for someone else: a later check or poll gives it no wait
            # again, whatever either clock says, until the customer writes, the bring-in finishes the case, or the
            # ticket is with someone the connection works again. That last one is read here, from any check or poll,
            # so a case the bring-in has nothing left to finish for (the ticket was closed in between, or the flag
            # is off) isn't stuck off the queue.
            # A case resolved or closed here stays held: it comes back when the ticket opens again (active reopens it above).
            back = isinstance(mark, dict) and bool(mark.get(HELD)) and assignee_known and case.status not in ("closed", "resolved") \
                and self._works_owner(ev.source, p.get("assignee"))
            if back:
                mark = {k: v for k, v in mark.items() if k != HELD}
                case.meta = {**(case.meta or {}), BROUGHT_IN: mark}
                changes["held_for_owner"] = False
            held = isinstance(mark, dict) and bool(mark.get(HELD)) and not mark.get(WROTE_AFTER) and not p.get("bring_in") \
                and case.waiting_since is None
            if back and "waiting_since" not in p and case.status not in ("awaiting_customer", "resolved") and mark_at:
                case.waiting_since = mark_at  # the customer's message has no time: it was there before the bring-in
                changes["waiting_since"] = mark_at.isoformat()
            if "waiting_since" in p and case.status != "closed" and not held:
                waiting = parse_time(p.get("waiting_since"))
                if old_wait and waiting is not None and mark_at is not None and waiting > mark_at:
                    waiting = case.waiting_since  # the wait from before the bring-in stays, as intake kept it
                if back and waiting is not None and mark_at is not None and not mark.get(WROTE_AFTER) and waiting > mark_at:
                    waiting = mark_at  # the same wait from before, dated by a helpdesk clock running ahead of Athena's
                if waiting != case.waiting_since:
                    case.waiting_since = waiting
                    changes["waiting_since"] = waiting.isoformat() if waiting else None
            if back and case.waiting_since is not None and case.status not in ("awaiting_customer", "resolved"):
                case.needs_attention = True  # back on the queue: it came off only because the ticket was someone else's
            if "drafting_by" in p and (case.meta or {}).get("helpdesk_draft_by") != p.get("drafting_by"):
                # someone is writing a reply in the helpdesk (only that they are, never the text): SLA nudges hold off
                case.meta = {**(case.meta or {}), "helpdesk_draft_by": p.get("drafting_by")}
                changes["drafting_by"] = p.get("drafting_by")
            if assignee is not None and case.assignee != assignee:
                case.assignee = changes["assignee"] = assignee
            elif assignee_known and p.get("assignee") is None and case.assignee is not None:
                case.assignee = None  # unassigned in the helpdesk
                changes["assignee"] = None
            if changes:
                case.last_activity_at = now()
        if changes:
            self.db.audit(self.org_id, ev.source, "case.status_from_helpdesk", case_id, event_id=ev.event_id, **changes)
        return IngestResult(event_id=ev.event_id, case_id=case_id)

    async def _on_generic(self, ev: InboundEvent) -> IngestResult:
        p = ev.payload
        return self._internal_case(ev, kind="internal", title=p.get("title") or ev.event_type,
                                   body=p.get("body") or str(p), thread_ref=p.get("thread_ref"))

    def _internal_case(self, ev: InboundEvent, *, kind: str, title: str, body: str,
                       thread_ref: str | None, connector: str | None = None) -> IngestResult:
        with self.db.session() as s:
            case = None
            if thread_ref:
                case = s.scalars(select(Case).where(Case.org_id == self.org_id, Case.kind == kind, Case.thread_ref == thread_ref,
                                                    Case.status.in_(OPEN_STATUSES))).first()
            if (seen := self._recorded(s, ev, ev.event_id, case, thread_ref)) is not None:
                return IngestResult(event_id=ev.event_id, case_id=seen, recorded_before=True)  # a second run of the same event
            created = case is None
            if created:
                case = Case(org_id=self.org_id, kind=kind, title=title[:480], status="new", source=ev.source,
                            connector=connector or ev.source, thread_ref=thread_ref)
                # A product the source knows (a watched page's product): the case belongs to it, so the people who
                # work that product see it (round 10; before, these cases had no product).
                pid = ev.payload.get("product_id")
                if not pid:  # else the product the connector itself is attached to (a FlyWP forum feed)
                    from .db_connectors import ConnectorRecord

                    pid = s.scalars(select(ConnectorRecord.product_id).where(
                        ConnectorRecord.name.in_({case.connector, ev.source}), ConnectorRecord.product_id.is_not(None))).first()
                if pid and (owner := s.get(Product, str(pid))) is not None:
                    case.product_id, case.product = owner.id, owner.name
                s.add(case)
                s.flush()
            s.add(Message(case_id=case.id, direction="inbound", author=ev.source, body=body, connector=ev.source,
                          external_id=ev.event_id))
            case.needs_attention, case.last_activity_at = True, now()
            case_id = case.id
        self.db.audit(self.org_id, ev.source, f"{kind}.received", case_id, event_id=ev.event_id)
        return IngestResult(event_id=ev.event_id, case_id=case_id, created=created)
