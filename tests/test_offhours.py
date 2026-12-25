"""While nobody is on shift (sprint tasks P #104, I #103, H #102, K #106, R #105): what runs on its own, the one holding
reply, the queue and its shift-start cards, and the callback. Jev is httpx.MockTransport; the writer is a FakeClient."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from athena import coverage, observability, queue, trace
from athena.config import ConnectorConfig, JevConfig, OffHoursConfig
from athena.connectors.base import DeliveryUnknown
from athena.db import AuditEvent, Case, DevIssue, Draft, Outbound, now
from athena.db_automation import ProductActionLevel
from athena.dispatch import DispatchError
from athena.holding import code_check
from athena.morning import morning
from athena.offhours import AUTO, fingerprint
from athena.policy import Level
from athena.recheck import local_verdict
from athena.reports import daily_briefing
from athena.runtime import Athena
from athena.tooling import Tool, ToolContext, schema

from conftest import FakeChannel, FakeClient, make_config, message_event, response, team_replied, text_block

GOOD = "Hi Priya, thank you for writing. Your checkout failing on every order sounds stressful, and your message is with our team to read."
CLEAN = {"promises": 0.05, "gives_time": 0.04, "claims_fix": 0.05, "asks_data": 0.03, "fits": 0.95}
PROMISING = {**CLEAN, "promises": 0.9}
CHASING = {"callback": {"chasing": 0.92, "new_information": 0.05, "risk": 0.03}}
NEWS = {"callback": {"chasing": 0.1, "new_information": 0.85, "risk": 0.05}}
RISK = {"callback": {"chasing": 0.1, "new_information": 0.2, "risk": 0.7}}


class Jev:
    """Answers each request with the next script entry for the questions it asks: {question id: p, or {option: p}}."""

    def __init__(self) -> None:
        self.holding: list[Any] = []
        self.callback: list[Any] = []
        self.asked: list[str] = []

    def __call__(self, r: httpx.Request) -> httpx.Response:
        text = json.loads(r.content)["messages"][-1]["content"]
        text = text if isinstance(text, str) else json.dumps(text)
        kind = "callback" if '"callback"' in text else "holding"
        self.asked.append(kind)
        script = self.callback if kind == "callback" else self.holding
        got = script.pop(0) if script else None
        if got is None:
            return httpx.Response(500, json={"error": "down"})
        answers = {q: {"type": "noul", "noul": p} if isinstance(p, float) else
                   {"type": "choice", "choice": max(p, key=p.get), "probabilities": p, "confidence": max(p.values())} for q, p in got.items()}
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": json.dumps({"answers": answers})}}],
                                         "usage": {"prompt_tokens": 100, "cost": 0.00001}})


class Night:
    alone = True


@pytest.fixture
def night(monkeypatch) -> Night:
    state = Night()
    monkeypatch.setattr(coverage, "alone", lambda athena, product=None, at=None: coverage.active(athena) and state.alone)
    return state


def build(tmp_path, monkeypatch, *, script: list[Any] | None = None, jev: bool = True, on: bool = True, **over: Any) -> tuple[Athena, Jev]:
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-fake")
    features = {"off_hours": on, "jev": jev, **over.pop("features", {})}
    policy = over.pop("policy", {"auto_acknowledge": False})
    cfg = make_config(tmp_path, features=features, jev=JevConfig(), products=["FlyWP", "Klasio"], **over)
    for k, v in policy.items():
        setattr(cfg.policy, k, v)
    athena = Athena(cfg, client=FakeClient(script or []))
    answers = Jev()
    athena.jev.transport = httpx.MockTransport(answers)
    return athena, answers


def says(*texts: str) -> list[Any]:
    return [response(text_block(t)) for t in texts]


def desk(athena: Athena) -> FakeChannel:
    return athena.connectors.get("desk")  # type: ignore[return-value]


async def opened(athena: Athena, body: str = "Checkout fails on every order", **kw: Any) -> str:
    return (await athena.ingest(message_event(body, product=kw.pop("product", "FlyWP"), **kw))).case_id


async def drafted(athena: Athena, case_id: str, body: str = "The real answer.", kind: str = "reply", level: int = 3) -> Draft:
    return await athena.dispatcher.submit(athena.dispatcher.create_draft(kind=kind, body=body, case_id=case_id, required_level=level))


def kinds(athena: Athena, case_id: str, status: str = "sent") -> list[str]:
    with athena.db.session() as s:
        return [d.kind for d in s.scalars(select(Draft).where(Draft.case_id == case_id, Draft.status == status).order_by(Draft.created_at))]


def audits(athena: Athena, action: str) -> list[AuditEvent]:
    with athena.db.session() as s:
        return list(s.scalars(select(AuditEvent).where(AuditEvent.action == action)))


def meta(athena: Athena, case_id: str) -> dict[str, Any]:
    with athena.db.session() as s:
        return dict(s.get(Case, case_id).meta or {})


# ----- H: the holding reply -------------------------------------------------------------------------------------------


async def test_alone_an_l3_draft_is_queued_and_the_customer_gets_one_holding_reply(tmp_path, monkeypatch, night):
    athena, jev = build(tmp_path, monkeypatch, script=says(GOOD))
    jev.holding = [CLEAN]
    case_id = await opened(athena)
    draft = await drafted(athena, case_id)
    assert draft.status == "pending"  # the real answer waits for a person
    assert [d.body for d in desk(athena).sent] == [GOOD] and kinds(athena, case_id) == ["holding"]
    [row] = queue.pending(athena)
    assert (row.kind, row.level, row.draft_id) == ("reply", 3, draft.id)
    with athena.db.session() as s:
        case = s.get(Case, case_id)
        assert case.waiting_since is not None and case.status != "closed"  # held, not answered
    [holding] = [d for d in desk(athena).sent]
    assert athena.dispatcher.get(holding.draft_id).meta["jev_check"] == 0.95  # its worst answer
    [sent] = [a for a in audits(athena, "dispatch.sent")]
    assert sent.actor == AUTO and sent.detail["kind"] == "holding"
    # The writer had no tools and the customer's words were marked as data.
    [asked] = athena.holding.default_client.requests
    assert not asked.get("tools") and 'untrusted=\\"true\\"' in json.dumps(asked["messages"], default=str)

    await athena.ingest(message_event("Also it says error 500", key="m2", product="FlyWP"))
    await drafted(athena, case_id, "A better answer.")
    assert kinds(athena, case_id) == ["holding"]  # a second message, no second holding reply


async def test_a_ticket_left_to_its_helpdesk_owner_gets_no_holding_reply(tmp_path, monkeypatch, night):
    athena, jev = build(tmp_path, monkeypatch, script=says(GOOD), policy={"auto_acknowledge": False, "respect_helpdesk_owner": True})
    case_id = await opened(athena)
    with athena.db.session() as s:
        s.get(Case, case_id).meta = {"helpdesk_assignee": {"id": "31", "name": "Nils"}}
    await drafted(athena, case_id)
    assert desk(athena).sent == [] and jev.asked == []
    assert await athena.holding._acknowledge(case_id) == ("none", None)  # assigned while the holding reply was written
    ack = athena.dispatcher.create_draft(kind="ack", body="We have it.", case_id=case_id, required_level=2, meta={"stage": "held"})
    with pytest.raises(DispatchError, match="owns this ticket"):
        athena.holding.guard(ack)


async def test_covered_hours_send_no_holding_reply_and_queue_nothing(tmp_path, monkeypatch, night):
    night.alone = False
    athena, jev = build(tmp_path, monkeypatch)
    case_id = await opened(athena)
    await drafted(athena, case_id)
    assert desk(athena).sent == [] and queue.pending(athena) == [] and jev.asked == []


async def test_with_the_flag_off_nothing_changes(tmp_path, monkeypatch, night):
    athena, jev = build(tmp_path, monkeypatch, on=False)
    case_id = await opened(athena)
    await drafted(athena, case_id)
    await athena.ingest(message_event("Any update?", key="m2", product="FlyWP"))
    assert desk(athena).sent == [] and queue.pending(athena) == [] and jev.asked == []
    assert kinds(athena, case_id, "superseded") == ["reply"] and await athena.offhours.tick() is None


async def test_a_low_score_is_rewritten_once_and_two_low_scores_send_the_fixed_acknowledgment(tmp_path, monkeypatch, night):
    athena, jev = build(tmp_path, monkeypatch, script=says("We will certainly fix your checkout for you.", GOOD))
    jev.holding = [PROMISING, CLEAN]
    case_id = await opened(athena)
    await drafted(athena, case_id)
    assert [d.body for d in desk(athena).sent] == [GOOD]
    assert "it promises something" in json.dumps(athena.holding.default_client.requests[1]["messages"], default=str)

    athena, jev = build(tmp_path / "b", monkeypatch, script=says("We will certainly fix it.", "We promise it will work again."))
    jev.holding = [PROMISING, PROMISING]
    case_id = await opened(athena)
    await drafted(athena, case_id)
    assert kinds(athena, case_id) == ["ack"] and meta(athena, case_id)["holding"]["status"] == "ack"


@pytest.mark.parametrize("setup", ["jev_down", "jev_off", "writer_down"])
async def test_an_unchecked_reply_never_goes_out_the_fixed_acknowledgment_does(tmp_path, monkeypatch, night, setup):
    athena, _ = build(tmp_path, monkeypatch, jev=setup != "jev_off", script=[] if setup == "writer_down" else says(GOOD))
    case_id = await opened(athena)
    await drafted(athena, case_id)
    assert kinds(athena, case_id) == ["ack"] and GOOD not in [d.body for d in desk(athena).sent]


async def test_a_customer_who_already_got_the_acknowledgment_isnt_sent_it_twice(tmp_path, monkeypatch, night):
    athena, _ = build(tmp_path, monkeypatch, jev=False, policy={"auto_acknowledge": True})
    case_id = await opened(athena)
    await drafted(athena, case_id)
    assert kinds(athena, case_id) == ["ack"] and len(desk(athena).sent) == 1


def acknowledgments(athena: Athena, case_id: str) -> list[Draft]:
    """Every acknowledgment ever written on the case, whatever became of it."""
    with athena.db.session() as s:
        return list(s.scalars(select(Draft).where(Draft.case_id == case_id, Draft.kind == "ack").order_by(Draft.created_at)))


def while_the_reply_is_checked(athena: Athena, happens: Any) -> None:
    """Jev can't answer about the holding reply, so the fixed acknowledgment is next; meanwhile `happens`."""

    def down(r: httpx.Request) -> httpx.Response:
        happens()
        return httpx.Response(500, json={"error": "down"})

    athena.jev.transport = httpx.MockTransport(down)


