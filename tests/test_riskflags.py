"""VIP and risk flags: raised from records and by the model, routed to a person, and never changing what's sent."""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena.config import ConnectorConfig
from athena.connectors.base import Connector, Delivery, register
from athena.db import AuditEvent, Case, Customer, Draft, Message, now
from athena.db_feedback import CsatResponse
from athena.db_flags import CaseFlag
from athena.identity import CLI
from athena.runtime import Athena
from athena.tooling import ToolContext
from athena.tools import case_snapshot
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event


@register
class FlagsDesk(Connector):
    type = "flags_desk"
    capabilities = frozenset({"deliver", "notify"})

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.sent: list[Delivery] = []
        self.notices: list[dict[str, Any]] = []

    async def deliver(self, d: Delivery) -> str:
        self.sent.append(d)
        return f"ref-{len(self.sent)}"

    async def notify(self, text: str, *, draft: dict[str, Any] | None = None, case: dict[str, Any] | None = None,
                     kind: str | None = None) -> None:
        self.notices.append({"text": text, "case": case, "kind": kind})


def build(tmp_path: Any, *, on: bool = True, **risk: Any) -> tuple[Athena, FlagsDesk]:
    cfg = make_config(tmp_path, products=["Klasio"], features={"risk_flags": on},
                      connectors=[ConnectorConfig(type="flags_desk", name="desk")])
    for k, v in risk.items():
        setattr(cfg.risk_flags, k, v)
    athena = Athena(cfg, client=FakeClient([]))
    return athena, athena.connectors.get("desk")  # type: ignore[return-value]


def flags(athena: Athena, case_id: str) -> dict[str, CaseFlag]:
    return {f.type: f for f in athena.riskflags.active(case_id)}


async def test_off_without_its_flag(tmp_path):
    athena, desk = build(tmp_path, on=False)
    case_id = (await athena.ingest(message_event(body="I want a refund now", product="Klasio"))).case_id
    assert await athena.riskflags.tick() is None
    assert "flag_case" not in athena.toolbox.tools and "flags" not in case_snapshot(athena, case_id)


async def test_refund_language_raises_a_routed_flag_once(tmp_path):
    athena, desk = build(tmp_path)
    case_id = (await athena.ingest(message_event(body="This is broken again. I want a refund for this month.", product="Klasio"))).case_id
    stats = await athena.riskflags.tick()
    assert stats["phrases"] == 1
    refund = flags(athena, case_id)["refund"]
    assert refund.source == "rule" and "refund for this month" in refund.evidence[0] and refund.routed_to == "lead"
    [notice] = [n for n in desk.notices if n["kind"] == "risk_flag"]
    assert "Refund flag" in notice["text"] and "For lead" in notice["text"] and "approved L4 action" in notice["text"]
    assert notice["case"]["id"] == case_id
    with athena.db.session() as s:
        case = s.get(Case, case_id)
        note = s.scalars(select(Message).where(Message.case_id == case_id, Message.author == "riskflags")).one()
    # Outside the product's hours the note names the same person as "lead (on call)"; this test is about the routing.
    assert case.needs_attention and re.search(r"Draft a reply for lead( \(on call\))? to approve", note.body)

    await athena.ingest(message_event(body="Still waiting on that refund.", key="m2", product="Klasio"))
    await athena.riskflags.tick()
    assert len([n for n in desk.notices if n["kind"] == "risk_flag"]) == 1  # already up: evidence added, nobody re-pinged
    assert len(flags(athena, case_id)["refund"].evidence) == 2


