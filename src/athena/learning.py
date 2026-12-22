"""Learning from reviewers' edits (PRD R20). Feature: edit_learning. Counting and classifying happen in code.

- **Capturing edits.** When a customer-facing draft is sent, the approved text is compared with Athena's original. The
  original is found by following the `edited_from` chain that `Dispatcher.edit` leaves. If they differ, one
  `draft_edits` row records both texts, the product, and the editor. Customer personal data is scrubbed first.
- **Tagging.** Each edit gets tags from heuristics: tone, factual, policy, length, structure, saved_reply.
- **Factual edits** become proposed knowledge corrections, with the case as their source.
- **A style profile per product.** Once a week, a product's edits are aggregated into a proposed style profile: length,
  greeting, sign-off, phrases editors add, and phrases they remove. A lead approves it as an L4 action draft. Once
  approved, it is added to the task whenever Athena works that product's cases.
- **Saved replies.** Answers approved on 3 or more cases with nearly the same text become proposed `saved_reply`
  knowledge, which drafts can cite.
- **The metric.** Drafts accepted without edits, per product and per reviewer, appear in `/api/metrics`.
"""

from __future__ import annotations

import asyncio
import difflib
import re
from collections import Counter
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from . import routines
from .db import Approval, Case, Customer, Draft, Knowledge, Product, now
from .db_learning import DraftEdit
from .knowledge import product_clause
from .policy import Level
from .readiness import ready
from .redact import redact_personal
from .tooling import Tool, ToolContext, schema

if TYPE_CHECKING:
    from .runtime import Athena

FEATURE = "edit_learning"
LEARNED_KINDS = ("reply", "info_request", "resolution", "community_reply", "followup")
APPLY_TOOL = "apply_style_profile"
MIN_EDITS_FOR_PROFILE = 3
SAVED_REPLY_CASES = 3
SIMILAR = 0.85
_NUMBERISH = re.compile(r"\$?\d[\d.,:/%-]*|https?://\S+|\bv\d[\w.]*", re.I)
_POLICY = re.compile(r"\b(refund\w*|warrant\w*|guarantee\w*|polic(?:y|ies)|terms|legal|liab\w*|compensat\w*|discount\w*|credit\w*|"
                     r"cancel\w*|charge\w*|gdpr|privacy|sla)\b", re.I)
_TONE = re.compile(r"\b(sorry|apolog\w*|thanks?|thank you|appreciate\w*|unfortunately|please|happy to|glad|kindly|hi|hello|dear|"
                   r"cheers|regards|best)\b|!", re.I)
_SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")


def _words(text: str) -> list[str]:
    return re.findall(r"[\w'’]+", text.lower())


def _lines(text: str) -> list[str]:
    return [ln.strip() for ln in text.strip().splitlines() if ln.strip()]


def _shape(text: str) -> tuple[int, int, int]:
    """(paragraphs, list items, headings)."""
    return (len([p for p in re.split(r"\n\s*\n", text.strip()) if p.strip()]),
            len(re.findall(r"(?m)^\s*(?:[-*•]|\d+[.)])\s", text)), len(re.findall(r"(?m)^#{1,6}\s", text)))


def classify(original: str, final: str, saved_replies: list[str] | tuple[str, ...] = ()) -> list[str]:
    """Why a reviewer changed a draft. Heuristics, so the tags stay explainable and cheap."""
    tags: list[str] = []
    if set(_NUMBERISH.findall(original)) != set(_NUMBERISH.findall(final)):
        tags.append("factual")
    if Counter(m.lower() for m in _POLICY.findall(original)) != Counter(m.lower() for m in _POLICY.findall(final)):
        tags.append("policy")
    lo, lf = max(len(original), 1), len(final)
    if abs(lf - lo) / lo > 0.3 and abs(lf - lo) >= 40:  # a third longer or shorter, and more than a few words
        tags.append("length")
    if _shape(original) != _shape(final):
        tags.append("structure")
    if any(difflib.SequenceMatcher(None, final.lower(), s.lower()).ratio() >= SIMILAR for s in saved_replies):
        tags.append("saved_reply")
    tone_changed = Counter(m.lower() for m in _TONE.findall(original)) != Counter(m.lower() for m in _TONE.findall(final))
    if tone_changed or not tags:
        tags.append("tone")  # what's left when nothing factual, legal, or structural changed is how it sounds
    return tags


