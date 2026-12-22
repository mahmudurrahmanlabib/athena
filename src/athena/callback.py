"""The callback: a customer writes again after a holding reply, or while a draft is queued (sprint task K, issue #106).

Intake sets every waiting customer draft aside when a customer writes, whatever channel it came through. Then Jev says
what the new message is, and code decides:

| Jev says             | What happens                                                                            |
|----------------------|-----------------------------------------------------------------------------------------|
| chasing (p > 0.7)    | the queued draft still fits: it waits again, higher in the queue; no second holding reply |
| risk (p > 0.5)       | the security, data or legal kind: a person is called now (the pager), or the team is told |
| new information      | the old draft stays withdrawn; the case is worked again with the new message               |
| anything unsettled   | as new information: a reply that may miss something is never the one that waits            |

Jev unavailable: as new information, which is what Athena did before.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from . import jev as J
from . import queue
from .connectors.pager import PageError
from .db import Case, Draft, Message, now
from .dispatch import AWAITING_KINDS
from .offhours import AUTO, CHASING

if TYPE_CHECKING:
    from .runtime import Athena

log = logging.getLogger("athena.callback")

META = "callback"  # case.meta: {"kind", "said", "message_id", "at", "count"}
STILL_FITS = "still_fits_at"  # draft.meta: the customer's messages up to this time don't make the draft out of date (recheck.py)
RISK = 0.5

QUESTION = J.choice("The customer in `thread` is waiting for our answer and wrote `message`. What is `message`?", {
    "chasing": "Only asks for an update or says they are still waiting. It adds no new fact, question or request.",
    "new_information": "Adds something: a detail, an error, a new question or request, a correction, or says it works now.",
    "risk": "Reports lost or exposed data, leaked credentials, a hacked site or account, or threatens legal action.",
})


def decide(answer: J.Answer | None) -> str:
    """chasing | new_information | risk, in code."""
    if answer is None:
        return "new_information"
    if answer.probabilities.get("risk", 1.0 if answer.value == "risk" else 0.0) > RISK:
        return "risk"
    if answer.value == "chasing" and answer.probabilities.get("chasing", answer.confidence) > J.YES:
        return "chasing"
    return "new_information"


class Callback:
    def __init__(self, athena: Athena):
        self.athena = athena
        self.db = athena.db

    def _waiting(self, case_id: str) -> tuple[bool, list[Any]]:
        """(this case is one the callback is for, its open queue rows)."""
        rows = queue.pending(self.athena, case_id=case_id)
        with self.db.session() as s:
            case = s.get(Case, case_id)
            held = ((case.meta or {}).get("holding") or {}).get("status") in ("sent", "ack") if case is not None else False
            return bool(case is not None and case.status != "closed" and (held or rows)), rows

    async def on_message(self, case_id: str) -> str | None:
        """After intake recorded a customer's new message on a case that existed. Returns what was decided, or None when
        this case has neither a holding reply nor anything queued (or alone mode is off)."""
        if not self.athena.offhours.on:
            return None
        ours, rows = self._waiting(case_id)
        if not ours:
            return None
        with self.db.session() as s:
            msgs = list(s.scalars(select(Message).where(Message.case_id == case_id, Message.direction != "internal")
                                  .order_by(Message.created_at.desc(), Message.id.desc()).limit(8)))
            latest = next((m for m in msgs if m.direction == "inbound"), None)
            if latest is None:
                return None
            message_id, written = latest.id, max(latest.created_at, now())
            seen = ((s.get(Case, case_id).meta or {}).get(META) or {}).get("message_id")
            state = {"message": (latest.body or "")[:4000],
                     "thread": [{"from": "customer" if m.direction == "inbound" else "our team", "text": (m.body or "")[:1500]}
                                for m in reversed(msgs)]}
        if seen == message_id:
            return None
        answers = await self.athena.jev.ask({"callback": QUESTION}, state, purpose="callback", case_id=case_id) if self.athena.jev else None
        answer = (answers or {}).get("callback")
        kind = decide(answer)
        if kind == "chasing" and not self._keep_drafts(case_id, rows, written):
            kind = "new_information"  # nothing drafted is left to wait for a person, so the case is worked again
        said = f"{kind.replace('_', ' ')}, {answer.probabilities.get(str(answer.value), answer.confidence):.2f}" if answer else "no answer: treated as new information"
        with self.db.session() as s:
            case = s.get(Case, case_id)
            had = (case.meta or {}).get(META) or {}
            case.meta = {**(case.meta or {}), META: {"kind": kind, "said": said, "message_id": message_id, "count": int(had.get("count") or 0) + 1,
                                                     "at": now().isoformat(timespec="seconds") + "Z"}}
            case.needs_attention = kind != "chasing"
        self.db.audit(self.athena.config.organization_id, AUTO, "callback.judged", case_id, kind=kind, message_id=message_id,
                      reason=answer.reason if answer else "Jev unavailable")
        if kind == "chasing":
            for row in rows:
                queue.add(self.athena, case_id=case_id, kind=row.kind, level=row.level, priority=row.priority + CHASING,
                          reason=row.reason if "chasing" in row.reason else f"{row.reason}; the customer is chasing")
            if any(r.state == "shown" for r in rows):  # its card is out already: say so in the same thread
                await self.athena.dispatcher.notify_team("The customer asked for an update. The draft above still fits and waits for you.",
                                                         case=case_id, kind="shift_start")
        else:
            for row in rows:  # what waited no longer fits: it goes, and the new draft gets its own row
                if row.kind == "reply":
                    queue.mark(self.athena, row.id, "withdrawn", by=AUTO, note=f"the customer wrote again: {kind}")
        if kind == "risk":
            await self._call_person(case_id)
        return kind

    def _keep_drafts(self, case_id: str, rows: list[Any], written: Any) -> bool:
        """Put the queued drafts intake just set aside back in review, unchanged (same revision and hash, so cards already
        posted still work). False when nothing waits for a person any more."""
        kept = False
        with self.db.session() as s:
            for row in rows:
                d = s.get(Draft, row.draft_id) if row.draft_id else None
                if d is not None and d.kind == "action" and d.status == "pending":
                    kept = True  # intake leaves an action in review: it still waits, higher in the queue
                if d is None or d.kind not in AWAITING_KINDS:
                    continue
                newest = s.scalars(select(Draft.id).where(Draft.thread_key == d.thread_key).order_by(Draft.revision.desc())).first()
                if d.status not in ("superseded", "pending") or newest != d.id or (d.meta or {}).get("withdrawn"):
                    continue
                d.status = "pending"
                d.meta = {**(d.meta or {}), STILL_FITS: written.isoformat()}
                case = s.get(Case, case_id)
                case.meta = {**(case.meta or {}), "awaiting_approval": True}
                kept = True
        return kept

    async def _call_person(self, case_id: str) -> None:
        reason = "A customer waiting for an answer reports a data, security or legal risk"
        if self.athena.pager.enabled:
            try:
                await self.athena.pager.page(case_id, reason, actor=AUTO)
                return
            except PageError as e:
                log.warning("could not page for %s: %s", case_id, e)
        await self.athena.dispatcher.notify_team(f"{reason}. Nobody could be called: open the case now.", case=case_id, kind="risk_flag")