async def test_flags_never_change_what_is_sent(tmp_path):
    """The auto-acknowledgment and every draft's level are the same with or without a flag."""
    plain, plain_desk = build(tmp_path / "plain", on=False)
    flagged, flagged_desk = build(tmp_path / "flagged")
    body = "My lawyer will hear about this. I'm switching to another provider and want a refund."
    for athena in (plain, flagged):
        athena.config.policy.auto_acknowledge = True
        case_id = (await athena.ingest(message_event(body=body, product="Klasio"))).case_id
        await athena.riskflags.tick()
        athena.dispatcher.create_draft(kind="reply", body="We're on it.", case_id=case_id)
    assert set(flags(flagged, case_id)) == {"legal", "refund", "at_risk"}
    def sent(desk: FlagsDesk) -> list[tuple[str, str]]:
        return [(d.kind, re.sub(r"case_[0-9a-f]+", "case_x", d.body)) for d in desk.sent]

    assert sent(plain_desk) == sent(flagged_desk) and sent(flagged_desk)[0][0] == "ack"  # the same automatic acknowledgment
    for athena in (plain, flagged):
        with athena.db.session() as s:
            assert [(d.kind, d.required_level, d.status) for d in s.scalars(select(Draft).where(Draft.kind == "reply"))] == [("reply", 3, "pending")]


async def test_a_flag_raises_severity_but_never_lowers_it(tmp_path):
    athena, desk = build(tmp_path)
    a = (await athena.ingest(message_event(body="Expect to hear from my attorney.", product="Klasio"))).case_id
    b = (await athena.ingest(message_event(body="Talking to my attorney now.", thread="t2", key="m2", product="Klasio"))).case_id
    with athena.db.session() as s:
        s.get(Case, b).severity = "sev1"
    await athena.riskflags.tick()
    with athena.db.session() as s:
        assert s.get(Case, a).severity == "sev2" and s.get(Case, b).severity == "sev1"


async def test_vip_from_the_list_and_from_a_person(tmp_path):
    athena, desk = build(tmp_path, vip_domains=["bigco.com"])
    ev = message_event(body="Quick question about exports", product="Klasio")
    ev.payload["customer"] = {"name": "Ana", "email": "ana@bigco.com"}
    case_id = (await athena.ingest(ev)).case_id
    await athena.riskflags.tick()
    assert flags(athena, case_id)["vip"].source == "rule"

    other = (await athena.ingest(message_event(body="Hello", thread="t9", key="m9", product="Klasio"))).case_id
    with athena.db.session() as s:
        customer_id = s.get(Case, other).customer_id
    with TestClient(create_app(athena, run_loop=False)) as client:
        r = client.post(f"/api/flags/customers/{customer_id}/vip", json={"vip": True, "note": "Lifetime deal, tier 3"},
                        auth=("lead", "lead-token"))
        assert r.status_code == 200 and r.json()["vip"] and r.json()["badges"] == ["vip"]
    assert flags(athena, other)["vip"].source == "person"


def test_vip_needs_a_visible_case_and_hides_other_teams_flags(tmp_path, monkeypatch):
    import asyncio

    from argon2 import PasswordHasher

    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    cfg = make_config(tmp_path, products=["Klasio", "Dokan"], features={"risk_flags": True, "accounts": True, "team_scope": True},
                      connectors=[ConnectorConfig(type="flags_desk", name="desk")])
    athena = Athena(cfg, client=FakeClient([]))
    athena.accounts.hasher = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
    pw = "correct horse battery staple"
    for email, role in (("kim@example.com", "engineer"), ("sam@example.com", "engineer"), ("vic@example.com", "viewer")):
        user, temp = athena.accounts.create(email=email, role=role, by=CLI)
        athena.accounts.change_password(user.id, temp, pw)
    products = {p.slug: p.id for p in athena.products.all()}
    for name, member, slug in (("Klasio squad", "kim", "klasio"), ("Dokan crew", "sam", "dokan")):
        team = athena.access.create_team(name, by=CLI)
        athena.access.set_members(team.id, [member], by=CLI)
        athena.access.set_products(team.id, [products[slug]], by=CLI)
    # Priya writes about Dokan twice; her Dokan case carries a flag only the Dokan crew may see.
    dokan = asyncio.run(athena.ingest(message_event(body="Dokan vendor page 500", product="Dokan"))).case_id
    asyncio.run(athena.riskflags.raise_flag(dokan, "at_risk", reason="Mentioned a competitor", evidence=["call"], source="person",
                                            actor="sam"))
    with athena.db.session() as s:
        customer_id = s.get(Case, dokan).customer_id

    def client(who: str) -> TestClient:
        c = TestClient(create_app(athena, run_loop=False))
        c.__enter__()
        assert c.post("/api/auth/login", json={"email": f"{who}@example.com", "password": pw}).status_code == 200
        return c

    kim, vic = client("kim"), client("vic")
    # Kim (Klasio only) can't see any of Priya's cases: Priya is "unknown" to her, and nothing changes.
    assert kim.post(f"/api/flags/customers/{customer_id}/vip", json={"vip": True}).status_code == 404
    with athena.db.session() as s:
        assert not (s.get(Customer, customer_id).meta or {}).get("vip")
    # A Viewer sees the case but doesn't work cases.
    assert vic.post(f"/api/flags/customers/{customer_id}/vip", json={"vip": True}).status_code == 403
    # Once Priya also has a Klasio case, Kim may mark her VIP, and the answer still hides the Dokan case's flags.
    klasio = asyncio.run(athena.ingest(message_event(body="Klasio quiz broke", thread="t2", key="m2", product="Klasio"))).case_id
    r = kim.post(f"/api/flags/customers/{customer_id}/vip", json={"vip": True})
    assert r.status_code == 200 and r.json()["vip"]
    assert {f["case_id"] for f in r.json()["flags"]} == {klasio}
    kim.__exit__(None, None, None)
    vic.__exit__(None, None, None)


