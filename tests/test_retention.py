"""Settings → Data & retention: keep periods per source, applied once a day, and deleting one customer's data
(audit finding: personal data had no retention rule)."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from athena import rework
from athena.accounts import AccountError
from athena.closing import close as close_case
from athena.db import KV, AgentRun, Approval, AuditEvent, Case, Customer, Draft, Event, Knowledge, Message, now
from athena.retention import Retention, email_ref
from athena.runtime import Athena
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event

ADMIN = ("cto", "cto-token")


@pytest.fixture
def athena(tmp_path) -> Athena:
    a = Athena(make_config(tmp_path), client=FakeClient([]))
    a.config.reviewer("cto").role = "admin"  # without accounts, roles come from athena.yaml
    return a


def case_for(athena: Athena, email: str, thread: str, key: str, body: str = "Help me") -> str:
    ev = message_event(body=body, thread=thread, key=key, customer={"name": "Priya Raman", "email": email})
    return asyncio.run(athena.ingest(ev)).case_id


def close(athena: Athena, case_id: str, days_ago: int) -> None:
    with athena.db.session() as s:
        c = s.get(Case, case_id)
        close_case(c, actor="helpdesk:test", identity=None, at=now() - timedelta(days=days_ago))


def count(athena: Athena, model, *where) -> int:
    with athena.db.session() as s:
        return s.scalar(select(func.count()).select_from(model).where(*where)) or 0


def test_nothing_is_deleted_until_a_period_is_set(athena):
    r = Retention(athena)
    assert r.periods() == {"closed_cases": None, "events": None, "agent_runs": None}
    old = case_for(athena, "old@example.com", "t1", "m1")
    close(athena, old, 400)
    assert r.tick() is None and r.preview() == {"closed_cases": None, "events": None, "agent_runs": None}
    assert count(athena, Case, Case.id == old) == 1
    with pytest.raises(AccountError):
        r.set_periods({"closed_cases": 12}, by="cto")  # only the offered choices
    with pytest.raises(AccountError):
        r.set_periods({"photos": 30}, by="cto")


def test_closed_cases_past_their_period_go_with_everything_attached(athena):
    r = Retention(athena)
    old = case_for(athena, "old@example.com", "t1", "m1")
    recent = case_for(athena, "new@example.com", "t2", "m2")
    still_open = case_for(athena, "open@example.com", "t3", "m3")
    shared = case_for(athena, "both@example.com", "t4", "m4")
    case_for(athena, "both@example.com", "t5", "m5")  # the same customer has another, open case
    draft = athena.dispatcher.create_draft(kind="reply", body="Fixed.", case_id=old)
    asyncio.run(athena.dispatcher.reject(draft.id, "lead", note="no"))
    athena.db.audit("test", "lead", "case.noted", old, note="Priya's phone is 555-0100")
    with athena.db.session() as s:
        s.add(AgentRun(case_id=old, origin="proactive", task="Priya says her site is down"))
        k = Knowledge(org_id="test", title="Fix", body="Restart.", status="verified", case_ids=[old, recent])
        s.add(k)
    close(athena, old, 400)
    close(athena, shared, 400)
    close(athena, recent, 10)
    r.set_periods({"closed_cases": 365}, by="cto")
    assert r.preview()["closed_cases"] == 2
    removed = r.apply(by="cto")
    assert removed["cases"] == 2 and removed["customers"] == 1  # old@ goes; both@ still has an open case
    assert count(athena, Case, Case.id.in_([old, shared])) == 0
    assert count(athena, Case, Case.id.in_([recent, still_open])) == 2
    assert count(athena, Message, Message.case_id == old) == 0 and count(athena, Draft, Draft.case_id == old) == 0
    assert count(athena, Approval, Approval.draft_id == draft.id) == 0 and count(athena, Event, Event.case_id == old) == 0
    assert count(athena, AgentRun, AgentRun.case_id == old) == 0
    assert count(athena, Customer, Customer.email == "old@example.com") == 0
    assert count(athena, Customer, Customer.email == "both@example.com") == 1
    with athena.db.session() as s:
        noted = s.scalars(select(AuditEvent).where(AuditEvent.case_id == old, AuditEvent.action == "case.noted")).one()
        assert "555-0100" not in str(noted.detail)  # who and when stay; the details go
        assert s.scalars(select(Knowledge).where(Knowledge.title == "Fix")).one().case_ids == [recent]
    assert r.last_run()["cases"] == 2


def test_a_draft_kept_for_a_rework_goes_with_its_case(athena):
    r = Retention(athena)
    old = case_for(athena, "old@example.com", "t1", "m1")
    recent = case_for(athena, "new@example.com", "t2", "m2")
    for case_id in (old, recent):
        draft = athena.dispatcher.create_draft(kind="reply", body="Hi Priya, the charge on your card was refunded.", case_id=case_id)
        asyncio.run(athena.dispatcher.reject(draft.id, "lead", note="Don't mention the card."))
        rework.take_in_hand(athena, draft, "lead")
    assert "your card" in rework.pending(athena, old)["body"]  # the rejected draft's text, kept for the next run (rework.py)
    close(athena, old, 400)
    r.set_periods({"closed_cases": 365}, by="cto")
    assert r.apply(by="cto")["cases"] == 1
    assert count(athena, KV, KV.namespace == "rework", KV.key == old) == 0  # a copy of the draft doesn't outlive the draft
    assert rework.pending(athena, recent) is not None and count(athena, KV, KV.namespace == rework.IN_HAND_NS) == 1


def test_deleting_a_customer_leaves_events_that_only_contain_their_email(athena):
    r = Retention(athena)
    case_for(athena, "a@b.com", "t1", "m1")
    with athena.db.session() as s:
        cid = s.scalars(select(Customer).where(Customer.email == "a@b.com")).one().id
        for key, org, email in (("mine", "test", "A@b.com"), ("anna", "test", "anna@b.com"), ("other_org", "elsewhere", "a@b.com")):
            ev = message_event(body="hi", thread=f"x-{key}", key=key, customer={"email": email})
            s.add(Event(id=f"evt_{key}", event_type="case.message.received", org_id=org, source="desk",
                        idempotency_key=f"desk:{key}", payload=ev.payload))
        s.add(Event(id="evt_mention", event_type="case.message.received", org_id="test", source="desk",
                    idempotency_key="desk:mention", payload={"body": "cc data-a@b.com", "customer": {"email": "z@b.com"}}))
    r.delete_customer(cid, by="cto", confirm="a@b.com")
    assert count(athena, Event, Event.id == "evt_mine") == 0
    assert count(athena, Event, Event.id.in_(["evt_anna", "evt_other_org", "evt_mention"])) == 3


def test_a_live_case_with_an_old_closed_date_is_not_expired(athena):
    r = Retention(athena)
    reopened = case_for(athena, "a@example.com", "t1", "m1")
    resolved = case_for(athena, "b@example.com", "t2", "m2")
    with athena.db.session() as s:
        s.get(Case, reopened).status, s.get(Case, reopened).closed_at = "awaiting_customer", now() - timedelta(days=400)
        c = s.get(Case, resolved)
        c.status, c.closed_at, c.resolved_at = "resolved", now() - timedelta(days=400), now() - timedelta(days=2)
    r.set_periods({"closed_cases": 365}, by="cto")
    assert r.preview()["closed_cases"] == 0
    r.apply(by="cto")
    assert count(athena, Case, Case.id.in_([reopened, resolved])) == 2


def test_events_and_runs_have_their_own_periods_and_the_tick_runs_once_a_day(athena):
    r = Retention(athena)
    case_for(athena, "a@example.com", "t1", "m1")
    with athena.db.session() as s:
        for e in s.scalars(select(Event)):
            e.created_at = now() - timedelta(days=100)
        s.add(AgentRun(origin="proactive", task="old", started_at=now() - timedelta(days=200)))
        s.add(AgentRun(origin="proactive", task="new"))
    r.set_periods({"events": 90, "agent_runs": 180}, by="cto")
    got = r.tick()
    assert got["events"] == 1 and got["agent_runs"] == 1 and count(athena, AgentRun) == 1
    assert r.tick() is None  # already ran today
    stats = asyncio.run(athena.tick())
    assert "retention" not in stats  # the supervisor's tick applies it at most once a day


def test_the_daily_retention_run_happens_off_the_event_loop(athena, monkeypatch):
    import threading

    seen: list[str] = []
    monkeypatch.setattr(Retention, "tick", lambda self, at=None: seen.append(threading.current_thread().name))
    asyncio.run(athena.tick())
    assert seen == []  # no keep period set: the tick doesn't leave the event loop at all
    monkeypatch.setattr(Retention, "due", lambda self, at=None: True)
    asyncio.run(athena.tick())
    assert seen and seen[0] != threading.main_thread().name


def test_every_table_that_points_at_a_case_customer_or_draft_is_classified(athena):
    from athena.db import Base
    from athena.retention import DELETE, KEEP, UNLINK_ONLY

    linked = {t.name for t in Base.metadata.sorted_tables if {"case_id", "customer_id", "draft_id"} & set(t.c.keys())}
    unclassified = linked - set(DELETE) - set(UNLINK_ONLY) - set(KEEP)
    assert not unclassified, f"put these on retention.DELETE or UNLINK_ONLY: {sorted(unclassified)}"


def test_retention_keeps_scrubbed_draft_edits_without_their_case_link(athena):
    from athena.db_learning import DraftEdit

    r = Retention(athena)
    old = case_for(athena, "old@example.com", "t1", "m1")
    draft = athena.dispatcher.create_draft(kind="reply", body="Fixed.", case_id=old)
    with athena.db.session() as s:
        s.add(DraftEdit(draft_id=draft.id, original_draft_id=draft.id, case_id=old, original="a", final="b"))
    close(athena, old, 400)
    r.set_periods({"closed_cases": 365}, by="cto")
    r.apply(by="cto")
    with athena.db.session() as s:
        edit = s.scalars(select(DraftEdit)).one()
        assert edit.case_id is None and edit.final == "b"


def test_delete_one_customer(athena):
    r = Retention(athena)
    a = case_for(athena, "priya@example.com", "t1", "m1", "My card was charged twice")
    b = case_for(athena, "priya@example.com", "t2", "m2")
    other = case_for(athena, "sam@example.com", "t3", "m3")
    stray = message_event(body="dup", thread="t9", key="stray", customer={"email": "priya@example.com"})
    with athena.db.session() as s:
        customer = s.scalars(select(Customer).where(Customer.email == "priya@example.com")).one()
        s.add(Event(id="evt_stray", event_type="case.message.received", org_id="test", source="desk",
                    idempotency_key="desk:stray", payload=stray.payload))
        s.add(Knowledge(org_id="test", title="Priya's setup", body="Uses a CDN.", customer_id=customer.id, status="verified"))
        cid = customer.id
    found = r.find_customers("PRIYA@example.com")
    assert len(found) == 1 and found[0]["cases"] == 2 and found[0]["messages"] >= 2 and found[0]["knowledge"] == 1
    assert r.find_customers("priya") == []  # exact email only: no fuzzy search over people
    with pytest.raises(AccountError, match="confirm"):
        r.delete_customer(cid, by="cto", confirm="someone@else.com")
    got = r.delete_customer(cid, by="cto", confirm=" Priya@Example.com ")
    assert got["cases"] == 2 and got["events"] >= 1
    assert count(athena, Case, Case.id.in_([a, b])) == 0 and count(athena, Case, Case.id == other) == 1
    assert count(athena, Customer, Customer.id == cid) == 0 and count(athena, Event, Event.id == "evt_stray") == 0
    assert count(athena, Knowledge, Knowledge.customer_id == cid) == 0
    with athena.db.session() as s:
        entry = s.scalars(select(AuditEvent).where(AuditEvent.action == "customer.deleted")).one()
        assert entry.actor == "cto" and entry.detail["customer_ref"] == email_ref("priya@example.com")
        assert "priya" not in str(entry.detail).lower()
    with pytest.raises(AccountError, match="no such customer"):
        r.delete_customer(cid, by="cto", confirm="priya@example.com")


def test_the_page_and_api_are_for_admins_and_leads(athena):
    case_for(athena, "priya@example.com", "t1", "m1")
    with TestClient(create_app(athena, run_loop=False)) as c:
        assert c.get("/settings/retention", auth=("lead", "lead-token")).status_code == 200  # a Lead too (round 8)
        assert c.get("/settings/retention", auth=("junior", "junior-token")).status_code == 403  # an Engineer
        assert c.get("/api/retention", auth=("agent", "agent-token")).status_code == 403
        page = c.get("/settings/retention", auth=ADMIN)
        assert page.status_code == 200 and "Keep periods" in page.text and "Delete one customer" in page.text
        assert 'href="/settings/retention" aria-current="page"' in page.text  # in the Settings nav
        token = page.text.split('name="token" value="')[1].split('"')[0]
        r = c.post("/settings/retention/periods", data={"token": token, "closed_cases": "365", "events": "", "agent_runs": "90"},
                   auth=ADMIN, follow_redirects=False)
        assert r.status_code == 303 and "done=saved" in r.headers["location"]
        assert c.get("/api/retention", auth=ADMIN).json()["periods"] == {"closed_cases": 365, "events": None, "agent_runs": 90}
        assert c.put("/api/retention", json={"periods": {"events": 7}}, auth=ADMIN).status_code == 422
        found = c.get("/settings/retention?q=priya@example.com", auth=ADMIN)
        assert "Delete this customer" in found.text
        cid = c.get("/api/retention/customers?q=priya@example.com", auth=ADMIN).json()[0]["id"]
        wrong = c.post(f"/settings/retention/customers/{cid}/delete", data={"token": token, "confirm": "nope"},
                       auth=ADMIN, follow_redirects=False)
        assert "error=" in wrong.headers["location"]
        assert c.post(f"/api/retention/customers/{cid}/delete", json={"confirm": "nope"}, auth=ADMIN).status_code == 422
        ok = c.post(f"/settings/retention/customers/{cid}/delete", data={"token": token, "confirm": "priya@example.com"},
                    auth=ADMIN, follow_redirects=False)
        assert "done=deleted" in ok.headers["location"]
        assert c.post(f"/api/retention/customers/{cid}/delete", json={"confirm": "x"}, auth=ADMIN).status_code == 404


def test_a_case_reopened_after_the_run_picked_it_is_not_deleted(athena, monkeypatch):
    r = Retention(athena)
    old = case_for(athena, "old@example.com", "t1", "m1")
    with athena.db.session() as s:
        c = s.get(Case, old)
        c.status, c.resolved_at = "resolved", now() - timedelta(days=400)
    r.set_periods({"closed_cases": 365}, by="cto")
    real = Retention._old_cases

    def racing(self, s, days, at, limit=None):
        ids = real(self, s, days, at, limit)
        if ids:  # the customer writes again on the old thread while the day's run is under way
            asyncio.run(athena.ingest(message_event(body="Back again", thread="t1", key="m2",
                                                    customer={"name": "Priya Raman", "email": "old@example.com"})))
        return ids

    monkeypatch.setattr(Retention, "_old_cases", racing)
    r.apply(by="cto")
    with athena.db.session() as s:
        assert s.get(Case, old) is not None
        assert s.scalars(select(Message).where(Message.body.contains("Back again"))).all()


def test_deleting_a_customer_takes_a_voice_call_that_names_them_as_the_caller(athena):
    r = Retention(athena)
    case_for(athena, "a@b.com", "t1", "m1")
    with athena.db.session() as s:
        cid = s.scalars(select(Customer).where(Customer.email == "a@b.com")).one().id
        s.add(Event(id="evt_voice", event_type="voice.call.completed", org_id="test", source="voice", idempotency_key="voice:c1",
                    payload={"conversation_id": "c1", "transcript": "my card is 4242", "caller": {"name": "Priya", "email": "A@b.com"}}))
    r.delete_customer(cid, by="cto", confirm="a@b.com")
    assert count(athena, Event, Event.id == "evt_voice") == 0
