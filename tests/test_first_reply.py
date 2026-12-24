"""features.first_reply: a new case goes to one person and gets a first reply as them; the rest waits for approval."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import select

from athena.autosend import DELAY, pause, resume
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


async def test_a_ticket_brought_in_from_before_is_neither_taken_nor_greeted(tmp_path):
    from athena.helpdesk import BROUGHT_IN

    athena = await desk(tmp_path)
    cid = await write(athena)
    with athena.db.session() as s:  # issue #180: open in the helpdesk before Athena saw it, the customer already waiting
        row = s.get(Case, cid)
        row.meta = {**(row.meta or {}), BROUGHT_IN: {"at": now().isoformat()}}
    assert await tick(athena, now() + LATER) == {"taken": 0, "sent": 0}
    assert case(athena, cid).assignee is None and sent(athena) == []
    [held] = audits(athena, "first_reply.brought_in")
    assert held.case_id == cid


async def test_a_brought_in_ticket_is_never_taken_or_greeted_even_after_the_customer_answers_the_team(tmp_path):
    from athena.db import Message
    from athena.helpdesk import BROUGHT_IN

    athena = await desk(tmp_path)
    old, plain = await write(athena, 1), await write(athena, 2)
    before = now() - timedelta(minutes=5)
    for cid in (old, plain):  # the team spoke last: nobody waits
        with athena.db.session() as s:
            row = s.get(Case, cid)
            row.waiting_since, row.last_outbound_at, row.needs_attention = None, before, False
            if cid == old:  # issue #180: open in the helpdesk before Athena saw it, and brought in
                row.meta = {**(row.meta or {}), BROUGHT_IN: {"at": before.isoformat()}}
            s.add(Message(case_id=cid, direction="outbound", author="Lee", body="Try this.", created_at=before))
    await athena.ingest(message_event(body="That didn't work", key="m1b", thread="t1", product="Klasio"))  # the customer answers
    await athena.ingest(message_event(body="That didn't work", key="m2b", thread="t2", product="Klasio"))
    assert case(athena, old).waiting_since is not None
    got = await tick(athena, now() + LATER)
    assert case(athena, old).assignee is None and not [d for d in sent(athena) if d.case_id == old]
    assert [a.case_id for a in audits(athena, "first_reply.brought_in")] == [old]
    assert case(athena, plain).assignee == ME and got["taken"] == 1  # one never brought in is taken, as before
