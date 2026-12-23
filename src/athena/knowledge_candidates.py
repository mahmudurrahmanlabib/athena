"""Knowledge as trained data (sprint task L, issue #107): what the team approved becomes knowledge a person can verify.

With `features: {knowledge_candidates: true}` Athena proposes an entry ("candidate") when:

- **an answer was approved and sent** (a reply or a community answer): kind `answer`;
- **a reviewer fixed a fact in it** (learning.classify says `factual`): kind `correction`, with what changed as a note.
  A change of tone or length is style, and stays in the product's style profile (learning.py);
- **a ticket was resolved with evidence**: kind `solved`. A resolution sent to the customer is proposed as it was sent;
  one only recorded on the case is proposed as internal, since nobody wrote it for customers.

Each candidate holds the customer's question and the answer (knowledge.qa_body), names its product and its case, and is
scrubbed of secrets and the customer's personal data. It is `proposed`: nothing uses it until someone who may verify
knowledge does so on the Knowledge page, the same as every other proposal. A case with no product has nowhere to put one.

A customer who has entries of their own may have been answered from them, so candidates from their cases stay theirs
(knowledge.customer_id) and are never found for anyone else.
"""

from __future__ import annotations

import difflib
import logging
import re
from typing import TYPE_CHECKING, Any

from sqlalchemy import or_, select

from .db import Approval, Case, Customer, Draft, Knowledge
from .evidence import as_list
from .investigations import evidence_text
from .knowledge import MATCH, qa_body, qa_parts, question_score, says_otherwise
from .learning import _NUMBERISH, _SENTENCE, SIMILAR, classify, corrected_facts

if TYPE_CHECKING:
    from .runtime import Athena

log = logging.getLogger("athena.knowledge_candidates")

FEATURE = "knowledge_candidates"
KINDS = ("reply", "resolution", "community_reply")  # what answers a question; asking for details or following up doesn't
MIN_ANSWER = 40  # "Thanks, all done!" teaches nothing
MAX_QUESTION = 1500


