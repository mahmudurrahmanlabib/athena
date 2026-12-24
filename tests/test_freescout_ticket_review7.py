"""Issue 178, review 7: a close Athena can't stand behind is never stored, the card's controls follow the settings,
errors are redacted before they are cut, the close reads the ticket strictly, and read markers stay few.

FreeScout is faked at the HTTP level (test_freescout_status_tags.TaggingFreeScout).
"""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select, update

from athena import redact, ticket_changes
from athena.connectors.base import Delivery
from athena.db import KV, QuestLog, now
from athena.dispatch import DispatchError
from athena.tooling import ToolContext
from test_freescout_send_guard import approve, audits, connector, posts, world
from test_freescout_status_tags import (  # noqa: F401  (fake is a fixture)
    TaggingFreeScout,
    closing_draft,
    csrf,
    fake,
    last_draft,
    read_marker,
    signed_in,
    timeline,
)
from test_helpdesk_truth_r10 import case_for

BODY = "Fixed in 2.4.1, update and it works."
NO_RECORD_NOTE = "Will not close the ticket: Athena has no record of which messages this reply was written from"
SECRET = "sk-straddle-0123456789abcdef"


def fresh() -> ToolContext:
    """A tool context with no record of anything read: a new chat turn, an MCP call."""
    return ToolContext(origin="cli", actor="athena (cli)")


def reply(athena, ctx: ToolContext | None = None, **fields: Any):
    return asyncio.run(athena.toolbox.call("draft_reply", {"case_id": case_for(athena, "11").id, "body": BODY, **fields},
                                           ctx or fresh()))


def recorded_reply(athena, **fields: Any):
    """A reply written from a get_case it was given the read marker of."""
    ctx = fresh()
    marker = read_marker(athena, case_for(athena, "11").id, ctx)
    assert bool(marker) == ticket_changes.close_allowed(connector(athena))  # a marker only where the reply may close the ticket
    out = reply(athena, ctx, **({"read_marker": marker} if marker else {}), **fields)
    assert not out.is_error, out.content
    return last_draft(athena)


def ticket_keys(shown: dict[str, Any]) -> set[str]:
    return {k for k in shown if k.startswith("ticket")}


def as_reviewer(athena, email: str = "lou@example.com"):
    return signed_in(athena, email)


def page_and_row(athena, d, c=None) -> tuple[str, dict[str, Any]]:
    """The console's card for the draft, and its row in /api/approvals (what the chat app's card is drawn from)."""
    if c is None:
        c = as_reviewer(athena)
        try:
            return page_and_row(athena, d, c)
        finally:
            c.__exit__(None, None, None)
    html = c.get(f"/drafts/{d.id}").text
    [row] = [x for x in c.get("/api/approvals").json()["drafts"] if x["id"] == d.id]
    return html, row


def never_closes(athena, fake, d, why: str) -> None:
    """The draft carries no close and says why; the send leaves the ticket open with nothing to skip."""
    assert not (d.meta.get("ticket") or {}).get("close") and "needs_person" not in d.meta
    assert any(n.startswith("Will not close the ticket: ") and why in n for n in d.meta.get("ticket_notes") or []), d.meta
    approve(athena, d)
    assert posts(fake)[-1]["status"] == "active" and fake.convs[11]["status"] != "closed"
    assert audits(athena, "dispatch.close_skipped") == []


# ----- a close without a record of what was read is never stored (6b 1a, 6c 3) ---------------------------------------