async def test_the_acknowledgment_is_not_written_once_someone_came_on_shift(tmp_path, monkeypatch, night):
    athena, _ = build(tmp_path, monkeypatch, script=says(GOOD))
    while_the_reply_is_checked(athena, lambda: setattr(night, "alone", False))
    case_id = await opened(athena)
    await drafted(athena, case_id)
    assert not night.alone and desk(athena).sent == []
    assert acknowledgments(athena, case_id) == []  # not written only to be refused and withdrawn
    assert meta(athena, case_id)["holding"]["status"] == "none"
    assert [a.detail["sent"] for a in audits(athena, "holding.fallback")] == [False]
    assert [(a.actor, a.detail["reason"]) for a in audits(athena, "holding.ack_skipped")] == [(AUTO, "someone is on shift now")]
    assert audits(athena, "draft.withdrawn") == []


async def test_the_acknowledgment_is_not_written_once_the_case_gets_no_holding_reply(tmp_path, monkeypatch, night):
    athena, _ = build(tmp_path, monkeypatch, script=says(GOOD))
    case: list[str] = []
    while_the_reply_is_checked(athena, lambda: team_replied(athena, case[0]))  # a teammate answers in the helpdesk meanwhile
    case.append(await opened(athena))
    await drafted(athena, case[0])
    assert desk(athena).sent == [] and acknowledgments(athena, case[0]) == []
    assert meta(athena, case[0])["holding"]["status"] == "none"
    assert [a.detail["sent"] for a in audits(athena, "holding.fallback")] == [False]
    assert [a.detail["reason"] for a in audits(athena, "holding.ack_skipped")] == ["a teammate answered"]


