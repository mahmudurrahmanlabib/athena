"""Supervisor judgments from Jev, decisions in code (sprint task G, issue #101; features.jev_supervisor, needs jev).

The supervisor's clocks, schedules, auto-assign and notices stay plain code (supervisor.py, owner_sla.py, assign.py).
Where a step needs a judgment about what people wrote, Jev answers a typed question and the table below decides:

| Where (supervisor.py)            | Jev is asked                     | Code decides                                             |
|----------------------------------|----------------------------------|----------------------------------------------------------|
| a follow-up is due (24 h, 72 h)  | followup_useful, fix_worked      | not useful (p < 0.3): no draft. If the fix worked too    |
|   after the code rules passed    |                                  |   (p > 0.7): mark ready to close, drop the other one     |
| the mark job after follow-up 2   | ready_to_close                   | clearly not (p < 0.3): hold the mark, ask a person to look |
| the customer wrote on a case     | fix_worked, ready_to_close       | both yes (p > 0.7): mark ready to close and tell the     |
|   that was resolved              |                                  |   team; a person closes                                  |
| a stall alert is due             | stalled (choice), chasing        | chasing (p > 0.7): the alert says so. Waiting on the     |
|                                  |                                  |   customer (p > 0.7), not chasing (p < 0.3): no alert today |

When follow-up 2 is held back and the fix isn't confirmed, the mark job is scheduled as if it had gone out, so the case
still reaches a person.

Everything else, and every case where Jev can't answer (flag off, no key, over budget, an error) or an answer is
unsettled (between jev.NO and jev.YES), is the deterministic rule as before. Jev only ever holds back a draft or a
notice or adds a mark; it never sends, never changes a status and never closes (closing.py). After one failed ask, Jev
isn't asked again until the next tick, so an outage costs the tick one failed ask and not one per case.

Each judgment is kept on the case, `case.meta["judgments"][<question id>]`, with its confidence and the message it was
made on; the console's case page and the chat bot's cards show it as "Jev: chasing, 0.91". A new customer message
clears them (events.py), so a card never shows a judgment about an older message as current.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from . import jev as J
from .db import Case, Message, now

if TYPE_CHECKING:
    from .config import Config
    from .db import Database
    from .jev import Jev

log = logging.getLogger("athena.jev_supervisor")

FEATURE = "jev_supervisor"
JUDGE_REPLY = "judge_reply"  # scheduled job: the customer wrote on a resolved case (events.py adds it, supervisor.py runs it)
META = "judgments"  # case.meta key
NO_TEXT = "(sent from the helpdesk; its text isn't kept here)"  # a teammate's own reply is recorded without its words

STALLED = {
    "waiting_on_us": "The customer is waiting for our team: an answer, a fix, or a next step from us.",
    "waiting_on_customer": "Our team asked the customer for something (details, access, a test) and they haven't answered.",
    "waiting_on_others": "Everyone is waiting on something outside this conversation: an engineering fix, a release or a third party.",
}

QUESTIONS: dict[str, dict[str, Any]] = {
    "chasing": J.noul("Is the customer in `thread` chasing us: writing again to ask for an update or complain about the wait?",
                      true="'Any update?', 'Hello??', 'Still waiting', or the same question asked again because nobody answered.",
                      false="A first message, new details, an answer to our question, or a thank-you."),
    "fix_worked": J.noul("Did the customer in `thread` say our fix or answer solved their problem?",
                         true="They wrote that it works now, the problem is gone, or thanked us for fixing it.",
                         false="They wrote it still fails, came back, or haven't said whether it worked."),
    "followup_useful": J.noul("Would a short 'is everything still working?' check-in be useful to the customer in `thread` now?",
                              true="The fix was never confirmed, or the problem could come back and they may not tell us.",
                              false="They already confirmed it works, said goodbye, or a check-in would only annoy them."),
    "stalled": J.choice("Who is the conversation in `thread` waiting on now?", STALLED),
    "ready_to_close": J.noul("Is the conversation in `thread` finished, so a person could close it?",
                             true="The problem is solved or the question answered, and nothing is left for us to do.",
                             false="Something is still open: an unanswered question, a problem that came back, a promised step."),
}

# How each answer reads on a card: (yes, no, unsettled) for a yes/no question, the option's words for a choice.
WORDS: dict[str, Any] = {
    "chasing": ("chasing", "not chasing", "maybe chasing"),
    "fix_worked": ("fix worked", "fix not confirmed", "fix unclear"),
    "followup_useful": ("follow-up useful", "follow-up not needed", "follow-up unclear"),
    "ready_to_close": ("ready to close", "not ready to close", "ready to close unclear"),
    "stalled": {"waiting_on_us": "waiting on us", "waiting_on_customer": "waiting on the customer",
                "waiting_on_others": "waiting on others"},
}


def enabled(config: Config) -> bool:
    return config.feature(FEATURE)


# ----- reading an answer -----------------------------------------------------------------------


def probability(answer: J.Answer | None) -> float:
    """A yes/no answer's probability of yes, or a choice's probability of its option (0.5 / 0 when unknown)."""
    if answer is None:
        return 0.5
    if "true" in answer.probabilities:
        return float(answer.probabilities["true"])
    return float(answer.probabilities.get(str(answer.value), answer.confidence))


def yes(answer: J.Answer | None) -> bool:
    return answer is not None and answer.value is True


def no(answer: J.Answer | None) -> bool:
    return answer is not None and answer.value is False


def picked(answer: J.Answer | None, option: str) -> bool:
    """A choice settled on `option` (its probability above jev.YES)."""
    return answer is not None and answer.value == option and probability(answer) > J.YES


def entry(qid: str, answer: J.Answer, message_id: str | None) -> dict[str, Any]:
    """What is kept on the case for one answer. `confidence` is the probability of what the card says."""
    words = WORDS.get(qid)
    if isinstance(words, dict):
        text, conf = words.get(str(answer.value), str(answer.value)), probability(answer)
    else:
        p = probability(answer)
        yes_, no_, unsure = words or ("yes", "no", "unsettled")
        text, conf = {True: (yes_, p), False: (no_, 1 - p)}.get(answer.value, (unsure, p))
    return {"value": answer.value, "text": text, "confidence": round(conf, 2), "reason": answer.reason[:200],
            "message_id": message_id, "at": now().isoformat()}


def judgments_of(case_or_meta: Any) -> dict[str, dict[str, Any]]:
    """The case's stored judgments by question id (tasks K and I read these)."""
    meta = case_or_meta if isinstance(case_or_meta, dict) else (getattr(case_or_meta, "meta", None) or {})
    got = meta.get(META) if isinstance(meta, dict) else None
    return {k: v for k, v in (got or {}).items() if isinstance(v, dict)}