async def test_vip_flag_goes_to_on_call_outside_hours(tmp_path, monkeypatch):
    import athena.ownership as ownership

    athena, desk = build(tmp_path, vip_emails=["priya@example.com"])
    monkeypatch.setattr(ownership, "in_working_hours", lambda athena, person: False)
    monkeypatch.setattr(ownership, "on_call", lambda athena, product_id: athena.identity.get("cto"))
    case_id = (await athena.ingest(message_event(body="Site is down", product="Klasio"))).case_id
    await athena.riskflags.tick()
    vip = flags(athena, case_id)["vip"]
    assert vip.routed_to == "cto"
    [notice] = [n for n in desk.notices if n["kind"] == "risk_flag"]
    assert "For cto (on call)" in notice["text"]


async def test_waits_reopens_and_low_scores_mean_at_risk(tmp_path):
    athena, desk = build(tmp_path, long_wait_hours=8, reopen_threshold=2)
    waiting = (await athena.ingest(message_event(body="Any update?", product="Klasio"))).case_id
    answered = (await athena.ingest(message_event(body="Any update?", thread="a", key="a0", product="Klasio"))).case_id
    reply = athena.dispatcher.create_draft(kind="reply", body="Fixed: the cache is purged.", case_id=answered)
    await athena.dispatcher.approve(reply.id, "agent", revision=reply.revision, content_hash=reply.content_hash)
    await athena.riskflags.tick(now() + timedelta(hours=9))
    assert "waited 9h" in flags(athena, waiting)["at_risk"].reason  # the automatic acknowledgment isn't an answer
    assert "at_risk" not in flags(athena, answered)

    reopened = (await athena.ingest(message_event(body="Hi", thread="r", key="r0", product="Klasio"))).case_id
    with athena.db.session() as s:
        s.add_all([AuditEvent(org_id="test", case_id=reopened, actor="desk", action="case.reopened") for _ in range(2)])
    rated = (await athena.ingest(message_event(body="Hi", thread="c", key="c0", product="Klasio"))).case_id
    with athena.db.session() as s:
        s.add(CsatResponse(org_id="test", case_id=rated, token="tok", score=1, answered_at=now()))
    await athena.riskflags.tick()
    assert "reopened 2 times" in flags(athena, reopened)["at_risk"].reason
    assert "rated their case 1/5" in flags(athena, rated)["at_risk"].reason


def team_reply(thread: str = "t1", key: str = "reply-1") -> Any:
    from athena.events import InboundEvent

    return InboundEvent(event_type="case.reply.sent", source="desk", idempotency_key=key,
                        payload={"thread_ref": thread, "external_message_id": key, "at": now().isoformat(), "by": {"name": "Sam"}})


