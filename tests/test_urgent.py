"""features.urgent_wake: at night an urgent ticket starts a page (urgent.py)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select

from athena.config import PagerConfig
from athena.db import Case, now
from athena.db_pager import Page
from athena.urgent import phrase, tick
from test_autosend import audits
from test_autosend import build as build_desk
from test_night import fake_jev, hours

from conftest import message_event

DOWN = "Hi, our site is down since the update."


async def build(tmp_path: Any, monkeypatch: Any, *, jev: dict[str, Any] | None = None, pager: bool = True, ladder: tuple[str, ...] = ("lead",),
                flag: bool = True) -> Any:
    athena = build_desk(tmp_path, urgent_wake=flag, pager=pager, jev=jev is not None)
    athena.config.pager = PagerConfig(ladder=list(ladder))
    athena.config.off_hours.cover = {"klasio": ["agent"]}
    if jev is not None:
        fake_jev(athena, monkeypatch, **jev)
    hours(athena, on_shift=False)
    return athena


async def write(athena: Any, body: str = DOWN, n: int = 1, thread: str = "t1", **kw: Any) -> str:
    return (await athena.ingest(message_event(body=body, key=f"m{n}", thread=thread, **{"product": "Klasio", **kw}))).case_id


def pages(athena: Any) -> list[Page]:
    with athena.db.session() as s:
        return list(s.scalars(select(Page).order_by(Page.created_at)))


def notices(athena: Any) -> list[str]:
    return [t for t, _ in athena.connectors.get("desk").notices if t.startswith("Urgent at night")]


async def test_a_site_down_at_night_pages_once_per_wait(tmp_path, monkeypatch):
    athena = await build(tmp_path, monkeypatch)
    cid = await write(athena, number="4821", subject="Site shows 502, mail priya@example.com " + "x" * 90)
    assert await tick(athena) == {"judged": 1, "paged": 1}
    assert await tick(athena) == {"judged": 0, "paged": 0}
    [page] = pages(athena)
    assert page.reason.startswith("Site down · Klasio · #4821 “Site shows 502, mail [email] x") and "priya" not in page.reason
    assert len(page.reason.split("“")[1]) <= 81 and page.created_by == "athena:urgent"
    [row] = audits(athena, "urgent.paged")
    assert (row.detail["label"], row.detail["by"]) == ("Site down", "words")

    await athena.pager.ack(page.id, "lead", via="test")
    await write(athena, "Hello? The site is down!", n=2)
    assert (await tick(athena))["paged"] == 0 and len(pages(athena)) == 1  # the same wait: someone was woken already
    with athena.db.session() as s:  # answered, and it breaks again
        c = s.get(Case, cid)
        c.waiting_since, c.last_outbound_at = None, now()
    await write(athena, "The site is down again", n=3)
    assert (await tick(athena))["paged"] == 1 and len(pages(athena)) == 2


async def test_a_calm_first_message_does_not_silence_an_urgent_second(tmp_path, monkeypatch):
    athena = await build(tmp_path, monkeypatch)
    await write(athena, "How do I change my plan?")
    assert await tick(athena) == {"judged": 1, "paged": 0}
    await write(athena, "Now the site is down", n=2)
    assert (await tick(athena))["paged"] == 1


@pytest.mark.parametrize("why", ["on shift", "flag off", "old", "ordinary", "other product", "marked spam"])
async def test_what_never_pages(tmp_path, monkeypatch, why):
    athena = await build(tmp_path, monkeypatch, flag=why != "flag off")
    athena.config.first_reply.products = ["klasio"]
    if why == "on shift":
        hours(athena, on_shift=True)
    cid = await write(athena, "How do I add a user?" if why == "ordinary" else DOWN,
                      **({"at": (now() - timedelta(minutes=61)).isoformat() + "Z"} if why == "old" else {}),
                      **({"product": "Dokan"} if why == "other product" else {}))
    if why == "marked spam":
        with athena.db.session() as s:
            s.get(Case, cid).meta = {"marks": {"spam": {"by": "jev"}}}
    got = await tick(athena)
    assert pages(athena) == [] and notices(athena) == [] and (got is None) == (why == "flag off")


@pytest.mark.parametrize(("answers", "label"), [
    ({"outage": 0.9}, "Site down"), ({"payment": 0.9}, "Payments failing"), ({"security_risk": 0.9}, "Security problem"),
    ({"data_risk": 0.9}, "Data at risk"), ({"urgency": "sev1"}, "Urgent")])
async def test_jev_decides_when_it_answers(tmp_path, monkeypatch, answers, label):
    athena = await build(tmp_path, monkeypatch, jev=answers)
    await write(athena, "Please have a look")
    assert (await tick(athena))["paged"] == 1
    assert pages(athena)[0].reason.startswith(label + " · ") and audits(athena, "urgent.paged")[0].detail["by"] == "jev"


async def test_a_clear_no_from_jev_wins_over_a_phrase(tmp_path, monkeypatch):
    athena = await build(tmp_path, monkeypatch, jev={})
    await write(athena)
    assert await tick(athena) == {"judged": 1, "paged": 0} and pages(athena) == []


@pytest.mark.parametrize("setup", [{"pager": False}, {"ladder": ()}])
async def test_without_a_pager_the_team_hears_it_once(tmp_path, monkeypatch, setup):
    athena = await build(tmp_path, monkeypatch, **setup)
    await write(athena)
    for _ in range(2):
        await tick(athena)
    [text] = notices(athena)
    assert "nobody could be paged (" in text and "Site down · Klasio" in text
    assert len(audits(athena, "urgent.not_paged")) == 1


@pytest.mark.parametrize(("text", "kind"), [
    ("My website is down", "outage"), ("the server went offline", "outage"), ("Our store is completely down!", "outage"),
    ("Payments are failing since noon", "payment"), ("checkout isn't working", "payment"), ("Checkout is not working", "payment"),
    ("Our site was hacked", "security_risk"), ("I think my account has been compromised", "security_risk"), ("We've been hacked", "security_risk"),
    ("All orders are deleted", "data_risk"), ("we lost all our data", "data_risk"), ("The database was wiped", "data_risk")])
def test_unmistakable_phrases(text, kind):
    assert phrase(text) == kind


@pytest.mark.parametrize("text", [
    "I shut down my laptop", "how do I take a site down for maintenance?", "The site is down for maintenance, as planned",
    "What happens if my site is down?", "How can I get an alert when the server is down?", "Do you lower prices on payments?",
    "The site is not down", "How do I avoid getting hacked?", "Can I restore deleted files?", "I scrolled down on the site",
    "Which payment methods do you support?", "Will my data be deleted when I cancel?", "The menu drops down on the store page"])
def test_ordinary_sentences_do_not_match(text):
    assert phrase(text) is None


async def test_a_thank_you_on_an_answered_ticket_does_not_page_for_its_old_subject(tmp_path, monkeypatch):
    athena = await build(tmp_path, monkeypatch)
    cid = await write(athena, "Please see the subject.", subject="Our site is down")
    assert (await tick(athena))["paged"] == 1  # the first message: its subject counts
    await athena.pager.ack(pages(athena)[0].id, "lead", via="test")
    with athena.db.session() as s:
        c = s.get(Case, cid)
        c.waiting_since, c.last_outbound_at = None, now()
    await write(athena, "Thank you, that solved it. Everything works.", n=2, subject="Our site is down")
    assert await tick(athena) == {"judged": 1, "paged": 0} and len(pages(athena)) == 1
