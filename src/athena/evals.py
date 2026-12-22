"""Every miss becomes a tested fix (sprint task N, issue #109): pattern -> fix -> replay on past cases -> a person
approves -> ship.

1. Capture (`features: {eval_cases: true}`). A reviewer's reject (any surface: Slack, console, API) and each
   substantive edit (the sent text differs from Athena's: similarity under SUBSTANTIVE, or the edit fixed a fact or a
   policy) is kept as an `eval_cases` row: the customer's latest message and a short thread, the bad draft, and the
   expected fix (the text the person sent) or the reject reason. Personal data is scrubbed first, as in draft_edits.

2. Replay (`athena eval replay --since 7d --change model=<id> | prompt=<file>`). Each case is drafted twice in
   shadow, by today's setup (the baseline) and by the changed one (the candidate). One model call each, with no tools,
   on the provider path the draft checker uses (verification._NoTools): nothing is written to a case, a draft or a
   helpdesk. The judgment is code, not a model: the candidate is *better* when it is closer to the expected fix than
   the baseline by more than BAND (difflib ratio), *worse* when further, else *same*. A reject has no expected text, so
   its case is *needs a person*. Tokens per side, and dollars when Settings → Background has prices, give the cost delta.

3. Approval. The report is stored (kv eval_reports) as pending and posted to the team (notice kind eval_report). A
   person approves it (`athena eval approve <id> --as <person>`); that is recorded (audit eval.approved). Nothing is
   applied here: the operator ships the change.

`--change rule=...` comes after task F (#100) stores Jev's raw answers to replay routing against.
"""

from __future__ import annotations

import asyncio
import difflib
import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from .db import Case, Customer, Draft, Message, new_id, now
from .db_evals import EvalCase
from .learning import LEARNED_KINDS, classify
from .redact import forget_known, redact_personal

if TYPE_CHECKING:
    from .runtime import Athena

log = logging.getLogger("athena.evals")

SUBSTANTIVE = 0.9  # an edit that keeps more of Athena's text than this is a touch-up, not a miss
BAND = 0.05  # closer or further than this to the expected fix counts as better or worse
NS = "eval_reports"
TASK = ("Write the reply to the customer's latest message in this support conversation. Answer with the reply text "
        "only, nothing before or after it.\n\n<conversation>\n{conversation}\n</conversation>")


# ----- 1. capture -------------------------------------------------------------------------------