async def test_the_long_wait_rule_follows_the_waiting_clock(tmp_path):
    athena, desk = build(tmp_path, long_wait_hours=8)
    waiting = (await athena.ingest(message_event(body="Any update?", product="Klasio"))).case_id
    replied = (await athena.ingest(message_event(body="Any update?", thread="h", key="h0", product="Klasio"))).case_id
    on_them = (await athena.ingest(message_event(body="Any update?", thread="p", key="p0", product="Klasio"))).case_id
    await athena.ingest(team_reply(thread="h"))  # a teammate answered in the helpdesk, not through Athena
    with athena.db.session() as s:
        s.get(Case, on_them).status = "awaiting_customer"
        s.get(Case, waiting).waiting_since = now() - timedelta(hours=2)  # the clock, not the last message, sets the hours
        before = s.get(Case, waiting).last_activity_at
    stats = await athena.riskflags.tick(now() + timedelta(hours=9))
    assert stats["waits"] == 1
    flag = flags(athena, waiting)["at_risk"]
    assert flag.reason == "The customer has waited 11h for our reply." and flag.source == "rule"
    assert "at_risk" not in flags(athena, replied) and "at_risk" not in flags(athena, on_them)
    with athena.db.session() as s:
        case = s.get(Case, waiting)
        assert case.last_activity_at == before and case.needs_attention  # a long wait isn't new activity on the case


async def test_a_long_wait_flag_clears_when_someone_replies_in_the_helpdesk(tmp_path):
    athena, desk = build(tmp_path, long_wait_hours=8)
    case_id = (await athena.ingest(message_event(body="Any update?", product="Klasio"))).case_id
    await athena.riskflags.tick(now() + timedelta(hours=9))
    flag_id = flags(athena, case_id)["at_risk"].id

    await athena.ingest(team_reply())
    await athena.riskflags.tick(now() + timedelta(hours=10))
    assert "at_risk" not in flags(athena, case_id)
    with athena.db.session() as s:
        flag = s.get(CaseFlag, flag_id)
        audit = s.scalars(select(AuditEvent).where(AuditEvent.action == "flag.cleared", AuditEvent.case_id == case_id)).one()
    assert flag.cleared_by == "riskflags" and flag.cleared_at is not None
    assert audit.actor == "riskflags" and audit.detail["note"] == "the customer is no longer waiting"
    assert len([n for n in desk.notices if n["kind"] == "risk_flag"]) == 1  # the clearing itself is quiet

    # The customer writes back and waits again: the same flag comes back up.
    await athena.ingest(message_event(body="That didn't work.", key="m2", product="Klasio"))
    assert (await athena.riskflags.tick(now() + timedelta(hours=9)))["waits"] == 1
    assert flags(athena, case_id)["at_risk"].id == flag_id


async def test_a_persons_at_risk_flag_is_not_cleared_by_the_wait_ending(tmp_path):
    athena, desk = build(tmp_path, long_wait_hours=8)
    case_id = (await athena.ingest(message_event(body="Any update?", product="Klasio"))).case_id
    await athena.riskflags.raise_flag(case_id, "at_risk", reason="Mentioned a competitor on a call", evidence=["call notes"],
                                      source="person", actor="lead")
    await athena.ingest(team_reply())
    await athena.riskflags.tick(now() + timedelta(hours=9))
    assert flags(athena, case_id)["at_risk"].source == "person"


async def test_many_long_waits_send_one_notice(tmp_path):
    athena, desk = build(tmp_path, long_wait_hours=8)
    for i in range(10):
        await athena.ingest(message_event(body="Any update?", thread=f"w{i}", key=f"w{i}", product="Klasio"))
    stats = await athena.riskflags.tick(now() + timedelta(hours=9))
    assert stats["waits"] == 10
    [notice] = [n for n in desk.notices if n["kind"] == "risk_flag"]
    assert notice["text"] == "10 ticket(s) have waited more than 8h for a reply." and notice.get("case") is None
    await athena.riskflags.tick(now() + timedelta(hours=10))  # still waiting, already flagged: nothing new to say
    assert len([n for n in desk.notices if n["kind"] == "risk_flag"]) == 1


def a_waiting_draft(athena: Athena, case_id: str) -> Draft:
    """A reply that waits for approval, with the ticket off the queue, as the run that wrote it leaves it."""
    draft = athena.dispatcher.create_draft(kind="reply", body="Yes: the fix went live this morning.", case_id=case_id)
    with athena.db.session() as s:
        s.get(Case, case_id).needs_attention = False
    return draft


