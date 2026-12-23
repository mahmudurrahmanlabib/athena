"""Drafts, approvals, and idempotent delivery. The only path by which anything leaves Athena."""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError

from . import routines, ticket_changes
from .connectors.base import ConnectorSet, Delivery, DeliveryUnknown, SendRefused
from .db import Approval, AuditEvent, Case, Customer, Database, Draft, Message, Outbound, Product, now
from .db_inbound import has_reply_channel
from .db_notices import Notice
from .evidence import as_list
from .helpdesk import ATHENA, freescout_user_id, team_answered
from .identity import ConfigIdentityProvider, IdentityProvider
from .policy import Level, Policy
from .redact import forget_known
from .scope import Scope, scope_for

if TYPE_CHECKING:
    from .config import Config

log = logging.getLogger("athena.dispatch")

CUSTOMER_KINDS = ("reply", "info_request", "followup", "resolution", "ack", "holding", "community_reply", "survey")
# Customer messages that answer what the customer is waiting on (round 10, helpdesk.py): sending one ends the wait, and
# one is never sent once a teammate has answered in the helpdesk. An acknowledgment or a survey answers nothing.
ANSWER_KINDS = ("reply", "info_request", "resolution", "community_reply")
# Customer messages that hold the customer without answering them: the wait and its clocks go on (round 10 D11, holding.py).
HOLDING_KINDS = ("ack", "holding")
UNSURE = "an earlier message on this case may or may not have reached the customer, so the next one needs a person"
AUTO_SEND = "auto_send"  # approvals.via when Athena approved for a person who let it (autosend.py): nobody read the reply
# Customer messages that are meant for a closed case (a review invite goes out when a case closes).
AFTER_CLOSE_KINDS = ("review_invite",)
# features.recheck_approvals: a draft withdrawn by a check, a dismissal, a resolve or a close keeps status "superseded"
# (every send path already refuses it) and carries this meta key: who or what withdrew it, when, why (recheck.py).
WITHDRAWN = "withdrawn"
AWAITING_KINDS = ("reply", "info_request", "resolution", "community_reply")  # a case shows "Draft waiting" while one of these waits
# What a team notice is about, so chat connectors can route it and DMs can filter it (notify_team(kind=...)).
NOTICE_KINDS = (
    "approval",          # a draft waits for a reviewer
    "delivery_failed",   # an approved send failed
    "delivery_unknown",  # a send never confirmed
    "new_message",       # a customer opened a ticket or chat, or wrote again after our reply (proactive.new_message_alerts)
    "sla_risk",          # first response is late
    "stalled",           # no activity for stall_hours
    "dev_overdue",       # an engineering update is overdue
    "reminder",          # a reminder Athena scheduled
    "agent_offline",     # no model access
    "agent_failed",      # runs on a case keep failing, or the model declined
    "briefing",          # the daily briefing
    "handoff",           # someone's end-of-shift handoff note
    "notice",            # anything Athena chose to tell the team (the notify_team tool)
    "security",          # an advisory affects a product (techwatch)
    "tech_digest",       # the daily tech digest for a product (techwatch)
    "product_report",    # the weekly product health report (techwatch)
    "csat_low",          # a customer rated a resolved case low: a recovery task for the lead (feedback)
    "voc",               # the weekly voice-of-the-customer report for a product (feedback)
    "review_prompt",     # a review invite is drafted for an engineer to approve (feedback)
    "risk_flag",         # a case was flagged VIP, at risk, refund, angry or legal (riskflags)
    "weekly_digest",     # the weekly adoption numbers, when no Admin can be told in a DM (adoption.py)
    "ready_to_close",    # follow-ups done, the customer is quiet: a person closes it (closing.py); chat bots add a Close button
    "page",              # an L5 page nobody acknowledged: the whole team is told (connectors/pager.py)
    "ops_alert",         # cost over budget, Jev down, queue late, page not acknowledged (observability.py)
    "eval_report",       # a replay report waiting for a person's approval (evals.py)
    "shift_start",       # a case that waited while nobody was on shift, shown to whoever comes on (offhours.py)
    "community",         # a new public post, question, reply or review (forum feeds, marketplaces like AppSumo)
    "incident",          # a monitor went down or came back up (Uptime Kuma, Alertmanager, a marketplace that can't be read)
    "backup_failed",     # a scheduled backup failed or was missed (backups.py)
)
IN_FLIGHT_GRACE = timedelta(minutes=10)
# The team notice outbox (db_notices.py). A channel that failed CIRCUIT_AFTER times in a row isn't tried with every new
# notice (its circuit is open): new notices wait for its next try, which backs off up to an hour.
NOTIFY_HEALTH_NS = "notify_health"
CIRCUIT_AFTER = 5
NOTICE_CLAIM = timedelta(minutes=10)  # a notice being tried isn't tried again before this, so it is never sent twice
NOTICE_KEEP = timedelta(hours=24)  # an undelivered alert older than this is dropped, not sent late
APPROVAL_NOTICE_KEEP = timedelta(hours=72)  # an approval request is worth more, while its draft still waits
NOTICE_HISTORY = timedelta(days=7)


class DispatchError(Exception):
    pass


class HelpdeskUnchecked(DispatchError):
    """The helpdesk couldn't say whether a teammate already answered. Nothing was sent."""


HASH_PREFIX = 16  # what chat buttons and typed commands carry: Telegram allows 64 bytes of button data


def short_hash(draft_hash: str | None) -> str:
    return (draft_hash or "")[:HASH_PREFIX]


def hash_matches(shown: str | None, draft_hash: str | None) -> bool:
    """The hash a reviewer was shown, whole or its first HASH_PREFIX characters, against the draft's current one."""
    shown = (shown or "").strip().lower()
    return bool(draft_hash) and len(shown) >= HASH_PREFIX and draft_hash.startswith(shown)


