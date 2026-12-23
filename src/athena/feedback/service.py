"""The feedback service: sends surveys, reads answers, drafts review invites, posts the weekly report."""

from __future__ import annotations

import logging
import secrets
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from .. import routines
from ..connectors.chat_bot import Button, Row
from ..db import Case, Customer, Draft, Message, now
from ..db_feedback import CsatResponse, ReviewInvite
from ..events import InboundEvent, IngestResult
from ..no_reply import closed_quietly
from ..owner_sla import send_private
from ..ownership import owner_now, product_lead
from ..policy import Level
from ..readiness import ready
from . import csat, reviews
from .voc import voice_of_customer

if TYPE_CHECKING:
    from ..runtime import Athena

log = logging.getLogger("athena.feedback")

REVIEW_LOOKBACK = timedelta(days=7)  # closed cases older than this when the flag goes on aren't invited


class Feedback:
    def __init__(self, athena: Athena):
        self.athena = athena
        self.db = athena.db
        self.config = athena.config
        self.org_id = athena.config.organization_id
        athena.dispatcher.on_sent.append(self._on_sent)
        athena.intake.interceptors.append(self.intercept)

    def on(self, flag: str) -> bool:
        return self.config.feature(flag)

    def runs(self, flag: str) -> bool:
        """On, and with something to work on (readiness.py): no review invite is weighed without a review link."""
        return self.on(flag) and ready(self.athena, flag)

    def _product_settings(self, product_id: str | None) -> dict[str, Any]:
        product = self.athena.products.get(product_id) if product_id else None
        return dict(((product.settings or {}) if product else {}).get("feedback") or {})

    def _can_deliver(self, case: Case) -> bool:
        conn = self.athena.connectors.get(case.connector)
        return conn is not None and "deliver" in conn.capabilities

    def _base_url(self) -> str:
        return self.config.web.public_url.rstrip("/")

    # ----- the tick -----------------------------------------------------------------

    async def tick(self, at: datetime | None = None) -> dict[str, int] | None:
        at = at or now()
        stats: dict[str, int] = {}
        if self.runs("csat_survey"):
            stats["surveys"] = await self.send_surveys(at)
        if self.runs("review_prompts"):
            stats["review_prompts"] = await self.prompt_reviews(at)
        if self.runs("voice_of_customer"):
            stats["voc_reports"] = await self.maybe_post_voc(at)
        return stats or None

    # ----- satisfaction survey ------------------------------------------------------------

    async def send_surveys(self, at: datetime) -> int:
        cfg = self.config.feedback.csat
        with self.db.session() as s:
            surveyed = select(CsatResponse.case_id)
            due = list(s.scalars(select(Case).where(
                Case.org_id == self.org_id, Case.kind == "customer", Case.status == "resolved",
                Case.resolved_at <= at - timedelta(hours=cfg.delay_hours),
                Case.resolved_at >= at - timedelta(days=cfg.max_age_days), Case.id.not_in(surveyed))))
        sent = 0
        for case in due:
            if not (case.meta or {}).get("verification_evidence"):
                continue  # only after a verified resolution
            if self._product_settings(case.product_id).get("csat", True) is False or not self._can_deliver(case):
                continue
            with self.db.session() as s:
                customer = s.get(Customer, case.customer_id) if case.customer_id else None
            token = secrets.token_urlsafe(18)
            try:
                with self.db.session() as s:
                    s.add(CsatResponse(org_id=self.org_id, case_id=case.id, customer_id=case.customer_id,
                                       product_id=case.product_id, token=token, sent_at=at))
            except IntegrityError:
                continue  # another process surveyed it a moment ago: once per case
            name = (customer.name or "").split(" ")[0] if customer and customer.name else "there"
            body = csat.render(cfg.template, name=name, title=case.title, case_id=case.id, team=self.config.policy.team_name,
                               base_url=self._base_url(), token=token)
            draft = self.athena.dispatcher.create_draft(kind="survey", body=body, case_id=case.id, required_level=Level.TEMPLATED,
                                                        created_by="feedback:csat", thread_key=f"{case.id}:survey",
                                                        internal_summary="Satisfaction survey after a verified resolution.")
            with self.db.session() as s:
                s.scalars(select(CsatResponse).where(CsatResponse.case_id == case.id)).one().draft_id = draft.id
            await self.athena.dispatcher.submit(draft)
            sent += 1
        return sent

    async def record_answer(self, token: str, score: int, comment: str = "", *, via: str,
                            thread: dict[str, str] | None = None) -> CsatResponse:
        """The customer's rating. The first answer stands; a later comment is added to it. `thread`: the helpdesk
        thread an emailed answer came in as (its connector and id), kept on the case's message."""
        if not 1 <= int(score) <= 5:
            raise ValueError("a rating is 1 to 5")
        with self.db.session() as s:
            row = s.scalars(select(CsatResponse).where(CsatResponse.token == token)).first()
            if row is None:
                raise LookupError("unknown survey")
            first = row.score is None
            if first:
                row.score, row.answered_via, row.answered_at = int(score), via, now()
            if comment.strip():
                row.comment = (f"{row.comment}\n{comment.strip()}" if row.comment else comment.strip())[:4000]
            case = s.get(Case, row.case_id)
            if case is not None:
                s.add(Message(case_id=case.id, direction="inbound", author="customer (survey)",
                              body=f"Rated {row.score}/5" + (f": {comment.strip()}" if comment.strip() else ""), **(thread or {})))
            answer = row
        self.db.audit(self.org_id, f"customer ({via})", "csat.answered" if first else "csat.commented", answer.case_id,
                      score=answer.score)
        if first and answer.score <= self.config.feedback.csat.low_score:
            await self._recovery(answer)
        return answer

    async def _recovery(self, answer: CsatResponse) -> None:
        """A low score: a recovery task for the product's lead, and Athena drafts a response for them."""
        lead = product_lead(self.athena, answer.product_id)
        who = lead.display_name if lead else "the product lead"
        with self.db.session() as s:
            case = s.get(Case, answer.case_id)
            if case is None:
                return
            case.meta = {**(case.meta or {}), "csat_recovery": {"score": answer.score, "lead": lead.id if lead else None,
                                                                 "at": now().isoformat(timespec="seconds")}}
            case.needs_attention, case.last_activity_at = True, now()
            s.add(Message(case_id=case.id, direction="internal", author="feedback",
                          body=(f"Recovery task for {who}: the customer rated this case {answer.score}/5"
                                + (f" and wrote: \"{answer.comment}\"" if answer.comment else "") + ". Read the case "
                                "history, then draft a reply for the lead to approve that acknowledges what went wrong "
                                "and offers a concrete next step. Don't send anything without approval.")))
            title = case.title
        text = (f"Low satisfaction ({answer.score}/5) on {answer.case_id} \"{title}\". Recovery task for {who}; Athena is "
                f"drafting a response for approval.")
        person = lead or owner_now(self.athena, answer.product_id)[0]
        if person is not None and await send_private(self.athena, person.id, text):
            return  # the lead heard it in their own DM
        await self.athena.dispatcher.notify_team(text, case=answer.case_id, kind="csat_low")

    # ----- review invites ---------------------------------------------------------------

    async def prompt_reviews(self, at: datetime) -> int:
        cfg = self.config.feedback.reviews
        with self.db.session() as s:
            considered = select(ReviewInvite.case_id)
            closed = list(s.scalars(select(Case).where(Case.org_id == self.org_id, Case.kind == "customer", Case.status == "closed",
                                                       Case.closed_at >= at - REVIEW_LOOKBACK, Case.id.not_in(considered))))
        drafted = 0
        for case in closed:
            settings = self._product_settings(case.product_id)
            with self.db.session() as s:
                customer = s.get(Customer, case.customer_id) if case.customer_id else None
                last = s.scalar(select(func.max(ReviewInvite.sent_at)).where(ReviewInvite.customer_id == case.customer_id,
                                                                             ReviewInvite.status == "sent")) if customer else None
            invite_url = settings.get("invite_url") or cfg.invite_url
            why_not = reviews.eligibility(customer=customer, product_enabled=settings.get("reviews", True) is not False,
                                          invite_url=invite_url, can_deliver=self._can_deliver(case), last_invited_at=last,
                                          at=at, cooldown_days=cfg.cooldown_days)
            if why_not is None and closed_quietly(case):
                why_not = "closed without a reply"  # spam or an auto-reply closed by a person (no_reply.py): nobody to ask
            token = secrets.token_urlsafe(18) if why_not is None else None
            try:
                with self.db.session() as s:
                    s.add(ReviewInvite(org_id=self.org_id, case_id=case.id, customer_id=case.customer_id, product_id=case.product_id,
                                       status="skipped" if why_not else "drafted", reason=why_not or "", token=token))
            except IntegrityError:
                continue
            if why_not:
                self.db.audit(self.org_id, "feedback", "review_invite.skipped", case.id, reason=why_not)
                continue
            name = (customer.name or "").split(" ")[0] if customer and customer.name else "there"
            body = cfg.template.format(name=name, title=case.title, team=self.config.policy.team_name, invite_url=invite_url,
                                       opt_out_url=f"{self._base_url()}/feedback/opt-out/{token}")
            problems = reviews.lint_invite(body, rendered=True)
            if problems:  # a product's invite link or a customer's name tripped a rule: don't send it
                with self.db.session() as s:
                    row = s.scalars(select(ReviewInvite).where(ReviewInvite.case_id == case.id)).one()
                    row.status, row.reason = "skipped", "; ".join(problems)
                continue
            draft = self.athena.dispatcher.create_draft(
                kind="review_invite", body=body, case_id=case.id, subject="Would you review our support?",
                required_level=Level.CUSTOMER, created_by="feedback:reviews", thread_key=f"{case.id}:review_invite",
                internal_summary="Review invite. Every customer whose case closes is invited the same way, whatever "
                                 "their rating or mood (Trustpilot rules). Approve to send, or reject to skip this one.")
            with self.db.session() as s:
                s.scalars(select(ReviewInvite).where(ReviewInvite.case_id == case.id)).one().draft_id = draft.id
            engineer_id, engineer = self._engineer(case)
            text = (f"Review invite for {name} on {case.id} \"{case.title}\" is ready" + (f" for {engineer} to approve" if engineer else "")
                    + f" (L{draft.required_level}, draft {draft.id}).")
            card = self.athena.dispatcher.describe(draft)
            person_id = engineer_id or getattr(owner_now(self.athena, case.product_id)[0], "id", None)
            link = [Row("", [Button("Open the draft", "", url=card["console_url"])])]  # a DM has no approval card: link to it
            if not (person_id and await send_private(self.athena, person_id, text, link)):  # their own DM, else the team channel
                await self.athena.dispatcher.notify_team(text, draft=card, case=case.id, kind="review_prompt")
            drafted += 1
        return drafted

    def _engineer(self, case: Case) -> tuple[str | None, str | None]:
        """Who handled the case (their id, their name): its assignee, else whoever approved its last customer message."""
        if case.assignee:
            person = self.athena.identity.get(case.assignee)
            return case.assignee, person.display_name if person else case.assignee
        from ..db import Approval

        with self.db.session() as s:
            approver = s.scalar(select(Approval.approver).join(Draft, Draft.id == Approval.draft_id)
                                .where(Draft.case_id == case.id, Approval.decision == "approve")
                                .order_by(Approval.created_at.desc()).limit(1))
        person = self.athena.identity.get(approver) if approver else None
        return approver, person.display_name if person else approver

    def opt_out(self, token: str) -> bool:
        with self.db.session() as s:
            row = s.scalars(select(ReviewInvite).where(ReviewInvite.token == token)).first()
            if row is None or row.customer_id is None:
                return False
            customer = s.get(Customer, row.customer_id)
            customer.meta = {**(customer.meta or {}), "review_opt_out": now().isoformat(timespec="seconds")}
            case_id = row.case_id
        self.db.audit(self.org_id, "customer", "review_invite.opted_out", case_id)
        return True

    async def _on_sent(self, draft: Draft) -> None:
        if draft.kind != "review_invite" or not draft.case_id:
            return
        with self.db.session() as s:
            row = s.scalars(select(ReviewInvite).where(ReviewInvite.case_id == draft.case_id)).first()
            if row is not None:
                row.status, row.sent_at = "sent", now()

    # ----- replies ------------------------------------------------------------------

    async def intercept(self, ev: InboundEvent) -> IngestResult | None:
        """Claim a reply that answers the survey ("4") or opts out of review invites ("stop"), so it doesn't reopen
        the case. Anything else goes through as a normal message."""
        if ev.event_type != "case.message.received" or not (self.on("csat_survey") or self.on("review_prompts")):
            return None
        body = str(ev.payload.get("body") or "")
        case = self._case_for(ev)
        if case is None or case.status not in ("resolved", "closed"):
            return None
        # The helpdesk thread the reply came in as, kept on the message it leaves: a close on send (issue 178) then finds
        # it in the ticket like any other customer message. Without an id it stays a message the helpdesk can't show.
        ext = str(ev.payload.get("external_message_id") or "").strip()
        thread = {"connector": ev.source, "external_id": ext} if ext else None
        if self.on("csat_survey"):
            parsed = csat.parse_score(body)
            if parsed is not None:
                with self.db.session() as s:
                    row = s.scalars(select(CsatResponse).where(CsatResponse.case_id == case.id, CsatResponse.score.is_(None))).first()
                    window = now() - timedelta(days=self.config.feedback.csat.reply_window_days)
                    token = row.token if row is not None and row.sent_at >= window else None
                if token:
                    await self.record_answer(token, parsed[0], parsed[1], via="reply", thread=thread)
                    return IngestResult(event_id=ev.event_id, case_id=case.id)
        if self.on("review_prompts") and reviews.is_stop(body):
            with self.db.session() as s:
                window = now() - timedelta(days=self.config.feedback.reviews.reply_window_days)
                row = s.scalars(select(ReviewInvite).where(ReviewInvite.case_id == case.id, ReviewInvite.status == "sent",
                                                           ReviewInvite.sent_at >= window)).first()
                token = row.token if row else None
            if token and self.opt_out(token):
                with self.db.session() as s:
                    s.add(Message(case_id=case.id, direction="inbound", author="customer", body=body[:2000], **(thread or {})))
                    s.add(Message(case_id=case.id, direction="internal", author="feedback",
                                  body="The customer opted out of review requests."))
                return IngestResult(event_id=ev.event_id, case_id=case.id)
        return None

    def _case_for(self, ev: InboundEvent) -> Case | None:
        thread_ref = ev.payload.get("thread_ref")
        with self.db.session() as s:
            if ev.case_id:
                return s.get(Case, ev.case_id)
            if not thread_ref:
                return None
            return s.scalars(select(Case).where(Case.org_id == self.org_id, Case.source == ev.source, Case.thread_ref == thread_ref)
                             .order_by(Case.created_at.desc())).first()

    # ----- voice of the customer ----------------------------------------------------------

    async def maybe_post_voc(self, at: datetime) -> int:
        cfg = self.config.feedback.voc
        local = at.replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo(self.config.timezone))
        if local.weekday() != cfg.weekday or local.hour < cfg.hour or self.db.kv_get("voc", "last") == local.date().isoformat():
            return 0
        self.db.kv_set("voc", "last", local.date().isoformat())
        posted = 0
        for product in self.athena.products.all():
            if not routines.runs(self.db, "voc", product.id):
                continue  # switched off for this project (Routines page)
            report = voice_of_customer(self.athena, product)
            self.db.kv_set("voc_report", product.id, report)
            if report["cases"] == 0 and not report["satisfaction"][-1]["responses"]:
                continue
            # TODO(phase1 routing): post to the product team's own channel once routes can take a product without a case.
            await self.athena.dispatcher.notify_team(report["text"], kind="voc")
            posted += 1
        return posted