def flag_note(athena: Athena, case_id: str) -> tuple[bool, str]:
    """(whether the ticket is on the queue, the flag's own note on it)."""
    with athena.db.session() as s:
        note = s.scalars(select(Message).where(Message.case_id == case_id, Message.author == "riskflags")).one()
        return bool(s.get(Case, case_id).needs_attention), note.body


async def test_a_long_wait_flag_does_not_ask_for_a_draft_that_already_waits(tmp_path):
    athena, desk = build(tmp_path, long_wait_hours=8)
    case_id = (await athena.ingest(message_event(body="Any update?", product="Klasio"))).case_id
    draft = a_waiting_draft(athena, case_id)
    stats = await athena.riskflags.tick(now() + timedelta(hours=9))
    flag = flags(athena, case_id)["at_risk"]
    assert stats["waits"] == 1 and "waited 9h" in flag.reason and flag.routed_to == "lead"  # the flag itself is as before
    queued, note = flag_note(athena, case_id)
    assert not queued  # nothing for a run to pick up: the draft needs its reviewer
    assert "Draft a reply" not in note and note.endswith("A draft already waits for approval.")
    assert "Flag: At risk." in note and "Next step: " in note  # the rest of the note is unchanged
    assert athena.dispatcher.get(draft.id).status == "pending"


async def test_a_long_wait_flag_still_asks_for_a_draft_when_the_customer_wrote_after_the_last_one(tmp_path):
    athena, desk = build(tmp_path, long_wait_hours=8)
    case_id = (await athena.ingest(message_event(body="Any update?", product="Klasio"))).case_id
    a_waiting_draft(athena, case_id)
    with athena.db.session() as s:  # the draft answers an earlier message
        s.get(Case, case_id).last_inbound_at = now() + timedelta(minutes=5)
    await athena.riskflags.tick(now() + timedelta(hours=9))
    queued, note = flag_note(athena, case_id)
    assert queued and re.search(r"Draft a reply for lead( \(on call\))? to approve\.$", note)


async def test_another_flag_on_a_ticket_whose_draft_waits_still_asks_for_a_draft(tmp_path):
    athena, desk = build(tmp_path)
    case_id = (await athena.ingest(message_event(body="This is broken again. I want a refund for this month.", product="Klasio"))).case_id
    a_waiting_draft(athena, case_id)
    await athena.riskflags.tick()
    assert flags(athena, case_id)["refund"].source == "rule"
    queued, note = flag_note(athena, case_id)
    assert queued and re.search(r"Draft a reply for lead( \(on call\))? to approve\.$", note)


async def test_the_model_flags_anger_with_evidence(tmp_path):
    athena, desk = build(tmp_path)
    case_id = (await athena.ingest(message_event(body="THIS IS THE THIRD TIME. Unacceptable.", product="Klasio"))).case_id
    ctx = ToolContext(origin="proactive", case_id=case_id)
    out = await athena.toolbox.call("flag_case", {"case_id": case_id, "type": "angry", "reason": "Repeated failure, shouting",
                                                  "evidence": ["THIS IS THE THIRD TIME. Unacceptable."]}, ctx)
    assert not out.is_error and "Flagged Angry" in out.content
    assert flags(athena, case_id)["angry"].source == "model"
    empty = await athena.toolbox.call("flag_case", {"case_id": case_id, "type": "vip", "reason": "big", "evidence": []}, ctx)
    assert empty.is_error and "needs evidence" in empty.content
    snap = case_snapshot(athena, case_id)
    assert [f["type"] for f in snap["flags"]] == ["angry"]