class EvalCapture:
    def __init__(self, athena: Athena):
        self.athena = athena
        self.db = athena.db
        self.org_id = athena.config.organization_id

    @property
    def enabled(self) -> bool:
        return self.athena.config.feature("eval_cases")

    def scrub(self, text: str, names: list[str]) -> str:
        """Text without secrets, contact details or these names."""
        return forget_known(redact_personal(text or "", names=names))

    def state(self, case_id: str | None, before: datetime | None) -> tuple[dict[str, Any], list[str], str | None]:
        """What the draft was written from: the latest customer message before it and a short thread. (state, the
        customer's names to scrub, product id)."""
        if not case_id:
            return {}, [], None
        with self.db.session() as s:
            case = s.get(Case, case_id)
            if case is None:
                return {}, [], None
            customer = s.get(Customer, case.customer_id) if case.customer_id else None
            names = [customer.name, *customer.name.split()] if customer and customer.name else []
            stmt = select(Message).where(Message.case_id == case_id, Message.direction != "internal")
            if before is not None:
                stmt = stmt.where(Message.created_at <= before)
            msgs = list(s.scalars(stmt.order_by(Message.created_at.desc()).limit(6)))
            latest = next((m for m in msgs if m.direction == "inbound"), None)
            state = {"subject": self.scrub(case.title or "", names), "product": case.product or "",
                     "message": self.scrub((latest.body if latest else "")[:4000], names),
                     "thread": [{"from": "customer" if m.direction == "inbound" else "our team",
                                 "text": self.scrub((m.body or "")[:1500], names)} for m in reversed(msgs)]}
            return state, names, case.product_id

    def _save(self, row: EvalCase) -> EvalCase | None:
        with self.db.session() as s:
            if s.scalars(select(EvalCase.id).where(EvalCase.draft_id == row.draft_id)).first() is not None:
                return None  # one eval case per bad draft
            s.add(row)
        self.db.audit(self.org_id, row.created_by, "eval.captured", row.case_id, eval_id=row.id, kind=row.kind)
        return row

    async def on_reject(self, draft: Draft, person: str, reason: str) -> EvalCase | None:
        if not self.enabled or draft.kind not in LEARNED_KINDS:
            return None
        state, names, product_id = self.state(draft.case_id, draft.created_at)
        return self._save(EvalCase(org_id=self.org_id, kind="reject", case_id=draft.case_id, product_id=product_id,
                                   draft_id=draft.id, created_by=person, state=state, bad_draft=self.scrub(draft.body, names),
                                   note=self.scrub(reason, names)[:2000], tags=["reject"]))

    async def on_sent(self, draft: Draft) -> EvalCase | None:
        """A sent draft a person changed substantively from Athena's: Athena's revision is the bad draft, the sent text
        the expected fix. Works out the chain itself, so it doesn't need features.edit_learning."""
        if not self.enabled or draft.kind not in LEARNED_KINDS:
            return None
        chain = self.athena.learning.chain(draft)
        original = chain[-1]
        if len(chain) == 1 or original.body.strip() == draft.body.strip():
            return None
        state, names, product_id = self.state(draft.case_id, original.created_at)
        before, after = self.scrub(original.body, names), self.scrub(draft.body, names)
        similarity = round(difflib.SequenceMatcher(None, before, after).ratio(), 3)
        tags = classify(before, after)
        if similarity >= SUBSTANTIVE and not {"factual", "policy"} & set(tags):
            return None
        return self._save(EvalCase(org_id=self.org_id, kind="edit", case_id=draft.case_id, product_id=product_id,
                                   draft_id=original.id, created_by=draft.created_by, state=state, bad_draft=before,
                                   expected=after, tags=tags, similarity=similarity))


# ----- 2. replay --------------------------------------------------------------------------------


@dataclass
class Row:
    eval_id: str
    kind: str
    verdict: str  # better | same | worse | needs a person | failed
    baseline_similarity: float | None = None
    candidate_similarity: float | None = None
    baseline_tokens: int = 0
    candidate_tokens: int = 0
    note: str = ""


@dataclass
class Report:
    id: str
    change: str
    since_days: float
    created_at: str
    rows: list[Row] = field(default_factory=list)
    baseline_usd: float | None = None
    candidate_usd: float | None = None
    status: str = "pending"  # pending | approved
    approved_by: str | None = None
    approved_at: str | None = None

    def counts(self) -> dict[str, int]:
        out = {k: 0 for k in ("better", "same", "worse", "needs a person", "failed")}
        for r in self.rows:
            out[r.verdict] = out.get(r.verdict, 0) + 1
        return out

    def text(self) -> str:
        """The report as posted to the team: a summary line, the cost delta, then one line per case."""
        c = self.counts()
        base_t, cand_t = sum(r.baseline_tokens for r in self.rows), sum(r.candidate_tokens for r in self.rows)
        delta = cand_t - base_t
        cost = f"tokens {base_t} -> {cand_t} ({'+' if delta >= 0 else ''}{delta})"
        if self.baseline_usd is not None and self.candidate_usd is not None:
            d = self.candidate_usd - self.baseline_usd
            cost += f", ${self.baseline_usd:.4f} -> ${self.candidate_usd:.4f} ({'+' if d >= 0 else '-'}${abs(d):.4f})"
        lines = [f"Eval replay {self.id}: {self.change} on {len(self.rows)} case(s) from the last {self.since_days:g} day(s)",
                 f"better {c['better']} · same {c['same']} · worse {c['worse']} · needs a person {c['needs a person']}"
                 + (f" · failed {c['failed']}" if c["failed"] else ""),
                 f"cost: {cost}"]
        for r in self.rows:
            sims = ("" if r.baseline_similarity is None else
                    f" (match {r.baseline_similarity:.2f} -> {r.candidate_similarity:.2f})")
            lines.append(f"- {r.eval_id} [{r.kind}] {r.verdict}{sims}" + (f": {r.note}" if r.note else ""))
        lines.append(f"Status: {self.status}" + (f" by {self.approved_by}" if self.approved_by else
                                                  f". A person approves with `athena eval approve {self.id} --as <you>`."))
        return "\n".join(lines)


