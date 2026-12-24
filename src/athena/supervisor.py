"""The case supervisor: deterministic, LLM-free. It keeps working when the model is unavailable.

With features.jev_supervisor, Jev answers typed questions at four points and code here decides (jev_supervisor.py has
the table). Without an answer, every step is the plain rule."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from . import closing, followups, rework, routines
from . import jev_supervisor as judged
from .autosend import AutoSender
from .db import Case, Customer, Database, DevIssue, Draft, Message, Outbound, ScheduledJob, now
from .events import OPEN_STATUSES
from .evidence import as_list
from .investigations import evidence_text
from .policy import Level

if TYPE_CHECKING:
    from .config import Config
    from .dispatch import Dispatcher
    from .jev import Jev

log = logging.getLogger("athena.supervisor")

FOLLOWUP_TEMPLATES = {
    1: ("Hi {name},\n\nJust checking in on \"{title}\" ({case_id}). Is everything still working as expected "
        "since our fix? If anything has come back or something new has come up, reply here and we'll pick it up "
        "right away.\n\n— {team}"),
    2: ("Hi {name},\n\nA final check on \"{title}\" ({case_id}). If everything is still working, there's nothing "
        "you need to do and we'll close this out. If you need anything else, just reply to this message.\n\n— {team}"),
}


class Supervisor:
    def __init__(self, db: Database, config: Config, dispatcher: Dispatcher, jev: Jev | None = None):
        self.db = db
        self.config = config
        self.dispatcher = dispatcher
        self.org_id = config.organization_id
        self.on_resolved: list[Callable[[str, str], Any]] = []  # (case id, actor), once resolved with evidence
        self.left_alone: Callable[..., Any] | None = None  # (case, at): why a person has Athena leave a case alone (hands_off.py)
        dispatcher.on_sent.append(self._on_sent)
        self.autosend = AutoSender(db, config, dispatcher)  # replies people let Athena send for them (features.auto_send)
        self.judge = judged.SupervisorJudge(db, config, jev)  # judgments only; answers nothing while its flag is off

    # ----- scheduling -------------------------------------------------------------

    def schedule(self, *, kind: str, due_at: datetime, dedupe_key: str, case_id: str | None = None,
                 payload: dict[str, Any] | None = None) -> bool:
        try:
            with self.db.session() as s:
                s.add(ScheduledJob(kind=kind, due_at=due_at, dedupe_key=dedupe_key, case_id=case_id, payload=payload or {}))
            return True
        except IntegrityError:
            return False

    def cancel(self, case_id: str, kinds: tuple[str, ...]) -> int:
        with self.db.session() as s:
            jobs = s.scalars(select(ScheduledJob).where(ScheduledJob.case_id == case_id, ScheduledJob.status == "pending",
                                                         ScheduledJob.kind.in_(kinds))).all()
            for j in jobs:
                j.status = "cancelled"
            return len(jobs)

    def resolve(self, case_id: str, *, root_cause: str, resolution: str, evidence: list[str], actor: str) -> Case:
        """Resolution needs evidence. Confidence alone is not proof."""
        if not evidence or not any(evidence_text(e).strip() for e in as_list(evidence)):
            raise ValueError("resolution requires verification evidence (health check, customer confirmation, deployed fix, ...)")
        with self.db.session() as s:
            case = s.get(Case, case_id)
            if case is None:
                raise ValueError(f"unknown case {case_id}")
            case.status, case.resolved_at = "resolved", now()
            case.root_cause, case.resolution = root_cause, resolution
            case.needs_attention = False
            case.last_activity_at = now()
            case.meta = {**(case.meta or {}), "verification_evidence": evidence}
            resolved_at, kind = case.resolved_at, case.kind
            withdrawn = self._withdraw(s, case_id, "resolve" if kind == "customer" else "close", actor)
        self.db.audit(self.org_id, actor, "case.resolved", case_id, root_cause=root_cause, evidence=evidence)
        self._audit_withdrawn(withdrawn)
        if kind == "customer":
            p = self.config.policy
            stamp = resolved_at.isoformat(timespec="seconds")
            self.schedule(kind="followup_1", case_id=case_id, due_at=resolved_at + timedelta(hours=p.first_followup_hours),
                          dedupe_key=f"{case_id}:followup_1:{stamp}", payload={"stage": 1})
            self.schedule(kind="followup_2", case_id=case_id, due_at=resolved_at + timedelta(hours=p.second_followup_hours),
                          dedupe_key=f"{case_id}:followup_2:{stamp}", payload={"stage": 2})
        else:
            with self.db.session() as s:
                c = s.get(Case, case_id)
                c.status, c.closed_at = "closed", now()
        for hook in self.on_resolved:
            try:
                hook(case_id, actor)
            except Exception:  # a hook failing must never undo a resolution
                log.exception("an on_resolved hook failed on %s", case_id)
        return case

    def _withdraw(self, s: Any, case_id: str, step: str, actor: str) -> list[dict[str, Any]]:
        """features.recheck_approvals: in the same session as the resolve or close, withdraw the case's drafts that no
        longer apply (recheck.py). Off: nothing changes."""
        if not self.config.feature("recheck_approvals"):
            return []
        from .recheck import withdraw_on_step

        return withdraw_on_step(self.dispatcher, s, case_id, step, actor)

    def _audit_withdrawn(self, withdrawn: list[dict[str, Any]]) -> None:
        for done in withdrawn:
            self.dispatcher.audit_withdrawn(done)

    # ----- the tick ---------------------------------------------------------------

    async def tick(self, at: datetime | None = None) -> dict[str, int]:
        at = at or now()
        self.judge.new_tick()
        stats = {"jobs": 0, "sla_alerts": 0, "stalled": 0, "dev_nudges": 0, "stuck_deliveries": 0}
        if (auto_sent := await self.autosend.tick(at)) is not None:  # None while features.auto_send is off
            stats["auto_sends"] = auto_sent
        stats["jobs"] = await self._run_due_jobs(at)
        # round 10: features.owner_sla replaces the one-time team alert with owner-first warnings (owner_sla.py)
        stats["sla_alerts"] = 0 if self.config.feature("owner_sla") else await self._first_response_sla(at)
        stats["stalled"] = await self._stalled_cases(at)
        stats["dev_nudges"] = await self._dev_issue_updates(at)
        stats["stuck_deliveries"] = await self._stuck_deliveries(at)
        return stats

    async def _run_due_jobs(self, at: datetime) -> int:
        with self.db.session() as s:
            jobs = s.scalars(select(ScheduledJob).where(ScheduledJob.status == "pending", ScheduledJob.due_at <= at)
                             .order_by(ScheduledJob.due_at).limit(100)).all()
        for job in jobs:
            with self.db.session() as s:
                if s.get(ScheduledJob, job.id).status != "pending":
                    continue  # an earlier job in this batch, or a new message, cancelled it
            try:
                await self._run_job(job, at)
                status = "done"
            except Exception:
                log.exception("job %s failed", job.id)
                status = "failed"
            with self.db.session() as s:
                j = s.get(ScheduledJob, job.id)
                if j.status == "pending":
                    j.status, j.done_at = status, now()
        return len(jobs)

    async def _run_job(self, job: ScheduledJob, at: datetime) -> None:
        with self.db.session() as s:
            case = s.get(Case, job.case_id) if job.case_id else None
            customer = s.get(Customer, case.customer_id) if case and case.customer_id else None
        if case is None:
            return
        if job.kind in ("followup_1", "followup_2"):
            if case.status != "resolved":
                return  # reopened, closed, or superseded resolution: no follow-up
            stage = int(job.payload.get("stage", 1))
            if not routines.runs(self.db, "followup_24h" if stage == 1 else "followup_72h", case.product_id):
                self.db.audit(self.org_id, "supervisor", "routine.skipped", case.id, routine=f"followup_{stage}")
                return  # switched off for this project (Routines page)
            with self.db.session() as s:
                skip = followups.skip_reason(s, s.get(Case, case.id))
            if skip is not None:  # spam, a newsletter or autoresponder, or nobody on the team ever replied (#86)
                self.db.audit(self.org_id, "supervisor", "followup.skipped", case.id, stage=stage, reason=skip)
                return
            if self.left_alone is not None and (why := self.left_alone(case, at, handled=True)):
                # A person skipped this ticket (hands_off.py): they handle it themselves, so Athena's follow-up is dropped.
                self.db.audit(self.org_id, "supervisor", "followup.skipped", case.id, stage=stage, reason=str(why))
                return
            if await self._followup_held(job, stage):
                return
            name = (customer.name or "").split(" ")[0] if customer and customer.name else "there"
            body = FOLLOWUP_TEMPLATES[stage].format(name=name, title=case.title, case_id=case.id, team=self.config.policy.team_name)
            level = Level.CUSTOMER if self.config.policy.followups_require_approval else Level.TEMPLATED
            draft = self.dispatcher.create_draft(
                kind="followup", body=body, case_id=case.id, required_level=level, meta={"stage": stage, "template": f"followup_{stage}"},
                internal_summary=f"Scheduled follow-up {stage}/2 after resolution.", created_by="supervisor",
                thread_key=f"{case.id}:followup:{stage}",
            )
            await self.dispatcher.submit(draft)
        elif job.kind in ("mark_ready", "auto_close"):  # auto_close: a job from before mark-only (migration 1403)
            # AI only marks a ticket; a person closes it (closing.py). Silence after the last follow-up is a mark.
            if case.status == "resolved" and (case.last_inbound_at is None or case.last_inbound_at <= job.created_at):
                hours = self.config.policy.mark_ready_after_followup_hours
                sent = "The last follow-up wasn't needed" if (job.payload or {}).get("followup_held") else "Both follow-ups went out"
                reason = f"{sent} and the customer hasn't written in {hours:g} h."
                answers = await self.judge.ask(case.id, ("ready_to_close",), purpose="mark")
                if answers is not None and judged.no(answers["ready_to_close"]):
                    self.db.audit(self.org_id, "supervisor", "case.mark_held", case.id, mark="ready_to_close",
                                  reason=f"Jev: not ready to close ({answers['ready_to_close'].reason})")
                    # Nothing else looks at a resolved case again, so a person is told: held in silence is lost
                    await self.dispatcher.notify_team(f"Not ready to close: {case.id} \"{case.title}\". {reason} But something still "
                                                      "looks open in the conversation (judged by Jev). Please look.", case=case.id, kind="stalled")
                    return
                await self._mark_ready(case.id, reason, by="supervisor", statuses=("resolved",))
        elif job.kind == judged.JUDGE_REPLY:
            if case.status not in OPEN_STATUSES:
                return  # somebody resolved or closed it again meanwhile
            answers = await self.judge.ask(case.id, ("fix_worked", "ready_to_close"), purpose="reply")
            if answers is not None and judged.yes(answers["fix_worked"]) and judged.yes(answers["ready_to_close"]):
                await self._mark_ready(case.id, "The customer wrote that the fix worked, and nothing else is open (judged by Jev).",
                                       by="jev", statuses=OPEN_STATUSES)
        elif job.kind == "reminder":
            await self.dispatcher.notify_team(f"Reminder for {case.id}: {job.payload.get('text', '')}", case=case.id, kind="reminder")

    async def _followup_held(self, job: ScheduledJob, stage: int) -> bool:
        """Whether this follow-up isn't drafted after all: Jev says it's of no use, or the case moved on while Jev was
        answering. When the customer already confirmed the fix, the case is marked ready to close instead."""
        case_id = job.case_id or ""
        answers = await self.judge.ask(case_id, ("followup_useful", "fix_worked"), purpose="followup", followup=f"{stage} of 2")
        if self.judge.on:
            with self.db.session() as s:
                if s.get(Case, case_id).status != "resolved":
                    return True
        if answers is None or not judged.no(answers["followup_useful"]):
            return False
        self.db.audit(self.org_id, "supervisor", "followup.skipped", case_id, stage=stage,
                      reason=f"Jev: a follow-up isn't needed ({answers['followup_useful'].reason})")
        if judged.yes(answers["fix_worked"]):
            self.cancel(case_id, ("followup_2",) if stage == 1 else ("followup_1",))
            await self._mark_ready(case_id, "The customer already confirmed the fix worked (judged by Jev), so no follow-up is needed.",
                                   by="jev", statuses=("resolved",))
        elif stage == 2:  # nothing goes out, so _on_sent never schedules the mark: do it here
            self.schedule(kind="mark_ready", case_id=case_id, payload={"followup_held": True},
                          due_at=now() + timedelta(hours=self.config.policy.mark_ready_after_followup_hours),
                          dedupe_key=f"{case_id}:mark_ready:{job.id}")
        return True

    async def _mark_ready(self, case_id: str, reason: str, *, by: str, statuses: tuple[str, ...]) -> None:
        """Mark the case ready to close and tell the team, once. Only a mark: a person closes it (closing.py)."""
        with self.db.session() as s:
            case = s.get(Case, case_id)
            title = case.title
            marked = case.status in statuses and closing.mark(case, "ready_to_close", reason=reason, by=by)
        if marked:
            self.db.audit(self.org_id, by, "case.marked", case_id, mark="ready_to_close", reason=reason)
            await self.dispatcher.notify_team(
                f"Ready to close: {case_id} \"{title}\". {reason} A person closes it: Close here, in the "
                "console, or in the helpdesk.", case=case_id, kind="ready_to_close")

    async def _on_sent(self, draft: Draft) -> None:
        if draft.kind == "followup" and int((draft.meta or {}).get("stage", 0)) == 2 and draft.case_id:
            self.schedule(kind="mark_ready", case_id=draft.case_id,
                          due_at=now() + timedelta(hours=self.config.policy.mark_ready_after_followup_hours),
                          dedupe_key=f"{draft.case_id}:mark_ready:{draft.id}")
        if draft.kind == "resolution" and draft.case_id:
            meta = draft.meta or {}
            self.resolve(draft.case_id, root_cause=meta.get("root_cause", ""), resolution=draft.body,
                         evidence=meta.get("evidence") or draft.evidence or [], actor="dispatch")

    # ----- watchdogs --------------------------------------------------------------

    def _once(self, namespace: str, key: str, value: str) -> bool:
        if self.db.kv_get(namespace, key) == value:
            return False
        self.db.kv_set(namespace, key, value)
        return True

    async def _first_response_sla(self, at: datetime) -> int:
        cutoff = at - timedelta(minutes=self.config.policy.first_response_minutes)
        with self.db.session() as s:
            late = s.scalars(select(Case).where(Case.org_id == self.org_id, Case.kind == "customer",
                                                Case.first_response_at.is_(None), Case.created_at <= cutoff,
                                                Case.status.in_(OPEN_STATUSES))).all()
        off = routines.all_switched_off(self.db)
        late = [c for c in late if "sla_nudges" not in off.get(c.product_id or "", ())]
        n = 0
        for c in late:
            if self._once("sla_alert", c.id, "first_response"):
                n += 1
                await self.dispatcher.notify_team(f"SLA risk: {c.id} \"{c.title}\" has no first response after "
                                                  f"{self.config.policy.first_response_minutes:.0f} min.", case=c,
                                                  kind="sla_risk")
        return n

    async def _stalled_cases(self, at: datetime) -> int:
        cutoff = at - timedelta(hours=self.config.policy.stall_hours)
        with self.db.session() as s:
            stalled = s.scalars(select(Case).where(Case.org_id == self.org_id, Case.last_activity_at <= cutoff,
                                                   Case.status.in_(("new", "triaged", "investigating", "escalated")))).all()
            drafted = {c.id for c in stalled if self._draft_waits(s, c)}
            for c in stalled:
                if c.id not in drafted:  # a ticket whose draft waits for a person needs that person, not another run
                    c.needs_attention = True
        off = routines.all_switched_off(self.db)
        n = 0
        for c in stalled:
            if "stalled" in off.get(c.product_id or "", ()):
                continue  # still flagged for attention; only the alert is switched off for this project
            if self._once("stall_alert", c.id, at.date().isoformat()):
                if c.id in drafted:
                    if self.left_alone is not None and self.left_alone(c, at):
                        continue  # a person snoozed it: its card comes back by itself, and nobody is nagged before then
                    n += 1
                    await self.dispatcher.notify_team(f"A draft is waiting: {c.id} \"{c.title}\" has a draft that nobody has approved "
                                                      f"or rejected for {self.config.policy.stall_hours:.0f}h.", case=c.id, kind="stalled")
                    continue
                hold, chasing = await self._stall_judged(c, cutoff)
                if hold:
                    continue
                n += 1
                await self.dispatcher.notify_team(f"Stalled: {c.id} \"{c.title}\" has had no activity for "
                                                  f"{self.config.policy.stall_hours:.0f}h (status {c.status}).{chasing}", case=c.id, kind="stalled")
        return n

    @staticmethod
    def _draft_waits(s: Any, case: Case) -> bool:
        """An answer, or a proposal to close without one, waits for approval, and the customer hasn't written since it
        was made (rework.waiting_draft: the same test keeps a waiting draft from being written again)."""
        return rework.waiting_draft(s, case)

    async def _stall_judged(self, case: Case, cutoff: datetime) -> tuple[bool, str]:
        """(hold today's stall alert, words to add to it). (False, "") is the plain alert."""
        if case.kind != "customer":
            return False, ""  # Athena's own work items have no customer to wait on
        answers = await self.judge.ask(case.id, ("stalled", "chasing"), purpose="stall")
        if answers is None:
            return False, ""
        with self.db.session() as s:
            if s.get(Case, case.id).last_activity_at > cutoff:
                return True, ""  # somebody wrote or acted while Jev was answering
        if judged.picked(answers["stalled"], "waiting_on_customer") and judged.no(answers["chasing"]):
            self.db.audit(self.org_id, "supervisor", "stall.held", case.id,
                          reason=f"Jev: waiting on the customer ({answers['stalled'].reason})")
            return True, ""
        return False, " The customer is chasing us." if judged.yes(answers["chasing"]) else ""

    async def _dev_issue_updates(self, at: datetime) -> int:
        off = routines.all_switched_off(self.db)
        with self.db.session() as s:
            due = s.scalars(select(DevIssue).where(DevIssue.next_update_due.is_not(None), DevIssue.next_update_due <= at,
                                                   DevIssue.state.not_in(("verified", "closed")))).all()
            due = [i for i in due if "dev_overdue" not in off.get(getattr(s.get(Case, i.case_id), "product_id", None) or "", ())]
            for issue in due:
                issue.next_update_due = at + timedelta(hours=24)
                case = s.get(Case, issue.case_id)
                if case is not None and case.status not in ("closed",):
                    case.needs_attention = True
                    s.add(Message(case_id=case.id, direction="internal", author="supervisor",
                                  body=f"Engineering update overdue for {issue.url or issue.id} (state '{issue.state}')."))
        for issue in due:
            await self.dispatcher.notify_team(f"Engineering update overdue: {issue.url or issue.id} for {issue.case_id} "
                                              f"(state '{issue.state}', owner {issue.owner or 'unassigned'}).",
                                              case=issue.case_id, kind="dev_overdue")
        return len(due)

    async def _stuck_deliveries(self, at: datetime) -> int:
        """A send that never confirmed is ambiguous. Ask a human instead of risking a duplicate."""
        with self.db.session() as s:
            stuck = s.scalars(select(Outbound).where(Outbound.status == "sending",
                                                     Outbound.created_at <= at - timedelta(minutes=15))).all()
            cases = {}
            for o in stuck:
                o.status = "unknown"
                draft = s.get(Draft, o.draft_id)
                cases[o.id] = draft.case_id if draft else None
        for o in stuck:
            await self.dispatcher.notify_team(f"Delivery {o.id} for draft {o.draft_id} never confirmed. Check the "
                                              f"channel before resending; Athena will not retry it automatically.",
                                              case=cases[o.id], kind="delivery_unknown")
        return len(stuck)
