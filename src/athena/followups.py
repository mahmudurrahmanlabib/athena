"""When a resolved case gets no follow-up (issue #86).

The supervisor drafts a "just checking in" and a "final check" after a customer case is resolved (supervisor.py). Those
only make sense for a real support conversation the team answered. A newsletter, an autoresponder, spam, or a message
nobody on the team ever replied to gets nothing: the reviewer would only dismiss the draft, and if it were approved
it would land in a no-reply mailbox or on a mailing list.

Intake records whether a case's inbound mail looks automated (`note_inbound`, from the mail headers the connector
passes and the sender's address); the scheduler asks `skip_reason` right before it would draft.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from sqlalchemy import select

from .db import Case, Customer, Draft, Message
from .helpdesk import is_team_reply, resolved_unseen

# The mail headers a connector passes on (payload "headers") so intake can tell an automated message from a person's.
AUTOMATION_HEADERS = ("Auto-Submitted", "Precedence", "List-Unsubscribe", "List-Id", "X-Autoreply", "X-Autorespond")
# Sender addresses nobody reads: noreply@, no-reply@, do-not-reply@, mailer-daemon@ ...
_NO_REPLY_SENDER = re.compile(r"^(?:no[-_.]?reply|do[-_.]?not[-_.]?reply|mailer[-_.]daemon|postmaster|bounces?)(?:[-+._].*)?@",
                              re.IGNORECASE)
AUTOMATED = "automated_inbound"  # case.meta: why the first automated inbound message looked automated
PERSON = "person_inbound"  # case.meta: True once an inbound message did not look automated
CATEGORIES = ("spam", "marketing", "bounce", "auto_reply", "no_reply", "no_reply_needed")  # a case category that means "not a support request"


def automated_reason(headers: Mapping[str, Any] | None, sender: str | None) -> str | None:
    """Why an inbound message looks sent by a machine (an autoresponder, a mailing list, a no-reply address), or None."""
    h = {str(k).strip().lower(): str(v or "").strip() for k, v in (headers or {}).items()}
    auto = h.get("auto-submitted", "").lower()
    if auto and auto != "no":
        return f"Auto-Submitted: {auto[:60]}"
    if h.get("precedence", "").lower() in ("bulk", "list", "junk"):
        return f"Precedence: {h['precedence'].lower()}"
    if h.get("list-unsubscribe") or h.get("list-id"):
        return "a mailing list (List-Unsubscribe)" if h.get("list-unsubscribe") else "a mailing list (List-Id)"
    if any(h.get(k, "").lower() not in ("", "no", "false", "0") for k in ("x-autoreply", "x-autorespond")):
        return "an autoresponder (X-Autoreply)"
    if sender and _NO_REPLY_SENDER.match(sender.strip()):
        return f"sent from a no-reply address ({sender.strip()[:120]})"
    return None


def note_inbound(case: Case, headers: Mapping[str, Any] | None, sender: str | None, *, person_counts: bool = True) -> None:
    """Record on the case whether this inbound message looked automated (in the intake session). `person_counts`
    False: a message that doesn't look automated is not taken as a person writing (an address not yet confirmed)."""
    why = automated_reason(headers, sender)
    meta = dict(case.meta or {})
    if why is None:
        if meta.get(PERSON) or not person_counts:
            return
        meta[PERSON] = True
    elif AUTOMATED in meta:
        return
    else:
        meta[AUTOMATED] = why
    case.meta = meta


def skip_reason(s: Any, case: Case) -> str | None:
    """Why this resolved case gets no follow-up, or None to draft one (session `s`)."""
    from .no_reply import closed_quietly  # no_reply imports events, which imports this module

    meta = case.meta or {}
    if resolved_unseen(case):  # issue #180: a background run resolved it before any person looked at it
        return "it was brought in and no person has acted on it since"
    if closed_quietly(case):  # closed without a reply, and the customer hasn't written since
        return f"it was closed as needing no reply ({(meta.get('no_reply') or {}).get('category') or 'no reply needed'})"
    if str(case.category or "").strip().lower() in CATEGORIES:
        return f"it is marked as {case.category}"
    if meta.get(AUTOMATED) and not meta.get(PERSON):
        return f"its messages look automated: {meta[AUTOMATED]}"
    customer = s.get(Customer, case.customer_id) if case.customer_id and not meta.get(PERSON) else None
    if customer is not None and (why := automated_reason(None, customer.email)) is not None:
        return f"its messages look automated: {why}"  # a case from before intake recorded what its mail looked like
    if not _team_replied(s, case.id):
        return "the team never replied on it"
    return None


def _team_replied(s: Any, case_id: str) -> bool:
    """A teammate replied in the helpdesk, or an answer Athena sent went out. An acknowledgment, a survey or an earlier
    follow-up is not a reply: `first_response_at` alone can't tell, since an acknowledgment may set it."""
    from .dispatch import ANSWER_KINDS

    if s.scalars(select(Draft.id).where(Draft.case_id == case_id, Draft.status == "sent", Draft.kind.in_(ANSWER_KINDS)).limit(1)).first():
        return True
    return any(is_team_reply(m) for m in s.scalars(select(Message).where(Message.case_id == case_id, Message.direction == "outbound")))