@pytest.mark.parametrize("bad", ["left out", "unknown", "another case", "malformed", "wrong case letters", "cut answer"])
def test_a_close_without_a_record_of_what_the_reply_was_written_from_is_never_stored(tmp_path, monkeypatch, fake, bad):
    from athena.db import Case

    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    case_id = case_for(athena, "11").id
    ctx, given = fresh(), {}
    if bad == "another case":
        with athena.db.session() as s:
            other = Case(org_id=athena.config.organization_id, title="Another one", kind="customer", status="new",
                         connector=case_for(athena, "11").connector)
            s.add(other)
            s.commit()
            other_id = other.id
        given = {"read_marker": read_marker(athena, other_id)}
    elif bad == "unknown":
        given = {"read_marker": "rm_" + "a" * 24}
    elif bad == "malformed":
        given = {"read_marker": "rm_bad marker!"}
    elif bad == "wrong case letters":
        given = {"read_marker": read_marker(athena, case_id).upper()}
    elif bad == "cut answer":
        with athena.db.session() as s:
            s.get(Case, case_id).summary = "y" * 25000
            s.commit()
        got = asyncio.run(athena.toolbox.call("get_case", {"case_id": case_id}, ctx))
        assert "[truncated" in got.content and '"read_marker"' not in got.content
    out = reply(athena, ctx, close_ticket=True, **given)
    assert not out.is_error and "Will not close the ticket" in out.content
    d = last_draft(athena)
    assert ticket_changes.SEEN not in d.meta
    never_closes(athena, fake, d, NO_RECORD_NOTE.removeprefix("Will not close the ticket: ")
                 if bad in ("left out", "cut answer") else "read_marker")