def parse_since(value: str) -> timedelta:
    """7d, 12h, 30m, or a number of days."""
    v = value.strip().lower()
    units = {"d": "days", "h": "hours", "m": "minutes"}
    if v and v[-1] in units:
        return timedelta(**{units[v[-1]]: float(v[:-1])})
    return timedelta(days=float(v))


def parse_change(value: str) -> tuple[str, str]:
    kind, _, arg = value.partition("=")
    kind = kind.strip()
    if kind == "rule":
        raise ValueError("--change rule=... comes after task F (#100) stores Jev's raw answers to replay routing on")
    if kind not in ("model", "prompt") or not arg.strip():
        raise ValueError("--change takes model=<model id> or prompt=<file of extra instructions>")
    return kind, arg.strip()


def conversation(state: dict[str, Any]) -> str:
    lines = [f"Subject: {state.get('subject') or ''}"]
    if state.get("product"):
        lines.append(f"Product: {state['product']}")
    lines += [f"{t.get('from')}: {t.get('text')}" for t in state.get("thread") or []]
    if not state.get("thread"):
        lines.append(f"customer: {state.get('message') or ''}")
    return "\n".join(lines)


def judge(baseline: str, candidate: str, expected: str) -> tuple[str, float, float]:
    b = difflib.SequenceMatcher(None, baseline.strip(), expected.strip()).ratio()
    c = difflib.SequenceMatcher(None, candidate.strip(), expected.strip()).ratio()
    verdict = "better" if c - b > BAND else ("worse" if b - c > BAND else "same")
    return verdict, round(b, 3), round(c, 3)