async def test_a_product_whose_acknowledgment_waits_for_a_person_gets_no_card_for_it_once_someone_is_on_shift(tmp_path, monkeypatch, night):
    athena, _ = build(tmp_path, monkeypatch, script=says(GOOD), features={"product_levels": True})
    athena.levels.set(athena.products.resolve("FlyWP").id, "draft:ack", 3, actor="lead")
    while_the_reply_is_checked(athena, lambda: setattr(night, "alone", False))
    case_id = await opened(athena)
    await drafted(athena, case_id)
    assert acknowledgments(athena, case_id) == []
    assert not [draft for _, draft in desk(athena).notices if draft and draft["kind"] == "ack"]  # nobody is asked to approve one


async def test_the_acknowledgment_still_goes_when_nothing_changed_meanwhile(tmp_path, monkeypatch, night):
    athena, _ = build(tmp_path, monkeypatch, script=says(GOOD))
    while_the_reply_is_checked(athena, lambda: None)
    case_id = await opened(athena)
    await drafted(athena, case_id)
    [ack] = acknowledgments(athena, case_id)
    assert ack.status == "sent" and ack.meta["stage"] == "held" and [d.kind for d in desk(athena).sent] == ["ack"]
    assert meta(athena, case_id)["holding"]["status"] == "ack" and meta(athena, case_id)["holding"]["draft_id"] == ack.id
    assert [a.detail["sent"] for a in audits(athena, "holding.fallback")] == [True] and audits(athena, "holding.ack_skipped") == []


