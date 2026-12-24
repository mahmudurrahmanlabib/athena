"""No reply needed (features.no_reply_needed, plan 034): Athena proposes closing a conversation that needs no answer
(spam, marketing, a bounce, an auto-reply, a customer who said goodbye), and a person approves or rejects it.

Nothing is ever sent to the customer. Approving closes the conversation in the helpdesk (FreeScout, Crisp) and the case
in Athena. Rejecting leaves the case open for a normal reply, and Athena can't propose closing it again until the
customer writes again.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from . import closing
from .db import Approval, Case, Draft, Message, ScheduledJob, now
from .db_inbound import has_reply_channel
from .events import CUSTOMER_FACING_KINDS, OPEN_STATUSES
from .helpdesk import team_answered
from .policy import Level
from .tooling import Tool, ToolContext, schema

if TYPE_CHECKING:
    from .runtime import Athena

KIND = "no_reply"
PROPOSE = "propose_no_reply"
CLOSE = "close_without_reply"
CATEGORIES = ("spam", "marketing", "bounce", "auto_reply", "customer_ended")
CATEGORY_WORDS = {
    "spam": "Spam", "marketing": "Marketing or a sales pitch", "bounce": "A bounce or delivery failure",
    "auto_reply": "An automatic reply", "customer_ended": "The customer ended the conversation",
}


def title(category: str | None) -> str:
    """The card's title: what kind of message Athena thinks it is."""
    return f"No reply needed: {CATEGORY_WORDS.get(category or '', category or 'no answer expected')}"


def card(category: str, reason: str) -> str:
    """What the reviewer reads. It says plainly that approving sends nothing and closes the conversation."""
    return (f"{title(category)}\n\nWhy: {reason.strip()}\n\n"
            "Approve: the conversation is closed in the helpdesk and here, and the customer is sent nothing.\n"
            "Reject: the case stays open and Athena drafts a reply instead.")


def approval_level(athena: Athena) -> int | None:
    """The lowest level from L3 up that this install's policy holds for a person, or None if it holds none."""
    return next((lvl for lvl in range(Level.CUSTOMER, Level.RESTRICTED + 1) if athena.policy.needs_human(lvl)), None)


def closed_quietly(case: Case) -> bool:
    """True while the case's last close was a close without a reply. Once the customer writes again it's a normal case,
    so a later resolve can invite a review as usual."""
    mark = (case.meta or {}).get("no_reply")
    if not mark:
        return False
    closed = mark.get("closed_at")
    return case.last_inbound_at is None or not closed or case.last_inbound_at <= datetime.fromisoformat(closed)


