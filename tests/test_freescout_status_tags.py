"""Issue 178: what a FreeScout reply does to its ticket (connectors/freescout.py, ticket_changes.py, dispatch.py).

`status_after_reply` sets the status a reply leaves the ticket in; `close_ticket` closes it on send where the connection
allows it; `tags_add` and `tags_remove` change its tags, only with tags FreeScout already has. The reviewer sees all of it
and approves it with the words. FreeScout is faked at the HTTP level, with its tag API as api-docs.freescout.net has it.
"""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from athena import redact, ticket_changes
from athena.connector_forms import parse
from athena.connectors import freescout as fs_mod
from athena.connectors.base import Delivery
from athena.db import Message, now
from athena.dispatch import DispatchError, content_hash
from athena.policy import Level
from athena.tooling import ToolContext
from test_approvals_e2e_r9 import signed_in
from test_connections import build as build_store
from test_connections import csrf, freescout_api, remote  # noqa: F401  (remote is a fixture)
from test_connections import signed_in as signed_in_admin
from test_freescout_scope_r6 import poll
from test_freescout_send_guard import SendingFreeScout, approve, audits, connector, outbound, posts, world
from test_helpdesk_truth_r10 import case_for
from test_telegram import bot_for

TAGS = ["flywp_client_issue", "flywp_ready_to_close", "flywp_waiting", "billing"]
ASK = ToolContext(origin="cli", actor="athena (cli)")


