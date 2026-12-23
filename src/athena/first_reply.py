"""The first reply, in one person's name, without waiting for them (`features: {first_reply: true}`, off by default).

The owner's rule (2026-12-23): a new ticket or chat goes to them at once and the customer hears back at once. When the
question is easy enough to settle in one reply, that reply is the answer. Otherwise it is a short "I'm looking into it",
and Athena's real answer waits for their approval in Slack or Telegram.

Every tick (plain code, no model), for customer cases of `first_reply.products` opened since the feature came on:
1. Nobody owns it: `first_reply.person` takes it, in Athena and in the helpdesk (owner_sla.take). Someone else's stays theirs.
2. Athena has `ticket_wait_minutes` / `chat_wait_minutes` to write an answer that auto-send clears (autosend.py: routine
   questions, verified knowledge, a passed claim check, nothing risky). That one goes out as the first reply.
3. No such answer in time, or one that must wait for a person: the fixed text below goes out as them. It answers
   nothing, so the customer's wait and its alerts go on, and it never takes the place of the answer.

It is sent through the approval a click makes, recorded as theirs with via "auto_send", so scope, clearance and the audit
log apply. It needs their own auto-send choice to be on, stops while an Admin has paused auto-send, and never goes to an
automated sender, to a public thread, twice on a case, after a teammate answered, or on a ticket brought in from the
helpdesk while its customer was already waiting (issue #180: neither taken nor greeted). One try per case: a failed send is
reported (delivery_failed) and left to a person.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import select

from . import autosend
from .db import Case, Customer, Draft, Product, now
from .db_autosend import AutoSend
from .dispatch import AUTO_SEND, FIRST, DispatchError, has_reply_channel
from .events import OPEN_STATUSES
from .followups import AUTOMATED, CATEGORIES, PERSON, automated_reason
from .helpdesk import brought_in_wait
from .owner_sla import CHAT_TYPES, SlaError, take
from .policy import Level
from .profile import get_profile

if TYPE_CHECKING:
    from .runtime import Athena

log = logging.getLogger("athena.first_reply")

FEATURE = "first_reply"
NS = "first_reply"  # "since" -> when it came on; case id -> what was done about its first reply


async def tick(athena: Athena, at: datetime | None = None) -> dict[str, int] | None:
    config = athena.config
    mine = config.first_reply
    if not config.feature(FEATURE) or not mine.person or not mine.products:
        return None
    at = at or now()
    since = athena.db.kv_get(NS, "since")
    if since is None:  # cases from before it came on are left alone: customers there may have waited for days
        athena.db.kv_set(NS, "since", at.isoformat())
        return {"taken": 0, "sent": 0}
    after = max(datetime.fromisoformat(since), at - timedelta(hours=mine.max_age_hours))
    with athena.db.session() as s:
        cases = list(s.scalars(select(Case).join(Product, Product.id == Case.product_id).where(
            Case.org_id == config.organization_id, Case.kind == "customer", Case.status.in_(OPEN_STATUSES),
            Case.created_at >= after, Case.waiting_since.is_not(None), Product.slug.in_(mine.products))
            .order_by(Case.created_at)))
    stats = {"taken": 0, "sent": 0}
    for case in cases:
        if athena.db.kv_get(NS, case.id) is not None:
            continue
        try:
            took, sent = await _one(athena, case, at)
        except Exception:  # noqa: BLE001 - one case never keeps the next customer waiting
            log.exception("first reply on %s failed", case.id)
            _done(athena, case, "error")
            continue
        stats["taken"] += took
        stats["sent"] += sent
    return stats


async def _one(athena: Athena, case: Case, at: datetime) -> tuple[int, int]:
    mine = athena.config.first_reply
    if brought_in_wait(case):
        # Issue #180: open in the helpdesk before Athena brought it in, the customer waiting since then. Like a case from
        # before the feature came on, it is a person's: a greeting now would come late, and its owner stays as it is.
        _done(athena, case, "brought_in")
        return 0, 0
    conn = athena.connectors.get(case.connector)
    if (conn is None or "deliver" not in conn.capabilities or not conn.auto_acknowledge
            or not has_reply_channel(case.thread_ref, case.meta) or (case.meta or {}).get("inbound_endpoint")):
        _done(athena, case, "no_channel")
        return 0, 0
    took = 0
    if not case.assignee:
        try:
            await take(athena, case.id, mine.person)
        except SlaError as e:
            _done(athena, case, "not_theirs", str(e))
            return 0, 0
        with athena.db.session() as s:
            case = s.get(Case, case.id)
        took = int(case.assignee == mine.person)
    if case.assignee != mine.person:
        _done(athena, case, "someone_elses")
        return took, 0
    with athena.db.session() as s:
        customer = s.get(Customer, case.customer_id) if case.customer_id else None
        written = autosend.already_written_to(s, case.id)
        planned = s.scalar(select(AutoSend.id).where(AutoSend.case_id == case.id, AutoSend.status.in_(("scheduled", "sending"))).limit(1))
        waits = s.scalar(select(Draft).where(Draft.case_id == case.id, Draft.status == "pending",
                                                Draft.kind.in_(autosend.KINDS)).order_by(Draft.created_at.desc()).limit(1))
    if written:
        _done(athena, case, "already_answered")
        return took, 0
    if planned:
        return took, 0  # the full answer is on its way (autosend.py); should it be held after all, the next tick sees that
    chat = conn.type in CHAT_TYPES
    minutes = mine.chat_wait_minutes if chat else mine.ticket_wait_minutes
    if at < case.created_at + timedelta(minutes=minutes):
        if waits is None:
            return took, 0  # Athena is still working on an answer
        if athena.supervisor.autosend.evaluate(waits, case, at=at).reason in ("", "not_verified"):
            return took, 0  # it may yet go out as the answer: its claim check is running, or it is about to be scheduled
    meta = case.meta or {}
    machine = meta.get(AUTOMATED) if not meta.get(PERSON) else None
    machine = machine or automated_reason(None, customer.email if customer else None)
    if machine or str(case.category or "").strip().lower() in CATEGORIES:
        _done(athena, case, "automated", str(machine or case.category))
        return took, 0
    profile = get_profile(athena.db, mine.person)
    if profile.auto_send == "off" or not profile.auto_send_permitted or autosend.paused(athena.db):
        return took, 0  # not remembered: turned back on in time, it still goes
    name = (customer.name or "").split(" ")[0] if customer and customer.name else "there"
    text = (mine.chat_text if chat else mine.ticket_text).replace("{customer_name}", name)
    # Remembered before it is sent, so a crash half way can't greet the customer twice.
    _done(athena, case, "sent")
    dispatcher = athena.dispatcher
    draft = dispatcher.create_draft(kind="ack", body=text, case_id=case.id, required_level=Level.CUSTOMER,
                                    created_by="policy:first_reply", meta={"act_as": mine.person, "stage": FIRST})
    try:
        sent = await dispatcher.approve(draft.id, mine.person, revision=draft.revision, content_hash=draft.content_hash,
                                        via=AUTO_SEND, note=FEATURE, strict_helpdesk_check=True)
    except DispatchError as e:
        _done(athena, case, "refused", str(e))
        try:  # it must not wait for approval: by the time someone presses the button, it would be a late greeting
            dispatcher.withdraw(draft.id, actor="athena", code="first_reply", via=FEATURE, reason=f"not sent: {e}",
                                statuses=("pending", "approved"))
        except Exception:  # noqa: BLE001 - already failed or set aside
            log.debug("nothing to withdraw for %s", draft.id)
        return took, 0
    return took, int(sent.status == "sent")


def _done(athena: Athena, case: Case, what: str, why: str = "") -> None:
    athena.db.kv_set(NS, case.id, {"what": what, "at": now().isoformat(timespec="seconds")})
    if what not in ("no_channel", "already_answered"):
        athena.db.audit(athena.config.organization_id, "athena", f"first_reply.{what}", case.id, person=athena.config.first_reply.person,
                        **({"why": why[:300]} if why else {}))