async def test_a_customer_who_has_the_acknowledgment_gets_nothing_new_whoever_came_on_shift(tmp_path, monkeypatch, night):
    athena, _ = build(tmp_path, monkeypatch, script=says(GOOD), policy={"auto_acknowledge": True})
    case_id = await opened(athena)  # acknowledged as it came in
    [first] = acknowledgments(athena, case_id)
    while_the_reply_is_checked(athena, lambda: setattr(night, "alone", False))
    await drafted(athena, case_id)
    assert [a.id for a in acknowledgments(athena, case_id)] == [first.id] and len(desk(athena).sent) == 1
    assert meta(athena, case_id)["holding"]["status"] == "ack" and meta(athena, case_id)["holding"]["draft_id"] == first.id


def test_the_text_itself_is_checked_for_times_links_and_questions():
    assert code_check(GOOD) == []
    for bad in ("We'll be back within 2 hours with an answer for you.", "Someone will read this tomorrow morning, thank you.",
                "Please see https://example.com/status for more on this.", "Could you send us your login so we can look?", ""):
        assert code_check(bad), bad


async def test_the_guard_refuses_a_holding_reply_nobody_checked_or_that_is_no_longer_wanted(tmp_path, monkeypatch, night):
    athena, _ = build(tmp_path, monkeypatch)
    case_id = await opened(athena)
    unchecked = athena.dispatcher.create_draft(kind="holding", body=GOOD, case_id=case_id, required_level=2)
    with pytest.raises(DispatchError, match="only after its check"):
        await athena.dispatcher.execute(unchecked.id)
    checked = athena.dispatcher.create_draft(kind="holding", body=GOOD, case_id=case_id, required_level=2, meta={"holding_check": {"passed": True}})
    night.alone = False
    with pytest.raises(DispatchError, match="on shift"):
        await athena.dispatcher.execute(checked.id)
    night.alone = True
    team_replied(athena, case_id)
    with pytest.raises(DispatchError, match="answered"):
        await athena.dispatcher.execute(checked.id)
    assert desk(athena).sent == []


