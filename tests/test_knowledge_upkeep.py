"""Phase 2 §2: scheduled re-syncs, needs_review on changed or vanished pages, review tasks and quests (PRD R7)."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from athena.crawl import Crawler, CrawlLimits
from athena.db import AuditEvent, Knowledge, QuestLog, now
from athena.db_sources import KnowledgeReview, ProductSource
from athena.events import InboundEvent
from athena.runtime import Athena

from conftest import FakeClient, make_config

DOCS = "https://docs.klasio.com"


def html(title: str, body: str, links: tuple[str, ...] = ()) -> tuple[int, str, dict[str, str]]:
    anchors = "".join(f"<a href='{u}'>{u}</a>" for u in links)
    return 200, f"<html><body><main><h1>{title}</h1><p>{body}</p>{anchors}</main></body></html>", {"content-type": "text/html"}


class Web:
    def __init__(self) -> None:
        self.routes = {
            f"{DOCS}/docs/": html("Klasio docs", "Online classes.", ("/docs/limits", "/docs/billing")),
            f"{DOCS}/docs/limits": html("Limits", "Starter allows 3 classrooms."),
            f"{DOCS}/docs/billing": html("Billing", "Billed monthly."),
        }
        self.requested: list[str] = []
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requested.append(str(request.url))
        status, body, headers = self.routes.get(str(request.url), (404, "nope", {"content-type": "text/plain"}))
        return httpx.Response(status, headers=headers, content=body.encode())


async def public(host: str) -> None:
    return None


async def setup(tmp_path: Any, **overrides: Any) -> tuple[Athena, Web, dict[str, str], str]:
    athena = Athena(make_config(tmp_path, products=["Klasio"], features={"product_onboarding": True}, **overrides), client=FakeClient([]))
    web = Web()
    athena.sources.crawler_factory = lambda src: Crawler(client=web.client, guard=public, limits=CrawlLimits(delay_seconds=0))
    p = athena.products.resolve("klasio")
    src = athena.sources.add(p.id, kind="docs", url=f"{DOCS}/docs/", actor="lead")
    await athena.sources.sync(src.id)
    with athena.db.session() as s:
        ids = {k.title: k.id for k in s.scalars(select(Knowledge).where(Knowledge.product_id == p.id))}
    # what onboarding would have extracted: one verified, one still proposed, both from the limits page
    faq = athena.knowledge.add("How many classrooms?", "Three on Starter.", kind="faq", product="Klasio", product_id=p.id,
                               status="verified", derived_from=[ids["Limits"]])
    draft = athena.knowledge.add("Starter limits", "3 classrooms.", kind="limit", product="Klasio", product_id=p.id,
                                 status="proposed", derived_from=[ids["Limits"]])
    ids.update({"faq": faq.id, "proposed": draft.id})
    return athena, web, ids, src.id


def status(athena: Athena, kid: str) -> str:
    with athena.db.session() as s:
        return s.get(Knowledge, kid).status


async def test_a_changed_page_sends_what_depends_on_it_to_review(tmp_path):
    athena, web, ids, src = await setup(tmp_path)
    channel = athena.connectors.get("desk")
    web.routes[f"{DOCS}/docs/limits"] = html("Limits", "Starter allows 5 classrooms.")
    reviews = await athena.upkeep.after_sync(await athena.sources.sync(src))

    assert [r.knowledge_id for r in reviews] == [ids["faq"]]
    assert status(athena, ids["faq"]) == "needs_review"
    assert status(athena, ids["Limits"]) == "verified"  # the page's own entry now holds the new official text
    assert status(athena, ids["proposed"]) == "proposed"  # proposals are already waiting for review
    review = reviews[0]
    assert (review.reason, review.assignee, review.page_url) == ("page_changed", "lead", f"{DOCS}/docs/limits")
    with athena.db.session() as s:
        quest = s.scalars(select(QuestLog)).one()
    assert (quest.principal_id, quest.kind, quest.ref, quest.status) == ("lead", "knowledge", ids["faq"], "open")
    assert any("need review" in text for text, _ in channel.notices)

    # stale knowledge is no longer authoritative
    assert all(h["id"] != ids["faq"] for h in athena.knowledge.search("classrooms Starter"))
    assert any(h["id"] == ids["faq"] for h in athena.knowledge.search("classrooms Starter", include_proposed=True))

    # the same change again doesn't pile up tasks
    assert await athena.upkeep.after_sync(await athena.sources.sync(src)) == []

    athena.knowledge.set_status(ids["faq"], "verified", "lead")
    assert athena.upkeep.close_finished_reviews() == 1
    with athena.db.session() as s:
        assert s.get(KnowledgeReview, review.id).outcome == "verified"
        assert s.scalars(select(QuestLog)).one().status == "done"


async def test_a_vanished_page_and_its_dependents_go_to_review(tmp_path):
    athena, web, ids, src = await setup(tmp_path)
    del web.routes[f"{DOCS}/docs/limits"]
    web.routes[f"{DOCS}/docs/"] = html("Klasio docs", "Online classes.", ("/docs/billing",))
    first = await athena.sources.sync(src)
    assert first.gone == 0 and await athena.upkeep.after_sync(first) == []  # one complete sync without it isn't enough
    assert athena.sources.get(src).settings["missing"] == {f"{DOCS}/docs/limits": 1}
    reviews = await athena.upkeep.after_sync(await athena.sources.sync(src))
    assert {(r.knowledge_id, r.reason) for r in reviews} == {(ids["Limits"], "page_gone"), (ids["faq"], "page_gone")}
    assert "missing" not in athena.sources.get(src).settings
    assert status(athena, ids["Limits"]) == "needs_review" and status(athena, ids["Billing"]) == "verified"


async def test_sources_resync_on_their_schedule(tmp_path):
    athena, web, ids, src = await setup(tmp_path)
    pid = athena.products.resolve("klasio").id
    manual = athena.sources.add(pid, kind="pricing", url="https://klasio.com/pricing", schedule="manual")
    hourly = athena.sources.add(pid, kind="status", url="https://status.klasio.com/", schedule="hourly")
    assert {s.id for s in athena.upkeep.due_sources()} == {hourly.id}  # docs synced just now; manual never
    assert {s.id for s in athena.upkeep.due_sources(now() + timedelta(hours=25))} == {src, hourly.id}
    assert manual.id not in {s.id for s in athena.upkeep.due_sources(now() + timedelta(days=60))}

    with athena.db.session() as s:
        s.get(ProductSource, src).last_synced_at = now() - timedelta(hours=25)
    web.routes[f"{DOCS}/docs/limits"] = html("Limits", "Starter allows 7 classrooms.")
    stats = await athena.tick()
    assert stats["source_syncs"] == 2
    await athena.upkeep._pass
    assert status(athena, ids["faq"]) == "needs_review"
    assert athena.upkeep.tick() == 0  # nothing due any more


async def test_a_web_changed_event_recrawls_a_known_docs_page(tmp_path):
    athena, web, ids, src = await setup(tmp_path)
    web.routes[f"{DOCS}/docs/limits"] = html("Limits", "Starter allows 9 classrooms.")
    web.requested.clear()
    ev = InboundEvent(event_type="web.changed", source="webwatch", idempotency_key="limits:1",
                      payload={"url": f"{DOCS}/docs/limits", "diff": "+9 classrooms"})
    await athena.ingest(ev)
    await next(iter(athena.upkeep.tasks))
    assert f"{DOCS}/docs/limits" in web.requested and f"{DOCS}/docs/billing" not in web.requested  # just that page
    with athena.db.session() as s:
        assert "9 classrooms" in s.get(Knowledge, ids["Limits"]).body
    assert status(athena, ids["faq"]) == "needs_review"

    other = InboundEvent(event_type="web.changed", source="webwatch", idempotency_key="blog:1",
                         payload={"url": "https://klasio.com/blog/news", "diff": "+news"})
    await athena.ingest(other)
    for task in list(athena.upkeep.tasks):
        assert await task is None  # no source holds that page


async def test_upkeep_is_off_without_the_flag(tmp_path):
    athena = Athena(make_config(tmp_path, products=["Klasio"]), client=FakeClient([]))
    assert athena.upkeep.tick() == 0 and athena.upkeep.on_web_changed("https://x.example/") is None


async def test_reviews_go_to_the_products_named_lead(tmp_path):
    athena, web, ids, src = await setup(tmp_path)
    pid = athena.products.resolve("klasio").id
    from athena.db import Product

    with athena.db.session() as s:
        s.get(Product, pid).settings = {"lead": "cto"}
    assert athena.upkeep.product_lead(pid) == "cto"
    with athena.db.session() as s:
        s.get(Product, pid).settings = {"lead": "nobody"}
    assert athena.upkeep.product_lead(pid) == "lead"


async def test_a_rate_limited_crawl_marks_nothing_gone(tmp_path):
    athena, web, ids, src = await setup(tmp_path)
    for page in ("limits", "billing"):
        web.routes[f"{DOCS}/docs/{page}"] = (429, "Too many requests", {"content-type": "text/plain"})
    for _ in range(3):
        report = await athena.sources.sync(src)
        assert (report.error, report.gone, report.unchanged, report.skipped) == ("", 0, 1, 2)
        assert await athena.upkeep.after_sync(report) == []
    assert {k: status(athena, kid) for k, kid in ids.items() if k != "proposed"} == {k: "verified" for k in ids if k != "proposed"}
    assert "missing" not in athena.sources.get(src).settings

    # a missed page that turns up again starts its count over
    del web.routes[f"{DOCS}/docs/limits"]
    web.routes[f"{DOCS}/docs/billing"] = html("Billing", "Billed monthly.")
    web.routes[f"{DOCS}/docs/"] = html("Klasio docs", "Online classes.", ("/docs/billing",))
    assert (await athena.sources.sync(src)).gone == 0
    web.routes[f"{DOCS}/docs/limits"] = html("Limits", "Starter allows 3 classrooms.")
    web.routes[f"{DOCS}/docs/"] = html("Klasio docs", "Online classes.", ("/docs/limits", "/docs/billing"))
    assert (await athena.sources.sync(src)).gone == 0
    assert "missing" not in athena.sources.get(src).settings
    web.routes[f"{DOCS}/docs/"] = html("Klasio docs", "Online classes.", ("/docs/billing",))
    assert (await athena.sources.sync(src)).gone == 0
    assert status(athena, ids["Limits"]) == "verified"


async def test_a_page_that_returns_unchanged_is_verified_again(tmp_path):
    athena, web, ids, src = await setup(tmp_path)
    web.routes[f"{DOCS}/docs/"] = html("Klasio docs", "Online classes.", ("/docs/billing",))
    await athena.sources.sync(src)
    reviews = await athena.upkeep.after_sync(await athena.sources.sync(src))
    gone = next(r for r in reviews if r.knowledge_id == ids["Limits"])
    assert status(athena, ids["Limits"]) == "needs_review"
    assert all(h["id"] != ids["Limits"] for h in athena.knowledge.search("classrooms Starter"))

    web.routes[f"{DOCS}/docs/"] = html("Klasio docs", "Online classes.", ("/docs/limits", "/docs/billing"))
    report = await athena.sources.sync(src)
    assert report.gone == 0 and report.unchanged == 2 and ids["Limits"] not in report.changed_entries  # the home page's links changed
    assert status(athena, ids["Limits"]) == "verified"
    assert any(h["id"] == ids["Limits"] for h in athena.knowledge.search("classrooms Starter"))
    with athena.db.session() as s:
        review = s.get(KnowledgeReview, gone.id)
        quest = s.scalars(select(QuestLog).where(QuestLog.ref == ids["Limits"])).one()
        audit = s.scalars(select(AuditEvent).where(AuditEvent.action == "knowledge.verified")).one()
    assert (review.status, review.outcome, quest.status) == ("done", "verified", "done")
    assert audit.detail["knowledge_id"] == ids["Limits"] and audit.detail["note"] == "the page is back, unchanged"

    # an entry a person sent to review for another reason stays there
    athena.upkeep.flag(ids["Billing"], "page_changed", f"{DOCS}/docs/billing")
    await athena.sources.sync(src)
    assert status(athena, ids["Billing"]) == "needs_review"


class _Stuck:
    """A crawler that never finishes (a slow site), or fails in a way nobody planned for."""

    def __init__(self, error: BaseException | None = None) -> None:
        self.started = asyncio.Event()
        self.error = error

    async def crawl(self, *_: Any, **__: Any) -> Any:
        self.started.set()
        if self.error is not None:
            raise self.error
        await asyncio.Event().wait()

    async def aclose(self) -> None:
        return None


async def test_a_cancelled_sync_is_not_left_syncing(tmp_path):
    athena, web, ids, src = await setup(tmp_path)
    earlier = now() - timedelta(days=3)
    with athena.db.session() as s:
        s.get(ProductSource, src).last_synced_at = earlier
    stuck = _Stuck()
    athena.sources.crawler_factory = lambda _src: stuck
    task = asyncio.create_task(athena.sources.sync(src))
    await stuck.started.wait()
    assert athena.sources.get(src).status == "syncing"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    after = athena.sources.get(src)
    assert after.status == "ok" and after.last_synced_at > earlier
    assert src not in {s.id for s in athena.upkeep.due_sources()}  # not retried at once
    athena.sources.crawler_factory = lambda _src: Crawler(client=web.client, guard=public, limits=CrawlLimits(delay_seconds=0))
    assert (await athena.sources.sync(src)).error == ""  # and it can sync again


async def test_an_unexpected_error_fails_the_source(tmp_path):
    athena, web, ids, src = await setup(tmp_path)
    athena.sources.crawler_factory = lambda _src: _Stuck(KeyError("page_cap"))
    report = await athena.sources.sync(src)
    assert report.error == "KeyError: 'page_cap'"
    after = athena.sources.get(src)
    assert (after.status, after.last_error) == ("failed", "KeyError: 'page_cap'")
    assert src not in athena.sources._running
