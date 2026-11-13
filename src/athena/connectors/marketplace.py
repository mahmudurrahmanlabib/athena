"""Marketplaces (PRD R4): questions, replies, and reviews from listings like AppSumo, with one small adapter per site.

    - type: marketplace
      name: appsumo
      listings:
        - {site: appsumo, url: "https://appsumo.com/products/klasio/", product: Klasio}
      poll_seconds: 900

- A question becomes a customer case, and a customer's reply joins its question's case.
- The team's own replies (AppSumo "partner" answers) are recorded on the case but don't wake Athena.
- A review becomes a case with its rating. Below five stars, it is flagged.
- The first poll only records what's already there.
- Marketplaces have no reply API. Approved answers go to the "to post" queue (`post_queue`), and the team is told what
  to paste where. Someone posts it and clicks Mark posted, or Athena marks it once the team's reply shows up on the page.
- When a listing can't be read (the layout changed, or the site blocked us), the connector raises a monitor alert, which
  opens an incident. When the listing reads again, the incident starts recovering. Polling never fails silently.

Marketplace text is untrusted customer content, like any other inbound message.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

import httpx
from sqlalchemy import select

from ..crawl import html_to_markdown
from ..db import Case, Draft, Message, now
from ..db_posting import PostQueueItem
from ..events import InboundEvent
from .base import Connector, Delivery, register

log = logging.getLogger("athena.marketplace")

USER_AGENT = "Athena-Support/0.2 (marketplace watcher)"
_NEXT_DATA = re.compile(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.S)
MAX_SEEN = 5000


class MarketplaceParseError(RuntimeError):
    """The listing couldn't be read: the page changed, or the site refused us. Raised loudly, never swallowed."""


@dataclass
class Item:
    id: str  # stable per site, e.g. "c1565636"
    kind: str  # question | reply | review
    body: str
    url: str
    author: str = ""
    author_id: str = ""
    is_vendor: bool = False  # the product team's own answer
    parent_id: str | None = None  # a reply's question (the root of its thread)
    title: str = ""
    created: str = ""
    rating: int | None = None  # reviews: 1-5


@dataclass
class Fetched:
    items: list[Item] = field(default_factory=list)
    review_counts: dict[int, int] | None = None  # stars -> how many reviews the listing shows
    problems: list[str] = field(default_factory=list)  # parts that couldn't be read (alerted, the rest still used)


class MarketplaceAdapter:
    """One per site. fetch() reads a listing: an official API, RSS, or notification email where the site has one."""

    site = ""

    def __init__(self, http: httpx.AsyncClient, *, user_agent: str = USER_AGENT,
                 sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep, delay_seconds: float = 2.0):
        self.http = http
        self.user_agent = user_agent
        self.sleep = sleep
        self.delay_seconds = delay_seconds
        self._requests = 0

    async def fetch(self, listing: dict[str, Any]) -> Fetched:
        raise NotImplementedError

    async def get(self, url: str) -> str:
        if self._requests:
            await self.sleep(self.delay_seconds)
        self._requests += 1
        r = await self.http.get(url, headers={"User-Agent": self.user_agent, "Accept": "text/html"}, follow_redirects=True)
        if r.status_code in (401, 403, 429) or r.status_code >= 500:
            raise MarketplaceParseError(f"{self.site} answered HTTP {r.status_code} for {url} (blocked or down)")
        r.raise_for_status()
        return r.text