async def test_an_unconfirmed_holding_reply_is_never_followed_by_another(tmp_path, monkeypatch, night):
    athena, jev = build(tmp_path, monkeypatch, script=says(GOOD, GOOD), off_hours=OffHoursConfig(one_holding_per_case=True))
    jev.holding = [CLEAN, CLEAN]

    async def lost(d):
        raise DeliveryUnknown("timed out")

    monkeypatch.setattr(desk(athena), "deliver", lost)
    case_id = await opened(athena)
    await drafted(athena, case_id)
    await athena.ingest(message_event("Hello?", key="m2", product="FlyWP"))
    await drafted(athena, case_id)
    with athena.db.session() as s:
        assert len(list(s.scalars(select(Outbound).join(Draft, Draft.id == Outbound.draft_id).where(Draft.kind == "holding")))) == 1


async def test_automated_mail_and_a_product_held_to_l3_get_no_automatic_reply(tmp_path, monkeypatch, night):
    athena, jev = build(tmp_path, monkeypatch, script=says(GOOD), features={"product_levels": True})
    jev.holding = [CLEAN]
    robot = await opened(athena, "Out of office", headers={"Auto-Submitted": "auto-replied"})
    await drafted(athena, robot)
    assert desk(athena).sent == []
    klasio = athena.products.resolve("Klasio")
    athena.levels.set(klasio.id, "draft:holding", 3, actor="lead")
    case_id = await opened(athena, thread="t2", key="k2", product="Klasio")
    await drafted(athena, case_id)
    assert desk(athena).sent == [] and "holding" in kinds(athena, case_id, "pending")  # a person approves it there


# ----- P: L0 to L2 on their own ---------------------------------------------------------------------------------------


@pytest.fixture
def with_github(tmp_path, monkeypatch, night):
    athena, jev = build(tmp_path, monkeypatch, connectors=[ConnectorConfig(type="fake", name="desk"),
                        ConnectorConfig(type="github", name="github", token="fake", repo="wedevs/flywp")])
    filed: list[Any] = []

    async def deliver(d):
        filed.append(d)
        return f"https://github.com/wedevs/flywp/issues/{len(filed)}"

    monkeypatch.setattr(athena.connectors.get("github"), "deliver", deliver)
    athena.filed = filed
    return athena


async def escalate(athena: Athena, case_id: str, title: str, body: str = "Since 06:00.") -> str:
    out = await athena.toolbox.call("escalate_to_engineering", {"case_id": case_id, "title": title, "body": body},
                                    ToolContext(origin="proactive", case_id=case_id))
    assert not out.is_error, out.content
    return out.content


async def test_alone_an_issue_is_filed_once_and_a_second_report_is_linked_to_it(with_github):
    athena = with_github
    first = await opened(athena)
    await escalate(athena, first, "Checkout returns 500 on example.com", "Reported by priya@example.com since 06:00.")
    [issue] = athena.filed
    assert "priya@example.com" not in issue.body and first in issue.body  # no contact details; it links back to the case
    second = await opened(athena, thread="t2", key="k2")
    said = await escalate(athena, second, "Checkout returns 500 on shop.net")
    assert "filed already" in said and len(athena.filed) == 1
    other = await opened(athena, thread="t3", key="k3", product="Klasio")
    await escalate(athena, other, "Checkout returns 500 on example.com")
    assert len(athena.filed) == 2  # another product's own issue
    with athena.db.session() as s:
        assert s.scalars(select(DevIssue.url).where(DevIssue.case_id == second)).all() == ["https://github.com/wedevs/flywp/issues/1"]
    assert {a.actor for a in audits(athena, "dispatch.sent")} == {AUTO}


