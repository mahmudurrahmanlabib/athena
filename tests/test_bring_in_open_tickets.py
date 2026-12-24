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
import time
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select

from athena import cli, health, helpdesk_sync
from athena.db import KV, AuditEvent, Case, Draft, Event, Message, now
from athena.dispatch import BROUGHT_IN_NS, NOTICE_HELD
from athena.helpdesk import BROUGHT_IN, brought_in_quiet, brought_in_wait, parse_time
from athena.helpdesk_sync import bring_in, sync
from athena.tooling import ToolContext
from test_freescout_scope_r6 import FakeFreeScout, cases_by_ref, fake, poll  # noqa: F401  (fake is a fixture)
from test_helpdesk_truth_r10 import at, conversation, set_status, thread
from test_helpdesk_truth_r10 import build as build_r10

from conftest import FakeChannel, FakeClient, response, text_block, tool_block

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
    # Klasio's desk is read until the cap is used; Dokan's isn't even listed: it waits for the next pass.
    assert len(first.brought) == 2 and first.left == 1 and count(athena, Case) == 2
    assert list(first.mailboxes) == ["freescout:1"] and fake.listed("2") == []
    second = bring(athena, limit=2)
    assert len(second.brought) == 2 and second.left == 0
    assert sorted(first.brought + second.brought) == ["11", "12", "14", "21"]


def test_the_daily_check_brings_in_under_its_cap(tmp_path, monkeypatch, fake):
    desk(fake)
    monkeypatch.setattr(helpdesk_sync, "DAILY_LIMIT", 3)
    monkeypatch.setattr(helpdesk_sync, "BRING_IN_SHARE", 2)  # one case checked a day, the rest for tickets
    athena = build(tmp_path, monkeypatch)
    last = asyncio.run(helpdesk_sync.daily(athena))
    # Klasio's three use the cap, so Dokan's desk isn't listed today.
    assert last["ok"] and (last["brought_in"], last["left"]) == (3, 0) and count(athena, Case) == 3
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
    fake.convs[21]["threads"][0]["state"] = "hidden"  # Dokan's one ticket has no message to open a case with
    athena = build(tmp_path, monkeypatch)
    bring(athena)
    fake.calls.clear()
    rows = [r for g in health.collect(athena)["groups"] for r in g["rows"] if r["title"].startswith("Open tickets")]
    assert fake.calls == []  # the page reads what the last pass stored
    by_name = {r["title"]: r for r in rows}
    klasio = by_name["Open tickets · Klasio desk"]
    assert klasio["poll"] == "3 open in FreeScout · 3 with a case" and klasio["value"] == "OK"
    dokan = by_name["Open tickets · Dokan desk"]
    assert dokan["poll"] == "1 open in FreeScout · 0 with a case" and dokan["value"] == "1 without a case"


def test_health_shows_no_open_tickets_once_the_flag_is_off(tmp_path, monkeypatch, fake):
    desk(fake)
    athena = build(tmp_path, monkeypatch)
    bring(athena)
    athena.config.features["helpdesk_open_tickets"] = False  # turned off after a pass stored its counts
    assert [r for g in health.collect(athena)["groups"] for r in g["rows"] if r["title"].startswith("Open tickets")] == []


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


def many(tmp_path, monkeypatch, fake, n: int):
    """A connection with `n` open cases, tickets 101 on."""
    for cid in range(101, 101 + n):
        conversation(fake, cid, minutes_ago=90)
    athena = build(tmp_path, monkeypatch, ack=False)
    poll(athena)
    bring(athena, limit=n)  # a first poll takes in only the 30 most recent: the bring-in takes the rest
    assert count(athena, Case) == n
    return athena


def a_day_later(athena) -> None:
    """GONE_CONFIRM goes by: each "not found" kept from an earlier pass is now old enough to close on the next."""
    key = "not_found:freescout"
    old = time.time() - helpdesk_sync.GONE_CONFIRM - 1
    athena.db.kv_set(helpdesk_sync.NS, key, {k: old for k in athena.db.kv_get(helpdesk_sync.NS, key) or {}})


def test_a_case_closes_with_a_note_when_its_ticket_is_closed_deleted_or_moved(tmp_path, monkeypatch, fake):
    athena = taken_in(tmp_path, monkeypatch, fake)
    set_status(fake, 11, "closed")
    del fake.convs[12]  # deleted for good: FreeScout says "not found"
    fake.convs[13]["state"] = "deleted"  # in FreeScout's trash
    fake.convs[14]["mailboxId"] = 3  # moved to Billing, which isn't brought in
    result = asyncio.run(sync(athena, pace=0))
    # "not found" is only kept and audited the first time; the case closes when FreeScout says it again a day later.
    assert (result.checked, result.closed, result.not_found, result.errors) == (5, 3, 1, 0)
    got = cases_by_ref(athena)
    assert got["12"].status == "new"
    [seen] = audits(athena, "helpdesk.ticket_not_found")
    assert seen.case_id == got["12"].id and seen.detail["ticket"] == "12"
    assert asyncio.run(sync(athena, pace=0)).closed == 0 and cases_by_ref(athena)["12"].status == "new"  # too soon
    a_day_later(athena)
    assert asyncio.run(sync(athena, pace=0)).closed == 1
    assert len(audits(athena, "helpdesk.ticket_not_found")) == 1  # audited once, the first time
    got = cases_by_ref(athena)
    assert {ref: got[ref].status for ref in got} == {"11": "closed", "12": "closed", "13": "closed", "14": "closed", "15": "new"}
    assert notes(athena, got["11"].id) == ["Closed by the helpdesk check: its ticket was closed in the helpdesk."]
    assert notes(athena, got["12"].id) == ["Closed by the helpdesk check: its ticket is gone from the helpdesk (deleted)."]
    assert notes(athena, got["13"].id) == ["Closed by the helpdesk check: its ticket was deleted in the helpdesk."]
    assert notes(athena, got["14"].id) == ["Closed by the helpdesk check: its ticket moved to a mailbox this connection "
                                           "doesn't bring in (Billing)."]
    assert {a.case_id for a in audits(athena, "case.closed_from_helpdesk")} == {got[r].id for r in ("11", "12", "13", "14")}
    assert all(not got[r].needs_attention and got[r].waiting_since is None for r in ("11", "12", "13", "14"))
    assert posted(fake) == []  # reads only
    assert asyncio.run(sync(athena, pace=0)).closed == 0  # closed cases aren't checked again


def test_a_ticket_found_again_between_two_not_founds_starts_over(tmp_path, monkeypatch, fake):
    athena = taken_in(tmp_path, monkeypatch, fake)
    kept = fake.convs.pop(12)
    asyncio.run(sync(athena, pace=0))
    fake.convs[12] = kept  # FreeScout answered for it again
    asyncio.run(sync(athena, pace=0))
    assert athena.db.kv_get(helpdesk_sync.NS, "not_found:freescout") == {}
    del fake.convs[12]
    a_day_later(athena)
    result = asyncio.run(sync(athena, pace=0))
    assert (result.closed, result.not_found) == (0, 1) and cases_by_ref(athena)["12"].status == "new"


def test_the_dry_run_says_which_cases_would_close_and_closes_none(tmp_path, monkeypatch, fake):
    athena = taken_in(tmp_path, monkeypatch, fake)
    set_status(fake, 11, "closed")
    del fake.convs[12]
    result = asyncio.run(sync(athena, dry_run=True, pace=0))
    assert (result.closed, result.not_found) == (1, 1) and {c.closed for c in result.cases} == {"its ticket was closed in the helpdesk"}
    assert athena.db.kv_get(helpdesk_sync.NS, "not_found:freescout") is None  # a dry run keeps nothing
    set_status(fake, 11, "active")
    asyncio.run(sync(athena, pace=0))
    a_day_later(athena)
    result = asyncio.run(sync(athena, dry_run=True, pace=0))
    assert result.closed == 1 and [c.closed for c in result.cases] == ["its ticket is gone from the helpdesk (deleted)"]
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


# ----- review fixes: only FreeScout's own "not found" means deleted (finding 1a) ---------------------------------------