class AppSumoAdapter(MarketplaceAdapter):
    """AppSumo has no partner API for Q&A. Its pages carry their data as Next.js `__NEXT_DATA__` JSON, which robots.txt
    lets anyone read. Ported from the n8n workflow "Klasio AppSumo - Q&A alerts"."""

    site = "appsumo"
    base = "https://appsumo.com"

    def slug(self, listing: dict[str, Any]) -> str:
        p = urlparse(str(listing.get("url") or ""))
        m = re.match(r"^/products/([a-z0-9-]+)/?", p.path or "")
        if p.hostname not in ("appsumo.com", "www.appsumo.com") or m is None:
            raise ValueError(f"AppSumo listings look like https://appsumo.com/products/<slug>/, not {listing.get('url')}")
        return m.group(1)

    async def fetch(self, listing: dict[str, Any]) -> Fetched:
        slug = self.slug(listing)
        out = Fetched()
        parsed = 0
        for page in range(1, max(1, min(int(listing.get("pages") or 2), 10)) + 1):  # sorted by latest activity
            url = f"{self.base}/products/{slug}/questions/" + (f"?page={page}" if page > 1 else "")
            props = _page_props(await self.get(url))
            comments = ((props or {}).get("comments") or {}).get("comments")
            if not isinstance(comments, list):
                continue
            parsed += 1
            out.review_counts = _review_counts(props) if out.review_counts is None else out.review_counts
            for c in comments:
                self._walk(c, None, out.items)
            meta = (props.get("comments") or {}).get("meta") or {}
            if isinstance(meta.get("total"), int) and isinstance(meta.get("count"), int) and page * max(meta["count"], 1) >= meta["total"]:
                break
        if parsed == 0:
            raise MarketplaceParseError(f"couldn't read questions from AppSumo for '{slug}': the page layout may have changed, "
                                        "or the request was blocked")
        if listing.get("reviews", True):
            try:
                out.items += self._reviews(_page_props(await self.get(f"{self.base}/products/{slug}/reviews/")), slug)
            except MarketplaceParseError as e:
                out.problems.append(str(e))
        return out

    def _walk(self, c: Any, question: dict[str, Any] | None, items: list[Item]) -> None:
        if not isinstance(c, dict) or not c.get("id"):
            return
        root = c if not c.get("parent_id") else question
        user = c.get("user") or {}
        name = str(user.get("username") or "Someone") + (" (PLUS)" if user.get("has_plus") else "")
        items.append(Item(
            id=f"c{c['id']}", kind="question" if root is c else "reply", body=_text(c.get("comment")),
            url=self.base + str(c.get("display_path") or (root or {}).get("display_path") or ""),
            author=name, author_id=str(user.get("id") or c.get("user_id") or ""), is_vendor=c.get("answer_type") == "partner",
            parent_id=None if root is c else (f"c{root['id']}" if root else None), title=str((root or c).get("title") or ""),
            created=str(c.get("created") or ""),
        ))
        for child in c.get("children") or []:
            self._walk(child, root, items)

    def _reviews(self, props: dict[str, Any] | None, slug: str) -> list[Item]:
        comments = ((props or {}).get("comments") or {}).get("comments")
        if not isinstance(comments, list):
            raise MarketplaceParseError(f"couldn't read reviews from AppSumo for '{slug}': the page layout may have changed")
        items = []
        for c in comments:
            if not isinstance(c, dict) or not c.get("id") or c.get("parent_id"):
                continue  # replies to reviews aren't reviews
            user = c.get("user") or {}
            items.append(Item(
                id=f"r{c['id']}", kind="review", body=_text(c.get("comment")), title=str(c.get("title") or ""),
                url=self.base + str(c.get("display_path") or f"/products/{slug}/reviews/"),
                author=str(user.get("username") or "Someone"), author_id=str(user.get("id") or c.get("user_id") or ""),
                is_vendor=c.get("answer_type") == "partner", created=str(c.get("created") or ""), rating=_rating(c),
            ))
        return items


ADAPTERS: dict[str, type[MarketplaceAdapter]] = {"appsumo": AppSumoAdapter}


def _page_props(html: str) -> dict[str, Any] | None:
    m = _NEXT_DATA.search(html)
    if not m:
        return None
    try:
        data = json.loads(m.group(1))
    except ValueError:
        return None
    props = ((data or {}).get("props") or {}).get("pageProps")
    return props if isinstance(props, dict) else None


