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

import asyncio
import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any
from weakref import WeakValueDictionary

from sqlalchemy import select

from . import jev as J
from . import queue
from .connectors.pager import PageError
from .db import Case, Draft, Message, now
from .db_queue import QueuedAction
from .dispatch import AWAITING_KINDS
from .events import CUSTOMER_FACING_KINDS, SET_ASIDE, UNJUDGED
from .helpdesk import is_team_reply
from .offhours import AUTO, CHASING

if TYPE_CHECKING:
    from .runtime import Athena

log = logging.getLogger("athena.callback")

META = "callback"  # case.meta: {"kind", "said", "message_id", "at", "count"}
STILL_FITS = "still_fits_at"  # draft.meta: the customer's messages up to this time don't make the draft out of date (recheck.py)
RISK = 0.5
MAX_ROUNDS = 3  # times the question is asked again because they wrote more while Jev read

QUESTION = J.choice("The customer in `thread` is waiting for our answer and wrote `message` (one or more messages). What is it?", {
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
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    async def on_message(self, case_id: str) -> str | None:
        """After intake recorded a customer's new message on a case that existed. Returns what was decided, or None when
        this case has neither a holding reply nor anything queued (or alone mode is off).

        One judgment at a time per case, over every message since the last one: an "any update?" right after "it says
        error 500 now" is judged together with it, so it can't put a draft back that misses the error."""
        if not self.athena.offhours.on:
            return None
        lock = self._locks.get(case_id)
        if lock is None:
            lock = self._locks[case_id] = asyncio.Lock()
        async with lock:
            for _ in range(MAX_ROUNDS):
                batch = self._batch(case_id)
                if batch is None:
                    return None
                ids, written, state = batch
                answers = await self.athena.jev.ask({"callback": QUESTION}, state, purpose="callback", case_id=case_id) if self.athena.jev else None
                answer = (answers or {}).get("callback")
                kind = decide(answer)
                if kind == "risk" or set(self._unjudged(case_id)) <= set(ids):
                    break
            else:
                kind = "new_information"  # they are still writing: whatever they add, the case is worked again
            return await self._act(case_id, ids, written, kind, answer)

    def _unjudged(self, case_id: str) -> list[str]:
        with self.db.session() as s:
            case = s.get(Case, case_id)
            return [m["id"] for m in (case.meta or {}).get(UNJUDGED) or []] if case is not None else []

    def _batch(self, case_id: str) -> tuple[list[str], datetime, dict[str, Any]] | None:
        """(the messages to judge, when the last was written, what Jev reads), or None when there is nothing to decide."""
        rows = queue.pending(self.athena, case_id=case_id)
        with self.db.session() as s:
            case = s.get(Case, case_id)
            if case is None:
                return None
            meta = dict(case.meta or {})
            ids = [m["id"] for m in meta.get(UNJUDGED) or []]
            held = (meta.get("holding") or {}).get("status") in ("writing", "sent", "ack")
            if case.status == "closed" or not (held or rows):
                case.meta = {k: v for k, v in meta.items() if k != UNJUDGED}
                return None
            new = list(s.scalars(select(Message).where(Message.id.in_(ids)).order_by(Message.created_at, Message.id)))
            if not new:
                return None  # judged already, together with an earlier one
            msgs = list(s.scalars(select(Message).where(Message.case_id == case_id, Message.direction != "internal")
                                  .order_by(Message.created_at.desc(), Message.id.desc()).limit(8)))
            return ids, max(m.created_at for m in new), {
                "message": "\n\n".join((m.body or "")[:4000] for m in new)[-8000:],
                "thread": [{"from": "customer" if m.direction == "inbound" else "our team", "text": (m.body or "")[:1500]}
                           for m in reversed(msgs)]}

    async def _act(self, case_id: str, ids: list[str], written: datetime, kind: str, answer: J.Answer | None) -> str:
        rows = queue.pending(self.athena, case_id=case_id)  # read again: Jev took a moment, and a person may have decided
        if kind == "chasing" and not self._keep_drafts(case_id, rows, ids, written):
            kind = "new_information"  # nothing drafted is left to wait for a person, so the case is worked again
        said = f"{kind.replace('_', ' ')}, {answer.probabilities.get(str(answer.value), answer.confidence):.2f}" if answer else "no answer: treated as new information"
        with self.db.session() as s:
            case = s.get(Case, case_id)
            had = (case.meta or {}).get(META) or {}
            left = [m for m in (case.meta or {}).get(UNJUDGED) or [] if m["id"] not in ids]
            case.meta = {**{k: v for k, v in (case.meta or {}).items() if k != UNJUDGED}, **({UNJUDGED: left} if left else {}),
                         META: {"kind": kind, "said": said, "message_id": ids[-1], "count": int(had.get("count") or 0) + 1,
                                "at": now().isoformat(timespec="seconds") + "Z"}}
            case.needs_attention = kind != "chasing"
        self.db.audit(self.athena.config.organization_id, AUTO, "callback.judged", case_id, kind=kind, message_id=ids[-1],
                      messages=len(ids), reason=answer.reason if answer else "Jev unavailable")
        try:
            if kind == "chasing":
                for row in queue.pending(self.athena, case_id=case_id):
                    queue.add(self.athena, case_id=case_id, kind=row.kind, level=row.level, priority=row.priority + CHASING,
                              reason=row.reason if "chasing" in row.reason else f"{row.reason}; the customer is chasing")
                if any(r.state == "shown" for r in rows):  # its card is out already: say so in the same thread
                    await self.athena.dispatcher.notify_team("The customer asked for an update. The draft above still fits and waits for you.",
                                                             case=case_id, kind="shift_start")
            else:
                for row in rows:  # what waited no longer fits: it goes, and the new draft gets its own row
                    if self._waits_on_customer(row):
                        queue.settle(self.athena, row.id, "withdrawn", by=AUTO, note=f"the customer wrote again: {kind}")
        finally:
            if kind == "risk":  # whatever became of the queue, a person is called
                await self._call_person(case_id)
        return kind

    def _waits_on_customer(self, row: Any) -> bool:
        """This row holds a message to the customer, not an action or an issue (those stand whatever they write)."""
        with self.db.session() as s:
            d = s.get(Draft, row.draft_id) if row.draft_id else None
            return d is not None and d.kind in CUSTOMER_FACING_KINDS

    def _keep_drafts(self, case_id: str, rows: list[Any], ids: list[str], written: datetime) -> bool:
        """Put the queued drafts these messages set aside back in review, unchanged (same revision and hash, so cards
        already posted still work). Never one a teammate's answer, a check or a newer draft took out. False when nothing
        waits for a person any more."""
        kept = False
        with self.db.session() as s:
            for row in rows:
                d = s.get(Draft, row.draft_id) if row.draft_id else None
                if d is not None and d.kind == "action" and d.status == "pending":
                    kept = True  # intake leaves an action in review: it still waits, higher in the queue
                if d is None or d.kind not in AWAITING_KINDS:
                    continue
                # A teammate may have edited it since it was queued: their revision is the one that waits.
                d = s.scalars(select(Draft).where(Draft.thread_key == d.thread_key).order_by(Draft.revision.desc())).first()
                meta = dict(d.meta or {})
                if meta.get("withdrawn") or not (d.status == "pending" or (d.status == "superseded" and meta.get(SET_ASIDE) in ids)):
                    continue
                if any(is_team_reply(m) for m in s.scalars(select(Message).where(
                        Message.case_id == case_id, Message.direction == "outbound", Message.created_at >= d.created_at))):
                    continue  # it was answered in the helpdesk after this was written
                d.status = "pending"
                d.meta = {**{k: v for k, v in meta.items() if k != SET_ASIDE}, STILL_FITS: written.isoformat()}
                s.get(QueuedAction, row.id).draft_id = d.id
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
