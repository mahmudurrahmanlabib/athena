"""One typed look at a customer's new message before anything goes out by itself (features.night_reply, urgent_wake).

Jev is sent what its triage sends (jev_triage.py: the subject, the message, a short thread, the product names) and
answers yes/no questions with a probability, and how urgent it is. It decides nothing: the first reply
(first_reply.py), the questions at night (night.py) and the page at night (urgent.py) read the answers and decide.

Each message is judged once; what was said is kept in kv `first_look` (case id -> the message and the numbers). `look`
returns None when both flags are off or Jev can't answer, and None always means: behave as if this didn't exist.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from . import jev as J
from . import jev_triage
from .db import Case

if TYPE_CHECKING:
    from .runtime import Athena

NS = "first_look"
FLAGS = ("night_reply", "urgent_wake")
_SHARED = ("spam", "no_reply", "security_risk", "data_risk", "urgency")  # one wording with the triage

EXTRA: dict[str, dict[str, Any]] = {
    "outage": J.noul("Does `message` say the customer's live site, store or service is down or unusable right now?",
                     true="Their site doesn't load, shows a server error to visitors, or can't be used at all at the moment.",
                     false="One feature misbehaves, it is over, it is planned work, or it is a question."),
    "payment": J.noul("Does `message` say payments are failing or the customer is being charged wrongly right now?",
                      true="Checkout or payouts fail, they can't pay, or they are charged twice or for something they don't have.",
                      false="A question about prices, plans or invoices, or nothing about payments."),
    "needs_info": J.noul("Does our team need more from the customer before it can start on `message`?",
                         true="It doesn't say which site or account, what they did, or what they see, and that is needed to begin.",
                         false="It has what is needed to start, or it is a question that can be answered as it is."),
    "refund_or_legal": J.noul("Does `message` ask for money back or to cancel, or mention legal action?",
                              true="A refund, a cancellation or a chargeback, or lawyers, regulators or a legal complaint.",
                              false="None of these."),
}


def questions() -> dict[str, dict[str, Any]]:
    shared = jev_triage.questions([])
    return {**{q: shared[q] for q in _SHARED}, **EXTRA}


async def look(athena: Athena, case: Case) -> dict[str, Any] | None:
    """The answers about this case's latest customer message: a probability of yes per question, and "urgency" (sev1 to
    sev4). None: no answer, so behave as today."""
    if not any(athena.config.feature(f) for f in FLAGS) or athena.jev is None:
        return None
    state, message_id, _ = athena.triage.state(case.id)
    if message_id is None:
        return None
    had = athena.db.kv_get(NS, case.id)
    if isinstance(had, dict) and had.get("message") == message_id:
        return had["answers"]
    got = await athena.jev.ask(questions(), state, purpose="first_look", case_id=case.id)
    if got is None:
        return None  # not remembered: Jev may answer the next time someone asks
    answers = {q: a.value if q == "urgency" else round(float(a.probabilities.get("true", 0.5)), 3) for q, a in got.items()}
    athena.db.kv_set(NS, case.id, {"message": message_id, "answers": answers})
    athena.db.audit(athena.config.organization_id, "jev", "first_look.sorted", case.id, message_id=message_id, answers=answers)
    return answers


def yes(answers: dict[str, Any], question: str) -> bool:
    """A clear yes. Neither yes() nor no() holds while an answer is unsettled."""
    return float(answers.get(question, 0.5)) > J.YES


def no(answers: dict[str, Any], question: str) -> bool:
    return float(answers.get(question, 0.5)) < J.NO


def needs_nothing(answers: dict[str, Any] | None) -> str | None:
    """Why this message gets no first reply, or None. As in the triage, a possible security or data risk is never
    set aside as spam."""
    if answers is None or not (no(answers, "security_risk") and no(answers, "data_risk")):
        return None
    return next((words for q, words in (("spam", "it reads as spam"), ("no_reply", "it leaves nothing to answer")) if yes(answers, q)), None)