def test_api_and_badges(tmp_path):
    import asyncio

    athena, desk = build(tmp_path)
    case_id = asyncio.run(athena.ingest(message_event(body="Hello", product="Klasio"))).case_id
    auth = ("agent", "agent-token")
    with TestClient(create_app(athena, run_loop=False)) as client:
        assert client.post(f"/api/flags/cases/{case_id}", json={"type": "nope", "reason": "x"}, auth=auth).status_code == 400
        raised = client.post(f"/api/flags/cases/{case_id}", json={"type": "at_risk", "reason": "Mentioned a competitor on a call"},
                             auth=auth).json()
        assert raised["created"] and raised["source"] == "person"
        assert [f["type"] for f in client.get("/api/flags", auth=auth).json()] == ["at_risk"]
        page = client.get(f"/cases/{case_id}", auth=auth)
        assert 'class="chip flag at_risk"' in page.text and "At risk" in page.text
        with athena.db.session() as s:
            customer_id = s.scalars(select(Customer)).one().id
        assert client.get(f"/api/flags/customers/{customer_id}", auth=auth).json()["badges"] == ["at_risk"]
        cleared = client.post(f"/api/flags/{raised['id']}/clear", json={"note": "Spoke to them; staying"}, auth=auth).json()
        assert cleared["cleared_by"] == "agent"
        assert client.get("/api/flags", auth=auth).json() == []
        assert client.get("/api/flags").status_code == 401


@pytest.mark.parametrize("text, expected", [
    ("Can I get my money back?", {"refund"}), ("Please cancel my subscription", {"cancel"}),
    ("We're switching to another tool", {"churn"}), ("I'll post this on Twitter", {"public"}),
    ("My lawyer says otherwise", {"legal"}), ("How do I export my data?", set()),
    # Leaving, or taking it public, flags; the same words in ordinary support talk and signatures don't.
    ("I'm switching to another plugin", {"churn"}), ("I will post this on Twitter", {"public"}),
    ("We are considering switching to a different provider", {"churn"}), ("I'll leave a review on Trustpilot", {"public"}),
    ("I switched to the Pro plan", set()), ("Follow us on Twitter | G2 leader 2026", set()),
    ("Can I switch to the staging site first?", set()), ("Thanks! Rated 4.8 on Capterra and Product Hunt", set()),
    ("We moved from reddit ads to email", set()),
])
def test_signal_phrases(text, expected):
    from athena.signals import detect

    assert set(detect(text)) == expected


async def test_the_migration_clears_old_long_wait_flags_once(tmp_path):
    import importlib

    athena, desk = build(tmp_path)
    case_id = (await athena.ingest(message_event(body="Any update?", product="Klasio"))).case_id
    other = (await athena.ingest(message_event(body="Any update?", thread="o", key="o0", product="Klasio"))).case_id
    with athena.db.session() as s:
        s.add_all([CaseFlag(org_id="test", case_id=case_id, type="at_risk", reason="The customer has waited 300h for our reply.",
                            evidence=["x"], source="rule"),
                   CaseFlag(org_id="test", case_id=case_id, type="refund", reason="The customer mentions a refund.",
                            evidence=["x"], source="rule"),
                   CaseFlag(org_id="test", case_id=other, type="at_risk", reason="Mentioned a competitor on a call",
                            evidence=["x"], source="person")])
    migration = importlib.import_module("athena.migrations.1203_clear_stale_wait_flags")
    migration.upgrade(athena.db.engine)
    migration.upgrade(athena.db.engine)  # safe to run twice
    with athena.db.session() as s:
        cleared = {(f.case_id, f.type): f.cleared_by for f in s.scalars(select(CaseFlag))}
    assert cleared == {(case_id, "at_risk"): "migration:1203", (case_id, "refund"): None, (other, "at_risk"): None}


async def test_a_cleared_at_risk_flag_comes_back_only_on_new_reopens_or_scores(tmp_path):
    athena, _ = build(tmp_path, reopen_threshold=2)
    reopened = (await athena.ingest(message_event(body="Hi", thread="r", key="r0", product="Klasio"))).case_id
    rated = (await athena.ingest(message_event(body="Hi", thread="c", key="c0", product="Klasio"))).case_id
    with athena.db.session() as s:
        s.add_all([AuditEvent(org_id="test", case_id=reopened, actor="desk", action="case.reopened") for _ in range(2)])
        s.add(CsatResponse(org_id="test", case_id=rated, token="tok", score=1, answered_at=now()))
    await athena.riskflags.tick()
    for case_id in (reopened, rated):
        athena.riskflags.clear(flags(athena, case_id)["at_risk"].id, actor="agent")
    await athena.riskflags.tick()
    assert "at_risk" not in flags(athena, reopened) and "at_risk" not in flags(athena, rated)  # the same old evidence
    later = now() + timedelta(seconds=5)
    with athena.db.session() as s:
        s.add(AuditEvent(org_id="test", case_id=reopened, actor="desk", action="case.reopened", created_at=later))
        s.get(CsatResponse, s.scalars(select(CsatResponse.id).where(CsatResponse.case_id == rated)).one()).answered_at = later
    await athena.riskflags.tick()
    assert "reopened 3 times" in flags(athena, reopened)["at_risk"].reason and "at_risk" in flags(athena, rated)


