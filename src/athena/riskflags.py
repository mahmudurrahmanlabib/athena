"""VIP and risk flags (PRD R22): spot the cases that need a person early, and tell that person.

Rules in code raise most flags from records: refund, cancellation, churn, legal and public-escalation phrases in what
the customer wrote (signals.py), repeated reopens, long waits, low satisfaction, and VIP lists. The model raises the
rest through the `flag_case` tool, with evidence: anger and frustration, and value it learned from billing or CRM tools.

A flag is an internal badge. It can raise a case's severity and it routes the case to the product's lead (or on-call
outside hours) with a next step, and Athena drafts a reply for approval. It never changes what a customer is sent:
no draft, level or automatic message depends on it.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError

from .db import AuditEvent, Case, Customer, Message, now
from .db_flags import CaseFlag
from .events import OPEN_STATUSES
from .helpdesk import BROUGHT_IN, brought_in_quiet, stored_before
from .owner_sla import send_private
from .ownership import owner_now
from .policy import Level
from .signals import detect
from .tooling import Tool, ToolContext, schema

if TYPE_CHECKING:
    from .runtime import Athena

log = logging.getLogger("athena.riskflags")

FLAG_TYPES = ("vip", "at_risk", "refund", "angry", "legal")
LABELS = {"vip": "VIP", "at_risk": "At risk", "refund": "Refund", "angry": "Angry", "legal": "Legal"}
# From a phrase signal (signals.py) to the flag it raises.
SIGNAL_FLAGS = {"refund": "refund", "cancel": "refund", "churn": "at_risk", "public": "at_risk", "legal": "legal"}
NEXT_STEPS = {
    "vip": "Answer personally and soon. Check their plan and history first, so nobody asks them to repeat themselves.",
    "at_risk": "Fix the underlying problem, not just this message. Consider offering a call, and check for repeat issues.",
    "refund": "Check eligibility before replying. A refund only runs through an approved L4 action; don't promise one "
              "in a reply.",
    "angry": "Acknowledge the frustration, own what went wrong, and give a concrete next step with a time.",
    "legal": "Keep replies factual. Don't admit fault or argue, and loop in whoever handles legal matters before "
             "answering.",
}
SEVERITY_RANK = {"sev1": 0, "sev2": 1, "sev3": 2, "sev4": 3}
# The long-wait rule's reason starts with this. Its flags clear themselves and are announced once per tick, not each.
QUIET_CHUNK = 500  # case ids per query when the rules ask which are quiet brought-in tickets (bind limits)
LONG_WAIT = "The customer has waited"


class RiskFlags:
    def __init__(self, athena: Athena):
        self.athena = athena
        self.db = athena.db
        self.config = athena.config
        self.org_id = athena.config.organization_id
        if self.enabled:  # the tool only exists while the feature is on
            athena.toolbox.register(self._tool())

    @property
    def enabled(self) -> bool:
        return self.config.feature("risk_flags")

    # ----- raising and clearing --------------------------------------------------------

    async def raise_flag(self, case_id: str, type: str, *, reason: str, evidence: list[str], source: str, actor: str,
                         route: bool = True) -> tuple[CaseFlag | None, bool]:
        """Flag a case. Returns (flag, created). A flag that's already up keeps its first reason, gains the new evidence,
        and isn't routed again. A cleared one comes back up. (None, False) when nothing goes up: the ticket was brought in
        already waiting and its customer hasn't written since (issue #180); only a person may flag it then."""
        if type not in FLAG_TYPES:
            raise ValueError(f"unknown flag '{type}'. Known: {', '.join(FLAG_TYPES)}")
        evidence = [str(e)[:500] for e in evidence if str(e).strip()][:10]
        if not evidence:
            raise ValueError("a flag needs evidence: the words or facts that triggered it")
        with self.db.session() as s:
            case = s.get(Case, case_id)
            if case is None or case.org_id != self.org_id:
                raise ValueError(f"unknown case {case_id}")
            # Issue #180: a wait from before Athena saw the ticket is no signal to raise a flag on, from a rule or the
            # model, until the customer writes again: a flag would alert the team, bring the case back to attention and
            # could raise its severity. A person's own flag still goes up.
            held = source != "person" and brought_in_quiet(case)
            up = s.scalars(select(CaseFlag).where(CaseFlag.case_id == case_id, CaseFlag.type == type,
                                                  CaseFlag.cleared_at.is_(None))).first() if held else None
            if up is not None:
                # A person's flag is already up: the new evidence joins it, with no notice and no severity change
                up.evidence = (list(up.evidence or []) + [e for e in evidence if e not in (up.evidence or [])])[:20]
                up_id = up.id
        if held and up is not None:
            self.db.audit(self.org_id, actor, "flag.evidence", case_id, flag=type, source=source, reason=reason[:300])
            with self.db.session() as s:
                return s.get(CaseFlag, up_id), False
        if held:
            self.db.audit(self.org_id, actor, "flag.held", case_id, flag=type, source=source, reason=reason[:300])
            return None, False
        with self.db.session() as s:
            case = s.get(Case, case_id)
            if case is None:  # deleted since the read above
                raise ValueError(f"unknown case {case_id}")
            flag = s.scalars(select(CaseFlag).where(CaseFlag.case_id == case_id, CaseFlag.type == type)).first()
            created = flag is None or flag.cleared_at is not None
            if flag is None:
                flag = CaseFlag(org_id=self.org_id, case_id=case_id, customer_id=case.customer_id, type=type, reason=reason[:2000],
                                evidence=evidence, source=source, created_by=actor)
                s.add(flag)
            elif created:  # raised again after a person cleared it
                flag.reason, flag.evidence, flag.source, flag.created_by = reason[:2000], evidence, source, actor
                flag.created_at, flag.cleared_at, flag.cleared_by, flag.routed_to = now(), None, None, None
            else:
                flag.evidence = (list(flag.evidence or []) + [e for e in evidence if e not in (flag.evidence or [])])[:20]
            try:
                s.flush()
            except IntegrityError:  # raised by another process a moment ago
                s.rollback()
                with self.db.session() as s2:
                    flag = s2.scalars(select(CaseFlag).where(CaseFlag.case_id == case_id, CaseFlag.type == type)).one()
                return flag, False
            raised = self._raise_severity(case, type)
            flag_id = flag.id
        self.db.audit(self.org_id, actor, "flag.raised" if created else "flag.evidence", case_id, flag=type, source=source,
                      reason=reason[:300], severity_raised_to=raised)
        if created and route:
            await self._route(flag_id)
        with self.db.session() as s:
            return s.get(CaseFlag, flag_id), created

    def _raise_severity(self, case: Case, type: str) -> str | None:
        target = self.config.risk_flags.raise_severity.get(type)
        if target and SEVERITY_RANK.get(target, 9) < SEVERITY_RANK.get(case.severity, 9):
            case.severity, case.severity_set_by = target, "flag"
            return target
        return None

    def clear(self, flag_id: str, *, actor: str, note: str = "") -> CaseFlag:
        with self.db.session() as s:
            flag = s.get(CaseFlag, flag_id)
            if flag is None or flag.org_id != self.org_id:
                raise ValueError("unknown flag")
            flag.cleared_at, flag.cleared_by = now(), actor
            case_id, type = flag.case_id, flag.type
        self.db.audit(self.org_id, actor, "flag.cleared", case_id, flag=type, note=note[:500])
        with self.db.session() as s:
            return s.get(CaseFlag, flag_id)

    def active(self, case_id: str) -> list[CaseFlag]:
        with self.db.session() as s:
            return list(s.scalars(select(CaseFlag).where(CaseFlag.case_id == case_id, CaseFlag.cleared_at.is_(None))
                                  .order_by(CaseFlag.created_at)))

    def for_customer(self, customer_id: str) -> dict[str, Any]:
        """The customer's badges: every flag up on any of their cases, and whether they're VIP."""
        with self.db.session() as s:
            customer = s.get(Customer, customer_id)
            flags = list(s.scalars(select(CaseFlag).where(CaseFlag.customer_id == customer_id, CaseFlag.cleared_at.is_(None))))
        if customer is None:
            raise ValueError("unknown customer")
        badges = sorted({f.type for f in flags} | ({"vip"} if self.is_vip(customer) else set()), key=FLAG_TYPES.index)
        return {"customer_id": customer_id, "badges": badges, "vip": self.is_vip(customer), "flags": [as_dict(f) for f in flags]}

    def is_vip(self, customer: Customer) -> bool:
        meta = customer.meta or {}
        if meta.get("vip"):
            return True
        email = (customer.email or "").lower()
        cfg = self.config.risk_flags
        return bool(email) and (email in {e.lower() for e in cfg.vip_emails}
                                or email.rsplit("@", 1)[-1] in {d.lower().lstrip("@") for d in cfg.vip_domains})

    def set_vip(self, customer_id: str, vip: bool, *, actor: str, note: str = "") -> None:
        with self.db.session() as s:
            customer = s.get(Customer, customer_id)
            if customer is None or customer.org_id != self.org_id:
                raise ValueError("unknown customer")
            meta = {k: v for k, v in (customer.meta or {}).items() if k != "vip"}
            customer.meta = {**meta, "vip": {"by": actor, "note": note[:300], "at": now().isoformat(timespec="seconds")}} if vip else meta
        self.db.audit(self.org_id, actor, "customer.vip" if vip else "customer.not_vip", None, customer_id=customer_id, note=note[:300])

    async def flag_open_cases_vip(self, customer_id: str) -> int:
        """After a customer becomes VIP: flag their open cases now."""
        with self.db.session() as s:
            cases = list(s.scalars(select(Case).where(Case.customer_id == customer_id, Case.status.in_(OPEN_STATUSES))))
        return sum([await self._vip(c) for c in cases])

    # ----- routing ------------------------------------------------------------------

    async def _route(self, flag_id: str) -> None:
        """Tell the product's lead (on-call outside hours), and have Athena draft a reply for them on open cases."""
        with self.db.session() as s:
            flag = s.get(CaseFlag, flag_id)
            case = s.get(Case, flag.case_id)
            if case is None:
                return
            open_case = case.status in OPEN_STATUSES
            person, on_call = owner_now(self.athena, case.product_id)
            who = (person.display_name + (" (on call)" if on_call else "")) if person else "the team"
            flag.routed_to = person.id if person else None
            # A long wait is common and clears itself: it doesn't count as new activity on the case (that would re-trigger
            # other alerts), and tick() sends one notice for all of them instead of one each.
            long_wait = is_long_wait(flag)
            if open_case:
                s.add(Message(case_id=case.id, direction="internal", author="riskflags",
                              body=f"Flag: {LABELS[flag.type]}. {flag.reason}\nEvidence: " + " | ".join(flag.evidence or [])
                                   + f"\nNext step: {NEXT_STEPS[flag.type]}\nDraft a reply for {who} to approve."))
                case.needs_attention = True
                if not long_wait:
                    case.last_activity_at = now()
            text = (f"{LABELS[flag.type]} flag on {case.id} \"{case.title}\" ({case.severity}): {flag.reason} "
                    f"For {who}. Next step: {NEXT_STEPS[flag.type]}" + (" Athena is drafting a reply for approval." if open_case else ""))
            case_id = case.id
        if long_wait:
            return
        if person is not None and await send_private(self.athena, person.id, text):
            return  # the lead (or the on-call person) heard it in their own DM; the team channel doesn't need it
        await self.athena.dispatcher.notify_team(text, case=case_id, kind="risk_flag")

    # ----- rules, every tick ------------------------------------------------------------

    async def tick(self, at: datetime | None = None) -> dict[str, int] | None:
        if not self.enabled:
            return None
        at = at or now()
        stats = {"phrases": await self._scan_messages(at), "waits": await self._long_waits(at),
                 "reopens": await self._reopens(), "low_scores": await self._low_scores(at)}
        if stats["waits"]:
            hours = self.config.risk_flags.long_wait_hours
            await self.athena.dispatcher.notify_team(f"{stats['waits']} ticket(s) have waited more than {hours:.0f}h for a reply.",
                                                     kind="risk_flag")
        return stats

    async def _scan_messages(self, at: datetime) -> int:
        """Phrases in customer messages that arrived since the last tick."""
        cursor = self.db.kv_get("risk_flags", "cursor") or [(at - timedelta(days=1)).isoformat(), ""]
        since, last_id = datetime.fromisoformat(cursor[0]), cursor[1]
        with self.db.session() as s:
            rows = s.execute(select(Message, Case).join(Case, Case.id == Message.case_id).where(
                Message.direction == "inbound", Case.org_id == self.org_id, Case.kind == "customer",
                or_(Message.created_at > since, (Message.created_at == since) & (Message.id > last_id)))
                .order_by(Message.created_at, Message.id).limit(500)).all()
        raised = 0
        for m, case in rows:
            # A message the bring-in had read in (issue #180) is old news: no refund, legal or VIP flag for it. Decided by
            # the helpdesk's times, as the quiet is (helpdesk.note_wrote_after), never by when Athena brought it in.
            old = stored_before(case, m.created_at, m.external_id)
            for signal, snippets in ({} if old else detect(m.body)).items():
                type = SIGNAL_FLAGS[signal]
                reason = {"refund": "The customer mentions a refund, chargeback or cancellation.",
                          "at_risk": "The customer mentions switching away or taking it public.",
                          "legal": "The customer mentions legal action."}[type]
                _, created = await self.raise_flag(case.id, type, reason=reason, evidence=snippets, source="rule", actor="riskflags")
                raised += created
            if not old and (self.config.risk_flags.vip_emails or self.config.risk_flags.vip_domains or case.customer_id):
                raised += await self._vip(case)
        if rows:
            last_msg = rows[-1][0]
            self.db.kv_set("risk_flags", "cursor", [last_msg.created_at.isoformat(), last_msg.id])
        return raised

    async def _vip(self, case: Case) -> int:
        with self.db.session() as s:
            customer = s.get(Customer, case.customer_id) if case.customer_id else None
        if customer is None or not self.is_vip(customer):
            return 0
        why = "marked VIP" if (customer.meta or {}).get("vip") else "on the VIP list"
        _, created = await self.raise_flag(case.id, "vip", reason=f"The customer is {why}.", evidence=[customer.email or customer.id],
                                           source="person" if (customer.meta or {}).get("vip") else "rule", actor="riskflags")
        return int(created)

    async def _long_waits(self, at: datetime) -> int:
        """Customers waiting longer than long_wait_hours for a reply, by the waiting clock (cases.waiting_since): a reply
        from anywhere, Athena or a teammate in the helpdesk, stops it. The automatic acknowledgment doesn't."""
        self._clear_finished_waits()
        cutoff = at - timedelta(hours=self.config.risk_flags.long_wait_hours)
        with self.db.session() as s:
            waiting = list(s.scalars(select(Case).where(
                Case.org_id == self.org_id, Case.kind == "customer", Case.status.in_(OPEN_STATUSES),
                Case.status != "awaiting_customer", Case.waiting_since.is_not(None), Case.waiting_since <= cutoff)))
            # A case has one at_risk flag. While one is up for any reason the badge is already there, and adding this
            # rule's evidence to it every tick would only fill the audit log. A cleared one can come back up.
            flagged = set(s.scalars(select(CaseFlag.case_id).where(
                CaseFlag.org_id == self.org_id, CaseFlag.type == "at_risk", CaseFlag.cleared_at.is_(None))))
        raised = 0
        for c in waiting:
            if c.id in flagged or brought_in_quiet(c):
                continue  # issue #180: a customer who waits from before the bring-in is a person's to answer, not at risk
            hours = (at - c.waiting_since).total_seconds() / 3600
            _, created = await self.raise_flag(c.id, "at_risk", reason=f"{LONG_WAIT} {hours:.0f}h for our reply.",
                                               evidence=[f"waiting since {c.waiting_since:%Y-%m-%d %H:%M} UTC, no reply since"],
                                               source="rule", actor="riskflags")
            raised += int(bool(created))
        return raised

    def _clear_finished_waits(self) -> int:
        """Take down this rule's flags on cases where the customer isn't waiting on us any more: someone replied, the case
        waits on the customer, or it closed. Quietly: the wait ending is the news."""
        with self.db.session() as s:
            rows = list(s.execute(select(CaseFlag, Case).join(Case, Case.id == CaseFlag.case_id).where(
                CaseFlag.org_id == self.org_id, CaseFlag.type == "at_risk", CaseFlag.source == "rule",
                CaseFlag.cleared_at.is_(None), CaseFlag.reason.startswith(LONG_WAIT),
                or_(Case.waiting_since.is_(None), Case.status == "awaiting_customer", Case.status.not_in(OPEN_STATUSES)))))
            at = now()
            for flag, _ in rows:
                flag.cleared_at, flag.cleared_by = at, "riskflags"
            cleared = [(flag.case_id, flag.type) for flag, _ in rows]
        for case_id, type in cleared:
            self.db.audit(self.org_id, "riskflags", "flag.cleared", case_id, flag=type, note="the customer is no longer waiting")
        return len(cleared)

    def _at_risk(self, s: Any) -> dict[str, datetime | None]:
        """This org's at_risk flags: case id → when a person last cleared it (None while it is up). Athena's own clears
        (the wait rule, a migration) don't count: only a person's clear waits for new evidence, and it still holds after
        the wait rule has raised and cleared the same flag in between."""
        rows = s.execute(select(CaseFlag.case_id, CaseFlag.cleared_at, CaseFlag.cleared_by).where(
            CaseFlag.org_id == self.org_id, CaseFlag.type == "at_risk")).all()
        out: dict[str, datetime | None] = {}
        for case_id, cleared, by in rows:
            if cleared is None:
                out[case_id] = None
            elif not _system_clear(by):
                out[case_id] = cleared
        # The row only keeps its latest clear, so a person's earlier one is read back from the audit log.
        clears = s.execute(select(AuditEvent.case_id, AuditEvent.actor, AuditEvent.detail, AuditEvent.created_at)
                           .join(CaseFlag, CaseFlag.case_id == AuditEvent.case_id).where(
            CaseFlag.org_id == self.org_id, CaseFlag.type == "at_risk", CaseFlag.cleared_at.is_not(None),
            AuditEvent.org_id == self.org_id, AuditEvent.action == "flag.cleared")).all()
        for case_id, actor, detail, at in clears:
            if (detail or {}).get("flag") != "at_risk" or _system_clear(actor) or out.get(case_id, at) is None:
                continue
            if case_id not in out or at > out[case_id]:
                out[case_id] = at
        return out

    @staticmethod
    def _quiet(s: Any, case_ids: Any) -> set[str]:
        """Of these cases, the tickets brought in already waiting whose customer hasn't written since (issue #180). A rule
        that reads the same history every round skips them, as `_long_waits` does: raise_flag would hold the flag back and
        audit that again every round."""
        ids, quiet = sorted({i for i in case_ids if i}), set()
        for n in range(0, len(ids), QUIET_CHUNK):  # in pieces, and only the cases with a bring-in mark, only what the rule reads
            for cid, meta, waiting in s.execute(select(Case.id, Case.meta, Case.waiting_since).where(
                    Case.id.in_(ids[n:n + QUIET_CHUNK]), Case.meta[(BROUGHT_IN, "at")].as_string().is_not(None))):
                if brought_in_quiet(SimpleNamespace(meta=meta, waiting_since=waiting)):
                    quiet.add(cid)
        return quiet

    @staticmethod
    def _fresh(flagged: dict[str, datetime | None], case_id: str, evidence_at: datetime | None) -> bool:
        """A rule raises the flag if there is none, or if a person cleared it and the rule saw something new since:
        a cleared flag isn't raised again by the same old reopens or score."""
        if case_id not in flagged:
            return True
        cleared = flagged[case_id]
        return cleared is not None and evidence_at is not None and evidence_at > cleared

    async def _reopens(self) -> int:
        n = self.config.risk_flags.reopen_threshold
        with self.db.session() as s:
            # Joined to the case: the audit log outlives a case deleted by the retention rules, and a flag on one that is
            # gone would fail the whole round, every round.
            counts = s.execute(select(AuditEvent.case_id, func.count(), func.max(AuditEvent.created_at)).join(
                Case, Case.id == AuditEvent.case_id).where(
                AuditEvent.org_id == self.org_id, AuditEvent.action == "case.reopened", AuditEvent.case_id.is_not(None))
                .group_by(AuditEvent.case_id).having(func.count() >= n)).all()
            flagged = self._at_risk(s)
            quiet = self._quiet(s, (c for c, _, last in counts if self._fresh(flagged, c, last)))
        raised = 0
        for case_id, count, last in counts:
            if case_id in quiet or not self._fresh(flagged, case_id, last):
                continue
            _, created = await self.raise_flag(case_id, "at_risk", reason=f"The case has been reopened {count} times.",
                                               evidence=[f"{count} reopens"], source="rule", actor="riskflags")
            raised += created
        return raised

    async def _low_scores(self, at: datetime) -> int:
        from .db_feedback import CsatResponse  # section 5's table

        low = self.config.feedback.csat.low_score
        with self.db.session() as s:
            rows = s.execute(select(CsatResponse.case_id, CsatResponse.score, CsatResponse.answered_at)
                             .join(Case, Case.id == CsatResponse.case_id).where(
                Case.org_id == self.org_id, CsatResponse.score.is_not(None), CsatResponse.score <= low,
                CsatResponse.answered_at >= at - timedelta(days=30))).all()
            flagged = self._at_risk(s)
            quiet = self._quiet(s, (c for c, _, answered in rows if self._fresh(flagged, c, answered)))
        raised = 0
        for case_id, score, answered in rows:
            if case_id in quiet or not self._fresh(flagged, case_id, answered):
                continue
            _, created = await self.raise_flag(case_id, "at_risk", reason=f"The customer rated their case {score}/5.",
                                               evidence=[f"satisfaction {score}/5"], source="rule", actor="riskflags")
            raised += created
        return raised

    # ----- the model's tool ---------------------------------------------------------------

    def _tool(self) -> Tool:
        async def flag_case(i: dict[str, Any], ctx: ToolContext) -> Any:
            source = "crm" if i["type"] == "vip" else "model"
            flag, created = await self.raise_flag(i["case_id"], i["type"], reason=i["reason"], evidence=i["evidence"],
                                                  source=source, actor=ctx.actor)
            if flag is None:
                return ("No flag was raised: this ticket was brought in already waiting from before Athena saw it, and its "
                        "customer hasn't written since. Say what you saw in the note on your draft for the reviewer.")
            if not created:
                return f"The {LABELS[flag.type]} flag was already up; your evidence was added."
            return (f"Flagged {LABELS[flag.type]}. {flag.routed_to or 'The team'} has been told. Flags don't change what the "
                    f"customer is sent: keep drafting replies for approval as usual.")

        S = {"type": "string"}
        return Tool(
            "flag_case",
            "Flag a customer case for a person's early attention: vip (high value from billing/CRM, plan or lifetime-deal "
            "tier, revenue, seats), angry (clear anger or frustration), at_risk (churn signs, public escalation), refund "
            "(refund, cancellation or chargeback), legal (legal threats). Quote the evidence. Use it for real signals "
            "only; refund, legal and churn phrases are already flagged automatically.",
            schema({"case_id": S, "type": {"type": "string", "enum": list(FLAG_TYPES)}, "reason": S,
                    "evidence": {"type": "array", "items": S, "description": "Quotes from the customer, or facts from a tool result."}},
                   ["case_id", "type", "reason", "evidence"]),
            flag_case, Level.DIAGNOSE, "edit")


def is_long_wait(f: CaseFlag) -> bool:
    """Raised by the long-wait rule (not a person, the model or a phrase)."""
    return f.type == "at_risk" and f.source == "rule" and (f.reason or "").startswith(LONG_WAIT)


def as_dict(f: CaseFlag) -> dict[str, Any]:
    return {"id": f.id, "case_id": f.case_id, "customer_id": f.customer_id, "type": f.type, "label": LABELS.get(f.type, f.type),
            "reason": f.reason, "evidence": f.evidence, "source": f.source, "created_by": f.created_by,
            "created_at": f.created_at.isoformat(timespec="minutes") if f.created_at else None, "routed_to": f.routed_to,
            "cleared_at": f.cleared_at.isoformat(timespec="minutes") if f.cleared_at else None, "cleared_by": f.cleared_by}


def _system_clear(actor: str | None) -> bool:
    """A clear Athena made itself rather than a person: the wait rule or a migration."""
    return actor == "riskflags" or (actor or "").startswith("migration:")