class Replay:
    """Shadow replay of eval cases on today's setup and a changed one. `client` is the model client (tests: a fake)."""

    def __init__(self, athena: Athena, *, client: Any | None = None, timeout: float = 120.0):
        self.athena = athena
        self.client = client
        self.timeout = timeout

    def cases(self, since: timedelta) -> list[EvalCase]:
        with self.athena.db.session() as s:
            return list(s.scalars(select(EvalCase).where(EvalCase.org_id == self.athena.config.organization_id,
                                                         EvalCase.created_at >= now() - since).order_by(EvalCase.created_at)))

    def _provider(self, change: tuple[str, str] | None) -> Any:
        from .providers import make_provider
        from .verification import _NoTools

        config = self.athena.config
        model = config.model
        system = self.athena.brain.system_prompt
        if change and change[0] == "model":
            choices = {m.id: m for m in config.model_choices()}
            if change[1] not in choices:
                raise ValueError(f"unknown model '{change[1]}'. Choose one of: {', '.join(choices)}")
            model = choices[change[1]]
        if change and change[0] == "prompt":
            system = system + "\n\n" + Path(change[1]).read_text()
        cfg = config.model_copy(update={"model": model.model_copy(update={"max_turns": 1})})
        return make_provider(cfg, _NoTools(), system, client=self.client)  # type: ignore[arg-type]

    async def _draft(self, provider: Any, state: dict[str, Any]) -> tuple[str, int, int]:
        from .ledger import ledger_for
        from .providers import NullListener, RunRequest, RunResult
        from .tooling import ToolContext

        result = RunResult(text="", stop_reason="end_turn", messages=[])
        req = RunRequest(task=TASK.format(conversation=conversation(state)), ctx=ToolContext(origin="eval", actor="eval"),
                         history=[], listener=NullListener(), permission=None, cancel=None, extra_tools=None,
                         ledger=ledger_for(self.athena.db, self.athena.config))  # replays are model spend too (purpose eval)
        await asyncio.wait_for(provider.run(req, result), timeout=self.timeout)
        return result.text.strip(), result.input_tokens, result.output_tokens

    def _usd(self, tin: int, tout: int) -> float | None:
        bg = self.athena.background
        settings = bg.settings() if bg is not None else None
        if settings is None or settings.usd_per_million_input is None or settings.usd_per_million_output is None:
            return None
        return tin / 1e6 * settings.usd_per_million_input + tout / 1e6 * settings.usd_per_million_output

    async def run(self, *, since: timedelta, change: str) -> Report:
        kind_arg = parse_change(change)
        baseline, candidate = self._provider(None), self._provider(kind_arg)
        for side, provider in (("today's setup", baseline), ("the changed setup", candidate)):
            if not provider.available:  # e.g. model.provider: none (supervisor only): every case would just fail
                raise ValueError(f"replay needs a team model for {side}: {provider.unavailable_reason or 'none is set'} "
                                 "(set model.provider, or pass --change model=<a team model>)")
        report = Report(id=new_id("evr"), change=change, since_days=round(since.total_seconds() / 86400, 2),
                        created_at=now().isoformat(timespec="seconds"))
        usd = {"baseline": [0, 0], "candidate": [0, 0]}
        for ev in self.cases(since):
            row = Row(eval_id=ev.id, kind=ev.kind, verdict="failed")
            try:
                b_text, b_in, b_out = await self._draft(baseline, ev.state or {})
                c_text, c_in, c_out = await self._draft(candidate, ev.state or {})
            except Exception as e:  # noqa: BLE001 - one case failing is a row in the report, not a failed replay
                row.note = forget_known(f"{type(e).__name__}: {e}")[:200]
                report.rows.append(row)
                continue
            row.baseline_tokens, row.candidate_tokens = b_in + b_out, c_in + c_out
            usd["baseline"][0] += b_in
            usd["baseline"][1] += b_out
            usd["candidate"][0] += c_in
            usd["candidate"][1] += c_out
            if ev.expected:
                row.verdict, row.baseline_similarity, row.candidate_similarity = judge(b_text, c_text, ev.expected)
            else:
                row.verdict, row.note = "needs a person", f"rejected: {ev.note[:160]}" if ev.note else "rejected, no reason given"
            report.rows.append(row)
        report.baseline_usd, report.candidate_usd = self._usd(*usd["baseline"]), self._usd(*usd["candidate"])
        save(self.athena, report)
        self.athena.db.audit(self.athena.config.organization_id, "eval", "eval.replayed", None, report_id=report.id,
                             change=change, counts=report.counts())
        return report


# ----- 3. the report and its approval -----------------------------------------------------------


def save(athena: Athena, report: Report) -> None:
    athena.db.kv_set(NS, report.id, asdict(report))


def load(athena: Athena, report_id: str) -> Report | None:
    raw = athena.db.kv_get(NS, report_id)
    if not raw:
        return None
    rows = [Row(**r) for r in raw.pop("rows", [])]
    return Report(rows=rows, **raw)


async def post(athena: Athena, report: Report) -> None:
    """To the team, for a person to approve."""
    await athena.dispatcher.notify_team(report.text(), kind="eval_report")


def approve(athena: Athena, report_id: str, person: str) -> Report:
    """A person approves the replay report: recorded, never applied (the operator ships the change)."""
    who = athena.identity.get(person)
    if who is None or not athena.policy.is_reviewer(who):
        raise PermissionError(f"'{person}' can't approve: only a person who approves drafts can")
    report = load(athena, report_id)
    if report is None:
        raise LookupError(f"no eval report {report_id}")
    if report.status == "approved":
        return report
    report.status, report.approved_by, report.approved_at = "approved", who.id, now().isoformat(timespec="seconds")
    save(athena, report)
    athena.db.audit(athena.config.organization_id, who.id, "eval.approved", None, report_id=report_id, change=report.change,
                    counts=report.counts())
    return report