def _review_counts(props: dict[str, Any]) -> dict[int, int] | None:
    dr = ((props.get("deal") or {}).get("deal_review")) or {}
    counts = {n: dr.get(f"review_count_{n}_tacos") for n in range(1, 6)}
    if not all(isinstance(v, int) for v in counts.values()):
        return None
    return counts  # type: ignore[return-value]


def _rating(c: dict[str, Any]) -> int | None:
    for key in ("rating", "review_rating", "tacos", "num_tacos", "stars", "score"):
        v = c.get(key)
        if isinstance(v, int | float) and 1 <= v <= 5:
            return int(round(v))
    return None


def _text(value: Any) -> str:
    text = str(value or "").strip()
    return html_to_markdown(f"<div>{text}</div>").markdown if "<" in text else text


def _stars(n: int | None) -> str:
    return f"{n}★" if n else "unrated"


@register
class Marketplace(Connector):
    type = "marketplace"
    capabilities = frozenset({"intake", "deliver"})
    feature = "marketplace"
    auto_acknowledge = False  # a public Q&A thread gets a real answer, not an automatic acknowledgment

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.poll_seconds = float(self.settings.get("poll_seconds", 900))
        self.sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep

    def listings(self) -> list[dict[str, Any]]:
        out = []
        for listing in self.setting("listings", []) or []:
            if listing.get("site") not in ADAPTERS:
                raise ValueError(f"connector '{self.name}': unknown marketplace site '{listing.get('site')}'. Known: {', '.join(ADAPTERS)}")
            if not listing.get("url"):
                raise ValueError(f"connector '{self.name}': every listing needs a url")
            out.append(listing)
        return out

    def adapter(self, site: str) -> MarketplaceAdapter:
        return ADAPTERS[site](self.http, user_agent=self.setting("user_agent", USER_AGENT), sleep=self.sleep,
                              delay_seconds=float(self.setting("delay_seconds", 2.0)))

    # ----- intake -------------------------------------------------------------------------

    async def poll(self) -> list[InboundEvent]:
        events: list[InboundEvent] = []
        for listing in self.listings():
            key = f"{listing['site']}:{listing['url']}"
            state = self.cursor(key, {}) or {}
            try:
                fetched = await self.adapter(listing["site"]).fetch(listing)
            except (MarketplaceParseError, httpx.HTTPError, ValueError) as e:
                log.warning("marketplace %s: %s", key, e)
                self.ctx.db.audit(self.ctx.config.organization_id, self.name, "marketplace.unreadable", listing=key, error=str(e)[:300])
                events.append(self._alert(listing, down=True, message=str(e)))
                self.save_cursor(key, {**state, "failing": True})
                continue
            if fetched.problems:
                events.append(self._alert(listing, down=True, message="; ".join(fetched.problems)))
            elif state.get("failing"):
                events.append(self._alert(listing, down=False, message="readable again"))
            events += self._new_activity(listing, fetched, state)  # updates state["seen"] and state["reviews"]
            state["failing"] = bool(fetched.problems)
            self.save_cursor(key, state)
        return events

    def _alert(self, listing: dict[str, Any], *, down: bool, message: str) -> InboundEvent:
        resource = f"marketplace:{listing['site']}:{listing['url']}"
        return InboundEvent(
            event_type="monitor.alert", source=self.name, idempotency_key=f"{resource}:{'down' if down else 'up'}:{now().isoformat()}",
            payload={"resource": resource, "status": "down" if down else "up", "severity": "sev3",
                     "signature": f"marketplace unreadable {listing['site']} {listing['url']}",
                     "title": f"Can't read the {listing['site']} listing for {listing.get('product') or listing['url']}",
                     "message": f"{listing['site']} listing {listing['url']}: {message}"[:1000]},
        )

    def _new_activity(self, listing: dict[str, Any], fetched: Fetched, state: dict[str, Any]) -> list[InboundEvent]:
        """Everything not seen before. The first poll only learns what's already there."""
        first = "seen" not in state
        seen = list(state.get("seen") or [])
        known = set(seen)
        events: list[InboundEvent] = []
        new_ratings: Counter[int] = Counter()
        for item in sorted(fetched.items, key=lambda i: i.created):
            if item.id in known:
                continue
            known.add(item.id)
            seen.append(item.id)
            if first:
                continue
            if item.kind == "question":
                events.append(self._message(listing, item, thread=item.id))
            elif item.kind == "reply" and item.parent_id:
                if item.is_vendor:
                    self._record_team_reply(listing, item)
                else:
                    events.append(self._message(listing, item, thread=item.parent_id))
            elif item.kind == "review" and not item.is_vendor:
                if item.rating:
                    new_ratings[item.rating] += 1
                events.append(self._review(listing, item))
        counts = fetched.review_counts
        before = state.get("reviews")
        if counts is not None and not first and isinstance(before, dict):
            # Reviews the page counts but whose text we couldn't read still become cases, by rating.
            for stars in range(1, 6):
                extra = counts[stars] - int(before.get(str(stars), before.get(stars, 0)) or 0) - new_ratings[stars]
                if extra > 0:
                    events.append(self._review_count(listing, stars, extra, counts[stars]))
        state["seen"] = seen[-MAX_SEEN:]
        state["reviews"] = {str(k): v for k, v in counts.items()} if counts is not None else state.get("reviews")
        return events

    def _message(self, listing: dict[str, Any], item: Item, *, thread: str) -> InboundEvent:
        site = listing["site"]
        where = "Question" if item.kind == "question" else "Reply"
        body = f"{item.body}\n\n[{where} on {site} by {item.author} · {item.url}]"
        return InboundEvent(
            event_type="case.message.received", source=self.name, idempotency_key=f"{site}:{item.id}",
            payload={"thread_ref": f"{site}:{thread}", "subject": item.title or f"{site} question", "body": body,
                     "customer": {"name": item.author, "external_id": f"{site}:{item.author_id}" if item.author_id else None},
                     "product": listing.get("product"), "external_message_id": item.id, "reply_connector": self.name,
                     "reply_to": item.url, "case_meta": {"marketplace": site, "listing": listing["url"]}},
        )

    def _review(self, listing: dict[str, Any], item: Item) -> InboundEvent:
        site, r = listing["site"], item.rating
        flagged = r is None or r < 5
        return InboundEvent(
            event_type="case.message.received", source=self.name, idempotency_key=f"{site}:{item.id}",
            payload={"thread_ref": f"{site}:{item.id}", "subject": f"{_stars(r)} review: {item.title or 'untitled'}",
                     "body": f"{item.body}\n\n[{_stars(r)} review on {site} by {item.author} · {item.url}]",
                     "customer": {"name": item.author, "external_id": f"{site}:{item.author_id}" if item.author_id else None},
                     "product": listing.get("product"), "external_message_id": item.id, "reply_connector": self.name,
                     "reply_to": item.url, "severity": "sev2" if r is not None and r <= 2 else "sev3" if flagged else "sev4",
                     "case_meta": {"marketplace": site, "listing": listing["url"], "review": True, "rating": r, "flagged": flagged}},
        )

    def _review_count(self, listing: dict[str, Any], stars: int, n: int, total: int) -> InboundEvent:
        site = listing["site"]
        url = listing["url"].rstrip("/") + "/reviews/"
        return InboundEvent(
            event_type="case.message.received", source=self.name, idempotency_key=f"{site}:reviews:{stars}:{total}",
            payload={"thread_ref": f"{site}:reviews:{stars}:{total}", "subject": f"{n} new {stars}★ review{'s' * (n != 1)} on {site}",
                     "body": f"{site} now shows {n} more {stars}-star review{'s' * (n != 1)} for {listing.get('product') or 'this listing'}. "
                             f"Their text isn't readable from the page; read them at {url}.",
                     "product": listing.get("product"), "reply_connector": self.name, "reply_to": url,
                     "severity": "sev2" if stars <= 2 else "sev3" if stars < 5 else "sev4",
                     "case_meta": {"marketplace": site, "listing": listing["url"], "review": True, "rating": stars, "flagged": stars < 5}},
        )

    def _record_team_reply(self, listing: dict[str, Any], item: Item) -> None:
        """The team answered on the site: note it on the case (no wake-up), and settle a queued answer for that thread."""
        thread = f"{listing['site']}:{item.parent_id}"
        with self.ctx.db.session() as s:
            case = s.scalars(select(Case).where(Case.source == self.name, Case.thread_ref == thread).order_by(Case.created_at.desc())).first()
            if case is None:
                return
            if s.scalars(select(Message).where(Message.case_id == case.id, Message.external_id == item.id)).first() is None:
                s.add(Message(case_id=case.id, direction="outbound", author=f"{item.author} (team, on {listing['site']})",
                              body=item.body, connector=self.name, external_id=item.id))
            case_id = case.id
        PostQueue(self.ctx.db, self.ctx.config.organization_id).mark_case_posted(case_id, by=f"{listing['site']} (seen on the page)")

    # ----- delivery -------------------------------------------------------------------------

    async def deliver(self, d: Delivery) -> str:
        with self.ctx.db.session() as s:
            draft = s.get(Draft, d.draft_id)
            case = s.get(Case, draft.case_id) if draft and draft.case_id else None
            site = str((case.meta or {}).get("marketplace") or "") if case else ""
        item = PostQueue(self.ctx.db, self.ctx.config.organization_id).add(
            draft_id=d.draft_id, case_id=case.id if case else None, connector=self.name, site=site,
            where=d.destination or d.thread_ref or "", body=d.body)
        dispatcher = self.ctx.dispatcher
        if dispatcher is not None:
            console = f"{self.ctx.config.web.public_url.rstrip('/')}/to-post"
            # TODO(phase1 cards): Slack and Telegram cards get a native "Mark posted" button once Phase 1's card actions land.
            await dispatcher.notify_team(f"Ready to post on {site or self.name}: {item.where}\n\n{d.body}\n\nMark posted: {console}",
                                         case=case.id if case else None, kind="notice")
        return f"queued-for-post:{item.id}"


