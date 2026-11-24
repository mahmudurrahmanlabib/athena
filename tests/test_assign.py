"""Plan 019 (assign.py): waiting tickets nobody owns get an owner without any AI.

The pick is the SLA nudges' (owner_sla.pick): on the ticket's inbox, on shift, fewest waiting tickets. "suggest" (the
default) keeps the pick on the case, where a person accepts it; "assign" assigns as "Take it" does, in Athena and
FreeScout. Working hours are real (ownership.in_working_hours).

The world is test_owner_sla_r10's: Klasio and Dokan; alex Admin (asked about his own tickets only, so never picked);
sam and tom Engineers on Klasio; kim Engineer on Dokan; lou a Lead. Everyone works 9-17 UTC on weekdays; conversation 11
is in Klasio's mailbox, so sam, tom and lou are on its inbox.
"""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta

from sqlalchemy import select

from athena import assign, ownership, routines
from athena.db import AuditEvent, Case, Product
from athena.morning import needs_you
from athena.profile import update_profile
from test_approvals_e2e_r9 import signed_in
from test_freescout_scope_r6 import PW, connect_own_freescout, fake, project  # noqa: F401  (fixture)
from test_owner_sla_r10 import WED, case_of, second_case, set_wait, world

NIGHT = WED.replace(hour=23)


def run(athena, at=WED + timedelta(minutes=10)):
    return asyncio.run(assign.tick(athena, at))


def suggested(athena, case_id: str) -> str | None:
    return assign.suggested_owner(athena, case_of(athena, case_id))


def audits(athena, action: str) -> list[AuditEvent]:
    with athena.db.session() as s:
        return list(s.scalars(select(AuditEvent).where(AuditEvent.action == action).order_by(AuditEvent.id)))


def busy(athena, fake, *owners: str) -> None:
    """Give each of these people one waiting ticket of their own."""
    for n, who in enumerate(owners):
        second_case(athena, fake, owner=who, cid=20 + n)


def set_product(athena, slug: str, **settings) -> None:
    with athena.db.session() as s:
        p = s.get(Product, project(athena, slug))
        p.settings = {**(p.settings or {}), **settings}


# ----- working hours -----------------------------------------------------------------------------------------------------


def test_the_lead_is_not_on_shift_at_night(tmp_path, monkeypatch, fake):
    athena, _ = world(tmp_path, monkeypatch, fake)
    lou = athena.identity.get("lou")
    assert ownership.in_working_hours(athena, lou, WED)
    assert not ownership.in_working_hours(athena, lou, NIGHT)
    assert not ownership.in_working_hours(athena, None, WED)
    update_profile(athena.db, "lou", by="test", hours_enabled=False)  # no shift kept for her: never on shift
    assert not ownership.in_working_hours(athena, lou, WED)


def test_owner_now_falls_back_to_on_call_after_hours(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake)
    set_product(athena, "klasio", lead="lou")
    monkeypatch.setattr(ownership, "on_call", lambda athena, product_id: athena.identity.get("alex"))
    klasio = case_of(athena, case_id).product_id
    monkeypatch.setattr(ownership, "now", lambda: WED)
    person, on_call = ownership.owner_now(athena, klasio)
    assert (person.id, on_call) == ("lou", False)
    monkeypatch.setattr(ownership, "now", lambda: NIGHT)
    person, on_call = ownership.owner_now(athena, klasio)
    assert (person.id, on_call) == ("alex", True)


# ----- the routine ---------------------------------------------------------------------------------------------------------