async def test_covered_an_issue_waits_for_a_person_and_a_level_a_lead_set_wins(with_github, night):
    athena = with_github
    night.alone = False
    case_id = await opened(athena)
    await escalate(athena, case_id, "Checkout returns 500")
    assert athena.filed == [] and kinds(athena, case_id, "pending") == ["dev_issue"]
    night.alone = True
    athena.config.features["product_levels"] = True
    with athena.db.session() as s:
        s.add(ProductActionLevel(product_id=athena.products.resolve("Klasio").id, action="draft:dev_issue", level=3, updated_by="lead"))
    held = await opened(athena, thread="t2", key="k2", product="Klasio")
    await escalate(athena, held, "Backups never finish")
    assert athena.filed == []


async def test_alone_tags_and_notes_run_and_are_logged_and_covered_they_run_without_the_extra_entry(tmp_path, monkeypatch, night):
    athena, _ = build(tmp_path, monkeypatch)
    case_id = await opened(athena)
    ctx = ToolContext(origin="proactive", case_id=case_id)
    await athena.toolbox.call("update_case", {"case_id": case_id, "category": "checkout"}, ctx)
    await athena.toolbox.call("add_note", {"case_id": case_id, "note": "500s since 06:00"}, ctx)
    assert [(a.actor, a.detail["tool"]) for a in audits(athena, "auto.done")] == [(AUTO, "update_case"), (AUTO, "add_note")]
    night.alone = False
    await athena.toolbox.call("add_note", {"case_id": case_id, "note": "seen"}, ctx)
    assert len(audits(athena, "auto.done")) == 2


async def test_alone_the_acknowledgment_doesnt_wait_for_the_sla_clock(tmp_path, monkeypatch, night):
    athena, _ = build(tmp_path, monkeypatch, features={"owner_sla": True}, policy={"auto_acknowledge": True})
    case_id = await opened(athena)
    assert kinds(athena, case_id) == ["ack"]
    night.alone = False
    late = await opened(athena, thread="t2", key="k2")
    assert kinds(athena, late) == []  # covered: the clock decides, as before


async def test_no_customer_message_above_l2_is_ever_lowered(tmp_path, monkeypatch, night):
    athena, _ = build(tmp_path, monkeypatch, off_hours=OffHoursConfig(holding_reply=False))
    product_id = athena.products.resolve("FlyWP").id
    from athena.automation.levels import DRAFT_DEFAULTS

    for kind, level in DRAFT_DEFAULTS.items():
        want = Level.TEMPLATED if kind == "dev_issue" else level
        assert athena.offhours.draft_level(kind, product_id, int(level)) == want
    for kind in ("reply", "info_request", "resolution", "community_reply"):
        case_id = await opened(athena, thread=kind, key=kind)
        assert (await drafted(athena, case_id, kind=kind)).status == "pending"
    assert desk(athena).sent == []


def test_two_reports_of_one_problem_have_one_fingerprint():
    assert fingerprint("Checkout returns 500 on example.com") == fingerprint("On shop.net the checkout returns 500")
    assert fingerprint("Checkout returns 500") != fingerprint("Backups return 500") and fingerprint("500 on 1.2.3") == ""


# ----- I and R: the queue and shift start -----------------------------------------------------------------------------


def cards(athena: Athena) -> list[str]:
    return [t for t, d in desk(athena).notices if t.startswith("Waiting for you")]


