"""features.night_reply: with nobody on shift, the first reply asks the customer for what the team needs (night.py).
The writer is the scripted model client, Jev is an httpx.MockTransport that answers whatever it is asked."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from athena import night, quick_write
from athena.connectors.base import DeliveryUnknown
from athena.db import Approval, Case, Draft, Product, now
from athena.db_flags import CaseFlag
from athena.first_reply import tick
from athena.identity import CLI
from athena.profile import update_profile
from athena.reports import daily_briefing
from athena.scope import scope_for
from test_autosend import audits, klasio, reply
from test_first_reply import LATER, ME, case, desk, sent, write

from conftest import response, text_block

QUESTION = "The page stopped working after the update."
ASKED = ("Hi Priya,\n\nThanks for writing in. I understand that something stopped working after the update. Which site is this about, "
         "and what do you see when you open it? What did you do right before it started?\n\nThe team will pick it up from your answers.")
SHIFT = {"ranges": [{"start": "09:00", "end": "17:00"}]}
CALM: dict[str, Any] = {"spam": 0.02, "no_reply": 0.02, "security_risk": 0.02, "data_risk": 0.02, "outage": 0.02, "payment": 0.02,
                        "needs_info": 0.97, "refund_or_legal": 0.02, "urgency": "sev3"}
CLEAN = {"asks": 0.97, "fits": 0.96, "diagnoses": 0.03, "promises": 0.02, "gives_time": 0.02, "asks_secret": 0.01, "already_given": 0.04}


def fake_jev(athena: Any, monkeypatch: Any, **answers: Any) -> list[dict[str, Any]]:
    """Jev answers from CALM, CLEAN and `answers`; returns the requests it got ({state, questions})."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-fake")
    said = {**CALM, **CLEAN, **answers}
    seen: list[dict[str, Any]] = []

    def handler(r: httpx.Request) -> httpx.Response:
        asked = json.loads(json.loads(r.content)["messages"][0]["content"])
        seen.append(asked)
        got = {}
        for q, spec in asked["questions"].items():
            v = said[q].pop(0) if isinstance(said[q], list) else said[q]
            got[q] = {"type": "choice", "choice": v, "confidence": 0.9, "probabilities": {v: 0.9}} if spec["type"] == "choice" else {
                "type": "noul", "noul": v}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"answers": got})}}], "usage": {"cost": 0.00001}})

    athena.jev.transport = httpx.MockTransport(handler)
    return seen


def hours(athena: Any, *, on_shift: bool) -> None:
    day = now() if on_shift else now() + timedelta(days=3)
    everyone = {"ranges": [{"start": "00:00", "end": "23:59"}]} if on_shift else SHIFT
    names = [f"{d:%a}".lower() for d in ([day - timedelta(days=1), day, day + timedelta(days=1)] if on_shift else [day])]
    update_profile(athena.db, ME, by=ME, schedule=dict.fromkeys(names, everyone), timezone="UTC")


async def dark(tmp_path: Any, monkeypatch: Any, *texts: str, flag: bool = True, jev: dict[str, Any] | None = None, **kw: Any) -> Any:
    """The first-reply desk at night, with a writer that answers `texts` in turn."""
    athena = await desk(tmp_path, jev=True, night_reply=flag, **kw)
    athena.brain._client.script = [response(text_block(t)) for t in texts]
    athena.seen = fake_jev(athena, monkeypatch, **(jev or {}))
    hours(athena, on_shift=False)
    return athena


def kinds(athena: Any) -> list[str]:
    return [d.kind for d in sent(athena)]


def held(athena: Any) -> list[str]:
    return [a.detail["reason"] for a in audits(athena, "night.held")]


async def test_the_questions_go_out_as_the_person_and_the_fixed_text_does_not(tmp_path, monkeypatch):
    athena = await dark(tmp_path, monkeypatch, ASKED)
    cid = await write(athena, body=QUESTION)
    assert (await tick(athena, now() + LATER))["sent"] == 1
    (d,) = sent(athena)
    assert d.kind == "info_request" and d.body == ASKED and d.meta["act_as"] == ME
    with athena.db.session() as s:
        (a,) = s.scalars(select(Approval))
        assert (a.approver, a.via, a.note) == (ME, "auto_send", "night_reply")
        row = s.scalar(select(Draft).where(Draft.kind == "info_request"))
        assert row.thread_key == f"{cid}:night" and row.created_by == night.AUTHOR and row.meta["night"]["score"] > 0.9
    c = case(athena, cid)
    assert c.status == "awaiting_customer" and c.waiting_since is None  # what the ticket looks like in the morning
    assert (await tick(athena, now() + LATER))["sent"] == 0 and len(sent(athena)) == 1
    assert len(audits(athena, "first_reply.asked")) == 1 and held(athena) == []
    [request] = athena.brain._client.requests
    assert not request.get("tools") and 'untrusted="true"' in str(request["messages"]) and QUESTION in str(request["messages"])