def test_a_close_with_its_record_is_still_stored(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    d = recorded_reply(athena, close_ticket=True)
    assert d.meta["ticket"] == {"close": True} and d.meta["needs_person"] is True and not d.meta.get("ticket_notes")
    approve(athena, d)
    assert posts(fake)[-1]["status"] == "closed"


@pytest.mark.parametrize("marker", [None, "rm_" + "a" * 24])
def test_with_closing_off_the_writer_gets_one_reason_not_two(tmp_path, monkeypatch, fake, marker):
    from test_freescout_status_tags import another_connection_may

    athena = world(tmp_path, monkeypatch, fake)
    another_connection_may(monkeypatch, close=True)  # with closing off everywhere the tool has no close_ticket (review 8)
    out = reply(athena, close_ticket=True, **({"read_marker": marker} if marker else {}))
    assert not out.is_error and "closing on send is off for this connection" in out.content
    assert "no record of which messages" not in out.content and "read_marker" not in out.content
    d = last_draft(athena)
    assert d.meta["ticket_notes"] == ["closing on send is off for this connection (allow_close_on_send), so this reply won't "
                                      "close the ticket"]


# ----- a reviewer can't tick close on a draft without a record (6b 1b) ----------------------------------------------


def test_a_reviewer_cant_tick_close_on_a_draft_without_a_record_and_isnt_offered_the_box(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True, allow_tags_on_send=True)
    assert not reply(athena).is_error  # no get_case, no marker: nothing says what it was written from
    d = last_draft(athena)
    assert ticket_changes.SEEN not in d.meta
    with pytest.raises(ValueError) as refused:
        asyncio.run(ticket_changes.revise(connector(athena), d.kind, d.meta, {"close_ticket": True}))
    assert "Athena has no record of which messages this reply was written from" in str(refused.value)
    c = as_reviewer(athena)
    try:
        r = c.post(f"/api/drafts/{d.id}/edit", json={"body": d.body, "close_ticket": True})
        assert r.status_code == 409 and "no record of which messages" in r.json()["detail"]
        r = c.post(f"/ui/drafts/{d.id}/edit", data={"body": d.body, "token": csrf(c, f"/drafts/{d.id}"), "ticket_form": "close tags",
                                                     "close_ticket": "1"}, follow_redirects=False)
        assert r.status_code == 303 and "no+record" in r.headers["location"]
        assert len(athena.dispatcher.pending()) == 1
        html, row = page_and_row(athena, d, c)  # one signed-in client: a second app start registers the tools twice
    finally:
        c.__exit__(None, None, None)
    assert 'name="close_ticket"' not in html and 'name="tags_add"' in html  # tags may still change
    card = athena.dispatcher.describe(d)  # what Slack, Mattermost, Telegram, Discord and the chat app's edit answer get
    for shown in (row, card):
        assert shown["ticket_close_editable"] is False and shown["ticket_tags_editable"] is True


def test_a_draft_with_its_record_offers_the_close_box(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    d = recorded_reply(athena)
    html, row = page_and_row(athena, d)
    assert 'name="close_ticket"' in html and 'name="tags_add"' not in html
    assert row["ticket_close_editable"] is True and row["ticket_tags_editable"] is False
    ticket = asyncio.run(ticket_changes.revise(connector(athena), d.kind, d.meta, {"close_ticket": True}))
    assert ticket == ({"close": True}, [])


# ----- the card's controls follow the settings (6b 3) ----------------------------------------------------------------


@pytest.mark.parametrize("close, tags", [(False, False), (True, False), (False, True), (True, True)])
def test_the_ticket_controls_show_only_what_the_connection_allows(tmp_path, monkeypatch, fake, close, tags):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=close, allow_tags_on_send=tags)
    d = recorded_reply(athena)
    html, row = page_and_row(athena, d)
    card = athena.dispatcher.describe(d)
    if not close and not tags:  # exactly as before issue 178: no ticket keys, no ticket form
        assert ticket_keys(card) == set() and ticket_keys(row) == set()
        assert "ticket_form" not in html and "fx-ticket-edit" not in html
        return
    for shown in (row, card):
        assert (shown["ticket_close_editable"], shown["ticket_tags_editable"], shown["ticket_editable"]) == (close, tags, True)
    assert ('name="close_ticket"' in html) == close and ('name="tags_add"' in html) == tags


def test_a_stored_change_stays_editable_after_its_setting_is_turned_off(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True, allow_tags_on_send=True)
    d = recorded_reply(athena, close_ticket=True, tags_add=["flywp_waiting"])
    connector(athena).settings.update(allow_close_on_send=False, allow_tags_on_send=False)
    html, row = page_and_row(athena, d)
    for shown in (row, athena.dispatcher.describe(d)):
        assert (shown["ticket_close_editable"], shown["ticket_tags_editable"]) == (True, True)
        assert shown["ticket"] == {"close": True, "tags_add": ["flywp_waiting"]}
    assert 'name="close_ticket"' in html and 'name="tags_add"' in html
    # Taking both off the draft works with the settings off: nothing new is asked of the helpdesk
    new = asyncio.run(ticket_changes.revise(connector(athena), d.kind, d.meta, {"close_ticket": False, "tags_add": []}))
    assert new == ({}, [])


# ----- errors are redacted before they are cut (6b 2) -----------------------------------------------------------------


def straddling() -> str:
    """An error text with a known secret across the 300-character cut."""
    return "x" * 290 + SECRET + " and more"


def leaks(text: str) -> bool:
    return any(SECRET[:n] in text for n in range(8, len(SECRET) + 1))


@pytest.fixture
def known_secret(monkeypatch):
    monkeypatch.setattr(redact, "_KNOWN", set(redact._KNOWN))
    redact.remember(SECRET)


def tag_delivery() -> Delivery:
    return Delivery(draft_id="drf_x", kind="reply", body="x", idempotency_key="k", thread_ref="11",
                    meta={"ticket": {"tags_add": ["flywp_waiting"]}})


def test_a_tag_error_before_the_write_is_redacted_before_it_is_cut(tmp_path, monkeypatch, fake, known_secret):
    athena = world(tmp_path, monkeypatch, fake, allow_tags_on_send=True)
    conn = connector(athena)

    async def fails() -> list[str]:
        raise RuntimeError(straddling())

    monkeypatch.setattr(conn, "helpdesk_tags", fails)
    d = tag_delivery()
    asyncio.run(conn.apply_tags(d))
    assert d.meta["ticket_tags_error"].startswith("RuntimeError") and not leaks(d.meta["ticket_tags_error"])


def test_a_tag_write_error_is_redacted_before_it_is_cut(tmp_path, monkeypatch, fake, known_secret):
    athena = world(tmp_path, monkeypatch, fake, allow_tags_on_send=True)
    conn = connector(athena)

    async def fails(ref: str, names: list[str]) -> None:
        raise RuntimeError(straddling())

    monkeypatch.setattr(conn, "put_tags", fails)
    d = tag_delivery()
    asyncio.run(conn.apply_tags(d))
    assert "FreeScout shows the tags as they were" in d.meta["ticket_tags_error"] and not leaks(d.meta["ticket_tags_error"])


def test_a_tag_step_error_the_connector_didnt_expect_is_redacted_before_it_is_cut(tmp_path, monkeypatch, fake, known_secret):
    athena = world(tmp_path, monkeypatch, fake, allow_tags_on_send=True)
    conn = connector(athena)

    async def fails(d: Delivery) -> None:
        raise RuntimeError(straddling())

    monkeypatch.setattr(conn, "apply_tags", fails)
    d = tag_delivery()
    asyncio.run(athena.dispatcher._after_tags(conn.name, d, None, "lou"))
    assert d.meta["ticket_tags_error"].startswith("RuntimeError") and not leaks(d.meta["ticket_tags_error"])


# ----- the edit's scope check comes before its status check (6b 4) ---------------------------------------------------


def test_a_reviewer_outside_a_sent_drafts_product_is_told_only_that_it_isnt_found(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake)
    assert not reply(athena).is_error
    d = last_draft(athena)
    approve(athena, d)
    with pytest.raises(DispatchError) as inside:
        athena.dispatcher.edit(d.id, body="x", editor="lou")
    assert str(inside.value) == "only pending drafts can be edited"
    with pytest.raises(DispatchError) as outside:  # kim works on Dokan only
        athena.dispatcher.edit(d.id, body="x", editor="kim")
    assert str(outside.value) == "draft not found"
    c = as_reviewer(athena, "kim@example.com")
    try:
        r = c.post(f"/api/drafts/{d.id}/edit", json={"body": "x"})
    finally:
        c.__exit__(None, None, None)
    assert (r.status_code, r.json()["detail"]) == (409, "draft not found")


# ----- ticking only the close keeps old tags only while tags are allowed (6b 5) ---------------------------------------


@pytest.mark.parametrize("tags_on", [True, False])
def test_ticking_only_the_close_keeps_the_old_tags_only_while_tags_are_allowed(tmp_path, monkeypatch, fake, tags_on):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True, allow_tags_on_send=True)
    d = recorded_reply(athena, tags_add=["flywp_waiting"])
    connector(athena).settings["allow_tags_on_send"] = tags_on
    ticket, notes = asyncio.run(ticket_changes.revise(connector(athena), d.kind, d.meta, {"close_ticket": True}))
    if tags_on:
        assert (ticket, notes) == ({"close": True, "tags_add": ["flywp_waiting"]}, [])
    else:
        assert ticket == {"close": True} and any("allow_tags_on_send" in n for n in notes)