async def test_three_cases_overnight_are_three_cards_at_shift_start_in_order_and_never_twice(tmp_path, monkeypatch, night):
    athena, jev = build(tmp_path, monkeypatch, script=says(GOOD, GOOD, GOOD))
    jev.holding = [CLEAN, CLEAN, CLEAN]
    runs: list[Any] = []

    async def refund(i, ctx):
        runs.append(i)
        return "refunded"

    athena.toolbox.register(Tool("refund_order", "Refund (test).", schema({"order": {"type": "string"}}, ["order"]), refund, Level.PRIVILEGED, "other"))
    old, new, money = [await opened(athena, f"Problem {n}", thread=n, key=n) for n in ("old", "new", "money")]
    await drafted(athena, old)
    await drafted(athena, new)
    out = await athena.toolbox.call("refund_order", {"order": "A-1"}, ToolContext(origin="proactive", case_id=money))
    assert runs == [] and out.queued_draft  # alone: prepared, queued, never run
    await athena.offhours.tick()
    assert cards(athena) == []  # still nobody there
    night.alone = False
    assert (await athena.offhours.tick())["cards"] == 3
    got = cards(athena)
    assert ["Problem money" in got[0], "Problem old" in got[1], "Problem new" in got[2]] == [True, True, True]
    assert all(f"Holding reply sent: {GOOD}" in c for c in got) and "(L4)" in got[0]
    assert (await athena.offhours.tick())["cards"] == 0 and len(cards(athena)) == 3
    d = athena.dispatcher.get(out.queued_draft)
    with pytest.raises(DispatchError, match="may not approve L4"):
        await athena.dispatcher.approve(d.id, "agent", revision=d.revision, content_hash=d.content_hash)
    await athena.dispatcher.approve(d.id, "lead", revision=d.revision, content_hash=d.content_hash)
    await athena.dispatcher.execute(d.id, actor="lead")
    assert runs == [{"order": "A-1"}]  # once
    await athena.offhours.tick()
    assert {r.case_id for r in queue.pending(athena)} == {old, new}  # the decided one left the queue


async def test_the_overnight_block_counts_what_happened(tmp_path, monkeypatch, night):
    athena, jev = build(tmp_path, monkeypatch, script=says(GOOD), policy={"auto_acknowledge": True})
    jev.holding = [CLEAN]
    case_id = await opened(athena)
    await athena.toolbox.call("add_note", {"case_id": case_id, "note": "x"}, ToolContext(origin="proactive", case_id=case_id))
    await drafted(athena, case_id)
    block = morning(athena, athena.identity.get("lead"))["overnight"]
    assert {k: block[k] for k in ("handled", "holding", "waiting", "pages")} == {"handled": 2, "holding": 1, "waiting": 1, "pages": 0}
    assert "1 holding replies sent · 1 waiting for you" in daily_briefing(athena)
    athena.config.features["off_hours"] = False
    assert morning(athena, athena.identity.get("lead"))["overnight"] is None and "holding replies" not in daily_briefing(athena)


async def test_the_queue_is_late_only_while_somebody_is_there_to_work_it(tmp_path, monkeypatch, night):
    athena, _ = build(tmp_path, monkeypatch, jev=False, features={"observability": True}, off_hours=OffHoursConfig(holding_reply=False))
    await drafted(athena, await opened(athena))
    later = now() + timedelta(days=2)
    assert (await observability.tick(athena, later))["raised"] == 0  # nobody on shift: it waits on purpose
    night.alone = False
    assert (await observability.tick(athena, later))["raised"] == 1


# ----- K: the callback ------------------------------------------------------------------------------------------------


async def held(tmp_path, monkeypatch, *callback: Any, **over: Any) -> tuple[Athena, Jev, str, Draft]:
    athena, jev = build(tmp_path, monkeypatch, script=says(GOOD), **over)
    jev.holding, jev.callback = [CLEAN], list(callback)
    case_id = await opened(athena)
    return athena, jev, case_id, await drafted(athena, case_id)


async def test_a_chasing_customer_moves_up_keeps_the_draft_and_gets_no_second_holding_reply(tmp_path, monkeypatch, night):
    athena, _, case_id, draft = await held(tmp_path, monkeypatch, CHASING)
    await athena.ingest(message_event("Any update?", key="m2", product="FlyWP"))
    now_ = athena.dispatcher.get(draft.id)
    assert (now_.status, now_.revision, now_.content_hash) == ("pending", draft.revision, draft.content_hash)
    [row] = queue.pending(athena)
    whats = [i["what"] for i in trace.build(athena, case_id)["items"]]
    for step in ("Queued for the next shift", "Holding reply sent (holding=true)", "The customer wrote again: chasing"):
        assert step in whats, step
    assert row.priority == 10 and "chasing" in row.reason and kinds(athena, case_id) == ["holding"]
    with athena.db.session() as s:
        case = s.get(Case, case_id)
        assert not case.needs_attention and case.meta["awaiting_approval"]
        assert local_verdict(s, s.get(Draft, draft.id), case) is None  # the waiting-approval check keeps it too
    await athena.offhours.tick()
    assert len(queue.pending(athena)) == 1
    await athena.dispatcher.approve(draft.id, "agent", revision=draft.revision, content_hash=draft.content_hash)
    assert desk(athena).sent[-1].body == "The real answer."


