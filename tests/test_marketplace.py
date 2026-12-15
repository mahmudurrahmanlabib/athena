"""Phase 2 §3: the marketplace connector and its AppSumo adapter, on fixture pages shaped like AppSumo's (PRD R4)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena.config import ConnectorConfig
from athena.connectors.marketplace import AppSumoAdapter, MarketplaceParseError
from athena.db import Case, Incident, Message
from athena.db_posting import PostQueueItem
from athena.runtime import Athena
from athena.tooling import ToolContext
from athena.web.app import create_app

from conftest import FakeClient, make_config

LISTING = "https://appsumo.com/products/klasio/"
Q = "https://appsumo.com/products/klasio/questions/"
R = "https://appsumo.com/products/klasio/reviews/"


def comment(cid: int, text: str, *, parent: int | None = None, title: str = "", partner: bool = False, user: str = "maria",
            children: list[dict[str, Any]] | None = None, created: str = "2026-11-12T10:00:00+00:00", **extra: Any) -> dict[str, Any]:
    root = parent or cid
    return {"id": cid, "parent_id": parent, "title": title, "comment": text, "answer_type": "partner" if partner else None,
            "created": created, "display_path": f"/products/klasio/questions/q-{root}/" + (f"#{cid}" if parent else ""),
            "user": {"id": cid * 10, "username": user, "has_plus": user == "maria"}, "user_id": cid * 10,
            "children": children or [], "level": 1 if parent else 0, "status": "Approved", **extra}


def page(comments: list[dict[str, Any]] | None, *, reviews: dict[int, int] | None = None, total: int | None = None) -> str:
    counts = reviews or {}
    props: dict[str, Any] = {"deal": {"deal_review": {"review_count": sum(counts.values()), "average_rating": None,
                                                     **{f"review_count_{n}_tacos": counts.get(n, 0) for n in range(1, 6)}}}}
    if comments is not None:
        props["comments"] = {"comments": comments, "meta": {"total": total if total is not None else len(comments), "count": 5}}
    data = {"props": {"pageProps": props}, "page": "/products/[slug]/questions"}
    return f'<html><body><div id="__next"></div><script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script></body></html>'


class AppSumo:
    def __init__(self) -> None:
        self.questions = [comment(1, "Does it support Zoom?", title="Zoom support?",
                                  children=[comment(2, "Yes, since v2.", parent=1, partner=True, user="klasio-team")])]
        self.reviews: list[dict[str, Any]] = []
        self.counts: dict[int, int] = {5: 1}
        self.broken = False
        self.requested: list[str] = []
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    def attach(self, conn: Any) -> None:
        """A fresh fake client on the connector (stopping Athena closes the old one; never touch the real site)."""
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))
        conn._http = self.client

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requested.append(url)
        assert "Athena-Support" in request.headers["user-agent"]  # we say who we are
        if self.broken:
            return httpx.Response(200, text="<html><body>Our new site!</body></html>")
        if url == Q:
            return httpx.Response(200, text=page(self.questions, reviews=self.counts))
        if url.startswith(Q + "?page="):
            return httpx.Response(200, text=page([], reviews=self.counts))
        if url == R:
            return httpx.Response(200, text=page(self.reviews, reviews=self.counts))
        return httpx.Response(404, text="nope")


def setup(tmp_path: Any, *, flag: bool = True) -> tuple[Athena, AppSumo, Any]:
    cfg = make_config(tmp_path, products=["Klasio"], features={"marketplace": flag})
    cfg.connectors.append(ConnectorConfig(type="marketplace", name="appsumo", delay_seconds=0,
                                          listings=[{"site": "appsumo", "url": LISTING, "product": "Klasio"}]))
    athena = Athena(cfg, client=FakeClient([]))
    site = AppSumo()
    conn = athena.connectors.get("appsumo")
    if conn is not None:
        site.attach(conn)
    return athena, site, conn


async def poll(athena: Athena, conn: Any) -> list[Any]:
    events = await conn.poll()
    for ev in events:
        await athena.ingest(ev)
    return events


def cases(athena: Athena) -> list[Case]:
    with athena.db.session() as s:
        return list(s.scalars(select(Case).where(Case.source == "appsumo").order_by(Case.created_at)))


# ----- the adapter ------------------------------------------------------------------------


async def test_appsumo_adapter_threads_questions_and_replies():
    site = AppSumo()
    site.questions[0]["children"].append(comment(3, "Thanks! And <b>Meet</b>?", parent=1))
    site.reviews = [comment(9, "Great tool", title="Love it", rating=4)]
    adapter = AppSumoAdapter(site.client, sleep=_nosleep)
    fetched = await adapter.fetch({"site": "appsumo", "url": LISTING})
    by_id = {i.id: i for i in fetched.items}
    q, team, customer, review = by_id["c1"], by_id["c2"], by_id["c3"], by_id["r9"]
    assert (q.kind, q.parent_id, q.title, q.author) == ("question", None, "Zoom support?", "maria (PLUS)")
    assert (team.kind, team.parent_id, team.is_vendor) == ("reply", "c1", True)
    assert (customer.is_vendor, customer.body, customer.title) == (False, "Thanks! And **Meet**?", "Zoom support?")
    assert q.url == "https://appsumo.com/products/klasio/questions/q-1/"
    assert (review.kind, review.rating, review.title) == ("review", 4, "Love it")
    assert fetched.review_counts == {1: 0, 2: 0, 3: 0, 4: 0, 5: 1}
    assert Q + "?page=2" not in site.requested  # meta says one page holds everything


async def test_unreadable_pages_raise():
    site = AppSumo()
    site.broken = True
    with pytest.raises(MarketplaceParseError, match="layout may have changed"):
        await AppSumoAdapter(site.client, sleep=_nosleep).fetch({"site": "appsumo", "url": LISTING})
    with pytest.raises(ValueError, match="appsumo.com/products"):
        await AppSumoAdapter(site.client, sleep=_nosleep).fetch({"site": "appsumo", "url": "https://evil.example/products/x/"})


async def _nosleep(_: float) -> None:
    return None


# ----- the connector ------------------------------------------------------------------------


async def test_first_poll_is_a_baseline_then_new_activity_becomes_cases(tmp_path):
    athena, site, conn = setup(tmp_path)
    assert await poll(athena, conn) == []  # existing threads don't flood anyone

    site.questions.insert(0, comment(10, "Can I export grades?", title="Export grades", user="dev", created="2026-11-13T09:00:00+00:00"))
    site.questions[1]["children"].append(comment(11, "And Google Meet?", parent=1, created="2026-11-13T09:05:00+00:00"))
    await poll(athena, conn)
    rows = cases(athena)
    assert [c.title for c in rows] == ["Export grades", "Zoom support?"]
    export, zoom = rows
    assert (export.kind, export.product, export.connector, export.thread_ref) == ("customer", "Klasio", "appsumo", "appsumo:c10")
    assert export.product_id == athena.products.resolve("klasio").id and export.needs_attention
    assert export.meta["destination"] == "https://appsumo.com/products/klasio/questions/q-10/"
    assert zoom.thread_ref == "appsumo:c1"  # the customer's reply opened (or joined) its question's case

    # the team answers on AppSumo: recorded, but Athena isn't woken for it
    with athena.db.session() as s:
        s.get(Case, export.id).needs_attention = False
    site.questions[0]["children"].append(comment(12, "Yes: Reports, then Export.", parent=10, partner=True, user="klasio-team"))
    site.questions[0]["children"].append(comment(13, "Thanks!", parent=10, user="dev", created="2026-11-13T09:30:00+00:00"))
    events = await poll(athena, conn)
    assert [e.payload["external_message_id"] for e in events] == ["c13"]
    with athena.db.session() as s:
        msgs = list(s.scalars(select(Message).where(Message.case_id == export.id).order_by(Message.created_at)))
    assert [(m.direction, m.external_id) for m in msgs if m.external_id] == [("inbound", "c10"), ("outbound", "c12"), ("inbound", "c13")]
    assert await poll(athena, conn) == []  # nothing new, nothing repeated


async def test_reviews_become_cases_and_below_five_stars_are_flagged(tmp_path):
    athena, site, conn = setup(tmp_path)
    await poll(athena, conn)
    site.reviews = [comment(20, "Buggy imports", title="Not yet", rating=2, user="sam")]
    site.counts = {5: 2, 2: 1}  # one readable 2★ review, and a 5★ one whose text isn't on the page
    await poll(athena, conn)
    by_title = {c.title: c for c in cases(athena)}
    two = by_title["2★ review: Not yet"]
    assert (two.severity, two.meta["rating"], two.meta["flagged"]) == ("sev2", 2, True)
    five = by_title["1 new 5★ review on appsumo"]
    assert (five.severity, five.meta["flagged"]) == ("sev4", False)
    assert len(by_title) == 2  # the readable 2★ review isn't counted twice


async def test_an_unreadable_listing_raises_an_incident_that_recovers(tmp_path):
    athena, site, conn = setup(tmp_path)
    channel = athena.connectors.get("desk")
    await poll(athena, conn)
    site.broken = True
    await poll(athena, conn)
    await poll(athena, conn)  # still broken: same incident
    with athena.db.session() as s:
        incidents = list(s.scalars(select(Incident)))
    assert len(incidents) == 1 and incidents[0].status == "open" and "appsumo listing" in incidents[0].title.lower()
    assert sum("Incident" in text for text, _ in channel.notices) == 1
    site.broken = False
    await poll(athena, conn)
    with athena.db.session() as s:
        assert s.get(Incident, incidents[0].id).status == "recovering"


async def test_approved_answers_wait_in_the_to_post_queue(tmp_path):
    athena, site, conn = setup(tmp_path)
    channel = athena.connectors.get("desk")
    await poll(athena, conn)
    site.questions.insert(0, comment(30, "Is there an API?", title="API?", user="lee"))
    await poll(athena, conn)
    case = next(c for c in cases(athena) if c.title == "API?")
    with athena.db.session() as s:
        assert not list(s.scalars(select(PostQueueItem)))  # a public thread gets no automatic acknowledgment...
        assert s.get(Case, case.id).first_response_at is None  # ...so the first-response SLA still waits for a real answer

    out = await athena.toolbox.call("draft_reply", {"case_id": case.id, "body": "Yes, a REST API is on the Pro plan."},
                                    ToolContext(case_id=case.id))
    assert not out.is_error
    draft = next(d for d in athena.dispatcher.pending() if d.case_id == case.id)
    await athena.dispatcher.approve(draft.id, "agent", revision=draft.revision, content_hash=draft.content_hash)
    with athena.db.session() as s:
        item = s.scalars(select(PostQueueItem)).one()
    assert (item.status, item.site, item.where, item.body) == ("queued", "appsumo", "https://appsumo.com/products/klasio/questions/q-30/",
                                                               "Yes, a REST API is on the Pro plan.")
    card = next(text for text, _ in channel.notices if text.startswith("Ready to post on appsumo"))
    assert "q-30" in card and "REST API" in card and "/to-post" in card

    with TestClient(create_app(athena, run_loop=False)) as client:
        listing = client.get("/api/to-post", auth=("agent", "agent-token")).json()
        assert [x["id"] for x in listing] == [item.id]
        page_ = client.get("/to-post", auth=("agent", "agent-token"))
        assert page_.status_code == 200 and "Mark posted" in page_.text

    # the team pastes it on AppSumo; Athena sees their reply and settles the queue item by itself
    site.attach(conn)
    site.questions[0]["children"].append(comment(31, "Yes, a REST API is on the Pro plan.", parent=30, partner=True, user="klasio-team"))
    await poll(athena, conn)
    with athena.db.session() as s:
        settled = s.get(PostQueueItem, item.id)
    assert settled.status == "posted" and settled.posted_by == "appsumo (seen on the page)"


def test_mark_posted_by_hand(tmp_path):
    athena, site, conn = setup(tmp_path)
    from athena.connectors.marketplace import PostQueue

    item = PostQueue(athena.db, "test").add(draft_id="drf_x", case_id=None, connector="appsumo", site="appsumo",
                                            where="https://appsumo.com/products/klasio/questions/q-1/", body="Hi")
    with TestClient(create_app(athena, run_loop=False)) as client:
        r = client.post(f"/api/to-post/{item.id}/posted", auth=("agent", "agent-token"))
        assert r.status_code == 200 and r.json()["posted_by"] == "agent"
        assert client.get("/api/to-post", auth=("agent", "agent-token")).json() == []
        assert client.post(f"/api/to-post/{item.id}/posted", auth=("agent", "agent-token")).status_code == 404


def test_the_connector_is_off_without_its_flag(tmp_path):
    athena, _, conn = setup(tmp_path, flag=False)
    assert conn is None and athena.connectors.gated == {"appsumo": "marketplace"}
    with TestClient(create_app(athena, run_loop=False)) as client:
        assert client.get("/api/to-post", auth=("agent", "agent-token")).status_code == 404


def test_unknown_sites_are_rejected(tmp_path):
    athena, _, conn = setup(tmp_path)
    conn.settings["listings"] = [{"site": "etsy", "url": "https://etsy.com/x"}]
    with pytest.raises(ValueError, match="unknown marketplace site"):
        conn.listings()