class KnowledgeCandidates:
    def __init__(self, athena: Athena):
        self.athena = athena
        self.db = athena.db
        self.org_id = athena.config.organization_id

    @property
    def enabled(self) -> bool:
        return self.athena.config.feature(FEATURE)

    def takes(self, draft: Draft) -> bool:
        """Whether a sent draft is proposed here, so learning.py doesn't propose the same correction again."""
        return self.enabled and draft.kind in KINDS

    async def on_sent(self, draft: Draft) -> Knowledge | None:
        """A draft went out: propose its answer, if a person approved it and it says something new."""
        if not self.takes(draft) or not draft.case_id:
            return None
        with self.db.session() as s:
            approved = s.scalars(select(Approval.id).where(Approval.draft_id == draft.id, Approval.revision == draft.revision,
                                                           Approval.decision == "approve", Approval.via != "auto_send").limit(1)).first()
        if approved is None:
            return None
        original = self.athena.learning.chain(draft)[-1]
        state, names, product_id = self.athena.evals.state(draft.case_id, original.created_at)
        before, answer = self._scrub(original.body, names), self._scrub(draft.body, names)
        factual = original.id != draft.id and "factual" in classify(before, answer)
        used = str((draft.meta or {}).get("knowledge_id") or "")
        edited_entry = bool(used) and original.id != draft.id and says_otherwise(before, answer)  # it says something else now
        if used and not (factual or edited_entry):
            return None  # adapted from an entry that already says this
        note, kind = "", "solved" if draft.kind == "resolution" else "answer"
        if factual or edited_entry:
            removed, added = corrected_facts(before, answer)
            if not (removed or added):  # no number or link changed: the sentences that did
                old, new = ([x.strip() for x in _SENTENCE.split(text) if x.strip()] for text in (before, answer))
                removed, added = [x for x in old if x not in new], [x for x in new if x not in old]
            kind = "correction"
            note = "A reviewer corrected Athena's draft.\nAthena wrote:\n" + "\n".join(f"- {x}" for x in removed[:5]) + \
                   "\nThe approved reply says:\n" + "\n".join(f"- {x}" for x in added[:5])
            if used:
                note += f"\nIt was adapted from {used}, which still says the old thing: deprecate or edit that one."
        elif kind == "solved":
            note = self._evidence_note((draft.meta or {}).get("evidence") or draft.evidence or [], names)
        return self.propose(question=state.get("message") or state.get("subject") or "", answer=answer, kind=kind, case_id=draft.case_id,
                            product_id=product_id, note=note, derived_from=[used] if used else [], draft_id=draft.id)

    def on_resolved(self, case_id: str, actor: str) -> Knowledge | None:
        """A case was resolved with evidence. The resolution a customer was sent is proposed by on_sent."""
        if not self.enabled or actor == "dispatch":
            return None
        with self.db.session() as s:
            case = s.get(Case, case_id)
            if case is None or case.kind not in ("customer", "community"):
                return None
            cause, fix, evidence = case.root_cause or "", case.resolution or "", (case.meta or {}).get("verification_evidence") or []
        state, names, product_id = self.athena.evals.state(case_id, None)
        answer = self._scrub(fix, names) + (f"\n\nCause: {self._scrub(cause, names)}" if cause.strip() else "")
        return self.propose(question=state.get("message") or state.get("subject") or "", answer=answer, kind="solved", case_id=case_id,
                            product_id=product_id, note=self._evidence_note(evidence, names), visibility="internal")

    def propose(self, *, question: str, answer: str, kind: str, product_id: str | None, case_id: str | None = None, note: str = "",
                visibility: str = "public", derived_from: list[str] | None = None, draft_id: str | None = None,
                source: str = "", by: str = "athena:learning") -> Knowledge | None:
        """Add one candidate, always `proposed`. `question` and `answer` are scrubbed already (scrub_for). None when
        there is no product or question, the answer is too short, or the product has an entry that says the same."""
        question = " ".join(question.split())[:MAX_QUESTION]
        if not product_id or not question or len(answer.strip()) < MIN_ANSWER:
            return None
        customer_id = self._customer_scope(case_id)
        if self._known(question, answer, product_id, customer_id, visibility, exact=kind == "correction"):
            return None
        entry = self.athena.knowledge.add(question[:200], qa_body(question, answer, note), kind=kind, product_id=product_id,
                                          source=source or f"case:{case_id}", status="proposed", customer_id=customer_id,
                                          case_ids=[case_id] if case_id else [], created_by=by, visibility=visibility,
                                          derived_from=derived_from)
        self.db.audit(self.org_id, by, "knowledge.candidate", case_id, knowledge_id=entry.id, kind=kind, draft_id=draft_id,
                      product_id=product_id)
        return entry

    def scrub_for(self, case_id: str | None, *texts: str) -> list[str]:
        """Texts without secrets, contact details, the name of the case's customer, or of any customer they name: an answer
        given in a team chat may be about anyone."""
        _, names, _ = self.athena.evals.state(case_id, None)
        words = " ".join(" ".join(texts).split())
        with self.db.session() as s:
            for name in s.scalars(select(Customer.name).where(Customer.org_id == self.org_id, Customer.name != "").distinct()):
                full = " ".join(name.split())
                if len(full) >= 3 and full.lower() in words.lower() and re.search(rf"(?i)\b{re.escape(full)}\b", words):
                    names = [*names, full, name, *(p for p in full.split() if len(p) >= 3)]
        return [self._scrub(t, names) for t in texts]

    def _scrub(self, text: str, names: list[str]) -> str:
        return self.athena.evals.scrub(text, names)

    def _evidence_note(self, evidence: list[Any], names: list[str]) -> str:
        lines = [self._scrub(evidence_text(e), names)[:300] for e in as_list(evidence)[:5]]
        return "Evidence:\n" + "\n".join(f"- {x}" for x in lines) if lines else ""

    def _customer_scope(self, case_id: str | None) -> str | None:
        """The case's customer when they have entries of their own: the answer may come from those, so it stays theirs."""
        if not case_id:
            return None
        with self.db.session() as s:
            case = s.get(Case, case_id)
            if case is None or not case.customer_id:
                return None
            own = s.scalars(select(Knowledge.id).where(Knowledge.org_id == self.org_id, Knowledge.customer_id == case.customer_id).limit(1)).first()
            return case.customer_id if own is not None else None

    def _known(self, question: str, answer: str, product_id: str, customer_id: str | None, visibility: str, *,
               exact: bool = False) -> bool:
        """The product already has this question with nearly this answer, in any state: a rejected one isn't asked again.
        An internal entry doesn't hold back an answer that may go to customers. Two answers with different numbers or
        links are never the same, however alike they read; a correction (`exact`) is only known word for word."""
        facts, said_now = set(_NUMBERISH.findall(answer)), " ".join(answer.lower().split())
        where = [Knowledge.org_id == self.org_id, Knowledge.product_id == product_id, Knowledge.body.startswith("Question:"),
                 or_(Knowledge.customer_id.is_(None), Knowledge.customer_id == customer_id)]
        if visibility != "internal":
            where.append(or_(Knowledge.visibility.is_(None), Knowledge.visibility != "internal"))
        with self.db.session() as s:
            for body in s.scalars(select(Knowledge.body).where(*where)):
                asked, said = qa_parts(body) or ("", "")
                if asked != question and question_score(question, asked) < MATCH:
                    continue
                if exact or set(_NUMBERISH.findall(said)) != facts:
                    if " ".join(said.lower().split()) == said_now:
                        return True
                elif difflib.SequenceMatcher(None, said.lower(), answer.strip().lower()).ratio() >= SIMILAR:
                    return True
        return False
