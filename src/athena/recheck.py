"""Checking waiting approvals again (issue #81).

A draft is written at one moment; days later the ticket may be answered, closed or gone, and the draft still asks for
approval. "Check again" reads where each case stands now (Athena's record, and the helpdesk conversation when the
connector can read it) and withdraws the drafts that no longer apply, with the reason. The rest are kept and marked as
checked. "Check and redraft" also asks for a fresh draft on each case that lost its draft and still waits on the team,
through `Athena.queue_case`, so the one-run-per-case rule and the budgets apply. Dismiss sets aside a selection with one
reason, as rejecting does one draft, without flagging the case.

Nothing here sends, approves, runs an action or changes a case's status. A withdrawn or dismissed draft keeps status
"superseded" (every send path refuses it), is never deleted, and carries who, when and why in its meta
(`dispatch.WITHDRAWN`), on its case as a note, and in the audit trail.

With `features: {recheck_approvals: true}`, also: resolving or closing a case in Athena withdraws its drafts that no
longer apply (`withdraw_on_step`, supervisor.py), an old action draft is refused on approval (dispatch.py), an approved
draft refused because its case closed is withdrawn, and `recheck.scheduled` runs "check only" on a schedule (`tick`).
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from sqlalchemy import and_, or_, select

from .db import KV, AuditEvent, Case, Draft, Message, Outbound, now
from .db_inbound import has_reply_channel
from .dispatch import AFTER_CLOSE_KINDS
from .events import CUSTOMER_FACING_KINDS, OPEN_STATUSES
from .helpdesk import is_team_reply, parse_time
from .scope import Scope, scope_for

if TYPE_CHECKING:
    from .runtime import Athena

log = logging.getLogger("athena.recheck")

# Drafts a check may withdraw: what reaches the customer, and actions that run. Internal drafts (an engineering issue,
# a notice) are kept: a closed case doesn't make them wrong, and nothing in them reaches the customer.
CHECKED_KINDS = (*CUSTOMER_FACING_KINDS, "ack", "action")
KEEP_ON_RESOLVED = ("followup", "resolution", "survey", "review_invite")  # what a resolved case still sends
# Withdrawn for one of these and the customer isn't waiting on the team, whatever Athena's own case row still says:
# "Check and redraft" starts no run for it.
ENDED = ("case_closed", "case_resolved", "gone", "merged", "spam", "closed_in_helpdesk", "teammate_replied", "followup_window_passed")
# Audit actions that mean a case's status moved (for an action draft: the case moved on since it was proposed).
STATUS_ACTIONS = ("case.resolved", "case.closed", "case.reopened", "case.closed_without_reply")
SEEN_NS = "recheck_seen"  # draft id -> when it was last checked and kept
STATE_NS = "recheck"
LIVE_READS_AT_ONCE = 4
LIVE_READS_DEADLINE = 120.0  # seconds a whole pass may spend reading the helpdesk; the rest is counted as not read


class RecheckError(Exception):
    """A person may not do this (not a reviewer, no reason given). Shown to them as it is."""


@dataclass
class Result:
    checked: int = 0
    withdrawn: int = 0
    kept: int = 0
    unread: int = 0  # the helpdesk read failed or timed out: kept
    no_case: int = 0  # nothing to check against: kept
    not_found: int = 0  # unknown, or not this person's to see: untouched, and not told apart
    not_waiting: int = 0  # already decided or replaced
    changed: int = 0  # approved, edited or withdrawn by someone else during the check: left as it is
    reasons: dict[str, int] = field(default_factory=dict)
    redraft: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        out = {k: getattr(self, k) for k in ("checked", "withdrawn", "kept", "unread", "no_case", "not_found", "not_waiting",
                                             "changed", "reasons")}
        if self.redraft is not None:
            out["redraft"] = self.redraft
        return out


@dataclass
class _Item:
    draft: Draft
    case: Case | None
    verdict: tuple[str, str] | None = None  # (code, reason) to withdraw; None keeps it
    unread: bool = False


# ----- the rules ---------------------------------------------------------------------------------------------------


def local_verdict(s: Any, d: Draft, case: Case, *, followup_max_age: timedelta | None = None,
                  at: datetime | None = None) -> tuple[str, str] | None:
    """Why this draft no longer applies by Athena's own record, or None. `followup_max_age`: a follow-up waiting longer
    than this is withdrawn (recheck.followup_max_age_hours); "just checking in" a week late helps nobody (#86)."""
    if d.kind not in CHECKED_KINDS:
        return None
    if case.status == "closed" and d.kind not in AFTER_CLOSE_KINDS:
        return "case_closed", "the case is closed"
    if case.status == "resolved" and d.kind not in KEEP_ON_RESOLVED:
        return "case_resolved", "the case is resolved"
    # A chasing customer adds nothing the draft misses: their messages up to then don't count against it (callback.py)
    fits = str((d.meta or {}).get("still_fits_at") or "")
    after = list(s.scalars(select(Message).where(Message.case_id == case.id, Message.created_at > d.created_at,
                                                 Message.direction.in_(("inbound", "outbound"))).order_by(Message.created_at)))
    for m in after:  # internal notes don't count
        if m.direction == "inbound" and m.created_at.isoformat() > fits:
            return "customer_wrote", "the customer wrote after this draft was made"
        if is_team_reply(m):
            return "teammate_replied", f"{m.author or 'a teammate'} replied after this draft was made"
    # Only on a resolved case: a reopened one that lost its follow-up may still get a fresh draft (Check and redraft).
    if (d.kind == "followup" and case.status == "resolved" and followup_max_age is not None
            and d.created_at < (at or now()) - followup_max_age):
        hours = followup_max_age.total_seconds() / 3600
        return "followup_window_passed", f"follow-up window passed: it has waited longer than {hours:g} hours"
    if d.kind != "action":
        return None
    # Only a newer proposal of the same action replaces this one: an ack, a note or a reply on the case doesn't (#93).
    tool = (d.action or {}).get("tool")
    newer = next((n for n in s.scalars(select(Draft).where(Draft.case_id == case.id, Draft.kind == "action",
                                                           Draft.created_at > d.created_at, Draft.thread_key != d.thread_key))
                  if (n.action or {}).get("tool") == tool), None)
    if newer is not None:
        return "newer_draft", f"a newer {tool or 'action'} draft was made on the case after this action was proposed"
    if _status_moved(s, d, case):
        return "status_changed", "the case's status changed after this action was proposed"
    return None


def _status_moved(s: Any, d: Draft, case: Case) -> bool:
    was = (d.meta or {}).get("case_status")
    if was is not None and was != case.status:
        return True
    if any(t is not None and t > d.created_at for t in (case.resolved_at, case.closed_at)):
        return True
    for a in s.scalars(select(AuditEvent).where(AuditEvent.case_id == case.id, AuditEvent.created_at > d.created_at,
                                                AuditEvent.action.in_((*STATUS_ACTIONS, "case.status_from_helpdesk", "case.updated")))):
        if a.action in STATUS_ACTIONS or "status" in (a.detail or {}):
            return True
    return False


def live_verdict(d: Draft, state: dict[str, Any], own: set[str]) -> tuple[str, str] | None:
    """Why this draft no longer applies by the helpdesk conversation as it is now, or None."""
    if state.get("gone"):
        return "gone", "the conversation is gone from the helpdesk"
    if state.get("merged"):
        return "merged", "the conversation was merged into another one in the helpdesk"
    status = str(state.get("status") or "").lower()
    if status == "spam":
        return "spam", "the conversation is marked as spam in the helpdesk"
    if status == "closed" and d.kind not in AFTER_CLOSE_KINDS:
        return "closed_in_helpdesk", "the conversation is closed in the helpdesk"
    for t in state.get("turns") or []:
        at = parse_time(t.get("at"))
        if at is None or at <= d.created_at:
            continue
        if t.get("who") == "customer" and at.isoformat() > str((d.meta or {}).get("still_fits_at") or ""):  # callback.py
            return "customer_wrote", "the customer wrote in the helpdesk after this draft was made"
        if t.get("who") == "team" and str(t.get("id")) not in own:
            return "teammate_replied", "a teammate replied in the helpdesk after this draft was made"
    return None


# ----- the check -----------------------------------------------------------------------------------------------------


class Rechecker:
    def __init__(self, athena: Athena):
        self.athena = athena
        self.db = athena.db
        self.config = athena.config
        self._redraft_lock = asyncio.Lock()

    def reviewer(self, actor: str) -> Any:
        person = self.athena.identity.get(actor)
        if not self.athena.policy.is_reviewer(person):
            raise RecheckError("only people who may reject drafts can check or dismiss them")
        return person

    async def check(self, draft_ids: list[str], *, actor: str, via: str, scope: Scope | None, redraft: bool = False,
                    read_live: bool = True) -> Result:
        """Check these drafts again. `scope`: only drafts this person may see (None: all, for the scheduled check).
        `redraft`: also ask for a fresh draft where one was withdrawn (`actor` is who asks; budgets apply)."""
        result = Result()
        items = self._load(list(dict.fromkeys(draft_ids)), scope, result)
        if read_live:
            await self._read_live(items)
        lost: list[str] = []
        ended: set[str] = set()
        for it in items:
            d = it.draft
            if it.verdict is not None:
                code, reason = it.verdict
                done = self.athena.dispatcher.withdraw(d.id, actor=actor, code=code, reason=reason, via=via, revision=d.revision)
                if done is None:
                    result.changed += 1
                    continue
                result.withdrawn += 1
                result.reasons[code] = result.reasons.get(code, 0) + 1
                if d.case_id:
                    (ended.add(d.case_id) if code in ENDED else lost.append(d.case_id))
                continue
            result.kept += 1
            if it.case is None:
                result.no_case += 1
            elif it.unread:
                result.unread += 1
            self._seen(d.id, actor, "not read in the helpdesk" if it.unread else "no case" if it.case is None else "still applies")
        if redraft:
            result.redraft = await self.redraft(list(dict.fromkeys(lost + sorted(ended))), actor=actor, via=via, ended=ended)
        self.db.audit(self.config.organization_id, actor, "approvals.checked", None, via=via, redraft=redraft,
                      **{k: v for k, v in result.as_dict().items() if k != "redraft"})
        return result

    def _load(self, ids: list[str], scope: Scope | None, result: Result) -> list[_Item]:
        items: list[_Item] = []
        max_age = timedelta(hours=float(self.config.recheck.followup_max_age_hours))
        with self.db.session() as s:
            for draft_id in ids:
                d = s.get(Draft, draft_id)
                case = s.get(Case, d.case_id) if d is not None and d.case_id else None
                if d is None or (scope is not None and d.case_id and not scope.allows_case(case)):
                    result.not_found += 1  # the same answer for "no such draft" and "not yours to see"
                    continue
                if d.status != "pending":
                    result.not_waiting += 1
                    continue
                result.checked += 1
                it = _Item(draft=d, case=case)
                if case is not None:
                    it.verdict = local_verdict(s, d, case, followup_max_age=max_age)
                items.append(it)
            s.expunge_all()
        return items

    async def _read_live(self, items: list[_Item]) -> None:
        """One read per conversation, a few at a time, each under recheck.live_read_timeout_seconds. A read that fails,
        times out or isn't reached before the pass's deadline keeps its drafts (counted as not read)."""
        wanted = [it for it in items if it.verdict is None and it.case is not None and it.draft.kind in CHECKED_KINDS
                  and it.case.thread_ref and has_reply_channel(it.case.thread_ref, it.case.meta)  # a webhook's ref is no helpdesk id
                  and getattr(self.athena.connectors.get(it.case.connector or ""), "live_state", None)]
        if not wanted:
            return
        by_case: dict[str, list[_Item]] = {}
        for it in wanted:
            by_case.setdefault(it.case.id, []).append(it)
        own = self._own_refs(list(by_case))
        gate = asyncio.Semaphore(LIVE_READS_AT_ONCE)
        deadline = time.monotonic() + LIVE_READS_DEADLINE
        timeout = float(self.config.recheck.live_read_timeout_seconds)

        async def read(case: Case) -> dict[str, Any] | None:
            async with gate:
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                conn = self.athena.connectors.get(case.connector or "")
                try:
                    return await asyncio.wait_for(conn.live_state(case.thread_ref), timeout=min(timeout, left))
                except Exception:  # noqa: BLE001 - an unreadable helpdesk keeps the draft; never taken as "gone"
                    log.warning("could not read %s for a check of case %s", case.connector, case.id, exc_info=True)
                    return None

        cases = [group[0].case for group in by_case.values()]
        states = await asyncio.gather(*(read(c) for c in cases))
        for case, state in zip(cases, states, strict=True):
            for it in by_case[case.id]:
                if not isinstance(state, dict):
                    it.unread = True
                else:
                    it.verdict = live_verdict(it.draft, state, own.get(case.id, set()))

    def _own_refs(self, case_ids: list[str]) -> dict[str, set[str]]:
        """The helpdesk ids of what Athena itself posted on these cases: not a teammate's reply."""
        out: dict[str, set[str]] = {}
        with self.db.session() as s:
            for case_id, ref in s.execute(select(Draft.case_id, Outbound.provider_ref).join(Draft, Draft.id == Outbound.draft_id)
                                          .where(Draft.case_id.in_(case_ids), Outbound.provider_ref.is_not(None))):
                out.setdefault(case_id, set()).add(str(ref))
        return out

    def _seen(self, draft_id: str, actor: str, result: str) -> None:
        self.db.kv_set(SEEN_NS, draft_id, {"at": now().isoformat(timespec="seconds") + "Z", "by": actor, "result": result})

    def seen(self, draft_ids: list[str]) -> dict[str, dict[str, Any]]:
        """When each of these drafts was last checked and kept, for the Approvals rows."""
        if not draft_ids:
            return {}
        with self.db.session() as s:
            rows = s.scalars(select(KV).where(KV.namespace == SEEN_NS, KV.key.in_(draft_ids)))
            return {r.key: r.value for r in rows if isinstance(r.value, dict)}

    # ----- redraft -----------------------------------------------------------------------------------------------

    async def redraft(self, case_ids: list[str], *, actor: str, via: str, ended: set[str] | None = None) -> dict[str, Any]:
        """Ask for a fresh draft on each case that still waits on the team, through `queue_case` (one run per case, the
        per-case hourly cap, the person's own AI), within recheck.redrafts_per_hour and _per_day for the whole team."""
        out: dict[str, Any] = {"started": 0, "already_running": 0, "over_budget": 0, "not_waiting": 0, "refused": 0, "reasons": []}
        async with self._redraft_lock:  # two passes at once can't both spend the last of the budget
            for case_id in case_ids:
                if case_id in (ended or ()) or not self._still_waiting(case_id):
                    out["not_waiting"] += 1
                    continue
                if (why := self._over_budget()) is not None:
                    out["over_budget"] += 1
                    if why not in out["reasons"]:
                        out["reasons"].append(why)
                    continue
                answer = self.athena.queue_case(case_id, actor)
                if answer.get("queued"):
                    out["started"] += 1
                    self._spent()
                    self.db.audit(self.config.organization_id, actor, "draft.redraft_requested", case_id, via=via,
                                  ai=answer.get("with"))
                    continue
                reason = str(answer.get("reason") or "")
                if "already working" in reason:
                    out["already_running"] += 1
                else:
                    out["refused"] += 1
                    if reason and reason not in out["reasons"]:
                        out["reasons"].append(reason)
                self.db.audit(self.config.organization_id, actor, "draft.redraft_refused", case_id, via=via, reason=reason[:300])
        return out

    def _still_waiting(self, case_id: str) -> bool:
        """A customer case that is open, waits on the team, and has no other customer draft waiting."""
        with self.db.session() as s:
            case = s.get(Case, case_id)
            if case is None or case.kind != "customer" or case.status not in OPEN_STATUSES or case.status == "awaiting_customer":
                return False
            if case.waiting_since is None:
                return False
            other = s.scalars(select(Draft.id).where(Draft.case_id == case_id, Draft.status == "pending",
                                                     Draft.kind.in_(CUSTOMER_FACING_KINDS)).limit(1)).first()
            return other is None

    def _stamps(self) -> list[str]:
        cutoff = (now() - timedelta(days=2)).isoformat()
        return [t for t in self.db.kv_get(STATE_NS, "redrafts", []) or [] if isinstance(t, str) and t >= cutoff]

    def _local_day(self, at: datetime) -> str:
        try:
            zone = ZoneInfo(self.config.timezone)
        except Exception:  # noqa: BLE001 - an unknown zone counts the day in UTC
            zone = ZoneInfo("UTC")
        return at.replace(tzinfo=ZoneInfo("UTC")).astimezone(zone).date().isoformat()

    def _over_budget(self) -> str | None:
        r = self.config.recheck
        stamps = self._stamps()
        hour = (now() - timedelta(hours=1)).isoformat()
        if sum(1 for t in stamps if t >= hour) >= r.redrafts_per_hour:
            return f"the team's redraft limit for this hour ({r.redrafts_per_hour}) is used up"
        today = self._local_day(now())
        if sum(1 for t in stamps if self._local_day(datetime.fromisoformat(t)) == today) >= r.redrafts_per_day:
            return f"the team's redraft limit for today ({r.redrafts_per_day}) is used up"
        try:
            used = self.athena.background.budget_used()
        except Exception:  # noqa: BLE001 - no background budget to read
            used = None
        if used is not None and used >= 1:
            return "the team's monthly model budget is used up"
        return None

    def _spent(self) -> None:
        self.db.kv_set(STATE_NS, "redrafts", [*self._stamps(), now().isoformat()])

    # ----- dismiss -------------------------------------------------------------------------------------------------

    def dismiss(self, draft_ids: list[str], *, actor: str, reason: str, via: str) -> Result:
        """Set these drafts aside with one reason. Like reject: a reviewer, each case in their scope. Unlike reject: the
        case is not flagged for Athena to rethink, and no rejection is counted against the draft's author."""
        person = self.reviewer(actor)
        reason = " ".join(str(reason or "").split())[:500]
        if not reason:
            raise RecheckError("say why these drafts are dismissed")
        scope = scope_for(person)
        result = Result()
        for draft_id in dict.fromkeys(draft_ids):
            with self.db.session() as s:
                d = s.get(Draft, draft_id)
                case = s.get(Case, d.case_id) if d is not None and d.case_id else None
                if d is None or (d.case_id and not scope.allows_case(case)):
                    result.not_found += 1
                    continue
                if d.status != "pending":
                    result.not_waiting += 1
                    continue
                result.checked += 1
                done = self.athena.dispatcher.withdraw_in(s, d, actor=actor, code="dismissed", reason=reason, via=via, dismissed=True)
            if done is None:
                result.changed += 1
                continue
            self.athena.dispatcher.audit_withdrawn(done)
            result.withdrawn += 1
        result.reasons = {"dismissed": result.withdrawn} if result.withdrawn else {}
        return result

    # ----- on its own (features.recheck_approvals) ------------------------------------------------------------------

    async def tick(self) -> dict[str, Any] | None:
        """recheck.scheduled: "check only" over drafts waiting longer than recheck.scheduled_after_hours, a batch per
        run, every recheck.scheduled_every_minutes. None when it isn't due or isn't on."""
        r = self.config.recheck
        if not self.config.feature("recheck_approvals") or not r.scheduled:
            return None
        last = self.db.kv_get(STATE_NS, "last_run")
        if last and datetime.fromisoformat(last) > now() - timedelta(minutes=float(r.scheduled_every_minutes)):
            return None
        self.db.kv_set(STATE_NS, "last_run", now().isoformat())
        cutoff = now() - timedelta(hours=float(r.scheduled_after_hours))
        cursor = self.db.kv_get(STATE_NS, "cursor")  # where the last batch stopped, so every draft gets its turn
        with self.db.session() as s:
            q = select(Draft.id, Draft.created_at).where(Draft.status == "pending", Draft.created_at <= cutoff)
            order = (Draft.created_at, Draft.id)  # the id breaks ties, so drafts made in the same instant all get their turn
            after = q
            if isinstance(cursor, dict) and cursor.get("at"):
                at = datetime.fromisoformat(cursor["at"])
                after = q.where(or_(Draft.created_at > at, and_(Draft.created_at == at, Draft.id > str(cursor.get("id") or ""))))
            rows = list(s.execute(after.order_by(*order).limit(int(r.scheduled_batch))))
            if not rows and cursor:  # reached the end: start again from the oldest
                rows = list(s.execute(q.order_by(*order).limit(int(r.scheduled_batch))))
        if not rows:
            self.db.kv_set(STATE_NS, "cursor", None)
            return {"checked": 0}
        self.db.kv_set(STATE_NS, "cursor", {"at": rows[-1][1].isoformat(), "id": rows[-1][0]})
        result = await self.check([row[0] for row in rows], actor="athena", via="schedule", scope=None)
        return result.as_dict()


def withdraw_on_step(dispatcher: Any, s: Any, case_id: str, step: str, actor: str) -> list[dict[str, Any]]:
    """features.recheck_approvals: Athena just resolved (`step` "resolve") or closed ("close") this case in session `s`.
    Withdraw its pending drafts that no longer apply: the customer-facing kinds and actions. A follow-up, resolution,
    survey or review invite is kept on resolve, a review invite on close. Returns what was withdrawn, to audit after
    the commit."""
    keep = KEEP_ON_RESOLVED if step == "resolve" else AFTER_CLOSE_KINDS
    reason = "the case was resolved" if step == "resolve" else "the case was closed"
    done = []
    for d in s.scalars(select(Draft).where(Draft.case_id == case_id, Draft.status == "pending", Draft.kind.in_(CHECKED_KINDS))):
        if d.kind in keep:
            continue
        code = "case_resolved" if step == "resolve" else "case_closed"
        if (row := dispatcher.withdraw_in(s, d, actor=actor, code=code, reason=reason, via=step)) is not None:
            done.append(row)
    return done