# ----- the close reads the ticket strictly (6c 1) ---------------------------------------------------------------------


@pytest.mark.parametrize("answer", ["empty", "wrong id", "no threads", "threads not a list", "redirect", "timeout"])
def test_a_close_read_that_isnt_the_conversation_sends_the_reply_and_leaves_the_ticket_open(tmp_path, monkeypatch, fake, answer):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    d = recorded_reply(athena, close_ticket=True)
    conn = connector(athena)

    async def nobody(*_: Any, **__: Any) -> None:  # the send's own "already answered?" read is another test's business
        return None

    monkeypatch.setattr(conn, "answered_since", nobody)
    reads: list[httpx.Request] = []
    real = TaggingFreeScout.__call__

    def served(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/api/conversations/11" and request.url.params.get("embed") == "threads":
            reads.append(request)
            whole = real(self, request).json()
            if answer == "empty":
                return httpx.Response(200, json={})
            if answer == "wrong id":
                return httpx.Response(200, json={**whole, "id": 12})
            if answer == "no threads":
                return httpx.Response(200, json={**whole, "_embedded": {}})
            if answer == "threads not a list":
                return httpx.Response(200, json={**whole, "_embedded": {"threads": {"1": "x"}}})
            if answer == "redirect":
                return httpx.Response(302, headers={"Location": "https://elsewhere.example.com/api/conversations/11"})
            raise httpx.ReadTimeout("timed out", request=request)
        return real(self, request)

    monkeypatch.setattr(TaggingFreeScout, "__call__", served)
    approve(athena, d)
    assert posts(fake)[-1]["status"] == "active" and fake.convs[11]["status"] != "closed"
    [skipped] = audits(athena, "dispatch.close_skipped")
    assert skipped.detail["reason"].startswith("Athena couldn't read the ticket in FreeScout before closing it")
    assert any("the ticket was left open: Athena couldn't read the ticket" in n for n in timeline(athena, d.case_id))
    assert reads and reads[-1].extensions["timeout"]["read"] == 10


def test_the_close_read_quotes_the_conversation_id(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    seen: list[httpx.Request] = []
    real = TaggingFreeScout.__call__

    def served(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/api/conversations/11"):
            seen.append(request)
            return httpx.Response(404, json={"message": "not found"})
        return real(self, request)

    monkeypatch.setattr(TaggingFreeScout, "__call__", served)
    said = asyncio.run(connector(athena).unread_before_close("11/../12", set()))
    assert said == "the conversation is gone from FreeScout"
    assert seen and b"11%2F..%2F12" in seen[-1].url.raw_path


# ----- Hello Athena: no Approve on a quest whose draft changes the ticket (6c 2) ---------------------------------------


async def test_a_quest_whose_draft_changes_the_ticket_has_no_approve_button(tmp_path):
    from test_freescout_status_tags import CLOSES
    from test_team import dhaka, last_text, opt_in, press, team

    from conftest import message_event

    athena, bot, slack = team(tmp_path)
    await opt_in(athena, bot)
    case_id = (await athena.ingest(message_event())).case_id
    d = await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="reply", body=BODY, case_id=case_id, meta=dict(CLOSES)))
    plain = await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="reply", body="Another answer.", case_id=case_id,
                                                                          thread_key="other"))
    who = athena.identity.get("lead")
    quests = {q.ref: q for q in athena.team.quests(who, dhaka(9, 30), athena.team.member("slack", "ULEAD"))}
    assert not quests[d.id].draft_value and quests[plain.id].draft_value
    await athena.team.tick(at=dhaka(9, 30))
    with athena.db.session() as s:
        rows = {q.quest_key: q for q in s.scalars(select(QuestLog).where(QuestLog.principal_id == "lead"))}
    closing, other = rows[f"approval:{d.id}"], rows[f"approval:{plain.id}"]
    blocks = [p.get("blocks") or [] for p in slack.of("chat.postMessage") if p["channel"] == "DULEAD"]
    brief = json.dumps(blocks)
    approves = [e.get("value", "") for post in blocks for b in post for e in b.get("elements") or []
                if e.get("action_id") == "athena_quest_approve"]
    assert d.id in brief and plain.id in brief
    assert not any(v.split(":")[0] == closing.id for v in approves) and any(v.split(":")[0] == other.id for v in approves)
    # An Approve from an older briefing is refused the same way: the quest names the draft, not its ticket line in full
    await press(bot, "athena_quest_approve", f"{closing.id}:{d.revision}:{d.content_hash[:16]}")
    assert athena.dispatcher.get(d.id).status == "pending"
    assert "changes the ticket" in last_text(slack) and f"/drafts/{d.id}" in last_text(slack)