def test_a_waiting_ticket_is_suggested_to_the_least_loaded_person_on_shift(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake, owner=None)
    assert athena.config.policy.auto_assign == "suggest"  # owner decision D3: suggest everywhere first
    busy(athena, fake, "sam", "lou")  # tom carries nothing
    assert run(athena) == {"suggested": 1, "assigned": 0}
    assert suggested(athena, case_id) == "tom"
    assert case_of(athena, case_id).assignee is None  # nobody is assigned
    assert not [r for r in fake.calls if r.method == "PUT"]  # and FreeScout is untouched
    [audit] = audits(athena, "case.owner_suggested")
    assert audit.case_id == case_id and audit.detail["to"] == "tom" and audit.detail["load"] == 0
    assert run(athena, WED + timedelta(minutes=11)) == {"suggested": 0, "assigned": 0}  # it stands; nothing rewritten
    assert suggested(athena, case_id) == "tom" and len(audits(athena, "case.owner_suggested")) == 1
    set_wait(athena, case_id, None, WED + timedelta(hours=2))  # the customer wrote again after a reply: a new wait
    assert suggested(athena, case_id) is None


def test_nobody_on_shift_means_no_suggestion(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake, owner=None)
    assert run(athena, NIGHT) == {"suggested": 0, "assigned": 0}
    assert suggested(athena, case_id) is None and not audits(athena, "case.owner_suggested")
    assert run(athena, WED) == {"suggested": 1, "assigned": 0}  # tried again, and picked once people start


def test_assign_mode_assigns_in_athena_and_the_helpdesk(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake, owner=None)
    set_product(athena, "klasio", auto_assign="assign")
    busy(athena, fake, "sam", "lou")
    connect_own_freescout(athena, "tom", [1])  # tom is FreeScout user 7
    assert run(athena) == {"suggested": 0, "assigned": 1}
    assert case_of(athena, case_id).assignee == "tom"
    [put] = [r for r in fake.calls if r.method == "PUT"]
    assert put.url.path == "/api/conversations/11" and json.loads(put.content) == {"byUser": 7, "assignTo": 7}
    [audit] = audits(athena, "case.auto_assigned")
    assert audit.case_id == case_id and audit.detail["to"] == "tom" and audit.detail["inbox"] == "freescout:1"
    assert run(athena) == {"suggested": 0, "assigned": 0}  # it has an owner now


def test_a_failed_assignment_is_recorded_and_the_rest_go_on(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake, owner=None)
    other = second_case(athena, fake, cid=12, at=WED + timedelta(minutes=1))
    athena.config.policy.auto_assign = "assign"
    real = assign.owner_sla.take

    async def take(athena, cid, user_id):
        if cid == case_id:
            raise RuntimeError("the database was busy")
        return await real(athena, cid, user_id)

    monkeypatch.setattr(assign.owner_sla, "take", take)
    assert run(athena) == {"suggested": 0, "assigned": 1}
    [failed] = audits(athena, "case.auto_assign_failed")
    assert failed.case_id == case_id and "busy" in failed.detail["error"]
    assert case_of(athena, other).assignee is not None


def test_the_cap_spreads_a_backlog(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake, owner=None)
    athena.config.policy.auto_assign_max_open = 1
    ids = [case_id] + [second_case(athena, fake, cid=cid, at=WED + timedelta(minutes=cid)) for cid in (12, 13, 14)]
    assert run(athena) == {"suggested": 3, "assigned": 0}
    picks = [suggested(athena, cid) for cid in ids]
    assert sorted(picks[:3]) == ["lou", "sam", "tom"]  # oldest first, one each
    assert picks[3] is None  # everyone on the inbox holds their one: it waits


def test_a_product_switched_off_is_left_alone(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake, owner=None)
    routines.set_switches(athena, case_of(athena, case_id).product_id, {"auto_assign": False}, by="lou")
    assert run(athena) == {"suggested": 0, "assigned": 0}
    assert suggested(athena, case_id) is None
    routines.set_switches(athena, case_of(athena, case_id).product_id, {"auto_assign": True}, by="lou")
    set_product(athena, "klasio", auto_assign="off")  # the product's own setting
    assert run(athena) == {"suggested": 0, "assigned": 0}
    athena.config.policy.auto_assign = "off"  # and with every product off, the routine does nothing at all
    assert run(athena) is None
    set_product(athena, "klasio", auto_assign="suggest")  # one product may still opt in
    assert run(athena) == {"suggested": 1, "assigned": 0}