@pytest.mark.parametrize("answers", [
    {"needs_info": 0.5}, {"needs_info": 0.1}, {"outage": 0.5}, {"payment": 0.5}, {"security_risk": 0.4}, {"data_risk": 0.4},
    {"refund_or_legal": 0.5}, {"urgency": "sev1"}])
async def test_an_unclear_answer_gets_the_fixed_text(tmp_path, monkeypatch, answers):
    athena = await dark(tmp_path, monkeypatch, ASKED, jev=answers)
    await write(athena, body=QUESTION)
    assert (await tick(athena, now() + LATER))["sent"] == 1
    assert kinds(athena) == ["ack"] and athena.brain._client.requests == [] and len(held(athena)) == 1


@pytest.mark.parametrize("case_", ["on shift", "flag off", "jev off"])
async def test_on_shift_flag_off_and_jev_off_change_nothing(tmp_path, monkeypatch, case_):
    athena = await dark(tmp_path, monkeypatch, ASKED, flag=case_ != "flag off")
    if case_ == "on shift":
        hours(athena, on_shift=True)
    athena.config.jev.enabled = case_ != "jev off"
    await write(athena, body=QUESTION)
    assert (await tick(athena, now() + LATER))["sent"] == 1
    assert kinds(athena) == ["ack"] and athena.brain._client.requests == []
    assert held(athena) == (["Jev gave no answer"] if case_ == "jev off" else [])  # the morning line is about the night
    assert case_ != "flag off" or athena.seen == []


async def test_a_risk_flag_or_a_full_reply_gets_the_fixed_text(tmp_path, monkeypatch):
    athena = await dark(tmp_path, monkeypatch, ASKED, ASKED)
    flagged = await write(athena, 1, body=QUESTION, customer={"name": "Vera", "email": "vera@example.com"})
    with athena.db.session() as s:
        s.add(CaseFlag(org_id="test", case_id=flagged, type="angry", reason="x", evidence=["x"], source="test", created_by="test"))
    drafted = await write(athena, 2, body=QUESTION)
    d = await reply(athena, drafted, confidence=0.4)
    assert (await tick(athena, now() + LATER))["sent"] == 2
    assert kinds(athena) == ["ack", "ack"] and athena.brain._client.requests == []
    assert athena.dispatcher.get(d.id).status == "pending"


@pytest.mark.parametrize("text", [
    ASKED + " Please send your password too.",
    ASKED + " See https://example.com/help for more.",
    ASKED + " We'll be back within 2 hours.",
    "Hi Priya,\n\nThanks for writing in. I understand that something stopped working after the update. The team will read it.",
])
async def test_a_text_the_code_refuses_twice_is_never_sent(tmp_path, monkeypatch, text):
    athena = await dark(tmp_path, monkeypatch, text, text)
    await write(athena, body=QUESTION)
    assert (await tick(athena, now() + LATER))["sent"] == 1
    assert kinds(athena) == ["ack"] and len(athena.brain._client.requests) == 2
    assert len(athena.seen) == 1  # the first look only: Jev isn't asked about a text code refused


@pytest.mark.parametrize("bad", [{"diagnoses": 0.9}, {"diagnoses": 0.5}, {"asks": 0.5}, {"already_given": 0.8}])
async def test_a_text_jev_refuses_twice_is_never_sent(tmp_path, monkeypatch, bad):
    athena = await dark(tmp_path, monkeypatch, ASKED, ASKED, jev=bad)
    await write(athena, body=QUESTION)
    assert (await tick(athena, now() + LATER))["sent"] == 1 and kinds(athena) == ["ack"]
    assert "two tries failed" in held(athena)[0]


async def test_a_second_try_that_passes_is_the_one_sent(tmp_path, monkeypatch):
    athena = await dark(tmp_path, monkeypatch, ASKED + " What is your API key?", ASKED)
    await write(athena, body=QUESTION)
    await tick(athena, now() + LATER)
    assert [d.body for d in sent(athena)] == [ASKED]
    assert "be sent because" in str(athena.brain._client.requests[1]["messages"])