async def test_the_wait_flag_migration_stamps_the_clear_in_utc(tmp_path):
    import importlib

    athena, _ = build(tmp_path)
    case_id = (await athena.ingest(message_event(body="Any update?", product="Klasio"))).case_id
    with athena.db.session() as s:
        s.add(CaseFlag(org_id="test", case_id=case_id, type="at_risk", reason="The customer has waited 300h for our reply.",
                       evidence=["x"], source="rule"))
    before = now()
    importlib.import_module("athena.migrations.1203_clear_stale_wait_flags").upgrade(athena.db.engine)
    with athena.db.session() as s:
        flag = s.scalars(select(CaseFlag).where(CaseFlag.case_id == case_id)).one()
    assert before - timedelta(seconds=1) <= flag.cleared_at <= now() + timedelta(seconds=1)


async def test_reopens_raise_the_flag_after_athena_took_down_its_own_wait_flag(tmp_path):
    athena, _ = build(tmp_path, reopen_threshold=2, long_wait_hours=8)
    case_id = (await athena.ingest(message_event(body="Hi", thread="r", key="r0", product="Klasio"))).case_id
    earlier = now() - timedelta(hours=1)
    with athena.db.session() as s:
        s.add(CaseFlag(org_id="test", case_id=case_id, type="at_risk", reason="The customer has waited 9h for our reply.",
                       evidence=["x"], source="rule"))
        s.add_all([AuditEvent(org_id="test", case_id=case_id, actor="desk", action="case.reopened", created_at=earlier)
                   for _ in range(2)])
        s.get(Case, case_id).waiting_since = None  # someone replied: the wait flag comes down on this tick
    await athena.riskflags.tick()
    assert "reopened 2 times" in flags(athena, case_id)["at_risk"].reason


async def test_a_persons_clear_of_a_reopens_flag_survives_a_wait_cycle(tmp_path):
    athena, _ = build(tmp_path, reopen_threshold=2, long_wait_hours=8)
    case_id = (await athena.ingest(message_event(body="Hi", thread="r", key="r0", product="Klasio"))).case_id
    earlier = now() - timedelta(hours=3)
    with athena.db.session() as s:
        s.add_all([AuditEvent(org_id="test", case_id=case_id, actor="desk", action="case.reopened", created_at=earlier)
                   for _ in range(2)])
        s.get(Case, case_id).waiting_since = None
    await athena.riskflags.tick()
    flag = flags(athena, case_id)["at_risk"]
    athena.riskflags.clear(flag.id, actor="ada", note="handled, the customer is fine")
    # The customer then waits 9h: the wait rule raises the same at_risk row again ...
    with athena.db.session() as s:
        s.get(Case, case_id).waiting_since = now() - timedelta(hours=9)
    await athena.riskflags.tick()
    assert flags(athena, case_id)["at_risk"].reason.startswith("The customer has waited")
    # ... a teammate replies and the wait rule takes its flag down. Ada's clear still holds against the same old reopens.
    with athena.db.session() as s:
        s.get(Case, case_id).waiting_since = None
    await athena.riskflags.tick()
    assert "at_risk" not in flags(athena, case_id)
    # A new reopen is new evidence and raises it again.
    with athena.db.session() as s:
        s.add(AuditEvent(org_id="test", case_id=case_id, actor="desk", action="case.reopened", created_at=now()))
    await athena.riskflags.tick()
    assert "reopened 3 times" in flags(athena, case_id)["at_risk"].reason