def corrected_facts(original: str, final: str) -> tuple[list[str], list[str]]:
    """(sentences with a number, version or link that a reviewer took out, those they put in)."""
    before = [x.strip() for x in _SENTENCE.split(original) if x.strip()]
    after = [x.strip() for x in _SENTENCE.split(final) if x.strip()]
    return ([x for x in before if x not in after and _NUMBERISH.search(x)],
            [x for x in after if x not in before and _NUMBERISH.search(x)])


def changed_spans(original: str, final: str) -> tuple[set[str], set[str]]:
    """(phrases a reviewer added, phrases they removed): whole word runs from a word-level diff, 2-10 words long."""
    def tokens(text: str) -> list[str]:
        out: list[str] = []
        for part in re.split(r"[.!?,;:]\s+|\n+", text):
            out += _words(part) + ["\n"]  # a boundary no phrase crosses
        return out

    def phrases(words: list[str]) -> set[str]:
        return {" ".join(run) for run in (seg.split() for seg in " ".join(words).split("\n")) if 2 <= len(run) <= 10}

    a, b = tokens(original), tokens(final)
    added: set[str] = set()
    removed: set[str] = set()
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op in ("insert", "replace"):
            added |= phrases(b[j1:j2])
        if op in ("delete", "replace"):
            removed |= phrases(a[i1:i2])
    return added, removed