class TaggingFreeScout(SendingFreeScout):
    """SendingFreeScout with FreeScout's tags: GET /api/tags (paged), GET /api/conversations/{id}?embed=tags, and
    PUT /api/conversations/{id}/tags, which replaces the list and, like FreeScout, creates any name it doesn't know.
    A posted reply sets the conversation's status, as FreeScout does."""

    def __init__(self) -> None:
        super().__init__()
        self.tags = list(TAGS)
        self.on: dict[int, list[str]] = {}
        self.list_fails = False
        self.put_fails = False
        self.page_cap: int | None = None  # a server that pages smaller than asked
        self.conv_tags: str | None = None  # "error": the conversation read fails; "missing": no _embedded.tags in it

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, q = request.url.path, request.url.params
        if path == "/api/tags" and request.method == "GET":
            self.calls.append(request)
            if self.list_fails:
                return httpx.Response(404, json={"message": "the Tags module is off"})
            size, page = int(q.get("pageSize") or 50), int(q.get("page") or 1)
            size = min(size, self.page_cap or size)
            rows = [{"id": n + 1, "name": t, "counter": 1, "color": 0} for n, t in enumerate(self.tags)]
            return httpx.Response(200, json={"_embedded": {"tags": rows[(page - 1) * size: page * size]},
                                             "page": {"size": size, "totalElements": len(rows),
                                                      "totalPages": max(1, -(-len(rows) // size)), "number": page}})
        if path.endswith("/tags") and request.method == "PUT":
            self.calls.append(request)
            if self.put_fails:
                return httpx.Response(500, json={"message": "server error"})
            names = json.loads(request.content)["tags"]
            self.tags += [n for n in names if n not in self.tags]
            self.on[int(path.split("/")[3])] = names
            return httpx.Response(204)
        if request.method == "GET" and path.startswith("/api/conversations/") and path.count("/") == 3 and q.get("embed") == "tags":
            self.calls.append(request)
            cid = int(path.split("/")[3])
            if self.conv_tags == "error":
                return httpx.Response(500, json={"message": "server error"})
            if self.conv_tags == "missing":
                return httpx.Response(200, json=self.head(self.convs[cid]))
            return httpx.Response(200, json={**self.head(self.convs[cid]),
                                             "_embedded": {"tags": [{"id": n, "name": t} for n, t in enumerate(self.on.get(cid, []))]}})
        if request.method == "POST" and path.endswith("/threads") and self.mode is None:
            cid, status = int(path.split("/")[3]), json.loads(request.content).get("status")
            if status:
                self.convs[cid].update(status=status, updatedAt=self.stamp(),
                                       **({"closedAt": now().strftime("%Y-%m-%dT%H:%M:%SZ")} if status == "closed" else {}))
        return super().__call__(request)

    def puts(self) -> list[list[str]]:
        return [json.loads(r.content)["tags"] for r in self.calls if r.method == "PUT" and r.url.path.endswith("/tags")]


@pytest.fixture
def fake(monkeypatch) -> TaggingFreeScout:
    fake = TaggingFreeScout()
    real = httpx.AsyncClient

    class Mocked(real):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs.setdefault("transport", httpx.MockTransport(fake))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", Mocked)
    monkeypatch.setattr(fs_mod, "PACE", 0)
    return fake


def draft_reply(athena, **fields: Any):
    """draft_reply as the model calls it, on conversation 11's case."""
    return asyncio.run(athena.toolbox.call("draft_reply", {"case_id": case_for(athena, "11").id,
                                                           "body": "Fixed in 2.4.1, update and it works.", **fields}, ASK))


def last_draft(athena):
    return athena.dispatcher.pending()[-1]


def timeline(athena, case_id: str) -> list[str]:
    with athena.db.session() as s:
        return [m.body for m in s.scalars(select(Message).where(Message.case_id == case_id, Message.direction == "internal")
                                          .order_by(Message.created_at))]


# ----- defaults change nothing ----------------------------------------------------------------------------------------


def test_with_default_settings_the_payload_and_the_record_are_as_before(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake)
    out = draft_reply(athena)
    assert not out.is_error, out.content
    d = last_draft(athena)
    assert "ticket" not in d.meta and "needs_person" not in d.meta
    # The hash of a draft without a ticket change is the one every earlier draft had.
    assert d.content_hash == content_hash(body=d.body, subject=d.subject, connector=d.connector, destination=d.destination, action=d.action)
    approve(athena, d)
    assert posts(fake) == [{"type": "message", "text": "Fixed in 2.4.1, update and it works.", "user": 4, "status": "active"}]
    assert fake.puts() == [] and not [r for r in fake.calls if "tags" in str(r.url)]  # no tag call at all
    [sent] = audits(athena, "dispatch.sent")
    assert sent.detail["ticket_status"] == "active" and not {"tags_added", "tags_error", "ticket_note"} & set(sent.detail)
    assert not any(n.startswith("Sent;") for n in timeline(athena, d.case_id))
    q = athena.dispatcher.create_draft(kind="info_request", body="Which version are you on?", case_id=d.case_id)
    approve(athena, q)
    assert posts(fake)[-1]["status"] == "pending"  # a question waits for the customer, as before
    assert not any(n.startswith("Sent;") for n in timeline(athena, d.case_id))


@pytest.mark.parametrize(("kind", "setting", "ticket", "allowed", "expected"), [
    ("reply", None, {}, False, "active"),
    ("reply", "pending", {}, False, "pending"),
    ("followup", "pending", {}, False, "pending"),
    ("resolution", "pending", {}, False, "pending"),
    ("info_request", None, {}, False, "pending"),
    ("info_request", "active", {}, False, "pending"),
    ("ack", "pending", {}, False, "active"),
    ("holding", "pending", {}, False, "active"),
    ("reply", "pending", {"close": True}, True, "closed"),
    ("reply", None, {"close": True}, False, "active"),
    ("info_request", None, {"close": True}, True, "pending"),
    ("ack", None, {"close": True}, True, "active"),
])
def test_the_status_a_send_leaves_the_ticket_in(tmp_path, monkeypatch, fake, kind, setting, ticket, allowed, expected):
    athena = world(tmp_path, monkeypatch, fake, **({"status_after_reply": setting} if setting else {}),
                   **({"allow_close_on_send": True} if allowed else {}))
    d = Delivery(draft_id="drf_x", kind=kind, body="x", idempotency_key="k", thread_ref="11", meta={"ticket": ticket})
    assert connector(athena).status_after(d) == expected


# ----- status_after_reply ---------------------------------------------------------------------------------------------


def test_with_status_after_reply_pending_a_reply_leaves_the_ticket_pending_and_an_ack_active(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, status_after_reply="pending")
    case_id = case_for(athena, "11").id
    ack = athena.dispatcher.create_draft(kind="ack", body="Thanks, we're looking into it.", case_id=case_id)
    approve(athena, ack)
    assert posts(fake)[-1]["status"] == "active" and fake.convs[11]["status"] == "active"
    assert not any(n.startswith("Sent;") for n in timeline(athena, case_id))  # as every acknowledgment did
    assert not draft_reply(athena).is_error
    approve(athena, last_draft(athena))
    assert posts(fake)[-1]["status"] == "pending" and fake.convs[11]["status"] == "pending"
    assert audits(athena, "dispatch.sent")[-1].detail["ticket_status"] == "pending"
    assert "Sent; ticket status set to pending." in timeline(athena, case_id)


# ----- closing the ticket on send ------------------------------------------------------------------------------------


def test_a_close_ticket_draft_closes_the_ticket_where_the_connection_allows_it_and_the_case_closes(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    out = draft_reply(athena, close_ticket=True)
    assert not out.is_error and "NOT been sent" in out.content
    d = last_draft(athena)
    assert d.meta["ticket"] == {"close": True} and d.meta["needs_person"] is True and d.required_level >= Level.CUSTOMER
    card = athena.dispatcher.describe(d)
    assert card["ticket_line"] == "Closes the ticket after sending" and card["ticket_editable"] is True
    approve(athena, d)
    assert posts(fake)[-1]["status"] == "closed" and fake.convs[11]["status"] == "closed"
    assert audits(athena, "dispatch.sent")[-1].detail["ticket_status"] == "closed"
    assert "Sent; ticket status set to closed." in timeline(athena, d.case_id)
    poll(athena)  # the case closes the way it does when someone closes the ticket in FreeScout
    case = case_for(athena, "11")
    assert case.status == "closed" and case.closed_at is not None


def test_without_allow_close_on_send_the_draft_says_so_and_the_ticket_stays_open(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake)
    out = draft_reply(athena, close_ticket=True)
    assert not out.is_error and "closing on send is off for this connection" in out.content
    d = last_draft(athena)
    assert "ticket" not in d.meta and "needs_person" not in d.meta
    assert athena.dispatcher.describe(d)["ticket_line"].startswith("Closing on send is off for this connection")
    approve(athena, d)
    assert posts(fake)[-1]["status"] == "active" and fake.convs[11]["status"] == "active"


def test_closing_turned_off_after_approval_sends_the_reply_and_leaves_the_ticket_open(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    assert not draft_reply(athena, close_ticket=True).is_error
    d = last_draft(athena)
    connector(athena).settings["allow_close_on_send"] = False
    approve(athena, d)
    assert posts(fake)[-1]["status"] == "active"
    assert "closing on send was turned off" in audits(athena, "dispatch.sent")[-1].detail["ticket_note"]
    assert any("closing on send was turned off" in n for n in timeline(athena, d.case_id))


def test_an_information_request_that_closes_the_ticket_is_refused(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    out = draft_reply(athena, kind="info_request", close_ticket=True)
    assert out.is_error and "can't close the ticket" in out.content
    assert athena.dispatcher.pending() == []


async def test_a_close_ticket_draft_is_never_auto_sent(tmp_path, monkeypatch):
    from test_autosend import DELAY, build, new_case, reply, rows, sent_bodies, verdict

    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    athena = build(tmp_path, project="all", person="all")
    closing = await reply(athena, await new_case(athena), meta={"ticket": {"close": True}})
    v = verdict(athena, closing)
    assert v.plan is None and v.reason == "closes_ticket" and v.detail == "A reply that closes the ticket waits for a person."
    assert v.user_id == "agent" and v.mode != "off"  # held like the other per-draft holds, so it is audited as one
    held = [a for a in audits(athena, "autosend.held") if a.detail.get("draft_id") == closing.id]
    assert [a.detail["reason"] for a in held] == ["closes_ticket"] and held[0].detail["user_id"] == "agent"
    plain = await reply(athena, await new_case(athena, n=2))  # the same reply without the close goes out on its own
    assert [r.draft_id for r in rows(athena)] == [plain.id]
    await athena.supervisor.tick(now() + DELAY + timedelta(seconds=1))
    assert athena.dispatcher.get(closing.id).status == "pending" and athena.dispatcher.get(plain.id).status == "sent"
    assert len(sent_bodies(athena)) == 1


# ----- tags -----------------------------------------------------------------------------------------------------------


def test_tags_add_keeps_the_tags_on_the_ticket_and_tags_remove_removes_only_the_named_one(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, tag_prefixes=["flywp_"])
    fake.on[11] = ["flywp_client_issue", "billing"]
    assert not draft_reply(athena, tags_add=["FLYWP_ready_to_close"]).is_error
    d = last_draft(athena)
    assert d.meta["ticket"] == {"tags_add": ["flywp_ready_to_close"]}  # stored in the helpdesk's own spelling
    assert athena.dispatcher.describe(d)["ticket_line"] == "Tags: + flywp_ready_to_close"
    approve(athena, d)
    assert fake.on[11] == ["flywp_client_issue", "billing", "flywp_ready_to_close"]
    assert not draft_reply(athena, tags_remove=["flywp_client_issue"]).is_error
    approve(athena, last_draft(athena))
    assert fake.on[11] == ["billing", "flywp_ready_to_close"]
    assert fake.tags == TAGS  # nothing was created
    assert len(posts(fake)) == 2 and len(fake.puts()) == 2


def test_an_unknown_tag_or_one_outside_tag_prefixes_is_refused_with_the_closest_names(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, tag_prefixes=["flywp_"])
    out = draft_reply(athena, tags_add=["flywp_ready_to_clos"])
    assert out.is_error and "'flywp_ready_to_clos' isn't a tag in the helpdesk (closest: flywp_ready_to_close" in out.content
    assert "never creates a tag" in out.content
    out = draft_reply(athena, tags_remove=["billing"])
    assert out.is_error and "'billing' is outside tag_prefixes (flywp_)" in out.content
    out = draft_reply(athena, tags_add=["flywp_waiting"], tags_remove=["flywp_waiting"])
    assert out.is_error and "both added and removed" in out.content
    assert athena.dispatcher.pending() == [] and fake.puts() == [] and fake.tags == TAGS


def test_when_the_helpdesk_tag_list_cant_be_read_the_draft_is_written_without_the_tag_change(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    fake.list_fails = True
    out = draft_reply(athena, close_ticket=True, tags_add=["flywp_waiting"])
    assert not out.is_error and "couldn't read the helpdesk's tag list" in out.content
    d = last_draft(athena)
    assert d.meta["ticket"] == {"close": True}  # the close stands; only the tags were left out
    assert "Athena couldn't read the helpdesk's tag list" in athena.dispatcher.describe(d)["ticket_line"]
    approve(athena, d)
    assert fake.puts() == []


def test_a_reviewers_tag_change_makes_a_new_revision_and_an_approval_of_the_older_one_sends_nothing(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    assert not draft_reply(athena, tags_add=["flywp_waiting"]).is_error
    old = last_draft(athena)
    c = signed_in(athena, "lou@example.com")
    try:
        r = c.post(f"/api/drafts/{old.id}/edit", json={"body": old.body, "tags_add": ["flywp_nope"]})
        assert r.status_code == 409 and "closest" in r.json()["detail"]
        r = c.post(f"/api/drafts/{old.id}/edit", json={"body": old.body, "tags_add": ["flywp_ready_to_close"], "close_ticket": True})
        assert r.status_code == 200, r.text
        new = r.json()
        assert new["revision"] == old.revision + 1 and new["body"] == old.body and new["content_hash"] != old.content_hash
        assert new["ticket"] == {"close": True, "tags_add": ["flywp_ready_to_close"]}
        assert new["ticket_line"] == "Closes the ticket after sending · Tags: + flywp_ready_to_close"
        page = c.get(f"/drafts/{new['id']}").text
        assert "Closes the ticket after sending" in page and 'name="tags_add" value="flywp_ready_to_close"' in page
        assert 'name="close_ticket" value="1" checked' in page
    finally:
        c.__exit__(None, None, None)
    with pytest.raises(DispatchError):
        approve(athena, old)  # the revision the reviewer replaced
    assert posts(fake) == [] and fake.puts() == []
    approve(athena, athena.dispatcher.get(new["id"]))
    assert posts(fake)[-1]["status"] == "closed" and fake.on[11] == ["flywp_ready_to_close"]


def test_the_console_form_changes_the_ticket_change_as_a_new_revision(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake)
    assert not draft_reply(athena, tags_add=["flywp_waiting"]).is_error
    old = last_draft(athena)
    c = signed_in(athena, "lou@example.com")
    try:
        token = csrf(c, f"/drafts/{old.id}")
        c.post(f"/ui/drafts/{old.id}/edit", data={"body": old.body, "token": token, "ticket_form": "1",
                                                  "tags_add": "", "tags_remove": "flywp_client_issue"})
    finally:
        c.__exit__(None, None, None)
    new = last_draft(athena)
    assert new.revision == old.revision + 1 and new.meta["ticket"] == {"tags_remove": ["flywp_client_issue"]}


def test_a_send_whose_tag_call_failed_is_recorded_as_sent_once_with_the_tag_failure_visible(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake)
    fake.on[11] = ["flywp_client_issue"]
    assert not draft_reply(athena, tags_add=["flywp_ready_to_close"]).is_error
    d = last_draft(athena)
    fake.put_fails = True
    approve(athena, d)
    assert athena.dispatcher.get(d.id).status == "sent" and outbound(athena, d.id).status == "sent"
    [sent] = audits(athena, "dispatch.sent")
    assert "HTTPStatusError" in sent.detail["tags_error"]
    assert any("sent, tags not applied" in n for n in timeline(athena, d.case_id))
    with pytest.raises(DispatchError, match="draft is sent"):
        approve(athena, d)  # approving again sends nothing more
    assert len(posts(fake)) == 1 and len(audits(athena, "dispatch.sent")) == 1 and fake.on[11] == ["flywp_client_issue"]


def test_the_audit_line_and_the_timeline_show_the_status_and_tags_that_were_set(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    fake.on[11] = ["flywp_client_issue", "billing"]
    assert not draft_reply(athena, close_ticket=True, tags_add=["flywp_ready_to_close"], tags_remove=["flywp_client_issue"]).is_error
    d = last_draft(athena)
    approve(athena, d)
    [sent] = audits(athena, "dispatch.sent")
    assert (sent.detail["ticket_status"], sent.detail["tags_added"], sent.detail["tags_removed"]) == (
        "closed", ["flywp_ready_to_close"], ["flywp_client_issue"])
    assert ("Sent; ticket status set to closed; tags + flywp_ready_to_close, − flywp_client_issue."
            in timeline(athena, d.case_id))
    assert fake.on[11] == ["billing", "flywp_ready_to_close"]


def test_a_tag_deleted_in_freescout_after_the_draft_is_not_created_by_the_send(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake)
    assert not draft_reply(athena, tags_add=["flywp_waiting"]).is_error
    fake.tags.remove("flywp_waiting")
    approve(athena, last_draft(athena))
    assert fake.puts() == [] and "flywp_waiting" not in fake.tags
    assert "isn't a tag in the helpdesk" in audits(athena, "dispatch.sent")[-1].detail["tags_error"]


# ----- the card line, and other connections -------------------------------------------------------------------------


def test_the_card_line_says_what_the_reply_does_to_the_ticket():
    assert ticket_changes.line({}) == ""
    assert ticket_changes.line({"ticket": {"close": True, "tags_add": ["a"], "tags_remove": ["b"]}}) == (
        "Closes the ticket after sending · Tags: + a, − b")
    assert ticket_changes.line({"ticket_notes": ["closing on send is off for this connection"]}) == (
        "Closing on send is off for this connection")


def test_a_connection_that_cant_change_the_ticket_writes_the_draft_without_the_change():
    ticket, notes = asyncio.run(ticket_changes.check(None, "reply", {"close": True, "tags_add": ["x"]}))
    assert ticket == {} and "can't change the ticket's status or tags" in notes[0]
    assert asyncio.run(ticket_changes.check(None, "reply", {})) == ({}, [])


# ----- settings -------------------------------------------------------------------------------------------------------


def test_the_freescout_page_saves_the_ticket_settings_and_refuses_unknown_values(tmp_path, monkeypatch, remote):  # noqa: F811
    freescout_api(remote)
    athena = build_store(tmp_path, monkeypatch)
    with signed_in_admin(athena) as c:
        token = csrf(c, "/settings/connections/freescout")
        base = {"token": token, "mode": "api", "url": "https://help.example.com", "api_key": "fs-key-123456"}
        c.post("/settings/connections/freescout", data=base)
        base["api_key"] = ""
        r = c.post("/settings/connections/freescout", data={**base, "user_id": "4", "status_after_reply": "closed"}, follow_redirects=False)
        assert "status_after_reply" in r.headers["location"]
        c.post("/settings/connections/freescout", data={**base, "user_id": "4", "status_after_reply": "pending",
                                                        "allow_close_on_send": "on", "tag_prefixes": "flywp_, klasio_"})
        settings = athena.connector_store.get("freescout").record.settings
        assert (settings["status_after_reply"], settings["allow_close_on_send"], settings["tag_prefixes"]) == (
            "pending", True, ["flywp_", "klasio_"])
        page = c.get("/settings/connections/freescout").text
        assert 'value="pending" selected' in page and 'value="flywp_, klasio_"' in page
        c.post("/settings/connections/freescout", data={**base, "user_id": "4", "allow_close_on_send": "off", "tag_prefixes": ""})
        settings = athena.connector_store.get("freescout").record.settings
        assert settings["allow_close_on_send"] is False and "tag_prefixes" not in settings


# ----- review fixes: who may ask, what is accepted, and the helpdesk's answers -----------------------------------------


def tag_reads(fake) -> list[httpx.Request]:
    return [r for r in fake.calls if r.url.path == "/api/tags" or r.url.params.get("embed") == "tags"]


def test_a_reviewer_outside_the_drafts_product_learns_nothing_from_a_ticket_edit(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, tag_prefixes=["flywp_"])
    assert not draft_reply(athena, tags_add=["flywp_waiting"]).is_error
    d = last_draft(athena)
    fake.calls.clear()
    with pytest.raises(DispatchError) as before:  # what an edit without a ticket change says to kim (Dokan only)
        athena.dispatcher.edit(d.id, body="x", editor="kim")
    c = signed_in(athena, "kim@example.com")
    try:
        for asked in ({"tags_add": ["flywp_redy"]}, {"tags_add": ["flywp_waiting"], "tags_remove": ["flywp_waiting"]},
                      {"close_ticket": True}):
            r = c.post(f"/api/drafts/{d.id}/edit", json={"body": "x", **asked})
            assert (r.status_code, r.json()["detail"]) == (409, str(before.value))
        r = c.post(f"/ui/drafts/{d.id}/edit", data={"body": "x", "token": csrf(c, "/account"), "ticket_form": "1",
                                                     "tags_add": "flywp_redy"}, follow_redirects=False)
        assert r.status_code == 303 and "flywp" not in r.headers["location"] and "closest" not in r.headers["location"]
    finally:
        c.__exit__(None, None, None)
    assert tag_reads(fake) == [] and len(athena.dispatcher.pending()) == 1


def test_a_ticket_edit_on_a_sent_draft_asks_the_helpdesk_nothing(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake)
    assert not draft_reply(athena).is_error
    d = last_draft(athena)
    approve(athena, d)
    fake.calls.clear()
    c = signed_in(athena, "lou@example.com")
    try:
        r = c.post(f"/api/drafts/{d.id}/edit", json={"body": "x", "tags_add": ["flywp_redy"]})
    finally:
        c.__exit__(None, None, None)
    assert (r.status_code, r.json()["detail"]) == (409, "only pending drafts can be edited")
    assert fake.calls == []


@pytest.mark.parametrize("bad", [123, [None], [{"k": "v"}], {"flywp_waiting": 1}, [f"t{n}" for n in range(51)], ["x" * 101]])
def test_tags_that_arent_a_list_of_names_are_refused_in_words(bad):
    with pytest.raises(ValueError, match="tag"):
        ticket_changes.clean(tags_add=bad)


def test_bad_tag_input_is_a_refusal_not_a_server_error(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake)
    out = draft_reply(athena, tags_add=[1, 2])
    assert out.is_error and "tags_add is a list of tag names" in out.content and athena.dispatcher.pending() == []
    assert not draft_reply(athena).is_error
    d = last_draft(athena)
    c = signed_in(athena, "lou@example.com")
    try:
        r = c.post(f"/api/drafts/{d.id}/edit", json={"body": "x", "tags_add": 123})
    finally:
        c.__exit__(None, None, None)
    assert (r.status_code, r.json()["detail"]) == (409, "tags_add is a list of tag names")
    assert ticket_changes.clean(tags_add=" a, A ,b,, ") == {"tags_add": ["a", "b"]}


def test_only_the_first_few_unknown_tags_get_closest_names():
    with pytest.raises(ValueError) as e:
        ticket_changes.known(["flywp_a1", "flywp_a2", "flywp_a3", "flywp_a4", "flywp_waiting"], ["flywp_a", "flywp_waiting"], [])
    said = str(e.value)
    assert said.count("closest:") == 3 and "'flywp_a4' isn't a tag in the helpdesk. Athena" in said and "flywp_waiting'" not in said


@pytest.mark.parametrize(("kind", "asked", "words"), [
    ("ack", {"close": True}, "only a reply, follow-up or resolution can close the ticket, not a draft of kind ack"),
    ("holding", {"close": True}, "not a draft of kind holding"),
    ("community_reply", {"close": True}, "not a draft of kind community_reply"),
    ("community_reply", {"tags_add": ["flywp_waiting"]}, "a draft of kind community_reply can't change the ticket's tags"),
    ("ack", {"tags_remove": ["flywp_waiting"]}, "a draft of kind ack can't change the ticket's tags"),
])
def test_a_ticket_change_the_send_wouldnt_make_is_refused(tmp_path, monkeypatch, fake, kind, asked, words):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    with pytest.raises(ValueError, match=words):
        asyncio.run(ticket_changes.check(connector(athena), kind, asked))
    assert tag_reads(fake) == []
    d = Delivery(draft_id="drf_x", kind=kind, body="x", idempotency_key="k", thread_ref="11", meta={"ticket": asked})
    assert connector(athena).status_after(d) == "active"  # and the send agrees: it wouldn't have closed it


def test_a_console_error_holding_an_ampersand_or_hash_arrives_whole(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake)
    assert not draft_reply(athena, tags_add=["flywp_waiting"]).is_error
    d = last_draft(athena)
    c = signed_in(athena, "lou@example.com")
    try:
        r = c.post(f"/ui/drafts/{d.id}/edit", data={"body": d.body, "token": csrf(c, f"/drafts/{d.id}"), "ticket_form": "1",
                                                     "tags_add": "a&b#c"}, follow_redirects=False)
    finally:
        c.__exit__(None, None, None)
    from urllib.parse import parse_qs, urlsplit

    error = parse_qs(urlsplit(r.headers["location"]).query)["error"][0]
    assert error.startswith("'a&b#c' isn't a tag in the helpdesk")


def test_saving_new_words_keeps_the_checked_tags_without_asking_the_helpdesk(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    assert not draft_reply(athena, tags_add=["flywp_waiting"], tags_remove=["billing"]).is_error
    d = last_draft(athena)
    fake.list_fails, fake.calls[:] = True, []
    c = signed_in(athena, "lou@example.com")
    try:  # both cards send the ticket fields back as they are with every save
        r = c.post(f"/api/drafts/{d.id}/edit", json={"body": "New words.", "close_ticket": False,
                                                     "tags_add": ["flywp_waiting"], "tags_remove": ["billing"]})
        assert r.status_code == 200, r.text
        assert r.json()["ticket"] == {"tags_add": ["flywp_waiting"], "tags_remove": ["billing"]}
        r = c.post(f"/api/drafts/{r.json()['id']}/edit", json={"body": "New words.", "close_ticket": True,
                                                               "tags_add": ["flywp_waiting"], "tags_remove": ["billing"]})
        assert r.status_code == 200, r.text  # only the close changed: the tags stand as checked
        assert r.json()["ticket"] == {"close": True, "tags_add": ["flywp_waiting"], "tags_remove": ["billing"]}
    finally:
        c.__exit__(None, None, None)
    assert tag_reads(fake) == []


def test_a_reviewers_new_tags_are_refused_when_the_tag_list_cant_be_read(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake)
    assert not draft_reply(athena, tags_add=["flywp_waiting"]).is_error
    d = last_draft(athena)
    fake.list_fails = True
    c = signed_in(athena, "lou@example.com")
    try:
        r = c.post(f"/api/drafts/{d.id}/edit", json={"body": d.body, "tags_add": ["flywp_ready_to_close"]})
    finally:
        c.__exit__(None, None, None)
    assert r.status_code == 409 and "couldn't read the helpdesk's tag list" in r.json()["detail"]
    assert [x.id for x in athena.dispatcher.pending()] == [d.id]  # no new revision, the old change stands


def test_the_tag_list_is_read_to_its_last_page_even_when_freescout_pages_smaller(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake)
    fake.tags = [f"flywp_t{n}" for n in range(25)]
    fake.page_cap = 20
    assert asyncio.run(connector(athena).helpdesk_tags()) == fake.tags
    assert [r.url.params["page"] for r in tag_reads(fake)] == ["1", "2"]
    assert not draft_reply(athena, tags_add=["flywp_t24"]).is_error and last_draft(athena).meta["ticket"] == {"tags_add": ["flywp_t24"]}


def test_a_tag_list_longer_than_athena_reads_is_never_taken_as_whole(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake)
    fake.tags = [f"flywp_t{n}" for n in range(fs_mod.TAG_PAGES + 1)]
    fake.page_cap = 1
    with pytest.raises(ValueError, match="more than 40 pages"):
        asyncio.run(connector(athena).helpdesk_tags())
    out = draft_reply(athena, tags_add=["flywp_t0"])
    assert not out.is_error and "couldn't read the helpdesk's tag list (ValueError)" in out.content
    assert "ticket" not in last_draft(athena).meta


def test_a_tag_list_that_stops_at_the_page_freescout_says_is_last(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake)
    fake.tags = [f"flywp_t{n}" for n in range(50)]  # exactly one full page and totalPages 1: no second read
    assert len(asyncio.run(connector(athena).helpdesk_tags())) == 50 and len(tag_reads(fake)) == 1


def test_the_quick_add_form_checks_the_ticket_settings():
    base = {"url": "https://help.example.com", "api_key": "fs-key-123456", "user_id": "4"}
    got = parse("freescout", {**base, "status_after_reply": "Pending", "allow_close_on_send": "On", "tag_prefixes": "flywp_, 2024_"})
    assert (got["status_after_reply"], got["allow_close_on_send"], got["tag_prefixes"]) == ("pending", True, ["flywp_", "2024_"])
    assert parse("freescout", {**base, "allow_close_on_send": "off"})["allow_close_on_send"] is False
    assert "allow_close_on_send" not in parse("freescout", base)  # an unticked box sends nothing: off, the default
    with pytest.raises(ValueError, match="active or pending"):
        parse("freescout", {**base, "status_after_reply": "closed"})
    with pytest.raises(ValueError, match="on or off"):
        parse("freescout", {**base, "allow_close_on_send": "maybe"})


def test_a_stored_ticket_change_athena_cant_read_never_fails_a_sent_reply(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake)
    d = Delivery(draft_id="drf_x", kind="reply", body="x", idempotency_key="k", thread_ref="11", meta={"ticket": "garbage"})
    asyncio.run(connector(athena).apply_tags(d))  # no raise
    assert d.meta["ticket_tags_error"].startswith("AttributeError")


def test_a_tag_error_is_stored_without_a_known_secret(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake)
    redact.remember("sk-very-secret-token-0042")
    conn = connector(athena)

    async def fails(ref: str, names: list[str]) -> None:
        raise RuntimeError("FreeScout said: bad key sk-very-secret-token-0042")

    monkeypatch.setattr(conn, "put_tags", fails)
    d = Delivery(draft_id="drf_x", kind="reply", body="x", idempotency_key="k", thread_ref="11",
                 meta={"ticket": {"tags_add": ["flywp_waiting"]}})
    asyncio.run(conn.apply_tags(d))
    assert "sk-very-secret" not in d.meta["ticket_tags_error"] and "[REDACTED SECRET]" in d.meta["ticket_tags_error"]


def test_the_draft_created_audit_says_who_asked_for_the_ticket_change(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    assert not draft_reply(athena, close_ticket=True, tags_add=["flywp_waiting"]).is_error
    made = audits(athena, "draft.created")[-1]
    assert made.actor == "athena (cli)" and made.detail["ticket"] == {"close": True, "tags_add": ["flywp_waiting"]}
    assert not draft_reply(athena).is_error
    assert "ticket" not in audits(athena, "draft.created")[-1].detail


# ----- the send's tag call, case by case -----------------------------------------------------------------------------


def test_a_reply_found_after_a_lost_answer_still_gets_its_tags(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, guard=True)
    fake.on[11] = ["billing"]
    assert not draft_reply(athena, tags_add=["flywp_waiting"]).is_error
    d = last_draft(athena)
    fake.mode = "late"  # the reply lands but FreeScout's answer is lost; Athena finds it in the conversation
    approve(athena, d)
    assert athena.dispatcher.get(d.id).status == "sent" and len(posts(fake)) == 1
    assert fake.on[11] == ["billing", "flywp_waiting"]
    assert audits(athena, "dispatch.sent")[-1].detail["tags_added"] == ["flywp_waiting"]


@pytest.mark.parametrize("mode", ["error", "missing"])
def test_when_the_conversations_tags_cant_be_read_nothing_is_written_over_them(tmp_path, monkeypatch, fake, mode):
    athena = world(tmp_path, monkeypatch, fake)
    fake.on[11] = ["billing", "flywp_client_issue"]
    assert not draft_reply(athena, tags_add=["flywp_waiting"]).is_error
    d = last_draft(athena)
    fake.conv_tags = mode
    approve(athena, d)
    assert fake.puts() == [] and fake.on[11] == ["billing", "flywp_client_issue"]
    assert athena.dispatcher.get(d.id).status == "sent" and audits(athena, "dispatch.sent")[-1].detail["tags_error"]


def test_tags_already_as_asked_make_no_tag_call(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake)
    fake.on[11] = ["flywp_waiting"]
    assert not draft_reply(athena, tags_add=["flywp_waiting"], tags_remove=["billing"]).is_error
    d = last_draft(athena)
    approve(athena, d)
    assert fake.puts() == [] and fake.on[11] == ["flywp_waiting"]
    sent = audits(athena, "dispatch.sent")[-1].detail
    assert (sent["tags_added"], sent["tags_removed"]) == ([], [])
    assert "Sent; tags already as asked." in timeline(athena, d.case_id)


@pytest.mark.parametrize("asked", [{"tags_add": ["flywp_ready_to_close"]}, {"tags_remove": ["flywp_client_issue"]}])
def test_tag_prefixes_tightened_after_the_draft_stop_the_tag_change_at_send(tmp_path, monkeypatch, fake, asked):
    athena = world(tmp_path, monkeypatch, fake, tag_prefixes=["flywp_"])
    fake.on[11] = ["flywp_client_issue"]
    assert not draft_reply(athena, **asked).is_error
    d = last_draft(athena)
    connector(athena).settings["tag_prefixes"] = ["billing"]
    approve(athena, d)
    assert fake.puts() == [] and fake.on[11] == ["flywp_client_issue"]
    assert "outside tag_prefixes" in audits(athena, "dispatch.sent")[-1].detail["tags_error"]


# ----- every card shows it, and other connections --------------------------------------------------------------------


async def test_the_slack_telegram_and_approvals_cards_show_the_ticket_change(tmp_path, monkeypatch, fake):
    from athena.connectors.slack import Slack

    athena = await asyncio.to_thread(world, tmp_path, monkeypatch, fake, allow_close_on_send=True)
    out = await athena.toolbox.call("draft_reply", {"case_id": case_for(athena, "11").id, "body": "Fixed.", "close_ticket": True,
                                                    "tags_add": ["flywp_waiting"]}, ASK)
    assert not out.is_error
    card = athena.dispatcher.describe(last_draft(athena))
    said = "Closes the ticket after sending · Tags: + flywp_waiting"
    slack = Slack("slack", {"bot_token": "xoxb-test", "signing_secret": "s" * 32, "channel": "#support"}, athena.ctx)
    assert f"Ticket: {said}" in slack.card_text(card)[0]
    bot, calls = bot_for(athena, [-100])
    await bot.notify("Approval needed", draft=card)
    assert f"Ticket: {said}" in calls[0]["text"]
    c = signed_in(athena, "lou@example.com")
    try:
        [row] = [x for x in c.get("/api/approvals").json()["drafts"] if x["id"] == card["id"]]
    finally:
        c.__exit__(None, None, None)
    assert (row["ticket_line"], row["ticket_editable"], row["ticket"]) == (said, True, {"close": True, "tags_add": ["flywp_waiting"]})


async def test_a_connection_that_cant_set_the_ticket_sends_the_reply_without_the_change(athena, channel):
    from conftest import message_event

    case_id = (await athena.ingest(message_event())).case_id
    out = await athena.toolbox.call("draft_reply", {"case_id": case_id, "body": "Fixed in 2.4.1.", "close_ticket": True,
                                                    "tags_add": ["flywp_waiting"]}, ASK)
    assert not out.is_error and "this connection can't change the ticket's status or tags" in out.content
    d = athena.dispatcher.pending()[-1]
    assert "ticket" not in d.meta and "needs_person" not in d.meta and athena.dispatcher.describe(d)["ticket_editable"] is False
    await athena.dispatcher.approve(d.id, "lead", revision=d.revision, content_hash=d.content_hash)
    [sent] = [x for x in channel.sent if x.draft_id == d.id]
    assert sent.body == "Fixed in 2.4.1." and "ticket" not in sent.meta