def tools(athena: Athena) -> list[Tool]:
    if not athena.config.feature("no_reply_needed"):
        return []

    async def propose(i: dict[str, Any], ctx: ToolContext) -> Any:
        case_id, category, reason = str(i["case_id"]), str(i["category"]), str(i.get("reason") or "").strip()
        if category not in CATEGORIES:
            raise ValueError(f"category must be one of {', '.join(CATEGORIES)}")
        if not reason:
            raise ValueError("say why this message needs no reply, for the person who approves it")
        with athena.db.session() as s:
            case = s.get(Case, case_id)
            if case is None:
                raise ValueError(f"unknown case {case_id}")
            if case.kind != "customer":
                raise ValueError("only a customer's conversation can be closed without a reply")
            if case.status not in OPEN_STATUSES:
                raise ValueError(f"the case is {case.status}; there is nothing to close")
            if case.last_inbound_at is None:
                raise ValueError("the customer hasn't written anything on this case")
            last = s.scalars(select(Draft).where(Draft.case_id == case_id, Draft.kind == KIND)
                             .order_by(Draft.created_at.desc())).first()
            if last is not None and last.status == "rejected" and last.created_at >= case.last_inbound_at:
                raise ValueError("a person rejected closing this without a reply. Draft a reply with draft_reply instead; "
                                 "you can propose closing again only after the customer writes again")
        level = approval_level(athena)
        if level is None:
            raise ValueError("this install's policy lets every level run without a person, so Athena won't propose closing "
                             "a conversation; draft a reply instead")
        from . import rework  # it imports this module

        draft = athena.dispatcher.create_draft(
            kind=KIND, body=card(category, reason), case_id=case_id, required_level=level,
            action={"tool": CLOSE, "input": {"case_id": case_id, "category": category, "reason": reason}},
            meta={"no_reply": {"category": category, "reason": reason}, **rework.carried(ctx)}, created_by=ctx.actor,
            internal_summary=f"Athena thinks this needs no reply ({category}): {reason}", thread_key=f"{case_id}:{KIND}",
        )
        if not athena.policy.needs_human(draft.required_level):  # a product's level must never let it close on its own
            with athena.db.session() as s:
                s.get(Draft, draft.id).status = "superseded"
            raise ValueError("this product's levels would let the close run without a person, so it wasn't proposed")
        with athena.db.session() as s:  # a mark on the case while a person decides; closing is theirs (closing.py)
            closing.mark(s.get(Case, case_id), "spam" if category == "spam" else "no_reply", reason=reason, by=ctx.actor or "athena")
        athena.db.audit(athena.config.organization_id, ctx.actor, "no_reply.proposed", case_id, draft_id=draft.id,
                        category=category, reason=reason[:500])
        await athena.dispatcher.submit(draft)
        return (f"Proposed closing {case_id} without a reply (draft {draft.id}). Nothing was sent and nothing is closed "
                f"until a person approves. Don't draft a reply for it unless a person rejects this.")

    async def close(i: dict[str, Any], ctx: ToolContext) -> Any:
        case_id = str(i["case_id"])
        draft_id = str(ctx.extra.get("draft_id") or "")
        with athena.db.session() as s:
            d = s.get(Draft, draft_id) if draft_id else None
            if d is None or d.kind != KIND or d.case_id != case_id:
                raise RuntimeError("closing without a reply only runs from its own approved proposal")
            # The dispatcher checked the approval already; this is the last line if a level is ever set so L3 runs alone.
            approver = s.scalars(select(Approval.approver).where(
                Approval.draft_id == d.id, Approval.decision == "approve", Approval.revision == d.revision,
                Approval.content_hash == d.content_hash).order_by(Approval.created_at.desc())).first()
            if not approver:
                raise RuntimeError("no person approved closing this conversation, so it stays open")
            case = s.get(Case, case_id)
            if case is None or case.status not in OPEN_STATUSES:
                raise RuntimeError(f"the case is {case.status if case else 'gone'}; nothing was closed")
            proposed = d.created_at
            if case.last_inbound_at is not None and case.last_inbound_at > proposed:
                why = "the customer wrote again after Athena proposed this"
            elif (case.last_outbound_at is not None and case.last_outbound_at > proposed) or team_answered(s, case_id, proposed):
                why = "someone replied after Athena proposed this"
            else:
                why = ""
            if why:
                case.needs_attention = True
                s.add(Message(case_id=case_id, direction="internal", author="athena",
                              body=f"Not closed: {why}. The case stays open."))
            connector = case.connector
            thread_ref = case.thread_ref if has_reply_channel(case.thread_ref, case.meta) else None  # a webhook's case: nothing to close remotely
            category = (d.meta or {}).get("no_reply", {}).get("category") or i.get("category")
            reason = (d.meta or {}).get("no_reply", {}).get("reason") or i.get("reason") or ""
        if why:
            raise RuntimeError(f"not closed: {why}")

        conn = athena.connectors.get(connector) if connector else None
        remote = getattr(conn, "close_conversation", None)
        live = getattr(conn, "activity_since", None)
        if live is not None and thread_ref:
            # Athena's own record can be a poll behind the helpdesk, so ask the helpdesk itself before closing.
            try:
                why = await live(thread_ref, proposed) or ""
            except Exception as e:  # noqa: BLE001 - can't tell, so don't close
                why = f"Athena couldn't check {connector} for new messages ({type(e).__name__})"
            if why:
                with athena.db.session() as s:
                    case = s.get(Case, case_id)
                    case.needs_attention = True
                    s.add(Message(case_id=case_id, direction="internal", author="athena",
                                  body=f"Not closed: {why}. The case stays open."))
                raise RuntimeError(f"not closed: {why}")
        if remote is not None and thread_ref:
            await remote(thread_ref, by=approver)  # a failure leaves everything open; the dispatcher tells the team
            closed_in = f"{connector} and Athena"
        else:
            closed_in = "Athena only"

        with athena.db.session() as s:
            case = s.get(Case, case_id)
            closing.close(case, actor=approver, identity=athena.identity)  # the person who approved it closes it
            case.waiting_since, case.needs_attention = None, False
            case.last_activity_at = now()
            meta = {k: v for k, v in (case.meta or {}).items() if k not in ("awaiting_approval", "learning_pending")}
            case.meta = {**meta, "no_reply": {"category": category, "reason": reason, "draft_id": draft_id, "by": approver,
                                              "closed_in": closed_in, "closed_at": case.closed_at.isoformat()}}
            for other in s.scalars(select(Draft).where(Draft.case_id == case_id, Draft.status == "pending", Draft.id != draft_id,
                                                       Draft.kind.in_(CUSTOMER_FACING_KINDS))):
                other.status = "superseded"
            for job in s.scalars(select(ScheduledJob).where(ScheduledJob.case_id == case_id, ScheduledJob.status == "pending")):
                job.status = "cancelled"
            note = "" if closed_in != "Athena only" else \
                " This helpdesk can't be closed from Athena, so close the conversation there too."
            s.add(Message(case_id=case_id, direction="internal", author=approver,
                          body=f"Closed without a reply ({category}), approved by {approver}: {reason}.{note}"))
        athena.db.audit(athena.config.organization_id, approver, "case.closed_without_reply", case_id, draft_id=draft_id,
                        category=category, closed_in=closed_in)
        return f"Closed {case_id} without a reply in {closed_in}."

    case_id = {"type": "string"}
    return [
        Tool(PROPOSE, "Propose closing a customer's conversation without replying, when the message needs no answer: spam, "
             "marketing or a sales pitch, a bounce or delivery failure, an automatic reply (out of office, ticket received), "
             "or a customer who ended the conversation (\"thanks, all sorted\"). A person approves it; nothing is sent to "
             "the customer. Never use it for a real question, complaint, request or anything you're unsure about: "
             "draft a reply instead.",
             schema({"case_id": case_id, "category": {"type": "string", "enum": list(CATEGORIES)},
                     "reason": {"type": "string", "description": "For the person approving: why this needs no reply."}},
                    ["case_id", "category", "reason"]),
             propose, Level.DIAGNOSE, "edit"),
        Tool(CLOSE, "Close a conversation without a reply, after a person approved it.",
             schema({"case_id": case_id, "category": {"type": "string"}, "reason": {"type": "string"}}, ["case_id"]),
             close, Level.CUSTOMER, "edit", approved_only=True),
    ]
