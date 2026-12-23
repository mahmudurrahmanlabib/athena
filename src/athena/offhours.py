"""What Athena does while nobody is on shift (sprint tasks I and P, issues #103 and #104; features.off_hours).

coverage.py knows when a product is alone and queue.py keeps what waits. This module acts on both:

- **L0 to L2 run on their own.** The fixed acknowledgment goes out at intake (the SLA clock's delayed one doesn't wait
  for a late ticket nobody is there to answer), and an engineering issue, which needs a person while someone is on
  shift, is filed at L2. `off_hours.auto_upto_level` lowers this; `policy.auto_allowed_up_to` still holds; a level a lead
  set on the product wins. Each automatic step is audited as `athena:auto`.
- **L3 and L4 stall.** A draft or action that waits for a reviewer is put on the queue (`stalled`), and the customer gets
  one holding reply (holding.py). L5 is queued too; the pager reaches a person.
- **At shift start** (`tick`), each queued case is one card in its thread, L5 first, then L4, then L3 by waiting time.
  A row is marked shown before its card goes out, so a second tick never posts it twice. A draft whose card was held for
  a brought-in ticket (issue #180, Dispatcher.card_held) gets none while the customer hasn't written again.

With the flag off, every function here answers "nothing to do".
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select

from . import coverage, queue
from .db import AuditEvent, Case, DevIssue, Draft, Message, Product, now
from .db_pager import Page
from .db_queue import QueuedAction
from .events import UNJUDGED
from .policy import Level

if TYPE_CHECKING:
    from .runtime import Athena
    from .scope import Scope
    from .tooling import Tool, ToolContext

log = logging.getLogger("athena.offhours")

AUTO = "athena:auto"  # the actor of everything Athena did on its own while alone; never a person (closing.is_person)
AUTO_DONE = ("auto.done", "dev_issue.linked", "dispatch.sent")  # audit entries that are an action, not a note about one
AUTO_KINDS = ("ack", "dev_issue", "holding")
CHASING = 10  # queue priority a chasing customer adds (callback.py)
MAX_CARDS = 10  # cards per product and tick: a long night doesn't flood the channel (the rest follow, a tick apart)
_COMMON = frozenset("a an and are as at after be been by can for from has have in is it its not of on or our that "
                    "the their this to was were when with".split())


_NOISE = re.compile(r"https?://\S+|\b[\w.-]+\.(?:com|net|org|io|dev|app|site|cloud|co)\b|\b\d{1,3}(?:\.\d{1,3}){3}\b|"
                    r"\b(?=[0-9a-f]*\d)[0-9a-f]{8,}\b|#\d+|\b\d{5,}\b", re.IGNORECASE)
_NOT = re.compile(r"\b(?:cannot|can['’]?t|(?:is|are|do|does|did|was|were|has|have|wo|would|could|should)n['’]?t|never|no|without)\b", re.IGNORECASE)


def fingerprint(title: str) -> str:
    """The words that say what an issue is about, without ids, hosts or order: two reports of one problem match. A
    status code, a version and a "not" stay: 404 and 500, PHP 8.1 and 8.4, "can" and "can't" are different problems."""
    text = _NOT.sub(" not ", _NOISE.sub(" ", (title or "").lower()))
    words = {w.strip(".,:;!?()[]'\"`") for w in text.split()}
    words = {w for w in words if (len(w) > 1 or w.isdigit()) and (w == "not" or w not in _COMMON)}
    return " ".join(sorted(words)) if any(w.isalpha() and w != "not" for w in words) else ""


def handled(org: str, since: datetime) -> list[Any]:
    """WHERE clauses for what Athena did on her own since then: tools, filed or linked issues and automatic sends. Not the
    holding replies, which are counted apart, and not her notes about a case (callback.judged, holding.sent)."""
    return [AuditEvent.org_id == org, AuditEvent.actor == AUTO, AuditEvent.action.in_(AUTO_DONE), AuditEvent.created_at >= since,
            func.coalesce(AuditEvent.detail["kind"].as_string(), "") != "holding"]


class OffHours:
    def __init__(self, athena: Athena):
        self.athena = athena
        self.db = athena.db
        self.config = athena.config
        self._filing: dict[str, asyncio.Lock] = {}

    @property
    def on(self) -> bool:
        return coverage.active(self.athena)

    @property
    def cfg(self) -> Any:
        return self.config.off_hours

    def alone(self, product_id: str | None) -> bool:
        return self.on and coverage.alone(self.athena, product_id)

    def alone_on(self, case_id: str | None) -> bool:
        """Nobody is on shift for this case's product (False for a case that doesn't exist)."""
        if not self.on or not case_id:
            return False
        with self.db.session() as s:
            case = s.get(Case, case_id)
            if case is None:
                return False
            product_id = case.product_id
        return coverage.alone(self.athena, product_id)

    # ----- L0 to L2: Athena does it -------------------------------------------------------------

    def draft_level(self, kind: str, product_id: str | None, default: int) -> int:
        """The level a new draft gets (dispatcher.level_for): the product's own level, else, for an engineering issue
        while alone, L2. Nothing else is ever lowered: a customer message keeps its floor."""
        level = self.athena.levels.for_draft(kind, product_id, default)
        if (kind == "dev_issue" and level == Level.CUSTOMER and int(self.cfg.auto_upto_level) >= Level.TEMPLATED
                and not self._set_by_lead(f"draft:{kind}", product_id) and self.alone(product_id)):
            return int(Level.TEMPLATED)
        return level

    def _set_by_lead(self, action: str, product_id: str | None) -> bool:
        """A lead chose this level: in Autonomy levels, or, for issues, how the product files them (issues.py)."""
        from .db_automation import ProductActionLevel

        if not product_id:
            return False
        with self.db.session() as s:
            product = s.get(Product, product_id)
            if action == "draft:dev_issue" and product is not None and (product.settings or {}).get("issue_level"):
                return True
            if not self.athena.levels.enabled:
                return False
            return s.scalars(select(ProductActionLevel.id).where(ProductActionLevel.product_id == product_id,
                                                                 ProductActionLevel.action == action)).first() is not None

    def auto_actor(self, draft: Draft) -> str | None:
        """Who an automatic send is recorded as: `athena:auto` while alone, None (the policy, as before) otherwise."""
        return AUTO if draft.kind in AUTO_KINDS and self.alone_on(draft.case_id) else None

    def acknowledge_now(self, product_id: str | None) -> bool:
        """The acknowledgment goes at intake even with the SLA clock on: nobody is there to answer before the target."""
        return int(self.cfg.auto_upto_level) >= Level.TEMPLATED and self.alone(product_id)

    def note_tool(self, tool: Tool, level: int, case_id: str | None, ctx: ToolContext) -> None:
        """One audit entry for an L1 or L2 tool Athena ran by itself while alone (a tag, a note, a link)."""
        if ctx.origin != "proactive" or not Level.READ < level <= Level.TEMPLATED or tool.name == "escalate_to_engineering":
            return  # an issue is audited when it is filed, as a draft
        if tool.name.startswith("draft_") or not self.alone_on(case_id):
            return  # a draft isn't the action; its own entry says what became of it
        self.db.audit(self.config.organization_id, AUTO, "auto.done", case_id, tool=tool.name, level=int(level))

    def filing(self, case_id: str | None) -> asyncio.Lock:
        """Held from the duplicate check until the issue is filed, per product: two cases escalated at once file one."""
        with self.db.session() as s:
            case = s.get(Case, case_id) if case_id else None
            key = (case.product_id if case is not None else None) or "*"
        return self._filing.setdefault(key, asyncio.Lock())

    def scrub(self, case_id: str, text: str) -> str:
        """Text for an issue nobody reads first: without secrets, contact details, IP addresses or the customer's name."""
        _, names, _ = self.athena.evals.state(case_id, None)
        return self.athena.evals.scrub(text, names)

    def files_alone(self, case_id: str) -> bool:
        """An issue on this case would be filed with no person reading it, and no lead asked for that."""
        with self.db.session() as s:
            case = s.get(Case, case_id)
            product_id = case.product_id if case is not None else None
        return self.alone_on(case_id) and not self._set_by_lead("draft:dev_issue", product_id)

    def same_issue(self, case_id: str, title: str) -> DevIssue | None:
        """An open engineering issue on another case of this product about the same problem, so one bug is filed once."""
        if not self.on or not (mark := fingerprint(title)):
            return None
        with self.db.session() as s:
            case = s.get(Case, case_id)
            if case is None:
                return None
            rows = s.scalars(select(DevIssue).join(Case, Case.id == DevIssue.case_id).where(
                Case.org_id == self.config.organization_id, Case.product_id == case.product_id if case.product_id
                else Case.product_id.is_(None), DevIssue.state.in_(("open", "fix_proposed")), DevIssue.url != "")
                .order_by(DevIssue.updated_at.desc()).limit(300))
            return next((r for r in rows if fingerprint(r.title) == mark), None)

    def link_issue(self, case_id: str, found: DevIssue, *, actor: str) -> str:
        """Link a case to an issue that is filed already, instead of filing it twice."""
        with self.db.session() as s:
            linked = s.scalars(select(DevIssue.id).where(DevIssue.case_id == case_id, DevIssue.url == found.url)).first()
            if linked is None:
                s.add(DevIssue(case_id=case_id, url=found.url, title=found.title, state=found.state, owner=found.owner,
                               next_update_due=found.next_update_due))
                case = s.get(Case, case_id)
                if case is not None and case.status in ("new", "triaged", "investigating"):
                    case.status = "escalated"
        if linked is None:
            self.db.audit(self.config.organization_id, AUTO if self.alone_on(case_id) else actor, "dev_issue.linked", case_id,
                          url=found.url, also_on=found.case_id)
        return f"This problem is filed already: {found.url}. The case is linked to it; no second issue was filed."

    # ----- L3 to L5: queued ---------------------------------------------------------------------

    async def on_review(self, draft: Draft) -> bool:
        """A draft waits for a person (dispatcher.on_review). While alone it goes on the queue, and a stalled level gets
        the customer one holding reply. Never schedules a send."""
        level = int(draft.required_level)
        if draft.kind == "holding" or level < min([*self.cfg.stall_levels, self.cfg.page_level]) or not self.alone_on(draft.case_id):
            return False
        paged = level >= int(self.cfg.page_level)
        tool = (draft.action or {}).get("tool")
        kind = f"action:{tool}"[:40] if tool else draft.kind  # one row per thing that waits: a question never hides the answer
        if not tool and draft.thread_key != f"{draft.case_id}:{draft.kind}":
            kind = f"{kind[:32]}:{hashlib.sha256(draft.thread_key.encode()).hexdigest()[:6]}"
        queue.add(self.athena, case_id=draft.case_id, kind=kind, level=level,
                  draft_id=draft.id, reason=("an L5 action: a person was called" if paged and self.athena.pager.enabled
                                             else f"{tool or draft.kind} is L{level} and nobody is on shift"))
        if level in self.cfg.stall_levels:
            await self.athena.holding.hold(draft.case_id, level=level, draft_id=draft.id)
        return False

    def settle(self) -> int:
        """Take rows off the queue whose draft was decided, replaced or lost its case. Returns how many."""
        n = 0
        for row in queue.pending(self.athena):
            state, note = self._outcome(row)
            if state and queue.settle(self.athena, row.id, state, by="athena", note=note):
                n += 1
        return n

    def _outcome(self, row: QueuedAction) -> tuple[str | None, str]:
        with self.db.session() as s:
            case = s.get(Case, row.case_id) if row.case_id else None
            if row.case_id and (case is None or case.status == "closed"):
                return "withdrawn", "the case is closed"
            if case is not None and case.product_id and case.product_id != row.product_id:
                s.get(QueuedAction, row.id).product_id = case.product_id  # the case moved: its new team's shift sees it
            d = s.get(Draft, row.draft_id) if row.draft_id else None
            if row.draft_id is None or (d is not None and d.status in ("pending", "failed")):
                return None, ""
            if d is None:
                return "withdrawn", "its draft is gone"
            if d.status in ("sent", "approved", "rejected"):
                return "done", f"the draft was {d.status}"
            newer = s.scalars(select(Draft.id).where(Draft.thread_key == d.thread_key, Draft.status == "pending")
                              .order_by(Draft.revision.desc())).first()
            if newer is None and case is not None and any(str(m.get("at") or "") > (now() - timedelta(minutes=10)).isoformat()
                                                          for m in (case.meta or {}).get(UNJUDGED) or []):
                return None, ""  # the customer wrote just now, and callback.py is deciding whether the draft still fits
            if newer is None:
                return "withdrawn", "its draft was withdrawn"
            s.get(QueuedAction, row.id).draft_id = newer  # edited or written again: the row follows the newest revision
            return None, ""

    # ----- shift start --------------------------------------------------------------------------

    async def tick(self) -> dict[str, int] | None:
        """Settle the queue, then post the cards of every product somebody covers now. None while alone mode is off."""
        if not self.on:
            return None
        settled, shown = self.settle(), 0
        await self._hold_again()
        waiting: dict[str | None, list[QueuedAction]] = {}
        for row in queue.pending(self.athena, states=("pending",)):
            if self._held(row):
                continue  # issue #180: the day's one notice counts it; it gets its card once the customer writes again
            waiting.setdefault(row.product_id, []).append(row)
        for product_id, rows in waiting.items():
            if coverage.alone(self.athena, product_id):
                continue
            by_case: dict[str, list[QueuedAction]] = {}
            for row in rows:  # queue.pending's order: the highest level, then a chasing customer, then the oldest
                by_case.setdefault(row.case_id or row.id, []).append(row)
            for case_rows in list(by_case.values())[:MAX_CARDS]:
                for row in case_rows:
                    queue.mark(self.athena, row.id, "shown", by="athena")
                await self._card(case_rows)
                shown += 1
        return {"settled": settled, "cards": shown}

    def _held(self, row: QueuedAction) -> bool:
        """A queued draft whose card was held for a brought-in ticket and still is (Dispatcher.card_held): no shift card
        and no shift-start message for it, or 30 tickets drafted overnight would be 60 messages in the morning."""
        draft = self.athena.dispatcher.get(row.draft_id) if row.draft_id else None
        return draft is not None and draft.status == "pending" and self.athena.dispatcher.card_held(draft)

    async def _hold_again(self) -> None:
        """A restart cut a holding reply off while it was being written: write it now, while nobody is on shift still."""
        from .holding import META, STALE

        old = (now() - STALE).isoformat()
        for row in queue.pending(self.athena):
            with self.db.session() as s:
                case = s.get(Case, row.case_id) if row.case_id else None
                had = ((case.meta or {}).get(META) or {}) if case is not None else {}
            if had.get("status") == "writing" and str(had.get("at") or "") < old:
                await self.athena.holding.hold(row.case_id, level=row.level, draft_id=row.draft_id)

    async def _card(self, rows: list[QueuedAction]) -> None:
        """One case's card: what the customer wrote and was told, then each waiting draft with its Approve and Reject."""
        dispatcher = self.athena.dispatcher
        first, text = rows[0], self.card_text(rows)
        drafts = [d for r in rows if r.draft_id and (d := dispatcher.get(r.draft_id)) is not None and d.status == "pending"]
        await dispatcher.notify_team(text, case=first.case_id, kind="shift_start")
        for d in drafts:
            await dispatcher.notify_team(dispatcher._headline(d), draft=dispatcher.describe(d), kind="approval")

    def card_text(self, rows: list[QueuedAction]) -> str:
        first = rows[0]
        status = coverage.status(self.athena, first.product_id)
        people = ", ".join(p.get("name") or "" for p in status.get("on_shift") or [] if p.get("name"))
        lines = [f"Waiting for you since nobody was on shift (L{first.level}){f': {people}' if people else ''}"]
        with self.db.session() as s:
            case = s.get(Case, first.case_id) if first.case_id else None
            wrote = list(s.scalars(select(Message).where(Message.case_id == first.case_id, Message.direction == "inbound")
                                   .order_by(Message.created_at.desc()).limit(3))) if case is not None else []
            held = s.scalars(select(Draft.body).where(Draft.case_id == first.case_id, Draft.kind == "holding", Draft.status == "sent")
                             .order_by(Draft.created_at.desc())).first() if case is not None else None
            meta = dict(case.meta or {}) if case is not None else {}
        lines += [f"Customer: {' '.join((m.body or '').split())[:400]}" for m in reversed(wrote)]
        if held:
            lines.append(f"Holding reply sent: {' '.join(held.split())[:400]}")
        if (back := (meta.get("callback") or {}).get("said")):
            lines.append(f"Jev: {back}")
        lines += [f"Waiting: {r.reason}" for r in rows if r.reason]
        return "\n".join(lines)

    # ----- the overnight block ------------------------------------------------------------------

    def overnight(self, since: datetime, scope: Scope | None = None, product_id: str | None = None) -> dict[str, Any] | None:
        """What happened while nobody was on shift, for the morning page and the daily briefing: {handled, holding,
        waiting, pages, since}. Only cases `scope` may see. None while alone mode is off."""
        if not self.on:
            return None
        org = self.config.organization_id
        cases = select(Case.id).where(Case.org_id == org)
        if product_id:
            cases = cases.where(Case.product_id == product_id)
        if scope is not None:
            cases = scope.filter_cases(cases)
        with self.db.session() as s:
            def count(stmt: Any) -> int:
                return int(s.scalar(stmt) or 0)

            done = count(select(func.count(AuditEvent.id)).where(*handled(org, since), AuditEvent.case_id.in_(cases)))
            holding = count(select(func.count(Draft.id)).where(Draft.kind == "holding", Draft.status == "sent",
                                                               Draft.created_at >= since, Draft.case_id.in_(cases)))
            waiting = count(select(func.count(QueuedAction.id)).where(QueuedAction.org_id == org, QueuedAction.state.in_(queue.OPEN),
                                                                      QueuedAction.case_id.in_(cases)))
            pages = count(select(func.count(Page.id)).where(Page.org_id == org, Page.created_at >= since, Page.case_id.in_(cases)))
        return {"handled": done, "holding": holding, "waiting": waiting, "pages": pages,
                "since": since.isoformat(timespec="seconds") + "Z"}

    @staticmethod
    def overnight_line(block: dict[str, Any] | None) -> str:
        if not block or not any(block[k] for k in ("handled", "holding", "waiting", "pages")):
            return ""
        return (f"While nobody was on shift: {block['handled']} handled automatically (L1-L2) · {block['holding']} holding "
                f"replies sent · {block['waiting']} waiting for you · {block['pages']} pages sent")

