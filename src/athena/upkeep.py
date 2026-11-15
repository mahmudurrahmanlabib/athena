"""Keeping product knowledge current (PRD R7). Deterministic: no model involved.

- Each source re-syncs on its schedule (hourly, nightly, weekly; manual never). The sync diffs pages by content hash.
- When a page changes, knowledge extracted from it (`derived_from`) goes to `needs_review`. When a page disappears, its
  own entry does too. Either way the product lead gets a review task (`knowledge_reviews`) and a quest for the day.
- A `web.changed` event for a URL a source holds re-crawls that page at once.
- Once a reviewer verifies, deprecates, or rejects the entry, the task and the quest close.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from . import routines
from .db import Knowledge, QuestLog, TeamMember, now
from .db_sources import KnowledgeReview, ProductSource, SourcePage
from .onboarding import FEATURE
from .sources import SyncReport

if TYPE_CHECKING:
    from .runtime import Athena

log = logging.getLogger("athena.upkeep")

SCHEDULE_HOURS = {"hourly": 1, "nightly": 24, "weekly": 168}
REVIEW_POINTS = 3  # quest points for a knowledge review (Phase 1's static table; R16 tunes it)
STUCK_SYNC = timedelta(hours=2)  # a source left "syncing" this long (a crash mid-sync) is due again


class Upkeep:
    def __init__(self, athena: Athena):
        self.athena = athena
        self.db = athena.db
        self.org_id = athena.config.organization_id
        self.tasks: set[asyncio.Task[Any]] = set()
        self._pass: asyncio.Task[Any] | None = None

    @property
    def enabled(self) -> bool:
        return self.athena.config.feature(FEATURE)

    def _spawn(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    # ----- the schedule ------------------------------------------------------------------

    def due_sources(self, at: datetime | None = None) -> list[ProductSource]:
        at = at or now()
        with self.db.session() as s:
            sources = list(s.scalars(select(ProductSource).order_by(ProductSource.created_at)))
        due = []
        off = routines.all_switched_off(self.db)
        for src in sources:
            if "source_sync" in off.get(src.product_id or "", ()):
                continue  # switched off for this project (Routines page)
            hours = SCHEDULE_HOURS.get(src.schedule)
            if hours is None or (src.settings or {}).get("uploads") or src.kind in ("github_repo", "marketplace"):
                continue
            if src.status == "syncing" and src.last_synced_at and src.last_synced_at > at - STUCK_SYNC:
                continue
            if src.last_synced_at is None or src.last_synced_at <= at - timedelta(hours=hours):
                due.append(src)
        return due

    def tick(self, at: datetime | None = None) -> int:
        """Start one background pass over the due sources (crawls take minutes; the loop mustn't wait). Returns how many."""
        if not self.enabled:
            return 0
        self.close_finished_reviews()
        if self._pass is not None and not self._pass.done():
            return 0
        due = [s.id for s in self.due_sources(at)]
        if due:
            self._pass = self._spawn(self._sync_all(due))
        return len(due)

    async def _sync_all(self, source_ids: list[str]) -> None:
        for sid in source_ids:
            try:
                await self.after_sync(await self.athena.sources.sync(sid, actor="upkeep"))
            except Exception:
                log.exception("scheduled sync of %s failed", sid)

    # ----- web.changed ------------------------------------------------------------------------

    def on_web_changed(self, url: str | None) -> asyncio.Task[Any] | None:
        if not self.enabled or not url:
            return None
        return self._spawn(self.recrawl(url))

    async def recrawl(self, url: str) -> SyncReport | None:
        report = await self.athena.sources.recrawl_page(url, actor="upkeep")
        if report is not None and not report.error:
            await self.after_sync(report)
        return report

    # ----- reviews -------------------------------------------------------------------------------

    async def after_sync(self, report: SyncReport) -> list[KnowledgeReview]:
        """Flag what depends on changed pages, and the entries of pages that are gone. Tell the team once per sync."""
        reviews: list[KnowledgeReview] = []
        for kid in report.changed_entries:
            for dep in self._dependents(kid):
                reviews += self.flag(dep, "page_changed", self._page_url(kid))
        for kid in report.gone_entries:
            url = self._page_url(kid)
            reviews += self.flag(kid, "page_gone", url)
            for dep in self._dependents(kid):
                reviews += self.flag(dep, "page_gone", url)
        if reviews:
            product = self.athena.products.get(reviews[0].product_id)
            name = product.name if product else "a product"
            await self.athena.dispatcher.notify_team(
                f"{name}'s sources changed: {report.changed} page(s) updated, {report.gone} gone. "
                f"{len(reviews)} knowledge entr{'y' if len(reviews) == 1 else 'ies'} need review before Athena relies on them again "
                f"({self.athena.config.web.public_url.rstrip('/')}/knowledge).", kind="notice")
        return reviews

    def _page_url(self, knowledge_id: str) -> str:
        with self.db.session() as s:
            page = s.scalars(select(SourcePage).where(SourcePage.knowledge_id == knowledge_id)).first()
            return page.url if page else ""

    def _dependents(self, knowledge_id: str) -> list[str]:
        with self.db.session() as s:
            entry = s.get(Knowledge, knowledge_id)
            if entry is None or not entry.product_id:
                return []
            rows = s.scalars(select(Knowledge).where(Knowledge.product_id == entry.product_id, Knowledge.id != knowledge_id,
                                                     Knowledge.status.in_(("verified", "proposed", "needs_review"))))
            return [k.id for k in rows if knowledge_id in (k.derived_from or [])]

    def flag(self, knowledge_id: str, reason: str, page_url: str) -> list[KnowledgeReview]:
        """Verified knowledge goes to needs_review with a task for the lead. Proposals are already waiting for review."""
        with self.db.session() as s:
            entry = s.get(Knowledge, knowledge_id)
            if entry is None or entry.status not in ("verified", "needs_review"):
                return []
            if s.scalars(select(KnowledgeReview).where(KnowledgeReview.knowledge_id == knowledge_id,
                                                       KnowledgeReview.status == "open")).first() is not None:
                return []
            entry.status, entry.updated_at = "needs_review", now()
            assignee = self.product_lead(entry.product_id)
            review = KnowledgeReview(product_id=entry.product_id, knowledge_id=knowledge_id, reason=reason, page_url=page_url[:1000],
                                     assignee=assignee)
            s.add(review)
            title = entry.title
        self.db.audit(self.org_id, "upkeep", "knowledge.needs_review", knowledge_id=knowledge_id, reason=reason, page=page_url,
                      assignee=assignee)
        if assignee:
            what = {"page_changed": "its source page changed", "page_gone": "its source page is gone",
                    "release_fixed": "a release says it's fixed"}.get(reason, reason)
            self.add_quest(assignee, f"review:{knowledge_id}", f"Review \"{title[:120]}\": {what}", ref=knowledge_id)
        return [review]

    def product_lead(self, product_id: str | None) -> str | None:
        """Who reviews a product's knowledge: `settings.lead` on the product, else the first lead listed in athena.yaml.

        TODO(phase3 teams): per-product leads come from accounts and teams (PRD R15, R18); use them once they land.
        """
        product = self.athena.products.get(product_id) if product_id else None
        named = (product.settings or {}).get("lead") if product else None
        if named and self.athena.identity.get(named):
            return named
        people = self.athena.identity.all()  # config order: list the main lead first
        for role in ("lead", "admin"):
            match = next((p for p in people if p.role == role), None)
            if match:
                return match.id
        return None

    def add_quest(self, principal_id: str, quest_key: str, title: str, *, kind: str = "knowledge", ref: str | None = None,
                  points: int = REVIEW_POINTS) -> None:
        """One quest on the person's local day (quest_log; Phase 1 shows and scores them). Once per key per day."""
        with self.db.session() as s:
            member = s.scalars(select(TeamMember).where(TeamMember.principal_id == principal_id)).first()
            tz = member.timezone if member else self.athena.config.timezone
        try:
            day = datetime.now(ZoneInfo(tz)).date().isoformat()
        except Exception:  # noqa: BLE001  (an unknown zone name)
            day = now().date().isoformat()
        try:
            with self.db.session() as s:
                s.add(QuestLog(principal_id=principal_id, day=day, quest_key=quest_key, kind=kind, title=title[:500], ref=ref,
                               points=points))
        except IntegrityError:
            pass  # already on today's list

    def close_finished_reviews(self) -> int:
        """Open tasks whose entry a reviewer has decided on are done, and so are their quests."""
        closed = 0
        with self.db.session() as s:
            for review in s.scalars(select(KnowledgeReview).where(KnowledgeReview.status == "open")):
                entry = s.get(Knowledge, review.knowledge_id)
                if entry is not None and entry.status == "needs_review":
                    continue
                review.status, review.closed_at, review.outcome = "done", now(), entry.status if entry else "deleted"
                for q in s.scalars(select(QuestLog).where(QuestLog.quest_key == f"review:{review.knowledge_id}",
                                                          QuestLog.status == "open")):
                    q.status, q.done_at = "done", now()
                closed += 1
        return closed

    def open_reviews(self, product_id: str | None = None) -> list[KnowledgeReview]:
        with self.db.session() as s:
            stmt = select(KnowledgeReview).where(KnowledgeReview.status == "open")
            if product_id:
                stmt = stmt.where(KnowledgeReview.product_id == product_id)
            return list(s.scalars(stmt.order_by(KnowledgeReview.created_at)))