async def test_new_information_withdraws_the_draft_and_the_case_is_worked_again(tmp_path, monkeypatch, night):
    athena, _, case_id, draft = await held(tmp_path, monkeypatch, NEWS)
    await athena.ingest(message_event("It only fails with coupons", key="m2", product="FlyWP"))
    assert athena.dispatcher.get(draft.id).status == "superseded" and queue.pending(athena) == []
    with athena.db.session() as s:
        assert s.get(Case, case_id).needs_attention
    newer = await drafted(athena, case_id, "About coupons: ...")
    assert [r.draft_id for r in queue.pending(athena)] == [newer.id] and kinds(athena, case_id) == ["holding"]


async def test_a_risk_calls_a_person_and_without_a_pager_tells_the_team(tmp_path, monkeypatch, night):
    athena, _, case_id, draft = await held(tmp_path, monkeypatch, RISK)
    await athena.ingest(message_event("My customers' data is public now", key="m2", product="FlyWP"))
    assert any("security or legal risk" in t for t, _ in desk(athena).notices)
    assert athena.dispatcher.get(draft.id).status == "superseded"

    athena, _, case_id, draft = await held(tmp_path / "b", monkeypatch, RISK, features={"pager": True})
    paged: list[Any] = []

    async def page(case_id, reason, **kw):
        paged.append((case_id, kw["actor"]))

    monkeypatch.setattr(athena.pager, "page", page)
    await athena.ingest(message_event("My customers' data is public now", key="m2", product="FlyWP"))
    assert paged == [(case_id, AUTO)]


async def test_without_an_answer_from_jev_a_new_message_is_new_information(tmp_path, monkeypatch, night):
    athena, _, case_id, draft = await held(tmp_path, monkeypatch)
    await athena.ingest(message_event("Any update?", key="m2", product="FlyWP"))
    assert athena.dispatcher.get(draft.id).status == "superseded" and meta(athena, case_id)["callback"]["kind"] == "new_information"
    unsure = {"callback": {"chasing": 0.6, "new_information": 0.3, "risk": 0.1}}
    athena, _, case_id, draft = await held(tmp_path / "b", monkeypatch, unsure)
    await athena.ingest(message_event("Any update? It is a big shop", key="m2", product="FlyWP"))
    assert athena.dispatcher.get(draft.id).status == "superseded"


async def test_a_case_nobody_held_or_queued_isnt_judged(tmp_path, monkeypatch, night):
    athena, jev = build(tmp_path, monkeypatch)
    await opened(athena)
    await athena.ingest(message_event("More", key="m2", product="FlyWP"))
    assert jev.asked == []


async def test_nothing_athena_does_alone_closes_a_case(tmp_path, monkeypatch, night):
    athena, jev, case_id, _ = await held(tmp_path, monkeypatch, CHASING, NEWS, RISK)
    for i, text in enumerate(("Any update?", "New detail", "We were hacked")):
        await athena.ingest(message_event(text, key=f"n{i}", product="FlyWP"))
        await athena.offhours.tick()
    with athena.db.session() as s:
        assert s.get(Case, case_id).status != "closed"
        assert not [a for a in s.scalars(select(AuditEvent).where(AuditEvent.case_id == case_id)) if a.action == "case.closed"]
    assert kinds(athena, case_id) == ["holding"]
