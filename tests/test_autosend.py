"""Auto-send (redesign decision 1): Athena sends a safe L3 reply as its assignee after 60 seconds, through the same
approval a click makes, only when the project and the person allow it, and never when anything is risky."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena.autosend import _MONEY as MONEY
from athena.autosend import _PROMISE as PROMISE
from athena.autosend import DELAY, LATE, ROUTINE_MAX_CHARS, matches, pause, plan_auto_send, resume
from athena.db import Approval, AuditEvent, Case, Customer, Draft, Message, Outbound, Product, now
from athena.db_autosend import AutoSend
from athena.db_flags import CaseFlag
from athena.profile import update_profile
from athena.runtime import Athena
from athena.tooling import ToolContext
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event

ANSWER = "Hi Priya,\n\nYou can reset it from Settings → Account → Reset password. The link in the email works once.\n\n— Support Team"
QUESTION = "How do I reset my password?"
SURE = 0.9  # Athena's own confidence in these drafts, above auto_send.min_confidence (0.8)


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)


def build(tmp_path: Any, *, on: bool = True, project: str = "all", person: str = "all", permitted: bool = True,
          cap: int = 50, checked: bool = True, **features: bool) -> Athena:
    cfg = make_config(tmp_path, products=["Klasio", "Dokan"], features={"accounts": True, "auto_send": on, "product_reply_rules": True,
                                                                                 "internal_quote_lists": True, **features})
    athena = Athena(cfg, client=FakeClient([]))
    with athena.db.session() as s:
        s.get(Product, klasio(athena)).settings = {"auto_send": project}
    for who in ("agent", "junior", "lead"):
        update_profile(athena.db, who, by="test", auto_send=person, auto_send_permitted=permitted, daily_send_cap=cap)
    if checked:
        stamp_claim_checks(athena)
    return athena


PASSED_CHECK = {"status": "verified", "counts": {"supported": 1, "unsupported": 0, "unverifiable": 0}}


def stamp_claim_checks(athena: Athena) -> None:
    """Every reply these tests write passes the claim check (verification.py) on its revision, as a checker model's
    clean result would, unless the test gives its own meta.verification. Auto-send needs that check."""
    create = athena.dispatcher.create_draft

    def create_draft(**kw: Any) -> Draft:
        d = create(**kw)
        if d.kind in ("reply", "info_request") and "verification" not in (kw.get("meta") or {}):
            with athena.db.session() as s:
                row = s.get(Draft, d.id)
                row.meta = {**(row.meta or {}), "verification": {"revision": row.revision, **PASSED_CHECK}}
            d.meta = {**(d.meta or {}), "verification": {"revision": d.revision, **PASSED_CHECK}}
        return d

    athena.dispatcher.create_draft = create_draft  # type: ignore[method-assign]


def klasio(athena: Athena) -> str:
    return athena.products.resolve("Klasio").id  # type: ignore[union-attr]


async def new_case(athena: Athena, body: str = QUESTION, *, assignee: str | None = "agent", n: int = 1) -> str:
    case_id = (await athena.ingest(message_event(body=body, product="Klasio", key=f"m{n}", thread=f"t{n}"))).case_id
    with athena.db.session() as s:
        s.get(Case, case_id).assignee = assignee
    return case_id  # type: ignore[return-value]


async def reply(athena: Athena, case_id: str, body: str = ANSWER, **kw: Any) -> Draft:
    kw.setdefault("confidence", SURE)
    return await athena.dispatcher.submit(athena.dispatcher.create_draft(kind=kw.pop("kind", "reply"), body=body, case_id=case_id, **kw))


def kb(athena: Athena, *, status: str = "verified", visibility: str = "public", product_id: str | None = "klasio",
       body: str = "Reset a password from Settings, Account, Reset password.") -> str:
    pid = klasio(athena) if product_id == "klasio" else product_id
    return athena.knowledge.add("Reset a password", body, status=status, visibility=visibility, product_id=pid).id


def verdict(athena: Athena, draft: Draft, at: Any = None) -> Any:
    with athena.db.session() as s:
        case = s.get(Case, draft.case_id)
    return athena.supervisor.autosend.evaluate(athena.dispatcher.get(draft.id), case, at=at)


def rows(athena: Athena) -> list[AutoSend]:
    with athena.db.session() as s:
        return list(s.scalars(select(AutoSend).order_by(AutoSend.created_at)))


def audits(athena: Athena, prefix: str = "autosend.") -> list[AuditEvent]:
    with athena.db.session() as s:
        return list(s.scalars(select(AuditEvent).where(AuditEvent.action.like(f"{prefix}%")).order_by(AuditEvent.id)))


def sent_bodies(athena: Athena) -> list[str]:
    return [d.body for d in athena.connectors.get("desk").sent if d.kind != "ack"]  # type: ignore[union-attr]


# ----- off by default ----------------------------------------------------------------------------------------


async def test_off_by_default_nothing_changes(tmp_path):
    athena = build(tmp_path, on=False)
    assert not athena.config.feature("auto_send")
    case_id = await new_case(athena)
    d = await reply(athena, case_id)
    assert d.status == "pending" and rows(athena) == [] and audits(athena) == []
    stats = await athena.supervisor.tick(now() + timedelta(minutes=5))
    assert set(stats) == {"jobs", "sla_alerts", "stalled", "dev_nudges", "stuck_deliveries"}  # no auto_sends key
    assert sent_bodies(athena) == [] and athena.dispatcher.get(d.id).status == "pending"
    assert athena.supervisor.autosend.pending_sends("agent") == []
    assert verdict(athena, d).reason == "feature_off"
    with TestClient(create_app(athena, run_loop=False)) as client:
        assert client.get("/api/me/auto-sends", auth=("agent", "agent-token")).json() == []
        assert client.post(f"/api/me/auto-sends/{d.id}/cancel", auth=("agent", "agent-token")).status_code == 404


# ----- the happy path ----------------------------------------------------------------------------------------


async def test_routine_reply_goes_out_as_the_person_after_the_delay(tmp_path):
    athena = build(tmp_path, project="routine", person="all")
    entry = kb(athena)
    case_id = await new_case(athena)
    before = now()
    d = await reply(athena, case_id, evidence=[f"{entry}: the reset steps"])

    (row,) = rows(athena)
    assert (row.status, row.user_id, row.mode, row.draft_id, row.revision) == ("scheduled", "agent", "routine", d.id, d.revision)
    assert before + DELAY <= row.due_at <= now() + DELAY
    (pending,) = athena.supervisor.autosend.pending_sends("agent")
    assert pending["draft_id"] == d.id and 55 <= pending["seconds_left"] <= 60 and pending["preview"].startswith("Hi Priya")
    assert athena.supervisor.autosend.pending_sends("lead") == []
    assert [(a.action, a.actor) for a in audits(athena)] == [("autosend.scheduled", "agent")]

    early = await athena.supervisor.tick(now() + timedelta(seconds=30))  # still inside the 60 seconds
    assert early["auto_sends"] == 0 and sent_bodies(athena) == []

    later = await athena.supervisor.tick(now() + DELAY + timedelta(seconds=1))
    assert later["auto_sends"] == 1 and sent_bodies(athena) == [ANSWER]
    assert athena.dispatcher.get(d.id).status == "sent" and rows(athena)[0].status == "sent"
    with athena.db.session() as s:
        approval = s.scalars(select(Approval).where(Approval.draft_id == d.id)).one()
        out = s.scalars(select(Message).where(Message.case_id == case_id, Message.direction == "outbound", Message.body == ANSWER)).one()
        assert s.get(Case, case_id).first_response_at is not None
    assert (approval.approver, approval.via, approval.note, approval.content_hash) == ("agent", "auto_send", "auto_send:routine", d.content_hash)
    assert out.author == "athena (agent)"
    trail = [(a.action, a.actor) for a in audits(athena, "") if a.detail.get("draft_id") == d.id and a.action != "draft.created"]
    assert trail == [("autosend.scheduled", "agent"), ("draft.approved", "agent"), ("dispatch.sent", "agent"), ("autosend.sent", "agent")]
    assert athena.supervisor.autosend.pending_sends("agent") == []
    assert (await athena.supervisor.tick(now() + DELAY * 3))["auto_sends"] == 0  # sent once, never twice
    assert sent_bodies(athena) == [ANSWER]


async def test_all_mode_needs_no_citations_but_routine_does(tmp_path):
    athena = build(tmp_path, project="all", person="all")
    d = await reply(athena, await new_case(athena))
    assert rows(athena)[0].mode == "all" and rows(athena)[0].draft_id == d.id

    routine = build(tmp_path / "routine", project="all", person="routine")
    d2 = await reply(routine, await new_case(routine))
    assert rows(routine) == []
    (held,) = audits(routine)
    assert held.action == "autosend.held" and held.detail["reason"] == "no_citations" and held.detail["user_id"] == "agent"
    assert routine.dispatcher.get(d2.id).status == "pending"  # it simply waits for a person


async def test_a_scheduled_followup_from_the_supervisor(tmp_path):
    athena = build(tmp_path)
    case_id = await new_case(athena)
    with athena.db.session() as s:  # a case nobody answered gets no follow-up (#86); here Athena's reply went out
        s.add(Draft(case_id=case_id, thread_key=case_id, kind="reply", body=ANSWER, status="sent", content_hash="x", created_by="agent"))
    athena.supervisor.resolve(case_id, root_cause="cache", resolution="cleared", evidence=["checked"], actor="agent")
    await athena.supervisor.tick(now() + timedelta(hours=25))  # writes follow-up 1, which goes to reviewers
    (row,) = rows(athena)
    assert row.status == "scheduled"
    assert await athena.supervisor.autosend.tick(now() + DELAY + timedelta(seconds=1)) == 1
    assert len(sent_bodies(athena)) == 1 and "Just checking in" in sent_bodies(athena)[0]


@pytest.mark.parametrize("check", [None, {"status": "not_verified", "reason": "timeout"},
                                   {"status": "verified", "counts": {"supported": 1, "unsupported": 1}}, "old"])
async def test_a_reply_without_a_clean_claim_check_on_its_revision_waits(tmp_path, check):
    athena = build(tmp_path, checked=False)
    case_id = await new_case(athena)
    meta = {} if check is None else {"verification": {"revision": 0, **PASSED_CHECK} if check == "old" else {"revision": 1, **check}}
    d = await reply(athena, case_id, meta=meta)
    assert d.revision == 1 and rows(athena) == []
    assert verdict(athena, d).reason == "not_verified" and audits(athena)[0].detail["reason"] == "not_verified"


async def test_a_claim_check_that_turns_bad_after_scheduling_stops_the_send(tmp_path):
    athena = build(tmp_path)
    d = await reply(athena, await new_case(athena))
    assert rows(athena)[0].status == "scheduled"
    with athena.db.session() as s:
        row = s.get(Draft, d.id)
        row.meta = {**row.meta, "verification": {"revision": d.revision, "status": "verified", "counts": {"unsupported": 2}}}
    assert await athena.supervisor.autosend.tick(now() + DELAY + timedelta(seconds=1)) == 0
    assert rows(athena)[0].status == "skipped" and rows(athena)[0].reason.startswith("not_verified")
    assert sent_bodies(athena) == []


async def test_only_the_supervisors_own_templates_skip_the_confidence_and_claim_checks(tmp_path):
    athena = build(tmp_path, checked=False)
    d = await reply(athena, await new_case(athena), kind="followup", created_by="supervisor", confidence=None)
    assert rows(athena) == [] and verdict(athena, d).reason == "low_confidence"  # the name alone isn't a template


def test_plan_auto_send_is_a_plain_function(tmp_path):
    athena = build(tmp_path)
    case_id = asyncio.run(new_case(athena))
    d = athena.dispatcher.create_draft(confidence=SURE, kind="reply", body=ANSWER, case_id=case_id)
    with athena.db.session() as s:
        case = s.get(Case, case_id)
    plan = plan_auto_send(athena.db, d, case, config=athena.config, identity=athena.identity)
    assert plan is not None and (plan.user_id, plan.mode, plan.draft_id, plan.content_hash) == ("agent", "all", d.id, d.content_hash)
    assert athena.supervisor.autosend.plan_auto_send(d, case) is not None
    athena.config.features["auto_send"] = False
    assert plan_auto_send(athena.db, d, case, config=athena.config, identity=athena.identity) is None


# ----- who allows it -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("project, person, permitted, expected", [
    ("off", "all", True, "project_off"),
    ("all", "off", True, "person_off"),
    ("all", "all", False, "not_permitted"),
    ("routine", "all", True, "routine"),  # the lesser of the two applies
    ("all", "routine", True, "routine"),
    ("all", "all", True, "all"),
])
async def test_project_permission_and_person(tmp_path, project, person, permitted, expected):
    athena = build(tmp_path, project=project, person=person, permitted=permitted)
    entry = kb(athena)
    d = athena.dispatcher.create_draft(confidence=SURE, kind="reply", body=ANSWER, case_id=await new_case(athena), evidence=[entry])
    v = verdict(athena, d)
    assert (v.mode if v.plan else v.reason) == expected


async def test_no_assignee_or_a_person_who_could_not_approve(tmp_path):
    athena = build(tmp_path)
    nobody = athena.dispatcher.create_draft(confidence=SURE, kind="reply", body=ANSWER, case_id=await new_case(athena, assignee=None, n=1))
    assert verdict(athena, nobody).reason == "no_person"
    junior = athena.dispatcher.create_draft(confidence=SURE, kind="reply", body=ANSWER, case_id=await new_case(athena, assignee="junior", n=2))
    assert verdict(athena, junior).reason == "may_not_approve"  # L2 reviewer: can't approve an L3 reply, so can't auto-send one
    ghost = athena.dispatcher.create_draft(confidence=SURE, kind="reply", body=ANSWER, case_id=await new_case(athena, assignee="ghost", n=3))
    assert verdict(athena, ghost).reason == "no_person"


# ----- what qualifies ------------------------------------------------------------------------------------------


async def test_only_l3_customer_replies_written_by_athena(tmp_path):
    athena = build(tmp_path)
    case_id = await new_case(athena)
    l4 = athena.dispatcher.create_draft(confidence=SURE, kind="reply", body=ANSWER, case_id=case_id, required_level=4, thread_key="a")
    assert verdict(athena, l4).reason == "level"
    resolution = athena.dispatcher.create_draft(confidence=SURE, kind="resolution", body=ANSWER, case_id=case_id, evidence=["checked"])
    assert verdict(athena, resolution).reason == "not_a_reply"
    action = athena.dispatcher.create_draft(confidence=SURE, kind="action", body="restart", case_id=case_id, required_level=3, action={"tool": "x"})
    assert verdict(athena, action).reason == "not_a_reply"
    mine = athena.dispatcher.create_draft(confidence=SURE, kind="reply", body=ANSWER, case_id=case_id, created_by="lead", thread_key="b")
    assert verdict(athena, mine).reason == "written_by_person"
    edited = athena.dispatcher.edit(athena.dispatcher.create_draft(confidence=SURE, kind="reply", body=ANSWER, case_id=case_id, thread_key="c").id,
                                    body=ANSWER + " Thanks!", editor="agent")
    assert verdict(athena, edited).reason == "written_by_person"


async def test_flagged_cases_and_customers_wait(tmp_path):
    athena = build(tmp_path)
    case_id = await new_case(athena, n=1)
    other = await new_case(athena, n=2)  # the same customer, another conversation
    d = athena.dispatcher.create_draft(confidence=SURE, kind="reply", body=ANSWER, case_id=case_id)
    assert verdict(athena, d).plan is not None
    with athena.db.session() as s:
        customer_id = s.get(Case, other).customer_id
        s.add(CaseFlag(org_id="test", case_id=other, customer_id=customer_id, type="angry", reason="x", evidence=["x"], source="model"))
    v = verdict(athena, d)
    assert v.reason == "flagged" and "angry" in v.detail
    with athena.db.session() as s:
        s.scalars(select(CaseFlag)).one().cleared_at = now()
    assert verdict(athena, d).plan is not None  # a cleared flag no longer holds it
    with athena.db.session() as s:
        s.get(Customer, customer_id).meta = {"vip": {"by": "lead"}}
    assert verdict(athena, d).reason == "flagged"


async def test_vip_list_holds_even_with_risk_flags_off(tmp_path):
    athena = build(tmp_path)
    athena.config.risk_flags.vip_domains = ["example.com"]
    d = athena.dispatcher.create_draft(confidence=SURE, kind="reply", body=ANSWER, case_id=await new_case(athena))
    assert verdict(athena, d).reason == "flagged"


@pytest.mark.parametrize("customer, body, expected", [
    ("I think my site was hacked last night", ANSWER, "security"),
    (QUESTION, "We patched the vulnerability, please update.", "security"),
    ("Is there a CVE-2026-1234 fix?", ANSWER, "security"),
    ("I want my money back", ANSWER, "customer_risk"),
    ("Please cancel my subscription", ANSWER, "customer_risk"),
    ("My lawyer will be in touch", ANSWER, "customer_risk"),
    (QUESTION, "We've issued a refund for last month.", "money_or_promise"),
    (QUESTION, "Here's a 20% off coupon for the trouble.", "money_or_promise"),
    (QUESTION, "I've credited your account with a free month.", "money_or_promise"),
    (QUESTION, "The fix will be released next week.", "money_or_promise"),
    (QUESTION, "We'll have this sorted by Friday.", "money_or_promise"),
    (QUESTION, "You'll hear from us within 2 days.", "money_or_promise"),
    (QUESTION, "I promise this won't happen again.", "money_or_promise"),
    (QUESTION, ANSWER, None),
])
async def test_risky_words_wait_for_a_person(tmp_path, customer, body, expected):
    athena = build(tmp_path)
    d = athena.dispatcher.create_draft(confidence=SURE, kind="reply", body=body, case_id=await new_case(athena, customer))
    v = verdict(athena, d)
    assert (v.reason or None) == expected


async def test_internal_knowledge_is_never_sent_on_its_own(tmp_path):
    athena = build(tmp_path)
    secret = "Our upstream host rate limits us at four hundred requests per minute so we throttle the import worker quietly"
    kb(athena, visibility="internal", body=secret)
    d = athena.dispatcher.create_draft(confidence=SURE, kind="reply", body=f"Hi! {secret}.", case_id=await new_case(athena))
    assert verdict(athena, d).reason == "internal_knowledge"


async def test_a_reply_that_repeats_an_internal_list_waits_for_a_person(tmp_path):
    athena = build(tmp_path)
    fields = "memory limit, upload size, max file uploads, max execution time, max input time"
    entry = kb(athena, visibility="internal", body=f"PHP settings form, in panel order: {fields}. The legacy plan dispute stays with us.")
    body = f"Hi! Please raise these under PHP settings: {fields}. Then try the upload again."
    d = await reply(athena, await new_case(athena), body)  # submitted: reviewers are told, and the hold is audited
    v = verdict(athena, d)
    assert v.reason == "internal_list" and entry in v.detail and rows(athena) == []
    held = audits(athena)[-1]
    assert held.action == "autosend.held" and held.detail["reason"] == "internal_list"
    assert athena.knowledge.internal_quote(body, d.case_id, a_person_reads=True) is None  # a person may approve it as it is
    assert athena.knowledge.internal_quote(body, d.case_id) is not None  # lists count only when a person reads the reply


async def test_terse_notes_written_as_a_list_are_never_sent_on_their_own(tmp_path):
    athena = build(tmp_path)
    terse = "legacy server broken, rack nine overheating, ops restarted daemon, billing queue stuck, vendor silent"
    kb(athena, visibility="internal", body=f"Status: {terse}.")
    d = athena.dispatcher.create_draft(confidence=SURE, kind="reply", body=f"Hi! Here is where things stand: {terse}.", case_id=await new_case(athena))
    assert verdict(athena, d).reason == "internal_list"
    assert athena.knowledge.internal_quote(d.body, d.case_id) is not None


async def test_with_the_list_exception_off_a_list_reply_is_held_as_internal_knowledge(tmp_path):
    athena = build(tmp_path, internal_quote_lists=False)
    fields = "memory limit, upload size, max file uploads, max execution time, max input time"
    kb(athena, visibility="internal", body=f"PHP settings form, in panel order: {fields}. The legacy plan dispute stays with us.")
    d = athena.dispatcher.create_draft(confidence=SURE, kind="reply", body=f"Hi! Please raise these: {fields}. Then try again.",
                                       case_id=await new_case(athena))
    assert verdict(athena, d).reason == "internal_knowledge"


@pytest.mark.parametrize("records, reason", [(["internal_list"], "internal_list"), (["internal_quote"], "internal_knowledge"),
                                             (["internal_list", "internal_quote"], "internal_knowledge")],
                         ids=["a list", "a quote", "both"])
async def test_a_recorded_note_reply_waits_for_a_person_with_the_list_flag_off(tmp_path, records, reason):
    # The record alone holds the draft: with internal_quote_lists turned off, the reading as a customer sees it no
    # longer finds the quote, and nothing else here holds it (pre-PR review, 2). The note it quotes word for word
    # comes first, as everywhere else (round 11).
    athena = build(tmp_path, internal_quote_lists=False)
    meta = {record: [{"knowledge_id": "k1", "title": "Ticket note"}] for record in records}
    d = athena.dispatcher.create_draft(confidence=SURE, kind="reply", body=ANSWER, case_id=await new_case(athena), meta=meta)
    assert verdict(athena, d).reason == reason


async def test_routine_rules(tmp_path):
    athena = build(tmp_path, project="routine")
    case_id = await new_case(athena)
    good, proposed, internal = kb(athena), kb(athena, status="proposed"), kb(athena, visibility="internal")
    dokan = kb(athena, product_id=athena.products.resolve("Dokan").id)  # type: ignore[union-attr]

    def check(**kw: Any) -> str:
        d = athena.dispatcher.create_draft(confidence=SURE, kind="reply", case_id=case_id, **{"body": ANSWER, **kw})
        return verdict(athena, d).reason or "ok"

    assert check(evidence=[good]) == "ok"
    assert check(meta={"citations": [good]}) == "ok"
    assert check(internal_summary=f"Answered from {good}.") == "ok"
    assert check() == "no_citations"
    assert check(evidence=[proposed]) == "unverified_citation"
    assert check(evidence=[internal]) == "unverified_citation"
    assert check(evidence=[dokan]) == "unverified_citation"
    assert check(evidence=["kb_000000000000"]) == "unverified_citation"
    assert check(evidence=[good, "the customer's logs show a timeout"]) == "uncited_evidence"
    assert check(evidence=[good], body="Hi Priya, " + "here are the steps. " * (ROUTINE_MAX_CHARS // 19)) == "too_long"


async def test_daily_cap_counts_scheduled_and_sent(tmp_path):
    athena = build(tmp_path, cap=2)
    drafts = [await reply(athena, await new_case(athena, n=i)) for i in range(3)]
    assert [r.draft_id for r in rows(athena)] == [drafts[0].id, drafts[1].id]
    assert audits(athena)[-1].action == "autosend.held" and audits(athena)[-1].detail["reason"] == "cap"
    await athena.supervisor.tick(now() + DELAY + timedelta(seconds=1))
    assert len(sent_bodies(athena)) == 2
    assert verdict(athena, drafts[2]).reason == "cap"  # sent ones still count today
    zero = build(tmp_path / "zero", cap=0)
    assert verdict(zero, zero.dispatcher.create_draft(confidence=SURE, kind="reply", body=ANSWER, case_id=await new_case(zero))).reason == "cap"


# ----- cancelling and checking again ------------------------------------------------------------------------------


async def test_cancel_before_it_goes(tmp_path):
    athena = build(tmp_path)
    d1 = await reply(athena, await new_case(athena, n=1))
    d2 = await reply(athena, await new_case(athena, n=2))
    agent, lead = ("agent", "agent-token"), ("lead", "lead-token")
    with TestClient(create_app(athena, run_loop=False)) as client:
        listed = client.get("/api/me/auto-sends", auth=agent).json()
        assert [x["draft_id"] for x in listed] == [d1.id, d2.id] and listed[0]["cancel_url"] == f"/api/me/auto-sends/{d1.id}/cancel"
        assert client.get("/api/me/auto-sends").status_code == 401
        assert client.post(f"/api/me/auto-sends/{d1.id}/cancel", auth=("stranger", "x")).status_code == 401
        assert client.post("/api/me/auto-sends/drf_nope/cancel", auth=agent).status_code == 404
        done = client.post(f"/api/me/auto-sends/{d1.id}/cancel", json={"note": "I want to add a screenshot"}, auth=agent)
        assert done.status_code == 200 and done.json()["status"] == "cancelled" and done.json()["decided_by"] == "agent"
        assert client.post(f"/api/me/auto-sends/{d1.id}/cancel", auth=agent).status_code == 409
        assert client.post(f"/api/me/auto-sends/{d2.id}/cancel", auth=lead).json()["status"] == "cancelled"  # a lead covering
        assert client.get("/api/me/auto-sends", auth=agent).json() == []
    await athena.supervisor.tick(now() + DELAY + timedelta(seconds=1))
    assert sent_bodies(athena) == []
    assert athena.dispatcher.get(d1.id).status == "pending"  # back to a person, as usual
    assert [(a.action, a.actor) for a in audits(athena) if a.action == "autosend.cancelled"] == [
        ("autosend.cancelled", "agent"), ("autosend.cancelled", "lead")]


async def test_everything_is_checked_again_when_due(tmp_path):
    athena = build(tmp_path)
    flagged = await reply(athena, await new_case(athena, n=1))
    edited = await reply(athena, await new_case(athena, n=2))
    reassigned = await reply(athena, await new_case(athena, n=3))
    handled = await reply(athena, await new_case(athena, n=4))
    with athena.db.session() as s:
        case = s.get(Case, flagged.case_id)
        s.add(CaseFlag(org_id="test", case_id=case.id, customer_id=None, type="legal", reason="x", evidence=["x"], source="rule"))
    newer = athena.dispatcher.edit(edited.id, body=ANSWER + " P.S.", editor="agent")
    await athena.dispatcher.approve(handled.id, "lead", revision=handled.revision, content_hash=handled.content_hash)  # a person got there first
    with athena.db.session() as s:
        s.get(Case, reassigned.case_id).assignee = "lead"  # it no longer goes out in the agent's name

    assert (await athena.supervisor.tick(now() + DELAY + timedelta(seconds=1)))["auto_sends"] == 0
    status = {r.draft_id: (r.status, r.reason.split(":")[0]) for r in rows(athena)}
    assert status == {flagged.id: ("skipped", "flagged"), edited.id: ("skipped", "not_pending"),
                      reassigned.id: ("skipped", "reassigned"), handled.id: ("skipped", "not_pending")}
    assert sent_bodies(athena) == [ANSWER]  # only the lead's own approval went out
    assert athena.dispatcher.get(flagged.id).status == "pending" and athena.dispatcher.get(newer.id).status == "pending"
    assert {a.detail["reason"] for a in audits(athena) if a.action == "autosend.skipped"} == {"flagged", "not_pending", "reassigned"}


async def test_permission_withdrawn_before_it_goes(tmp_path):
    athena = build(tmp_path)
    d = await reply(athena, await new_case(athena))
    update_profile(athena.db, "agent", by="cto", auto_send_permitted=False)
    await athena.supervisor.tick(now() + DELAY + timedelta(seconds=1))
    assert rows(athena)[0].status == "skipped" and rows(athena)[0].reason.startswith("not_permitted")
    assert sent_bodies(athena) == [] and athena.dispatcher.get(d.id).status == "pending"


async def test_project_turned_off_or_feature_off_before_it_goes(tmp_path):
    athena = build(tmp_path)
    await reply(athena, await new_case(athena))
    with athena.db.session() as s:
        s.get(Product, klasio(athena)).settings = {"auto_send": "off"}
    await athena.supervisor.tick(now() + DELAY + timedelta(seconds=1))
    assert rows(athena)[0].reason.startswith("project_off") and sent_bodies(athena) == []

    paused = build(tmp_path / "paused")
    await reply(paused, await new_case(paused))
    paused.config.features["auto_send"] = False
    stats = await paused.supervisor.tick(now() + DELAY + timedelta(seconds=1))
    assert "auto_sends" not in stats and sent_bodies(paused) == [] and rows(paused)[0].status == "scheduled"
    paused.config.features["auto_send"] = True  # back on much later: too late to send it unattended
    await paused.supervisor.tick(now() + DELAY + LATE + timedelta(minutes=1))
    assert rows(paused)[0].status == "skipped" and rows(paused)[0].reason.startswith("late") and sent_bodies(paused) == []


# ----- the approval is a real one -----------------------------------------------------------------------------


async def test_the_send_goes_through_dispatcher_approve(tmp_path, monkeypatch):
    athena = build(tmp_path)
    d = await reply(athena, await new_case(athena))
    calls: list[tuple[Any, ...]] = []
    real = athena.dispatcher.approve

    async def spy(draft_id: str, approver: str, **kw: Any) -> Draft:
        calls.append((draft_id, approver, kw))
        return await real(draft_id, approver, **kw)

    monkeypatch.setattr(athena.dispatcher, "approve", spy)
    monkeypatch.setattr(athena.dispatcher.policy, "can_approve", lambda *a, **k: False)  # the approval gate says no
    await athena.supervisor.tick(now() + DELAY + timedelta(seconds=1))
    assert calls == [(d.id, "agent", {"revision": d.revision, "content_hash": d.content_hash, "via": "auto_send", "note": "auto_send:all",
                                             "strict_helpdesk_check": True})]
    assert sent_bodies(athena) == [] and rows(athena)[0].status == "failed" and "may not approve" in rows(athena)[0].reason
    assert [(a.action, a.actor) for a in audits(athena, "approval.")] == [("approval.denied", "agent")]
    assert athena.dispatcher.get(d.id).status == "pending"


async def test_a_failed_delivery_is_reported_like_any_other(tmp_path):
    athena = build(tmp_path)
    d = await reply(athena, await new_case(athena))
    athena.connectors.get("desk").fail_next = True  # type: ignore[union-attr]
    await athena.supervisor.tick(now() + DELAY + timedelta(seconds=1))
    assert rows(athena)[0].status == "failed" and athena.dispatcher.get(d.id).status == "failed"
    assert any("Delivery failed" in text for text, _ in athena.connectors.get("desk").notices)  # type: ignore[union-attr]


# ----- guards before anyone switches it on (plan 020) ------------------------------------------------------------


async def draft_from(athena: Athena, ctx: ToolContext, case_id: str, confidence: float = SURE) -> Draft:
    """A reply written through the draft_reply tool, as a chat or the background loop would."""
    outcome = await athena.toolbox.call("draft_reply", {"case_id": case_id, "body": ANSWER, "confidence": confidence}, ctx)
    assert not outcome.is_error, outcome.content
    with athena.db.session() as s:
        return s.scalars(select(Draft).where(Draft.case_id == case_id, Draft.kind == "reply", Draft.status == "pending")).one()


async def test_a_draft_asked_for_in_chat_is_never_auto_sent(tmp_path):
    athena = build(tmp_path)
    asks = [ToolContext(origin="web", actor="athena (web)", operator="agent"),
            ToolContext(origin="draft", actor="athena (for lead)", operator="lead"),
            ToolContext(origin="cli", actor="athena (cli)"),
            ToolContext(origin="proactive", actor="athena", operator="agent")]  # a person behind it, whatever the origin
    for n, ctx in enumerate(asks, start=1):
        case_id = await new_case(athena, n=n)
        d = await draft_from(athena, ctx, case_id)
        assert d.meta["requested_by"] == (ctx.operator or ctx.origin)
        v = verdict(athena, d)
        assert v.plan is None and v.reason == "requested_in_chat" and v.detail == f"Asked for by {ctx.operator or ctx.origin}."
    assert rows(athena) == []
    assert [a.detail["reason"] for a in audits(athena)] == ["requested_in_chat"] * len(asks)
    await athena.supervisor.tick(now() + DELAY + timedelta(seconds=1))
    assert sent_bodies(athena) == []


async def test_a_background_draft_is_still_a_candidate(tmp_path):
    athena = build(tmp_path)
    case_id = await new_case(athena)
    d = await draft_from(athena, ToolContext(origin="proactive", case_id=case_id), case_id)
    assert "requested_by" not in d.meta
    (row,) = rows(athena)
    assert (row.draft_id, row.status) == (d.id, "scheduled")
    await athena.supervisor.tick(now() + DELAY + timedelta(seconds=1))
    assert sent_bodies(athena) == [ANSWER] and athena.dispatcher.get(d.id).status == "sent"


async def test_a_background_draft_after_reading_the_products_code_waits_for_a_person(tmp_path):
    from athena.code_tools import READ_MARK

    athena = build(tmp_path)
    case_id = await new_case(athena)
    athena.db.kv_set(READ_MARK, case_id, 1.0)  # what code_search and read_file leave on a case they read code for
    d = await draft_from(athena, ToolContext(origin="proactive", case_id=case_id), case_id)
    v = verdict(athena, d)
    assert v.plan is None and v.reason == "read_code"
    assert rows(athena) == []
    await athena.supervisor.tick(now() + DELAY + timedelta(seconds=1))
    assert sent_bodies(athena) == [] and athena.dispatcher.get(d.id).status == "pending"


async def test_a_low_confidence_draft_is_held(tmp_path):
    athena = build(tmp_path)
    case_id = await new_case(athena)

    def check(confidence: float | None) -> Any:
        return verdict(athena, athena.dispatcher.create_draft(kind="reply", body=ANSWER, case_id=case_id, confidence=confidence))

    low = check(0.5)
    assert low.plan is None and low.reason == "low_confidence" and low.detail == "50% is under 80%."
    assert check(None).reason == "low_confidence"  # a model draft that didn't say how sure it is
    assert check(0.79).reason == "low_confidence"
    assert check(0.8).plan is not None and check(0.95).plan is not None
    athena.config.auto_send.min_confidence = 0.95
    assert check(0.9).reason == "low_confidence" and check(0.95).plan is not None
    held = await reply(athena, await new_case(athena, n=2), confidence=0.4)
    assert rows(athena) == [] and audits(athena)[-1].detail["reason"] == "low_confidence"
    assert athena.dispatcher.get(held.id).status == "pending"


async def test_the_team_cap_holds_the_rest_of_the_day(tmp_path):
    athena = build(tmp_path)  # each person may send 50 a day; the team only 2
    athena.config.auto_send.team_daily_cap = 2
    first = await reply(athena, await new_case(athena, n=1, assignee="agent"))
    second = await reply(athena, await new_case(athena, n=2, assignee="lead"))
    third = await reply(athena, await new_case(athena, n=3, assignee="lead"))
    assert [r.draft_id for r in rows(athena)] == [first.id, second.id]
    assert audits(athena)[-1].detail["reason"] == "team_cap" and audits(athena)[-1].detail["detail"] == "2 of 2 for the team today."
    await athena.supervisor.tick(now() + DELAY + timedelta(seconds=1))
    assert len(sent_bodies(athena)) == 2  # the scheduled ones still go: they were counted when they were planned
    assert verdict(athena, third).reason == "team_cap"  # sent ones count until the day ends
    assert verdict(athena, third, at=now() + timedelta(days=1)).plan is not None  # a new day, a new allowance
    athena.config.auto_send.team_daily_cap = 0
    assert verdict(athena, third, at=now() + timedelta(days=1)).reason == "team_cap"


async def test_pause_holds_everything_until_resume(tmp_path):
    athena = build(tmp_path)
    scheduled = await reply(athena, await new_case(athena, n=1))
    assert rows(athena)[0].status == "scheduled"
    pause(athena, "cto")
    held = await reply(athena, await new_case(athena, n=2))
    assert len(rows(athena)) == 1 and verdict(athena, held).reason == "paused"
    await athena.supervisor.tick(now() + DELAY + timedelta(seconds=1))
    assert sent_bodies(athena) == [] and rows(athena)[0].status == "skipped" and rows(athena)[0].reason.startswith("paused")
    assert athena.dispatcher.get(scheduled.id).status == "pending"  # it waits for a person
    resume(athena, "cto")
    assert verdict(athena, held).plan is not None
    later = await reply(athena, await new_case(athena, n=3))
    assert rows(athena)[-1].draft_id == later.id and rows(athena)[-1].status == "scheduled"
    assert [(a.action, a.actor) for a in audits(athena, "auto_send.")] == [("auto_send.paused", "cto"), ("auto_send.resumed", "cto")]


def helpdesk_down(athena: Athena, monkeypatch: Any) -> None:
    async def down(*_: Any) -> str | None:
        raise ConnectionError("the helpdesk is down")

    monkeypatch.setattr(athena.connectors.get("desk"), "answered_since", down, raising=False)


async def test_an_auto_send_waits_when_the_helpdesk_check_fails(tmp_path, monkeypatch):
    athena = build(tmp_path)
    d = await reply(athena, await new_case(athena))
    helpdesk_down(athena, monkeypatch)
    await athena.supervisor.tick(now() + DELAY + timedelta(seconds=1))
    assert sent_bodies(athena) == []
    (row,) = rows(athena)
    assert row.status == "failed" and "couldn't confirm nobody answered in the helpdesk" in row.reason
    assert athena.dispatcher.get(d.id).status == "pending"  # still waiting for a person, who can approve it as usual
    with athena.db.session() as s:
        assert s.scalars(select(Approval).where(Approval.draft_id == d.id)).all() == []
    assert audits(athena, "draft.approved") == []

    async def tom(*_: Any) -> str | None:
        return "Tom"

    answered = await reply(athena, await new_case(athena, n=2))
    monkeypatch.setattr(athena.connectors.get("desk"), "answered_since", tom, raising=False)
    await athena.supervisor.tick(now() + DELAY + timedelta(seconds=1))
    assert sent_bodies(athena) == [] and athena.dispatcher.get(answered.id).status == "superseded"
    assert rows(athena)[-1].status == "failed" and "Tom already answered" in rows(athena)[-1].reason


async def test_after_a_send_nobody_can_confirm_auto_send_waits_for_a_person(tmp_path, monkeypatch):
    athena = build(tmp_path)
    case_id = await new_case(athena)
    lost = athena.dispatcher.create_draft(kind="reply", body="An earlier answer.", case_id=case_id)
    draft = await reply(athena, case_id)
    assert verdict(athena, draft).plan is not None
    monkeypatch.setattr(athena.connectors.get("desk"), "resends_unknown", False, raising=False)
    with athena.db.session() as s:
        s.add(Outbound(draft_id=lost.id, idempotency_key=f"{lost.id}:r1", connector="desk", status="unknown", attempts=1))
    assert verdict(athena, draft).reason == "last_send_unsure"
    assert await athena.supervisor.autosend.tick(now() + DELAY + timedelta(seconds=1)) == 0
    assert athena.dispatcher.get(draft.id).status == "pending" and sent_bodies(athena) == []


async def test_a_persons_approval_still_sends_when_the_check_fails(tmp_path, monkeypatch):
    athena = build(tmp_path, on=False)
    d = await reply(athena, await new_case(athena))
    helpdesk_down(athena, monkeypatch)
    done = await athena.dispatcher.approve(d.id, "agent", revision=d.revision, content_hash=d.content_hash)
    assert done.status == "sent" and sent_bodies(athena) == [ANSWER]


def test_the_word_lists():
    assert matches(MONEY, "No charge for this, it's included.") == []
    assert matches(MONEY, "we can offer a discount") == ["discount"]
    assert matches(PROMISE, "Wait 5 minutes, then refresh the page.") == []
    assert matches(PROMISE, "Clear the cache in Settings.") == []
    assert matches(PROMISE, "on March 3") == ["on March 3"]


# ----- the product's reply rules (issue #177) ------------------------------------------------------------------------------


async def test_a_reply_that_breaks_or_skipped_the_reply_rules_waits_for_a_person(tmp_path):
    from athena import product_voice

    athena = build(tmp_path, checked=False)
    product_voice.save_rules(athena.db, "default", klasio(athena), "Never promise a date.", actor="lead", via="test")
    d = athena.dispatcher.create_draft(confidence=SURE, kind="reply", body=ANSWER, case_id=await new_case(athena), evidence=[kb(athena)])

    def checked_as(**check: Any) -> Draft:
        with athena.db.session() as s:
            row = s.get(Draft, d.id)
            row.meta = {**(row.meta or {}), "verification": {"revision": row.revision, **PASSED_CHECK, **check}}
        return athena.dispatcher.get(d.id)  # type: ignore[return-value]

    skipped = verdict(athena, checked_as())
    assert skipped.reason == "reply_rules" and "didn't read them" in skipped.detail
    read = product_voice.rules_hash("Never promise a date.")
    broken = verdict(athena, checked_as(rules_checked=True, rules_hash=read,
                                        rule_violations=[{"rule": "Never promise a date.", "quote": "by Friday"}]))
    assert broken.reason == "reply_rules" and "Never promise a date." in broken.detail
    assert verdict(athena, checked_as(rules_checked=True, rules_hash=read, rule_violations=[])).plan is not None


async def checked_draft(athena: Athena, rules_read: str | None) -> Draft:
    """A draft whose claim check passed: with `rules_read`, it also read those reply rules and found none broken."""
    from athena import product_voice

    d = athena.dispatcher.create_draft(confidence=SURE, kind="reply", body=ANSWER, case_id=await new_case(athena), evidence=[kb(athena)])
    check: dict[str, Any] = {} if rules_read is None else {"rules_checked": True, "rules_hash": product_voice.rules_hash(rules_read),
                                                           "rule_violations": []}
    with athena.db.session() as s:
        row = s.get(Draft, d.id)
        row.meta = {**(row.meta or {}), "verification": {"revision": row.revision, **PASSED_CHECK, **check}}
    return athena.dispatcher.get(d.id)  # type: ignore[return-value]


def save_rules(athena: Athena, text: str) -> None:
    from athena import product_voice

    product_voice.save_rules(athena.db, "default", klasio(athena), text, actor="lead", via="test")


async def test_a_reply_checked_before_the_check_kept_a_fingerprint_waits_for_a_person(tmp_path):
    athena = build(tmp_path, checked=False)
    save_rules(athena, "Never promise a date.")
    d = await checked_draft(athena, "Never promise a date.")
    with athena.db.session() as s:
        row = s.get(Draft, d.id)
        check = dict(row.meta["verification"])
        del check["rules_hash"]  # what a check stored before it kept the fingerprint
        row.meta = {**row.meta, "verification": check}
    v = verdict(athena, d)
    assert v.reason == "reply_rules" and "changed after the claim check" in v.detail


async def test_a_reply_waits_when_the_rules_changed_after_its_check(tmp_path):
    athena = build(tmp_path, checked=False)
    save_rules(athena, "Never promise a date.")
    d = await checked_draft(athena, "Never promise a date.")
    assert verdict(athena, d).plan is not None
    save_rules(athena, "Never promise a date.\nNever mention the roadmap.")
    held = verdict(athena, d)
    assert held.reason == "reply_rules" and "changed after the claim check" in held.detail


async def test_a_reply_checked_before_the_product_had_rules_waits_once_rules_are_added(tmp_path):
    athena = build(tmp_path, checked=False)
    d = await checked_draft(athena, None)
    assert verdict(athena, d).plan is not None
    save_rules(athena, "Never promise a date.")
    held = verdict(athena, d)
    assert held.reason == "reply_rules" and "didn't read them" in held.detail


async def test_a_reply_checked_against_rules_that_were_cleared_waits_for_a_person(tmp_path):
    athena = build(tmp_path, checked=False)
    save_rules(athena, "Never promise a date.")
    d = await checked_draft(athena, "Never promise a date.")
    save_rules(athena, "")
    held = verdict(athena, d)
    assert held.reason == "reply_rules" and "changed after the claim check" in held.detail


async def test_a_hold_names_the_note_a_reply_quotes_not_a_list_it_also_repeats(tmp_path):
    athena = build(tmp_path)
    fields = "memory limit, upload size, max file uploads, max execution time, max input time"
    listed = kb(athena, visibility="internal", body=f"PHP settings form, in panel order: {fields}. The legacy plan dispute stays with us.")
    secret = "Our upstream host rate limits us at four hundred requests per minute so we throttle the import worker quietly"
    quoted = kb(athena, visibility="internal", body=secret)
    d = athena.dispatcher.create_draft(confidence=SURE, kind="reply", body=f"Hi! Please raise these: {fields}. {secret}.",
                                       case_id=await new_case(athena))
    v = verdict(athena, d)
    assert v.reason == "internal_knowledge" and quoted in v.detail and listed not in v.detail