def chips(case_or_meta: Any) -> list[dict[str, str]]:
    """Each judgment for the case page: {words: "Jev: chasing, 0.91", at}."""
    return [{"words": f"Jev: {j.get('text')}, {float(j.get('confidence') or 0):.2f}", "at": str(j.get("at") or "")}
            for j in judgments_of(case_or_meta).values()]


def card_line(case_or_meta: Any) -> str:
    """The same on one line, for a chat card."""
    return " · ".join(c["words"] for c in chips(case_or_meta))


# ----- asking ----------------------------------------------------------------------------------


class SupervisorJudge:
    """Asks Jev for the supervisor and keeps each answer on the case. Every method returns None when nothing was
    answered (flag off, Jev unavailable): the caller then runs its deterministic rule."""

    def __init__(self, db: Database, config: Config, jev: Jev | None):
        self.db = db
        self.config = config
        self.jev = jev
        self._down = False  # Jev failed once in this tick

    @property
    def on(self) -> bool:
        return enabled(self.config) and self.jev is not None and self.jev.enabled

    def new_tick(self) -> None:
        self._down = False

    def state(self, case_id: str, **extra: Any) -> tuple[dict[str, Any], str | None]:
        """What Jev sees: the case's subject, status and resolution, and its last messages (no internal notes, no
        customer details beyond what they wrote). Returns (state, the latest customer message's id)."""
        with self.db.session() as s:
            case = s.get(Case, case_id)
            msgs = list(s.scalars(select(Message).where(Message.case_id == case_id, Message.direction != "internal")
                                  .order_by(Message.created_at.desc()).limit(8)))
            latest = next((m.id for m in msgs if m.direction == "inbound"), None)
            thread = [{"from": "customer" if m.direction == "inbound" else "our team", "text": (m.body or NO_TEXT)[:1500],
                       "at": m.created_at.isoformat(timespec="minutes") if m.created_at else None} for m in reversed(msgs)]
            state: dict[str, Any] = {"subject": case.title if case else "", "status": case.status if case else "",
                                     "resolution": ((case.resolution or "") if case else "")[:1000], "thread": thread,
                                     "now": now().isoformat(timespec="minutes")}
        state.update(extra)
        return state, latest

    async def ask(self, case_id: str, qids: tuple[str, ...], *, purpose: str, **extra: Any) -> dict[str, J.Answer] | None:
        """Ask `qids` about the case in one request, keep the answers on it and audit them (`jev.judged`). Never raises:
        a judgment that fails must not cost the follow-up or alert it was asked for."""
        if not self.on or self._down:
            return None
        try:
            return await self._ask(case_id, qids, purpose=purpose, **extra)
        except Exception:
            log.exception("a supervisor judgment on %s failed", case_id)
            return None

    async def _ask(self, case_id: str, qids: tuple[str, ...], *, purpose: str, **extra: Any) -> dict[str, J.Answer] | None:
        state, message_id = self.state(case_id, **extra)
        answers = await self.jev.ask({q: QUESTIONS[q] for q in qids}, state, purpose=f"supervisor.{purpose}", case_id=case_id)
        if answers is None:
            self._down = True
            return None
        if self.state(case_id)[1] != message_id:
            return None  # the customer wrote while Jev was answering: these answers are about an older conversation
        kept = {qid: entry(qid, a, message_id) for qid, a in answers.items()}
        # A fresh session after the await: intake may have changed the case's meta meanwhile.
        with self.db.session() as s:
            case = s.get(Case, case_id)
            if case is not None:
                case.meta = {**(case.meta or {}), META: {**judgments_of(case), **kept}}
        self.db.audit(self.config.organization_id, "jev", "jev.judged", case_id, purpose=purpose, message_id=message_id,
                      answers={k: {"text": v["text"], "confidence": v["confidence"], "reason": v["reason"]} for k, v in kept.items()})
        return answers


def clear(case: Case) -> None:
    """A new customer message: judgments about the conversation before it no longer stand (in the intake session)."""
    if (case.meta or {}).get(META):
        case.meta = {k: v for k, v in (case.meta or {}).items() if k != META}