def answering(monkeypatch, answers: dict[str, Any]) -> None:
    """FreeScout answering some conversation reads in its own way: a status code, or (code, headers, content)."""
    real = FakeFreeScout.__call__

    def answer(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        cid = path.split("/")[3] if path.startswith("/api/conversations/") else path
        got = answers.get(cid)
        if callable(got):
            got = got()
        if got is None:
            return real(self, request)
        self.calls.append(request)
        code, headers, content = got
        return httpx.Response(code, headers=headers, content=content)

    monkeypatch.setattr(FakeFreeScout, "__call__", answer)


JSON = {"content-type": "application/json"}


def test_only_freescouts_own_not_found_closes_a_case(tmp_path, monkeypatch, fake):
    athena = taken_in(tmp_path, monkeypatch, fake)
    answering(monkeypatch, {
        "11": (404, {"content-type": "text/html"}, b"<html>Not Found</html>"),  # a proxy's page, not FreeScout's answer
        "12": (200, JSON, b"null"),  # the API module answering nothing during an upgrade
        "13": (410, JSON, b'{"message": "gone"}'),  # FreeScout's own: gone for good
        "14": (200, JSON, b"[]"),  # not a conversation
    })
    result = asyncio.run(sync(athena, pace=0))
    assert (result.errors, result.closed, result.not_found) == (3, 0, 1)
    a_day_later(athena)
    result = asyncio.run(sync(athena, pace=0))
    assert (result.errors, result.closed) == (3, 1)
    got = cases_by_ref(athena)
    assert {ref: got[ref].status for ref in got} == {"11": "new", "12": "new", "13": "closed", "14": "new", "15": "new"}
    assert notes(athena, got["13"].id) == ["Closed by the helpdesk check: its ticket is gone from the helpdesk (deleted)."]


# ----- the close guard (finding 1b) -------------------------------------------------------------------------------------


def test_ten_cases_all_not_found_close_nothing_on_any_pass(tmp_path, monkeypatch, fake):
    athena = many(tmp_path, monkeypatch, fake, 10)
    fake.convs.clear()  # every read answers FreeScout's own "not found": a renumbered install, not ten deletes
    for _ in range(2):
        result = asyncio.run(sync(athena, pace=0))
        assert (result.gone, result.closed, result.held) == (10, 0, 10)
        a_day_later(athena)
    assert athena.db.kv_get(helpdesk_sync.NS, "not_found:freescout") == {}  # nothing even counts as a first sighting
    assert {c.status for c in cases_by_ref(athena).values()} == {"new"}
    held = audits(athena, "helpdesk.closes_held")
    assert len(held) == 2 and "no conversation read fine" in held[0].detail["why"]


def test_thirty_cases_all_not_found_close_nothing(tmp_path, monkeypatch, fake, capsys):
    athena = many(tmp_path, monkeypatch, fake, 30)
    fake.convs.clear()
    monkeypatch.setattr(cli, "_athena", lambda args: athena)
    for _ in range(3):
        cli.main(["sync", "helpdesk", "--no-close-limit"])  # lifting the count caps doesn't lift this one
        a_day_later(athena)
    out = capsys.readouterr().out
    assert "Changed 0 of 30 cases" in out and "closed" not in out and "or use --no-close-limit" not in out
    assert {c.status for c in cases_by_ref(athena).values()} == {"new"} and audits(athena, "case.closed_from_helpdesk") == []


def test_a_real_single_delete_closes_on_the_second_pass(tmp_path, monkeypatch, fake):
    athena = taken_in(tmp_path, monkeypatch, fake)
    del fake.convs[13]
    first = asyncio.run(sync(athena, pace=0))
    assert (first.closed, first.not_found, first.held) == (0, 1, 0)
    a_day_later(athena)
    second = asyncio.run(sync(athena, pace=0))
    assert (second.closed, second.held) == (1, 0) and cases_by_ref(athena)["13"].status == "closed"
    assert audits(athena, "helpdesk.closes_held") == []


def test_a_small_connection_closes_at_most_two_in_a_pass(tmp_path, monkeypatch, fake):
    athena = taken_in(tmp_path, monkeypatch, fake)
    for cid in (11, 12, 13, 14, 15):
        fake.convs[cid]["state"] = "deleted"  # five of five in the trash at once: from the first case on, a quarter plus two
    result = asyncio.run(sync(athena, pace=0))
    assert (result.closed, result.held) == (2, 3)
    [held] = audits(athena, "helpdesk.closes_held")
    assert held.detail["connector"] == "freescout" and held.detail["closed"] == 2
    again = asyncio.run(sync(athena, pace=0))  # the next pass goes on with the rest
    assert (again.closed, again.held) == (2, 1)


def test_closes_for_gone_tickets_stop_past_the_cap_with_one_audit_and_resume_next_pass(tmp_path, monkeypatch, fake):
    athena = many(tmp_path, monkeypatch, fake, 40)
    for cid in range(101, 113):  # twelve deleted for good
        del fake.convs[cid]
    first = asyncio.run(sync(athena, pace=0))
    assert (first.closed, first.not_found, first.held) == (0, 12, 0)
    assert len(audits(athena, "helpdesk.ticket_not_found")) == 12
    a_day_later(athena)
    second = asyncio.run(sync(athena, pace=0))
    assert (second.closed, second.held) == (helpdesk_sync.GONE_MAX, 2) == (10, 2)
    [held] = audits(athena, "helpdesk.closes_held")
    assert held.detail["closed"] == 10 and held.detail["checked"] == 40
    third = asyncio.run(sync(athena, pace=0))  # their "not found" is still on record: no new day to wait
    assert (third.closed, third.held) == (2, 0)
    assert sum(1 for c in cases_by_ref(athena).values() if c.status == "closed") == 12


def test_the_close_limit_can_be_lifted_for_a_real_mass_delete(tmp_path, monkeypatch, fake, capsys):
    athena = taken_in(tmp_path, monkeypatch, fake)
    for cid in (11, 12, 13, 14):
        fake.convs[cid]["state"] = "deleted"
    del fake.convs[15]  # "not found" still needs its second pass
    monkeypatch.setattr(cli, "_athena", lambda args: athena)
    cli.main(["sync", "helpdesk", "--no-close-limit"])
    assert "4 closed" in capsys.readouterr().out
    assert audits(athena, "helpdesk.closes_held") == [] and cases_by_ref(athena)["15"].status == "new"


def test_nothing_closes_as_gone_when_the_helpdesk_doesnt_answer_as_itself(tmp_path, monkeypatch, fake):
    athena = taken_in(tmp_path, monkeypatch, fake)
    del fake.convs[12]
    set_status(fake, 11, "closed")
    asyncio.run(sync(athena, pace=0))  # 11 closes: that is its status; 12's "not found" is kept for a day
    a_day_later(athena)
    answering(monkeypatch, {"/api/mailboxes": (500, JSON, b'{"message": "upgrading"}')})
    result = asyncio.run(sync(athena, pace=0))
    assert (result.closed, result.held) == (0, 1)
    got = cases_by_ref(athena)
    assert (got["11"].status, got["12"].status) == ("closed", "new")
    [held] = audits(athena, "helpdesk.closes_held")
    assert "mailbox list" in held.detail["why"]

    # A mailbox list without any mailbox this connection brings in is no answer either (another FreeScout, a new install).
    answering(monkeypatch, {"/api/mailboxes": (200, JSON, b'{"_embedded": {"mailboxes": [{"id": 4, "name": "Partners"}]}}')})
    assert asyncio.run(sync(athena, pace=0)).held == 1 and cases_by_ref(athena)["12"].status == "new"


# ----- moved means the ticket moved, not the setting (finding 1c) -------------------------------------------------------


def test_a_case_stays_open_when_its_mailbox_is_unticked_or_its_ticket_moves_between_mailboxes_brought_in(tmp_path, monkeypatch, fake):
    athena = taken_in(tmp_path, monkeypatch, fake)
    fake.convs[14]["mailboxId"] = 2  # Klasio → Dokan: both brought in
    assert asyncio.run(sync(athena, pace=0)).closed == 0
    athena.connectors.get("freescout").settings["bring_in"] = ["2"]  # Klasio unticked on purpose
    fake.convs[15]["mailboxId"] = 3  # and a Klasio ticket moved to Billing since
    result = asyncio.run(sync(athena, pace=0))
    assert (result.closed, result.held) == (0, 0)
    assert {c.status for c in cases_by_ref(athena).values()} == {"new"}
    set_status(fake, 11, "closed")  # a case of the unticked mailbox still closes when its ticket is closed there
    assert asyncio.run(sync(athena, pace=0)).closed == 1 and cases_by_ref(athena)["11"].status == "closed"


def test_a_merged_ticket_closes_its_case_and_is_never_brought_in(tmp_path, monkeypatch, fake):
    athena = taken_in(tmp_path, monkeypatch, fake)
    fake.convs[13]["mergedIntoId"] = 11
    result = asyncio.run(sync(athena, pace=0))
    got = cases_by_ref(athena)
    assert result.closed == 1 and got["13"].status == "closed"
    assert notes(athena, got["13"].id) == ["Closed by the helpdesk check: its ticket was merged into another one in the helpdesk."]
    assert got["13"].meta["closed_by_check"]["reason"] == "merged"
    fake.calls.clear()
    found = bring(athena)  # still listed as active: not brought back, nor read
    assert found.brought == [] and cases_by_ref(athena)["13"].status == "closed"
    assert fake.reads() == []


# ----- a ticket open again (finding 1d) ---------------------------------------------------------------------------------


def test_a_ticket_open_again_reopens_the_case_the_check_closed_and_nothing_goes_to_the_customer(tmp_path, monkeypatch, fake):
    athena = taken_in(tmp_path, monkeypatch, fake)
    athena.config.policy.auto_acknowledge = True
    fake.convs[12]["state"] = "deleted"  # in FreeScout's trash
    fake.convs[14]["mailboxId"] = 3
    asyncio.run(sync(athena, pace=0))
    before = cases_by_ref(athena)
    assert (before["12"].status, before["14"].status) == ("closed", "closed")
    fake.convs[12]["state"] = "published"  # restored from the trash
    fake.convs[12]["createdAt"] = at(30 * 24 * 60)  # a month-old ticket ...
    thread(fake, 12, "message", minutes_ago=60)
    thread(fake, 12, "customer", minutes_ago=30)  # ... whose customer wrote half an hour ago
    fake.convs[14]["mailboxId"] = 1  # moved back
    found = bring(athena)
    assert sorted(found.brought) == ["12", "14"] and found.reopened == 2
    got = cases_by_ref(athena)
    assert count(athena, Case) == 5  # the same cases, not new ones
    for ref in ("12", "14"):
        case = got[ref]
        assert case.id == before[ref].id and case.status == "investigating" and case.needs_attention
        assert "closed_by_check" not in case.meta and brought_in_wait(case)
        assert notes(athena, case.id)[-1] == "Reopened by the helpdesk check: its ticket is open again in the helpdesk " \
            f"(it was closed here as {'deleted' if ref == '12' else 'moved'})."
    # The customer has waited since their last message, not since the ticket was opened or since the first message.
    assert abs((got["12"].waiting_since - parse_time(at(30))).total_seconds()) < 5
    assert abs((got["14"].waiting_since - parse_time(at(90))).total_seconds()) < 5
    assert {a.case_id for a in audits(athena, "case.reopened_from_helpdesk")} == {got["12"].id, got["14"].id}
    assert posted(fake) == []
    assert found.mailboxes["freescout:1"]["with_case"] == 5


def test_a_case_closed_by_a_person_stays_closed_and_health_counts_only_open_cases(tmp_path, monkeypatch, fake):
    from athena import closing

    athena = taken_in(tmp_path, monkeypatch, fake)
    with athena.db.session() as s:
        closing.close(s.get(Case, cases_by_ref(athena)["11"].id), actor="helpdesk:test", identity=None)
    found = bring(athena)
    assert found.brought == [] and cases_by_ref(athena)["11"].status == "closed"
    assert found.mailboxes["freescout:1"]["open"] == 5 and found.mailboxes["freescout:1"]["with_case"] == 4


# ----- review invites (finding 2) ---------------------------------------------------------------------------------------


async def test_no_review_is_asked_for_a_case_closed_because_its_ticket_was_deleted_or_spam(tmp_path):
    from athena.db_feedback import ReviewInvite
    from test_feedback import build as build_feedback
    from test_feedback import close as person_closes
    from test_feedback import resolved_case

    athena, _ = build_feedback(tmp_path)
    deleted = await resolved_case(athena, thread="t1", key="m1", email="a@example.com")
    spam = await resolved_case(athena, thread="t2", key="m2", email="b@example.com")
    ordinary = await resolved_case(athena, thread="t3", key="m3", email="c@example.com")
    with athena.db.session() as s:
        for cid in (deleted, spam, ordinary):
            s.get(Case, cid).status = "investigating"
    assert helpdesk_sync.close_case(athena, "desk", deleted, "its ticket is gone from the helpdesk (deleted)", kind="deleted")
    person_closes(athena, spam)
    helpdesk_sync._closed_here(athena, "desk", spam, "spam", "its ticket is marked as spam in the helpdesk")
    person_closes(athena, ordinary)
    assert await athena.feedback.prompt_reviews(now()) == 1
    with athena.db.session() as s:
        rows = {r.case_id: r for r in s.scalars(select(ReviewInvite))}
    assert rows[ordinary].status == "drafted"
    for cid in (deleted, spam):
        assert rows[cid].status == "skipped" and "deleted, moved, merged or marked as spam" in rows[cid].reason


# ----- the helpdesk's clock, ahead (finding 3) --------------------------------------------------------------------------


def test_a_helpdesk_clock_ahead_of_athenas_still_holds_the_brought_in_wait(tmp_path, monkeypatch, fake):
    from athena.connectors.freescout import CLOCK_SKEW

    conversation(fake, 11, minutes_ago=-CLOCK_SKEW.total_seconds() / 60)  # FreeScout's clock runs two minutes ahead
    athena = build(tmp_path, monkeypatch, ack=True)
    bring(athena)
    case = cases_by_ref(athena)["11"]
    assert case.waiting_since > now() and brought_in_wait(case)
    assert asyncio.run(athena.dispatcher.acknowledge(case.id)) is None and posted(fake) == []


# ----- risk flags (finding 4) -------------------------------------------------------------------------------------------


def test_an_old_message_brought_in_raises_no_risk_flag_but_a_new_one_does(tmp_path, monkeypatch, fake):
    from athena.db_flags import CaseFlag

    conversation(fake, 11, minutes_ago=300)
    fake.convs[11]["threads"][0]["body"] = "I want a refund and I will talk to my lawyer"
    athena = build(tmp_path, monkeypatch)
    bring(athena)
    asyncio.run(athena.riskflags._scan_messages(now()))
    assert count(athena, CaseFlag) == 0
    thread(fake, 11, "message", minutes_ago=60)
    thread(fake, 11, "customer", minutes_ago=-1)
    fake.convs[11]["threads"][-1]["body"] = "Still no answer. I want a refund."
    poll(athena)
    asyncio.run(athena.riskflags._scan_messages(now()))
    with athena.db.session() as s:
        assert [f.type for f in s.scalars(select(CaseFlag))] == ["refund"]


# ----- the daily cap with the flag off (finding 5) ----------------------------------------------------------------------


def test_with_the_flag_off_the_daily_check_reads_its_whole_cap(tmp_path, monkeypatch, fake):
    athena = build(tmp_path, monkeypatch, on=False)
    seen: list[int | None] = []

    async def recording(athena, **kw: Any) -> helpdesk_sync.SyncResult:
        seen.append(kw.get("limit"))
        return helpdesk_sync.SyncResult(checked=250)

    monkeypatch.setattr(helpdesk_sync, "sync", recording)
    last = asyncio.run(helpdesk_sync.daily(athena))
    assert seen == [helpdesk_sync.DAILY_LIMIT] == [300] and last["checked"] == 250 and "brought_in" not in last


# ----- a status from a poll after the bring-in (finding 6) --------------------------------------------------------------


def test_a_pending_ticket_where_the_customer_waits_stays_with_the_team_after_a_status_change(tmp_path, monkeypatch, fake):
    desk(fake)
    athena = build(tmp_path, monkeypatch)
    bring(athena)
    set_status(fake, 14, "pending", assignee={"id": 7, "firstName": "Sam", "lastName": "Teammate", "email": "sam@example.com"})
    set_status(fake, 12, "pending", assignee={"id": 7, "firstName": "Sam", "lastName": "Teammate", "email": "sam@example.com"})
    asyncio.run(sync(athena, pace=0))
    got = cases_by_ref(athena)
    assert (got["14"].status, got["14"].needs_attention) == ("new", True)  # still the team's to answer
    assert got["12"].status == "awaiting_customer"  # the team spoke last there: pending means what it says


# ----- the closed and spam branch (finding 7) ---------------------------------------------------------------------------


def test_a_ticket_marked_as_spam_closes_its_case_with_a_note_an_audit_and_its_reason(tmp_path, monkeypatch, fake):
    athena = taken_in(tmp_path, monkeypatch, fake)
    set_status(fake, 11, "spam")
    assert asyncio.run(sync(athena, pace=0)).closed == 1
    case = cases_by_ref(athena)["11"]
    assert case.status == "closed" and case.meta["closed_by_check"]["reason"] == "spam"
    assert notes(athena, case.id) == ["Closed by the helpdesk check: its ticket is marked as spam in the helpdesk."]
    [audit] = audits(athena, "case.closed_from_helpdesk")
    assert audit.case_id == case.id and audit.detail["kind"] == "spam" and "spam" in audit.detail["reason"]


# ----- load (finding 8) -------------------------------------------------------------------------------------------------


def test_the_pause_holds_after_a_failed_read_too(tmp_path, monkeypatch, fake):
    athena = taken_in(tmp_path, monkeypatch, fake)
    answering(monkeypatch, {"12": (500, JSON, b"{}")})
    slept: list[float] = []
    real_sleep = asyncio.sleep

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr(helpdesk_sync.asyncio, "sleep", sleep)
    result = asyncio.run(sync(athena, pace=0.5))
    assert result.errors == 1 and slept.count(0.5) == 5  # one pause per read, the failed one included


def test_a_short_retry_after_is_waited_out_and_a_long_one_stops_the_pass(tmp_path, monkeypatch, fake):
    athena = taken_in(tmp_path, monkeypatch, fake)
    tries = iter([(429, {"retry-after": "0", **JSON}, b"{}")])
    answering(monkeypatch, {"12": lambda: next(tries, None)})
    fake.calls.clear()
    result = asyncio.run(sync(athena, pace=0))
    assert (result.errors, result.checked) == (0, 5) and fake.reads().count("12") == 2

    fake.calls.clear()
    answering(monkeypatch, {"13": (429, {"retry-after": "120", **JSON}, b"{}")})
    result = asyncio.run(sync(athena, pace=0))
    assert result.errors == 1 and fake.reads()[-1] == "13"  # nothing read after FreeScout asked to slow down
    assert {c.status for c in cases_by_ref(athena).values()} == {"new"}


def test_a_429_while_listing_stops_the_bring_in(tmp_path, monkeypatch, fake):
    desk(fake)
    athena = build(tmp_path, monkeypatch)
    real = FakeFreeScout.__call__

    def busy(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/conversations":
            self.calls.append(request)
            return httpx.Response(429, headers={"retry-after": "600"}, json={"message": "slow down"})
        return real(self, request)

    monkeypatch.setattr(FakeFreeScout, "__call__", busy)
    found = bring(athena)
    assert found.errors == 1 and len(fake.listed()) == 1 and count(athena, Case) == 0


def test_the_open_listing_stops_at_its_page_cap_and_says_so(tmp_path, monkeypatch, fake):
    from athena.connectors import freescout as fs_mod

    desk(fake)
    monkeypatch.setattr(fs_mod, "PAGE_SIZE", 1)
    monkeypatch.setattr(fs_mod.FreeScout, "OPEN_PAGES", 2)
    athena = build(tmp_path, monkeypatch)
    found = bring(athena, mailbox="1")
    entry = found.mailboxes["freescout:1"]
    assert entry["complete"] is False and entry["open"] == 2 and len(fake.listed("1")) == 2


# ----- the first bring-in failing (finding 9) ---------------------------------------------------------------------------


def test_a_first_bring_in_that_fails_is_marked_for_a_retry(tmp_path, monkeypatch, fake):
    athena = build(tmp_path, monkeypatch)

    async def broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError("the database is locked")

    monkeypatch.setattr(helpdesk_sync, "bring_in", broken)
    summary = asyncio.run(helpdesk_sync.first_bring_in(athena, {"freescout": {"1"}}))
    assert summary["errors"] == 1
    swept = athena.db.kv_get(helpdesk_sync.NS, "swept:freescout")
    assert swept["1"]["done"] is False and swept["1"]["tried"] > 0
    assert "1" not in helpdesk_sync._first_bring_in_due(athena).get("freescout", set())  # not again within the hour


# ----- who it waits on (finding 10) -------------------------------------------------------------------------------------


def test_a_customer_message_without_a_time_still_waits_on_the_team(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=300)
    fake.convs[11]["threads"][0].pop("createdAt")
    fake.convs[11]["createdAt"] = "2026-11-17T08:00:00Z"
    conversation(fake, 12, minutes_ago=300)
    fake.convs[12]["threads"][0]["createdAt"] = "sometime"
    athena = build(tmp_path, monkeypatch)
    bring(athena)
    got = cases_by_ref(athena)
    for ref in ("11", "12"):
        assert got[ref].status == "new" and got[ref].needs_attention and got[ref].waiting_since is not None, ref
        assert brought_in_wait(got[ref]), ref
    assert got["11"].waiting_since.isoformat().startswith("2026-11-17T08:00")
    waits = {ref: got[ref].waiting_since for ref in ("11", "12")}
    set_status(fake, 12, "pending")  # the team set it pending in FreeScout, with no answer: the customer still waits
    asyncio.run(sync(athena, pace=0))
    poll(athena)
    got = cases_by_ref(athena)
    for ref in ("11", "12"):  # the next check and poll read the same untimed message: the wait stays as brought in
        assert (got[ref].status, got[ref].needs_attention, got[ref].waiting_since) == ("new", True, waits[ref]), ref


def test_a_hidden_customer_message_is_no_sign_the_customer_waits(tmp_path, monkeypatch, fake):
    conversation(fake, 12, minutes_ago=900)
    thread(fake, 12, "message", minutes_ago=800)
    thread(fake, 12, "customer", minutes_ago=700, state="hidden")
    set_status(fake, 12, "pending")
    athena = build(tmp_path, monkeypatch)
    bring(athena)
    case = cases_by_ref(athena)["12"]
    assert (case.status, case.needs_attention, case.waiting_since) == ("awaiting_customer", False, None)
    with athena.db.session() as s:
        assert s.scalar(select(func.count()).select_from(Message).where(Message.case_id == case.id,
                                                                       Message.direction == "inbound")) == 1
    set_status(fake, 12, "pending")  # touched in FreeScout: the next check and poll read it again
    asyncio.run(sync(athena, pace=0))
    poll(athena)
    case = cases_by_ref(athena)["12"]
    assert (case.status, case.needs_attention, case.waiting_since) == ("awaiting_customer", False, None)
    assert inbound(athena, case.id) == 1  # the hidden message is still not taken in


# ----- races (finding 11) -----------------------------------------------------------------------------------------------


def test_a_ticket_a_poll_took_in_meanwhile_is_neither_read_nor_marked(tmp_path, monkeypatch, fake):
    desk(fake)
    athena = build(tmp_path, monkeypatch, ack=False)
    real_latest = helpdesk_sync._latest_cases
    polled: list[str] = []

    def latest_then_polled(athena_, source, refs):
        got = real_latest(athena_, source, refs)
        if len(refs) > 1 and not polled:  # another process takes 11 in between the mailbox's look-up and its read
            polled.append("11")
            with athena.db.session() as s:
                s.add(Case(org_id="default", source=source, connector="freescout", thread_ref="11", title="Taken in"))
        return got

    monkeypatch.setattr(helpdesk_sync, "_latest_cases", latest_then_polled)
    fake.calls.clear()
    found = bring(athena)
    assert polled and "11" not in found.brought and found.skipped == 1
    assert "11" not in fake.reads()  # checked again before the read: not read at all
    case = cases_by_ref(athena)["11"]
    assert BROUGHT_IN not in (case.meta or {})
    assert case.id not in {a.case_id for a in audits(athena, "case.brought_in")}


def test_a_ticket_taken_in_by_another_process_during_the_read_is_left_to_it(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=300)
    athena = build(tmp_path, monkeypatch, ack=False)
    conn = athena.connectors.get("freescout")
    real_read = type(conn).read_strictly

    async def read_while_polled(self, ref: str):
        conv = await real_read(self, ref)
        for ev in self.conversation_events(conv, {}, None):  # the other process lands first
            await athena.ingest(ev)
        return conv

    monkeypatch.setattr(type(conn), "read_strictly", read_while_polled)
    found = bring(athena)
    assert found.brought == [] and found.skipped == 1 and count(athena, Case) == 1
    assert BROUGHT_IN not in cases_by_ref(athena)["11"].meta and audits(athena, "case.brought_in") == []


def test_a_second_bring_in_waits_while_another_process_holds_the_lease(tmp_path, monkeypatch, fake, capsys):
    import pytest

    desk(fake)
    athena = build(tmp_path, monkeypatch)
    athena.db.kv_set(helpdesk_sync.NS, "bring_in_lease", {"by": "other-host:1", "at": __import__("time").time()})
    found = bring(athena)
    assert found.busy and found.brought == [] and fake.listed() == []
    monkeypatch.setattr(cli, "_athena", lambda args: athena)
    with pytest.raises(SystemExit, match="Another bring-in is running"):
        cli.main(["sync", "helpdesk", "--missing"])
    athena.db.kv_set(helpdesk_sync.NS, "bring_in_lease", {"by": "other-host:1", "at": 0})  # long gone
    assert len(bring(athena).brought) == 4


# ----- nits (finding 12) ------------------------------------------------------------------------------------------------


def test_closing_for_a_gone_ticket_sets_aside_holding_replies_and_the_draft_waiting_mark(tmp_path, monkeypatch, fake):
    athena = taken_in(tmp_path, monkeypatch, fake)
    case_id = cases_by_ref(athena)["12"].id
    with athena.db.session() as s:
        for kind in ("ack", "holding", "reply"):
            s.add(Draft(case_id=case_id, thread_key=f"{case_id}:{kind}", kind=kind, body="Hello", content_hash=kind))
        c = s.get(Case, case_id)
        c.meta = {**(c.meta or {}), "awaiting_approval": True}
    fake.convs[12]["state"] = "deleted"
    asyncio.run(sync(athena, pace=0))
    with athena.db.session() as s:
        assert {d.status for d in s.scalars(select(Draft).where(Draft.case_id == case_id))} == {"superseded"}
        assert "awaiting_approval" not in s.get(Case, case_id).meta


def test_a_first_message_that_fails_to_land_stops_that_ticket(tmp_path, monkeypatch, fake):
    from athena.events import IngestResult

    conversation(fake, 11, minutes_ago=300)
    thread(fake, 11, "message", minutes_ago=200)
    athena = build(tmp_path, monkeypatch)
    landed: list[str] = []

    async def failing(ev):
        landed.append(ev.event_type)
        return IngestResult(event_id="x", failed=True)

    athena.ingest = failing  # type: ignore[method-assign]
    found = bring(athena)
    assert (found.brought, found.errors) == ([], 1) and landed == ["case.message.received"]


def test_brought_in_cases_stay_out_of_the_bell_and_the_first_response_median(tmp_path, monkeypatch, fake):
    from athena import notifications
    from athena.inbox_stats import inbox_stats

    conversation(fake, 11, minutes_ago=600)
    athena = build(tmp_path, monkeypatch, ack=False)
    bring(athena)
    conversation(fake, 16, minutes_ago=20)  # a new ticket, taken in by the poll as always
    poll(athena)
    for cid in (11, 16):
        thread(fake, cid, "message", minutes_ago=5)
    poll(athena)
    got = cases_by_ref(athena)
    assert got["11"].first_response_at is not None and got["16"].first_response_at is not None
    alex = athena.identity.get("alex")
    bell = notifications._new_cases(athena, alex, now())
    assert [item["title"] for item in bell] == ["1 new ticket"]  # both are tickets, in one row: its count is what tells
    assert inbox_stats(athena, alex)["first_response"]["count"] == 1  # only the new ticket's answer


def test_the_cli_refuses_option_mixes_that_mean_nothing_and_says_when_no_mailbox_matched(tmp_path, monkeypatch, fake, capsys):
    import pytest

    desk(fake)
    athena = build(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "_athena", lambda args: athena)
    with pytest.raises(SystemExit, match="--mailbox goes with --missing"):
        cli.main(["sync", "helpdesk", "--mailbox", "1"])
    with pytest.raises(SystemExit, match="--all goes without it"):
        cli.main(["sync", "helpdesk", "--missing", "--all"])
    cli.main(["sync", "helpdesk", "--missing", "--mailbox", "3"])  # Billing isn't brought in
    out = capsys.readouterr().out
    assert "Brought in 0 open tickets; no mailbox brought in matched --mailbox." in out and count(athena, Case) == 0
    assert any(r.url.path == "/api/users" for r in fake.calls)  # teammates' names are read before a real run


# ----- the whole life of a ticket brought in (finding 13) --------------------------------------------------------------


def test_after_the_bring_in_the_team_replies_and_the_customer_writes_again_it_is_an_ordinary_case(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=600)
    athena = build(tmp_path, monkeypatch, ack=True)
    bring(athena)
    case = cases_by_ref(athena)["11"]
    assert (case.status, brought_in_wait(case)) == ("new", True)

    thread(fake, 11, "message", minutes_ago=30)  # a teammate answers in FreeScout
    poll(athena)
    case = cases_by_ref(athena)["11"]
    assert (case.waiting_since, case.needs_attention, case.first_response_at is not None) == (None, False, True)
    assert brought_in_wait(case)  # with nobody waiting it stays quiet until the customer starts a new wait

    thread(fake, 11, "customer", minutes_ago=-1)  # the customer writes again
    poll(athena)
    case = cases_by_ref(athena)["11"]
    assert case.needs_attention and case.waiting_since is not None and not brought_in_wait(case)
    assert count(athena, Case) == 1
    with athena.db.session() as s:
        assert s.scalars(select(Draft).where(Draft.kind == "ack")).all() == []  # no late ack for the old message
    assert posted(fake) == []


# ----- second review --------------------------------------------------------------------------------------------------


def team_started(fake, cid: int) -> None:
    """A ticket the team opened, with no customer message: never one to bring in as it stands."""
    fake.add(cid, 1, "We wrote to them first")
    fake.convs[cid]["threads"] = [{"id": cid * 100 + 1, "type": "message", "state": "published", "createdAt": at(100),
                                   "createdBy": {"id": 7, "type": "user", "firstName": "Sam"}, "body": "Hello"}]


def passed_kept(athena) -> dict[str, Any]:
    return athena.db.kv_get(helpdesk_sync.NS, "passed:freescout") or {}


def waited_out(athena) -> None:
    """Each remembered failure's wait goes by."""
    kept = passed_kept(athena)
    for part in ("seen", "unfinished"):
        for entry in kept.get(part, {}).values():
            if entry.get("next") is not None:
                entry["next"] = 0
    athena.db.kv_set(helpdesk_sync.NS, "passed:freescout", kept)


def test_tickets_that_cant_be_brought_in_dont_use_up_the_cap_on_every_pass(tmp_path, monkeypatch, fake):
    for cid in (11, 12, 13, 14):  # older real tickets
        conversation(fake, cid, minutes_ago=300)
    for cid in (51, 52, 53):  # newer, listed first, team-started
        team_started(fake, cid)
    athena = build(tmp_path, monkeypatch)
    first = bring(athena, limit=3)
    assert (first.brought, first.skipped, first.left) == ([], 3, 4)
    second = bring(athena, limit=3)
    assert (len(second.brought), second.passed, second.left) == (3, 3, 1)
    third = bring(athena, limit=3)
    assert len(third.brought) == 1
    assert set(cases_by_ref(athena)) == {"11", "12", "13", "14"}
    fake.calls.clear()
    assert bring(athena, limit=3).passed == 3 and fake.reads() == []  # unchanged: not read again

    thread(fake, 52, "customer", minutes_ago=5)  # the customer answers: FreeScout's updatedAt moves, so it is read again
    again = bring(athena, limit=3)
    assert again.brought == ["52"] and again.passed == 2


def test_a_ticket_whose_read_failed_waits_longer_each_time(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=300)
    athena = build(tmp_path, monkeypatch)
    real = FakeFreeScout.__call__
    answering(monkeypatch, {"11": (500, JSON, b"{}")})
    assert bring(athena).errors == 1
    first = passed_kept(athena)["seen"]["11"]
    assert first["fails"] == 1 and first["next"] - time.time() > helpdesk_sync.FAIL_WAIT - 60
    fake.calls.clear()
    assert bring(athena).passed == 1 and fake.reads() == []  # not read again before its wait is over
    waited_out(athena)
    assert bring(athena).errors == 1
    second = passed_kept(athena)["seen"]["11"]
    assert second["fails"] == 2 and second["next"] - time.time() > 2 * helpdesk_sync.FAIL_WAIT - 60
    waited_out(athena)
    monkeypatch.setattr(FakeFreeScout, "__call__", real)  # FreeScout answers again
    assert bring(athena).brought == ["11"] and "11" not in passed_kept(athena)["seen"]


def test_a_remembered_ticket_is_forgotten_once_it_leaves_the_listing(tmp_path, monkeypatch, fake):
    team_started(fake, 51)
    team_started(fake, 52)
    athena = build(tmp_path, monkeypatch)
    bring(athena)
    assert set(passed_kept(athena)["seen"]) == {"51", "52"}
    set_status(fake, 51, "closed")
    bring(athena)
    assert set(passed_kept(athena)["seen"]) == {"52"}


def test_the_listing_asks_for_published_tickets_and_drops_any_other(tmp_path, monkeypatch, fake):
    desk(fake)
    fake.convs[11]["state"] = "deleted"  # a FreeScout that lists the trash anyway
    athena = build(tmp_path, monkeypatch)
    found = bring(athena)
    assert sorted(found.brought) == ["12", "14", "21"] and "11" not in fake.reads()
    assert all(r.url.params["state"] == "published" for r in fake.listed())
    assert found.mailboxes["freescout:1"]["open"] == 2


def test_a_ticket_moved_to_a_mailbox_not_brought_in_between_the_listing_and_the_read_is_left_out(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=300)
    athena = build(tmp_path, monkeypatch)
    conn = athena.connectors.get("freescout")
    real_read = type(conn).read_strictly

    async def moved_meanwhile(self, ref: str):
        fake.convs[int(ref)]["mailboxId"] = 3  # to Billing
        return await real_read(self, ref)

    monkeypatch.setattr(type(conn), "read_strictly", moved_meanwhile)
    found = bring(athena)
    assert (found.brought, found.skipped) == ([], 1) and count(athena, Case) == 0


def test_the_daily_bring_in_says_when_another_holds_it_and_tries_again_later(tmp_path, monkeypatch, fake):
    desk(fake)
    athena = build(tmp_path, monkeypatch)
    # A process that died ten minutes ago: its lease is not yet old enough to take over.
    athena.db.kv_set(helpdesk_sync.NS, "bring_in_lease", {"by": "other-host:1", "at": time.time() - 600, "since": time.time() - 900})
    last = asyncio.run(helpdesk_sync.daily(athena))
    assert last["busy"].startswith("other-host:1 since") and last["brought_in"] == 0 and count(athena, Case) == 0
    [busy] = audits(athena, "helpdesk.bring_in_busy")
    assert busy.detail["held_by"] == last["busy"] and busy.detail["retry_in_minutes"] == helpdesk_sync.BUSY_RETRY // 60
    assert athena.db.kv_get(helpdesk_sync.NS, "swept:freescout") is None  # the day's bring-in isn't marked done
    assert not helpdesk_sync._bring_in_due(athena)  # not again at once

    # Later: the dead process's lease has run out and the retry is due.
    athena.db.kv_set(helpdesk_sync.NS, "bring_in_lease", {"by": "other-host:1", "at": time.time() - helpdesk_sync.LEASE - 1})
    athena.db.kv_set(helpdesk_sync.NS, "bring_in_due", time.time() - 1)
    athena.db.kv_set(helpdesk_sync.NS, "swept:freescout", {b: {"done": True, "tried": time.time()} for b in ("1", "2")})

    async def go() -> str | None:
        started = helpdesk_sync.tick(athena)
        await helpdesk_sync._DAILY[str(athena.config.data_dir)]
        return started

    assert asyncio.run(go()) == "bringing in"
    assert set(cases_by_ref(athena)) == {"11", "12", "14", "21"}
    last = helpdesk_sync.last_run(athena)
    assert "busy" not in last and last["brought_in"] == 4 and athena.db.kv_get(helpdesk_sync.NS, "bring_in_due") is None


def test_the_bring_in_keeps_its_lease_and_stops_when_another_took_it_over(tmp_path, monkeypatch, fake):
    desk(fake)
    athena = build(tmp_path, monkeypatch)
    conn = athena.connectors.get("freescout")
    real_read = type(conn).read_strictly
    seen: list[float] = []

    async def read_and_age(self, ref: str):
        lease = athena.db.kv_get(helpdesk_sync.NS, "bring_in_lease")
        seen.append(float(lease["at"]))
        athena.db.kv_set(helpdesk_sync.NS, "bring_in_lease", {**lease, "at": 0})  # as if long ago: the read renews it
        return await real_read(self, ref)

    monkeypatch.setattr(type(conn), "read_strictly", read_and_age)
    assert len(bring(athena).brought) == 4 and len(seen) == 4 and all(seen)

    for cid in (15, 16, 17):
        conversation(fake, cid, minutes_ago=100)
    taken: list[str] = []

    async def taken_over(self, ref: str):
        taken.append(ref)
        athena.db.kv_set(helpdesk_sync.NS, "bring_in_lease", {"by": "other-host:2", "at": time.time(), "since": time.time()})
        return await real_read(self, ref)

    monkeypatch.setattr(type(conn), "read_strictly", taken_over)
    found = bring(athena)
    assert len(taken) == 1 and found.errors == 1  # stopped after the read it was in
    assert athena.db.kv_get(helpdesk_sync.NS, "bring_in_lease")["by"] == "other-host:2"  # the other's lease is left alone


def test_a_wait_that_began_after_the_bring_in_follows_a_pending_status_as_usual(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=600)
    athena = build(tmp_path, monkeypatch, ack=False)
    bring(athena)
    thread(fake, 11, "message", minutes_ago=-1)  # the team answers after the bring-in
    thread(fake, 11, "customer", minutes_ago=-2)  # and the customer writes again
    poll(athena)
    case = cases_by_ref(athena)["11"]
    assert case.needs_attention and not brought_in_wait(case)
    set_status(fake, 11, "pending")  # the team keeps it pending: pending means what it always does
    asyncio.run(sync(athena, pace=0))
    assert cases_by_ref(athena)["11"].status == "awaiting_customer"


def test_a_ticket_whose_first_message_failed_is_finished_on_a_later_pass(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=300)
    thread(fake, 11, "message", minutes_ago=200)  # the team answered: it waits on the customer
    set_status(fake, 11, "pending")
    athena = build(tmp_path, monkeypatch)
    failing = [True]

    async def once(ev):
        if ev.event_type == "case.message.received" and failing[0]:
            failing[0] = False
            raise RuntimeError("the database is locked")
        return None

    athena.intake.interceptors.append(once)
    first = bring(athena)
    assert (first.brought, first.errors) == ([], 1)
    mark = passed_kept(athena)["unfinished"]["11"]["mark"]
    assert mark

    with athena.db.session() as s:  # intake's own retry, a minute on, opens the case with the bring-in's mark
        for e in s.scalars(select(Event).where(Event.processed_at.is_(None))):
            e.created_at = now() - timedelta(minutes=2)
    asyncio.run(athena.retry_unprocessed())
    case = cases_by_ref(athena)["11"]
    assert case.meta[BROUGHT_IN]["at"] == mark and case.status != "awaiting_customer"  # half built: no reply, no status

    assert bring(athena).brought == []  # its wait isn't over yet
    waited_out(athena)
    second = bring(athena)
    assert second.brought == ["11"] and passed_kept(athena)["unfinished"] == {}
    case = cases_by_ref(athena)["11"]
    assert (case.status, case.needs_attention, case.first_response_at is not None) == ("awaiting_customer", False, True)
    [done] = audits(athena, "case.brought_in")
    assert done.case_id == case.id and done.detail["finished"] is True
    assert posted(fake) == []


def test_thirty_tickets_brought_in_raise_no_alert_for_each_one(tmp_path, monkeypatch, fake):
    from athena import owner_sla

    for cid in range(101, 131):
        conversation(fake, cid, minutes_ago=600)
    athena = build(tmp_path, monkeypatch, ack=False)
    assert len(bring(athena).brought) == 30
    conversation(fake, 200, minutes_ago=20)  # a new ticket the poll takes in: the only one to warn about
    poll(athena)
    new = cases_by_ref(athena)["200"].id
    sent: list[tuple[str | None, str]] = []

    async def notify_team(text: str, **kw: Any) -> None:
        sent.append((kw.get("kind"), text))

    athena.dispatcher.notify_team = notify_team  # type: ignore[method-assign]
    later = now() + timedelta(hours=athena.config.policy.stall_hours + 3)
    asyncio.run(athena.supervisor.tick(later))  # owner_sla off: the first-response alert and the stall alert
    alerts = [t for k, t in sent if k in ("sla_risk", "stalled")]
    assert alerts and all(new in t for t in alerts)

    athena.config.features["owner_sla"] = True
    clocked: list[str] = []
    real_clock = owner_sla.clock

    def clock(athena_, case, *a: Any, **kw: Any):
        clocked.append(case.id)
        return real_clock(athena_, case, *a, **kw)

    monkeypatch.setattr(owner_sla, "clock", clock)
    sent.clear()
    asyncio.run(owner_sla.tick(athena, later))
    assert clocked == [new]  # no nudge, digest line or late reply for the thirty
    assert all(new in t for _, t in sent)


def test_stale_cases_past_the_cap_are_checked_in_turn(tmp_path, monkeypatch, fake):
    athena = many(tmp_path, monkeypatch, fake, 210)
    stale = [str(cid) for cid in range(101, 111)]
    got = cases_by_ref(athena)
    with athena.db.session() as s:
        for ref in stale:
            s.get(Case, got[ref].id).last_activity_at = now() - timedelta(days=40)
    for ref in stale[:5]:
        set_status(fake, int(ref), "closed")
    for ref in stale[5:]:
        del fake.convs[int(ref)]

    fake.calls.clear()
    first = asyncio.run(sync(athena, pace=0, limit=200))
    assert first.checked == 200 and not set(stale) & set(fake.reads())  # the 200 most active, as before
    second = asyncio.run(sync(athena, pace=0, limit=200))  # then the ones not yet checked, first
    assert (second.closed, second.not_found) == (5, 5)
    a_day_later(athena)
    third = asyncio.run(sync(athena, pace=0, limit=200))  # then the ones checked longest ago
    assert third.closed == 5
    assert {cases_by_ref(athena)[ref].status for ref in stale} == {"closed"}


def test_with_the_flag_off_the_cap_checks_the_most_active_cases_as_before(tmp_path, monkeypatch, fake):
    athena = many(tmp_path, monkeypatch, fake, 210)
    athena.config.features["helpdesk_open_tickets"] = False
    got = cases_by_ref(athena)
    stale = [str(cid) for cid in range(101, 111)]
    with athena.db.session() as s:
        for ref in stale:
            s.get(Case, got[ref].id).last_activity_at = now() - timedelta(days=40)
    for _ in range(3):
        fake.calls.clear()
        asyncio.run(sync(athena, pace=0, limit=200))
        assert not set(stale) & set(fake.reads())
    assert athena.db.kv_get(helpdesk_sync.NS, "checked:freescout") is None


# ----- third review ---------------------------------------------------------------------------------------------------

NOT_FOUND = (404, JSON, b'{"message": "not found"}')


def test_a_listed_ticket_whose_read_says_not_found_is_read_again_later(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=300)
    athena = build(tmp_path, monkeypatch)
    real = FakeFreeScout.__call__
    answering(monkeypatch, {"11": NOT_FOUND})  # listed as open, then "not found" for a while
    first = bring(athena)
    assert (first.brought, first.errors, first.skipped) == ([], 1, 0)
    kept = passed_kept(athena)["seen"]["11"]
    assert kept["fails"] == 1 and kept["next"] > time.time()  # waits like a failed read, not until FreeScout changes it
    monkeypatch.setattr(FakeFreeScout, "__call__", real)
    waited_out(athena)
    assert bring(athena).brought == ["11"]


def test_when_every_read_says_not_found_the_backlog_is_not_remembered_as_passed(tmp_path, monkeypatch, fake):
    for cid in (11, 12, 13, 14, 15):
        conversation(fake, cid, minutes_ago=300)
    athena = build(tmp_path, monkeypatch)
    real = FakeFreeScout.__call__
    answering(monkeypatch, {str(cid): NOT_FOUND for cid in (11, 12, 13, 14, 15)})
    first = bring(athena)
    assert (first.brought, first.errors, first.skipped) == ([], 5, 0)
    assert all(e.get("next") for e in passed_kept(athena)["seen"].values())
    monkeypatch.setattr(FakeFreeScout, "__call__", real)  # the helpdesk answers as itself again
    waited_out(athena)
    assert len(bring(athena).brought) == 5  # nothing was taken for "not one to bring in"


def half_built(tmp_path, monkeypatch, fake):
    """Ticket 11, with two customer messages: the bring-in's first message fails, and intake's retry opens its case."""
    conversation(fake, 11, minutes_ago=300)
    thread(fake, 11, "customer", minutes_ago=250)
    athena = build(tmp_path, monkeypatch, ack=False)
    failing = [True]

    async def once(ev):
        if ev.event_type == "case.message.received" and failing[0]:
            failing[0] = False
            raise RuntimeError("the database is locked")
        return None

    athena.intake.interceptors.append(once)
    assert bring(athena).errors == 1
    with athena.db.session() as s:
        for e in s.scalars(select(Event).where(Event.processed_at.is_(None))):
            e.created_at = now() - timedelta(minutes=2)
    asyncio.run(athena.retry_unprocessed())
    case = cases_by_ref(athena)["11"]
    assert case.meta[BROUGHT_IN]["at"] == passed_kept(athena)["unfinished"]["11"]["mark"]
    return athena, case.id


def inbound(athena, case_id: str) -> int:
    with athena.db.session() as s:
        return len(s.scalars(select(Message).where(Message.case_id == case_id, Message.direction == "inbound")).all())


def test_a_half_built_case_whose_finishing_read_fails_is_still_finished_later(tmp_path, monkeypatch, fake):
    athena, case_id = half_built(tmp_path, monkeypatch, fake)
    mark = passed_kept(athena)["unfinished"]["11"]["mark"]
    assert inbound(athena, case_id) == 1
    real = FakeFreeScout.__call__
    answering(monkeypatch, {"11": (500, JSON, b"{}")})
    waited_out(athena)
    failed = bring(athena)
    assert (failed.brought, failed.errors) == ([], 1)
    kept = passed_kept(athena)["unfinished"]["11"]
    assert kept["mark"] == mark and kept["fails"] == 2 and kept["next"] > time.time()  # the mark and its wait are kept

    monkeypatch.setattr(FakeFreeScout, "__call__", real)
    waited_out(athena)
    assert bring(athena).brought == ["11"] and passed_kept(athena)["unfinished"] == {}
    assert inbound(athena, case_id) == 2
    [done] = audits(athena, "case.brought_in")
    assert done.case_id == case_id and done.detail["finished"] is True


def test_a_half_built_case_a_person_closed_is_never_reopened_by_the_bring_in(tmp_path, monkeypatch, fake):
    athena, case_id = half_built(tmp_path, monkeypatch, fake)
    from athena import closing

    with athena.db.session() as s:  # a person closes it before the bring-in comes back to finish it
        closing.close(s.get(Case, case_id), actor="helpdesk:test", identity=None)
    waited_out(athena)
    again = bring(athena)
    assert again.brought == [] and passed_kept(athena)["unfinished"] == {}
    case = cases_by_ref(athena)["11"]
    assert case.status == "closed" and inbound(athena, case_id) == 1  # its later message wasn't taken in to reopen it
    [dropped] = audits(athena, "case.bring_in_dropped")
    assert dropped.case_id == case_id and dropped.detail["status"] == "closed"
    assert audits(athena, "case.brought_in") == []
    fake.calls.clear()
    assert bring(athena).brought == [] and fake.reads() == []  # and it isn't one to bring in again


def team_channel(athena) -> FakeChannel:
    """A chat channel for team notices, recording what it is given: the real notice path, stubbed where it would post."""
    ch = FakeChannel("team", {}, athena.connectors.get("freescout").ctx)
    athena.connectors.add(ch)
    return ch


def drafting(athena, case_ids: list[str]) -> None:
    """The model answers each case's run with one draft reply."""
    script: list[Any] = []
    for n, case_id in enumerate(case_ids):
        script += [response(tool_block("draft_reply", {"case_id": case_id, "body": "Thanks for waiting, here is the fix."}, f"t{n}")),
                   response(text_block("Drafted a reply."))]
    athena.brain.provider._client = FakeClient(script)


def cards(ch: FakeChannel) -> list[str]:
    return [text for text, draft in ch.notices if draft is not None]


def settled(athena) -> None:
    held = athena.db.kv_get(BROUGHT_IN_NS, "held")
    athena.db.kv_set(BROUGHT_IN_NS, "held", {**held, "first": 0, "last": 0})


def test_thirty_brought_in_drafts_post_no_card_each_and_one_notice_a_day(tmp_path, monkeypatch, fake):
    for cid in range(101, 131):
        conversation(fake, cid, minutes_ago=600)
    athena = build(tmp_path, monkeypatch, ack=False)
    assert len(bring(athena).brought) == 30
    conversation(fake, 200, minutes_ago=20)  # a new ticket the poll takes in
    poll(athena)
    ch = team_channel(athena)
    got = cases_by_ref(athena)
    brought = [got[str(cid)].id for cid in range(101, 131)]
    drafting(athena, [*brought, got["200"].id])

    async def background() -> None:
        for case_id in [*brought, got["200"].id]:
            await athena.work_case(case_id, background=True)  # what the attention loop runs

    asyncio.run(background())
    with athena.db.session() as s:
        pending = s.scalars(select(Draft).where(Draft.status == "pending", Draft.kind == "reply")).all()
    assert len(pending) == 31  # every draft waits for approval, as before
    assert [got["200"].id in text for text in cards(ch)] == [True]  # only the polled ticket's draft got its card
    held = audits(athena, "draft.notice_held")
    assert len(held) == 30 and len({a.detail["draft_id"] for a in held}) == 30
    assert ch.sent == [] and posted(fake) == []  # nothing reached a customer

    assert asyncio.run(athena.dispatcher.notify_brought_in_drafts()) is None  # still drafting: it waits to settle
    settled(athena)
    assert asyncio.run(athena.dispatcher.notify_brought_in_drafts()) == 30
    summary = [text for text, draft in ch.notices if draft is None]
    assert summary == [f"30 brought-in tickets have drafts waiting for approval: {athena.config.web.public_url.rstrip('/')}/approvals?all=1"]

    conversation(fake, 131, minutes_ago=600)  # more come in the same day: held, and told about tomorrow
    bring(athena)
    late = cases_by_ref(athena)["131"].id
    drafting(athena, [late])
    asyncio.run(athena.work_case(late, background=True))
    settled(athena)
    assert asyncio.run(athena.dispatcher.notify_brought_in_drafts()) is None
    assert len(ch.notices) == 2


def test_a_draft_a_person_asks_for_on_a_brought_in_ticket_gets_its_card(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=600)
    athena = build(tmp_path, monkeypatch, ack=False)
    bring(athena)
    ch = team_channel(athena)
    case_id = cases_by_ref(athena)["11"].id
    drafting(athena, [case_id])
    ctx = ToolContext(origin="web", operator="alex", actor="alex", case_id=case_id)
    asyncio.run(athena.work_case(case_id, ctx=ctx))  # someone pressed Work on it
    assert len(cards(ch)) == 1 and audits(athena, "draft.notice_held") == []


def test_a_customer_who_writes_after_the_bring_in_gets_the_team_alerts_and_cards_back(tmp_path, monkeypatch, fake):
    from athena import owner_sla

    conversation(fake, 11, minutes_ago=600)
    athena = build(tmp_path, monkeypatch, ack=False)
    bring(athena)
    assert brought_in_quiet(cases_by_ref(athena)["11"])
    thread(fake, 11, "customer", minutes_ago=-1)  # still waiting, they write again
    poll(athena)
    case = cases_by_ref(athena)["11"]
    assert brought_in_wait(case) and not brought_in_quiet(case)  # nothing automatic to the customer, but the team hears

    ch = team_channel(athena)
    later = now() + timedelta(hours=athena.config.policy.stall_hours + 3)
    asyncio.run(athena.supervisor.tick(later))
    assert {kind for kind in ("SLA risk", "Stalled") if any(kind in text and case.id in text for text, _ in ch.notices)} \
        == {"SLA risk", "Stalled"}

    athena.config.features["owner_sla"] = True
    clocked: list[str] = []
    real_clock = owner_sla.clock

    def clock(athena_, c, *a: Any, **kw: Any):
        clocked.append(c.id)
        return real_clock(athena_, c, *a, **kw)

    monkeypatch.setattr(owner_sla, "clock", clock)
    asyncio.run(owner_sla.tick(athena, later))
    assert clocked == [case.id]  # its nudges and digest line are back

    drafting(athena, [case.id])
    before = len(cards(ch))
    asyncio.run(athena.work_case(case.id, background=True))
    assert len(cards(ch)) == before + 1 and audits(athena, "draft.notice_held") == []
    assert ch.sent == [] and posted(fake) == []


def test_after_the_team_answers_a_brought_in_ticket_a_quiet_case_can_stall(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=600)
    athena = build(tmp_path, monkeypatch, ack=False)
    bring(athena)
    thread(fake, 11, "message", minutes_ago=30)  # a teammate answers in FreeScout; the customer goes quiet
    poll(athena)
    case = cases_by_ref(athena)["11"]
    assert case.waiting_since is None and case.status in ("new", "investigating") and not brought_in_quiet(case)
    ch = team_channel(athena)
    asyncio.run(athena.supervisor.tick(now() + timedelta(hours=athena.config.policy.stall_hours + 3)))
    assert any("Stalled" in text and case.id in text for text, _ in ch.notices)


def test_the_close_share_counts_each_connections_own_cases(tmp_path, monkeypatch, fake):
    for cid in [*range(101, 121), 11, 12, 13, 14, 15]:
        conversation(fake, cid, minutes_ago=90)
    athena = build(tmp_path, monkeypatch, ack=False)
    poll(athena)
    conn = athena.connectors.get("freescout")
    other = type(conn)("other", dict(conn.settings), conn.ctx)  # a second FreeScout connection, after the first
    athena.connectors.add(other)
    got = cases_by_ref(athena)
    with athena.db.session() as s:
        for cid in (11, 12, 13, 14, 15):
            moved = s.get(Case, got[str(cid)].id)
            moved.source = moved.connector = "other"
    for cid in (11, 12, 13, 14, 15):
        fake.convs[cid]["state"] = "deleted"  # all five of the second connection's tickets in the trash at once
    result = asyncio.run(sync(athena, pace=0))
    assert result.checked == 25 and (result.closed, result.held) == (2, 3)  # a quarter of its own five, plus two
    [held] = audits(athena, "helpdesk.closes_held")
    assert held.detail["connector"] == "other" and held.detail["checked"] == 3


def test_a_bring_in_that_lost_its_lease_leaves_the_new_holders_memory_alone(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=300)
    athena = build(tmp_path, monkeypatch)
    theirs = {"seen": {"99": {"box": "1", "u": "x", "at": time.time()}}, "unfinished": {}}

    def taken_over():
        athena.db.kv_set(helpdesk_sync.NS, "bring_in_lease", {"by": "other-host:2", "at": time.time(), "since": time.time()})
        athena.db.kv_set(helpdesk_sync.NS, "passed:freescout", theirs)  # the new holder's own pass, remembered
        return NOT_FOUND

    answering(monkeypatch, {"11": taken_over})
    found = bring(athena)
    assert passed_kept(athena) == theirs
    assert found.errors == 2  # the read, then the lease


def test_two_bring_ins_taking_the_lease_at_the_same_moment_dont_both_get_it(tmp_path, monkeypatch, fake):
    desk(fake)
    athena = build(tmp_path, monkeypatch)
    real = helpdesk_sync._lease_row
    raced = [False]

    def read_then_lose_the_race(athena_):
        got = real(athena_)
        if not raced[0]:  # the other process writes the lease between this one's read and its write
            raced[0] = True
            athena.db.kv_set(helpdesk_sync.NS, "bring_in_lease", {"by": "other-host:2", "at": time.time(), "since": time.time()})
        return got

    monkeypatch.setattr(helpdesk_sync, "_lease_row", read_then_lose_the_race)
    fake.calls.clear()
    lost = bring(athena)
    assert lost.busy and lost.busy.startswith("other-host:2") and lost.brought == [] and fake.reads() == []
    assert athena.db.kv_get(helpdesk_sync.NS, "bring_in_lease")["by"] == "other-host:2"


def test_with_the_flag_off_the_daily_summary_reads_as_before(tmp_path, monkeypatch, fake):
    athena = taken_in(tmp_path, monkeypatch, fake, on=False)
    last = asyncio.run(helpdesk_sync.daily(athena))
    assert set(last) == {"at", "ok", "checked", "changed", "gone", "errors"}
    athena.config.features.update(ON)
    athena.db.kv_set(helpdesk_sync.NS, "daily", None)
    assert {"closed", "held", "not_found"} <= set(asyncio.run(helpdesk_sync.daily(athena)))


# ----- fourth review ----------------------------------------------------------------------------------------------------


def cli_runs(monkeypatch, athena, calls: dict[str, tuple[str, dict[str, Any]]], first: str, extra: list[Any] | None = None) -> None:
    """Each case's run is a CLI model's (providers/cli.py): it registers on the one bridge socket every run in the
    process shares (run_bridge.py) and makes its tool call through it. With two runs, the one on `first` opens first and
    calls last, so the two overlap."""
    from athena.run_bridge import bridge
    from test_run_bridge import ask_bridge

    opened, called = asyncio.Event(), asyncio.Event()

    async def run(key: str, task: str, ctx: ToolContext, **kw: Any) -> None:
        leads, both = ctx.case_id == first, len(calls) > 1
        if both and not leads:
            await opened.wait()
        b = bridge()
        host, port, token = await b.open(athena.toolbox, ctx, extra, None)
        try:
            if both and leads:
                opened.set()
                await called.wait()
            name, arguments = calls[ctx.case_id]
            [answer] = await ask_bridge(host, port, {"token": token, "op": "call", "name": name, "arguments": arguments})
            assert not answer["is_error"], answer
        finally:
            if not leads:
                called.set()
            await b.close(token)
        return None

    monkeypatch.setattr(athena, "_guarded_run", run)


@pytest.mark.parametrize("opens_first", ["background", "other"])
def test_through_the_shared_bridge_only_the_background_runs_reply_is_held_whichever_run_opened_it(tmp_path, monkeypatch, fake,
                                                                                                  opens_first):
    for cid in (11, 12):
        conversation(fake, cid, minutes_ago=600)
    athena = build(tmp_path, monkeypatch, ack=False)
    bring(athena)
    ch = team_channel(athena)
    got = cases_by_ref(athena)
    background, other = got["11"].id, got["12"].id  # both brought in, both customers still waiting
    cli_runs(monkeypatch, athena, {
        background: ("draft_reply", {"case_id": background, "body": "Thanks for waiting, here is the fix."}),
        other: ("draft_resolution", {"case_id": other, "body": "Fixed in 2.4.", "root_cause": "A cache key.",
                                     "evidence": ["The changelog for 2.4"]}),
    }, first=background if opens_first == "background" else other)

    async def overlapping() -> None:  # the attention loop's run, and a run nobody marked as background
        await asyncio.gather(athena.work_case(background, background=True), athena.work_case(other))

    asyncio.run(overlapping())
    assert [a.case_id for a in audits(athena, "draft.notice_held")] == [background]
    assert [other in text for text in cards(ch)] == [True]
    with athena.db.session() as s:
        assert {d.case_id: d.kind for d in s.scalars(select(Draft).where(Draft.status == "pending"))} \
            == {background: "reply", other: "resolution"}  # both wait for a person, as always
    assert ch.sent == [] and posted(fake) == []


def test_a_person_asking_through_the_bridge_a_background_run_opened_gets_a_card(tmp_path, monkeypatch, fake):
    for cid in (11, 12):
        conversation(fake, cid, minutes_ago=600)
    athena = build(tmp_path, monkeypatch, ack=False)
    bring(athena)
    ch = team_channel(athena)
    got = cases_by_ref(athena)
    background, asked = got["11"].id, got["12"].id
    cli_runs(monkeypatch, athena, {background: ("draft_reply", {"case_id": background, "body": "Here is the fix."}),
                                   asked: ("draft_reply", {"case_id": asked, "body": "Here is the fix."})}, first=background)
    person = ToolContext(origin="web", operator="alex", actor="alex", case_id=asked)

    async def overlapping() -> None:
        await asyncio.gather(athena.work_case(background, background=True), athena.work_case(asked, ctx=person))

    asyncio.run(overlapping())
    assert [a.case_id for a in audits(athena, "draft.notice_held")] == [background]
    assert [asked in text for text in cards(ch)] == [True]


@pytest.mark.parametrize("kind", ["dev_issue", "action", "team_message"])
def test_a_background_run_on_a_brought_in_ticket_still_tells_the_team_of_anything_but_a_customer_reply(tmp_path, monkeypatch, fake, kind):
    from athena.connectors.github import GitHub
    from athena.policy import Level
    from athena.tooling import Tool, schema

    conversation(fake, 11, minutes_ago=600)
    athena = build(tmp_path, monkeypatch, ack=False)
    bring(athena)
    ch = team_channel(athena)
    athena.connectors.add(GitHub("github", {"repo": "acme/support", "token": "fake-token"}, athena.connectors.get("freescout").ctx))
    case_id = cases_by_ref(athena)["11"].id

    async def restart(i: dict[str, Any], ctx: ToolContext) -> str:
        return "restarted"

    restart_site = Tool("restart_site", "Restart the customer's site (test).", schema({"site": {"type": "string"}}), restart,
                        level=Level.PRIVILEGED, source="test")
    call = {"dev_issue": ("escalate_to_engineering", {"case_id": case_id, "title": "Export fails", "body": "Since 2.4."}),
            "action": ("restart_site", {"site": "shop.example.com"}),
            "team_message": ("notify_team", {"message": f"Case {case_id} needs a person who knows exports."})}[kind]
    cli_runs(monkeypatch, athena, {case_id: call}, first=case_id, extra=[restart_site])
    asyncio.run(athena.work_case(case_id, background=True))
    assert audits(athena, "draft.notice_held") == []
    told = [text for text, _ in ch.notices if case_id in text or "exports" in text]
    assert len(told) == 1 and len(cards(ch)) == (0 if kind == "team_message" else 1)
    assert ch.sent == [] and posted(fake) == []


def test_off_hours_shift_start_posts_nothing_for_each_brought_in_draft_but_a_polled_tickets_draft_keeps_its_card(
        tmp_path, monkeypatch, fake):
    from athena import coverage

    for cid in range(101, 131):
        conversation(fake, cid, minutes_ago=600)
    athena = build(tmp_path, monkeypatch, ack=False)
    athena.config.features["off_hours"] = True
    athena.config.off_hours.holding_reply = False
    alone = [True]
    monkeypatch.setattr(coverage, "alone", lambda athena_, product=None, at=None: coverage.active(athena_) and alone[0])
    assert len(bring(athena).brought) == 30
    conversation(fake, 200, minutes_ago=20)
    poll(athena)
    ch = team_channel(athena)
    got = cases_by_ref(athena)
    brought = [got[str(cid)].id for cid in range(101, 131)]
    polled = got["200"].id
    drafting(athena, [*brought, polled])

    async def overnight() -> None:
        for case_id in [*brought, polled]:
            await athena.work_case(case_id, background=True)

    asyncio.run(overnight())
    night = len(ch.notices)
    assert [polled in text for text in cards(ch)] == [True]

    alone[0] = False  # the shift starts
    for _ in range(4):  # more than enough ticks for 31 cases at MAX_CARDS a product a tick
        asyncio.run(athena.offhours.tick())
    morning = ch.notices[night:]
    assert len(morning) == 2  # one shift-start message and one approval card, both for the polled ticket
    assert morning[1][1] is not None and polled in morning[1][0]
    settled(athena)
    assert asyncio.run(athena.dispatcher.notify_brought_in_drafts()) == 30
    assert len(ch.notices) == night + 3 and "30 brought-in tickets" in ch.notices[-1][0]
    asyncio.run(athena.offhours.tick())
    assert len(ch.notices) == night + 3

    thread(fake, 101, "customer", minutes_ago=-1)  # a customer writes again: that case's draft is the team's to see
    poll(athena)
    drafting(athena, [brought[0]])
    alone[0] = True
    asyncio.run(athena.work_case(brought[0], background=True))
    alone[0] = False
    asyncio.run(athena.offhours.tick())
    assert any(brought[0] in text for text, draft in ch.notices[night + 3:] if draft is not None)


def two_messages_one_failing(tmp_path, monkeypatch, fake, *, untimed: bool = False):
    """Ticket 11 with two customer messages: the bring-in's first lands, its second fails and waits for intake's retry.
    `untimed`: FreeScout gives the second no time."""
    conversation(fake, 11, minutes_ago=300)
    thread(fake, 11, "customer", minutes_ago=250)
    if untimed:
        fake.convs[11]["threads"][-1].pop("createdAt")
    athena = build(tmp_path, monkeypatch, ack=False)
    seen = [0]

    async def second_fails(ev):
        if ev.event_type == "case.message.received":
            seen[0] += 1
            if seen[0] == 2:
                raise RuntimeError("the database is locked")
        return None

    athena.intake.interceptors.append(second_fails)
    bring(athena)
    case = cases_by_ref(athena)["11"]
    assert inbound(athena, case.id) == 1
    return athena, case.id


def retried(athena) -> None:
    with athena.db.session() as s:
        for e in s.scalars(select(Event).where(Event.processed_at.is_(None))):
            e.created_at = now() - timedelta(minutes=2)
    asyncio.run(athena.retry_unprocessed())


def test_intakes_retry_of_a_message_the_bring_in_read_never_reopens_a_case_a_person_closed(tmp_path, monkeypatch, fake):
    from athena import closing

    athena, case_id = two_messages_one_failing(tmp_path, monkeypatch, fake)
    with athena.db.session() as s:
        closing.close(s.get(Case, case_id), actor="helpdesk:test", identity=None)
    retried(athena)
    with athena.db.session() as s:
        case = s.get(Case, case_id)
        assert case.status == "closed"
    assert inbound(athena, case_id) == 2  # the message is kept
    [kept] = audits(athena, "case.message_kept")
    assert kept.case_id == case_id and kept.detail["status"] == "closed"
    assert audits(athena, "case.reopened") == []

    thread(fake, 11, "customer", minutes_ago=-1)  # the customer really writes again: that reopens it, as always
    poll(athena)
    assert cases_by_ref(athena)["11"].status not in ("closed", "resolved") and inbound(athena, case_id) == 3


def test_the_pass_that_finishes_a_case_leaves_its_mark_and_the_customers_new_word_alone(tmp_path, monkeypatch, fake):
    athena, case_id = half_built(tmp_path, monkeypatch, fake)
    mark = dict(cases_by_ref(athena)["11"].meta[BROUGHT_IN])
    thread(fake, 11, "message", minutes_ago=-0.5)  # after the bring-in, the team answers and the customer writes again
    thread(fake, 11, "customer", minutes_ago=-1)
    poll(athena)
    case = cases_by_ref(athena)["11"]
    assert case.meta[BROUGHT_IN].get("wrote_after") and not brought_in_quiet(case)
    waited_out(athena)
    assert bring(athena).brought == ["11"]
    case = cases_by_ref(athena)["11"]
    assert case.meta[BROUGHT_IN]["at"] == mark["at"] and case.meta[BROUGHT_IN].get("wrote_after")
    assert not brought_in_quiet(case)


def test_a_new_message_the_finishing_pass_reads_first_is_the_customer_writing_again(tmp_path, monkeypatch, fake):
    athena, case_id = half_built(tmp_path, monkeypatch, fake)
    assert brought_in_quiet(cases_by_ref(athena)["11"])
    thread(fake, 11, "customer", minutes_ago=-1)  # written after the bring-in; no poll takes it in first
    waited_out(athena)
    assert bring(athena).brought == ["11"]
    case = cases_by_ref(athena)["11"]
    assert inbound(athena, case_id) == 3 and case.meta[BROUGHT_IN].get("wrote_after") and not brought_in_quiet(case)


def test_with_the_helpdesks_clock_ahead_a_new_customer_message_still_ends_the_quiet(tmp_path, monkeypatch, fake):
    from athena.connectors.freescout import CLOCK_SKEW

    ahead = CLOCK_SKEW.total_seconds() / 60
    conversation(fake, 11, minutes_ago=-ahead)  # FreeScout's clock runs two minutes ahead of Athena's
    athena = build(tmp_path, monkeypatch, ack=False)
    bring(athena)
    case = cases_by_ref(athena)["11"]
    assert brought_in_quiet(case) and not case.meta[BROUGHT_IN].get("wrote_after")
    thread(fake, 11, "customer", minutes_ago=-ahead - 1)  # a minute later by FreeScout's clock, the customer writes again
    poll(athena)
    case = cases_by_ref(athena)["11"]
    assert inbound(athena, case.id) == 2 and case.meta[BROUGHT_IN].get("wrote_after") and not brought_in_quiet(case)


def test_the_approvals_page_reaches_every_draft_the_notice_counts(tmp_path, monkeypatch, fake):
    from test_approvals_e2e_r9 import signed_in

    conversation(fake, 11, minutes_ago=600)
    athena = build(tmp_path, monkeypatch, ack=False)
    bring(athena)
    case_id = cases_by_ref(athena)["11"].id
    ids = [athena.dispatcher.create_draft(kind="reply", body=f"Answer {n}", case_id=case_id, required_level=3,
                                          thread_key=f"{case_id}:reply:{n}").id for n in range(60)]
    c = signed_in(athena, "alex@example.com")
    page = c.get("/approvals").text
    assert sum(f"/ui/drafts/{i}/approve" in page for i in ids) == 50
    assert "10 more waiting" in page and 'href="/approvals?all=1"' in page
    everything = c.get("/approvals?all=1").text
    assert sum(f"/ui/drafts/{i}/approve" in everything for i in ids) == 60 and "more waiting" not in everything


def held_one(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=600)
    athena = build(tmp_path, monkeypatch, ack=False)
    bring(athena)
    ch = team_channel(athena)
    case_id = cases_by_ref(athena)["11"].id
    drafting(athena, [case_id])
    asyncio.run(athena.work_case(case_id, background=True))
    assert len(audits(athena, "draft.notice_held")) == 1
    settled(athena)
    return athena, ch, case_id


def test_the_notices_day_is_the_teams_own(tmp_path, monkeypatch, fake):
    from datetime import datetime

    from athena import dispatch

    athena, ch, _ = held_one(tmp_path, monkeypatch, fake)
    athena.config.timezone = "Asia/Dhaka"  # UTC+6
    athena.db.kv_set(BROUGHT_IN_NS, "sent", "2026-12-23")  # the notice went at 18:00 in Dhaka on the 23rd
    monkeypatch.setattr(dispatch, "now", lambda: datetime(2026, 12, 23, 19, 0))  # 01:00 on the 24th in Dhaka
    assert asyncio.run(athena.dispatcher.notify_brought_in_drafts()) == 1
    assert athena.db.kv_get(BROUGHT_IN_NS, "sent") == "2026-12-24"

    athena.db.kv_set(BROUGHT_IN_NS, "held", {"cases": [cases_by_ref(athena)["11"].id], "first": 0, "last": 0})
    athena.config.timezone = "America/Los_Angeles"  # UTC-8: 03:00 UTC on the 24th is still the 23rd there
    athena.db.kv_set(BROUGHT_IN_NS, "sent", "2026-12-23")
    monkeypatch.setattr(dispatch, "now", lambda: datetime(2026, 12, 24, 3, 0))
    assert asyncio.run(athena.dispatcher.notify_brought_in_drafts()) is None


def test_a_held_draft_a_person_edits_is_still_counted(tmp_path, monkeypatch, fake):
    athena, ch, case_id = held_one(tmp_path, monkeypatch, fake)
    [draft] = [d for d in athena.dispatcher.pending(None) if d.case_id == case_id]
    athena.dispatcher.edit(draft.id, body="Thanks for waiting. The fix is in 2.4.", editor="alex")
    assert asyncio.run(athena.dispatcher.notify_brought_in_drafts()) == 1
    assert "1 brought-in ticket has a draft" in ch.notices[-1][0]


def test_the_held_list_is_kept_when_the_notice_fails(tmp_path, monkeypatch, fake):
    athena, ch, _ = held_one(tmp_path, monkeypatch, fake)
    real = athena.dispatcher.notify_team

    async def down(*a: Any, **kw: Any) -> None:
        raise RuntimeError("the process stopped")

    monkeypatch.setattr(athena.dispatcher, "notify_team", down)
    with pytest.raises(RuntimeError):
        asyncio.run(athena.dispatcher.notify_brought_in_drafts())
    monkeypatch.setattr(athena.dispatcher, "notify_team", real)
    assert asyncio.run(athena.dispatcher.notify_brought_in_drafts()) == 1
    assert "1 brought-in ticket has a draft" in ch.notices[-1][0]


# ----- helpdesk time against the mark's newest (round 5) ----------------------------------------------------------------


def test_a_new_message_the_finishing_pass_failed_to_store_reopens_a_case_a_person_closed_when_intake_retries_it(
        tmp_path, monkeypatch, fake):
    from athena import closing

    athena, case_id = half_built(tmp_path, monkeypatch, fake)
    new = thread(fake, 11, "customer", minutes_ago=-1)  # the customer writes again; the finishing pass reads it first

    async def new_fails(ev):
        if ev.event_type == "case.message.received" and ev.payload.get("external_message_id") == str(new):
            raise RuntimeError("the database is locked")
        return None

    athena.intake.interceptors[:] = [new_fails]
    waited_out(athena)
    bring(athena)
    assert inbound(athena, case_id) == 2
    kept = len(audits(athena, "case.message_kept"))  # the finishing pass's old message, kept on the open case
    with athena.db.session() as s:  # a person closes the case before intake's retry stores the new message
        closing.close(s.get(Case, case_id), actor="helpdesk:test", identity=None)
    athena.intake.interceptors[:] = []
    retried(athena)
    case = cases_by_ref(athena)["11"]
    assert inbound(athena, case_id) == 3 and case.status not in ("closed", "resolved") and case.needs_attention
    assert len(audits(athena, "case.message_kept")) == kept and len(audits(athena, "case.reopened")) == 1


@pytest.mark.parametrize("skew", ["behind", "ahead"])
def test_risk_flags_tell_old_from_new_by_the_helpdesks_own_times(tmp_path, monkeypatch, fake, skew):
    from athena.connectors.freescout import CLOCK_SKEW
    from athena.db_flags import CaseFlag

    ahead = CLOCK_SKEW.total_seconds() / 60 if skew == "ahead" else -1.5  # FreeScout's clock two minutes ahead, or 1.5 behind
    conversation(fake, 11, minutes_ago=-ahead if skew == "ahead" else 300)  # ahead: written just now, stored as now
    fake.convs[11]["threads"][0]["body"] = "I want a refund and I will talk to my lawyer"
    athena = build(tmp_path, monkeypatch)
    bring(athena)
    asyncio.run(athena.riskflags._scan_messages(now()))
    assert count(athena, CaseFlag) == 0  # the message read in is old news
    thread(fake, 11, "customer", minutes_ago=-ahead - 0.5)  # half a minute later by FreeScout's clock, the customer writes again
    fake.convs[11]["threads"][-1]["body"] = "Still nothing. I want a refund, or my lawyer will hear about it."
    poll(athena)
    asyncio.run(athena.riskflags._scan_messages(now()))
    with athena.db.session() as s:
        assert sorted(f.type for f in s.scalars(select(CaseFlag))) == ["legal", "refund"]


def test_intakes_retry_of_an_old_message_leaves_a_case_waiting_on_the_customer_as_it_is(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=300)
    thread(fake, 11, "customer", minutes_ago=250)
    thread(fake, 11, "message", minutes_ago=200)  # the team answered last: the case waits on the customer
    athena = build(tmp_path, monkeypatch, ack=False)
    seen = [0]

    async def second_fails(ev):
        if ev.event_type == "case.message.received":
            seen[0] += 1
            if seen[0] == 2:
                raise RuntimeError("the database is locked")
        return None

    athena.intake.interceptors.append(second_fails)
    bring(athena)
    case = cases_by_ref(athena)["11"]
    assert case.status == "awaiting_customer" and inbound(athena, case.id) == 1
    retried(athena)
    case = cases_by_ref(athena)["11"]
    assert case.status == "awaiting_customer" and not case.needs_attention and case.waiting_since is None
    assert inbound(athena, case.id) == 2
    [kept] = audits(athena, "case.message_kept")
    assert kept.detail["status"] == "awaiting_customer"


# ----- a second review (round 5) ----------------------------------------------------------------------------------------


def test_a_close_held_for_a_later_pass_leaves_the_case_as_it_is(tmp_path, monkeypatch, fake):
    athena = taken_in(tmp_path, monkeypatch, fake)
    for cid in (11, 12, 13, 14, 15):
        fake.convs[cid]["state"] = "deleted"  # deleted in FreeScout, and closed there too
        set_status(fake, cid, "closed")
    result = asyncio.run(sync(athena, pace=0))
    assert (result.closed, result.held) == (2, 3)
    got = cases_by_ref(athena).values()
    closed = [c for c in got if c.status == "closed"]
    assert len(closed) == 2 and {c.meta["closed_by_check"]["reason"] for c in closed} == {"deleted"}
    assert sorted(c.status for c in got if c.status != "closed") == ["new", "new", "new"]  # held: not closed another way


def test_a_case_held_from_closing_as_moved_takes_in_nothing_from_the_mailbox_it_moved_to(tmp_path, monkeypatch, fake):
    athena = taken_in(tmp_path, monkeypatch, fake)
    for cid in (11, 12, 13, 14, 15):
        fake.convs[cid]["mailboxId"] = 3  # all moved to Billing, a mailbox not brought in, still open, answered there
        thread(fake, cid, "message", minutes_ago=5, first="Billing")
        set_status(fake, cid, "pending")
    result = asyncio.run(sync(athena, pace=0))
    assert (result.closed, result.held) == (2, 3)
    held = [c for c in cases_by_ref(athena).values() if c.status != "closed"]
    assert len(held) == 3 and {c.status for c in held} == {"new"}  # nothing from Billing was recorded on them
    with athena.db.session() as s:
        assert s.scalar(select(func.count()).select_from(Message).where(Message.case_id.in_([c.id for c in held]),
                                                                       Message.direction != "inbound")) == 0


@pytest.mark.parametrize("start", ["closed", "awaiting_customer"])
def test_a_live_message_in_the_same_second_as_the_newest_read_in_is_the_customer_writing_again(tmp_path, monkeypatch, fake, start):
    from athena import closing

    conversation(fake, 11, minutes_ago=300)
    if start == "awaiting_customer":
        thread(fake, 11, "message", minutes_ago=200)  # the team answered last: the case waits on the customer
    athena = build(tmp_path, monkeypatch, ack=False)
    bring(athena)
    case = cases_by_ref(athena)["11"]
    if start == "closed":
        with athena.db.session() as s:
            closing.close(s.get(Case, case.id), actor="helpdesk:test", identity=None)
    assert cases_by_ref(athena)["11"].status == start
    same = fake.convs[11]["threads"][0]["createdAt"]  # FreeScout's times have whole seconds: the same second as `newest`
    assert parse_time(same) == parse_time(case.meta[BROUGHT_IN]["newest"])
    tid = thread(fake, 11, "customer", minutes_ago=0)
    next(t for t in fake.convs[11]["threads"] if t["id"] == tid)["createdAt"] = same
    poll(athena)
    case = cases_by_ref(athena)["11"]
    assert inbound(athena, case.id) == 2 and case.status not in ("closed", "resolved", "awaiting_customer")
    assert audits(athena, "case.message_kept") == []


def test_a_ticket_created_since_the_last_poll_is_left_to_the_poll(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=5)
    athena = build(tmp_path, monkeypatch, ack=False)
    poll(athena)  # the mailbox has a poll cursor: new tickets are the poll's
    assert athena.connectors.get("freescout").cursor("mailboxes", {}).get("1", {}).get("since")
    conversation(fake, 12, minutes_ago=1)  # created a minute ago: new, not from before Athena was connected
    fake.convs[12]["createdAt"] = at(1)
    conversation(fake, 13, minutes_ago=900)  # created long ago
    fake.convs[13]["createdAt"] = at(900)
    conversation(fake, 14, minutes_ago=1)  # no readable creation time: not skipped
    fake.convs[14]["createdAt"] = "sometime"
    found = bring(athena)
    assert sorted(found.brought) == ["13", "14"] and "12" not in cases_by_ref(athena)
    poll(athena)
    case = cases_by_ref(athena)["12"]
    assert BROUGHT_IN not in (case.meta or {}) and case.needs_attention  # an ordinary new ticket


def test_without_a_poll_cursor_a_ticket_created_just_now_is_brought_in(tmp_path, monkeypatch, fake):
    conversation(fake, 12, minutes_ago=1)
    fake.convs[12]["createdAt"] = at(1)
    athena = build(tmp_path, monkeypatch, ack=False)
    assert bring(athena).brought == ["12"]


def test_the_days_summary_keeps_the_checks_errors_after_the_bring_in(tmp_path, monkeypatch, fake):
    athena = taken_in(tmp_path, monkeypatch, fake)
    answering(monkeypatch, {"11": (500, JSON, b"{}")})  # one case's read fails in the check; the bring-in has no error
    last = asyncio.run(helpdesk_sync.daily(athena))
    assert last["errors"] == 1
    assert (last["sync_errors"], last["bring_in_errors"]) == (1, 0)
    assert helpdesk_sync.last_run(athena)["errors"] == 1
    athena.db.kv_set(helpdesk_sync.NS, "last", {**last, "busy": "another process"})  # its bring-in found another running
    asyncio.run(helpdesk_sync.bring_in_again(athena))
    again = helpdesk_sync.last_run(athena)
    assert (again["errors"], again["sync_errors"], again["bring_in_errors"]) == (1, 1, 0) and "busy" not in again


def test_a_429_on_the_mailbox_list_before_a_close_stops_the_check(tmp_path, monkeypatch, fake):
    athena = taken_in(tmp_path, monkeypatch, fake)
    for cid in (11, 12, 13, 14, 15):
        fake.convs[cid]["state"] = "deleted"
    answering(monkeypatch, {"/api/mailboxes": (429, {"retry-after": "600", **JSON}, b"{}")})
    fake.calls.clear()
    result = asyncio.run(sync(athena, pace=0))
    assert result.errors == 1 and result.closed == 0 and len(fake.reads()) == 1  # nothing read after FreeScout asked to slow down
    assert fake.calls[-1].url.path == "/api/mailboxes"
    assert {c.status for c in cases_by_ref(athena).values()} == {"new"}
    [held] = audits(athena, "helpdesk.closes_held")
    assert "slow down" in held.detail["why"]


def test_a_short_429_on_a_later_page_of_the_open_listing_asks_again_for_that_page_only(tmp_path, monkeypatch, fake):
    from athena.connectors import freescout as fs_mod

    desk(fake)
    monkeypatch.setattr(fs_mod, "PAGE_SIZE", 1)
    athena = build(tmp_path, monkeypatch)
    real = FakeFreeScout.__call__
    once = [True]

    def busy_once(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/conversations" and request.url.params.get("page") == "2" and once[0]:
            once[0] = False
            self.calls.append(request)
            return httpx.Response(429, headers={"retry-after": "0"}, json={"message": "slow down"})
        return real(self, request)

    monkeypatch.setattr(FakeFreeScout, "__call__", busy_once)
    found = bring(athena, mailbox="1")
    assert [r.url.params.get("page") for r in fake.listed("1")] == ["1", "2", "2", "3"]
    assert found.errors == 0 and found.mailboxes["freescout:1"]["open"] == 3


def test_the_open_listing_drops_merged_tickets_and_lists_each_ticket_once(tmp_path, monkeypatch, fake):
    from athena.connectors import freescout as fs_mod

    desk(fake)  # Klasio's open tickets, newest first: 14, 12, 11
    monkeypatch.setattr(fs_mod, "PAGE_SIZE", 1)
    athena = build(tmp_path, monkeypatch)
    conn = athena.connectors.get("freescout")
    real = FakeFreeScout.__call__

    def updated_meanwhile(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/conversations" and request.url.params.get("page") == "2":
            set_status(self, 11, "active")  # 11 is updated while the listing pages: 14 comes round again on page 2
        return real(self, request)

    monkeypatch.setattr(FakeFreeScout, "__call__", updated_meanwhile)
    rows, _ = asyncio.run(conn.open_conversations("1"))
    assert [r["id"] for r in rows] == ["14", "12"]
    monkeypatch.setattr(FakeFreeScout, "__call__", real)
    fake.convs[12]["mergedIntoId"] = 11
    rows, _ = asyncio.run(conn.open_conversations("1"))
    assert [r["id"] for r in rows] == ["11", "14"]  # 12 lives on in the ticket it was merged into


@pytest.mark.parametrize("when", ["missing", "unreadable"])
def test_a_brought_in_message_with_no_readable_time_raises_no_risk_flag(tmp_path, monkeypatch, fake, when):
    from athena.db_flags import CaseFlag

    conversation(fake, 11, minutes_ago=300)
    if when == "missing":
        fake.convs[11]["threads"][0].pop("createdAt")
    else:
        fake.convs[11]["threads"][0]["createdAt"] = "sometime"
    fake.convs[11]["threads"][0]["body"] = "I want a refund and I will talk to my lawyer"
    athena = build(tmp_path, monkeypatch)
    bring(athena)
    asyncio.run(athena.riskflags._scan_messages(now()))
    assert count(athena, CaseFlag) == 0  # read in from before: old news, like a timed one
    mark = cases_by_ref(athena)["11"].meta[BROUGHT_IN]
    assert mark[helpdesk_sync.UNTIMED_READ] == [str(fake.convs[11]["threads"][0]["id"])]
    # The customer writes again. FreeScout's times have whole seconds: this one is a few seconds on, so it doesn't fall
    # in the same second as the bring-in's own.
    thread(fake, 11, "customer", minutes_ago=-0.05)
    fake.convs[11]["threads"][-1]["body"] = "Still nothing. I want a refund, or my lawyer will hear about it."
    poll(athena)
    asyncio.run(athena.riskflags._scan_messages(now()))
    with athena.db.session() as s:
        assert sorted(f.type for f in s.scalars(select(CaseFlag))) == ["legal", "refund"]


# ----- round 6: the `assignees` setting (#168) holds for the bring-in too -------------------------------------------------

SAM = {"id": 7, "firstName": "Sam", "lastName": "Teammate", "email": "sam@example.com"}
LEE = {"id": 12, "firstName": "Lee", "lastName": "Teammate", "email": "lee@example.com"}


def read_says(monkeypatch, cid: int, **fields: Any) -> None:
    """FreeScout's read of one conversation says something its listing didn't (it changed in between)."""
    real = FakeFreeScout.__call__

    def answer(self, request: httpx.Request) -> httpx.Response:
        got = real(self, request)
        if request.url.path == f"/api/conversations/{cid}":
            return httpx.Response(got.status_code, json={**got.json(), **fields})
        return got

    monkeypatch.setattr(FakeFreeScout, "__call__", answer)


def test_the_bring_in_takes_in_no_ticket_the_poll_leaves_to_someone_else(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=600)
    set_status(fake, 11, "active", assignee=SAM)
    athena = build(tmp_path, monkeypatch, ack=False, assignees=[-1, 12])
    poll(athena)
    assert "11" not in cases_by_ref(athena)
    bring(athena)
    assert "11" not in cases_by_ref(athena)


def test_a_ticket_assigned_to_someone_left_out_costs_no_read_and_none_of_the_cap_and_isnt_missing(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=600)
    set_status(fake, 11, "active", assignee=SAM)  # someone else's
    conversation(fake, 12, minutes_ago=500)
    set_status(fake, 12, "active", assignee=LEE)  # someone on the list
    conversation(fake, 14, minutes_ago=400)  # FreeScout names no owner: taken, as the poll takes it
    conversation(fake, 15, minutes_ago=300)
    set_status(fake, 15, "pending", assignee=None)  # nobody's: -1 is on the list
    athena = build(tmp_path, monkeypatch, ack=False, assignees=[-1, 12])
    dry = bring(athena, dry_run=True)
    assert sorted(dry.brought) == ["12", "14", "15"] and dry.left == 0
    fake.calls.clear()
    found = bring(athena, limit=3)
    assert sorted(found.brought) == ["12", "14", "15"] and found.left == 0 and found.errors == 0
    assert "11" not in fake.reads() and "11" not in cases_by_ref(athena)
    entry = found.mailboxes["freescout:1"]
    assert (entry["open"], entry["with_case"], entry["others"]) == (3, 3, 1)
    rows = {r["title"]: r for g in health.collect(athena)["groups"] for r in g["rows"] if r["title"].startswith("Open tickets")}
    klasio = rows["Open tickets · Klasio desk"]
    assert klasio["value"] == "OK"  # someone else's ticket isn't one missing
    assert klasio["poll"] == "3 open in FreeScout · 3 with a case · 1 more assigned to people this connection leaves out"
    assert bring(athena).brought == [] and "11" not in cases_by_ref(athena)

    # Sam is added to the list: his ticket comes in, though nothing changed on it in FreeScout.
    athena.connectors.get("freescout").settings["assignees"] = [-1, 7, 12]
    assert bring(athena).brought == ["11"]


def test_a_ticket_given_to_someone_left_out_between_its_listing_and_its_read_comes_in_once_the_list_widens(
        tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=600)  # FreeScout's listing names no owner
    read_says(monkeypatch, 11, assignee=SAM)  # its read does: Sam, who isn't on the list
    athena = build(tmp_path, monkeypatch, ack=False, assignees=[-1, 12])
    found = bring(athena)
    assert found.brought == [] and found.errors == 0 and "11" not in cases_by_ref(athena)
    assert count(athena, Event) == 0  # nothing of it was taken in
    fake.calls.clear()
    again = bring(athena)
    assert again.brought == [] and fake.reads() == []  # unchanged and still someone else's: not read again
    athena.connectors.get("freescout").settings["assignees"] = [-1, 7, 12]
    assert bring(athena).brought == ["11"]  # its `updatedAt` didn't move, and it still comes in


def test_a_half_built_case_whose_ticket_went_to_someone_left_out_takes_nothing_more_in_and_runs_no_draft(
        tmp_path, monkeypatch, fake):
    athena, case_id = half_built(tmp_path, monkeypatch, fake)
    conn = athena.connectors.get("freescout")
    conn.settings["assignees"] = [-1, 12]
    set_status(fake, 11, "active", assignee=SAM)
    waited_out(athena)
    fake.calls.clear()
    found = bring(athena)
    assert found.brought == [] and "11" not in fake.reads()
    assert inbound(athena, case_id) == 1  # its second message isn't taken in
    case = cases_by_ref(athena)["11"]
    assert case.status not in ("closed", "resolved") and case.waiting_since is None and not case.needs_attention
    queued, _ = athena.attention_queue()
    assert case_id not in {c.id for c in athena._worth_working(queued)}  # no draft is run for it
    [dropped] = audits(athena, "case.bring_in_dropped")
    assert dropped.case_id == case_id and dropped.detail["owner"] == 7 and "assignees" in dropped.detail["why"]
    bring(athena)
    assert len(audits(athena, "case.bring_in_dropped")) == 1  # said once

    set_status(fake, 11, "active", assignee=LEE)  # back to someone on the list: the case is finished
    assert bring(athena).brought == ["11"] and inbound(athena, case_id) == 2
    assert cases_by_ref(athena)["11"].waiting_since is not None


# ----- round 6: what is left to the poll is what the poll has yet to reach (follow-up A) -----------------------------------


def dated(fake, cid: int, minutes_ago: float, *, mailbox: int = 1, status: str = "active") -> None:
    """A ticket FreeScout created and last changed `minutes_ago`, by its own clock."""
    conversation(fake, cid, minutes_ago=minutes_ago, mailbox=mailbox)
    fake.convs[cid].update(status=status, createdAt=at(minutes_ago), updatedAt=at(minutes_ago))


def test_tickets_the_poll_has_yet_to_reach_are_left_to_it_however_old_they_are(tmp_path, monkeypatch, fake):
    dated(fake, 10, 60)
    athena = build(tmp_path, monkeypatch, ack=False, max_reads=2)
    poll(athena)  # the mailbox's cursor
    for cid, minutes in zip(range(11, 17), (28, 27, 26, 25, 24, 23), strict=True):
        dated(fake, cid, minutes)
    poll(athena)  # two reads: the two oldest
    assert set(cases_by_ref(athena)) == {"10", "11", "12"}
    assert bring(athena).brought == []  # the next polls take the rest, as new tickets
    poll(athena)
    poll(athena)
    cases = cases_by_ref(athena)
    assert set(cases) == {str(cid) for cid in range(10, 17)}
    assert not [ref for ref, case in cases.items() if BROUGHT_IN in (case.meta or {})]


def test_on_a_mailboxs_first_tick_the_bring_in_takes_what_the_first_poll_left_however_new(tmp_path, monkeypatch, fake):
    from athena.connectors import freescout as fs_mod

    monkeypatch.setattr(fs_mod, "FIRST_POLL", 2)
    dated(fake, 11, 5)  # past the first poll's cap: no later poll reads it (it changed before the cursor)
    dated(fake, 12, 4)
    dated(fake, 13, 3)
    dated(fake, 14, 2, status="pending")  # a poll reads no pending ticket Athena has no case for
    athena = build(tmp_path, monkeypatch, ack=False)
    poll(athena)
    assert set(cases_by_ref(athena)) == {"12", "13"}
    assert sorted(bring(athena).brought) == ["11", "14"]


def test_an_old_ticket_the_customer_just_wrote_on_again_is_left_to_the_poll(tmp_path, monkeypatch, fake):
    from athena.connectors import freescout as fs_mod

    monkeypatch.setattr(fs_mod, "FIRST_POLL", 1)
    dated(fake, 11, 40000)  # weeks old, from before Athena was connected
    dated(fake, 10, 60)
    athena = build(tmp_path, monkeypatch, ack=False)
    poll(athena)  # takes 10 only
    thread(fake, 11, "customer", minutes_ago=1)  # the customer writes on 11 again
    fake.convs[11]["updatedAt"] = at(1)
    assert "11" not in bring(athena).brought
    poll(athena)
    case = cases_by_ref(athena)["11"]
    assert BROUGHT_IN not in (case.meta or {}) and case.needs_attention  # a live ticket, with its notices


@pytest.mark.parametrize("why", ["slow", "failing", "stuck"])
def test_a_ticket_is_left_to_the_poll_only_while_a_poll_is_coming_for_it(tmp_path, monkeypatch, fake, why):
    dated(fake, 10, 300)
    athena = build(tmp_path, monkeypatch, ack=False, **({"poll_seconds": 7200} if why == "slow" else {}))
    poll(athena)
    dated(fake, 12, 120 if why == "stuck" else 1)  # past the poll's cursor
    if why == "failing":
        athena.db.kv_set("connector_poll", "freescout", {"at": now().isoformat() + "Z", "ok": False, "error": "timeout"})
    assert bring(athena).brought == ["12"]


# ----- round 6: one rule for what the bring-in read in (follow-ups B, C, D; G3, G4) ----------------------------------------


def test_intakes_retry_of_an_untimed_message_the_bring_in_read_keeps_a_case_a_person_closed(tmp_path, monkeypatch, fake):
    from athena import closing

    athena, case_id = two_messages_one_failing(tmp_path, monkeypatch, fake, untimed=True)
    with athena.db.session() as s:
        closing.close(s.get(Case, case_id), actor="helpdesk:test", identity=None)
    retried(athena)
    assert cases_by_ref(athena)["11"].status == "closed" and inbound(athena, case_id) == 2
    [kept] = audits(athena, "case.message_kept")
    assert kept.case_id == case_id and audits(athena, "case.reopened") == []


def test_intakes_retry_of_a_message_the_bring_in_read_sets_no_draft_aside(tmp_path, monkeypatch, fake):
    athena, case_id = two_messages_one_failing(tmp_path, monkeypatch, fake)
    with athena.db.session() as s:
        s.get(Case, case_id).status = "investigating"
        s.add(Draft(case_id=case_id, thread_key=f"{case_id}:reply", kind="reply", body="Hello", content_hash="reply"))
    retried(athena)
    assert inbound(athena, case_id) == 2
    with athena.db.session() as s:
        assert [d.status for d in s.scalars(select(Draft).where(Draft.case_id == case_id))] == ["pending"]


def test_a_live_message_in_the_same_second_as_the_newest_read_in_ends_the_quiet_and_is_flagged(tmp_path, monkeypatch, fake):
    from athena.db_flags import CaseFlag

    conversation(fake, 11, minutes_ago=300)
    athena = build(tmp_path, monkeypatch, ack=False)
    bring(athena)
    case = cases_by_ref(athena)["11"]
    assert case.status not in ("closed", "resolved", "awaiting_customer") and brought_in_quiet(case)
    same = fake.convs[11]["threads"][0]["createdAt"]
    tid = thread(fake, 11, "customer", minutes_ago=0)
    live = next(t for t in fake.convs[11]["threads"] if t["id"] == tid)
    live.update(createdAt=same, body="Still nothing. I want a refund, or my lawyer will hear about it.")
    poll(athena)
    case = cases_by_ref(athena)["11"]
    assert inbound(athena, case.id) == 2 and not brought_in_quiet(case)
    asyncio.run(athena.riskflags._scan_messages(now()))
    with athena.db.session() as s:
        assert sorted(f.type for f in s.scalars(select(CaseFlag))) == ["legal", "refund"]


def test_a_live_message_on_an_untimed_ticket_is_new_though_freescouts_clock_runs_behind(tmp_path, monkeypatch, fake):
    from athena.db_flags import CaseFlag

    conversation(fake, 11, minutes_ago=300)
    fake.convs[11]["threads"][0].pop("createdAt")  # the one message read in has no time
    athena = build(tmp_path, monkeypatch, ack=False)
    bring(athena)
    assert brought_in_quiet(cases_by_ref(athena)["11"])
    # The customer writes after the bring-in, and FreeScout, a minute and a half behind, dates it a minute before.
    tid = thread(fake, 11, "customer", minutes_ago=1)
    next(t for t in fake.convs[11]["threads"] if t["id"] == tid)["body"] = "I want a refund, or my lawyer will hear about it."
    poll(athena)
    case = cases_by_ref(athena)["11"]
    assert inbound(athena, case.id) == 2 and not brought_in_quiet(case)
    asyncio.run(athena.riskflags._scan_messages(now()))
    with athena.db.session() as s:
        assert sorted(f.type for f in s.scalars(select(CaseFlag))) == ["legal", "refund"]


@pytest.mark.parametrize("first", ["untimed", "ahead"])
def test_a_half_built_case_made_by_intakes_retry_keeps_its_brought_in_wait(tmp_path, monkeypatch, fake, first):
    conversation(fake, 11, minutes_ago=300)
    if first == "untimed":
        fake.convs[11]["threads"][0].pop("createdAt")
    else:  # FreeScout's clock runs two minutes ahead of Athena's
        fake.convs[11]["threads"][0]["createdAt"] = at(-2)
    athena = build(tmp_path, monkeypatch, ack=False)
    failing = [True]

    async def once(ev):
        if ev.event_type == "case.message.received" and failing[0]:
            failing[0] = False
            raise RuntimeError("the database is locked")
        return None

    athena.intake.interceptors.append(once)
    assert bring(athena).errors == 1
    retried(athena)  # intake's retry makes the case, after the bring-in's mark
    case = cases_by_ref(athena)["11"]
    assert case.waiting_since is not None and brought_in_wait(case) and brought_in_quiet(case)
    waited_out(athena)
    assert bring(athena).brought == ["11"]  # the pass that finishes it
    case = cases_by_ref(athena)["11"]
    assert case.waiting_since is not None and brought_in_wait(case) and brought_in_quiet(case)


# ----- round 6: a check told to slow down (follow-up E; G5) ---------------------------------------------------------------


SLOW_DOWN = (429, {"retry-after": "600", **JSON}, b"{}")


def test_a_case_whose_read_freescout_asked_to_slow_down_for_is_read_first_next_time(tmp_path, monkeypatch, fake):
    athena = taken_in(tmp_path, monkeypatch, fake)
    plain = FakeFreeScout.__call__
    fake.calls.clear()
    asyncio.run(sync(athena, pace=0))
    first = fake.reads()[0]
    answering(monkeypatch, {first: SLOW_DOWN})
    assert asyncio.run(sync(athena, pace=0)).errors == 1
    monkeypatch.setattr(FakeFreeScout, "__call__", plain)  # FreeScout answers as usual again
    fake.calls.clear()
    assert asyncio.run(sync(athena, pace=0, limit=1)).errors == 0
    assert fake.reads() == [first]  # never checked, so first in line still


def test_a_case_whose_close_check_freescout_asked_to_slow_down_for_is_read_first_next_time(tmp_path, monkeypatch, fake):
    athena = taken_in(tmp_path, monkeypatch, fake)
    plain = FakeFreeScout.__call__
    fake.calls.clear()
    asyncio.run(sync(athena, pace=0))
    first = fake.reads()[0]
    fake.convs[int(first)]["state"] = "deleted"
    answering(monkeypatch, {"/api/mailboxes": SLOW_DOWN})
    assert asyncio.run(sync(athena, pace=0)).errors == 1
    monkeypatch.setattr(FakeFreeScout, "__call__", plain)  # FreeScout answers as usual again
    fake.calls.clear()
    assert asyncio.run(sync(athena, pace=0, limit=1)).closed == 1 and fake.reads() == [first]


def test_a_check_freescout_asked_to_slow_down_asks_it_nothing_more(tmp_path, monkeypatch, fake):
    athena = taken_in(tmp_path, monkeypatch, fake)
    fake.calls.clear()
    asyncio.run(sync(athena, pace=0))
    gone, _, busy = fake.reads()[:3]  # the second reads fine, so a "not found" may close
    answering(monkeypatch, {gone: (410, JSON, b'{"message": "gone"}')})
    assert asyncio.run(sync(athena, pace=0)).not_found == 1
    a_day_later(athena)
    answering(monkeypatch, {gone: (410, JSON, b'{"message": "gone"}'), busy: SLOW_DOWN, "/api/mailboxes": SLOW_DOWN})
    fake.calls.clear()
    result = asyncio.run(sync(athena, pace=0))
    assert fake.calls[-1].url.path == f"/api/conversations/{busy}"  # not even the mailbox list a close checks first
    assert (result.errors, result.closed) == (1, 0) and cases_by_ref(athena)[gone].status == "new"
    assert audits(athena, "helpdesk.closes_held") == []


# ----- round 7: after a 429 the day's bring-in waits too (F1) -------------------------------------------------------------


def test_a_daily_check_freescout_asked_to_slow_down_leaves_the_bring_in_for_later(tmp_path, monkeypatch, fake):
    athena = taken_in(tmp_path, monkeypatch, fake)
    plain = FakeFreeScout.__call__
    fake.calls.clear()
    asyncio.run(sync(athena, pace=0))
    first = fake.reads()[0]
    answering(monkeypatch, {first: SLOW_DOWN})
    fake.calls.clear()
    last = asyncio.run(helpdesk_sync.daily(athena))
    assert fake.calls[-1].url.path == f"/api/conversations/{first}"  # no listing for the bring-in after it
    assert (last["errors"], last["sync_errors"], last["bring_in_errors"]) == (1, 1, 0) and last["slowed"]
    [row] = [r for g in health.collect(athena)["groups"] for r in g["rows"] if r["title"] == "Daily helpdesk check"]
    assert "slow down: open tickets are brought in later" in row["poll"]  # Health says why nothing came in
    due = athena.db.kv_get(helpdesk_sync.NS, "bring_in_due")
    assert due is not None and due > time.time() + helpdesk_sync.BUSY_RETRY - 60
    monkeypatch.setattr(FakeFreeScout, "__call__", plain)  # FreeScout answers as usual again, ten minutes later
    athena.db.kv_set(helpdesk_sync.NS, "bring_in_due", time.time() - 1)
    fake.calls.clear()
    asyncio.run(helpdesk_sync.bring_in_again(athena))
    assert any(r.url.path == "/api/conversations" for r in fake.calls)  # the bring-in ran this time
    again = helpdesk_sync.last_run(athena)
    assert (again["errors"], again["sync_errors"], again["bring_in_errors"]) == (1, 1, 0) and "slowed" not in again
    assert athena.db.kv_get(helpdesk_sync.NS, "bring_in_due") is None


def test_a_daily_check_where_freescout_limits_every_call_makes_one_call_and_counts_one_error(tmp_path, monkeypatch, fake):
    athena = taken_in(tmp_path, monkeypatch, fake)

    def slow(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        return httpx.Response(SLOW_DOWN[0], headers=SLOW_DOWN[1], content=SLOW_DOWN[2])

    monkeypatch.setattr(FakeFreeScout, "__call__", slow)
    fake.calls.clear()
    last = asyncio.run(helpdesk_sync.daily(athena))
    assert len(fake.calls) == 1 and last["errors"] == 1


# ----- round 7: a ticket left to someone else stays off the queue, however its case is made (F2, F3) ----------------------


def test_a_case_intakes_retry_makes_for_a_ticket_left_to_someone_else_stays_off_the_queue(tmp_path, monkeypatch, fake):
    conversation(fake, 11, minutes_ago=300)
    athena = build(tmp_path, monkeypatch, ack=False, assignees=[-1, 12])
    failing = [True]

    async def once(ev):
        if ev.event_type == "case.message.received" and failing[0]:
            failing[0] = False
            raise RuntimeError("the database is locked")
        return None

    athena.intake.interceptors.append(once)
    assert bring(athena).errors == 1 and "11" not in cases_by_ref(athena)  # its first message didn't land: no case yet
    set_status(fake, 11, "active", assignee=SAM)  # the ticket goes to Sam, whom the connection leaves out
    waited_out(athena)
    bring(athena)
    [dropped] = audits(athena, "case.bring_in_dropped")
    assert dropped.case_id is None and dropped.detail["owner"] == 7
    retried(athena)  # intake's retry of the first message makes the case
    case = cases_by_ref(athena)["11"]
    assert case.waiting_since is None and not case.needs_attention
    queued, _ = athena.attention_queue()
    assert case.id not in {c.id for c in athena._worth_working(queued)}  # no draft is run for Sam's ticket

    set_status(fake, 11, "active", assignee=LEE)  # back to someone on the list: the case is finished, on the queue
    assert bring(athena).brought == ["11"]
    assert cases_by_ref(athena)["11"].waiting_since is not None


def test_a_case_held_for_its_owner_is_audited_once_however_often_it_comes_back_on_the_queue(tmp_path, monkeypatch, fake):
    athena, case_id = half_built(tmp_path, monkeypatch, fake)
    athena.connectors.get("freescout").settings["assignees"] = [-1, 12]
    set_status(fake, 11, "active", assignee=SAM)
    waited_out(athena)
    bring(athena)
    for _ in range(2):
        with athena.db.session() as s:  # a sweep flags it again
            s.get(Case, case_id).needs_attention = True
        bring(athena)
        assert not cases_by_ref(athena)["11"].needs_attention  # off the queue again
    assert len(audits(athena, "case.bring_in_dropped")) == 1  # one line for Sam


def test_a_case_whose_customer_wrote_after_the_bring_in_is_held_too_when_its_ticket_goes_to_someone_left_out(
        tmp_path, monkeypatch, fake):
    from athena.helpdesk import WROTE_AFTER

    athena, case_id = half_built(tmp_path, monkeypatch, fake)
    thread(fake, 11, "customer", minutes_ago=1)  # the customer writes again, and the poll takes it in
    fake.convs[11]["updatedAt"] = at(1)
    poll(athena)
    case = cases_by_ref(athena)["11"]
    assert case.meta[BROUGHT_IN].get(WROTE_AFTER) and case.waiting_since is not None
    athena.connectors.get("freescout").settings["assignees"] = [-1, 12]
    set_status(fake, 11, "active", assignee=SAM)
    waited_out(athena)
    bring(athena)
    case = cases_by_ref(athena)["11"]
    assert case.waiting_since is None and not case.needs_attention  # held like any half-built case: Sam's to answer
    assert len(audits(athena, "case.bring_in_dropped")) == 1


# ----- round 7: where the poll got to, and keeping their place after a 429 (F4, F5) ---------------------------------------


def test_an_old_cursor_for_all_mailboxes_doesnt_leave_a_ticket_to_a_poll_that_passed_it(tmp_path, monkeypatch, fake):
    dated(fake, 10, 300)
    athena = build(tmp_path, monkeypatch, ack=False)
    poll(athena)
    conn = athena.connectors.get("freescout")
    state = conn.cursor("mailboxes", {})
    assert state["1"]["since"]
    dated(fake, 12, 20)  # changed 20 minutes ago, by FreeScout's clock
    # The mailbox's poll has gone past it (5 minutes ago); the cursor from when FreeScout listed no mailboxes is older.
    state["1"] = {"since": at(5), "ids": []}
    state["*"] = {"since": at(50), "ids": []}
    conn.save_cursor("mailboxes", state)
    assert bring(athena).brought == ["12"]


def test_a_ticket_is_brought_in_when_the_poll_last_worked_over_an_hour_ago(tmp_path, monkeypatch, fake):
    dated(fake, 10, 300)
    athena = build(tmp_path, monkeypatch, ack=False)
    poll(athena)
    dated(fake, 12, 1)  # past the poll's cursor
    ran = (now() - timedelta(minutes=61)).isoformat() + "Z"
    athena.db.kv_set("connector_poll", "freescout", {"at": ran, "ok": True})
    assert bring(athena).brought == ["12"]


def test_not_found_cases_left_undecided_by_a_429_are_read_first_next_time(tmp_path, monkeypatch, fake):
    athena = taken_in(tmp_path, monkeypatch, fake)
    plain = FakeFreeScout.__call__
    fake.calls.clear()
    asyncio.run(sync(athena, pace=0))
    gone, _, busy = fake.reads()[:3]
    answering(monkeypatch, {gone: (410, JSON, b'{"message": "gone"}'), busy: SLOW_DOWN})
    result = asyncio.run(sync(athena, pace=0))
    assert (result.gone, result.errors, result.closed) == (1, 1, 0)
    monkeypatch.setattr(FakeFreeScout, "__call__", plain)  # FreeScout answers as usual again
    fake.calls.clear()
    asyncio.run(sync(athena, pace=0, limit=2))
    assert fake.reads() == [gone, busy]  # neither was decided, so both are first in line


# ----- round 8: the customer's new word alerts whichever pass reads it first (item 2); F1's wait holds at first (item 3) --


def new_message_alerts(athena) -> list[str]:
    athena.config.proactive.new_message_alerts = True
    sent: list[str] = []

    async def notify_team(text: str, **kw: Any) -> None:
        if kw.get("kind") == "new_message":
            sent.append(text)

    athena.dispatcher.notify_team = notify_team  # type: ignore[method-assign]
    return sent


@pytest.mark.parametrize("first", ["finishing pass", "poll"])
def test_a_new_message_on_a_half_built_case_alerts_once_whichever_pass_reads_it_first(tmp_path, monkeypatch, fake, first):
    athena, case_id = half_built(tmp_path, monkeypatch, fake)
    sent = new_message_alerts(athena)
    thread(fake, 11, "customer", minutes_ago=1)  # the customer writes again, after the bring-in
    fake.convs[11]["updatedAt"] = at(1)
    waited_out(athena)
    if first == "poll":
        poll(athena)
        bring(athena)
    else:
        bring(athena)
        poll(athena)
    assert inbound(athena, case_id) == 3
    assert len(sent) == 1 and "Customer replied" in sent[0]


def test_a_finishing_pass_that_reads_only_old_messages_sends_no_alert(tmp_path, monkeypatch, fake):
    athena, case_id = half_built(tmp_path, monkeypatch, fake)
    sent = new_message_alerts(athena)
    waited_out(athena)
    bring(athena)
    assert inbound(athena, case_id) == 2 and sent == []


def test_after_a_429_the_first_bring_in_of_a_mailbox_waits_too(tmp_path, monkeypatch, fake):
    athena = taken_in(tmp_path, monkeypatch, fake)  # its mailboxes were never swept
    plain = FakeFreeScout.__call__

    def slow(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        return httpx.Response(SLOW_DOWN[0], headers=SLOW_DOWN[1], content=SLOW_DOWN[2])

    monkeypatch.setattr(FakeFreeScout, "__call__", slow)
    asyncio.run(helpdesk_sync.daily(athena))
    monkeypatch.setattr(FakeFreeScout, "__call__", plain)
    fake.calls.clear()

    async def ticked() -> str | None:
        state = helpdesk_sync.tick(athena)
        if (task := helpdesk_sync._DAILY.get(str(athena.config.data_dir))) is not None:
            await task
        return state

    assert asyncio.run(ticked()) is None and fake.calls == []  # not before the ten minutes are up
    athena.db.kv_set(helpdesk_sync.NS, "bring_in_due", time.time() - 1)
    assert asyncio.run(ticked()) == "bringing in" and any(r.url.path == "/api/conversations" for r in fake.calls)
    # A4a: that one pass was the retry, for every mailbox: no second bring-in right after it, and Health stops saying
    # FreeScout asked to slow down
    assert athena.db.kv_get(helpdesk_sync.NS, "bring_in_due") is None
    assert not (athena.db.kv_get(helpdesk_sync.NS, "last") or {}).get("slowed")
    fake.calls.clear()
    assert asyncio.run(ticked()) is None and fake.calls == []


def _ticked(athena) -> str | None:
    async def run() -> str | None:
        state = helpdesk_sync.tick(athena)
        if (task := helpdesk_sync._DAILY.get(str(athena.config.data_dir))) is not None:
            await task
        return state
    return asyncio.run(run())


@pytest.mark.parametrize("when", ["daily", "retry", "first"])
def test_a_429_inside_the_bring_in_puts_it_off_like_one_in_the_check(tmp_path, monkeypatch, fake, when):
    """A4b: FreeScout asks to slow down while the bring-in lists a mailbox. The bring-in stops, and no bring-in of any
    kind starts again for ten minutes; Health says why."""
    athena = taken_in(tmp_path, monkeypatch, fake)
    if when != "first":  # the mailboxes had their first bring-in: only the day's pass or its retry lists them
        for conn in helpdesk_sync._bring_in_connectors(athena):
            athena.db.kv_set(helpdesk_sync.NS, f"swept:{conn.name}",
                             {b: {"done": True, "tried": time.time()} for b in conn.mailboxes_brought_in()})
    plain = FakeFreeScout.__call__

    def slow_listing(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/conversations" and request.url.params.get("status") == "active,pending":
            self.calls.append(request)
            return httpx.Response(SLOW_DOWN[0], headers=SLOW_DOWN[1], content=SLOW_DOWN[2])
        return plain(self, request)

    monkeypatch.setattr(FakeFreeScout, "__call__", slow_listing)
    if when == "daily":
        asyncio.run(helpdesk_sync.daily(athena))
    elif when == "retry":
        athena.db.kv_set(helpdesk_sync.NS, "daily", now().date().isoformat())
        athena.db.kv_set(helpdesk_sync.NS, "bring_in_due", time.time() - 1)
        assert _ticked(athena) == "bringing in"
    else:
        athena.db.kv_set(helpdesk_sync.NS, "daily", now().date().isoformat())
        assert _ticked(athena) == "bringing in"
    due = athena.db.kv_get(helpdesk_sync.NS, "bring_in_due")
    assert due is not None and float(due) > time.time() + 60
    if when != "first":
        assert (athena.db.kv_get(helpdesk_sync.NS, "last") or {}).get("slowed")
    monkeypatch.setattr(FakeFreeScout, "__call__", plain)
    fake.calls.clear()
    athena.db.kv_set(helpdesk_sync.NS, f"swept:{next(iter(helpdesk_sync._bring_in_connectors(athena))).name}", {})
    assert _ticked(athena) is None and fake.calls == []  # not even a first bring-in, until the ten minutes are up


# ----- round 9: Gemini's reviews (A, B) -------------------------------------------------------------------------------------


def test_a_half_built_case_keeps_its_brought_in_wait_through_later_checks_and_polls(tmp_path, monkeypatch, fake):
    """A1: FreeScout's clock runs two minutes ahead of Athena's, so its time for the customer's message is later than
    the mark. (A message with no time gives a later check no wait to set: nothing there for this to catch.)"""
    conversation(fake, 11, minutes_ago=300)
    fake.convs[11]["threads"][0]["createdAt"] = at(-2)
    athena = build(tmp_path, monkeypatch, ack=False)
    failing = [True]

    async def once(ev):
        if ev.event_type == "case.message.received" and failing[0]:
            failing[0] = False
            raise RuntimeError("the database is locked")
        return None

    athena.intake.interceptors.append(once)
    assert bring(athena).errors == 1
    retried(athena)
    for step in ("sync", "finish", "sync", "poll", "poll"):  # A1: nothing after the retry moves the wait past the mark
        if step == "sync":
            asyncio.run(sync(athena, pace=0))
        elif step == "poll":
            fake.convs[11]["updatedAt"] = fake.stamp()
            poll(athena)
        else:
            waited_out(athena)
            bring(athena)
        case = cases_by_ref(athena)["11"]
        assert case.waiting_since is not None and brought_in_wait(case) and brought_in_quiet(case), step


def _resolve(athena, case_id: str, ctx: ToolContext) -> None:
    done = asyncio.run(athena.toolbox.call("resolve_case", {"case_id": case_id, "root_cause": "a known bug",
                                                            "resolution": "fixed in 2.1", "evidence": ["release 2.1"]}, ctx))
    assert not done.is_error, done


@pytest.mark.parametrize("by", ["background run", "person"])
def test_a_quiet_brought_in_case_a_background_run_resolves_gets_no_survey_and_no_follow_up(tmp_path, monkeypatch, fake, by):
    """A2: no person has looked at the ticket since the bring-in, so nothing goes to its customer on the AI's word
    alone. A person resolving it is a person acting: the survey and follow-ups go as for any case."""
    desk(fake)
    athena = build(tmp_path, monkeypatch)
    athena.config.features.update({"csat_survey": True})
    athena.config.policy.followups_require_approval = False  # follow-ups at L2: sent with nobody asked
    bring(athena)
    case = cases_by_ref(athena)["14"]  # the team answered once, then the customer wrote: the team owes the next word
    assert brought_in_quiet(case)
    background = by == "background run"
    ctx = ToolContext(origin="proactive", case_id=case.id, extra={"background": True}) if background \
        else ToolContext(origin="chat", actor="lead", operator="lead", case_id=case.id)
    _resolve(athena, case.id, ctx)
    fake.calls.clear()
    later = now() + timedelta(days=4)
    surveys = asyncio.run(athena.feedback.send_surveys(now() + timedelta(hours=3)))
    asyncio.run(athena.supervisor._run_due_jobs(later))
    with athena.db.session() as s:
        kinds = sorted(d.kind for d in s.scalars(select(Draft).where(Draft.case_id == case.id, Draft.kind.in_(("survey", "followup")))))
    if background:
        assert surveys == 0 and kinds == [] and posted(fake) == []
        assert {a.detail.get("stage") for a in audits(athena, "followup.skipped")} == {1, 2}
        assert audits(athena, "followup.skipped")[0].detail["reason"] == "it was brought in and no person has acted on it since"
    else:
        assert surveys == 1 and kinds == ["followup", "followup", "survey"]


def test_the_stall_check_never_flags_a_quiet_brought_in_case_again(tmp_path, monkeypatch, fake):
    """A3a: a case brought in while waiting is flagged once, at the bring-in. The stall check flags only the cases it
    alerts for, so a quiet brought-in case doesn't get a background run again on each tick once a run has claimed it."""
    desk(fake)
    athena = build(tmp_path, monkeypatch)
    bring(athena)
    quiet, other = cases_by_ref(athena)["14"], cases_by_ref(athena)["11"]
    with athena.db.session() as s:
        for c in s.scalars(select(Case)):
            c.needs_attention = False  # a background run claimed each one
            c.last_activity_at = now() - timedelta(days=3)
        c = s.get(Case, other.id)
        c.meta = {**c.meta, BROUGHT_IN: {**c.meta[BROUGHT_IN], "wrote_after": now().isoformat()}}  # its customer wrote again
    asyncio.run(athena.supervisor._stalled_cases(now()))
    with athena.db.session() as s:
        assert s.get(Case, quiet.id).needs_attention is False
        assert s.get(Case, other.id).needs_attention is True  # no longer quiet: flagged as any other stalled case


def test_the_reports_leave_brought_in_tickets_out_of_new_cases_and_response_times(tmp_path, monkeypatch, fake):
    """A5: a ticket brought in isn't a new case this week, and its time to a first response or to resolution didn't
    start at the bring-in (inbox_stats does the same)."""
    from athena import reports

    desk(fake)
    athena = build(tmp_path, monkeypatch)
    bring(athena)
    case = cases_by_ref(athena)["14"]
    with athena.db.session() as s:
        c = s.get(Case, case.id)
        c.first_response_at = c.created_at + timedelta(minutes=5)
        c.status, c.resolved_at = "resolved", c.created_at + timedelta(hours=1)
    got = reports.metrics(athena)
    assert got["new_customer_cases"] == 0 and got["median_minutes_to_first_response"] is None
    assert got["resolved"] == 1 and got["median_hours_to_resolution"] is None


def test_a_not_found_ticket_closes_only_while_its_own_mailbox_is_on_the_helpdesks_list(tmp_path, monkeypatch, fake):
    """A6: Dokan's mailbox drops off FreeScout's list (renumbered, or the API key no longer sees it) and its tickets
    read "not found". Klasio's mailbox still answers, but that proves nothing about Dokan's: its cases stay open."""
    import test_freescout_scope_r6

    conversation(fake, 11, minutes_ago=90)
    conversation(fake, 21, minutes_ago=90, mailbox=2)
    conversation(fake, 22, minutes_ago=90, mailbox=2)
    athena = build(tmp_path, monkeypatch, ack=False)
    poll(athena)
    assert set(cases_by_ref(athena)) == {"11", "21", "22"}
    monkeypatch.delitem(test_freescout_scope_r6.MAILBOXES, 2)
    del fake.convs[21]
    del fake.convs[22]
    asyncio.run(sync(athena, pace=0))
    a_day_later(athena)
    asyncio.run(sync(athena, pace=0))
    got = cases_by_ref(athena)
    assert got["21"].status == "new" and got["22"].status == "new" and got["11"].status == "new"
    assert audits(athena, "case.closed_from_helpdesk") == []
    monkeypatch.setitem(test_freescout_scope_r6.MAILBOXES, 2, "Dokan desk")  # back on the list: "not found" is proof again
    asyncio.run(sync(athena, pace=0))
    assert {r: c.status for r, c in cases_by_ref(athena).items()} == {"11": "new", "21": "closed", "22": "closed"}


@pytest.mark.parametrize("mode", ["suggest", "assign"])
def test_a_quiet_brought_in_ticket_is_neither_assigned_nor_suggested(tmp_path, monkeypatch, fake, mode):
    """A8: auto_assign leaves a ticket brought in alone while it is quiet: no owner in FreeScout, no suggestion, and
    no room taken in the batch from the tickets that came in since. Once its customer writes again, it is like any."""
    from test_assign import run, suggested
    from test_owner_sla_r10 import case_of, world

    athena, case_id = world(tmp_path, monkeypatch, fake, owner=None)
    athena.config.policy.auto_assign = mode
    with athena.db.session() as s:
        c = s.get(Case, case_id)
        c.meta = {**(c.meta or {}), BROUGHT_IN: {"at": (c.waiting_since + timedelta(minutes=1)).isoformat()}}
    assert run(athena) == {"suggested": 0, "assigned": 0}
    assert suggested(athena, case_id) is None and case_of(athena, case_id).assignee is None
    assert not [r for r in fake.calls if r.method == "PUT"]
    with athena.db.session() as s:
        c = s.get(Case, case_id)
        c.meta = {**c.meta, BROUGHT_IN: {**c.meta[BROUGHT_IN], "wrote_after": c.waiting_since.isoformat()}}
    assert run(athena) == ({"suggested": 1, "assigned": 0} if mode == "suggest" else {"suggested": 0, "assigned": 1})


def test_a_bring_in_that_lost_its_lease_while_listing_writes_nothing_over_the_new_holder(tmp_path, monkeypatch, fake):
    """A9: listing a mailbox can outlast the lease with no ticket read to renew it (all taken in already, or slow pages),
    and another process takes the bring-in over. The first one stops without saving its memory over the new one's."""
    athena = taken_in(tmp_path, monkeypatch, fake)  # mailbox 1's tickets all have a case: nothing to read
    conn = next(iter(helpdesk_sync._bring_in_connectors(athena)))
    listing = conn.open_conversations

    async def slow_listing(box, **kw):
        got = await listing(box, **kw)
        # meanwhile LEASE ran out and another process took the bring-in over, and wrote what it remembers
        athena.db.kv_set(helpdesk_sync.NS, helpdesk_sync.LEASE_KEY, {"by": "elsewhere:1", "at": time.time(), "since": time.time()})
        athena.db.kv_set(helpdesk_sync.NS, f"open:{conn.name}", {"theirs": True})
        athena.db.kv_set(helpdesk_sync.NS, f"passed:{conn.name}", {"seen": {"theirs": {}}, "unfinished": {}})
        return got

    monkeypatch.setattr(conn, "open_conversations", slow_listing)
    fake.calls.clear()
    result = bring(athena)
    assert athena.db.kv_get(helpdesk_sync.NS, f"open:{conn.name}") == {"theirs": True}
    assert athena.db.kv_get(helpdesk_sync.NS, f"passed:{conn.name}") == {"seen": {"theirs": {}}, "unfinished": {}}
    assert athena.db.kv_get(helpdesk_sync.NS, helpdesk_sync.LEASE_KEY)["by"] == "elsewhere:1"  # its lease stays its own
    assert result.errors == 1 and len(fake.listed()) == 1  # stopped after the first mailbox's listing


def test_a_ticket_brought_in_by_hand_with_the_flag_off_is_read_as_brought_in_afterwards(tmp_path, monkeypatch, fake):
    """A10: `athena sync helpdesk --missing` brings tickets in with the flag off too. Its mark counts as it would with the
    flag on: the later checks and polls read the ticket the way the bring-in did, so its untimed wait stays and a
    customer message hidden in FreeScout is none."""
    conversation(fake, 11, minutes_ago=300)
    fake.convs[11]["threads"][0].pop("createdAt")  # the customer's message has no time
    athena = build(tmp_path, monkeypatch, on=False, ack=False)
    assert bring(athena).brought == ["11"]
    thread(fake, 11, "customer", minutes_ago=-1)
    fake.convs[11]["threads"][-1]["state"] = "hidden"
    for step in ("sync", "poll"):
        asyncio.run(sync(athena, pace=0)) if step == "sync" else poll(athena)
        case = cases_by_ref(athena)["11"]
        assert case.waiting_since is not None and brought_in_wait(case) and brought_in_quiet(case), step
    assert inbound(athena, case.id) == 1


def test_the_notice_leaves_out_a_ticket_whose_customer_wrote_again_before_it_settled(tmp_path, monkeypatch, fake):
    """A11: the customer writes again inside the ten minutes the notice waits to settle. The ticket alerts as any
    other from then on, and its new draft gets its own card: the day's notice doesn't count it as well."""
    athena, ch, case_id = held_one(tmp_path, monkeypatch, fake)
    thread(fake, 11, "customer", minutes_ago=-1)
    poll(athena)
    assert not brought_in_quiet(cases_by_ref(athena)["11"])
    drafting(athena, [case_id])
    asyncio.run(athena.work_case(case_id, background=True))
    assert any(case_id in text for text in cards(ch))  # its card, this time
    settled(athena)
    assert asyncio.run(athena.dispatcher.notify_brought_in_drafts()) == 0
    assert [text for text, draft in ch.notices if draft is None] == []


@pytest.mark.parametrize("how", ["finishing pass", "intake's retry"])
def test_a_brought_in_ticket_left_to_someone_else_raises_no_alert_nudge_or_quest(tmp_path, monkeypatch, fake, how):
    """B2: the bring-in takes a half-built case off the queue when its ticket went to someone the connection leaves out.
    Its wait is cleared then, and that must not read as "the team answered": it is Sam's ticket, not this team's."""
    from athena import owner_sla

    if how == "finishing pass":
        athena, case_id = half_built(tmp_path, monkeypatch, fake)
        athena.connectors.get("freescout").settings["assignees"] = [-1, 12]
        set_status(fake, 11, "active", assignee=SAM)
        waited_out(athena)
        bring(athena)
    else:
        conversation(fake, 11, minutes_ago=300)
        athena = build(tmp_path, monkeypatch, ack=False, assignees=[-1, 12])
        failing = [True]

        async def once(ev):
            if ev.event_type == "case.message.received" and failing[0]:
                failing[0] = False
                raise RuntimeError("the database is locked")
            return None

        athena.intake.interceptors.append(once)
        bring(athena)
        set_status(fake, 11, "active", assignee=SAM)
        waited_out(athena)
        bring(athena)
        retried(athena)
        case_id = cases_by_ref(athena)["11"].id
    assert cases_by_ref(athena)["11"].waiting_since is None

    sent: list[tuple[str | None, str]] = []

    async def notify_team(text: str, **kw: Any) -> None:
        sent.append((kw.get("kind"), text))

    athena.dispatcher.notify_team = notify_team  # type: ignore[method-assign]
    later = now() + timedelta(hours=athena.config.policy.stall_hours + 3)
    asyncio.run(athena.supervisor.tick(later))
    assert [t for _, t in sent if case_id in t] == []
    assert not cases_by_ref(athena)["11"].needs_attention
    athena.config.features["owner_sla"] = True
    clocked: list[str] = []
    real_clock = owner_sla.clock

    def clock(athena_, c, *a: Any, **kw: Any):
        clocked.append(c.id)
        return real_clock(athena_, c, *a, **kw)

    monkeypatch.setattr(owner_sla, "clock", clock)
    asyncio.run(owner_sla.tick(athena, later))
    assert case_id not in clocked
    assert brought_in_quiet(cases_by_ref(athena)["11"])

    set_status(fake, 11, "active", assignee=LEE)  # back to someone on the list: finished, and it alerts as any other
    assert bring(athena).brought == ["11"]
    case = cases_by_ref(athena)["11"]
    assert case.waiting_since is not None and brought_in_quiet(case)
    thread(fake, 11, "message", minutes_ago=-1)  # Lee answers: no longer quiet
    poll(athena)
    assert not brought_in_quiet(cases_by_ref(athena)["11"])


def test_the_consoles_quests_list_no_quiet_brought_in_ticket_and_still_find_the_new_one(tmp_path, monkeypatch, fake):
    """B3: the console's quests match the Slack briefing's (team.py): no first-response quest for a ticket brought in
    already waiting, and no approval quest for a draft whose card is held for the day's notice. Six of those ahead of
    a new ticket don't use up the list before it is reached."""
    from athena import goals
    from athena.identity import Principal

    for cid in range(101, 107):
        conversation(fake, cid, minutes_ago=600)
    athena = build(tmp_path, monkeypatch, ack=False)
    assert len(bring(athena).brought) == 6
    conversation(fake, 200, minutes_ago=90)  # a new ticket the poll takes in after them
    poll(athena)
    got = cases_by_ref(athena)
    with athena.db.session() as s:
        for ref in [str(cid) for cid in range(101, 107)]:
            s.add(Draft(case_id=got[ref].id, thread_key=f"reply:{ref}", kind="reply", body="Thanks for waiting.",
                        status="pending", required_level=3, content_hash="0" * 64, meta={NOTICE_HELD: "brought_in"}))
    lead = Principal(id="lead", role="admin", max_level=4)
    found = goals._candidates(athena, lead, now() + timedelta(hours=1), "UTC")  # all seven past the half-way point
    assert [ref for _, kind, ref, _ in found if kind == "sla"] == [got["200"].id]
    assert [ref for _, kind, ref, _ in found if kind == "approval"] == []


def test_a_ticket_restored_just_now_reopens_its_case_though_the_poll_has_yet_to_reach_it(tmp_path, monkeypatch, fake):
    """B5: the poll never undoes the check's close (only the bring-in does, _reopen), so a ticket restored after the
    poll's cursor isn't left to it: its case would stay closed until the next day's pass. (Once the poll has passed the
    ticket, nothing leaves it to the poll: no variant for that.)"""
    athena = taken_in(tmp_path, monkeypatch, fake)
    fake.convs[12]["state"] = "deleted"
    asyncio.run(sync(athena, pace=0))
    assert cases_by_ref(athena)["12"].status == "closed"
    fake.convs[12]["state"] = "published"  # restored from the trash a minute ago, by FreeScout's clock
    fake.convs[12]["updatedAt"] = at(1)
    found = bring(athena)
    assert found.reopened == 1 and cases_by_ref(athena)["12"].status == "investigating"
    assert posted(fake) == []


def test_a_ticket_its_read_finds_to_be_someone_elses_counts_with_the_others_on_health(tmp_path, monkeypatch, fake):
    """B7: the listing names no owner, the read names Sam, whom the connection leaves out. Health counts the ticket as
    someone else's, as it would had the listing said so, on that pass and on the next ones that leave it alone."""
    conversation(fake, 11, minutes_ago=600)
    conversation(fake, 12, minutes_ago=500)
    read_says(monkeypatch, 11, assignee=SAM)
    athena = build(tmp_path, monkeypatch, ack=False, assignees=[-1, 12])
    for _ in range(2):
        found = bring(athena)
        entry = found.mailboxes["freescout:1"]
        assert (entry["open"], entry["with_case"], entry["others"]) == (1, 1, 1)
        rows = {r["title"]: r for g in health.collect(athena)["groups"] for r in g["rows"] if r["title"].startswith("Open tickets")}
        assert rows["Open tickets · Klasio desk"]["value"] == "OK"


@pytest.mark.parametrize("updated", ["no time", "the same second"])
def test_a_ticket_left_to_someone_else_is_read_again_once_its_listing_names_an_owner_on_the_list(
        tmp_path, monkeypatch, fake, updated):
    """B8: a ticket its read found to be Sam's is left alone until FreeScout shows it changed (`updatedAt`). When
    FreeScout gives it no such time, or it went to Lee in the same second, the listing's own owner says it changed."""
    conversation(fake, 11, minutes_ago=600)
    if updated == "no time":
        fake.convs[11]["updatedAt"] = None
    else:
        fake.convs[11]["updatedAt"] = at(30)
    says: dict[str, Any] = {"assignee": SAM}
    real = FakeFreeScout.__call__

    def answer(self, request: httpx.Request) -> httpx.Response:
        got = real(self, request)
        if request.url.path == "/api/conversations/11":
            return httpx.Response(got.status_code, json={**got.json(), **says})
        return got

    monkeypatch.setattr(FakeFreeScout, "__call__", answer)
    athena = build(tmp_path, monkeypatch, ack=False, assignees=[-1, 12])
    assert bring(athena).brought == [] and "11" not in cases_by_ref(athena)
    fake.convs[11]["assignee"] = LEE  # to Lee, on the list; FreeScout's time for the change is no help
    says.clear()
    assert bring(athena).brought == ["11"]


# ----- round ten --------------------------------------------------------------------------------------------------


def test_a_quiet_brought_in_ticket_gets_no_draft_saved_in_freescout(tmp_path, monkeypatch, fake):
    """F1: features.helpdesk_drafts saves a reply waiting for review in its FreeScout ticket, as the ticket's owner. Not on
    a ticket brought in already waiting: nothing in FreeScout changes until the customer writes again."""
    from test_freescout_scope_r6 import connect_own_freescout

    conversation(fake, 11, minutes_ago=600)
    set_status(fake, 11, "active", assignee=SAM)
    athena = build(tmp_path, monkeypatch, ack=False)
    athena.config.features["helpdesk_drafts"] = True
    connect_own_freescout(athena, "sam", [1])
    bring(athena)
    case = cases_by_ref(athena)["11"]
    assert case.assignee == "sam" and brought_in_quiet(case)
    fake.calls.clear()
    d = athena.dispatcher.create_draft(kind="reply", body="Hi! Clear the export cache, then try again.", case_id=case.id)
    asyncio.run(athena.dispatcher.submit(d))
    assert posted(fake) == []

    thread(fake, 11, "customer", minutes_ago=-1)  # the customer writes again: an ordinary ticket from here on
    fake.convs[11]["updatedAt"] = fake.stamp()
    poll(athena)
    case = cases_by_ref(athena)["11"]
    assert not brought_in_quiet(case)
    fake.calls.clear()
    d = athena.dispatcher.create_draft(kind="reply", body="Thanks! Clear the export cache, then try again.", case_id=case.id)
    asyncio.run(athena.dispatcher.submit(d))
    assert [r.url.path for r in posted(fake)] == ["/api/conversations/11/threads"]


def test_a_case_held_for_its_owner_takes_no_wait_from_a_helpdesk_clock_ahead_of_athenas(tmp_path, monkeypatch, fake):
    """F3: a half-built case whose ticket went to someone the connection leaves out is held off the queue with no wait.
    A later check or poll gives it none again, though FreeScout's time for the customer's message is later than the
    mark (its clock runs ahead): the gates that keep the late acknowledgment and auto-send away stay shut."""
    conversation(fake, 11, minutes_ago=300)
    fake.convs[11]["threads"][0]["createdAt"] = at(-2)  # FreeScout's clock runs two minutes ahead of Athena's
    from athena import owner_sla

    athena = build(tmp_path, monkeypatch)  # the automatic acknowledgment is on
    failing = [True]

    async def once(ev):
        if ev.event_type == "case.message.received" and failing[0]:
            failing[0] = False
            raise RuntimeError("the database is locked")
        return None

    athena.intake.interceptors.append(once)
    assert bring(athena).errors == 1
    retried(athena)
    athena.connectors.get("freescout").settings["assignees"] = [-1, 12]
    set_status(fake, 11, "active", assignee=SAM)
    waited_out(athena)
    bring(athena)
    case = cases_by_ref(athena)["11"]
    assert case.waiting_since is None and case.meta[BROUGHT_IN].get("held_for_owner")

    sent: list[str] = []

    async def notify_team(text: str, **kw: Any) -> None:
        sent.append(text)

    athena.dispatcher.notify_team = notify_team  # type: ignore[method-assign]
    fake.calls.clear()
    for step in ("sync", "poll", "sync"):
        if step == "sync":
            asyncio.run(sync(athena, pace=0))
        else:
            fake.convs[11]["updatedAt"] = fake.stamp()
            poll(athena)
        case = cases_by_ref(athena)["11"]
        assert case.waiting_since is None and brought_in_quiet(case) and brought_in_wait(case), step
    later = now() + timedelta(hours=athena.config.policy.stall_hours + 3)
    asyncio.run(athena.supervisor.tick(later))
    athena.config.features["owner_sla"] = True
    asyncio.run(owner_sla.tick(athena, later))
    case = cases_by_ref(athena)["11"]
    assert [t for t in sent if case.id in t] == [] and not case.needs_attention
    assert posted(fake) == [] and audits(athena, "sla.ack_drafted") == []  # no acknowledgment, no reply


@pytest.mark.parametrize("then", ["a person approves an answer", "a teammate replies in FreeScout", "Athena approves an answer"])
def test_after_a_background_resolve_a_persons_answer_lets_the_survey_and_follow_ups_go(tmp_path, monkeypatch, fake, then):
    """F4: a background run resolved a quiet brought-in case, so its survey and follow-ups wait for a person to act. A
    person approving an answer that goes out, or a teammate replying in FreeScout, is that person: from then on they go
    as for any case resolved. An answer Athena approved on a person's behalf is not."""
    desk(fake)
    athena = build(tmp_path, monkeypatch)
    athena.config.features.update({"csat_survey": True})
    athena.config.policy.followups_require_approval = False  # follow-ups at L2: sent with nobody asked
    bring(athena)
    case = cases_by_ref(athena)["14"]
    assert brought_in_quiet(case)
    _resolve(athena, case.id, ToolContext(origin="proactive", case_id=case.id, extra={"background": True}))
    assert cases_by_ref(athena)["14"].meta[BROUGHT_IN].get("resolved_unseen")
    if then == "a teammate replies in FreeScout":  # as FreeScout's webhook for an agent's reply says it; the ticket stays pending
        from athena.events import InboundEvent

        asyncio.run(athena.ingest(InboundEvent(event_type="case.reply.sent", source="freescout", idempotency_key="reply:1404",
                                               payload={"thread_ref": "14", "external_message_id": "1404", "at": at(-1), "by": SAM})))
        assert cases_by_ref(athena)["14"].status == "resolved"
    else:
        d = athena.dispatcher.create_draft(kind="reply", body="Fixed in 2.1: update and it works again.", case_id=case.id)
        d = asyncio.run(athena.dispatcher.submit(d))
        via = "auto_send" if then == "Athena approves an answer" else "web"
        d = asyncio.run(athena.dispatcher.approve(d.id, "alex", revision=d.revision, content_hash=d.content_hash, via=via))
        assert d.status == "sent"
    fake.calls.clear()
    later = now() + timedelta(days=4)
    surveys = asyncio.run(athena.feedback.send_surveys(now() + timedelta(hours=3)))
    asyncio.run(athena.supervisor._run_due_jobs(later))
    with athena.db.session() as s:
        kinds = sorted(d.kind for d in s.scalars(select(Draft).where(Draft.case_id == case.id, Draft.kind.in_(("survey", "followup")))))
    if then == "Athena approves an answer":
        assert surveys == 0 and kinds == []
    elif then == "a teammate replies in FreeScout":  # as for any case: the teammate who answered owns the follow-ups
        assert surveys == 1 and kinds == ["survey"]
    else:
        assert surveys == 1 and kinds == ["followup", "followup", "survey"]


def test_a_bring_in_whose_lease_was_taken_over_after_its_last_renewal_writes_nothing_over_the_new_holder(
        tmp_path, monkeypatch, fake):
    """F5 (A9's second renewal): the lease is taken over after the last renewal in the pass (here while it counts the
    last mailbox's cases), with no read left to notice. The check before anything is written stops it."""
    athena = taken_in(tmp_path, monkeypatch, fake)  # every ticket has a case: no read renews the lease
    conn = next(iter(helpdesk_sync._bring_in_connectors(athena)))
    real = helpdesk_sync._latest_cases
    calls = [0]

    def latest(athena_, name, refs):
        calls[0] += 1
        if calls[0] == 2:  # the count after mailbox 1, the only one this pass lists
            athena.db.kv_set(helpdesk_sync.NS, helpdesk_sync.LEASE_KEY, {"by": "elsewhere:1", "at": time.time(), "since": time.time()})
            athena.db.kv_set(helpdesk_sync.NS, f"open:{conn.name}", {"theirs": True})
            athena.db.kv_set(helpdesk_sync.NS, f"passed:{conn.name}", {"seen": {"theirs": {}}, "unfinished": {}})
        return real(athena_, name, refs)

    monkeypatch.setattr(helpdesk_sync, "_latest_cases", latest)
    result = bring(athena, only={conn.name: {"1"}})
    assert calls[0] == 2 and result.errors == 1
    assert athena.db.kv_get(helpdesk_sync.NS, f"open:{conn.name}") == {"theirs": True}
    assert athena.db.kv_get(helpdesk_sync.NS, f"passed:{conn.name}") == {"seen": {"theirs": {}}, "unfinished": {}}
    assert athena.db.kv_get(helpdesk_sync.NS, helpdesk_sync.LEASE_KEY)["by"] == "elsewhere:1"


@pytest.mark.parametrize("held", [0, 50])
def test_the_approval_quests_look_at_the_oldest_fifty_drafts_and_held_ones_dont_count(tmp_path, monkeypatch, fake, held):
    """F6: the console's quests read the oldest 50 pending drafts, as before the bring-in (with no draft held, the same
    quests as then): past those, a draft this person may approve gets no quest. A brought-in ticket's held draft gets
    no quest and doesn't use up one of the 50."""
    from athena import goals
    from athena.identity import Principal

    for cid in range(101, 101 + max(held, 1)):
        conversation(fake, cid, minutes_ago=600)
    athena = build(tmp_path, monkeypatch, ack=False)
    bring(athena)
    got = cases_by_ref(athena)
    start = now() - timedelta(hours=5)
    with athena.db.session() as s:
        for i in range(held):  # the oldest: held for the day's notice
            s.add(Draft(case_id=got[str(101 + i)].id, thread_key=f"held:{i}", kind="reply", body="Thanks for waiting.",
                        status="pending", required_level=3, content_hash="0" * 64, meta={NOTICE_HELD: "brought_in"},
                        created_at=start))
        for i in range(56):  # then one this person may approve, 49 they may not, and six more they may
            s.add(Draft(thread_key=f"note:{i}", kind="internal_note", body="A note.", status="pending",
                        required_level=4 if 0 < i < 50 else 2, content_hash="0" * 64, created_at=start + timedelta(minutes=i + 1)))
    engineer = Principal(id="sam", role="engineer", max_level=3)
    found = goals._candidates(athena, engineer, now() + timedelta(hours=1), "UTC")
    with athena.db.session() as s:
        first = s.scalars(select(Draft.id).where(Draft.thread_key == "note:0")).one()
    assert [ref for _, kind, ref, _ in found if kind == "approval"] == [first]


def _mentions(things: Any, case_id: str) -> list[Any]:
    return [x for x in things if case_id in repr(x)]


@pytest.mark.parametrize("owner_sla", [False, True])
def test_a_quiet_brought_in_ticket_shows_with_its_real_wait_and_nowhere_as_late_on_a_persons_own_views(
        tmp_path, monkeypatch, fake, owner_sla):
    """F2: a ticket brought in already waiting ten hours, assigned to Sam. Home, the bell and the inbox list it as no
    one's overdue reply; "Waiting on us" lists it with its real wait and no target. Once the customer writes again it
    is an ordinary ticket on each of them."""
    from athena import morning, notifications
    from athena import owner_sla as sla
    from athena.inbox_stats import open_cases

    conversation(fake, 11, minutes_ago=600)
    set_status(fake, 11, "active", assignee=SAM)
    athena = build(tmp_path, monkeypatch, ack=False)
    athena.config.features["owner_sla"] = owner_sla
    bring(athena)
    case = cases_by_ref(athena)["11"]
    assert case.assignee == "sam" and brought_in_quiet(case) and case.first_response_at is None
    sam, lou = athena.identity.get("sam"), athena.identity.get("lou")
    at_ = now()

    def views() -> dict[str, Any]:
        rows = {r["id"]: r for r in open_cases(athena, sam, at=at_)[0]}
        return {"home": _mentions(morning.needs_you(athena, sam, at_), case.id) + _mentions(morning.needs_you(athena, lou, at_), case.id),
                "bell": _mentions(notifications._assigned(athena, sam, at_), case.id),
                "inbox": rows.get(case.id), "queue": {r["id"]: r for r in sla.queue(athena, sam, at_)}.get(case.id)}

    got = views()
    assert got["home"] == [] and got["bell"] == []
    assert got["inbox"]["wait"] == "Waiting 10 h" and got["inbox"]["wait_tone"] == ""
    if owner_sla:
        row = got["queue"]
        assert (row["tone"], row["overdue"], row["left_min"], row["percent"]) == ("info", False, None, 0)
        assert row["words"] == "waiting 10 h" and row["left_words"] == "brought in already waiting"
        block = sla.shift_block(athena, sam, at_)
        assert (block["waiting"], block["past"], block["due_soon"]) == (1, 0, 0)
        from test_approvals_e2e_r9 import signed_in
        page = signed_in(athena, "alex@example.com").get(f"/cases/{case.id}")
        assert page.status_code == 200 and "<b>Waiting on us</b>" in page.text  # the case page: no target to have missed
    else:
        assert got["queue"] is None

    thread(fake, 11, "customer", minutes_ago=-1)  # the customer writes again
    fake.convs[11]["updatedAt"] = fake.stamp()
    poll(athena)
    case = cases_by_ref(athena)["11"]
    assert not brought_in_quiet(case)
    at_ = now() + timedelta(hours=1)  # the reply clocks run from when Athena made the case
    got = views()
    assert got["home"] != [] and got["bell"] != []
    assert got["inbox"]["wait"].endswith("past target") if owner_sla else got["inbox"]["wait"].startswith("First reply overdue")
    assert got["inbox"]["wait_tone"] == "bad"
    if owner_sla:
        assert got["queue"]["quiet"] is False and got["queue"]["left_min"] is not None


def test_a_quiet_brought_in_ticket_is_nowhere_urgent_late_or_at_risk_for_the_team(tmp_path, monkeypatch, fake):
    """F2: a sev1 ticket brought in already waiting ten hours, with an engineering issue past its update. The briefing,
    the hand-off, Health, the product owner's report, the risk flags and the engineering-update check leave it alone
    until the customer writes again; then it is urgent and late as any other."""
    from athena import health_report, reports
    from athena.db import DevIssue, TeamMember
    from athena.db_flags import CaseFlag
    from athena.techwatch.reports import product_health

    conversation(fake, 11, minutes_ago=600)
    athena = build(tmp_path, monkeypatch, ack=False)
    bring(athena)
    case_id = cases_by_ref(athena)["11"].id
    with athena.db.session() as s:
        case = s.get(Case, case_id)
        case.severity, case.needs_attention = "sev1", False
        product = case.product_id
        s.add(DevIssue(case_id=case_id, url="https://github.com/acme/klasio/issues/7", title="Export breaks", state="open",
                       owner="tom", next_update_due=now() - timedelta(hours=1)))
    assert brought_in_quiet(cases_by_ref(athena)["11"])
    lou = athena.identity.get("lou")
    member = TeamMember(principal_id="lou", timezone="UTC")
    klasio = next(p for p in athena.products.all() if p.id == product)
    sent: list[str] = []

    async def notify_team(text: str, **kw: Any) -> None:
        sent.append(text)

    athena.dispatcher.notify_team = notify_team  # type: ignore[method-assign]
    later = now() + timedelta(hours=1)  # the reply clocks run from when Athena made the case: look an hour on, both halves
    monkeypatch.setattr(health_report, "now", lambda: later)

    def team_views(at_: Any = None) -> dict[str, Any]:
        rows = {r["title"]: r for g in health.collect(athena)["groups"] for r in g["rows"]}
        return {"briefing": reports.daily_briefing(athena), "handoff": athena.team.handoff(member, lou, at_ or now()),
                "nudges": [k for k, _, _ in athena.team.nudges(member, lou, at_ or now()) if k.startswith("sla:")],
                "clocks": rows["Reply clocks"]["value"], "urgent": product_health(athena, klasio)["urgent_open_cases"],
                "overdue": reports.metrics(athena, days=1)["engineering_updates_overdue"]}

    got = team_views(later)
    assert case_id not in got["briefing"] and "Engineering updates overdue" not in got["briefing"]
    assert "0 SLA at risk" in got["handoff"] and got["nudges"] == []
    assert got["clocks"] == "1 waiting · 0 late"
    assert got["urgent"] == [] and got["overdue"] == 0
    assert asyncio.run(athena.riskflags._long_waits(now())) == 0
    assert asyncio.run(athena.supervisor._dev_issue_updates(now())) == 0 and sent == []
    with athena.db.session() as s:
        assert s.scalars(select(CaseFlag).where(CaseFlag.case_id == case_id)).all() == []
    assert not cases_by_ref(athena)["11"].needs_attention

    thread(fake, 11, "customer", minutes_ago=-1)  # the customer writes again
    fake.convs[11]["updatedAt"] = fake.stamp()
    poll(athena)
    assert not brought_in_quiet(cases_by_ref(athena)["11"])
    got = team_views(later)
    assert f"Urgent: {case_id}" in got["briefing"] and "Engineering updates overdue: 1" in got["briefing"]
    assert "1 SLA at risk" in got["handoff"] and got["nudges"] == [f"sla:{case_id}"] and got["clocks"] == "1 waiting · 1 late"
    assert [c["id"] for c in got["urgent"]] == [case_id] and got["overdue"] == 1
    assert asyncio.run(athena.supervisor._dev_issue_updates(now())) == 1


# ----- round eleven -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("type_", ["at_risk", "legal"])
def test_no_flag_goes_up_on_a_quiet_brought_in_ticket_until_its_customer_writes_again(tmp_path, monkeypatch, fake, type_):
    """Item 1: the model's flag_case on a ticket brought in after a ten-hour wait raises nothing: no flag, no notice, no
    severity change, nothing needing attention. It tells the model to put what it saw in the note for the reviewer. A
    person may still flag it by hand, and once the customer writes again the model's flag goes up as on any case."""
    from athena.db_flags import CaseFlag

    conversation(fake, 11, minutes_ago=600)
    athena = build(tmp_path, monkeypatch, ack=False)
    athena.config.features["risk_flags"] = True
    athena.toolbox.register(athena.riskflags._tool())
    sent: list[str] = []

    async def notify_team(text: str, **kw: Any) -> None:
        sent.append(text)

    athena.dispatcher.notify_team = notify_team  # type: ignore[method-assign]
    bring(athena)
    case = cases_by_ref(athena)["11"]
    with athena.db.session() as s:
        s.get(Case, case.id).needs_attention = False
    severity = case.severity
    ctx = ToolContext(origin="proactive", case_id=case.id, extra={"background": True})
    ask = {"case_id": case.id, "type": type_, "reason": "Waited ten hours", "evidence": ["no reply for 10 hours"]}
    out = asyncio.run(athena.toolbox.call("flag_case", ask, ctx))
    assert not out.is_error and "brought in" in out.content and "note" in out.content
    case = cases_by_ref(athena)["11"]
    assert count(athena, CaseFlag) == 0 and sent == [] and not case.needs_attention and case.severity == severity
    assert len(audits(athena, "flag.held")) == 1

    flag, created = asyncio.run(athena.riskflags.raise_flag(case.id, type_, reason="I checked", evidence=["call"],
                                                            source="person", actor="alex"))
    assert created and flag is not None  # a person's own flag stays allowed
    with athena.db.session() as s:
        s.delete(s.get(CaseFlag, flag.id))
        c = s.get(Case, case.id)
        c.severity, c.needs_attention = severity, False
    thread(fake, 11, "customer", minutes_ago=-1)  # the customer writes again
    fake.convs[11]["updatedAt"] = fake.stamp()
    poll(athena)
    assert not brought_in_quiet(cases_by_ref(athena)["11"])
    out = asyncio.run(athena.toolbox.call("flag_case", ask, ctx))
    assert "Flagged" in out.content and count(athena, CaseFlag) == 1


def _held_for_an_owner_left_out(tmp_path, monkeypatch, fake, untimed: bool = False) -> Any:
    """A half-built case (its first message failed once) whose ticket went to Sam, whom the connection leaves out:
    held off the queue with no wait. FreeScout's clock runs two minutes ahead of Athena's (`untimed`: FreeScout gives
    the customer's message no time)."""
    conversation(fake, 11, minutes_ago=300)
    if untimed:
        fake.convs[11]["threads"][0].pop("createdAt")
    else:
        fake.convs[11]["threads"][0]["createdAt"] = at(-2)
    athena = build(tmp_path, monkeypatch)
    failing = [True]

    async def once(ev):
        if ev.event_type == "case.message.received" and failing[0]:
            failing[0] = False
            raise RuntimeError("the database is locked")
        return None

    athena.intake.interceptors.append(once)
    assert bring(athena).errors == 1
    retried(athena)
    athena.connectors.get("freescout").settings["assignees"] = [-1, 12]
    set_status(fake, 11, "active", assignee=SAM)
    waited_out(athena)
    bring(athena)
    case = cases_by_ref(athena)["11"]
    assert case.waiting_since is None and case.meta[BROUGHT_IN].get("held_for_owner")
    return athena


@pytest.mark.parametrize("untimed", [False, True])
@pytest.mark.parametrize("how", ["closed and reopened", "flag off"])
def test_a_held_case_gets_its_wait_back_once_its_ticket_is_with_someone_on_the_list(tmp_path, monkeypatch, fake, how, untimed):
    """Item 2: once the ticket is with someone the connection works, the held case is back on the queue with the wait
    from before the bring-in, though the bring-in has nothing left to finish (the ticket was closed in between, or the
    flag is off), also when the customer's message has no time. It is still quiet: the customer hasn't written since."""
    athena = _held_for_an_owner_left_out(tmp_path, monkeypatch, fake, untimed)
    if how == "closed and reopened":
        set_status(fake, 11, "closed", assignee=SAM)
        waited_out(athena)
        bring(athena)  # the bring-in forgets the closed ticket
        assert "11" not in passed_kept(athena).get("unfinished", {})
    else:
        athena.config.features["helpdesk_open_tickets"] = False
    set_status(fake, 11, "active", assignee=LEE)
    sent: list[str] = []

    async def notify_team(text: str, **kw: Any) -> None:
        sent.append(text)

    athena.dispatcher.notify_team = notify_team  # type: ignore[method-assign]
    fake.calls.clear()
    for _ in range(3):  # passes of the bring-in (while it is on), the daily check and the poll
        if how != "flag off":
            waited_out(athena)
            bring(athena)
        asyncio.run(sync(athena, pace=0))
        fake.convs[11]["updatedAt"] = fake.stamp()
        poll(athena)
    case = cases_by_ref(athena)["11"]
    assert not case.meta[BROUGHT_IN].get("held_for_owner")
    assert case.waiting_since is not None and case.needs_attention and case.status not in ("closed", "resolved")
    assert brought_in_quiet(case) and brought_in_wait(case)
    asyncio.run(athena.supervisor.tick(now() + timedelta(hours=athena.config.policy.stall_hours + 3)))
    assert [t for t in sent if case.id in t] == [] and posted(fake) == []


def test_a_brought_in_ticket_counts_in_no_goal_measure_of_reply_or_resolution_time(tmp_path, monkeypatch, fake):
    """Item 3: goals measure first response, the SLA rate and time to resolution from when Athena made the case. A
    ticket brought in already waiting counts in none of them, as in the reports: not as missed while it is quiet and
    unanswered, nor as 540 minutes to a first reply once it is answered nine hours later."""
    from athena import goals
    from athena.db import Outbound

    conversation(fake, 11, minutes_ago=600)
    athena = build(tmp_path, monkeypatch, ack=False)
    bring(athena)
    case = cases_by_ref(athena)["11"]
    start, end = case.created_at - timedelta(days=1), case.created_at + timedelta(days=1)
    monkeypatch.setattr(goals, "now", lambda: case.created_at + timedelta(hours=1))
    assert goals.measure(athena, "sla_rate", case.product_id, start, end) == (None, 0)

    answered = case.created_at + timedelta(hours=9)
    with athena.db.session() as s:
        draft = Draft(case_id=case.id, thread_key="t", kind="reply", body="Sorry for the wait.", status="sent",
                      required_level=3, content_hash="0" * 64, created_at=answered)
        s.add(draft)
        s.flush()
        s.add(Outbound(draft_id=draft.id, idempotency_key="k1", status="sent", sent_at=answered))
        c = s.get(Case, case.id)
        c.first_response_at, c.resolved_at, c.status = answered, answered, "resolved"
    monkeypatch.setattr(goals, "now", lambda: answered + timedelta(hours=1))
    for metric in ("first_response", "sla_rate", "resolution"):
        assert goals.measure(athena, metric, case.product_id, start, end) == (None, 0), metric


def test_a_quiet_brought_in_ticket_needs_no_ones_attention_in_any_list_count_or_filter(tmp_path, monkeypatch, fake):
    """Item 5: a ticket brought in already waiting is on the background loop's queue, and in the plain case lists, but no
    reader calls it "needs attention" while its customer hasn't written since: not the console's or the chat app's
    inbox, the overview, the case list's flag, /inbox in chat, the terminal or the TUI, or the list_cases tool. Once the
    customer writes again, every one of them does."""
    import io
    from types import SimpleNamespace

    from athena import remote_mcp, reports, terminal, tui
    from athena.commands import run_command
    from test_approvals_e2e_r9 import signed_in

    conversation(fake, 11, minutes_ago=600)
    athena = build(tmp_path, monkeypatch, ack=False)
    bring(athena)
    case = cases_by_ref(athena)["11"]
    assert brought_in_quiet(case) and case.needs_attention
    web = signed_in(athena, "alex@example.com")
    alex = athena.identity.get("alex")

    def readers() -> dict[str, Any]:
        said: list[str] = []

        async def text(t: str) -> None:
            said.append(t)

        asyncio.run(run_command(athena, "/inbox", SimpleNamespace(text=text), via="test", operator=alex))
        ns = SimpleNamespace(athena=athena)
        tui.Tui.refresh_status(ns)  # type: ignore[arg-type]
        ctx = ToolContext(origin="web", operator="alex", actor="alex")
        flagged = asyncio.run(athena.toolbox.call("list_cases", {"needs_attention": True}, ctx)).content
        plain = asyncio.run(athena.toolbox.call("list_cases", {}, ctx)).content
        not_flagged = asyncio.run(athena.toolbox.call("list_cases", {"needs_attention": False}, ctx)).content
        stats = {r["id"]: r for r in web.get("/api/inbox/stats").json()["cases"]}
        me = web.get("/api/me/now").json()
        listed = {r["id"]: r for r in web.get("/api/cases").json()}
        queue = {r["id"]: r["why"] for r in remote_mcp.my_queue(athena, alex)["cases"]}
        return {"mcp": queue.get(case.id), "briefing": case.id in reports.daily_briefing(athena),
                "page": "Athena is working this." in web.get("/inbox").text, "stats": stats[case.id]["needs_attention"], "now": (me["now"]["attention"], [r["id"] for r in me["attention"]]),
                "inbox": [r["id"] for r in web.get("/api/inbox").json()["cases"]], "cases": listed[case.id]["needs_attention"],
                "chat": case.id in said[-1], "terminal": terminal.Session(athena, out=io.StringIO()).greeting(),
                "tui": ns.status.attention, "tool": (case.id in flagged, case.id in not_flagged, case.id in plain),
                "plain_flag": '"needs_attention": true' in plain}

    got = readers()
    assert case.id in [c.id for c in athena.attention_queue()[0]]  # the background loop still works it
    assert got["stats"] is False and got["now"] == (0, []) and got["inbox"] == [] and got["cases"] is False
    assert not got["chat"] and "0 need attention" in got["terminal"] and got["tui"] == 0
    assert got["tool"] == (False, True, True) and not got["plain_flag"] and got["mcp"] is None and not got["briefing"] and not got["page"]

    thread(fake, 11, "customer", minutes_ago=-1)  # the customer writes again
    fake.convs[11]["updatedAt"] = fake.stamp()
    poll(athena)
    assert not brought_in_quiet(cases_by_ref(athena)["11"])
    got = readers()
    assert got["stats"] is True and got["now"] == (1, [case.id]) and got["inbox"] == [case.id] and got["cases"] is True
    assert got["chat"] and "1 need attention" in got["terminal"] and got["tui"] == 1
    assert got["tool"] == (True, False, True) and got["plain_flag"] and got["mcp"] == "needs attention" and got["briefing"] and got["page"]


def test_a_quiet_brought_in_ticket_is_no_late_engineering_update_on_a_persons_overview(tmp_path, monkeypatch, fake):
    """Item 4: the overview's count of engineering updates past due, and the case page's "Update overdue", leave out a
    ticket brought in already waiting, as the reports do, until its customer writes again."""
    from athena.db import DevIssue
    from athena.tools import case_snapshot
    from test_approvals_e2e_r9 import signed_in

    conversation(fake, 11, minutes_ago=600)
    athena = build(tmp_path, monkeypatch, ack=False)
    bring(athena)
    case_id = cases_by_ref(athena)["11"].id
    with athena.db.session() as s:
        s.add(DevIssue(case_id=case_id, url="https://github.com/acme/klasio/issues/7", title="Export breaks", state="open",
                       owner="tom", next_update_due=now() - timedelta(hours=1)))
    web = signed_in(athena, "alex@example.com")

    def late() -> tuple[int, list[bool]]:
        return (web.get("/api/me/now").json()["now"]["engineering_overdue"],
                [i.get("late") for i in case_snapshot(athena, case_id)["engineering_issues"]])

    assert late() == (0, [False])  # the case page's "Update overdue" reads "late"
    thread(fake, 11, "customer", minutes_ago=-1)  # the customer writes again
    fake.convs[11]["updatedAt"] = fake.stamp()
    poll(athena)
    assert late() == (1, [True])


def test_a_draft_on_a_quiet_brought_in_ticket_shows_on_home_with_no_first_response_clock(tmp_path, monkeypatch, fake):
    """Item 5 (Home's draft rows): an action waiting for review on a ticket brought in already waiting carries no "First
    response overdue" timer, however long after the bring-in; once the customer writes again it does. A reply the
    background run wrote for it, whose card is held, isn't on Home (round ten)."""
    from athena import morning

    conversation(fake, 11, minutes_ago=600)
    athena = build(tmp_path, monkeypatch, ack=False)
    bring(athena)
    case_id = cases_by_ref(athena)["11"].id
    with athena.db.session() as s:
        s.add(Draft(case_id=case_id, thread_key="act", kind="action", body="Refund the order", content_hash="act",
                    action={"tool": "refund"}, required_level=3))
        held = Draft(case_id=case_id, thread_key="held", kind="reply", body="Thanks for waiting.", status="pending",
                     required_level=3, content_hash="0" * 64, meta={NOTICE_HELD: "brought_in"})
        s.add(held)
    alex = athena.identity.get("alex")
    later = now() + timedelta(minutes=athena.config.policy.first_response_minutes + 60)

    def row() -> Any:
        return next(i for i in morning.needs_you(athena, alex, later) if i.kind == "draft" and i.extra.get("case_id") == case_id)

    def shown() -> bool:  # the held reply's row, next to the action's
        rows = [i for i in morning.needs_you(athena, alex, later) if i.kind == "draft" and i.extra.get("case_id") == case_id]
        return len(rows) == 2

    assert (row().timer, row().tone) == ("", "") and not shown()
    thread(fake, 11, "customer", minutes_ago=-1)  # the customer writes again
    fake.convs[11]["updatedAt"] = fake.stamp()
    poll(athena)
    assert (row().timer, row().tone) == ("First response overdue", "bad")  # (the customer's new word set the held reply aside)


def test_a_queued_draft_held_for_a_quiet_brought_in_ticket_raises_no_late_queue_alert(tmp_path, monkeypatch, fake):
    """Item 6: a reply drafted overnight for a ticket brought in already waiting sits in the queue with its card held.
    Hours later it is no "queued action waited past target"; once the customer writes again it counts as any other."""
    from athena import observability, queue
    from athena.dispatch import NOTICE_HELD

    conversation(fake, 11, minutes_ago=600)
    athena = build(tmp_path, monkeypatch, ack=False)
    bring(athena)
    case_id = cases_by_ref(athena)["11"].id
    with athena.db.session() as s:
        draft = Draft(case_id=case_id, thread_key="reply:11", kind="reply", body="Thanks for waiting.", content_hash="r11",
                      required_level=3, meta={NOTICE_HELD: "brought_in"})
        s.add(draft)
        s.flush()
        draft_id = draft.id
    queue.add(athena, case_id=case_id, kind="reply", level=3, draft_id=draft_id)
    later = now() + timedelta(hours=5)
    assert observability._queue_alerts(athena, later) == []

    thread(fake, 11, "customer", minutes_ago=-1)  # the customer writes again
    fake.convs[11]["updatedAt"] = fake.stamp()
    poll(athena)
    athena.offhours.settle()  # the customer's new word set the first draft aside
    assert observability._queue_alerts(athena, later) == []
    with athena.db.session() as s:  # a draft held the same way, now that the ticket woke: an ordinary late one
        draft = Draft(case_id=case_id, thread_key="reply:11b", kind="reply", body="Thanks for writing.", content_hash="r11b",
                      required_level=3, meta={NOTICE_HELD: "brought_in"})
        s.add(draft)
        s.flush()
        draft_id = draft.id
    queue.add(athena, case_id=case_id, kind="reply", level=3, draft_id=draft_id)
    assert [a.text for a in observability._queue_alerts(athena, later)] != []


@pytest.mark.parametrize("when", [None, "sometime"])
def test_a_teammate_reply_whose_time_cant_be_read_doesnt_count_as_a_person_acting_after_a_background_resolve(
        tmp_path, monkeypatch, fake, when):
    """Item 8: a teammate's reply with no time, or one that can't be read, is dated now, which says nothing about whether
    it came after the bring-in. It leaves the survey and follow-ups waiting; a reply with a readable later time lets them go."""
    from athena.events import InboundEvent

    desk(fake)
    athena = build(tmp_path, monkeypatch)
    bring(athena)
    case = cases_by_ref(athena)["14"]
    _resolve(athena, case.id, ToolContext(origin="proactive", case_id=case.id, extra={"background": True}))
    assert cases_by_ref(athena)["14"].meta[BROUGHT_IN].get("resolved_unseen")

    def reply(n: int, stamp: Any) -> None:
        payload = {"thread_ref": "14", "external_message_id": str(n), "by": SAM, **({"at": stamp} if stamp is not None else {})}
        asyncio.run(athena.ingest(InboundEvent(event_type="case.reply.sent", source="freescout", idempotency_key=f"reply:{n}",
                                               payload=payload)))

    reply(1404, when)
    assert cases_by_ref(athena)["14"].meta[BROUGHT_IN].get("resolved_unseen")
    reply(1405, at(-1))
    assert not cases_by_ref(athena)["14"].meta[BROUGHT_IN].get("resolved_unseen")


def test_not_me_on_a_quiet_brought_in_ticket_asks_the_next_person_with_its_real_wait_and_no_target(
        tmp_path, monkeypatch, fake):
    """Nit (owner_sla.pass_on): passing a quiet brought-in ticket on tells the next person how long the customer has
    waited and that it was brought in already waiting, not a target it is past."""
    from athena import owner_sla
    from test_owner_sla_r10 import WED, would_warn
    from test_owner_sla_r10 import world as sla_world

    athena, case_id = sla_world(tmp_path, monkeypatch, fake, owner=None)
    with athena.db.session() as s:
        c = s.get(Case, case_id)
        c.waiting_since = WED - timedelta(hours=10)
        c.meta = {**(c.meta or {}), BROUGHT_IN: {"at": WED.isoformat()}}
    assert brought_in_quiet(cases_by_ref(athena)["11"])
    said = asyncio.run(owner_sla.pass_on(athena, case_id, "tom", WED + timedelta(hours=2)))
    assert said.startswith("OK, I asked")
    line = would_warn(athena)[-1]["lines"][0]
    assert "waiting 12 h" in line and "brought in already waiting" in line and "target" not in line and "of " not in line


def test_home_counts_no_brought_in_ticket_among_the_cases_taken_in_while_you_were_away(tmp_path, monkeypatch, fake):
    """Nit (morning.already_done): "N cases taken in" counts what came in while the person was away, as the overview
    does; tickets brought in from before Athena saw them are not that, so a first bring-in of 30 doesn't read as 30 new.
    The overview's cases in and first-reply rate, and the product owner's first-reply rate, leave it out the same way
    (round ten), also once it has been answered."""
    from athena import morning
    from athena.overview import overview
    from athena.techwatch.reports import product_health

    conversation(fake, 11, minutes_ago=600)
    athena = build(tmp_path, monkeypatch, ack=False)
    since = now() - timedelta(minutes=1)
    bring(athena)
    conversation(fake, 12, minutes_ago=0)
    poll(athena)
    got = cases_by_ref(athena)
    with athena.db.session() as s:
        old = s.get(Case, got["11"].id)
        old.first_response_at = old.created_at + timedelta(hours=9)  # answered long after its target
        product = old.product_id
    alex = athena.identity.get("alex")
    taken = [x for x in morning.already_done(athena, alex, since) if x["kind"] == "case"]
    assert [x["count"] for x in taken] == [1]
    stats = overview(athena, alex)["stats"]
    assert stats["cases_in"] == 1 and stats["sla"]["due"] == 0
    klasio = next(p for p in athena.products.all() if p.id == product)
    assert product_health(athena, klasio)["first_response_sla"]["due"] == 0


# ----- round twelve -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("first", ["straight to Lee", "pending with Sam first"])
@pytest.mark.parametrize("flag", [True, False])
def test_a_held_case_whose_ticket_is_pending_comes_back_on_the_queue_when_freescouts_clock_runs_ahead(
        tmp_path, monkeypatch, fake, first, flag):
    """Must-fix 1: the ticket of a held case is pending in FreeScout though its customer spoke last, and FreeScout's
    clock runs ahead of Athena's. Pending doesn't send the case to awaiting the customer while it is held, and once
    the ticket is with someone on the list the case is back on the queue with the wait from before the bring-in."""
    athena = _held_for_an_owner_left_out(tmp_path, monkeypatch, fake)
    athena.config.features["helpdesk_open_tickets"] = flag
    mark_at = parse_time(cases_by_ref(athena)["11"].meta[BROUGHT_IN]["at"])
    if first == "pending with Sam first":
        set_status(fake, 11, "pending", assignee=SAM)
        asyncio.run(sync(athena, pace=0))
        fake.convs[11]["updatedAt"] = fake.stamp()
        poll(athena)
        case = cases_by_ref(athena)["11"]
        assert case.status != "awaiting_customer" and case.meta[BROUGHT_IN].get("held_for_owner") and case.waiting_since is None
    set_status(fake, 11, "pending", assignee=LEE)
    asyncio.run(sync(athena, pace=0))
    fake.convs[11]["updatedAt"] = fake.stamp()
    poll(athena)
    case = cases_by_ref(athena)["11"]
    assert not case.meta[BROUGHT_IN].get("held_for_owner")
    assert case.status != "awaiting_customer" and case.needs_attention and case.waiting_since == mark_at
    assert case.id in [c.id for c in athena.attention_queue()[0]]
    assert brought_in_quiet(case) and brought_in_wait(case)


def test_a_held_case_resolved_in_athena_stays_held_when_its_ticket_goes_to_someone_on_the_list_still_pending(
        tmp_path, monkeypatch, fake):
    """Should-fix 3: a held case a person resolved in Athena. Its ticket goes to Lee, still pending with the customer
    speaking last: the case stays resolved and held, with no wait written on it. When the ticket opens again, the case
    reopens and is back on the queue."""
    athena = _held_for_an_owner_left_out(tmp_path, monkeypatch, fake)
    poll(athena)  # the poll has its place: later ones read pending tickets too
    case_id = cases_by_ref(athena)["11"].id
    with athena.db.session() as s:
        c = s.get(Case, case_id)
        c.status, c.resolved_at = "resolved", now()
    set_status(fake, 11, "pending", assignee=LEE)
    fake.convs[11]["updatedAt"] = fake.stamp()
    poll(athena)
    case = cases_by_ref(athena)["11"]
    assert case.status == "resolved" and case.meta[BROUGHT_IN].get("held_for_owner") and case.waiting_since is None
    assert not case.needs_attention
    set_status(fake, 11, "active", assignee=LEE)
    fake.convs[11]["updatedAt"] = fake.stamp()
    poll(athena)
    case = cases_by_ref(athena)["11"]
    assert case.status == "investigating" and not case.meta[BROUGHT_IN].get("held_for_owner")
    assert case.waiting_since is not None and case.needs_attention


def _quiet_case(athena, n: int, *, at_: Any, attention: bool = True) -> Case:
    """A case like one brought in already waiting, made in the database directly (the bulk tests below)."""
    return Case(org_id=athena.config.organization_id, kind="customer", title=f"Old {n}", status="new", source="freescout",
                connector="freescout", thread_ref=f"q{n}", needs_attention=attention, waiting_since=at_ - timedelta(hours=10),
                last_activity_at=at_, meta={BROUGHT_IN: {"at": at_.isoformat()}})


def test_list_cases_finds_a_case_that_needs_attention_behind_hundreds_of_quiet_brought_in_tickets(tmp_path, monkeypatch, fake):
    """Should-fix 2A: 550 quiet brought-in tickets, more recently active than an ordinary case that needs attention.
    `list_cases(needs_attention=true)` still finds the ordinary one."""
    athena = build(tmp_path, monkeypatch, ack=False)
    t = now()
    with athena.db.session() as s:
        real = Case(org_id=athena.config.organization_id, kind="customer", title="Real", status="new", source="freescout",
                    connector="freescout", thread_ref="real", needs_attention=True, last_activity_at=t - timedelta(days=1))
        s.add(real)
        s.add_all([_quiet_case(athena, n, at_=t) for n in range(550)])
        s.flush()
        real_id = real.id
    ctx = ToolContext(origin="web", operator="alex", actor="alex")
    got = asyncio.run(athena.toolbox.call("list_cases", {"needs_attention": True}, ctx)).content
    assert real_id in got


def test_with_the_flag_off_list_cases_without_attention_reads_as_on_main(tmp_path, monkeypatch, fake):
    """Should-fix 2B: with `helpdesk_open_tickets` off and nothing brought in, `list_cases(needs_attention=false)` finds
    the cases whose flag is down, however many flagged ones sort before them, and the database leaves the flagged ones
    out, as before issue #180."""
    athena = build(tmp_path, monkeypatch, ack=False)
    athena.config.features["helpdesk_open_tickets"] = False
    t = now()
    with athena.db.session() as s:
        calm = Case(org_id=athena.config.organization_id, kind="customer", title="Calm", status="new", source="freescout",
                    connector="freescout", thread_ref="calm", severity="sev3", needs_attention=False, last_activity_at=t - timedelta(days=1))
        s.add(calm)
        s.add_all([Case(org_id=athena.config.organization_id, kind="customer", title=f"Busy {n}", status="new", source="freescout",
                        connector="freescout", thread_ref=f"b{n}", severity="sev1", needs_attention=True, last_activity_at=t)
                   for n in range(510)])
        s.flush()
        calm_id = calm.id
    from athena import tools

    read: list[str] = []
    real = tools.wants_attention
    monkeypatch.setattr(tools, "wants_attention", lambda c: read.append(c.id) or real(c))
    ctx = ToolContext(origin="web", operator="alex", actor="alex")
    got = asyncio.run(athena.toolbox.call("list_cases", {"needs_attention": False}, ctx)).content
    assert calm_id in got and "Busy" not in got
    assert set(read) == {calm_id}  # the database leaves out the flagged ones, as before: none is read to be dropped


def test_a_flag_on_a_case_gone_between_reads_says_unknown_case(tmp_path, monkeypatch, fake):
    """Nit 1: a case deleted while a flag is being raised is an unknown case, not a crash."""
    from athena import riskflags

    athena = build(tmp_path, monkeypatch, ack=False)
    with athena.db.session() as s:
        case = Case(org_id=athena.config.organization_id, kind="customer", title="Gone", status="new", source="manual")
        s.add(case)
        s.flush()
        case_id = case.id

    def gone(c: Any) -> bool:
        with athena.db.session() as s2:
            s2.delete(s2.get(Case, case_id))
        return False

    monkeypatch.setattr(riskflags, "brought_in_quiet", gone)
    with pytest.raises(ValueError, match="unknown case"):
        asyncio.run(athena.riskflags.raise_flag(case_id, "at_risk", reason="r", evidence=["e"], source="rule", actor="athena"))


def test_held_queued_drafts_dont_hide_a_late_ordinary_one_from_the_queue_alert(tmp_path, monkeypatch, fake):
    """Nit 2: the queue alert reads a bounded number of rows; held drafts of quiet brought-in tickets, however many and
    however old, don't use that up before an ordinary late action is reached."""
    from athena import observability, queue

    monkeypatch.setattr(observability, "MAX_ROWS", 3)
    for cid in (11, 12, 13, 14):
        conversation(fake, cid, minutes_ago=600)
    athena = build(tmp_path, monkeypatch, ack=False)
    bring(athena)
    got = cases_by_ref(athena)
    assert all(brought_in_quiet(got[str(cid)]) for cid in (11, 12, 13, 14))
    with athena.db.session() as s:
        case = Case(org_id=athena.config.organization_id, kind="customer", title="Plain", status="new", source="manual")
        s.add(case)
        s.flush()
        plain = case.id
    for i, cid in enumerate((11, 12, 13, 14)):  # the oldest rows: a held reply on each quiet ticket
        quiet = got[str(cid)].id
        with athena.db.session() as s:
            draft = Draft(case_id=quiet, thread_key=f"held:{i}", kind="reply", body="Thanks for waiting.", content_hash=f"h{i}",
                          required_level=3, meta={NOTICE_HELD: "brought_in"})
            s.add(draft)
            s.flush()
            draft_id = draft.id
        queue.add(athena, case_id=quiet, kind="reply", level=3, draft_id=draft_id)
    queue.add(athena, case_id=plain, kind="reply", level=3)
    assert [a.text for a in observability._queue_alerts(athena, now() + timedelta(hours=5))] != []


def test_brought_in_tickets_are_no_new_tickets_and_no_resolution_time_in_the_inbox_figures_and_todays_tiles(
        tmp_path, monkeypatch, fake):
    """Nit 4 (DECIDED): the inbox's "New tickets" and median time to resolution, and the chat app's "New today" tiles,
    leave out a ticket brought in, as the overview and "cases taken in" do: it didn't come in today, and its wait began
    before Athena saw it. A ticket that came in the ordinary way counts."""
    from athena import morning
    from athena.inbox_stats import inbox_stats

    conversation(fake, 11, minutes_ago=600)
    athena = build(tmp_path, monkeypatch, ack=False)
    bring(athena)
    conversation(fake, 12, minutes_ago=0)
    poll(athena)
    got = cases_by_ref(athena)
    with athena.db.session() as s:
        for ref, hours in (("11", 1), ("12", 2)):
            c = s.get(Case, got[ref].id)
            c.status, c.resolved_at = "resolved", c.created_at + timedelta(hours=hours)
    alex = athena.identity.get("alex")
    at_ = now() + timedelta(hours=3)
    st = inbox_stats(athena, alex, at=at_)
    tickets = next(k for k in st["kinds"] if k["key"] == "ticket")
    assert tickets["count"] == 1
    assert st["resolution"]["count"] == 1 and st["resolution"]["median"] == 120
    assert st["resolved"]["count"] == 2
    tiles = morning.glance(athena, alex, [], morning.profile_of(athena, alex)[1], now())
    assert {t["kind"]: t["count"] for t in tiles["new_today"]}["ticket"] == 1


# ----- round thirteen ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("owner_sla", [False, True])
def test_a_quiet_brought_in_ticket_rated_sev1_reads_as_a_plain_rating_until_it_wakes(tmp_path, monkeypatch, fake, owner_sla):
    """Must-fix 1: a background run rated a ticket brought in already waiting sev1. While it is quiet, a person sees
    "Sev 1" in a muted tone wherever a severity is worded or coloured (the inbox row and page, "Waiting on us", the
    console's case page, the chat app's case and case list), never "Urgent" or the bad tone; the stored severity stays
    sev1 for the model and integrations. Once the customer writes again it reads "Urgent" as usual."""
    from athena import owner_sla as sla
    from athena.inbox_stats import open_cases
    from athena.tools import case_snapshot
    from test_approvals_e2e_r9 import signed_in

    conversation(fake, 11, minutes_ago=600)
    set_status(fake, 11, "active", assignee=SAM)
    athena = build(tmp_path, monkeypatch, ack=False)
    athena.config.features["owner_sla"] = owner_sla
    bring(athena)
    case_id = cases_by_ref(athena)["11"].id
    ctx = ToolContext(origin="proactive", case_id=case_id)  # a background run on the case
    assert not asyncio.run(athena.toolbox.call("update_case", {"case_id": case_id, "severity": "sev1"}, ctx)).is_error
    case = cases_by_ref(athena)["11"]
    assert case.severity == "sev1" and brought_in_quiet(case)
    sam = athena.identity.get("sam")
    web = signed_in(athena, "alex@example.com")

    def shown() -> dict[str, Any]:
        row = {r["id"]: r for r in open_cases(athena, sam)[0]}[case_id]
        queue = {r["id"]: r for r in sla.queue(athena, sam)}.get(case_id) if owner_sla else None
        listed = {r["id"]: r for r in web.get("/api/cases").json()}[case_id]
        return {"row": (row["severity_words"], row["severity_tone"], row.get("severity_plain")),
                "queue": queue and (queue["severity"], queue["severity_words"]),
                "snap": (case_snapshot(athena, case_id)["case"]["severity"], case_snapshot(athena, case_id)["case"].get("severity_plain")),
                "list": (listed["severity"], listed.get("severity_plain")),
                "page": web.get(f"/cases/{case_id}").text, "inbox": web.get("/inbox").text}

    got = shown()
    assert got["row"] == ("Sev 1", "muted", True)
    assert got["queue"] == ("sev1", "Sev 1") if owner_sla else got["queue"] is None
    assert got["snap"] == ("sev1", True) and got["list"] == ("sev1", True)
    assert 'class="chip sev1"' not in got["page"] and "Urgent" not in got["inbox"]
    assert 'writes again">Sev 1</span>' in got["page"]  # the case page's chip: the plain rating's words

    thread(fake, 11, "customer", minutes_ago=-1)  # the customer writes again
    fake.convs[11]["updatedAt"] = fake.stamp()
    poll(athena)
    assert not brought_in_quiet(cases_by_ref(athena)["11"])
    got = shown()
    assert got["row"] == ("Urgent", "bad", False)
    assert got["queue"] == ("sev1", "urgent") if owner_sla else got["queue"] is None
    assert got["snap"] == ("sev1", False) and got["list"] == ("sev1", False)
    assert 'class="chip sev1"' in got["page"] and "Urgent" in got["inbox"]


@pytest.mark.parametrize("rule", ["reopens", "low score"])
def test_the_tick_rules_leave_a_quiet_brought_in_ticket_alone_and_write_no_audit_row_each_round(
        tmp_path, monkeypatch, fake, rule):
    """Should-fix 1: the reopen and low-score rules, which look at the same history every tick, skip a quiet brought-in
    ticket as the long-wait rule does: no flag and no `flag.held` row each round. Once the customer writes again they
    flag it as any case."""
    from athena.db_feedback import CsatResponse
    from athena.db_flags import CaseFlag

    conversation(fake, 11, minutes_ago=600)
    athena = build(tmp_path, monkeypatch, ack=False)
    athena.config.features["risk_flags"] = True
    bring(athena)
    case_id = cases_by_ref(athena)["11"].id
    if rule == "reopens":
        for _ in range(athena.config.risk_flags.reopen_threshold):
            athena.db.audit(athena.config.organization_id, "athena", "case.reopened", case_id)
    else:
        with athena.db.session() as s:
            s.add(CsatResponse(org_id=athena.config.organization_id, case_id=case_id, token="t11", score=1, answered_at=now()))
    for _ in range(5):
        asyncio.run(athena.riskflags.tick())
    assert count(athena, CaseFlag) == 0 and audits(athena, "flag.held") == []

    thread(fake, 11, "customer", minutes_ago=-1)  # the customer writes again
    fake.convs[11]["updatedAt"] = fake.stamp()
    poll(athena)
    assert not brought_in_quiet(cases_by_ref(athena)["11"])
    athena.config.risk_flags.long_wait_hours = 10_000  # the long-wait rule out of the way: the flag must be this rule's
    asyncio.run(athena.riskflags.tick())
    with athena.db.session() as s:
        flags = [(f.type, f.reason) for f in s.scalars(select(CaseFlag).where(CaseFlag.case_id == case_id))]
    assert len(flags) == 1 and flags[0][0] == "at_risk"
    assert ("reopened" if rule == "reopens" else "rated their case") in flags[0][1]


@pytest.mark.parametrize("then", ["active", "pending"])
def test_a_held_case_whose_customer_message_has_no_time_isnt_stuck_waiting_on_the_customer(tmp_path, monkeypatch, fake, then):
    """Should-fix 2: a held case whose customer's message has no time. With the flag off, a poll reads its ticket pending
    with another owner the connection leaves out; the case stays as it was (pending doesn't send it to awaiting the
    customer). When the ticket goes to someone on the list, the case is back on the queue with the wait from before."""
    MAX = {"id": 8, "firstName": "Max", "lastName": "Teammate", "email": "max@example.com"}
    athena = _held_for_an_owner_left_out(tmp_path, monkeypatch, fake, untimed=True)
    athena.config.features["helpdesk_open_tickets"] = False
    poll(athena)  # the poll has its place: later ones read pending tickets too
    set_status(fake, 11, "pending", assignee=MAX)
    fake.convs[11]["updatedAt"] = fake.stamp()
    poll(athena)
    case = cases_by_ref(athena)["11"]
    assert case.status != "awaiting_customer" and case.meta[BROUGHT_IN].get("held_for_owner")
    set_status(fake, 11, then, assignee=LEE)
    fake.convs[11]["updatedAt"] = fake.stamp()
    poll(athena)
    case = cases_by_ref(athena)["11"]
    assert not case.meta[BROUGHT_IN].get("held_for_owner")
    assert case.status != "awaiting_customer" and case.waiting_since is not None and case.needs_attention
    assert brought_in_quiet(case)


def test_the_models_evidence_joins_a_persons_flag_already_up_on_a_quiet_ticket_with_nothing_else(tmp_path, monkeypatch, fake):
    """Nit 1: a person flagged a quiet brought-in ticket legal by hand. The model's flag_case on it adds its evidence to
    that flag and says so; no notice goes out, the severity stays and the case isn't brought back to attention."""
    from athena.db_flags import CaseFlag

    conversation(fake, 11, minutes_ago=600)
    athena = build(tmp_path, monkeypatch, ack=False)
    athena.config.features["risk_flags"] = True
    athena.toolbox.register(athena.riskflags._tool())
    bring(athena)
    case_id = cases_by_ref(athena)["11"].id
    asyncio.run(athena.riskflags.raise_flag(case_id, "legal", reason="Called us", evidence=["phone call"], source="person",
                                            actor="alex"))
    with athena.db.session() as s:
        c = s.get(Case, case_id)
        c.severity, c.needs_attention = "sev3", False
    sent: list[str] = []

    async def notify_team(text: str, **kw: Any) -> None:
        sent.append(text)

    athena.dispatcher.notify_team = notify_team  # type: ignore[method-assign]
    ctx = ToolContext(origin="proactive", case_id=case_id, extra={"background": True})
    ask = {"case_id": case_id, "type": "legal", "reason": "Mentions a lawyer", "evidence": ["my lawyer will call"]}
    out = asyncio.run(athena.toolbox.call("flag_case", ask, ctx))
    assert not out.is_error and "already up" in out.content
    with athena.db.session() as s:
        flag = s.scalars(select(CaseFlag).where(CaseFlag.case_id == case_id)).one()
        assert flag.evidence == ["phone call", "my lawyer will call"]
        c = s.get(Case, case_id)
        assert (c.severity, c.needs_attention) == ("sev3", False)
    assert sent == [] and brought_in_quiet(cases_by_ref(athena)["11"])


@pytest.mark.parametrize("flag", [True, False])
def test_the_late_queue_alert_reads_its_drafts_in_its_one_query(tmp_path, monkeypatch, fake, flag):
    """Nit 4: the late-queue alert looks up no draft or case row by row (up to 2,000 a round), with the flag on or off;
    it still leaves out a held draft and still finds an ordinary late one."""
    from athena import observability, queue

    conversation(fake, 11, minutes_ago=600)
    athena = build(tmp_path, monkeypatch, ack=False)
    bring(athena)
    athena.config.features["helpdesk_open_tickets"] = flag
    quiet = cases_by_ref(athena)["11"].id
    with athena.db.session() as s:
        held = Draft(case_id=quiet, thread_key="held", kind="reply", body="Thanks for waiting.", content_hash="h",
                     required_level=3, meta={NOTICE_HELD: "brought_in"})
        plain = Case(org_id=athena.config.organization_id, kind="customer", title="Plain", status="new", source="manual")
        s.add_all([held, plain])
        s.flush()
        held_id, plain_id = held.id, plain.id
    queue.add(athena, case_id=quiet, kind="reply", level=3, draft_id=held_id)
    late = now() + timedelta(hours=5)
    assert observability._queue_alerts(athena, late) == []

    def no_lookup(*a: Any, **kw: Any) -> Any:
        raise AssertionError("a lookup row by row")

    monkeypatch.setattr(athena.dispatcher, "get", no_lookup)
    monkeypatch.setattr(athena.dispatcher, "card_held", no_lookup)
    assert observability._queue_alerts(athena, late) == []
    queue.add(athena, case_id=plain_id, kind="reply", level=3)
    assert [a.text for a in observability._queue_alerts(athena, late)] != []


# ----- round fourteen ---------------------------------------------------------------------------------------------


def test_an_unrated_quiet_ticket_reads_unrated_not_as_a_plain_rating(tmp_path, monkeypatch, fake):
    """Should-fix 1: a brought-in ticket nobody has rated keeps reading "Unrated" (with owner_sla on) or its usual
    "Normal": it is never shown as a plain rating, so the chat app and the console can't disagree about it."""
    from athena.inbox_stats import open_cases
    from athena.tools import case_snapshot
    from test_approvals_e2e_r9 import signed_in

    conversation(fake, 11, minutes_ago=600)
    athena = build(tmp_path, monkeypatch, ack=False)
    athena.config.features["owner_sla"] = True
    bring(athena)
    case = cases_by_ref(athena)["11"]
    assert brought_in_quiet(case) and not case.severity_set_by
    alex = athena.identity.get("alex")
    row = {r["id"]: r for r in open_cases(athena, alex)[0]}[case.id]
    assert (row["severity_words"], row["severity_tone"], row["severity_plain"]) == ("Unrated", "muted", False)
    assert case_snapshot(athena, case.id)["case"]["severity_plain"] is False
    web = signed_in(athena, "alex@example.com")
    assert {r["id"]: r for r in web.get("/api/cases").json()}[case.id]["severity_plain"] is False
    assert ">unrated</span>" in web.get(f"/cases/{case.id}").text


def test_a_report_for_an_owner_left_out_takes_no_hidden_customer_message_as_a_wait(tmp_path, monkeypatch, fake):
    """Nit 2: the team answered a brought-in ticket last. A customer message hidden in FreeScout is added, and the ticket
    goes to an owner the connection leaves out: the poll's report for that owner takes no wait from the hidden message,
    as the reads for an owner on the list don't."""
    conversation(fake, 12, minutes_ago=900)
    thread(fake, 12, "message", minutes_ago=800)
    set_status(fake, 12, "pending", assignee=LEE)
    conversation(fake, 13, minutes_ago=600)  # an active one, so the first poll has a place to start from
    athena = build(tmp_path, monkeypatch, ack=False)
    athena.connectors.get("freescout").settings["assignees"] = [-1, 12]
    bring(athena)
    poll(athena)  # the poll has its place: later ones read pending tickets too
    case = cases_by_ref(athena)["12"]
    assert (case.status, case.waiting_since) == ("awaiting_customer", None)
    thread(fake, 12, "customer", minutes_ago=1, state="hidden")
    set_status(fake, 12, "pending", assignee=SAM)
    fake.convs[12]["updatedAt"] = fake.stamp()
    poll(athena)
    case = cases_by_ref(athena)["12"]
    assert case.assignee is None or case.assignee == "sam"
    assert (case.status, case.waiting_since, case.needs_attention) == ("awaiting_customer", None, False)


def test_the_reopen_rule_asks_about_quiet_tickets_only_for_cases_it_would_flag_and_in_pieces(tmp_path, monkeypatch, fake):
    """Nit 1: the reopen rule asks which cases are quiet brought-in tickets only for those it would flag (not one already
    flagged), and asks in pieces, so a big bring-in stays under the database's limit on one query's values."""
    from sqlalchemy import event, insert

    from athena import riskflags
    from athena.db_flags import CaseFlag
    from athena.riskflags import RiskFlags

    monkeypatch.setattr(riskflags, "QUIET_CHUNK", 100, raising=False)
    athena = build(tmp_path, monkeypatch, ack=False)
    athena.config.features["risk_flags"] = True
    org, t, n = athena.config.organization_id, now(), 1_000
    with athena.db.session() as s:
        s.execute(insert(Case), [{"id": f"case_q{i}", "org_id": org, "kind": "customer", "title": "Old", "status": "new",
                                  "source": "freescout", "severity": "sev3", "severity_set_by": "athena",
                                  "needs_attention": True, "waiting_since": t - timedelta(hours=10), "last_activity_at": t,
                                  "created_at": t, "meta": {BROUGHT_IN: {"at": t.isoformat()}}} for i in range(n)])
        s.execute(insert(Case), [{"id": "case_flagged", "org_id": org, "kind": "customer", "title": "Flagged", "status": "new",
                                  "source": "manual", "created_at": t, "last_activity_at": t, "meta": {}}])
        s.execute(insert(AuditEvent), [{"org_id": org, "case_id": cid, "actor": "athena", "action": "case.reopened", "detail": {},
                                        "created_at": t} for cid in [f"case_q{i}" for i in range(n)] + ["case_flagged"] for _ in range(2)])
        s.add(CaseFlag(org_id=org, case_id="case_flagged", type="at_risk", reason="r", evidence=["e"], source="person",
                       created_by="alex"))
    asked: list[str] = []
    real = RiskFlags._quiet

    def spy(s: Any, ids: Any) -> set[str]:
        ids = list(ids)
        asked.extend(ids)
        return real(s, ids)

    monkeypatch.setattr(RiskFlags, "_quiet", staticmethod(spy))
    widest = [0]

    def values(conn: Any, cursor: Any, statement: str, params: Any, context: Any, many: bool) -> None:
        if "FROM cases" in statement and not many:
            widest[0] = max(widest[0], len(params) if isinstance(params, (list, tuple, dict)) else 0)

    event.listen(athena.db.engine, "before_cursor_execute", values)
    try:
        assert asyncio.run(athena.riskflags._reopens()) == 0
    finally:
        event.remove(athena.db.engine, "before_cursor_execute", values)
    assert "case_flagged" not in asked and len(asked) == n
    assert widest[0] <= 110  # a hundred case ids, and the few other values, a query
    assert count(athena, CaseFlag) == 1 and audits(athena, "flag.held") == []

    from athena.db_feedback import CsatResponse  # the low-score rule asks the same way

    with athena.db.session() as s:
        s.add(CsatResponse(org_id=org, case_id="case_flagged", token="tf", score=1, answered_at=now() - timedelta(minutes=1)))
    asked.clear()
    assert asyncio.run(athena.riskflags._low_scores(now())) == 0
    assert "case_flagged" not in asked


def test_the_late_queue_alert_judges_a_held_draft_by_its_own_case(tmp_path, monkeypatch, fake):
    """Nit 3: a queued row whose case isn't its draft's (no normal path makes one) is judged by the draft's own case, as
    the off-hours shift does: a draft held for a quiet brought-in ticket raises no late-queue alert either way."""
    from athena import observability, queue

    conversation(fake, 11, minutes_ago=600)
    athena = build(tmp_path, monkeypatch, ack=False)
    bring(athena)
    quiet = cases_by_ref(athena)["11"].id
    with athena.db.session() as s:
        held = Draft(case_id=quiet, thread_key="held", kind="reply", body="Thanks for waiting.", content_hash="h",
                     required_level=3, meta={NOTICE_HELD: "brought_in"})
        other = Case(org_id=athena.config.organization_id, kind="customer", title="Other", status="new", source="manual")
        s.add_all([held, other])
        s.flush()
        held_id, other_id = held.id, other.id
    queue.add(athena, case_id=other_id, kind="reply", level=3, draft_id=held_id)
    assert athena.offhours._held(next(r for r in queue.pending(athena) if r.draft_id == held_id))
    assert observability._queue_alerts(athena, now() + timedelta(hours=5)) == []