class Learning:
    def __init__(self, athena: Athena):
        self.athena = athena
        self.db = athena.db
        self.org_id = athena.config.organization_id

    @property
    def enabled(self) -> bool:
        return self.athena.config.feature(FEATURE)

    # ----- capturing edits ------------------------------------------------------------------------------

    def chain(self, draft: Draft) -> list[Draft]:
        """The sent draft back to Athena's original, following `edited_from`."""
        out = [draft]
        with self.db.session() as s:
            seen = {draft.id}
            current = draft
            while (current.meta or {}).get("edited_from") and len(out) < 50:
                prev = s.get(Draft, current.meta["edited_from"])
                if prev is None or prev.id in seen:
                    break
                out.append(prev)
                seen.add(prev.id)
                current = prev
        return out

    async def on_sent(self, draft: Draft) -> DraftEdit | None:
        if not self.enabled or draft.kind not in LEARNED_KINDS:
            return None
        chain = self.chain(draft)
        original = chain[-1]
        if len(chain) == 1 or original.body.strip() == draft.body.strip():
            return None
        with self.db.session() as s:
            if s.scalars(select(DraftEdit).where(DraftEdit.draft_id == draft.id)).first() is not None:
                return None
            case = s.get(Case, draft.case_id) if draft.case_id else None
            customer = s.get(Customer, case.customer_id) if case and case.customer_id else None
            product_id = case.product_id if case else None
        if not routines.runs(self.db, "edit_learning", product_id):
            return None  # switched off for this project (Routines page)
        names = [customer.name, *customer.name.split()] if customer and customer.name else []
        before, after = redact_personal(original.body, names=names), redact_personal(draft.body, names=names)
        tags = classify(before, after, self._saved_replies(product_id))
        edit = DraftEdit(draft_id=draft.id, original_draft_id=original.id, case_id=draft.case_id, product_id=product_id, kind=draft.kind,
                         editor=draft.created_by, original=before, final=after, tags=tags,
                         similarity=round(difflib.SequenceMatcher(None, before, after).ratio(), 3))
        with self.db.session() as s:
            s.add(edit)
        self.db.audit(self.org_id, draft.created_by, "draft.edit_learned", draft.case_id, draft_id=draft.id, tags=tags)
        if "factual" in tags and not self.athena.candidates.takes(draft):  # features.knowledge_candidates proposes the whole answer
            self._correction(edit, case)
        return edit

    def _saved_replies(self, product_id: str | None) -> list[str]:
        """A product's saved replies (every product's for a case with none). Never one without a product."""
        with self.db.session() as s:
            stmt = select(Knowledge).where(Knowledge.org_id == self.org_id, Knowledge.kind == "saved_reply",
                                           Knowledge.status.in_(("verified", "proposed")), product_clause(product_id))
            return [k.body for k in s.scalars(stmt)]

    def _correction(self, edit: DraftEdit, case: Case | None) -> None:
        """A reviewer fixed a fact: propose the corrected fact, sourced from the case."""
        removed, added = corrected_facts(edit.original, edit.final)
        if not added or not edit.product_id:
            return  # knowledge is per product: a case with no product has nowhere to put the correction
        body = "A reviewer corrected Athena's draft.\n\nAthena wrote:\n" + "\n".join(f"- {x}" for x in removed[:5]) + \
               "\n\nThe approved reply says:\n" + "\n".join(f"- {x}" for x in added[:5])
        self.athena.knowledge.add(f"Correction: {added[0][:120]}", body, kind="correction", source=f"case:{edit.case_id}",
                                  product_id=edit.product_id, status="proposed",
                                  case_ids=[edit.case_id] if edit.case_id else [], created_by="athena:learning")

    # ----- style profiles ---------------------------------------------------------------------------------

    def build_profile(self, product_id: str, *, days: int = 7) -> dict[str, Any] | None:
        """What a product's reviewers keep changing, as a profile. None with fewer than MIN_EDITS_FOR_PROFILE edits."""
        with self.db.session() as s:
            edits = list(s.scalars(select(DraftEdit).where(DraftEdit.product_id == product_id,
                                                           DraftEdit.created_at >= now() - timedelta(days=days))))
        if len(edits) < MIN_EDITS_FOR_PROFILE:
            return None
        ratios = sorted(len(e.final) / max(len(e.original), 1) for e in edits)
        median = ratios[len(ratios) // 2]
        firsts = Counter(_lines(e.final)[0] for e in edits if _lines(e.final))
        lasts = Counter(_lines(e.final)[-1] for e in edits if _lines(e.final))
        added: Counter[str] = Counter()
        removed: Counter[str] = Counter()
        for e in edits:
            plus, minus = changed_spans(e.original, e.final)
            added.update(plus)
            removed.update(minus)
        greeting = next((t for t, n in firsts.most_common(1) if n >= 2 and len(t) <= 60), None)
        sign_off = next((t for t, n in lasts.most_common(1) if n >= 2 and len(t) <= 60), None)
        return {
            "based_on_edits": len(edits), "days": days,
            "length": "shorter" if median < 0.85 else "longer" if median > 1.15 else "about the same",
            "greeting": greeting, "sign_off": sign_off,
            "prefer": [p for p, n in added.most_common(8) if n >= 2][:5],
            "avoid": [p for p, n in removed.most_common(8) if n >= 2][:5],
            "edit_tags": dict(Counter(t for e in edits for t in e.tags)),
        }

    async def propose_profile(self, product_id: str, profile: dict[str, Any], *, actor: str = "athena:learning") -> Draft:
        product = self.athena.products.get(product_id)
        if product is None:
            raise ValueError("unknown product")
        draft = self.athena.dispatcher.create_draft(
            kind="action", body=f"Style profile for {product.name}:\n\n{render_profile(profile)}", required_level=Level.PRIVILEGED,
            action={"tool": APPLY_TOOL, "input": {"product_id": product_id, "profile": profile}}, created_by=actor,
            thread_key=f"product:{product_id}:style",
            internal_summary=f"Learned from {profile.get('based_on_edits')} reviewer edits in the last {profile.get('days')} days. "
                             "Approving makes Athena write this product's customer replies this way.",
            meta={"product_id": product_id})
        return await self.athena.dispatcher.submit(draft)

    async def apply_profile(self, tool_input: dict[str, Any]) -> str:
        product_id, profile = str(tool_input.get("product_id") or ""), tool_input.get("profile")
        if not isinstance(profile, dict):
            raise ValueError("no profile to apply")
        with self.db.session() as s:
            p = s.get(Product, product_id)
            if p is None:
                raise ValueError("unknown product")
            p.style_profile = {**profile, "verified_at": now().isoformat(timespec="minutes")}
            name = p.name
        self.db.audit(self.org_id, "approved", "product.style_applied", product_id=product_id)
        return f"Applied the style profile for {name}."

    def style_prompt(self, product_id: str | None) -> str | None:
        """The verified profile, as guidance for the customer-care hat on this product's cases."""
        if not self.enabled or not product_id:
            return None
        p = self.athena.products.get(product_id)
        if p is None or not (p.style_profile or {}).get("verified_at"):
            return None
        return f"How the team wants {p.name} replies to read (learned from their edits, approved by a lead):\n" + \
            render_profile(p.style_profile or {})

    # ----- saved replies ------------------------------------------------------------------------------------

    def saved_reply_scan(self, *, days: int = 90) -> list[str]:
        """Answers approved on SAVED_REPLY_CASES or more cases with nearly the same text become proposed saved replies."""
        if not self.enabled:
            return []
        with self.db.session() as s:
            sent = list(s.scalars(select(Draft).where(Draft.status == "sent", Draft.kind.in_(("reply", "resolution", "info_request")),
                                                      Draft.created_at >= now() - timedelta(days=days))
                                  .order_by(Draft.created_at.desc()).limit(500)))
            rows = []
            for d in sent:
                case = s.get(Case, d.case_id) if d.case_id else None
                cust = s.get(Customer, case.customer_id) if case and case.customer_id else None
                names = [cust.name, *cust.name.split()] if cust and cust.name else []
                rows.append((d, case, redact_personal(d.body, names=names)))
        clusters: list[list[tuple[Draft, Case | None, str]]] = []
        for row in rows:
            for cl in clusters:
                rep = cl[0][2]
                if (cl[0][1].product_id if cl[0][1] else None) == (row[1].product_id if row[1] else None) and \
                        difflib.SequenceMatcher(None, rep.lower(), row[2].lower()).ratio() >= SIMILAR:
                    cl.append(row)
                    break
            else:
                clusters.append([row])
        proposed = []
        for cl in clusters:
            cases = {c.id for _, c, _ in cl if c}
            if len(cases) < SAVED_REPLY_CASES:
                continue
            draft, case, text = cl[0]
            pid = case.product_id if case else None
            if not pid:
                continue  # knowledge is per product: answers on cases with no product aren't saved for one
            if any(difflib.SequenceMatcher(None, text.lower(), s.lower()).ratio() >= SIMILAR for s in self._saved_replies(pid)):
                continue
            first = next((x for x in _SENTENCE.split(text) if len(x.strip()) > 20), text)[:100].strip()
            entry = self.athena.knowledge.add(f"Saved reply: {first}", text, kind="saved_reply",
                                              product_id=pid, status="proposed", case_ids=sorted(cases),
                                              source="drafts:" + ",".join(d.id for d, _, _ in cl[:10]), created_by="athena:learning")
            proposed.append(entry.id)
        return proposed

    # ----- the metric ---------------------------------------------------------------------------------------

    def acceptance(self, days: int = 7) -> dict[str, Any]:
        """Of the customer drafts Athena wrote and a reviewer sent, how many went out exactly as she wrote them."""
        since = now() - timedelta(days=days)
        overall = {"sent": 0, "unedited": 0}
        by_product: dict[str, dict[str, int]] = {}
        by_reviewer: dict[str, dict[str, int]] = {}
        with self.db.session() as s:
            drafts = list(s.scalars(select(Draft).where(Draft.status == "sent", Draft.kind.in_(LEARNED_KINDS), Draft.created_at >= since)))
            products = {p.id: p.name for p in s.scalars(select(Product))}
            for d in drafts:
                chain = self.chain(d)
                if self.athena.identity.get(chain[-1].created_by) is not None:
                    continue  # a person wrote it from scratch: nothing of Athena's to accept
                unedited = len(chain) == 1
                case = s.get(Case, d.case_id) if d.case_id else None
                product = products.get(case.product_id, case.product) if case and case.product_id else (case.product if case else None)
                approver = s.scalars(select(Approval.approver).where(Approval.draft_id == d.id, Approval.decision == "approve")).first()
                for bucket in (overall, by_product.setdefault(product or "(none)", {"sent": 0, "unedited": 0}),
                               by_reviewer.setdefault(approver or "(automatic)", {"sent": 0, "unedited": 0})):
                    bucket["sent"] += 1
                    bucket["unedited"] += int(unedited)

        def rate(b: dict[str, int]) -> dict[str, Any]:
            return {**b, "rate": round(b["unedited"] / b["sent"], 3) if b["sent"] else None}

        return {"overall": rate(overall), "by_product": {k: rate(v) for k, v in sorted(by_product.items())},
                "by_reviewer": {k: rate(v) for k, v in sorted(by_reviewer.items())}}

    # ----- the loop -------------------------------------------------------------------------------------------

    async def tick(self) -> dict[str, int]:
        """Weekly: propose style profiles. Daily: look for saved replies."""
        out = {"profiles": 0, "saved_replies": 0}
        if not self.enabled or not ready(self.athena, FEATURE):  # nothing to learn from before a first approved reply
            return out
        today, week = now().date().isoformat(), now().strftime("%G-W%V")
        if self.db.kv_get("learning", "saved_replies_day") != today:
            self.db.kv_set("learning", "saved_replies_day", today)
            # In a worker thread: the scan compares up to 500 answers pairwise, and the loop must stay free meanwhile.
            # It opens its own database sessions (db.session), so nothing is shared across threads.
            out["saved_replies"] = len(await asyncio.to_thread(self.saved_reply_scan))
        if self.db.kv_get("learning", "profiles_week") != week:
            self.db.kv_set("learning", "profiles_week", week)
            for p in self.athena.products.all():
                if not routines.runs(self.db, "edit_learning", p.id):
                    continue
                profile = self.build_profile(p.id)
                if profile:
                    await self.propose_profile(p.id, profile)
                    out["profiles"] += 1
        return out

    def tools(self) -> list[Tool]:
        async def apply(i: dict[str, Any], ctx: ToolContext) -> Any:
            return await self.apply_profile(i)

        return [Tool(APPLY_TOOL, "Apply an approved product style profile.",
                     schema({"product_id": {"type": "string"}, "profile": {"type": "object"}}, ["product_id", "profile"]),
                     apply, Level.PRIVILEGED, "edit", approved_only=True)]


def render_profile(profile: dict[str, Any]) -> str:
    lines = [f"- Length: {profile.get('length', 'about the same')} than Athena's first drafts"
             if profile.get("length") in ("shorter", "longer") else "- Length: about right"]
    if profile.get("greeting"):
        lines.append(f"- Greeting: \"{profile['greeting']}\"")
    if profile.get("sign_off"):
        lines.append(f"- Sign-off: \"{profile['sign_off']}\" (unless the case's sign-off rule says otherwise)")
    if profile.get("prefer"):
        lines.append("- Phrases reviewers add: " + "; ".join(f"\"{p}\"" for p in profile["prefer"]))
    if profile.get("avoid"):
        lines.append("- Phrases reviewers remove: " + "; ".join(f"\"{p}\"" for p in profile["avoid"]))
    if profile.get("edit_tags"):
        lines.append("- What reviewers changed most: " + ", ".join(f"{k} ({v})" for k, v in
                                                                 sorted(profile["edit_tags"].items(), key=lambda kv: -kv[1])))
    return "\n".join(lines)