# ----- a stored change Athena can't read is no change (6c 4) ----------------------------------------------------------


@pytest.mark.parametrize("stored", ["garbage", ["close"], {"close": "yes please", "tags_add": "flywp_waiting"}])
def test_a_stored_ticket_change_athena_cant_read_never_fails_a_send(tmp_path, monkeypatch, fake, stored):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True, allow_tags_on_send=True)
    d = athena.dispatcher.create_draft(kind="reply", body=BODY, case_id=case_for(athena, "11").id, meta={"ticket": stored})
    for read in (ticket_changes.change_line, ticket_changes.asks_tags, ticket_changes.line, ticket_changes.shown):
        read(d.meta)  # never raises
    assert ticket_changes.pending("reply", d.meta) == {}
    athena.dispatcher.describe(d)
    approve(athena, d)
    assert athena.dispatcher.get(d.id).status == "sent" and len(posts(fake)) == 1
    assert posts(fake)[-1]["status"] == "active" and fake.puts() == []
    [noted] = audits(athena, "dispatch.ticket_unreadable")
    assert noted.detail["draft_id"] == d.id
    assert audits(athena, "dispatch.tags_failed") == [] and audits(athena, "dispatch.tags_set") == []


# ----- read markers: only where a close can use them, and few of them (6c 5) ------------------------------------------


