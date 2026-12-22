"""Off hours: what the review of the sprint found (#102, #103, #104, #106). Mostly two things happening at once: the
customer writes, a teammate answers or the clock ticks while Athena is waiting for a model."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from athena import coverage, queue
from athena.config import OffHoursConfig
from athena.db import Case, Customer, DevIssue, Draft, Product, now
from athena.events import InboundEvent
from athena.jev import Answer
from athena.offhours import fingerprint
from athena.policy import Level
from athena.tooling import Tool, ToolContext, schema
from test_crisp_hugo import FakeCrisp, operator, visitor
from test_offhours import CHASING, CLEAN, GOOD, build, desk, drafted, meta, night, opened, says, with_github  # noqa: F401
from test_offhours_channels import DESKS, write

from conftest import message_event, team_replied

CHASE = {"chasing": 0.92, "new_information": 0.05, "risk": 0.03}
NEWS = {"chasing": 0.05, "new_information": 0.9, "risk": 0.05}
RISK = {"chasing": 0.1, "new_information": 0.2, "risk": 0.7}


def judge(athena: Any, words: dict[str, dict[str, float]], gate: asyncio.Event | None = None) -> list[str]:
    """Jev on the callback question: the first of `words` found in the message decides, once `gate` opens."""
    real, read = athena.jev.ask, []

    async def ask(q: Any, state: Any, *, purpose: str = "", **k: Any) -> Any:
        if purpose != "callback":
            return await real(q, state, purpose=purpose, **k)
        read.append(state["message"])
        if gate is not None:
            await gate.wait()
        p = next(p for w, p in words.items() if w in state["message"])
        best = max(p, key=p.get)  # type: ignore[arg-type]
        return {"callback": Answer(value=best, confidence=p[best], reason=best, probabilities=p)}

    athena.jev.ask = ask
    return read


def says_more(body: str, key: str) -> InboundEvent:
    return message_event(body, key=f"more-{key}", product="FlyWP")


def every_row(athena: Any) -> list[tuple[str, str | None, str]]:
    return [(r.kind, r.draft_id, r.state) for r in queue.pending(athena, states=queue.STATES)]


# ----- the callback ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("bodies", [("Actually error 500, plugin X", "any update?"), ("any update?", "Actually error 500, plugin X")])
async def test_new_information_and_any_update_together_never_put_the_old_draft_back(tmp_path, monkeypatch, night, bodies):
    athena, _ = build(tmp_path, monkeypatch)
    case_id = await opened(athena)
    draft, gate = await drafted(athena, case_id), asyncio.Event()
    judge(athena, {"error 500": NEWS, "update?": CHASE}, gate)
    tasks = []
    for i, body in enumerate(bodies):
        tasks.append(asyncio.create_task(athena.ingest(says_more(body, f"m{i}"))))
        await asyncio.sleep(0.02)
    gate.set()
    await asyncio.gather(*tasks)
    assert athena.dispatcher.get(draft.id).status == "superseded"
    assert meta(athena, case_id)["callback"]["kind"] == "new_information" and "unjudged" not in meta(athena, case_id)
    assert queue.pending(athena) == []


async def test_chasing_after_new_information_does_not_bring_the_draft_back(tmp_path, monkeypatch, night):
    athena, _ = build(tmp_path, monkeypatch)
    case_id = await opened(athena)
    draft = await drafted(athena, case_id)
    judge(athena, {"error 500": NEWS, "update?": CHASE})
    await athena.ingest(says_more("Actually error 500", "m1"))
    await athena.ingest(says_more("any update?", "m2"))
    assert athena.dispatcher.get(draft.id).status == "superseded"


async def test_a_draft_a_teammate_answered_stays_out_when_the_customer_chases(tmp_path, monkeypatch, night):
    athena, _ = build(tmp_path, monkeypatch)
    case_id = await opened(athena)
    draft = await drafted(athena, case_id)
    judge(athena, {"update?": CHASE})
    await athena.ingest(InboundEvent(event_type="case.reply.sent", source="desk", idempotency_key="tr1", payload={
        "thread_ref": "t1", "external_message_id": "fs-9", "by": {"name": "Sam"}}))
    assert athena.dispatcher.get(draft.id).status == "superseded"
    await athena.ingest(says_more("any update?", "m1"))
    assert athena.dispatcher.get(draft.id).status == "superseded" and meta(athena, case_id)["callback"]["kind"] == "new_information"


async def test_risk_calls_a_person_even_when_the_row_was_settled_meanwhile(tmp_path, monkeypatch, night):
    athena, _ = build(tmp_path, monkeypatch)
    case_id = await opened(athena)
    draft, gate, called = await drafted(athena, case_id), asyncio.Event(), []
    judge(athena, {"hacked": RISK}, gate)
    await athena.dispatcher.approve(draft.id, "lead", revision=draft.revision, content_hash=draft.content_hash)

    async def call(cid: str) -> None:
        called.append(cid)

    athena.callback._call_person = call
    task = asyncio.create_task(athena.ingest(says_more("our site is hacked", "m1")))
    await asyncio.sleep(0.02)
    await athena.offhours.tick()
    gate.set()
    await task
    assert called == [case_id]


async def test_a_tick_while_jev_reads_keeps_the_row_and_its_draft(tmp_path, monkeypatch, night):
    athena, _ = build(tmp_path, monkeypatch)
    case_id = await opened(athena)
    draft, gate = await drafted(athena, case_id), asyncio.Event()
    judge(athena, {"update?": CHASE}, gate)
    task = asyncio.create_task(athena.ingest(says_more("any update?", "m1")))
    await asyncio.sleep(0.02)
    await athena.offhours.tick()
    gate.set()
    await task
    assert every_row(athena) == [("reply", draft.id, "pending")] and athena.dispatcher.get(draft.id).status == "pending"


async def test_a_teammates_edit_is_the_draft_that_comes_back(tmp_path, monkeypatch, night):
    athena, _ = build(tmp_path, monkeypatch)
    case_id = await opened(athena)
    draft = await drafted(athena, case_id)
    edited = athena.dispatcher.edit(draft.id, body="Written by a person", editor="lead")
    judge(athena, {"update?": CHASE})
    await athena.ingest(says_more("any update?", "m1"))
    assert athena.dispatcher.get(edited.id).status == "pending" and every_row(athena) == [("reply", edited.id, "pending")]


# ----- the holding reply and the acknowledgment in its place ------------------------------------------------------------


@pytest.mark.parametrize("what", ["answered", "covered", "resolved", "nothing"])
async def test_the_fallback_acknowledgment_asks_again_before_it_goes(tmp_path, monkeypatch, night, what):
    athena, _ = build(tmp_path, monkeypatch)
    case_id = await opened(athena)

    async def slow(cid: str, task: str) -> str:
        if what == "answered":
            team_replied(athena, case_id)
        elif what == "covered":
            night.alone = False
        elif what == "resolved":
            with athena.db.session() as s:
                s.get(Case, case_id).status = "resolved"
        raise TimeoutError("slow model")

    athena.holding._write = slow
    await drafted(athena, case_id)
    assert [d.kind for d in desk(athena).sent] == (["ack"] if what == "nothing" else [])
    with athena.db.session() as s:
        assert s.scalars(select(Draft.id).where(Draft.kind == "ack", Draft.status == "pending")).first() is None


@pytest.mark.parametrize("who", ["teammate", "hugo", "nobody", "unreadable"])
async def test_a_teammate_in_the_crisp_chat_stops_the_holding_reply(tmp_path, monkeypatch, night, who):
    athena, jev = build(tmp_path, monkeypatch, script=says(GOOD), connectors=[DESKS["crisp"]])
    fake, conn, out = FakeCrisp(), athena.connectors.get("chan"), []
    conn.api.http = httpx.AsyncClient(transport=httpx.MockTransport(fake), base_url="https://api.crisp.chat/v1")
    jev.holding = [CLEAN]

    async def send(session: str, text: str, **k: Any) -> dict[str, Any]:
        out.append(text)
        return {"fingerprint": 900}

    async def messages(session: str) -> list[dict[str, Any]]:
        if who == "unreadable":
            raise RuntimeError("Crisp is down")
        said = [visitor(1, "Checkout fails", ago_s=60)]
        return said + ([operator(500, "I fixed it, try again", ago_s=5, hugo=who == "hugo", automated=who == "hugo")] if who in ("teammate", "hugo") else [])

    conn.api.send, conn.api.messages = send, messages
    await drafted(athena, await write(athena, "crisp", 1, "Checkout fails on every order"))
    assert out == ([GOOD] if who in ("hugo", "nobody") else [])


async def test_a_holding_reply_a_restart_cut_off_is_written_later(tmp_path, monkeypatch, night):
    athena, jev = build(tmp_path, monkeypatch, script=says(GOOD))
    case_id, real = await opened(athena), athena.holding._write

    async def hangs(cid: str, task: str) -> str:
        await asyncio.sleep(30)
        return ""

    athena.holding._write = hangs
    task = asyncio.create_task(drafted(athena, case_id))
    await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    athena.holding._write = real
    jev.holding = [CLEAN]
    await athena.offhours.tick()
    assert desk(athena).sent == []  # it may still be being written
    with athena.db.session() as s:
        case = s.get(Case, case_id)
        case.meta = {**case.meta, "holding": {**case.meta["holding"], "at": "2020-01-01T00:00:00Z"}}
    await athena.offhours.tick()
    await athena.offhours.tick()
    assert [d.body for d in desk(athena).sent] == [GOOD]


# ----- the queue ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["info_request", "dev_issue"])
async def test_a_second_draft_on_the_case_does_not_hide_the_reply(tmp_path, monkeypatch, night, kind):
    athena, _ = build(tmp_path, monkeypatch, off_hours=OffHoursConfig(holding_reply=False, auto_upto_level=1))
    case_id = await opened(athena)
    reply, other = await drafted(athena, case_id), await drafted(athena, case_id, "Something else", kind=kind)
    assert {r.draft_id for r in queue.pending(athena)} == {reply.id, other.id}
    await athena.dispatcher.reject(other.id, "lead", note="no")
    night.alone = False
    await athena.offhours.tick()
    assert [r.draft_id for r in queue.pending(athena)] == [reply.id]
    assert reply.id in [d["id"] for _, d in desk(athena).notices if d]


async def test_something_new_on_a_shown_row_gets_its_own_card(tmp_path, monkeypatch, night):
    athena, _ = build(tmp_path, monkeypatch, off_hours=OffHoursConfig(holding_reply=False))

    async def refund(i: dict[str, Any], ctx: ToolContext) -> str:
        return "done"

    athena.toolbox.register(Tool("refund_order", "R", schema({"order": {"type": "string"}}, ["order"]), refund, Level.PRIVILEGED, "other"))
    case_id = await opened(athena)
    for order in ("1", "2"):
        night.alone = True
        await athena.toolbox.call("refund_order", {"order": order}, ToolContext(origin="proactive", case_id=case_id))
        night.alone = False
        assert (await athena.offhours.tick())["cards"] == 1
    assert (await athena.offhours.tick())["cards"] == 0


async def test_a_case_that_moved_product_waits_for_its_new_team(tmp_path, monkeypatch):
    athena, _ = build(tmp_path, monkeypatch, off_hours=OffHoursConfig(holding_reply=False))
    old, new = (athena.products.resolve(p).id for p in ("FlyWP", "Klasio"))
    alone = {old: True, new: True}
    monkeypatch.setattr(coverage, "alone", lambda a, product=None, at=None: alone.get(product, True))
    case_id = await opened(athena)
    await drafted(athena, case_id)
    with athena.db.session() as s:
        s.get(Case, case_id).product_id = new
    alone[old] = False
    assert (await athena.offhours.tick())["cards"] == 0
    alone[new] = False
    assert (await athena.offhours.tick())["cards"] == 1


# ----- issues filed with nobody reading ----------------------------------------------------------------------------------

ISSUE = {"title": "Checkout returns 500", "impact": "x", "repro": "x", "expected": "x", "actual": "x"}


@pytest.mark.parametrize("why", ["a lead's level", "found on GitHub", "linked to a case", "new"])
async def test_the_issue_tool_files_alone_only_what_is_new(with_github, night, why):  # noqa: F811
    athena = with_github
    case_id, github = await opened(athena), athena.connectors.get("github")

    async def search(title: str, repo: str | None = None) -> list[dict[str, Any]]:
        return [{"url": "https://github.com/w/f/issues/77", "title": title, "state": "open"}] if why == "found on GitHub" else []

    github.search = search
    with athena.db.session() as s:
        if why == "a lead's level":
            product = s.get(Product, s.get(Case, case_id).product_id)
            product.settings = {**(product.settings or {}), "issue_level": 3}
        if why == "linked to a case":
            s.add(DevIssue(case_id=case_id, url="https://github.com/w/f/issues/77", title=ISSUE["title"], state="open", updated_at=now()))
    draft = await athena.issues.draft_issue({"case_id": case_id, **ISSUE}, ToolContext(origin="proactive", case_id=case_id, actor="athena"))
    assert (draft.status, len(athena.filed)) == (("sent", 1) if why == "new" else ("pending", 0))


async def test_an_issue_nobody_read_names_no_customer(with_github):  # noqa: F811
    athena = with_github
    case_id = await opened(athena)
    with athena.db.session() as s:
        s.get(Customer, s.get(Case, case_id).customer_id).name = "Priya Raman"
    await athena.toolbox.call("escalate_to_engineering", {
        "case_id": case_id, "title": "Checkout broken for Priya Raman", "body": "Priya (priya@example.com), server 203.0.113.9, error 500"},
        ToolContext(origin="proactive", case_id=case_id))
    [filed] = athena.filed
    text = f"{filed.subject} {filed.body}"
    assert not any(x in text for x in ("Priya", "Raman", "priya@", "203.0.113.9")) and "error 500" in text


async def test_two_cases_escalated_at_once_file_one_issue(with_github):  # noqa: F811
    athena = with_github
    github = athena.connectors.get("github")
    deliver = github.deliver

    async def slow(d: Any) -> Any:
        await asyncio.sleep(0.05)
        return await deliver(d)

    github.deliver = slow
    cases = [await opened(athena), await opened(athena, thread="t2", key="k2")]
    await asyncio.gather(*(athena.toolbox.call("escalate_to_engineering", {"case_id": c, "title": "Checkout returns 500", "body": "b"},
                                               ToolContext(origin="proactive", case_id=c)) for c in cases))
    assert len(athena.filed) == 1


@pytest.mark.parametrize("one, other", [("HTTP 404 error on checkout", "HTTP 500 error on checkout"), ("PHP 8.1 upgrade fails", "PHP 8.4 upgrade fails"),
                                        ("Can log in after reset", "Cannot log in after reset"), ("Emails arrive", "Emails don't arrive")])
def test_different_problems_have_different_fingerprints(one, other):
    assert fingerprint(one) != fingerprint(other)