def test_an_answered_ticket_is_not_assigned(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake, owner=None)
    athena.config.policy.auto_assign = "assign"
    with athena.db.session() as s:
        s.get(Case, case_id).waiting_since = None  # the team replied: nobody waits
    assert run(athena) == {"suggested": 0, "assigned": 0}
    with athena.db.session() as s:
        c = s.get(Case, case_id)
        c.waiting_since, c.status = WED, "awaiting_customer"  # waiting on the customer
    assert run(athena) == {"suggested": 0, "assigned": 0}
    assert case_of(athena, case_id).assignee is None and not [r for r in fake.calls if r.method == "PUT"]


def test_a_ticket_someone_is_on_is_left_alone(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake, owner=None)
    assign.owner_sla.claim(athena, case_id, "sam")  # I'm on it
    assert run(athena) == {"suggested": 0, "assigned": 0}


# ----- people see and accept it -------------------------------------------------------------------------------------------


def test_the_case_shows_its_suggested_owner(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake, owner=None)
    busy(athena, fake, "sam", "lou")
    run(athena)
    tom = signed_in(athena, "tom@example.com")
    try:
        found = tom.get(f"/api/cases/{case_id}").json()["suggested_owner"]
        assert found["id"] == "tom" and found["you"] and found["may_assign"] and found["name"]
        tom.post("/api/auth/login", json={"email": "lou@example.com", "password": PW})
        found = tom.get(f"/api/cases/{case_id}").json()["suggested_owner"]
        assert found["id"] == "tom" and not found["you"] and found["may_assign"]
        other = case_of(athena, second_case(athena, fake, cid=30)).id
        assert tom.get(f"/api/cases/{other}").json()["suggested_owner"] is None
    finally:
        tom.__exit__(None, None, None)
    # tom's "today" lists it, though it isn't his yet; sam's doesn't
    mine = [i for i in needs_you(athena, athena.identity.get("tom"), WED + timedelta(minutes=10)) if i.id == case_id]
    assert mine and "Athena suggests you" in mine[0].why
    assert assign.suggested_to(athena, "tom") == {case_id} and assign.suggested_to(athena, "sam") == set()


def test_a_lead_assigns_the_suggested_owner(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake, owner=None)
    busy(athena, fake, "sam", "lou")
    run(athena)
    lou = signed_in(athena, "lou@example.com")
    try:
        r = lou.post(f"/api/cases/{case_id}/assign", json={"user": "tom"})
        assert r.status_code == 200, r.text
        assert r.json()["assignee"] == "tom" and "owns it now" in r.json()["said"] and "FreeScout" in r.json()["said"]
        assert case_of(athena, case_id).assignee == "tom"
        [audit] = audits(athena, "case.assigned")
        assert audit.actor == "lou" and audit.detail["to"] == "tom"
        assert lou.get(f"/api/cases/{case_id}").json()["suggested_owner"] is None  # it has an owner now
        assert lou.post(f"/api/cases/{case_id}/assign", json={}).status_code == 422
    finally:
        lou.__exit__(None, None, None)


def test_an_engineer_on_another_product_cannot_assign(tmp_path, monkeypatch, fake):
    athena, case_id = world(tmp_path, monkeypatch, fake, owner=None)
    run(athena)
    kim = signed_in(athena, "kim@example.com")  # Dokan only
    try:
        assert kim.post(f"/api/cases/{case_id}/assign", json={"user": "tom"}).status_code == 404
        assert kim.get(f"/api/cases/{case_id}").status_code == 404
        kim.post("/api/auth/login", json={"email": "lou@example.com", "password": PW})
        r = kim.post(f"/api/cases/{case_id}/assign", json={"user": "kim"})  # a Lead can't give it to someone off its inbox
        assert r.status_code == 409 and "their inboxes" in r.json()["detail"]
    finally:
        kim.__exit__(None, None, None)
    assert case_of(athena, case_id).assignee is None