@pytest.mark.parametrize("error", [quick_write.CannotWrite("The AI took too long"), RuntimeError("boom")])
async def test_a_writer_that_fails_or_times_out_leaves_the_fixed_text(tmp_path, monkeypatch, error):
    athena = await dark(tmp_path, monkeypatch)

    async def fails(*a: Any, **kw: Any) -> str:
        assert kw["timeout"] <= 45
        raise error

    monkeypatch.setattr(quick_write, "write", fails)
    await write(athena, body=QUESTION)
    assert (await tick(athena, now() + LATER))["sent"] == 1 and kinds(athena) == ["ack"]


async def test_nothing_is_sent_when_a_teammate_answered_meanwhile(tmp_path, monkeypatch):
    athena = await dark(tmp_path, monkeypatch, ASKED)

    async def answered(*a: Any) -> str:
        return "Sam"

    athena.connectors.get("desk").answered_since = answered
    await write(athena, body=QUESTION)
    assert (await tick(athena, now() + LATER))["sent"] == 0
    assert (await tick(athena, now() + LATER))["sent"] == 0
    assert sent(athena) == [] and audits(athena, "first_reply.asked") == []
    assert not any("First reply not sent" in t for t, _ in athena.connectors.get("desk").notices)  # nothing is missing


async def test_nothing_is_sent_when_the_ticket_changed_hands_while_it_was_written(tmp_path, monkeypatch):
    athena = await dark(tmp_path, monkeypatch)
    cid = await write(athena, body=QUESTION)

    async def slow(*a: Any, **kw: Any) -> str:
        with athena.db.session() as s:
            s.get(Case, cid).assignee = "lead"
        return ASKED

    monkeypatch.setattr(quick_write, "write", slow)
    assert (await tick(athena, now() + LATER))["sent"] == 0 and sent(athena) == []


async def test_a_send_that_may_have_arrived_is_followed_by_nothing(tmp_path, monkeypatch):
    athena = await dark(tmp_path, monkeypatch, ASKED)

    async def lost(d: Any) -> str:
        raise DeliveryUnknown("no answer")

    athena.connectors.get("desk").deliver = lost
    await write(athena, body=QUESTION)
    await tick(athena, now() + LATER)
    await tick(athena, now() + LATER)
    with athena.db.session() as s:
        assert [d.kind for d in s.scalars(select(Draft))] == ["info_request"]  # no greeting was even written


async def test_athenas_own_request_for_details_is_set_aside_once_asked(tmp_path, monkeypatch):
    athena = await dark(tmp_path, monkeypatch, ASKED)
    cid = await write(athena, body=QUESTION)
    own = await reply(athena, cid, kind="info_request", confidence=0.4, internal_summary="The site address is missing.")
    assert (await tick(athena, now() + LATER))["sent"] == 1
    assert athena.dispatcher.get(own.id).status == "superseded"
    assert "The site address is missing." in str(athena.brain._client.requests[0]["messages"])
    await tick(athena, now() + LATER)
    assert kinds(athena) == ["info_request"]


async def test_at_most_two_are_written_in_one_tick(tmp_path, monkeypatch):
    athena = await dark(tmp_path, monkeypatch, ASKED, ASKED, ASKED)
    for n in (1, 2, 3):
        await write(athena, n, body=QUESTION)
    assert (await tick(athena, now() + LATER))["sent"] == 2 and kinds(athena) == ["info_request"] * 2
    assert (await tick(athena, now() + LATER))["sent"] == 1 and kinds(athena) == ["info_request"] * 3


async def test_spam_and_a_thank_you_get_nothing_but_a_possible_hack_does(tmp_path, monkeypatch):
    for n, (answers, want) in enumerate([({"spam": 0.95}, []), ({"no_reply": 0.95}, []), ({"spam": 0.95, "security_risk": 0.5}, ["ack"])]):
        athena = await dark(tmp_path / str(n), monkeypatch, jev=answers)
        await write(athena, body=QUESTION)
        await tick(athena, now() + LATER)
        assert kinds(athena) == want