def markers(athena) -> list[KV]:
    with athena.db.session() as s:
        return list(s.scalars(select(KV).where(KV.namespace == ticket_changes.MARKERS)))


def kv_rows(athena) -> int:
    with athena.db.session() as s:
        return s.scalar(select(func.count()).select_from(KV))


@pytest.mark.parametrize("settings", [{}, {"allow_tags_on_send": True}])
def test_get_case_writes_nothing_and_answers_as_before_when_closing_is_off(tmp_path, monkeypatch, fake, settings):
    from athena import product_voice
    from athena.tools import case_snapshot

    athena = world(tmp_path, monkeypatch, fake, **settings)
    case_id = case_for(athena, "11").id
    before = kv_rows(athena)
    got = json.loads(asyncio.run(athena.toolbox.call("get_case", {"case_id": case_id}, fresh())).content)
    assert kv_rows(athena) == before and markers(athena) == []
    record = case_snapshot(athena, case_id)
    voice = product_voice.for_case(athena, record["case"])
    assert got == json.loads(json.dumps({**record, "product_voice": voice} if voice else record, default=str))


async def test_get_case_on_a_connection_that_cant_close_writes_no_marker(athena):
    from conftest import message_event

    case_id = (await athena.ingest(message_event())).case_id
    got = json.loads((await athena.toolbox.call("get_case", {"case_id": case_id}, fresh())).content)
    assert "read_marker" not in got and markers(athena) == []


def test_get_case_gives_a_marker_when_closing_is_on(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    marker = read_marker(athena, case_for(athena, "11").id, fresh())
    assert marker and [m.key for m in markers(athena)] == [marker]


def test_markers_are_capped_per_case_and_per_person_dropping_the_oldest(tmp_path, monkeypatch, fake):
    from athena.db import Case

    monkeypatch.setattr(ticket_changes, "MARKERS_PER_CASE", 3)
    monkeypatch.setattr(ticket_changes, "MARKERS_PER_PERSON", 5)
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    case_id = case_for(athena, "11").id
    given = [read_marker(athena, case_id, fresh()) for _ in range(5)]
    kept = {m.key for m in markers(athena)}
    assert kept == set(given[-3:])  # the two oldest went
    with athena.db.session() as s:  # a second FreeScout case on the same connection
        first = s.get(Case, case_id)
        s.add(Case(id="case_second", org_id=first.org_id, title="Second", kind="customer", status="new", connector=first.connector,
                   thread_ref="12", product=first.product, product_id=first.product_id))
        s.commit()
    more = [read_marker(athena, "case_second", fresh()) for _ in range(3)]
    kept = {m.key for m in markers(athena)}
    assert len(kept) == 5 and set(more) <= kept and given[-3] not in kept  # one person's markers across cases
    other = ToolContext(origin="cli", actor="athena (cli)", operator="lou")
    assert read_marker(athena, "case_second", other) and len(markers(athena)) == 5 and more[0] not in {m.key for m in markers(athena)}


def test_expired_markers_are_cleared_by_the_supervisor_tick_not_by_get_case(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    case_id = case_for(athena, "11").id
    old = read_marker(athena, case_id, fresh())
    with athena.db.session() as s:
        s.execute(update(KV).where(KV.namespace == ticket_changes.MARKERS, KV.key == old)
                  .values(updated_at=now() - timedelta(days=ticket_changes.MARKER_DAYS + 1)))
        s.commit()
    new = read_marker(athena, case_id, fresh())
    assert {m.key for m in markers(athena)} == {old, new}  # get_case only writes its own
    asyncio.run(athena.supervisor.tick())
    assert {m.key for m in markers(athena)} == {new}
