"""Sort, then route (sprint task F, issue #100): Jev answers typed questions about a customer's new message before any
Brain run, and code decides what happens.

Every step has one owner: Jev sorts (spam? no reply needed? which product? how urgent? what level is the next action?
a security or data risk? does it need a deep look?), and the table in `route()` decides:

| Jev says                                          | Route                                                |
|---------------------------------------------------|------------------------------------------------------|
| can't answer (off, no key, over budget, an error) | fallback: today's path, the Brain decides            |
| security or data risk not ruled out (p >= 0.3)    | brain; deep when the risk is likely (p > 0.7)        |
| spam (p > 0.7)                                    | mark spam: no Brain run, a person closes (closing.py) |
| no reply needed (p > 0.7)                         | mark no_reply: no Brain run, a person closes         |
| a verified knowledge answer matches               | kb: that entry is adapted (knowledge_answers.py)     |
| anything else                                     | brain; deep for sev1, an L4/L5 action, or a deep look |

The questions live in QUESTIONS, the thresholds in jev.YES / jev.NO. `jev_triage` (athena.yaml) is the switch:
- off (default): nothing is asked;
- shadow: Jev is asked and its route recorded next to what the Brain then did (audit `jev.triage` and `jev.shadow`),
  and nothing else changes: the Brain runs as today;
- on: the route is followed. A mark never closes a case; a person does.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from . import jev as J
from .db import Case, Draft, Message, now
from .products import ProductStore

if TYPE_CHECKING:
    from .runtime import Athena

log = logging.getLogger("athena.jev_triage")

NS = "jev_triage"  # kv: the last message triaged per case, so a rerun doesn't ask again

URGENCY = {
    "sev1": "Something is down or broken for many users right now, or money or data is being lost.",
    "sev2": "A core feature is broken for this customer and they can't work around it.",
    "sev3": "Something is wrong or confusing, but the customer can still work.",
    "sev4": "A question, a how-to, or a request with no time pressure.",
}
LEVELS = {  # policy.Level, as what the team's next step would be
    "read_only": "Look something up and tell the team; nothing changes anywhere.",
    "internal_note": "Write an internal note or tag the ticket; the customer sees nothing.",
    "team_notice": "Tell the team or a person urgently; the customer sees nothing.",
    "customer_reply": "Reply to the customer.",
    "production_change": "Change something in production for the customer: a setting, a plan, a refund, a deploy.",
    "destructive": "Delete data, rotate credentials or restore over live data.",
}
LEVEL_NUMBER = {name: i for i, name in enumerate(LEVELS)}


def questions(products: list[str]) -> dict[str, dict[str, Any]]:
    """Every question asked about one message, in one request (they share the state). Option names are sent to Jev."""
    q: dict[str, dict[str, Any]] = {
        "spam": J.noul("Is `message` spam: a promotion, a link or SEO offer, or junk not written by a customer about our product?",
                       true="A cold sales pitch, a guest-post or backlink offer, a scam, or gibberish.",
                       false="A customer or prospect writing about our product, even briefly or angrily."),
        "no_reply": J.noul("Does `message` leave nothing for our team to answer or do?",
                           true="A thank-you, an 'ok, got it', an auto-reply or out-of-office, or a closing remark.",
                           false="A question, a problem report, a request, or a follow-up that asks for something."),
        "urgency": J.choice("How urgent is the problem in `message` for this customer?", URGENCY),
        "action": J.choice("What would our team's next step on `message` most likely be?", LEVELS),
        "security_risk": J.noul("Does `message` report a security problem with the customer's site or account?",
                                true="A hacked site, malware, a vulnerability, a suspicious login, or exposed credentials.",
                                false="A bug, a question or a request with no security angle."),
        "data_risk": J.noul("Is the customer's data at risk of loss or exposure in `message`?",
                            true="Lost or deleted data, a failed backup or restore, or data visible to the wrong people.",
                            false="Their data is safe; the problem is elsewhere."),
        "deep": J.noul("Would answering `message` need an investigation across logs, code or several systems?",
                       true="The cause is unknown and has to be found by looking at logs, code, servers or data.",
                       false="A known answer, a how-to, or a request the team can act on directly."),
    }
    if products:
        q["names_product"] = J.noul("Is `message` about one of the products in `products`?",
                                    true="It names or clearly describes one of them.",
                                    false="It names none of them and could be about anything.")
        q["product"] = J.choice("Which product in `products` is `message` about?", {p: f"The product {p}." for p in products})
    return q


@dataclass
class Route:
    kind: str  # fallback | mark | kb | brain
    mark: str | None = None  # spam | no_reply (kind mark)
    model: str = "default"  # default | deep: the hint the model router (task B) reads from case.meta.route
    knowledge_id: str | None = None
    severity: str | None = None
    product: str | None = None
    level: int | None = None
    why: list[str] = field(default_factory=list)

    def words(self) -> str:
        head = {"fallback": "fallback: the Brain decides", "mark": f"mark {self.mark}", "kb": f"knowledge {self.knowledge_id}",
                "brain": f"brain ({self.model})"}[self.kind]
        return f"{head}; " + "; ".join(self.why) if self.why else head


def p(answers: dict[str, J.Answer], qid: str) -> float:
    """A yes/no answer's probability of yes (0.5 when it wasn't asked)."""
    a = answers.get(qid)
    return float(a.probabilities.get("true", 0.5)) if a is not None else 0.5


def route(answers: dict[str, J.Answer] | None, *, kb_hit: dict[str, Any] | None = None) -> Route:
    """The decision, in code. Every combination of answers has an outcome; an unsettled answer (between NO and YES)
    never marks or skips anything."""
    if answers is None:
        return Route("fallback", why=["Jev unavailable"])
    urgency = answers["urgency"].value if "urgency" in answers else None
    level = LEVEL_NUMBER.get(answers["action"].value) if "action" in answers else None
    product = answers["product"].value if "product" in answers and p(answers, "names_product") > J.YES else None
    facts = {"severity": urgency, "product": product, "level": level}
    risk = max(p(answers, "security_risk"), p(answers, "data_risk"))
    if risk >= J.NO:
        deep = risk > J.YES or p(answers, "deep") > J.YES
        return Route("brain", model="deep" if deep else "default", **facts,
                     why=[f"security/data risk not ruled out (p={risk:.2f})"])
    if p(answers, "spam") > J.YES:
        return Route("mark", mark="spam", **facts, why=[f"spam (p={p(answers, 'spam'):.2f})"])
    if p(answers, "no_reply") > J.YES:
        return Route("mark", mark="no_reply", **facts, why=[f"no reply needed (p={p(answers, 'no_reply'):.2f})"])
    if kb_hit:
        return Route("kb", knowledge_id=str(kb_hit.get("id") or ""), **facts, why=["a verified knowledge answer matches"])
    why = []
    if urgency == "sev1":
        why.append("sev1")
    if level is not None and level >= 4:
        why.append(f"next action is L{level}")
    if p(answers, "deep") > J.YES:
        why.append(f"needs a deep look (p={p(answers, 'deep'):.2f})")
    return Route("brain", model="deep" if why else "default", **facts, why=why)


class JevTriage:
    def __init__(self, athena: Athena):
        self.athena = athena
        self.db = athena.db
        self.config = athena.config

    @property
    def mode(self) -> str:
        return self.config.jev_triage

    def state(self, case_id: str) -> tuple[dict[str, Any], str | None, list[str]]:
        """What Jev sees: the customer's latest message, a short thread for context, and the product names. Returns
        (state, the latest message's id, product names)."""
        with self.db.session() as s:
            case = s.get(Case, case_id)
            msgs = list(s.scalars(select(Message).where(Message.case_id == case_id, Message.direction != "internal")
                                  .order_by(Message.created_at.desc()).limit(6)))
            latest = next((m for m in msgs if m.direction == "inbound"), None)
            thread = [{"from": "customer" if m.direction == "inbound" else "our team", "text": (m.body or "")[:1500]}
                      for m in reversed(msgs)]
            title = case.title if case else ""
        products = [pr.name for pr in ProductStore(self.db).all() if pr.name][:10]
        state: dict[str, Any] = {"subject": title, "message": (latest.body if latest else "")[:4000], "thread": thread}
        if products:
            state["products"] = products
        return state, (latest.id if latest else None), products

    async def before_run(self, case_id: str) -> Route | None:
        """Before a Brain run on a customer case. Returns the route to follow (mode on), or None: run the Brain as today
        (mode off or shadow, or this message was already triaged)."""
        if self.mode == "off":
            return None
        with self.db.session() as s:
            case = s.get(Case, case_id)
            if case is None or case.kind != "customer" or case.waiting_since is None:
                return None
        state, message_id, products = self.state(case_id)
        if message_id is None:
            return None
        if self.db.kv_get(NS, case_id) == message_id:
            # Already triaged. A case Jev marked stays without a Brain run when something flags it again (the stall
            # watchdog, a sweep) until the customer writes again, which unmarks it (events.py), or a person does.
            return self._standing_mark(case_id)
        self.db.kv_set(NS, case_id, message_id)
        answers = await self.athena.jev.ask(questions(products), state, purpose="triage", case_id=case_id)
        kb_hit = None
        if answers is not None:
            kb_hit = self._verified_answer(case_id, state["message"], answers)
        decided = route(answers, kb_hit=kb_hit)
        detail = {"mode": self.mode, "message_id": message_id, "route": asdict(decided),
                  "answers": {k: a.reason for k, a in (answers or {}).items()}}
        self.db.audit(self.config.organization_id, "jev", "jev.triage", case_id, **detail)
        if self.mode == "shadow":
            self.db.kv_set(NS, f"shadow:{case_id}", {"route": asdict(decided), "at": now().isoformat()})
            return None
        return decided

    def _verified_answer(self, case_id: str, message: str, answers: dict[str, J.Answer]) -> dict[str, Any] | None:
        """A verified entry that answers the message (features.knowledge_answers): of the case's product, else the one
        Jev named, and never another customer's."""
        if not self.config.feature("knowledge_answers"):
            return None
        from .knowledge import best_verified_answer

        with self.db.session() as s:
            case = s.get(Case, case_id)
            product, customer_id = (case.product_id, case.customer_id) if case is not None else (None, None)
        if product is None and "product" in answers and p(answers, "names_product") > J.YES:
            product = str(answers["product"].value)
        return best_verified_answer(self.athena, message, product=product, customer_id=customer_id)

    def _standing_mark(self, case_id: str) -> Route | None:
        if self.mode != "on":
            return None
        with self.db.session() as s:
            case = s.get(Case, case_id)
            marks = ((case.meta or {}).get("marks") or {}) if case else {}
        kind = next((k for k, v in marks.items() if k in ("spam", "no_reply") and isinstance(v, dict) and v.get("by") == "jev"), None)
        return Route("mark", mark=kind, why=["marked earlier, no new message"]) if kind else None

    def after_run(self, case_id: str, started: datetime) -> None:
        """Shadow mode: what the Brain did, next to what Jev would have routed (audit jev.shadow)."""
        if self.mode != "shadow":
            return
        shadow = self.db.kv_get(NS, f"shadow:{case_id}")
        if not shadow:
            return
        self.db.kv_set(NS, f"shadow:{case_id}", None)
        with self.db.session() as s:
            drafts = [d.kind for d in s.scalars(select(Draft).where(Draft.case_id == case_id, Draft.created_at >= started))]
            case = s.get(Case, case_id)
            marks = sorted(((case.meta or {}).get("marks") or {}) if case else {})
        brain = {"drafts": drafts, "marks": marks}
        jev_route = shadow["route"]
        agrees = (jev_route["kind"] == "mark" and jev_route["mark"] in marks) or (jev_route["kind"] != "mark" and bool(drafts))
        self.db.audit(self.config.organization_id, "jev", "jev.shadow", case_id, jev=jev_route, brain=brain, agrees=agrees)

    def follow(self, case_id: str, decided: Route) -> bool:
        """Mode on: act on the route. True when the Brain run is skipped (a mark)."""
        from . import closing

        with self.db.session() as s:
            case = s.get(Case, case_id)
            if case is None:
                return False
            meta = dict(case.meta or {})
            meta["route"] = {"kind": decided.kind, "model": decided.model, "knowledge_id": decided.knowledge_id, "by": "jev"}
            case.meta = meta
            if decided.severity and not case.severity_set_by:  # never over a person's or a connector's severity
                case.severity, case.severity_set_by = decided.severity, "jev"
            if decided.product and not case.product_id:
                product = ProductStore(self.db).resolve(decided.product)
                case.product_id = product.id if product else None
                case.product = case.product or decided.product
            if decided.kind != "mark" or not decided.mark:
                return False
            case.needs_attention = False  # nothing for the Brain; a person closes from the mark (or unmarks)
            if not closing.mark(case, decided.mark, reason=decided.words(), by="jev"):
                return True  # already marked: skip the run, say nothing twice
            s.add(Message(case_id=case_id, direction="internal", author="athena",
                          body=f"Sorted as {closing.MARKS[decided.mark].lower()} ({decided.words()}). No draft; a person closes it."))
        self.db.audit(self.config.organization_id, "jev", "case.marked", case_id, kind=decided.mark, via="jev_triage")
        return True

    def replay(self, answers_by_case: dict[str, dict[str, J.Answer] | None]) -> dict[str, Route]:
        """Route recorded answers without asking Jev or touching a case (tests, and `athena jev replay`)."""
        return {case_id: route(answers) for case_id, answers in answers_by_case.items()}