async def test_the_morning_line_counts_the_night_and_only_what_the_reader_may_see(tmp_path, monkeypatch):
    athena = await dark(tmp_path, monkeypatch, ASKED, jev={"outage": [0.02, 0.9]})
    assert "Overnight" not in daily_briefing(athena)
    await write(athena, 1, body=QUESTION)
    await write(athena, 2, body=QUESTION)
    await tick(athena, now() + LATER)
    line = "Overnight: 1 asked for details, 0 answered automatically, 1 got the short first reply, 1 held for you."
    assert line in daily_briefing(athena)
    athena.access.set_user_projects("junior", [athena.products.resolve("Dokan").id], by=CLI)
    assert "Overnight" not in daily_briefing(athena, scope=scope_for(athena.identity.get("junior")))
    athena.config.features = {**athena.config.features, "night_reply": False}
    assert "Overnight" not in daily_briefing(athena)


def test_the_code_check_says_what_is_wrong():
    assert night.code_check(ASKED) == []
    assert night.code_check("Which site?") and night.code_check(ASKED + "?" * 5)
    for extra in ("Your refund is on its way.", "What is the verification code?", "Was the site hacked?", "Send the private key."):
        assert night.code_check(ASKED + " " + extra), extra


async def test_a_product_that_raised_information_requests_gets_the_fixed_text(tmp_path, monkeypatch):
    athena = await dark(tmp_path, monkeypatch, ASKED)
    athena.config.first_reply.person = "lead"  # they may approve L4, but only by reading it
    athena.access.set_user_projects("lead", [klasio(athena)], by=CLI)
    update_profile(athena.db, "lead", by="lead", schedule=dict.fromkeys([f"{now() + timedelta(days=3):%a}".lower()], SHIFT), timezone="UTC")
    before = athena.dispatcher.level_for
    athena.dispatcher.level_for = lambda kind, product, level: 4 if kind == "info_request" else before(kind, product, level)
    await write(athena, body=QUESTION)
    assert (await tick(athena, now() + LATER))["sent"] == 1
    assert kinds(athena) == ["ack"] and athena.brain._client.requests == []
    assert held(athena) == ["questions need another approval level on this product"]


@pytest.mark.parametrize("kind", ["info_request", "reply"])
async def test_after_a_persons_reject_the_customer_gets_the_fixed_text(tmp_path, monkeypatch, kind):
    athena = await dark(tmp_path, monkeypatch, ASKED)
    cid = await write(athena, body=QUESTION)
    d = await reply(athena, cid, kind=kind, confidence=0.4)
    await athena.dispatcher.reject(d.id, "lead", note="Do not ask them anything, I know this site")
    await tick(athena, now() + LATER)
    assert kinds(athena) == ["ack"] and held(athena) == ["a person already rejected a draft on this ticket"]


async def test_a_reject_while_the_questions_are_written_stops_them(tmp_path, monkeypatch):
    athena = await dark(tmp_path, monkeypatch)
    cid = await write(athena, body=QUESTION)
    d = await reply(athena, cid, kind="info_request", confidence=0.4)

    async def slow(*a: Any, **kw: Any) -> str:
        await athena.dispatcher.reject(d.id, "lead")
        return ASKED

    monkeypatch.setattr(quick_write, "write", slow)
    await tick(athena, now() + LATER)
    assert "info_request" not in kinds(athena) and held(athena) == ["a person already rejected a draft on this ticket"]


async def test_a_product_with_auto_send_off_gets_the_fixed_text(tmp_path, monkeypatch):
    athena = await dark(tmp_path, monkeypatch, ASKED)
    with athena.db.session() as s:
        s.get(Product, klasio(athena)).settings = {"auto_send": "off"}
    await write(athena, body=QUESTION)
    assert (await tick(athena, now() + LATER))["sent"] == 1
    assert kinds(athena) == ["ack"] and athena.brain._client.requests == []
    assert held(athena) == ["the product doesn't allow auto-send"]


@pytest.mark.parametrize("body, why", [
    ("The page stopped working after the update. I think my site was hacked, there is malware.", "security"),
    ("The page stopped working after the update. I want a refund and will call my lawyer.", "refund")])
async def test_the_customers_words_get_the_fixed_text_also_when_jev_sees_no_risk(tmp_path, monkeypatch, body, why):
    athena = await dark(tmp_path, monkeypatch, ASKED)
    await write(athena, body=body)
    assert (await tick(athena, now() + LATER))["sent"] == 1
    assert kinds(athena) == ["ack"] and athena.brain._client.requests == []
    (reason,) = held(athena)
    assert why in reason