class PostQueue:
    """Approved answers waiting for a person to post them where Athena can't."""

    def __init__(self, db: Any, org_id: str):
        self.db = db
        self.org_id = org_id

    def add(self, *, draft_id: str, case_id: str | None, connector: str, site: str, where: str, body: str) -> PostQueueItem:
        with self.db.session() as s:
            item = s.scalars(select(PostQueueItem).where(PostQueueItem.draft_id == draft_id)).first()
            if item is None:
                item = PostQueueItem(draft_id=draft_id, case_id=case_id, connector=connector, site=site, where=where[:1000], body=body)
                s.add(item)
            return item

    def queued(self, limit: int = 100) -> list[PostQueueItem]:
        with self.db.session() as s:
            return list(s.scalars(select(PostQueueItem).where(PostQueueItem.status == "queued")
                                  .order_by(PostQueueItem.created_at).limit(limit)))

    def mark_posted(self, item_id: str, *, by: str) -> PostQueueItem | None:
        with self.db.session() as s:
            item = s.get(PostQueueItem, item_id)
            if item is None or item.status == "posted":
                return item
            item.status, item.posted_by, item.posted_at = "posted", by, now()
            if item.case_id:
                s.add(Message(case_id=item.case_id, direction="internal", author=by,
                              body=f"Posted the approved answer on {item.site or 'the marketplace'} ({item.where})."))
        self.db.audit(self.org_id, by, "post_queue.posted", item.case_id, item_id=item_id, draft_id=item.draft_id)
        return item

    def mark_case_posted(self, case_id: str, *, by: str) -> int:
        with self.db.session() as s:
            ids = [i.id for i in s.scalars(select(PostQueueItem).where(PostQueueItem.case_id == case_id, PostQueueItem.status == "queued"))]
        for item_id in ids:
            self.mark_posted(item_id, by=by)
        return len(ids)
