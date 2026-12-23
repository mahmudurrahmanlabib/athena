"""Issue #180: open tickets from before a FreeScout mailbox was brought in, and the cases whose ticket went away.

`helpdesk_sync.bring_in` opens a case for each active or pending ticket Athena has none for, in the mailboxes the
connection brings in, and never for a closed one. Nothing goes to the customer for it: no acknowledgment, no late or
holding reply, no auto-send. A ticket where the team spoke last waits on the customer, off the queue; one where the
customer spoke last waits on the team. The daily check runs it under its cap, a mailbox's first bring-in runs once from
the tick, and `athena sync helpdesk --missing` runs it by hand (`--dry-run` writes nothing and lists the tickets).

The other way: the daily check closes an open case, with a note, when its ticket is closed, deleted or moved out of the
mailboxes brought in. A read that fails any other way closes nothing.

FreeScout is faked at the HTTP level (test_freescout_scope_r6.FakeFreeScout).
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import httpx
from sqlalchemy import func, select

from athena import cli, health, helpdesk_sync
from athena.db import KV, AuditEvent, Case, Draft, Event, Message, now
from athena.helpdesk import BROUGHT_IN, brought_in_wait
from athena.helpdesk_sync import bring_in, sync
from test_freescout_scope_r6 import FakeFreeScout, cases_by_ref, fake, poll  # noqa: F401  (fake is a fixture)
from test_helpdesk_truth_r10 import build as build_r10
from test_helpdesk_truth_r10 import conversation, set_status, thread

ON = {"helpdesk_open_tickets": True}


def build(tmp_path, monkeypatch, *, on: bool = True, ack: bool = True, **settings: Any):
    """Round 6's world (mailboxes 1 Klasio and 2 Dokan brought in, 3 and 4 not), with the automatic acknowledgment on:
    a ticket brought in must still get none."""
    athena = build_r10(tmp_path, monkeypatch, pace_seconds=0, **settings)
    athena.config.policy.auto_acknowledge = ack
    if on:
        athena.config.features.update(ON)
    return athena


def bring(athena, **kw: Any) -> helpdesk_sync.BringInResult:
    return asyncio.run(bring_in(athena, pace=0, **kw))


def posted(fake) -> list[httpx.Request]:
    """Anything written to FreeScout: a reply or note posted, a status changed."""
    return [r for r in fake.calls if r.method != "GET"]


def count(athena, model) -> int:
    with athena.db.session() as s:
        return s.scalar(select(func.count()).select_from(model)) or 0


def audits(athena, action: str) -> list[AuditEvent]:
    with athena.db.session() as s:
        return list(s.scalars(select(AuditEvent).where(AuditEvent.action == action).order_by(AuditEvent.id)))


def notes(athena, case_id: str) -> list[str]:
    with athena.db.session() as s:
        return [m.body for m in s.scalars(select(Message).where(Message.case_id == case_id, Message.direction == "internal",
                                                                 Message.connector.is_(None)))]


def desk(fake) -> None:
    """What FreeScout held before Athena was connected."""
    conversation(fake, 11, minutes_ago=600)  # active, the customer wrote last: waits on the team
    conversation(fake, 12, minutes_ago=900)  # pending, the team answered last: waits on the customer
    thread(fake, 12, "message", minutes_ago=800)
    set_status(fake, 12, "pending")
    conversation(fake, 13, minutes_ago=2000)  # closed long ago: history, never brought in
    set_status(fake, 13, "closed")
    conversation(fake, 21, minutes_ago=300, mailbox=2)  # Dokan's desk, active
    conversation(fake, 31, minutes_ago=300, mailbox=3)  # Billing: not brought in
    conversation(fake, 14, minutes_ago=700)  # pending, but the customer wrote after the team's answer
    thread(fake, 14, "message", minutes_ago=650)
    thread(fake, 14, "customer", minutes_ago=640)
    set_status(fake, 14, "pending")


# ----- bringing in ----------------------------------------------------------------------------------------------------


def test_only_active_and_pending_tickets_in_mailboxes_brought_in_get_a_case_and_twice_creates_nothing(tmp_path, monkeypatch, fake):
    desk(fake)
    athena = build(tmp_path, monkeypatch)
    found = bring(athena)
    assert sorted(found.brought) == ["11", "12", "14", "21"] and found.errors == 0
    assert set(cases_by_ref(athena)) == {"11", "12", "14", "21"}  # never the closed 13, never Billing's 31
    listed = fake.listed()
    assert {r.url.params["mailboxId"] for r in listed} == {"1", "2"}
    assert all(r.url.params["status"] == "active,pending" for r in listed)  # closed history isn't even asked for
    assert "13" not in fake.reads() and "31" not in fake.reads()
    assert {a.case_id for a in audits(athena, "case.brought_in")} == {c.id for c in cases_by_ref(athena).values()}

    fake.calls.clear()
    events = count(athena, Event)
    again = bring(athena)
    assert again.brought == [] and count(athena, Case) == 4 and count(athena, Event) == events
    assert fake.reads() == []  # tickets with a case aren't read again
    poll(athena)  # the regular poll afterwards takes nothing in twice either
    assert count(athena, Case) == 4 and count(athena, Message) == len({m for m in _messages(athena)})


def _messages(athena) -> list[tuple[str, str]]:
    with athena.db.session() as s:
        return [(m.case_id, m.external_id) for m in s.scalars(select(Message).where(Message.external_id.is_not(None)))]


def test_a_ticket_the_team_answered_last_waits_on_the_customer_with_no_draft_and_no_notice(tmp_path, monkeypatch, fake):
    desk(fake)
    athena = build(tmp_path, monkeypatch)
    bring(athena)
    case = cases_by_ref(athena)["12"]
    assert (case.status, case.needs_attention, case.waiting_since) == ("awaiting_customer", False, None)
    assert case.first_response_at is not None  # the team's answer counts, so no "no first response" notice either
    queued, _ = athena.attention_queue()
    assert case.id not in {c.id for c in athena._worth_working(queued)}  # background drafting leaves it alone
    sent: list[str] = []

    async def notify_team(text: str, **_: Any) -> None:
        sent.append(text)

    athena.dispatcher.notify_team = notify_team  # type: ignore[method-assign]
    asyncio.run(athena.supervisor.tick(now() + timedelta(hours=3)))
    assert not [t for t in sent if "Export is broken" in t and case.id in t]
    with athena.db.session() as s:
        assert s.scalars(select(Draft).where(Draft.case_id == case.id)).all() == []
    assert posted(fake) == []


def test_only_a_ticket_the_customer_spoke_last_on_waits_on_the_team(tmp_path, monkeypatch, fake):
    desk(fake)
    athena = build(tmp_path, monkeypatch)
    bring(athena)
    got = cases_by_ref(athena)
    for ref in ("11", "14", "21"):
        assert got[ref].status == "new" and got[ref].needs_attention and got[ref].waiting_since is not None, ref
        assert brought_in_wait(got[ref])
    # 14 is pending in FreeScout, but the customer wrote after the team's answer: the team owes the next word
    assert got["14"].waiting_since < now() - timedelta(minutes=600)
    assert got["11"].meta[BROUGHT_IN]["at"]


def test_bringing_in_never_sends_the_customer_anything(tmp_path, monkeypatch, fake):
    desk(fake)
    athena = build(tmp_path, monkeypatch, ack=True)
    bring(athena)
    assert posted(fake) == []  # no acknowledgment, although auto_acknowledge is on
    with athena.db.session() as s:
        assert s.scalars(select(Draft).where(Draft.kind == "ack")).all() == []
    waiting = cases_by_ref(athena)["11"]
    assert asyncio.run(athena.dispatcher.acknowledge(waiting.id)) is None  # nor any later one for this wait
    with athena.db.session() as s:
        assert athena.holding._refusal(s, s.get(Case, waiting.id)) == \
            "it was brought in from the helpdesk while the customer was already waiting"
    assert posted(fake) == []
    # The customer writes again after a teammate's answer: a new wait, treated like any other
    with athena.db.session() as s:
        c = s.get(Case, waiting.id)
        c.waiting_since = now() + timedelta(seconds=5)
    with athena.db.session() as s:
        assert not brought_in_wait(s.get(Case, waiting.id))


def test_a_late_ack_never_goes_out_for_a_wait_that_was_brought_in(tmp_path, monkeypatch, fake):
    from test_owner_sla_r10 import WED, world
    from test_owner_sla_r10 import posted as sla_posted
    from test_owner_sla_r10 import tick as sla_tick

    athena, case_id = world(tmp_path, monkeypatch, fake, ack=True, live=True)  # the same world acks at 61 min otherwise
    with athena.db.session() as s:
        s.get(Case, case_id).meta = {BROUGHT_IN: {"at": now().isoformat()}}
    sla_tick(athena, WED + timedelta(minutes=61))
    sla_tick(athena, WED + timedelta(hours=12, minutes=1))
    assert sla_posted(fake) == []
    assert audits(athena, "sla.ack_drafted") == [] and audits(athena, "sla.ack_sent") == []


async def test_auto_send_holds_a_reply_to_a_wait_that_was_brought_in(tmp_path):
    from test_autosend import build as build_autosend
    from test_autosend import new_case, reply, verdict

    athena = build_autosend(tmp_path)
    case_id = await new_case(athena)
    with athena.db.session() as s:
        s.get(Case, case_id).meta = {**(s.get(Case, case_id).meta or {}), BROUGHT_IN: {"at": (now() + timedelta(seconds=1)).isoformat()}}
    d = await reply(athena, case_id)
    assert verdict(athena, d).reason == "brought_in"


def test_a_ticket_with_no_customer_message_is_skipped(tmp_path, monkeypatch, fake):
    fake.add(15, 1, "We wrote to them first")
    fake.convs[15]["threads"] = [{"id": 1501, "type": "message", "state": "published", "createdAt": "2026-11-17T09:00:00Z",
                                  "createdBy": {"id": 7, "type": "user", "firstName": "Sam"}, "body": "Hello"}]
    athena = build(tmp_path, monkeypatch)
    found = bring(athena)
    assert (found.brought, found.skipped) == ([], 1) and count(athena, Case) == 0


def test_the_dry_run_writes_nothing_and_lists_the_tickets(tmp_path, monkeypatch, fake):
    desk(fake)
    athena = build(tmp_path, monkeypatch)
    before = (count(athena, Case), count(athena, Event), count(athena, Message), count(athena, AuditEvent), count(athena, KV))
    found = bring(athena, dry_run=True)
    assert sorted(found.brought) == ["11", "12", "14", "21"]
    assert (count(athena, Case), count(athena, Event), count(athena, Message), count(athena, AuditEvent), count(athena, KV)) == before
    assert fake.reads() == [] and posted(fake) == []
    assert sorted(bring(athena, dry_run=True, mailbox="2").brought) == ["21"]


def test_the_cap_leaves_the_rest_for_the_next_pass(tmp_path, monkeypatch, fake):
    desk(fake)
    athena = build(tmp_path, monkeypatch)
    first = bring(athena, limit=2)
    assert len(first.brought) == 2 and first.left == 2 and count(athena, Case) == 2
    second = bring(athena, limit=2)
    assert len(second.brought) == 2 and second.left == 0
    assert sorted(first.brought + second.brought) == ["11", "12", "14", "21"]


def test_the_daily_check_brings_in_under_its_cap(tmp_path, monkeypatch, fake):
    desk(fake)
    monkeypatch.setattr(helpdesk_sync, "DAILY_LIMIT", 3)
    monkeypatch.setattr(helpdesk_sync, "BRING_IN_SHARE", 2)  # one case checked a day, the rest for tickets
    athena = build(tmp_path, monkeypatch)
    last = asyncio.run(helpdesk_sync.daily(athena))
    assert last["ok"] and (last["brought_in"], last["left"]) == (3, 1) and count(athena, Case) == 3
    athena.db.kv_set(helpdesk_sync.NS, "daily", "2000-01-01")  # tomorrow
    last = asyncio.run(helpdesk_sync.daily(athena))
    assert last["brought_in"] == 1 and count(athena, Case) == 4


def test_the_daily_check_brings_in_nothing_with_the_flag_off(tmp_path, monkeypatch, fake):
    desk(fake)
    athena = build(tmp_path, monkeypatch, on=False)
    last = asyncio.run(helpdesk_sync.daily(athena))
    assert last["ok"] and "brought_in" not in last and count(athena, Case) == 0


def test_a_mailbox_brought_in_gets_its_open_tickets_once_from_the_tick(tmp_path, monkeypatch, fake):
    desk(fake)
    athena = build(tmp_path, monkeypatch)
    athena.db.kv_set(helpdesk_sync.NS, "daily", now().date().isoformat())  # today's check already ran

    async def go() -> tuple[str | None, str | None]:
        started = helpdesk_sync.tick(athena)
        await helpdesk_sync._DAILY[str(athena.config.data_dir)]
        return started, helpdesk_sync.tick(athena)

    assert go_result(go) == ("bringing in", None)  # once: the next tick has nothing to do
    assert set(cases_by_ref(athena)) == {"11", "12", "14", "21"}
    # Billing is ticked later: only it is brought in, as soon as the tick sees it
    athena.connectors.get("freescout").settings["bring_in"] = ["1", "2", "3"]
    assert go_result(go)[0] == "bringing in"
    assert set(cases_by_ref(athena)) == {"11", "12", "14", "21", "31"}
    assert {r.url.params["mailboxId"] for r in fake.listed()[-1:]} == {"3"}


def go_result(go) -> Any:
    return asyncio.run(go())


def test_health_shows_each_mailboxs_open_tickets_without_asking_freescout(tmp_path, monkeypatch, fake):
    desk(fake)
    athena = build(tmp_path, monkeypatch)
    bring(athena, limit=3)
    fake.calls.clear()
    rows = [r for g in health.collect(athena)["groups"] for r in g["rows"] if r["title"].startswith("Open tickets")]
    assert fake.calls == []  # the page reads what the last pass stored
    by_name = {r["title"]: r for r in rows}
    klasio = by_name["Open tickets · Klasio desk"]
    assert klasio["poll"] == "3 open in FreeScout · 3 with a case" and klasio["value"] == "OK"
    dokan = by_name["Open tickets · Dokan desk"]
    assert dokan["poll"] == "1 open in FreeScout · 0 with a case" and dokan["value"] == "1 without a case"


def test_athena_sync_helpdesk_missing(tmp_path, monkeypatch, fake, capsys):
    desk(fake)
    athena = build(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "_athena", lambda args: athena)
    cli.main(["sync", "helpdesk", "--missing", "--dry-run", "--mailbox", "1"])
    out = capsys.readouterr().out
    assert {"#11", "#12", "#14"} <= set(out.splitlines()) and "#21" not in out
    assert "Would bring in 3 open tickets." in out and count(athena, Case) == 0
    cli.main(["sync", "helpdesk", "--missing"])
    out = capsys.readouterr().out
    assert "Brought in 4 open tickets." in out and count(athena, Case) == 4


# ----- the other way: a case whose ticket went ---------------------------------------------------------------------------


def taken_in(tmp_path, monkeypatch, fake, *, on: bool = True):
    for cid in (11, 12, 13, 14, 15):
        conversation(fake, cid, minutes_ago=90)
    athena = build(tmp_path, monkeypatch, on=on, ack=False)
    poll(athena)
    return athena


def test_a_case_closes_with_a_note_when_its_ticket_is_closed_deleted_or_moved(tmp_path, monkeypatch, fake):
    athena = taken_in(tmp_path, monkeypatch, fake)
    set_status(fake, 11, "closed")
    del fake.convs[12]  # deleted for good: FreeScout says "not found"
    fake.convs[13]["state"] = "deleted"  # in FreeScout's trash
    fake.convs[14]["mailboxId"] = 3  # moved to Billing, which isn't brought in
    result = asyncio.run(sync(athena, pace=0))
    assert (result.checked, result.closed, result.errors) == (5, 4, 0)
    got = cases_by_ref(athena)
    assert {ref: got[ref].status for ref in got} == {"11": "closed", "12": "closed", "13": "closed", "14": "closed", "15": "new"}
    assert notes(athena, got["11"].id) == ["Closed by the helpdesk check: its ticket was closed in the helpdesk."]
    assert notes(athena, got["12"].id) == ["Closed by the helpdesk check: its ticket is gone from the helpdesk (deleted)."]
    assert notes(athena, got["13"].id) == ["Closed by the helpdesk check: its ticket was deleted in the helpdesk."]
    assert notes(athena, got["14"].id) == ["Closed by the helpdesk check: its ticket moved to a mailbox this connection "
                                           "doesn't bring in (Billing)."]
    assert {a.case_id for a in audits(athena, "case.closed_from_helpdesk")} == {got[r].id for r in ("12", "13", "14")}
    assert all(not got[r].needs_attention and got[r].waiting_since is None for r in ("11", "12", "13", "14"))
    assert posted(fake) == []  # reads only
    assert asyncio.run(sync(athena, pace=0)).closed == 0  # closed cases aren't checked again


def test_the_dry_run_says_which_cases_would_close_and_closes_none(tmp_path, monkeypatch, fake):
    athena = taken_in(tmp_path, monkeypatch, fake)
    set_status(fake, 11, "closed")
    del fake.convs[12]
    result = asyncio.run(sync(athena, dry_run=True, pace=0))
    assert result.closed == 2 and {c.closed for c in result.cases} == {
        "its ticket was closed in the helpdesk", "its ticket is gone from the helpdesk (deleted)"}
    assert {c.status for c in cases_by_ref(athena).values()} == {"new"}


def test_a_read_that_fails_any_other_way_never_closes_a_case(tmp_path, monkeypatch, fake):
    athena = taken_in(tmp_path, monkeypatch, fake)
    answers = {"11": 500, "12": 503, "13": 401, "14": 403}
    real = FakeFreeScout.__call__

    def flaky(self, request: httpx.Request) -> httpx.Response:
        cid = request.url.path.split("/")[3] if request.url.path.startswith("/api/conversations/") else ""
        if cid == "15":
            raise httpx.ReadTimeout("FreeScout is slow", request=request)
        if cid in answers:
            return httpx.Response(answers[cid], json={"message": "no"})
        return real(self, request)

    monkeypatch.setattr(FakeFreeScout, "__call__", flaky)
    result = asyncio.run(sync(athena, pace=0))
    assert (result.errors, result.closed, result.gone) == (5, 0, 0)
    assert {c.status for c in cases_by_ref(athena).values()} == {"new"}
    assert audits(athena, "case.closed_from_helpdesk") == []


def test_with_the_flag_off_a_gone_ticket_is_only_counted(tmp_path, monkeypatch, fake):
    athena = taken_in(tmp_path, monkeypatch, fake, on=False)
    del fake.convs[12]
    fake.convs[14]["mailboxId"] = 3
    result = asyncio.run(sync(athena, pace=0))
    assert (result.gone, result.closed) == (1, 0)
    assert {c.status for c in cases_by_ref(athena).values()} == {"new"}
