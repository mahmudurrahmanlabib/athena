"""features.first_reply: a new case goes to one person and gets a first reply as them; the rest waits for approval."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import select

from athena.autosend import DELAY, pause, resume
from athena.closing import mark
from athena.db import Approval, Case, Draft, now
from athena.first_reply import tick
from athena.identity import CLI
from athena.profile import update_profile
from test_autosend import ANSWER, QUESTION, audits, build, kb, klasio, reply, rows

from conftest import message_event

ME = "agent"


async def desk(tmp_path: Any, **kw: Any) -> Any:
    athena = build(tmp_path, project="routine", person="routine", first_reply=True, team_scope=True, **kw)
    first = athena.config.first_reply
    athena.access.set_user_projects(ME, [klasio(athena)], by=CLI)  # their products decide which cases are theirs to take
    first.person, first.products = ME, ["klasio"]
    athena.config.auto_send.first_reply_only = True
    assert await tick(athena, now() - timedelta(minutes=1)) == {"taken": 0, "sent": 0}  # it came on a minute ago
    return athena


async def write(athena: Any, n: int = 1, body: str = QUESTION, **kw: Any) -> str:
    kw.setdefault("product", "Klasio")
    return (await athena.ingest(message_event(body=body, key=f"m{n}", thread=f"t{n}", **kw))).case_id


def case(athena: Any, case_id: str) -> Case:
    with athena.db.session() as s:
        return s.get(Case, case_id)


def sent(athena: Any) -> list[Any]:
    return athena.connectors.get("desk").sent


LATER = timedelta(minutes=11)


async def test_taken_at_once_and_greeted_once_when_no_answer_comes(tmp_path):
    athena = await desk(tmp_path)
    cid = await write(athena)
    assert await tick(athena) == {"taken": 1, "sent": 0}  # theirs now; Athena still has time to answer
    assert case(athena, cid).assignee == ME and sent(athena) == []
    assert (await tick(athena, now() + LATER))["sent"] == 1
    assert (await tick(athena, now() + LATER))["sent"] == 0
    (d,) = sent(athena)
    assert d.kind == "ack" and "looking into it" in d.body and "{" not in d.body and d.meta["act_as"] == ME
    assert case(athena, cid).waiting_since is not None  # it answered nothing: the wait goes on
    with athena.db.session() as s:
        (a,) = s.scalars(select(Approval))
        assert (a.approver, a.via) == (ME, "auto_send")


async def test_an_easy_question_is_answered_in_the_first_reply_and_the_next_one_waits(tmp_path):
    athena = await desk(tmp_path)
    cid = await write(athena)
    await tick(athena)
    await reply(athena, cid, evidence=[kb(athena)])
    assert len(rows(athena)) == 1
    assert (await tick(athena, now() + LATER))["sent"] == 0  # the answer is on its way: no greeting beside it
    await athena.supervisor.autosend.tick(now() + DELAY)
    assert [d.body for d in sent(athena)] == [ANSWER]
    await tick(athena, now() + LATER)

    await write(athena, body="And where is the menu?", **{"product": "Klasio"})  # same event key: ignored
    await athena.ingest(message_event(body="And where is the menu?", product="Klasio", key="m1b", thread="t1"))
    second = await reply(athena, cid, evidence=[kb(athena)])
    assert len(rows(athena)) == 1 and second.status == "pending"
    assert audits(athena, "autosend.held")[-1].detail["reason"] == "not_first"
    assert len(sent(athena)) == 1


async def test_a_harder_one_is_greeted_and_its_answer_waits(tmp_path):
    athena = await desk(tmp_path)
    cid = await write(athena)
    await tick(athena)
    answer = await reply(athena, cid, confidence=0.4)
    assert (await tick(athena))["sent"] == 1  # known to need approval: no reason to let the customer wait
    assert [d.kind for d in sent(athena)] == ["ack"]
    with athena.db.session() as s:
        assert s.get(Draft, answer.id).status == "pending"  # still there to approve


async def test_what_it_leaves_alone(tmp_path):
    athena = await desk(tmp_path)
    other = await write(athena, 1, product="Dokan")
    owned = await write(athena, 2)
    with athena.db.session() as s:
        s.get(Case, owned).assignee = "lead"
    await write(athena, 3, customer={"name": "Robot", "email": "no-reply@example.com"})
    old = await write(athena, 4)
    with athena.db.session() as s:
        s.get(Case, old).created_at = now() - timedelta(days=2)
    await tick(athena, now() + LATER)
    assert sent(athena) == [] and case(athena, other).assignee is None and case(athena, owned).assignee == "lead"
    assert case(athena, old).assignee is None


async def test_their_own_switch_the_pause_and_the_flag(tmp_path):
    athena = await desk(tmp_path)
    await write(athena)
    update_profile(athena.db, ME, by=ME, auto_send="off")
    assert (await tick(athena, now() + LATER))["sent"] == 0
    update_profile(athena.db, ME, by=ME, auto_send="routine")
    pause(athena, "lead")
    assert (await tick(athena, now() + LATER))["sent"] == 0
    resume(athena, "lead")
    athena.config.features = {**athena.config.features, "first_reply": False}
    assert await tick(athena, now() + LATER) is None
    athena.config.features = {**athena.config.features, "first_reply": True}
    assert (await tick(athena, now() + LATER))["sent"] == 1


async def test_a_failed_send_is_not_tried_again_and_leaves_no_card(tmp_path):
    athena = await desk(tmp_path)
    await write(athena)

    async def broken(d: Any) -> str:
        raise RuntimeError("helpdesk is down")

    athena.connectors.get("desk").deliver = broken
    assert (await tick(athena, now() + LATER))["sent"] == 0
    assert (await tick(athena, now() + LATER))["sent"] == 0
    with athena.db.session() as s:
        assert [d.status for d in s.scalars(select(Draft))] == ["failed"]


async def test_a_ticket_that_needs_no_reply_gets_none(tmp_path):
    athena = await desk(tmp_path)
    for n, kind in enumerate(("spam", "no_reply")):
        cid = await write(athena, n)
        with athena.db.session() as s:
            mark(s.get(Case, cid), kind, reason="x", by="jev")
    proposed = await write(athena, 5)
    athena.dispatcher.create_draft(kind="no_reply", body="No reply needed", case_id=proposed)
    plain = await write(athena, 6)
    assert await tick(athena, now() + LATER) == {"taken": 1, "sent": 1}
    assert case(athena, plain).assignee == ME and case(athena, proposed).assignee is None
    assert len(audits(athena, "first_reply.no_reply_needed")) == 3


async def test_age_and_wait_count_from_when_the_customer_wrote(tmp_path):
    athena = await desk(tmp_path)
    athena.db.kv_set("first_reply", "since", (now() - timedelta(days=3)).isoformat())
    late = await write(athena, 1, at=(now() - timedelta(hours=7)).isoformat() + "Z")
    recent = await write(athena, 2, at=(now() - timedelta(minutes=11)).isoformat() + "Z")
    assert await tick(athena) == {"taken": 1, "sent": 1}  # waited 11 minutes already, though Athena stored it just now
    assert case(athena, late).assignee is None and case(athena, recent).assignee == ME


async def test_a_connection_that_only_saves_drafts_gets_no_first_reply(tmp_path):
    athena = await desk(tmp_path)
    athena.connectors.get("desk").reaches_customer = False
    cid = await write(athena)
    assert await tick(athena, now() + LATER) == {"taken": 0, "sent": 0}
    assert sent(athena) == [] and athena.db.kv_get("first_reply", cid)["what"] == "no_channel"


async def test_a_refused_first_reply_or_an_error_tells_the_team_once(tmp_path, monkeypatch):
    athena = await desk(tmp_path)
    channel = athena.connectors.get("desk")

    async def silent(*a: Any) -> None:
        raise RuntimeError("helpdesk is down")

    channel.answered_since = silent  # nobody can say whether a teammate answered: refused
    await write(athena)
    for _ in range(2):
        assert (await tick(athena, now() + LATER))["sent"] == 0
    assert sum(t.startswith("First reply not sent on") for t, _ in channel.notices) == 1

    def boom(*a: Any, **kw: Any) -> None:
        raise KeyError("x")

    monkeypatch.setattr("athena.first_reply.automated_reason", boom)
    await write(athena, 2)
    for _ in range(2):
        await tick(athena, now() + LATER)
    assert sum("something went wrong (KeyError)" in t for t, _ in channel.notices) == 1