def content_hash(*, body: str, subject: str | None, connector: str | None, destination: str | None,
                 action: dict[str, Any] | None, ticket: dict[str, Any] | None = None) -> str:
    fields = {"body": body, "subject": subject, "connector": connector, "destination": destination, "action": action}
    if ticket:  # issue 178: closing the ticket or changing its tags is part of what a reviewer approves; absent, hashes stay as before
        fields["ticket"] = ticket
    blob = json.dumps(fields, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()


NO_CHANNEL = "this case came from a webhook and has no reply channel, so nothing can be sent to the customer from it"


FIRST = "first"  # an acknowledgment's meta.stage: the first reply in someone's name (first_reply.py)


def on_hold(draft: Draft) -> bool:
    """What goes to a customer by itself while nobody is on shift: the holding reply, or the acknowledgment in its place."""
    return draft.kind == "holding" or (draft.kind == "ack" and (draft.meta or {}).get("stage") == "held")


class Dispatcher:
    def __init__(self, db: Database, config: Config, policy: Policy, connectors: ConnectorSet,
                 identity: IdentityProvider | None = None):
        self.db = db
        self.config = config
        self.identity = identity or ConfigIdentityProvider(config)
        self.policy = policy
        self.connectors = connectors
        self.org_id = config.organization_id
        self.action_executor: Callable[[dict[str, Any], Draft], Awaitable[str]] | None = None
        # (kind, product_id, default level) -> the level a new draft gets (automation.levels: per-product overrides)
        self.level_for: Callable[[str, str | None, int], int] | None = None
        # Who an automatic send is recorded as (offhours.py: athena:auto while nobody is on shift); None: the policy
        self.auto_actor: Callable[[Draft], str | None] | None = None
        self.send_guards: list[Callable[[Draft], None]] = []  # each may raise DispatchError right before a send (holding.py)
        self.on_sent: list[Callable[[Draft], Awaitable[None]]] = []
        self.on_review: list[Callable[[Draft], Awaitable[Any]]] = []  # a draft went to reviewers (autosend.py)
        self.on_reject: list[Callable[[Draft, str, str], Awaitable[Any]]] = []  # (draft, person, reason): evals.py
        # Runs before reviewers are told about a draft (the claim check, verification.py). A failure never holds it back.
        # A hook returns True when it waited on something, so the draft has to be read again.
        self.before_review: list[Callable[[Draft], Awaitable[Any]]] = []
        self._closed_refusal: dict[str, int] = {}  # draft id -> revision execute refused because its case closed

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
            if self.level_for is not None and case is not None:
                required_level = self.level_for(kind, case.product_id, int(required_level))
                if (meta or {}).get("needs_person"):  # whoever drafted it knows why a person must look (issues.py)
                    required_level = max(int(required_level), int(Level.CUSTOMER))
            if case is not None and (kind in CUSTOMER_KINDS or kind in AFTER_CLOSE_KINDS):
                connector = connector or case.connector
                destination = destination or (case.meta or {}).get("destination") or (
                    case.thread_ref if has_reply_channel(case.thread_ref, case.meta) else None)
            thread_key = thread_key or f"{case_id or incident_id or 'org'}:{kind}"
            if kind == "action" and case is not None:  # a check later asks whether the case moved on since (recheck.py)
                meta = {**(meta or {}), "case_status": case.status}
            previous = s.scalars(select(Draft).where(Draft.thread_key == thread_key, Draft.status == "pending")).all()
            for p in previous:
                p.status = "superseded"
            revision = (s.scalar(select(func.max(Draft.revision)).where(Draft.thread_key == thread_key)) or 0) + 1
            draft = Draft(
                case_id=case_id, incident_id=incident_id, thread_key=thread_key, kind=kind, revision=revision,
                connector=connector, destination=destination, subject=subject, body=body,
                internal_summary=internal_summary, evidence=as_list(evidence), confidence=confidence, action=action,
                required_level=int(required_level), meta=meta or {}, created_by=created_by,
                content_hash=content_hash(body=body, subject=subject, connector=connector, destination=destination, action=action,
                                          ticket=(meta or {}).get("ticket")),
            )
            s.add(draft)
            if case is not None:
                case.last_activity_at = now()
                if kind in AWAITING_KINDS and case.status not in ("resolved", "closed"):
                    case.meta = {**(case.meta or {}), "awaiting_approval": True}
        self.db.audit(self.org_id, created_by, "draft.created", case_id, draft_id=draft.id, kind=kind,
                      revision=draft.revision, level=draft.required_level,
                      **({"ticket": (meta or {})["ticket"]} if (meta or {}).get("ticket") else {}))  # issue 178: who asked to close or tag
        return draft

    async def submit(self, draft: Draft) -> Draft:
        """Auto-execute what policy allows; route the rest to reviewers. A draft that changes its ticket (issue 178: a
        close, tags added or removed) always goes to a person, whatever the policy allows."""
        changes = ticket_changes.change_line(draft.meta)
        if changes and not self.policy.needs_human(draft.required_level):
            self.db.audit(self.org_id, "policy", "draft.held_for_person", draft.case_id, draft_id=draft.id,
                          reason="changes_ticket", detail=f"A reply that changes the ticket waits for a person: {changes}.")
        if not changes and not self.policy.needs_human(draft.required_level):
            try:
                actor = (self.auto_actor(draft) if self.auto_actor is not None else None) or "policy"
                await self.execute(draft.id, actor=actor, strict_helpdesk_check=on_hold(draft))
            except DispatchError as e:
                log.warning("auto-dispatch of %s failed: %s", draft.id, e)
        else:
            waited = False
            for check in self.before_review:
                try:
                    waited = bool(await check(draft)) or waited
                except Exception:
                    waited = True
                    log.exception("before_review hook failed for %s", draft.id)
            if waited:  # what a check stored (meta, a capped confidence) reaches the notice and auto-send
                draft = self.get(draft.id) or draft
                if draft.status != "pending":  # decided, edited or replaced while the check ran: nothing to review
                    log.info("draft %s is %s after its check; reviewers are not told", draft.id, draft.status)
                    return draft
            await self.notify_team(self._headline(draft), draft=self.describe(draft), kind="approval")
            scheduled = False
            for hook in self.on_review:  # auto-send may schedule it for the assignee (features.auto_send)
                try:
                    scheduled = bool(await hook(draft)) or scheduled
                except Exception:
                    log.exception("on_review hook failed for %s", draft.id)
            if not scheduled:  # a reply Athena is about to send itself must not also wait in the helpdesk
                await self.save_in_helpdesk(draft)
        return self.get(draft.id) or draft

    async def save_in_helpdesk(self, draft: Draft) -> str | None:
        """features.helpdesk_drafts (plan 025, a prototype; docs/build/HELPDESK-DRAFTS.md): a reply waiting for review
        is also saved as a draft in its FreeScout ticket, written as the ticket's owner, so they can send it from there.
        Once per wait of the customer: FreeScout can't change or delete the draft, so a later revision stays in Athena.
        A failure is audited and never holds up the draft in Athena. Returns the FreeScout thread id, or None."""
        if not self.config.feature("helpdesk_drafts") or draft.kind not in ANSWER_KINDS or not draft.case_id:
            return None
        with self.db.session() as s:
            case = s.get(Case, draft.case_id)
            conn = self.connectors.get(case.connector) if case is not None else None
            if case is None or conn is None or getattr(conn, "type", None) != "freescout" or not case.assignee or not case.thread_ref:
                return None
            if not has_reply_channel(case.thread_ref, case.meta):
                return None
            if case.status == "closed":
                return None  # closed in the helpdesk: a draft there could reopen it or sit unseen
            wait = (case.waiting_since or case.last_inbound_at or case.created_at).isoformat()
            if ((case.meta or {}).get("helpdesk_draft") or {}).get("wait") == wait:
                return None  # one was saved (or is being saved) for this wait already
            owner, thread_ref, connector = case.assignee, case.thread_ref, case.connector
        user = freescout_user_id(self.db, connector or "", owner)
        if user is None or not str(user).isdigit():
            self.db.audit(self.org_id, "athena", "draft.helpdesk_save_skipped", draft.case_id, draft_id=draft.id,
                          owner=owner, reason="the owner's FreeScout user isn't known")
            return None
        with self.db.session() as s:  # claimed before the call, so two drafts racing save one between them
            case = s.get(Case, draft.case_id)
            if case is None or ((case.meta or {}).get("helpdesk_draft") or {}).get("wait") == wait:
                return None
            case.meta = {**(case.meta or {}), "helpdesk_draft": {"wait": wait, "draft_id": draft.id, "thread": None}}
        try:
            thread = await conn.save_draft(thread_ref, draft.body, user=int(user))  # type: ignore[attr-defined]
            if not thread:
                raise DispatchError("FreeScout didn't say which thread it saved")
        except Exception as e:  # noqa: BLE001 - the draft in Athena carries on whatever the helpdesk did
            with self.db.session() as s:  # let a later draft for this wait try again
                case = s.get(Case, draft.case_id)
                if case is not None and ((case.meta or {}).get("helpdesk_draft") or {}).get("draft_id") == draft.id:
                    case.meta = {k: v for k, v in (case.meta or {}).items() if k != "helpdesk_draft"}
            self.db.audit(self.org_id, "athena", "draft.helpdesk_save_failed", draft.case_id, draft_id=draft.id,
                          owner=owner, error=f"{type(e).__name__}: {str(e)[:200]}")
            return None
        at = now().isoformat(timespec="seconds") + "Z"
        with self.db.session() as s:
            row = s.get(Draft, draft.id)
            if row is not None:
                row.meta = {**(row.meta or {}), "helpdesk_draft": {"thread": str(thread), "at": at}}
            case = s.get(Case, draft.case_id)
            if case is not None:
                case.meta = {**(case.meta or {}), "helpdesk_draft": {"wait": wait, "draft_id": draft.id, "thread": str(thread), "at": at}}
        self.db.audit(self.org_id, "athena", "draft.saved_in_helpdesk", draft.case_id, draft_id=draft.id, owner=owner,
                      fs_user=str(user), thread=str(thread), revision=draft.revision)
        return str(thread)

    async def acknowledge(self, case_id: str, *, stage: str = "new", act_as: str | None = None) -> Draft | None:
        """A templated acknowledgment (L2). `stage`: "new" (a case just opened, the old way), "late" (round 10, D11: the
        ticket reached its target and nobody has replied) or "still" (overdue: the short "still working on it" reply) or
        "held" (nobody is on shift and no holding reply passed its check: holding.py guards it like one).
        `act_as`: the person it is sent as (the case owner), when the helpdesk can send as them. Words in a person's name
        wait for a person's approval (L3); only the team-signed acknowledgment goes out on its own."""
        with self.db.session() as s:
            case = s.get(Case, case_id)
            if case is None:
                return None
            conn = self.connectors.get(case.connector)
            if conn is None or "deliver" not in conn.capabilities or not conn.auto_acknowledge:
                return None
            if not has_reply_channel(case.thread_ref, case.meta):
                return None  # a webhook's case has nowhere to send it
            if (case.meta or {}).get("inbound_endpoint"):
                return None  # a sender-posted case is never acknowledged on its own: the customer may not even know it exists
            customer = s.get(Customer, case.customer_id) if case.customer_id else None
            name = (customer.name or "").split(" ")[0] if customer and customer.name else "there"
            reference = f"#{case.external_number}" if case.external_number else case_id  # what the customer sees in mail
            # A product's own acknowledgment (approved during onboarding, PRD R5) wins over the policy default.
            product = s.get(Product, case.product_id) if case.product_id else None
            template = (product.settings or {}).get("acknowledgment_template") if product else None
            product_name = product.name if product else (case.product or "")
        if not routines.runs(self.db, "ack", case.product_id):
            return None  # switched off for this project (Routines page)
        sender = self.identity.get(act_as) if act_as else None
        fields = {"customer_name": name, "case_id": reference, "team_name": self.config.policy.team_name,
                  "product_name": product_name, "sender_name": (sender.name or sender.id) if sender is not None else self.config.policy.team_name}
        fallback = self.config.policy.still_working_template if stage == "still" else self.config.policy.acknowledgment_template
        try:
            body = (fallback if stage == "still" else (template or fallback)).format(**fields)
        except (KeyError, IndexError, ValueError):
            body = fallback.format(**fields)
        draft = self.create_draft(kind="ack", body=body, case_id=case_id, required_level=Level.CUSTOMER if act_as else Level.TEMPLATED,
                                  created_by="policy:auto_acknowledge",
                                  meta={"stage": stage, **({"act_as": act_as} if act_as else {})})
        return await self.submit(draft)

    def editable(self, draft_id: str, editor: str) -> Draft:
        """The draft `editor` may make a new revision of, or DispatchError saying why not. Runs before anything else
        about an edit (issue 178: checking a ticket change asks the helpdesk), so a person outside the draft's scope,
        or a draft past review, learns nothing more than "not found" or "only pending drafts"."""
        old = self.get(draft_id)
        if old is None:
            raise DispatchError("draft not found")
        # Who may see the draft comes first: a status or a kind is already something about it.
        person = self.identity.get(editor)
        if not self.policy.is_reviewer(person):
            raise DispatchError(f"'{editor}' is not a reviewer")
        with self.db.session() as s:
            if self._out_of_scope(s, old, person):
                raise DispatchError("draft not found")
        if old.status != "pending":
            raise DispatchError("only pending drafts can be edited")
        if old.kind == "no_reply":  # approving closes without sending, so an edited body would be lost
            raise DispatchError("a proposal to close without a reply can't be edited; approve or reject it")
        if str((old.action or {}).get("tool") or "").startswith("browser_"):  # the text says what will happen; it doesn't decide it
            raise DispatchError("a step in the browser can't be edited: the change wouldn't reach the page. Approve or reject it")
        return old

    def edit(self, draft_id: str, *, body: str, editor: str, subject: str | None = None,
             ticket: tuple[dict[str, Any], list[str]] | None = None) -> Draft:
        """A reviewer's new revision. `ticket`: the ticket change and its notes, already checked (ticket_changes.check);
        None keeps the old revision's."""
        old = self.editable(draft_id, editor)
        # A claim check (verification.py) is of one revision's words: the edit says it wasn't checked, not the old result.
        meta = {k: v for k, v in (old.meta or {}).items() if k != "verification"}
        if ticket is not None:
            meta = {k: v for k, v in meta.items() if k not in ("ticket", "ticket_notes")}
            meta.update({k: v for k, v in (("ticket", ticket[0]), ("ticket_notes", ticket[1])) if v})
            if ticket[0].get("close"):
                meta["needs_person"] = True  # a reply that closes the ticket is always a person's call
        checked = isinstance((old.meta or {}).get("verification"), dict)
        draft = self.create_draft(
            kind=old.kind, body=body, case_id=old.case_id, incident_id=old.incident_id, connector=old.connector,
            destination=old.destination, subject=subject if subject is not None else old.subject,
            internal_summary=old.internal_summary, evidence=old.evidence, confidence=old.confidence,
            required_level=old.required_level, action=old.action, meta={**meta, "edited_from": old.id},
            created_by=editor, thread_key=old.thread_key,
        )
        if checked:
            with self.db.session() as s:
                row = s.get(Draft, draft.id)
                row.meta = {**(row.meta or {}), "verification": {"revision": row.revision, "status": "not_verified",
                                                                 "reason": "edited", "at": now().isoformat(timespec="seconds") + "Z"}}
            draft = self.get(draft.id) or draft
        return draft

    # ----- decisions --------------------------------------------------------------

    def _check_channel(self, s: Any, d: Draft) -> None:
        """A case a custom webhook endpoint made has no conversation to answer in: refuse to send, before anything is approved or posted."""
        if d.case_id and (d.kind in CUSTOMER_KINDS or d.kind in AFTER_CLOSE_KINDS):
            case = s.get(Case, d.case_id)
            if case is not None and not has_reply_channel(case.thread_ref, case.meta):
                raise DispatchError(NO_CHANNEL)

    async def approve(self, draft_id: str, approver: str, *, revision: int, content_hash: str,
                      via: str = "web", note: str = "", strict_helpdesk_check: bool = False) -> Draft:
        """Approve the revision and content the reviewer saw: both are required, so nobody approves whatever happens to be
        current. Chat buttons and typed commands carry the first HASH_PREFIX characters of the hash (`short_hash`).

        `strict_helpdesk_check` (auto-send): when the helpdesk can't say whether a teammate already answered, refuse
        and leave the draft pending for a person. Checked here first, before the draft is marked approved, so a refusal
        changes nothing. A person's own approval keeps the old behavior: the send goes ahead."""
        if strict_helpdesk_check and (who := await self._already_answered(draft_id, strict=True)) is not None:
            self._skip_answered(draft_id, approver, who)
        reviewer = self.identity.get(approver)
        with self.db.session() as s:
            d = s.get(Draft, draft_id)
            if d is None:
                raise DispatchError("draft not found")
            if reviewer is not None and self._out_of_scope(s, d, reviewer):
                self.db.audit(self.org_id, approver, "approval.denied", d.case_id, draft_id=d.id, reason="out of scope")
                raise DispatchError("draft not found")
            if not self.policy.can_approve(reviewer, d.required_level, self._product_of(s, d)):
                self.db.audit(self.org_id, approver, "approval.denied", d.case_id, draft_id=d.id, reason="not authorized")
                raise DispatchError(f"'{approver}' may not approve L{d.required_level} actions")
            if d.status != "pending":
                raise DispatchError(f"draft is {d.status}; nothing to approve")
            self._check_channel(s, d)
            if revision != d.revision or not hash_matches(content_hash, d.content_hash):
                raise DispatchError("stale approval: the draft changed since you reviewed it")
            if d.created_by == approver and d.required_level >= Level.RESTRICTED:
                raise DispatchError("restricted actions need a reviewer other than the author")
            if (hours := self._stale_action(s, d)) is not None:  # refused before anything is recorded: it stays pending
                self.db.audit(self.org_id, approver, "approval.refused_stale", d.case_id, draft_id=d.id, age_hours=hours, via=via)
                raise DispatchError(f"this action was proposed {hours:.0f} hours ago and may be out of date; nothing ran. "
                                    "Check it again, or ask Athena for a fresh one.")
            if via == AUTO_SEND and self.last_send_unsure(s, d):  # refused before anything is recorded: a person can still approve
                raise DispatchError(UNSURE)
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
            # Only a draft still pending at this revision is approved: a check or dismissal that withdrew it a moment
            # ago wins, and the approval above is rolled back with this error.
            if ready and s.execute(update(Draft).where(Draft.id == d.id, Draft.status == "pending", Draft.revision == d.revision)
                                   .values(status="approved").execution_options(synchronize_session=False)).rowcount != 1:
                raise DispatchError("the draft changed while you approved it; nothing was approved")
        self.db.audit(self.org_id, approver, "draft.approved", d.case_id, draft_id=d.id, revision=revision, via=via)
        if ready:
            await self.execute(draft_id, actor=approver, strict_helpdesk_check=strict_helpdesk_check)
        return self.get(draft_id) or d

    def _stale_action(self, s: Any, d: Draft) -> float | None:
        """features.recheck_approvals: an action draft older than recheck.action_max_age_hours, in hours; else None.
        The age runs from the first revision, so editing an old action doesn't make it fresh."""
        if d.kind != "action" or not self.config.feature("recheck_approvals"):
            return None
        first, seen = d.created_at, {d.id}
        parent = (d.meta or {}).get("edited_from")
        while parent and parent not in seen and len(seen) < 50:
            seen.add(parent)
            row = s.get(Draft, parent)
            if row is None:
                break
            first = min(first, row.created_at)
            parent = (row.meta or {}).get("edited_from")
        hours = (now() - first).total_seconds() / 3600
        return hours if hours > float(self.config.recheck.action_max_age_hours) else None

    def withdraw_in(self, s: Any, d: Draft, *, actor: str, code: str, reason: str, via: str, dismissed: bool = False,
                    statuses: tuple[str, ...] = ("pending",)) -> dict[str, Any] | None:
        """Withdraw one draft inside session `s`: status "superseded", the record in its meta, a note on its case. Only
        while it is still in `statuses` at the revision read, so a draft approved or replaced a moment ago is left
        alone. Returns the record, or None when nothing changed. The caller audits after the commit (`audit_withdrawn`).
        Nothing is deleted, sent or approved here."""
        if d.status not in statuses:
            return None
        record = {"by": actor, "code": code, "reason": reason[:500], "via": via, "dismissed": dismissed, "from": d.status,
                  "at": now().isoformat(timespec="seconds") + "Z"}
        done = s.execute(update(Draft).where(Draft.id == d.id, Draft.status == d.status, Draft.revision == d.revision)
                         .values(status="superseded", meta={**(d.meta or {}), WITHDRAWN: record})
                         .execution_options(synchronize_session=False)).rowcount
        if done != 1:
            return None
        if d.case_id:
            self._still_awaiting(s, d.case_id)
            word = "Dismissed" if dismissed else "Withdrew"
            s.add(Message(case_id=d.case_id, direction="internal", author=actor,
                          body=f"{word} draft {d.id} r{d.revision} ({d.kind}): {reason[:500]}. Nothing was sent."))
        return {**record, "draft_id": d.id, "case_id": d.case_id, "kind": d.kind, "revision": d.revision}

    @staticmethod
    def _still_awaiting(s: Any, case_id: str) -> None:
        """A withdrawal can take a case's last waiting customer draft: then "Draft waiting" (the awaiting_approval mark)
        comes off, so the inbox stops showing it and the next run isn't told a draft waits. Nothing else changes."""
        case = s.get(Case, case_id)
        if case is None or not (case.meta or {}).get("awaiting_approval"):
            return
        waiting = s.scalars(select(Draft.id).where(Draft.case_id == case_id, Draft.status == "pending",
                                                   Draft.kind.in_(AWAITING_KINDS)).limit(1)).first()
        if waiting is None:
            case.meta = {k: v for k, v in (case.meta or {}).items() if k != "awaiting_approval"}

    def audit_withdrawn(self, done: dict[str, Any]) -> None:
        """One audit entry per withdrawn or dismissed draft."""
        self.db.audit(self.org_id, done["by"], "draft.dismissed" if done["dismissed"] else "draft.withdrawn", done["case_id"],
                      draft_id=done["draft_id"], kind=done["kind"], revision=done["revision"], code=done["code"],
                      reason=done["reason"], via=done["via"], was=done["from"])

    def withdraw(self, draft_id: str, *, actor: str, code: str, reason: str, via: str, dismissed: bool = False,
                 statuses: tuple[str, ...] = ("pending",), revision: int | None = None) -> dict[str, Any] | None:
        """`withdraw_in` in a session of its own, audited. `revision`: only that revision (what the caller checked)."""
        with self.db.session() as s:
            d = s.get(Draft, draft_id)
            if d is None or (revision is not None and d.revision != revision):
                return None
            done = self.withdraw_in(s, d, actor=actor, code=code, reason=reason, via=via, dismissed=dismissed, statuses=statuses)
        if done is not None:
            self.audit_withdrawn(done)
        return done

    def may_approve(self, draft_id: str, approver: str, *, audit_scope: bool = False) -> None:
        """Raise unless this person could approve this draft now: a reviewer, the case in their scope, the level within
        their cap. For callers that change a draft (a new revision) before approving it, so a refusal changes nothing.
        `audit_scope`: a draft out of their scope is audited as approve audits it (`/approve` on a note reply, which
        stops here instead of reaching approve)."""
        person = self.identity.get(approver)
        with self.db.session() as s:
            d = s.get(Draft, draft_id)
            if d is not None and person is not None and self._out_of_scope(s, d, person):
                if audit_scope:
                    self.db.audit(self.org_id, approver, "approval.denied", d.case_id, draft_id=d.id, reason="out of scope")
                raise DispatchError("draft not found")
            if d is None:
                raise DispatchError("draft not found")
            if not self.policy.can_approve(person, d.required_level, self._product_of(s, d)):  # is a reviewer, within their cap
                self.db.audit(self.org_id, approver, "approval.denied", d.case_id, draft_id=d.id, reason="not authorized")
                raise DispatchError("you can't approve this draft")

    async def reject(self, draft_id: str, approver: str, *, note: str = "", via: str = "web") -> Draft:
        person = self.identity.get(approver)
        if not self.policy.is_reviewer(person):
            raise DispatchError(f"'{approver}' is not a reviewer")
        with self.db.session() as s:
            d = s.get(Draft, draft_id)
            if d is not None and self._out_of_scope(s, d, person):
                raise DispatchError("draft not found")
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
        for hook in self.on_reject:
            try:
                await hook(d, approver, note)
            except Exception:  # a hook failing must never undo or hide a person's reject
                log.exception("a reject hook failed on draft %s", d.id)
        return d

    # ----- delivery ---------------------------------------------------------------

    async def _already_answered(self, draft_id: str, *, strict: bool = False) -> str | None:
        """Round 10: has a teammate answered in the helpdesk since this draft was written? Checked in Athena's record
        (replies the connector already reported) and, when the connector can, in the helpdesk itself right now, since
        the last poll may be a minute old. Returns who answered, or None. `strict`: when the helpdesk doesn't answer,
        raise instead of letting the send go ahead (auto-send, where no person is looking, and a connector that asks for
        it: must_confirm_unanswered)."""
        with self.db.session() as s:
            d = s.get(Draft, draft_id)
            if d is None or not (d.kind in ANSWER_KINDS or on_hold(d) or (d.meta or {}).get("stage") == FIRST) or not d.case_id:
                return None
            case = s.get(Case, d.case_id)
            if case is None or not has_reply_channel(case.thread_ref, case.meta):
                return None  # a webhook's case has no conversation to ask about (execute refuses it next)
            if (seen := team_answered(s, case.id, d.created_at)) is not None:
                return seen.author or "a teammate"
            thread_ref, connector_name, created = case.thread_ref, d.connector, d.created_at
            own = {str(r) for r in s.scalars(select(Outbound.provider_ref).join(Draft, Draft.id == Outbound.draft_id).where(
                Draft.case_id == case.id, Outbound.provider_ref.is_not(None)))}
        conn = self.connectors.get(connector_name) if connector_name else None
        strict = strict or getattr(conn, "must_confirm_unanswered", False)
        check = getattr(conn, "answered_since", None)
        if check is None and strict:  # a live chat: a person who approves may send beside a teammate, Athena alone may not
            check = getattr(conn, "replied_since", None)
        if not thread_ref or check is None:
            return None
        try:
            return await check(thread_ref, created, own)
        except Exception as e:  # noqa: BLE001 - the helpdesk didn't answer; a person's send goes ahead as it always did
            log.warning("could not check %s for a newer reply before sending draft %s", connector_name, draft_id, exc_info=True)
            if strict:
                raise HelpdeskUnchecked("couldn't confirm nobody answered in the helpdesk; left for a person") from e
            return None

    def _skip_answered(self, draft_id: str, actor: str, who: str) -> None:
        """A teammate answered in the helpdesk: the draft is superseded, never sent. Always raises."""
        done = None
        with self.db.session() as s:
            d = s.get(Draft, draft_id)
            if d is not None and self.config.feature("recheck_approvals"):  # recorded where people read it (recheck.py)
                done = self.withdraw_in(s, d, actor=actor, code="answered", reason=f"{who} already answered this in the helpdesk",
                                        via="send", statuses=("pending", "approved"))
            elif d is not None and d.status in ("pending", "approved"):
                d.status = "superseded"
            case_id = d.case_id if d is not None else None
        self.db.audit(self.org_id, actor, "dispatch.skipped_already_answered", case_id, draft_id=draft_id, by=who)
        if done is not None:
            self.audit_withdrawn(done)
        raise DispatchError(f"{who} already answered this in the helpdesk, so this draft was not sent")

    async def execute(self, draft_id: str, *, actor: str = "athena", strict_helpdesk_check: bool = False) -> Outbound:
        try:
            return await self._execute(draft_id, actor=actor, strict_helpdesk_check=strict_helpdesk_check)
        except DispatchError:
            # features.recheck_approvals: an approved draft refused because its case closed is withdrawn with that
            # reason, not left "approved" and unsent. Only that revision, only while it is still approved.
            if (closed := self._closed_refusal.pop(draft_id, None)) is not None:
                self.withdraw(draft_id, actor=actor, code="case_closed", via="send", statuses=("approved",), revision=closed,
                              reason="the case was closed before it could be sent")
            raise

    async def _execute(self, draft_id: str, *, actor: str, strict_helpdesk_check: bool) -> Outbound:
        try:
            who = await self._already_answered(draft_id, strict=strict_helpdesk_check)
        except HelpdeskUnchecked as e:
            d = self.get(draft_id)
            conn = self.connectors.get(d.connector) if d is not None else None
            if d is not None and d.status == "approved" and getattr(conn, "must_confirm_unanswered", False):
                self._refused(draft_id, None, actor, str(e))  # back to review, not left "approved" and unsent
            raise
        if who is not None:
            self._skip_answered(draft_id, actor, who)
        with self.db.session() as s:
            d = s.get(Draft, draft_id)
            if d is None:
                raise DispatchError("draft not found")
            if d.status in ("rejected", "superseded"):
                raise DispatchError(f"draft is {d.status}")
            self._verify_authorization(s, d)
            self._check_channel(s, d)
            for guard in self.send_guards:
                guard(d)
            case = s.get(Case, d.case_id) if d.case_id else None
            if case is not None and case.status == "closed" and d.kind in CUSTOMER_KINDS:
                if d.status == "approved" and self.config.feature("recheck_approvals"):
                    self._closed_refusal[draft_id] = d.revision
                raise DispatchError("case is closed")
            key = f"{d.id}:r{d.revision}"
            out = s.scalars(select(Outbound).where(Outbound.idempotency_key == key)).first()
            if out is not None and out.status == "sent":
                return out  # already delivered: never send twice
            if out is not None and out.status == "sending" and out.created_at > now() - IN_FLIGHT_GRACE:
                raise DispatchError("delivery already in flight")
            if d.kind not in ("action", "no_reply"):
                self._refuse_resend(s, d, out)
            # This revision was tried before and ended failed or unknown: a re-send (plan 037 checks for a duplicate).
            was = out.status if out is not None and out.status in ("failed", "unknown") else None
            retry_of = out.created_at if was else None
            if out is None:
                out = Outbound(draft_id=d.id, idempotency_key=key, connector=d.connector, destination=d.destination)
                s.add(out)
            elif out.status == "refused":
                out.created_at = now()  # nothing left before; this attempt's age is what the in-flight checks read
            out.status, out.attempts = "sending", (out.attempts or 0) + 1
            try:
                s.flush()
            except IntegrityError:
                raise DispatchError("delivery already in flight") from None
            delivery = Delivery(draft_id=d.id, kind=d.kind, body=d.body, idempotency_key=key,
                                thread_ref=case.thread_ref if case else None, destination=d.destination,
                                subject=d.subject, action=d.action, meta={**(d.meta or {}), **self._send_context(s, d, out.id, retry_of)})
            out_id, kind, connector_name = out.id, d.kind, d.connector
        started = now()  # drafts written while this one is on its way answer something newer: they stay

        try:
            if kind in ("action", "no_reply"):  # a no_reply draft closes the conversation (no_reply.py); nothing is delivered
                if self.action_executor is None:
                    raise DispatchError("no action executor configured")
                ref = await self.action_executor(delivery.action or {}, d)
            else:
                conn = self.connectors.get(connector_name)
                if conn is None:
                    raise DispatchError(f"no connector named '{connector_name}' to deliver through")
                ref = await conn.deliver(delivery)
        except SendRefused as e:
            self._refused(draft_id, out_id, actor, str(e), keep=was)
        except DeliveryUnknown as e:
            with self.db.session() as s:
                o = s.get(Outbound, out_id)
                o.status, o.error = "unknown", str(e)[:2000]
                s.get(Draft, draft_id).status = "failed"
            # Issue 178: what it would also have done to the ticket, so whoever checks the conversation checks that too.
            change = ticket_changes.change_line(d.meta or {})
            self.db.audit(self.org_id, actor, "dispatch.unknown", d.case_id, draft_id=draft_id, error=str(e)[:500],
                          **({"ticket_change": change} if change else {}))
            also = f" It was also to change the ticket: {change}." if change else ""
            await self.notify_team(f"Delivery for draft {draft_id} ({kind}) never confirmed: {e}.{also} Check the conversation "
                                   "before sending again; Athena will not retry it by itself.", case=d.case_id, kind="delivery_unknown")
            raise DispatchError(f"not confirmed: {e}") from e
        except Exception as e:
            with self.db.session() as s:
                o = s.get(Outbound, out_id)
                o.status, o.error = "failed", str(e)[:2000]
                s.get(Draft, draft_id).status = "failed"
            self.db.audit(self.org_id, actor, "dispatch.failed", d.case_id, draft_id=draft_id, error=str(e)[:500])
            await self.notify_team(f"Delivery failed for draft {draft_id} ({kind}): {e}", case=d.case_id, kind="delivery_failed")
            raise DispatchError(str(e)) from e

        waited: float | None = None  # round 10: how long the customer had waited for this answer (reply_stats.py)
        stale: list[str] = []
        with self.db.session() as s:
            o = s.get(Outbound, out_id)
            o.status, o.provider_ref, o.sent_at, o.error = "sent", str(ref or "")[:300], now(), ""
            d = s.get(Draft, draft_id)
            d.status = "sent"
            # Issue 178: it reached the customer (not only a helpdesk draft), and FreeScout named its thread (tools._unanswered)
            if said := {k: True for k in (ticket_changes.EMAILED, ticket_changes.THREAD_KNOWN) if delivery.meta.get(k)}:
                d.meta = {**(d.meta or {}), **said}
            case = s.get(Case, d.case_id) if d.case_id else None
            if case is not None:
                if kind != "action":
                    s.add(Message(case_id=case.id, direction="outbound" if kind in CUSTOMER_KINDS or kind in AFTER_CLOSE_KINDS else "internal",
                                  author=f"athena ({actor})", body=d.body, connector=d.connector, external_id=o.provider_ref))
                if kind in CUSTOMER_KINDS:
                    case.last_outbound_at = now()
                    if kind not in HOLDING_KINDS or not self.config.feature("owner_sla"):
                        # round 10 (D11): an acknowledgment holds the customer; only an answer is a first response
                        case.first_response_at = case.first_response_at or now()
                    # "Draft waiting" stays while another draft still waits; withdrawing the older ones (below) takes
                    # it off with the last of them (_still_awaiting), and leaves it if a withdrawal fails
                    waiting = select(Draft.id).where(Draft.case_id == case.id, Draft.id != draft_id, Draft.status == "pending",
                                                     Draft.kind.in_(AWAITING_KINDS)).limit(1)
                    if s.scalars(waiting).first() is None:
                        case.meta = {k: v for k, v in (case.meta or {}).items() if k != "awaiting_approval"}
                if kind in ANSWER_KINDS:  # round 10: the customer isn't waiting any more, and Athena answered last
                    # Another answer still waiting was written before this one went out: sending it too would answer twice
                    stale = list(s.scalars(select(Draft.id).where(Draft.case_id == case.id, Draft.id != draft_id,
                                                                  Draft.created_at < started, Draft.status == "pending",
                                                                  Draft.kind.in_(ANSWER_KINDS))))
                    if case.waiting_since is not None:
                        waited = round((now() - case.waiting_since).total_seconds() / 60, 1)
                    case.waiting_since, case.last_reply_by = None, ATHENA
                if kind == "info_request":
                    case.status = "awaiting_customer"
                case.last_activity_at = now()
                if note := ticket_changes.sent(kind, delivery.meta)[1]:  # issue 178: the status and tags the send set
                    s.add(Message(case_id=case.id, direction="internal", author="athena", body=note))
            out = o
        sender = {k: delivery.meta[k] for k in ("sent_as", "sender_note", "send_warning") if delivery.meta.get(k)}  # who it went out as (plan 037)
        self.db.audit(self.org_id, actor, "dispatch.sent", d.case_id, draft_id=draft_id, kind=kind, provider_ref=out.provider_ref,
                      **({"waited_min": waited} if waited is not None else {}), **sender, **ticket_changes.sent(kind, delivery.meta)[0],
                      **(ticket_changes.pending(kind, delivery.meta) if self._tag_step(connector_name) else {}))
        if skipped := delivery.meta.get("ticket_close_skipped"):  # issue 178: approved to close, but left open
            self.db.audit(self.org_id, actor, "dispatch.close_skipped", d.case_id, draft_id=draft_id, reason=str(skipped)[:500])
        if ticket_changes.unreadable(d.meta):  # issue 178: sent as a plain reply; someone should know why nothing else happened
            log.warning("draft %s holds a ticket change Athena can't read; it was sent without one", draft_id)
            self.db.audit(self.org_id, actor, "dispatch.ticket_unreadable", d.case_id, draft_id=draft_id)
        if kind not in ("action", "no_reply"):
            await self._after_sent(connector_name, delivery, d.case_id, actor)
        for other in stale:  # after the send is recorded: a failure here must not undo it
            try:
                self.withdraw(other, actor=actor, code="answered", via="send", reason=f"draft {draft_id} answered the customer first")
            except Exception:
                log.exception("withdrawing %s after %s was sent failed", other, draft_id)
        for cb in self.on_sent:
            try:
                await cb(d)
            except Exception:
                log.exception("on_sent hook failed for %s", draft_id)
        await self._after_tags(connector_name, delivery, d.case_id, actor)
        return out

    def _refuse_resend(self, s: Any, d: Draft, out: Outbound | None) -> None:
        """On a connector that can't tell whether a lost send arrived (resends_unknown False): that send is never tried
        again, and until a later one is confirmed nothing goes to that customer without a person's approval."""
        conn = self.connectors.get(d.connector) if d.connector else None
        if conn is None or getattr(conn, "resends_unknown", True):
            return
        if out is not None and out.status in ("unknown", "sending"):  # "sending" past its grace: nobody saw how it ended
            raise DispatchError("this may already have reached the customer, so it is not sent again. Check the conversation in "
                                "the helpdesk; if it isn't there, answer from there or write a new draft")
        approved = s.scalar(select(Approval.id).where(Approval.draft_id == d.id, Approval.decision == "approve",
                                                      Approval.revision == d.revision, Approval.via != AUTO_SEND).limit(1))
        if approved is None and self.last_send_unsure(s, d):
            raise DispatchError(UNSURE)

    def last_send_unsure(self, s: Any, d: Draft) -> bool:
        """Whether the last message on this draft's case may or may not have reached the customer, on a connector that
        can't find out: the next one then needs a person."""
        conn = self.connectors.get(d.connector) if d.connector else None
        if conn is None or getattr(conn, "resends_unknown", True) or not d.case_id or d.kind not in CUSTOMER_KINDS:
            return False
        last = s.scalar(select(Outbound.status).join(Draft, Draft.id == Outbound.draft_id).where(
            Draft.case_id == d.case_id, Draft.kind.in_(CUSTOMER_KINDS), Outbound.status.in_(("sent", "unknown", "sending")))
            .order_by(Outbound.created_at.desc()).limit(1))
        return last in ("unknown", "sending")

    async def _after_sent(self, connector: str | None, delivery: Delivery, case_id: str | None, actor: str) -> None:
        """The connector's extra step after a delivery (Connector.after_sent). A failure is audited, never raised."""
        conn = self.connectors.get(connector) if connector else None
        if conn is None:
            return
        try:
            ref = await conn.after_sent(delivery)
        except Exception as e:  # noqa: BLE001 - the customer has the reply: this must not look like a failed send
            log.warning("%s: nothing was added after draft %s was sent: %s", connector, delivery.draft_id, e)
            self.db.audit(self.org_id, actor, "helpdesk.note_failed", case_id, draft_id=delivery.draft_id, error=str(e)[:500])
            return
        if ref:
            self.db.audit(self.org_id, actor, "helpdesk.note_added", case_id, draft_id=delivery.draft_id, ref=str(ref)[:100])

    def _send_context(self, s: Any, d: Draft, out_id: str, retry_of: datetime | None) -> dict[str, Any]:
        """What a connector's guardrails need beyond the draft (plan 037): who approved this revision last, and, with
        features.helpdesk_send_guard, when an earlier send of a reply on this case ended failed or unknown, so the
        connector can refuse to post the same words twice."""
        extra: dict[str, Any] = {}
        approver = s.scalar(select(Approval.approver).where(Approval.draft_id == d.id, Approval.revision == d.revision,
                                                            Approval.decision == "approve").order_by(Approval.created_at.desc()))
        if approver:
            extra["approved_by"] = approver
        extra["assessment"] = {"summary": d.internal_summary, "confidence": d.confidence, "evidence": d.evidence}
        if self.config.feature("helpdesk_send_guard"):
            drafts = select(Draft.id).where(Draft.case_id == d.case_id) if d.case_id else select(Draft.id).where(Draft.id == d.id)
            first = s.scalar(select(func.min(Outbound.created_at)).where(
                Outbound.draft_id.in_(drafts), Outbound.status.in_(("failed", "unknown")), Outbound.id != out_id))
            if retry_of is not None:
                first = min(t for t in (first, retry_of) if t is not None)
            if first is not None:
                extra["resend_since"] = first.isoformat()
        return extra

    def _tag_step(self, connector_name: str) -> Any:
        try:
            return getattr(self.connectors.get(connector_name), "apply_tags", None)
        except Exception:  # noqa: BLE001 - a connection removed since: no tag step
            return None

    async def _after_tags(self, connector_name: str, delivery: Delivery, case_id: str | None, actor: str) -> None:
        """Issue 178: the tags a sent reply asks for, set after its send is recorded, so a poll in between already knows
        the reply is Athena's and a failure here can't touch the send. Audited and put on the case either way; never
        retries, never re-opens the send. A step that is cancelled is recorded too, then the cancellation goes on; one
        that never ends (the process stopped) is found by the supervisor (`tags_pending` on `dispatch.sent`)."""
        if not ticket_changes.pending(delivery.kind, delivery.meta):
            return
        step = self._tag_step(connector_name)
        if step is None:
            return
        try:
            await step(delivery)
        except Exception as e:  # noqa: BLE001 - apply_tags records its own failures; this is the one it didn't expect
            delivery.meta["ticket_tags_error"] = f"{type(e).__name__}: {forget_known(str(e))[:300]}"  # redacted whole, then cut
        except BaseException as e:  # cancelled or stopped mid-way: what was asked may or may not be on the ticket
            delivery.meta["ticket_tags_unsure"] = True
            delivery.meta["ticket_tags_error"] = f"the tag step was stopped ({type(e).__name__})"
            self._record_tags(delivery, case_id, actor)
            raise
        self._record_tags(delivery, case_id, actor)

    def _record_tags(self, delivery: Delivery, case_id: str | None, actor: str) -> None:
        try:
            action, fields, note = ticket_changes.tagged(delivery.meta)
            if case_id:
                with self.db.session() as s:
                    s.add(Message(case_id=case_id, direction="internal", author="athena", body=note))
            self.db.audit(self.org_id, actor, action, case_id, draft_id=delivery.draft_id, **fields)
        except Exception:
            log.exception("recording the tags of %s failed", delivery.draft_id)

    def unrecorded_tags(self, at: datetime, *, after: timedelta = timedelta(minutes=5)) -> int:
        """Issue 178, for the supervisor: a sent reply whose tags were due (`tags_pending`) and that has neither
        `dispatch.tags_set` nor `dispatch.tags_failed` some minutes later stopped mid-way (the process died). Record it
        as failed, with a timeline line saying the tags may not have been set. Never re-sends, never retries the tags."""
        with self.db.session() as s:
            sent = [a for a in s.scalars(select(AuditEvent).where(
                AuditEvent.org_id == self.org_id, AuditEvent.action == "dispatch.sent",
                AuditEvent.created_at <= at - after, AuditEvent.created_at >= at - timedelta(days=2)))
                if (a.detail or {}).get("tags_pending")]
            if not sent:
                return 0
            done = {(a.detail or {}).get("draft_id") for a in s.scalars(select(AuditEvent).where(
                AuditEvent.org_id == self.org_id, AuditEvent.action.in_(("dispatch.tags_set", "dispatch.tags_failed")),
                AuditEvent.created_at >= at - timedelta(days=2)))}
            lost = [(a.detail["draft_id"], a.case_id) for a in sent if a.detail.get("draft_id") not in done]
        for draft_id, case_id in lost:
            error = "Athena stopped before the tag step finished"
            if case_id:
                with self.db.session() as s:
                    s.add(Message(case_id=case_id, direction="internal", author="athena",
                                  body=f"The reply was sent; its tags may not have been set: {error}. Check the ticket in FreeScout."))
            self.db.audit(self.org_id, "supervisor", "dispatch.tags_failed", case_id, draft_id=draft_id, error=error, unsure=True)
        return len(lost)

    def _refused(self, draft_id: str, out_id: str | None, actor: str, reason: str, *, keep: str | None = None) -> None:
        """A connector's guardrail refused the send (plan 037). Nothing left Athena, so this is not a failure: the draft
        goes back to review with its approvals for this revision withdrawn, the reason is put on the case for the
        reviewer, and it is audited. A refused re-send keeps its earlier failed or unknown status (`keep`), so later sends
        on the case still check for the words that may have landed. Always raises."""
        with self.db.session() as s:
            o = s.get(Outbound, out_id) if out_id else None
            if o is not None:
                o.status, o.error = keep or "refused", reason[:2000]
            d = s.get(Draft, draft_id)
            case_id = d.case_id if d is not None else None
            if d is not None:
                d.status = "pending"
                d.meta = {**(d.meta or {}), "send_refused": {"reason": reason[:500], "at": now().isoformat(timespec="seconds") + "Z"}}
                s.execute(delete(Approval).where(Approval.draft_id == d.id, Approval.revision == d.revision)
                          .execution_options(synchronize_session=False))
                if case_id:
                    s.add(Message(case_id=case_id, direction="internal", author="athena",
                                  body=f"Draft {d.id} r{d.revision} was approved but not sent: {reason}. It is waiting for review again."))
        self.db.audit(self.org_id, actor, "dispatch.refused", case_id, draft_id=draft_id, reason=reason[:500])
        raise DispatchError(reason)

    def _verify_authorization(self, s: Any, d: Draft) -> None:
        """The revision being sent has the approvals its level needs. A ticket change (issue 178) needs a person's
        approval of this revision whatever the level, so no path sends one on the policy alone."""
        if not self.policy.needs_human(d.required_level) and not ticket_changes.change_line(d.meta):
            return
        valid = set()
        product_id = self._product_of(s, d)
        for a in s.scalars(select(Approval).where(Approval.draft_id == d.id, Approval.decision == "approve")):
            if a.revision != d.revision or a.content_hash != d.content_hash:
                continue
            if a.expires_at is not None and a.expires_at < now():
                continue
            person = self.identity.get(a.approver)
            if person is not None and self._out_of_scope(s, d, person):
                continue  # their access to this product ended after they approved
            if self.policy.can_approve(person, d.required_level, product_id):
                valid.add(a.approver)
        if len(valid) < self.policy.approvals_required(d.required_level):
            if not self.policy.needs_human(d.required_level):
                raise DispatchError(f"draft {d.id} r{d.revision} changes the ticket and lacks a person's approval")
            raise DispatchError(f"draft {d.id} r{d.revision} lacks a valid approval for L{d.required_level}")

    # ----- queries and notifications ------------------------------------------------

    def get(self, draft_id: str) -> Draft | None:
        with self.db.session() as s:
            return s.get(Draft, draft_id)

    def pending(self, limit: int = 50, *, scope: Scope | None = None) -> list[Draft]:
        """Drafts waiting for a reviewer; with `scope`, only those on cases that person may see (and case-less ones)."""
        with self.db.session() as s:
            stmt = select(Draft).where(Draft.status == "pending")
            if scope is not None and not scope.everything:
                stmt = stmt.where(or_(Draft.case_id.is_(None), Draft.case_id.in_(scope.filter_cases(select(Case.id)))))
            return list(s.scalars(stmt.order_by(Draft.created_at).limit(limit)))

    def _out_of_scope(self, s: Any, d: Draft, person: Any) -> bool:
        """A draft on a case outside this person's scope (PRD R18) doesn't exist for them."""
        if d.case_id is None:
            return False
        return not scope_for(person).allows_case(s.get(Case, d.case_id))

    @staticmethod
    def _product_of(s: Any, d: Draft) -> str | None:
        case = s.get(Case, d.case_id) if d.case_id else None
        return case.product_id if case is not None else None

    def describe(self, d: Draft) -> dict[str, Any]:
        from . import verification  # it imports this module
        title, link, judgments = "", None, ""
        if d.case_id:
            with self.db.session() as s:
                case = s.get(Case, d.case_id)
                title = case.title if case else ""
                link = self.connectors.case_link(case) if case else None  # round 10: the ticket where it lives
                judgments = self._judgments(case)
        out: dict[str, Any] = {
            "id": d.id, "revision": d.revision, "content_hash": d.content_hash, "kind": d.kind, "status": d.status,
            "level": d.required_level, "case_id": d.case_id, "case_title": title, "subject": d.subject, "body": d.body,
            "connector": d.connector, "destination": d.destination, "created_at": d.created_at.isoformat() + "Z" if d.created_at else None,
            "internal_summary": d.internal_summary, "confidence": d.confidence, "evidence": d.evidence,
            "action": d.action, "console_url": f"{self.config.web.public_url.rstrip('/')}/drafts/{d.id}", "case_link": link,
            "investigation": (d.meta or {}).get("investigation"),  # an external agent handed it over (investigations.py)
            "verification": verification.view(d),  # the claim check of this revision, if one ran (verification.py)
            **ticket_changes.view(self.connectors.get(d.connector), d.kind, d.meta),  # issue 178; nothing when it's off
        }
        written = ((d.meta or {}).get("model") or {}).get("label")
        if written:  # the named model that wrote it ("Sonnet 5.5"), when the run was routed (model_router.py)
            out["model"] = written
        if judgments:
            out["judgments"] = judgments
        if (label := self._run_label(d)) is not None:
            out["approve_label"] = label
        return out

    def _run_label(self, d: Draft) -> str | None:
        """What the Approve button of an n8n workflow says ("Run refund"): a person sees that a click runs it."""
        tool = str((d.action or {}).get("tool") or "")
        if d.kind != "action" or not tool.startswith("n8n_"):
            return None
        name = tool.removeprefix("n8n_")
        with self.db.session() as s:
            case = s.get(Case, d.case_id) if d.case_id else None
            product = s.get(Product, case.product_id) if case is not None and case.product_id else None
        if product is not None:
            name = name.removesuffix("_" + product.slug.replace("-", "_"))
        return f"Run {name.replace('_', ' ')}"[:75]

    def _judgments(self, case: Case | None) -> str:
        """What Jev judged about the case, for a card ("Jev: chasing, 0.91"); empty while features.jev_supervisor is off."""
        from . import jev_supervisor

        return jev_supervisor.card_line(case) if case is not None and jev_supervisor.enabled(self.config) else ""

    def _headline(self, d: Draft) -> str:
        where = f" on {d.case_id}" if d.case_id else ""
        handed = " from an external agent" if (d.meta or {}).get("investigation") else ""
        return f"Approval needed (L{d.required_level}): {d.kind}{handed}{where}, draft {d.id} r{d.revision}"

    def case_brief(self, case: Case | str | None) -> dict[str, Any] | None:
        """What a team channel may know about a case: enough to route and thread a notice, and no customer details."""
        if isinstance(case, str):
            with self.db.session() as s:
                case = s.get(Case, case)
        if case is None:
            return None
        judgments = self._judgments(case)
        return {"id": case.id, "title": case.title, "product": case.product, "product_id": case.product_id,
                "severity": case.severity, "kind": case.kind, "status": case.status, "number": case.external_number,
                "console_url": f"{self.config.web.public_url.rstrip('/')}/cases/{case.id}", "link": self.connectors.case_link(case),
                **({"judgments": judgments} if judgments else {})}

    def product_brief(self, product_id: str | None) -> dict[str, Any] | None:
        """A notice about a product and no case: the same shape as case_brief, with no id (nothing to thread or open)."""
        if not product_id:
            return None
        with self.db.session() as s:
            product = s.get(Product, product_id)
        return {"id": None, "product": product.name or product.slug, "product_id": product.id} if product is not None else None

    async def notify_team(self, text: str, *, draft: dict[str, Any] | None = None, case: Case | str | None = None,
                          kind: str | None = None, product_id: str | None = None) -> None:
        """Every notify connector hears it. With a case (or a draft on one) and a kind (NOTICE_KINDS), chat bots
        route and thread it. With a product_id and no case it is about that product: chat bots post it in the product's
        alert channel. Connectors whose notify() takes neither still get `notify(text, draft=...)`."""
        if kind is not None and kind not in NOTICE_KINDS:
            raise ValueError(f"unknown notice kind '{kind}'. Known: {', '.join(NOTICE_KINDS)}")
        if case is None and draft and draft.get("case_id"):
            case = draft["case_id"]
        extra = {"case": self.case_brief(case) or self.product_brief(product_id), "kind": kind}
        for conn in self.connectors.with_capability("notify"):
            # Recorded before it is tried, so a channel that refuses it can't lose it: drain_notices() tries again.
            held = self._held_until(conn.name)
            if held is not None and held > now():
                self._record_notice(conn.name, text, kind, draft, extra["case"], next_try_at=held)
                continue  # the circuit is open: this channel failed again and again, so new notices wait for its next try
            notice_id = self._record_notice(conn.name, text, kind, draft, extra["case"], next_try_at=now() + NOTICE_CLAIM)
            await self._try_notice(conn, notice_id, text, draft=draft, extra=extra)

    def notify_health(self, connector: str) -> dict[str, Any]:
        """How a team channel's notices are going: {failing_since, failures, last_error, last_ok, next_try_at}."""
        return dict(self.db.kv_get(NOTIFY_HEALTH_NS, connector) or {})

    def notices_waiting(self, connector: str | None = None) -> int:
        """Team notices still waiting to be delivered (to one channel, or to any)."""
        with self.db.session() as s:
            stmt = select(func.count()).select_from(Notice).where(Notice.org_id == self.org_id, Notice.status == "pending")
            if connector is not None:
                stmt = stmt.where(Notice.connector == connector)
            return int(s.scalar(stmt) or 0)

    def _held_until(self, connector: str) -> datetime | None:
        """When a channel whose circuit is open (CIRCUIT_AFTER failures in a row) may be tried next; None while closed."""
        health = self.notify_health(connector)
        return _parse(health.get("next_try_at")) if int(health.get("failures") or 0) >= CIRCUIT_AFTER else None

    def _record_notice(self, connector: str, text: str, kind: str | None, draft: dict[str, Any] | None,
                       case: dict[str, Any] | None, *, next_try_at: datetime) -> str:
        # A JSON-safe copy: a retry hands the channel the same draft and case it would have had the first time.
        payload = json.loads(json.dumps({"draft": draft, "case": case}, default=str))
        with self.db.session() as s:
            row = Notice(org_id=self.org_id, connector=connector, kind=kind, text=text, payload=payload, status="pending",
                         attempts=0, next_try_at=next_try_at)
            s.add(row)
            s.flush()
            return row.id

    async def _try_notice(self, conn: Any, notice_id: str, text: str, *, draft: dict[str, Any] | None,
                          extra: dict[str, Any]) -> bool:
        """One attempt to hand a recorded notice to its channel. The row is already marked as being tried (its next try
        is NOTICE_CLAIM away), so a slow channel can't be handed it twice."""
        accepts = _notify_params(conn)
        try:
            await conn.notify(text, draft=draft, **{k: v for k, v in extra.items() if k in accepts and v is not None})
        except Exception as e:
            error = forget_known(f"{type(e).__name__}: {e}")[:300]
            with self.db.session() as s:
                row = s.get(Notice, notice_id)
                attempts = (row.attempts if row is not None else 0) + 1
                if row is not None:
                    row.attempts, row.last_error = attempts, error
                    row.next_try_at = now() + timedelta(minutes=min(2 ** attempts, 60))
            health = self.notify_health(conn.name)
            failures = int(health.get("failures") or 0) + 1
            self.db.kv_set(NOTIFY_HEALTH_NS, conn.name, {
                **health, "failing_since": health.get("failing_since") or now().isoformat() + "Z", "failures": failures,
                "last_error": error, "next_try_at": (now() + timedelta(minutes=min(2 ** failures, 60))).isoformat() + "Z"})
            # One line, no traceback: a dead channel would otherwise fill the log with the same stack every minute.
            log.warning("notify via %s failed (%d): %s", conn.name, attempts, error)
            return False
        with self.db.session() as s:
            row = s.get(Notice, notice_id)
            if row is not None:
                row.status, row.attempts, row.sent_at, row.next_try_at = "sent", row.attempts + 1, now(), None
        health = self.notify_health(conn.name)
        self.db.kv_set(NOTIFY_HEALTH_NS, conn.name, {"failing_since": None, "failures": 0, "last_error": health.get("last_error"),
                                                     "last_ok": now().isoformat() + "Z", "next_try_at": None})
        return True

    async def drain_notices(self, limit: int = 20) -> int:
        """Retry the team notices that are due, oldest first (a tick step). Returns how many went out.

        A notice nobody could deliver for a day is dropped (a day-old "gone quiet" alert is noise); an approval
        request is kept for three days, and dropped sooner once its draft was decided or revised (its buttons would
        no longer work). A channel that fails again is skipped for the rest of the pass."""
        at = now()
        pending = (Notice.org_id == self.org_id) & (Notice.status == "pending")
        with self.db.session() as s:
            s.execute(update(Notice).where(pending, or_(Notice.kind.is_(None), Notice.kind != "approval"),
                                           Notice.created_at < at - NOTICE_KEEP)
                      .values(status="dropped", next_try_at=None).execution_options(synchronize_session=False))
            s.execute(update(Notice).where(pending, Notice.kind == "approval", Notice.created_at < at - APPROVAL_NOTICE_KEEP)
                      .values(status="dropped", next_try_at=None).execution_options(synchronize_session=False))
            # Sent and dropped notices are kept a week, for anyone looking into what went out, then let go.
            s.execute(delete(Notice).where(Notice.org_id == self.org_id, Notice.status != "pending",
                                           Notice.created_at < at - NOTICE_HISTORY).execution_options(synchronize_session=False))
            due = list(s.execute(select(Notice.id, Notice.connector, Notice.next_try_at).where(
                pending, or_(Notice.next_try_at.is_(None), Notice.next_try_at <= at))
                .order_by(Notice.created_at).limit(max(limit, 0) * 10)))
        channels = {c.name: c for c in self.connectors.with_capability("notify")}
        blocked: set[str] = set()
        tried = sent = 0
        for notice_id, name, due_at in due:
            if tried >= limit:
                break
            if name in blocked:
                continue
            conn = channels.get(name)
            if conn is not None and (held := self._held_until(name)) is not None and held > at:
                blocked.add(name)
                continue
            # Claimed before it is tried, so two passes (or two processes) never send one notice twice.
            with self.db.session() as s:
                same = Notice.next_try_at.is_(None) if due_at is None else Notice.next_try_at == due_at
                claimed = s.execute(update(Notice).where(Notice.id == notice_id, Notice.status == "pending", same)
                                    .values(next_try_at=at + NOTICE_CLAIM).execution_options(synchronize_session=False)).rowcount
                row = s.get(Notice, notice_id) if claimed else None
                if row is None:
                    continue
                text, payload, kind = row.text, dict(row.payload or {}), row.kind
                if conn is None:
                    row.status, row.last_error, row.next_try_at = "failed", "this team channel was removed", None
                    continue
                draft = payload.get("draft")
                if draft and self._decided(s, draft):
                    row.status, row.last_error, row.next_try_at = "dropped", "the draft was decided or revised meanwhile", None
                    continue
            tried += 1
            if await self._try_notice(conn, notice_id, text, draft=draft, extra={"case": payload.get("case"), "kind": kind}):
                sent += 1
            else:
                blocked.add(name)
        return sent

    @staticmethod
    def _decided(s: Any, draft: dict[str, Any]) -> bool:
        """An approval notice's draft is no longer the one waiting: approved, rejected or revised since."""
        d = s.get(Draft, str(draft.get("id") or ""))
        return d is None or d.status != "pending" or d.revision != draft.get("revision")


def _parse(value: Any) -> datetime | None:
    """A kv timestamp ("2026-11-20T10:00:00Z") as the database's naive UTC, or None."""
    try:
        return datetime.fromisoformat(str(value).removesuffix("Z")) if value else None
    except ValueError:
        return None


def _notify_params(conn: Any) -> set[str]:
    """Which of notify()'s newer keyword arguments (case, kind) a connector accepts."""
    try:
        params = inspect.signature(conn.notify).parameters
    except (TypeError, ValueError):
        return set()
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return {"case", "kind"}
    return {"case", "kind"} & set(params)
