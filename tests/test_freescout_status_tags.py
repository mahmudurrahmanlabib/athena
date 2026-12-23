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
from athena.connectors.chat_bot import TICKET_TOO_LONG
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
        self.put_times_out = False  # the PUT lands in FreeScout but its answer never comes back
        self.put_lands_then: Any = None  # the PUT lands, then this: an HTTP status answered, or an httpx error class raised
        self.conv_list: str | None = None  # GET /api/tags?conversationId=: "error" fails, "no_total" leaves out totalElements,
        # "contradicts" says totalElements 0 next to the tags it lists
        self.conv_tags_raw: Any = None  # set: the conversation's _embedded.tags exactly as this, whatever is on it

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, q = request.url.path, request.url.params
        if path == "/api/tags" and request.method == "GET":
            self.calls.append(request)
            if q.get("conversationId"):  # the tags on one conversation
                if self.conv_list == "error":
                    return httpx.Response(500, json={"message": "server error"})
                on = [{"id": n + 1, "name": t} for n, t in enumerate(self.on.get(int(q["conversationId"]), []))]
                total = {} if self.conv_list == "no_total" else {"totalElements": 0 if self.conv_list == "contradicts" else len(on)}
                page = {"size": 50, "totalPages": 1, "number": 1, **total}
                return httpx.Response(200, json={"_embedded": {"tags": on}, "page": page})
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
            if self.put_times_out:
                raise httpx.ReadTimeout("timed out", request=request)
            if isinstance(self.put_lands_then, int):
                return httpx.Response(self.put_lands_then, json={"message": "bad gateway"})
            if self.put_lands_then is not None:
                raise self.put_lands_then("the connection dropped", request=request)
            return httpx.Response(204)
        if request.method == "GET" and path.startswith("/api/conversations/") and path.count("/") == 3 and q.get("embed") == "tags":
            self.calls.append(request)
            cid = int(path.split("/")[3])
            if self.conv_tags == "error":
                return httpx.Response(500, json={"message": "server error"})
            if self.conv_tags == "missing":
                return httpx.Response(200, json=self.head(self.convs[cid]))
            if self.conv_tags_raw is not None:
                return httpx.Response(200, json={**self.head(self.convs[cid]), "_embedded": {"tags": self.conv_tags_raw}})
            return httpx.Response(200, json={**self.head(self.convs[cid]),
                                             "_embedded": {"tags": [{"id": n, "name": t} for n, t in enumerate(self.on.get(cid, []))]}})
        if request.method == "POST" and path.endswith("/threads") and self.mode in (None, "no_id"):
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


def another_connection_may(monkeypatch, *, close: bool = False, tags: bool = False) -> None:
    """As if another connection allowed closing or tags on send: the tools then offer those fields to every case."""
    from athena import tools

    monkeypatch.setattr(tools, "ticket_reach", lambda athena: (close, tags))


def read_marker(athena, case_id: str, ctx: ToolContext = ASK) -> str | None:
    """get_case as the model calls it: the read marker its answer carries, if any."""
    out = asyncio.run(athena.toolbox.call("get_case", {"case_id": case_id}, ctx))
    assert not out.is_error, out.content
    return json.loads(out.content).get("read_marker")


def draft_reply(athena, **fields: Any):
    """draft_reply as the model calls it, on conversation 11's case, written from a get_case it just made."""
    case_id = case_for(athena, "11").id
    if "read_marker" not in fields:
        fields["read_marker"] = read_marker(athena, case_id)
    if fields["read_marker"] is None:  # no marker where nothing may close: the tool has no such field then
        del fields["read_marker"]
    return asyncio.run(athena.toolbox.call("draft_reply", {"case_id": case_id,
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
    another_connection_may(monkeypatch, close=True)  # else the tool has no close_ticket at all (review 8, M4)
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
    assert v.plan is None and v.reason == "changes_ticket"
    assert v.detail == "A reply that changes the ticket waits for a person: Closes the ticket after sending."
    assert v.user_id == "agent" and v.mode != "off"  # held like the other per-draft holds, so it is audited as one
    held = [a for a in audits(athena, "autosend.held") if a.detail.get("draft_id") == closing.id]
    assert [a.detail["reason"] for a in held] == ["changes_ticket"] and held[0].detail["user_id"] == "agent"
    plain = await reply(athena, await new_case(athena, n=2))  # the same reply without the close goes out on its own
    assert [r.draft_id for r in rows(athena)] == [plain.id]
    await athena.supervisor.tick(now() + DELAY + timedelta(seconds=1))
    assert athena.dispatcher.get(closing.id).status == "pending" and athena.dispatcher.get(plain.id).status == "sent"
    assert len(sent_bodies(athena)) == 1


# ----- tags -----------------------------------------------------------------------------------------------------------


def test_tags_add_keeps_the_tags_on_the_ticket_and_tags_remove_removes_only_the_named_one(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, tag_prefixes=["flywp_"], allow_tags_on_send=True)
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
    athena = world(tmp_path, monkeypatch, fake, tag_prefixes=["flywp_"], allow_tags_on_send=True)
    out = draft_reply(athena, tags_add=["flywp_ready_to_clos"])
    assert out.is_error and "'flywp_ready_to_clos' isn't a tag in the helpdesk (closest: flywp_ready_to_close" in out.content
    assert "never creates a tag" in out.content
    out = draft_reply(athena, tags_remove=["billing"])
    assert out.is_error and "'billing' is outside tag_prefixes (flywp_)" in out.content
    out = draft_reply(athena, tags_add=["flywp_waiting"], tags_remove=["flywp_waiting"])
    assert out.is_error and "both added and removed" in out.content
    assert athena.dispatcher.pending() == [] and fake.puts() == [] and fake.tags == TAGS


def test_when_the_helpdesk_tag_list_cant_be_read_the_draft_is_written_without_the_tag_change(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True, allow_tags_on_send=True)
    fake.list_fails = True
    out = draft_reply(athena, close_ticket=True, tags_add=["flywp_waiting"])
    assert not out.is_error and "couldn't read the helpdesk's tag list" in out.content
    d = last_draft(athena)
    assert d.meta["ticket"] == {"close": True}  # the close stands; only the tags were left out
    assert "Athena couldn't read the helpdesk's tag list" in athena.dispatcher.describe(d)["ticket_line"]
    approve(athena, d)
    assert fake.puts() == []


def test_a_reviewers_tag_change_makes_a_new_revision_and_an_approval_of_the_older_one_sends_nothing(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True, allow_tags_on_send=True)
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
    athena = world(tmp_path, monkeypatch, fake, allow_tags_on_send=True)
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
    athena = world(tmp_path, monkeypatch, fake, allow_tags_on_send=True)
    fake.on[11] = ["flywp_client_issue"]
    assert not draft_reply(athena, tags_add=["flywp_ready_to_close"]).is_error
    d = last_draft(athena)
    fake.put_fails = True
    approve(athena, d)
    assert athena.dispatcher.get(d.id).status == "sent" and outbound(athena, d.id).status == "sent"
    [sent] = audits(athena, "dispatch.sent")
    assert not {"tags_added", "tags_error"} & set(sent.detail)  # the send's own line; the tags have theirs
    [failed] = audits(athena, "dispatch.tags_failed")
    assert failed.detail["error"] == "HTTP 500; FreeScout shows the tags as they were" and failed.detail["draft_id"] == d.id
    assert any(n.startswith("The reply was sent; its tags were not changed: HTTP 500") for n in timeline(athena, d.case_id))
    with pytest.raises(DispatchError, match="draft is sent"):
        approve(athena, d)  # approving again sends nothing more
    assert len(posts(fake)) == 1 and len(audits(athena, "dispatch.sent")) == 1 and fake.on[11] == ["flywp_client_issue"]


def test_the_audit_line_and_the_timeline_show_the_status_and_tags_that_were_set(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True, allow_tags_on_send=True)
    fake.on[11] = ["flywp_client_issue", "billing"]
    assert not draft_reply(athena, close_ticket=True, tags_add=["flywp_ready_to_close"], tags_remove=["flywp_client_issue"]).is_error
    d = last_draft(athena)
    approve(athena, d)
    [sent], [tagged] = audits(athena, "dispatch.sent"), audits(athena, "dispatch.tags_set")
    assert sent.detail["ticket_status"] == "closed" and tagged.detail["draft_id"] == d.id
    assert (tagged.detail["tags_added"], tagged.detail["tags_removed"]) == (["flywp_ready_to_close"], ["flywp_client_issue"])
    said = timeline(athena, d.case_id)
    assert said.index("Sent; ticket status set to closed.") < said.index(
        "Tags after the reply: + flywp_ready_to_close, − flywp_client_issue.")
    assert fake.on[11] == ["billing", "flywp_ready_to_close"]


def test_a_tag_deleted_in_freescout_after_the_draft_is_not_created_by_the_send(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, allow_tags_on_send=True)
    assert not draft_reply(athena, tags_add=["flywp_waiting"]).is_error
    fake.tags.remove("flywp_waiting")
    approve(athena, last_draft(athena))
    assert fake.puts() == [] and "flywp_waiting" not in fake.tags
    assert "isn't a tag in the helpdesk" in audits(athena, "dispatch.tags_failed")[-1].detail["error"]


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
    athena = world(tmp_path, monkeypatch, fake, tag_prefixes=["flywp_"], allow_tags_on_send=True)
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
    athena = world(tmp_path, monkeypatch, fake, allow_tags_on_send=True)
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
    athena = world(tmp_path, monkeypatch, fake, allow_tags_on_send=True)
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
    athena = world(tmp_path, monkeypatch, fake, allow_tags_on_send=True)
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
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True, allow_tags_on_send=True)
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
    athena = world(tmp_path, monkeypatch, fake, allow_tags_on_send=True)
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
    athena = world(tmp_path, monkeypatch, fake, allow_tags_on_send=True)
    fake.tags = [f"flywp_t{n}" for n in range(25)]
    fake.page_cap = 20
    assert asyncio.run(connector(athena).helpdesk_tags()) == fake.tags
    assert [r.url.params["page"] for r in tag_reads(fake)] == ["1", "2"]
    assert not draft_reply(athena, tags_add=["flywp_t24"]).is_error and last_draft(athena).meta["ticket"] == {"tags_add": ["flywp_t24"]}


def test_a_tag_list_longer_than_athena_reads_is_never_taken_as_whole(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, allow_tags_on_send=True)
    fake.tags = [f"flywp_t{n}" for n in range(fs_mod.TAG_PAGES + 1)]
    fake.page_cap = 1
    with pytest.raises(ValueError, match="more than 40 pages"):
        asyncio.run(connector(athena).helpdesk_tags())
    out = draft_reply(athena, tags_add=["flywp_t0"])
    assert not out.is_error and "couldn't read the helpdesk's tag list (ValueError)" in out.content
    assert "ticket" not in last_draft(athena).meta


def test_a_tag_list_that_stops_at_the_page_freescout_says_is_last(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, allow_tags_on_send=True)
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
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True, allow_tags_on_send=True)
    d = Delivery(draft_id="drf_x", kind="reply", body="x", idempotency_key="k", thread_ref="11", meta={"ticket": "garbage"})
    asyncio.run(connector(athena).apply_tags(d))  # no raise, and no change: there is nothing Athena can act on
    assert "ticket_tags_error" not in d.meta and "ticket_tags" not in d.meta
    # The whole send, through the dispatcher: sent once as a plain reply, and the unreadable change audited
    draft = athena.dispatcher.create_draft(kind="reply", body="x", case_id=case_for(athena, "11").id, meta={"ticket": "garbage"})
    approve(athena, draft)
    assert athena.dispatcher.get(draft.id).status == "sent" and len(posts(fake)) == 1 and posts(fake)[-1]["status"] == "active"
    assert [a.detail["draft_id"] for a in audits(athena, "dispatch.ticket_unreadable")] == [draft.id]


def test_a_tag_error_is_stored_without_a_known_secret(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, allow_tags_on_send=True)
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
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True, allow_tags_on_send=True)
    assert not draft_reply(athena, close_ticket=True, tags_add=["flywp_waiting"]).is_error
    made = audits(athena, "draft.created")[-1]
    assert made.actor == "athena (cli)" and made.detail["ticket"] == {"close": True, "tags_add": ["flywp_waiting"]}
    assert not draft_reply(athena).is_error
    assert "ticket" not in audits(athena, "draft.created")[-1].detail


# ----- the send's tag call, case by case -----------------------------------------------------------------------------


def test_a_reply_found_after_a_lost_answer_still_gets_its_tags(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, guard=True, allow_tags_on_send=True)
    fake.on[11] = ["billing"]
    assert not draft_reply(athena, tags_add=["flywp_waiting"]).is_error
    d = last_draft(athena)
    fake.mode = "late"  # the reply lands but FreeScout's answer is lost; Athena finds it in the conversation
    approve(athena, d)
    assert athena.dispatcher.get(d.id).status == "sent" and len(posts(fake)) == 1
    assert fake.on[11] == ["billing", "flywp_waiting"]
    assert audits(athena, "dispatch.tags_set")[-1].detail["tags_added"] == ["flywp_waiting"]


@pytest.mark.parametrize("mode", ["error"])
def test_when_the_conversations_tags_cant_be_read_nothing_is_written_over_them(tmp_path, monkeypatch, fake, mode):
    athena = world(tmp_path, monkeypatch, fake, allow_tags_on_send=True)
    fake.on[11] = ["billing", "flywp_client_issue"]
    assert not draft_reply(athena, tags_add=["flywp_waiting"]).is_error
    d = last_draft(athena)
    fake.conv_tags = mode
    approve(athena, d)
    assert fake.puts() == [] and fake.on[11] == ["billing", "flywp_client_issue"]
    assert athena.dispatcher.get(d.id).status == "sent" and audits(athena, "dispatch.tags_failed")[-1].detail["error"]


def test_tags_already_as_asked_make_no_tag_call(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, allow_tags_on_send=True)
    fake.on[11] = ["flywp_waiting"]
    assert not draft_reply(athena, tags_add=["flywp_waiting"], tags_remove=["billing"]).is_error
    d = last_draft(athena)
    approve(athena, d)
    assert fake.puts() == [] and fake.on[11] == ["flywp_waiting"]
    tagged = audits(athena, "dispatch.tags_set")[-1].detail
    assert (tagged["tags_added"], tagged["tags_removed"]) == ([], [])
    assert "Tags after the reply: already as asked." in timeline(athena, d.case_id)


@pytest.mark.parametrize("asked", [{"tags_add": ["flywp_ready_to_close"]}, {"tags_remove": ["flywp_client_issue"]}])
def test_tag_prefixes_tightened_after_the_draft_stop_the_tag_change_at_send(tmp_path, monkeypatch, fake, asked):
    athena = world(tmp_path, monkeypatch, fake, tag_prefixes=["flywp_"], allow_tags_on_send=True)
    fake.on[11] = ["flywp_client_issue"]
    assert not draft_reply(athena, **asked).is_error
    d = last_draft(athena)
    connector(athena).settings["tag_prefixes"] = ["billing"]
    approve(athena, d)
    assert fake.puts() == [] and fake.on[11] == ["flywp_client_issue"]
    assert "outside tag_prefixes" in audits(athena, "dispatch.tags_failed")[-1].detail["error"]


# ----- every card shows it, and other connections --------------------------------------------------------------------


async def test_the_slack_telegram_and_approvals_cards_show_the_ticket_change(tmp_path, monkeypatch, fake):
    from athena.connectors.slack import Slack

    athena = await asyncio.to_thread(world, tmp_path, monkeypatch, fake, allow_close_on_send=True, allow_tags_on_send=True)
    case_id = case_for(athena, "11").id
    marker = await asyncio.to_thread(read_marker, athena, case_id)  # a close is stored only with a record of what was read
    out = await athena.toolbox.call("draft_reply", {"case_id": case_id, "body": "Fixed.", "close_ticket": True,
                                                    "tags_add": ["flywp_waiting"], "read_marker": marker}, ASK)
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


async def test_a_connection_that_cant_set_the_ticket_sends_the_reply_without_the_change(athena, channel, monkeypatch):
    from conftest import message_event

    another_connection_may(monkeypatch, close=True, tags=True)  # a FreeScout one elsewhere: the tool takes the fields
    case_id = (await athena.ingest(message_event())).case_id
    out = await athena.toolbox.call("draft_reply", {"case_id": case_id, "body": "Fixed in 2.4.1.", "close_ticket": True,
                                                    "tags_add": ["flywp_waiting"]}, ASK)
    assert not out.is_error and "this connection can't change the ticket's status or tags" in out.content
    d = athena.dispatcher.pending()[-1]
    assert "ticket" not in d.meta and "needs_person" not in d.meta and athena.dispatcher.describe(d)["ticket_editable"] is False
    await athena.dispatcher.approve(d.id, "lead", revision=d.revision, content_hash=d.content_hash)
    [sent] = [x for x in channel.sent if x.draft_id == d.id]
    assert sent.body == "Fixed in 2.4.1." and "ticket" not in sent.meta


# ----- round 2: every place a person approves shows the change ------------------------------------------------------

CLOSES = {"ticket": {"close": True, "tags_add": ["flywp_waiting"]}, "needs_person": True}
CLOSES_LINE = "Closes the ticket after sending · Tags: + flywp_waiting"


async def closing_draft(athena, note: str = ""):
    from conftest import message_event

    case_id = (await athena.ingest(message_event())).case_id
    return athena.dispatcher.create_draft(kind="reply", body="Fixed in 2.4.1.", case_id=case_id, meta=dict(CLOSES), internal_summary=note)


async def test_my_queue_and_get_case_on_mcp_show_what_approving_does_to_the_ticket(athena):
    from athena.remote_mcp import my_queue
    from athena.tools import case_snapshot

    d = await closing_draft(athena)
    plain = athena.dispatcher.create_draft(kind="reply", body="Another answer.", case_id=d.case_id, thread_key="other")
    rows = {r["draft_id"]: r for r in my_queue(athena, athena.identity.get("lead"))["approvals"]}
    assert (rows[d.id]["ticket"], rows[d.id]["ticket_line"]) == (CLOSES["ticket"], CLOSES_LINE)
    assert "ticket" not in rows[plain.id] and "ticket_line" not in rows[plain.id]  # a plain draft reads as before
    drafts = {x["id"]: x for x in case_snapshot(athena, d.case_id)["open_drafts"]}
    assert (drafts[d.id]["ticket"], drafts[d.id]["ticket_line"]) == (CLOSES["ticket"], CLOSES_LINE)
    assert "ticket_line" not in drafts[plain.id]
    got = await athena.toolbox.call("get_case", {"case_id": d.case_id}, ASK)
    assert '"ticket_line"' in got.content and "Closes the ticket after sending" in got.content


async def test_the_approvals_command_shows_the_ticket_line_above_the_approve_it_prints(athena):
    from athena.commands import run_command

    d = await closing_draft(athena)
    said: list[str] = []

    class Listener:
        async def text(self, t: str) -> None:
            said.append(t)

    await run_command(athena, "/approvals", Listener(), via="web", operator=athena.identity.get("lead"))
    [card] = [t for t in said if d.id in t]
    assert f"Ticket: {CLOSES_LINE}" in card and card.index("Ticket:") < card.index(f"/approve {d.id}")


async def test_the_terminal_approve_menu_and_the_daily_quest_name_the_ticket_change(athena):
    from athena.db import TeamMember
    from test_tui import running

    d = await closing_draft(athena)
    async with running(athena) as (tui, _type, _out):
        tui.refresh_status()
        [(_, hint)] = [x for x in tui.status.approvals if x[0].startswith(d.id)]
    assert CLOSES_LINE in hint
    member = TeamMember(surface="slack", chat_user_id="ULEAD", principal_id="lead", opted_in_at=now() - timedelta(days=1),
                        timezone="UTC", work_days=[0, 1, 2, 3, 4, 5, 6], work_start="00:00", work_end="23:59")
    [quest] = [q for q in athena.team.quests(athena.identity.get("lead"), now(), member) if q.ref == d.id]
    assert quest.title.endswith(f"Ticket: {CLOSES_LINE}")


def ticket_before_note(text: str) -> bool:
    """The ticket line comes before the reviewer note, so the note can never push it past a card's cut."""
    return 0 <= text.find(f"Ticket: {CLOSES_LINE}") < text.find("Reviewer note:")


async def test_a_long_reviewer_note_never_pushes_the_ticket_line_off_a_chat_card(athena):
    from athena.connectors.discord import Discord
    from athena.connectors.mattermost import Mattermost
    from athena.connectors.slack import Slack

    d = await closing_draft(athena, note="The customer explained at length. " * 400)  # ~13,600 characters
    card = athena.dispatcher.describe(d)
    slack = Slack("slack", {"bot_token": "xoxb-test", "signing_secret": "s" * 32, "channel": "#support"}, athena.ctx)
    blocks = slack.blocks(card)
    assert f"Ticket: {CLOSES_LINE}" in blocks[0]["text"]["text"] and len(blocks[0]["text"]["text"]) <= 2900  # cut, line kept
    assert ticket_before_note(blocks[0]["text"]["text"])
    assert any(e.get("action_id") == "athena_approve" for b in blocks if b.get("type") == "actions" for e in b["elements"])
    mm = Mattermost("mattermost", {"url": "https://mm.example.com", "bot_token": "mm-bot-token", "channel": "chsupport",
                                    "action_token": "mm-action-token"}, athena.ctx)
    [attachment] = mm.card(card)
    assert f"Ticket: {CLOSES_LINE}" in attachment["text"] and len(attachment["text"]) <= 7000
    assert ticket_before_note(attachment["text"]) and any(a["id"] == "approve" for a in attachment["actions"])
    discord = Discord("discord", {"bot_token": "fake-bot-token.for-tests", "channel": "1"}, athena.ctx)
    message = discord._message("Approval needed", card, None)
    summary = message["embeds"][0]["description"]
    assert f"Ticket: {CLOSES_LINE}" in summary and ticket_before_note(summary)
    assert any(b.get("custom_id", "").startswith("athena_approve") for bar in message["components"] for b in bar["components"])
    bot, calls = bot_for(athena, [-100])
    await bot.notify("Approval needed", draft=card)
    assert f"Ticket: {CLOSES_LINE}" in calls[0]["text"] and len(calls[0]["text"]) <= 4000
    assert ticket_before_note(calls[0]["text"])


# ----- round 2: closing never buries a message Athena hasn't seen ---------------------------------------------------


UNSEEN = "the customer wrote after this reply's writer read the ticket"
TEAM_UNSEEN = "someone replied in FreeScout after this reply's writer read the ticket"


def close_world(tmp_path, monkeypatch, fake, **settings: Any):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True, **settings)
    assert not draft_reply(athena, close_ticket=True).is_error
    return athena, last_draft(athena)


def test_a_customer_message_since_the_draft_keeps_the_ticket_open_and_says_why(tmp_path, monkeypatch, fake):
    from test_helpdesk_truth_r10 import thread

    athena, d = close_world(tmp_path, monkeypatch, fake, status_after_reply="pending")
    thread(fake, 11, "customer", minutes_ago=-0.5)  # in FreeScout, not yet polled
    approve(athena, d)
    assert len(posts(fake)) == 1 and posts(fake)[0]["status"] == "pending" and fake.convs[11]["status"] != "closed"
    assert athena.dispatcher.get(d.id).status == "sent"
    [skipped] = audits(athena, "dispatch.close_skipped")
    assert skipped.detail == {"draft_id": d.id, "reason": UNSEEN}
    assert audits(athena, "dispatch.sent")[-1].detail["ticket_status"] == "pending"
    assert f"Sent; ticket status set to pending; the ticket was left open: {UNSEEN}." in timeline(athena, d.case_id)


def test_a_failed_look_at_the_conversation_never_closes_the_ticket(tmp_path, monkeypatch, fake):
    athena, d = close_world(tmp_path, monkeypatch, fake)

    async def unreadable(thread_ref: str, seen: set[str]) -> str | None:
        raise httpx.ConnectError("FreeScout is down")

    monkeypatch.setattr(connector(athena), "unread_before_close", unreadable)
    approve(athena, d)
    assert posts(fake)[0]["status"] == "active" and athena.dispatcher.get(d.id).status == "sent"
    [skipped] = audits(athena, "dispatch.close_skipped")
    assert skipped.detail["reason"] == "Athena couldn't read the ticket in FreeScout before closing it (ConnectError)"
    assert any("the ticket was left open: Athena couldn't read the ticket" in n for n in timeline(athena, d.case_id))


def test_with_nothing_new_since_the_first_revision_the_reply_closes_the_ticket(tmp_path, monkeypatch, fake):
    athena, first = close_world(tmp_path, monkeypatch, fake)
    edited = athena.dispatcher.edit(first.id, body="Fixed in 2.4.1. Update and it works.", editor="lou")
    conn, looked = connector(athena), []
    real = conn.unread_before_close

    async def watched(thread_ref: str, seen: set[str]) -> str | None:
        looked.append(seen)
        return await real(thread_ref, seen)

    monkeypatch.setattr(conn, "unread_before_close", watched)
    approve(athena, edited)
    assert looked == [set(first.meta[ticket_changes.SEEN])] and looked[0]  # what the first revision's writer read
    assert posts(fake)[0]["status"] == "closed" and audits(athena, "dispatch.close_skipped") == []


# ----- round 2: tags come after the send is recorded -----------------------------------------------------------------


def test_a_poll_between_the_reply_and_its_tags_sees_the_reply_as_athenas_own(tmp_path, monkeypatch, fake):
    from athena.helpdesk import ATHENA, is_team_reply

    athena = world(tmp_path, monkeypatch, fake, allow_tags_on_send=True)
    assert not draft_reply(athena, tags_add=["flywp_waiting"]).is_error
    d = last_draft(athena)
    conn, seen = connector(athena), {}
    real = conn.apply_tags

    async def poll_first(delivery: Delivery) -> None:
        seen["status"] = athena.dispatcher.get(d.id).status
        await athena.poll_connectors(force=True)  # a poll, or a webhook, lands right here
        await real(delivery)

    monkeypatch.setattr(conn, "apply_tags", poll_first)
    approve(athena, d)
    assert seen["status"] == "sent"
    with athena.db.session() as s:
        msgs = list(s.scalars(select(Message).where(Message.case_id == d.case_id, Message.direction == "outbound")))
    assert not [m for m in msgs if is_team_reply(m)] and case_for(athena, "11").last_reply_by == ATHENA
    assert fake.on[11] == ["flywp_waiting"] and len(audits(athena, "dispatch.tags_set")) == 1


def test_a_tag_step_that_raises_leaves_the_draft_sent_once(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, allow_tags_on_send=True)
    assert not draft_reply(athena, tags_add=["flywp_waiting"]).is_error
    d = last_draft(athena)

    async def broken(delivery: Delivery) -> None:
        raise RuntimeError("tag step blew up")

    monkeypatch.setattr(connector(athena), "apply_tags", broken)
    out = approve(athena, d)
    assert out.status == "sent" and athena.dispatcher.get(d.id).status == "sent" and len(posts(fake)) == 1
    assert len(audits(athena, "dispatch.sent")) == 1
    assert audits(athena, "dispatch.tags_failed")[0].detail["error"] == "RuntimeError: tag step blew up"
    with pytest.raises(DispatchError, match="draft is sent"):
        approve(athena, d)
    assert len(posts(fake)) == 1


# ----- round 2: tags on send are off until a person turns them on ---------------------------------------------------


def test_without_allow_tags_on_send_the_draft_says_so_and_no_tag_endpoint_is_called(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    another_connection_may(monkeypatch, close=True, tags=True)  # else the tool has no tags_add at all (review 8, M4)
    out = draft_reply(athena, close_ticket=True, tags_add=["flywp_waiting"], tags_remove=["billing"])
    assert not out.is_error and "changing tags on send is off for this connection (allow_tags_on_send)" in out.content
    d = last_draft(athena)
    assert d.meta["ticket"] == {"close": True}  # the close stands where it is allowed
    assert "Changing tags on send is off for this connection" in athena.dispatcher.describe(d)["ticket_line"]
    c = signed_in(athena, "lou@example.com")
    try:  # a reviewer asking for tags is told the same
        r = c.post(f"/api/drafts/{d.id}/edit", json={"body": d.body, "tags_add": ["flywp_waiting"]})
        assert r.status_code == 200 and "allow_tags_on_send" in r.json()["ticket_line"] and "tags_add" not in r.json()["ticket"]
    finally:
        c.__exit__(None, None, None)
    approve(athena, last_draft(athena))
    assert tag_reads(fake) == [] and fake.puts() == [] and audits(athena, "dispatch.tags_set") == []


def test_tags_turned_off_after_approval_are_left_alone_and_the_send_stands(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, allow_tags_on_send=True)
    assert not draft_reply(athena, tags_add=["flywp_waiting"]).is_error
    d = last_draft(athena)
    connector(athena).settings["allow_tags_on_send"] = False
    fake.calls.clear()
    approve(athena, d)
    assert athena.dispatcher.get(d.id).status == "sent" and tag_reads(fake) == [] and fake.puts() == []
    assert "turned off for this connection after the draft was approved" in audits(athena, "dispatch.tags_failed")[0].detail["error"]


def test_the_tags_setting_is_saved_by_both_forms(tmp_path, monkeypatch, remote):  # noqa: F811
    base = {"url": "https://help.example.com", "api_key": "fs-key-123456", "user_id": "4"}
    assert parse("freescout", {**base, "allow_tags_on_send": "on"})["allow_tags_on_send"] is True
    assert "allow_tags_on_send" not in parse("freescout", base)
    freescout_api(remote)
    athena = build_store(tmp_path, monkeypatch)
    with signed_in_admin(athena) as c:
        token = csrf(c, "/settings/connections/freescout")
        page = {"token": token, "mode": "api", "url": "https://help.example.com", "api_key": "fs-key-123456"}
        c.post("/settings/connections/freescout", data=page)
        page["api_key"] = ""
        r = c.post("/settings/connections/freescout", data={**page, "user_id": "4", "allow_tags_on_send": "maybe"},
                   follow_redirects=False)
        assert "allow_tags_on_send" in r.headers["location"]
        c.post("/settings/connections/freescout", data={**page, "user_id": "4", "allow_tags_on_send": "on"})
        assert athena.connector_store.get("freescout").record.settings["allow_tags_on_send"] is True
        assert '<option value="on" selected>Yes, tags FreeScout already has' in c.get("/settings/connections/freescout").text
        c.post("/settings/connections/freescout", data={**page, "user_id": "4", "allow_tags_on_send": "off"})
        assert athena.connector_store.get("freescout").record.settings["allow_tags_on_send"] is False


# ----- round 2: a tag name never holds a comma -----------------------------------------------------------------------


def test_a_tag_name_with_a_comma_is_refused_in_words_everywhere(tmp_path, monkeypatch, fake):
    with pytest.raises(ValueError, match="a tag name can't contain a comma: 'flywp_a,b'"):
        ticket_changes.clean(tags_add=["flywp_a,b"])
    assert ticket_changes.clean(tags_remove="flywp_a, flywp_b") == {"tags_remove": ["flywp_a", "flywp_b"]}  # a form's box
    athena = world(tmp_path, monkeypatch, fake, allow_tags_on_send=True)
    out = draft_reply(athena, tags_add=["flywp_waiting,billing"])
    assert out.is_error and "can't contain a comma" in out.content and athena.dispatcher.pending() == []
    assert not draft_reply(athena).is_error
    d = last_draft(athena)
    c = signed_in(athena, "lou@example.com")
    try:
        r = c.post(f"/api/drafts/{d.id}/edit", json={"body": d.body, "tags_remove": ["a,b"]})
    finally:
        c.__exit__(None, None, None)
    assert (r.status_code, r.json()["detail"]) == (409, "a tag name can't contain a comma: 'a,b'")


# ----- round 3: the close looks at what the draft's writer read, not at the clock ----------------------------------------


def stamped(fake, when: Any) -> None:
    """The newest thread of conversation 11, as FreeScout stamps it: whole seconds."""
    fake.convs[11]["threads"][-1]["createdAt"] = when.strftime("%Y-%m-%dT%H:%M:%SZ")


def test_a_customer_message_written_before_the_draft_that_athena_never_imported_keeps_the_ticket_open(tmp_path, monkeypatch, fake):
    from test_helpdesk_truth_r10 import thread

    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    thread(fake, 11, "customer", minutes_ago=6)  # after the last poll; the model drafts without it
    assert not draft_reply(athena, close_ticket=True).is_error
    d = last_draft(athena)
    approve(athena, d)  # before the next poll
    assert posts(fake)[0]["status"] == "active" and fake.convs[11]["status"] != "closed"
    assert [a.detail["reason"] for a in audits(athena, "dispatch.close_skipped")] == [UNSEEN]


@pytest.mark.parametrize("behind", [timedelta(0), timedelta(seconds=42)], ids=["same_second", "freescout_clock_42s_behind"])
def test_a_message_athena_imported_after_the_draft_keeps_the_ticket_open_whatever_the_clocks_say(tmp_path, monkeypatch, fake, behind):
    from test_helpdesk_truth_r10 import thread

    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    assert not draft_reply(athena, close_ticket=True).is_error
    d = last_draft(athena)
    tid = thread(fake, 11, "customer", minutes_ago=0)
    stamped(fake, d.created_at - behind)  # written after the draft, stamped in its second or by a clock behind Athena's
    with athena.db.session() as s:  # Athena has it now (a poll would also supersede the draft), but the draft was written without it
        s.add(Message(case_id=d.case_id, direction="inbound", body="One more thing", connector="freescout", external_id=str(tid)))
        s.commit()
    approve(athena, d)
    assert posts(fake)[-1]["status"] == "active" and fake.convs[11]["status"] != "closed"
    assert [a.detail["reason"] for a in audits(athena, "dispatch.close_skipped")] == [UNSEEN]


def test_athenas_own_reply_after_the_closing_draft_doesnt_stop_the_close(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    assert not draft_reply(athena, close_ticket=True).is_error
    closing = last_draft(athena)
    follow = athena.dispatcher.create_draft(kind="followup", body="Checking in on the export.", case_id=closing.case_id)
    approve(athena, follow)  # Athena's own thread in FreeScout, after the closing draft was written
    stamped(fake, closing.created_at + timedelta(seconds=5))  # a few seconds later, not in the draft's own second
    approve(athena, athena.dispatcher.get(closing.id))
    assert posts(fake)[-1]["status"] == "closed" and audits(athena, "dispatch.close_skipped") == []


# ----- round 3: any ticket change waits for a person ------------------------------------------------------------------


@pytest.mark.parametrize("ticket", [{"tags_add": ["flywp_waiting"]}, {"tags_remove": ["billing"]}])
async def test_a_draft_that_changes_tags_is_never_auto_sent(tmp_path, monkeypatch, ticket):
    from test_autosend import build, new_case, reply, rows, verdict

    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    athena = build(tmp_path, project="all", person="all")
    tagging = await reply(athena, await new_case(athena), meta={"ticket": ticket})
    v = verdict(athena, tagging)
    assert v.plan is None and v.reason == "changes_ticket" and "Tags: " in v.detail
    held = [a for a in audits(athena, "autosend.held") if a.detail.get("draft_id") == tagging.id]
    assert [a.detail["reason"] for a in held] == ["changes_ticket"] and "Tags: " in held[0].detail["detail"]
    assert rows(athena) == []


# ----- round 3: approved tags are never lost without a word ------------------------------------------------------------


def tag_draft(tmp_path, monkeypatch, fake, **settings: Any):
    athena = world(tmp_path, monkeypatch, fake, allow_tags_on_send=True, **settings)
    fake.on[11] = ["billing"]
    assert not draft_reply(athena, tags_add=["flywp_waiting"]).is_error
    return athena, last_draft(athena)


def test_a_cancelled_tag_step_is_recorded_and_the_cancellation_goes_on(tmp_path, monkeypatch, fake):
    athena, d = tag_draft(tmp_path, monkeypatch, fake)

    async def cancelled(delivery: Delivery) -> None:
        raise asyncio.CancelledError()

    monkeypatch.setattr(connector(athena), "apply_tags", cancelled)
    with pytest.raises(asyncio.CancelledError):
        approve(athena, d)
    assert athena.dispatcher.get(d.id).status == "sent" and len(audits(athena, "dispatch.sent")) == 1
    assert audits(athena, "dispatch.sent")[0].detail["tags_pending"] == {"tags_add": ["flywp_waiting"]}
    [failed] = audits(athena, "dispatch.tags_failed")
    assert failed.detail["unsure"] is True and "CancelledError" in failed.detail["error"]
    assert any(n.startswith("The reply was sent; its tags may not have been changed") for n in timeline(athena, d.case_id))


def test_tags_left_unrecorded_by_a_stopped_process_are_found_by_the_supervisor_and_never_retried(tmp_path, monkeypatch, fake):
    athena, d = tag_draft(tmp_path, monkeypatch, fake)

    async def died(*args: Any) -> None:  # the process stopped between the send and the tags
        return None

    monkeypatch.setattr(athena.dispatcher, "_after_tags", died)
    approve(athena, d)
    assert athena.dispatcher.unrecorded_tags(now()) == 0  # not yet: the step may still be running
    fake.calls.clear()
    stats = asyncio.run(athena.supervisor.tick(now() + timedelta(minutes=6)))
    assert stats["unrecorded_tags"] == 1
    [failed] = audits(athena, "dispatch.tags_failed")
    assert failed.actor == "supervisor" and failed.detail["draft_id"] == d.id and failed.detail["unsure"] is True
    assert any("its tags may not have been set" in n for n in timeline(athena, d.case_id))
    assert athena.dispatcher.unrecorded_tags(now() + timedelta(minutes=7)) == 0  # once
    assert fake.puts() == [] and posts(fake) == [] and fake.on[11] == ["billing"]  # nothing re-sent, nothing retried


def test_a_tag_call_that_times_out_after_landing_is_recorded_as_set(tmp_path, monkeypatch, fake):
    athena, d = tag_draft(tmp_path, monkeypatch, fake)
    fake.put_times_out = True
    approve(athena, d)
    assert fake.on[11] == ["billing", "flywp_waiting"]
    [tagged] = audits(athena, "dispatch.tags_set")
    assert tagged.detail["tags_added"] == ["flywp_waiting"] and tagged.detail["confirmed_after"] == "ReadTimeout"
    assert audits(athena, "dispatch.tags_failed") == []


def test_a_tag_call_that_times_out_and_cant_be_checked_says_the_tags_may_not_have_changed(tmp_path, monkeypatch, fake):
    athena, d = tag_draft(tmp_path, monkeypatch, fake)
    fake.put_times_out = True
    conn, real = connector(athena), connector(athena).put_tags

    async def then_unreadable(ref: str, names: list[str]) -> None:
        fake.conv_tags = "error"
        await real(ref, names)

    monkeypatch.setattr(conn, "put_tags", then_unreadable)
    approve(athena, d)
    [failed] = audits(athena, "dispatch.tags_failed")
    assert failed.detail["unsure"] is True and failed.detail["error"] == (
        "ReadTimeout: timed out, and the ticket's tags couldn't be read again (HTTP 500)")
    assert any(n.startswith("The reply was sent; its tags may not have been changed: ReadTimeout") for n in timeline(athena, d.case_id))


def test_the_tag_audit_shows_the_list_read_and_the_list_written(tmp_path, monkeypatch, fake):
    athena, d = tag_draft(tmp_path, monkeypatch, fake)
    conn, real = connector(athena), connector(athena).conversation_tags

    async def teammate_adds_one(ref: str, **kw: Any) -> list[str]:
        got = await real(ref, **kw)
        fake.on[11] = [*fake.on[11], "flywp_client_issue"]  # a teammate, between Athena's read and its PUT
        return got

    monkeypatch.setattr(conn, "conversation_tags", teammate_adds_one)
    approve(athena, d)
    [tagged] = audits(athena, "dispatch.tags_set")
    assert (tagged.detail["tags_read"], tagged.detail["tags_written"]) == (["billing"], ["billing", "flywp_waiting"])
    assert fake.on[11] == ["billing", "flywp_waiting"]  # the API replaces the whole list: the teammate's tag is lost (docs say so)


@pytest.mark.parametrize("slow", ["reading", "writing"])
def test_the_whole_tag_step_has_one_time_limit(tmp_path, monkeypatch, fake, slow):
    athena, d = tag_draft(tmp_path, monkeypatch, fake)
    monkeypatch.setattr(fs_mod, "TAG_STEP_SECONDS", 0.2)
    conn = connector(athena)
    real_list, real_put = conn.helpdesk_tags, conn.put_tags

    async def slow_list() -> list[str]:
        await asyncio.sleep(5 if slow == "reading" else 0)
        return await real_list()

    async def slow_put(ref: str, names: list[str]) -> None:
        await real_put(ref, names)
        await asyncio.sleep(5 if slow == "writing" else 0)  # it landed, the answer is slow

    monkeypatch.setattr(conn, "helpdesk_tags", slow_list)
    monkeypatch.setattr(conn, "put_tags", slow_put)
    approve(athena, d)
    assert athena.dispatcher.get(d.id).status == "sent"
    if slow == "reading":
        assert fake.puts() == [] and audits(athena, "dispatch.tags_failed")[0].detail["error"] == (
            "TimeoutError: the tag step took longer than 0.2 s")
    else:
        assert audits(athena, "dispatch.tags_set")[0].detail["confirmed_after"] == "TimeoutError"


# ----- round 4: the close looks at what the run read ------------------------------------------------------------------


def model_that_drafts(athena, fake, monkeypatch, *, meanwhile: bool = False, tool: str = "draft_reply") -> list[Any]:
    """Stand in for the model on a run (work_case or draft_for): it reads the case, then drafts a closing reply. With
    `meanwhile`, the customer writes in FreeScout and the poll stores it while the model is still working, three
    minutes before the draft is written: the run never read it."""
    from athena.brain import RunResult
    from test_helpdesk_truth_r10 import thread

    contexts: list[Any] = []

    async def run(task: str, *, ctx: ToolContext, **_: Any) -> RunResult:
        contexts.append(ctx)
        if meanwhile:
            tid = thread(fake, 11, "customer", minutes_ago=3)
            with athena.db.session() as s:
                s.add(Message(case_id=ctx.case_id, direction="inbound", body="One more thing", connector="freescout",
                              external_id=str(tid), created_at=now() - timedelta(minutes=3)))
                s.commit()
        asked = {"close_ticket": True} if tool == "draft_reply" else {"root_cause": "a cache bug", "evidence": ["2.4.1 fixes it"]}
        out = await athena.toolbox.call(tool, {"case_id": ctx.case_id, "body": "Fixed in 2.4.1, update and it works.", **asked}, ctx)
        assert not out.is_error, out.content
        return RunResult(text="", stop_reason="end_turn")

    async def ready(*_: Any) -> bool:
        return True

    async def no_route(*_: Any) -> None:
        return None

    monkeypatch.setattr(athena.brain, "run", run)
    monkeypatch.setattr(athena, "_model_ready", ready)
    monkeypatch.setattr(athena.triage, "before_run", no_route)
    monkeypatch.setattr(athena, "draft_ai", lambda person: ("team-model", None, "Team AI"))
    return contexts


def worked(athena, how: str) -> Any:
    case_id = case_for(athena, "11").id
    if how == "work_case":
        asyncio.run(athena.work_case(case_id))
    else:
        asyncio.run(athena.draft_for(case_id, "lou"))
    return last_draft(athena)


@pytest.mark.parametrize("how", ["work_case", "draft_for"])
def test_a_message_stored_while_the_model_worked_keeps_the_ticket_open(tmp_path, monkeypatch, fake, how):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    model_that_drafts(athena, fake, monkeypatch, meanwhile=True)
    d = worked(athena, how)
    assert d.meta["ticket"] == {"close": True}
    approve(athena, d)
    assert posts(fake)[-1]["status"] == "active" and fake.convs[11]["status"] != "closed"
    assert [a.detail["reason"] for a in audits(athena, "dispatch.close_skipped")] == [UNSEEN]
    assert str(fake.convs[11]["threads"][-1]["id"]) not in d.meta["ticket_seen"]


def test_a_teammate_reply_the_writer_never_read_stops_the_close(tmp_path, monkeypatch, fake):
    from test_helpdesk_truth_r10 import thread

    # End to end, the send guard refuses a reply after a teammate's before the close is looked at; this is the close's own net.
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    with athena.db.session() as s:  # every thread Athena holds on the case, as a run that read it all would have
        seen = {m.external_id for m in s.scalars(select(Message).where(Message.case_id == case_for(athena, "11").id)) if m.external_id}
    conn = connector(athena)
    assert asyncio.run(conn.unread_before_close("11", seen)) is None
    tid = thread(fake, 11, "message", minutes_ago=10)
    assert asyncio.run(conn.unread_before_close("11", seen)) == TEAM_UNSEEN
    assert asyncio.run(conn.unread_before_close("11", seen | {str(tid)})) is None  # read, however long ago


@pytest.mark.parametrize("how", ["work_case", "draft_for"])
def test_a_quick_draft_that_read_everything_closes_the_ticket(tmp_path, monkeypatch, fake, how):
    from test_helpdesk_truth_r10 import thread

    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    thread(fake, 11, "customer", minutes_ago=1)  # a minute ago, and polled before the run
    poll(athena)
    model_that_drafts(athena, fake, monkeypatch)
    d = worked(athena, how)
    approve(athena, d)
    assert posts(fake)[-1]["status"] == "closed" and audits(athena, "dispatch.close_skipped") == []


def test_an_edited_draft_keeps_what_its_first_writer_read(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    model_that_drafts(athena, fake, monkeypatch, meanwhile=True)
    first = worked(athena, "work_case")
    edited = athena.dispatcher.edit(first.id, body="Fixed in 2.4.1. Update and it works.", editor="lou")
    approve(athena, edited)
    assert posts(fake)[-1]["status"] == "active"
    assert [a.detail["reason"] for a in audits(athena, "dispatch.close_skipped")] == [UNSEEN]
    assert edited.meta["ticket_seen"] == first.meta["ticket_seen"]  # the edit read nothing new


def test_a_draft_without_a_record_of_what_was_read_never_closes(tmp_path, monkeypatch, fake):
    from athena.db import Draft

    athena, d = close_world(tmp_path, monkeypatch, fake)
    with athena.db.session() as s:  # a draft written before Athena kept the record
        row = s.get(Draft, d.id)
        row.meta = {k: v for k, v in row.meta.items() if k != "ticket_seen"}
        s.commit()
    approve(athena, athena.dispatcher.get(d.id))
    assert posts(fake)[-1]["status"] == "active" and fake.convs[11]["status"] != "closed"
    assert [a.detail["reason"] for a in audits(athena, "dispatch.close_skipped")] == [
        "Athena doesn't know which messages this reply was written from"]


# ----- round 4: a ticket change waits for a person whatever the policy allows -------------------------------------------


def lenient(athena) -> None:
    athena.config.policy.human_approval_from = 4
    athena.config.policy.auto_allowed_up_to = 3


def newest(athena) -> Any:
    """The last draft written, whatever became of it."""
    from athena.db import Draft

    with athena.db.session() as s:
        return s.scalars(select(Draft).order_by(Draft.created_at.desc(), Draft.revision.desc())).first()


@pytest.mark.parametrize("asked", [{"close_ticket": True}, {"tags_add": ["flywp_waiting"]}, {"tags_remove": ["billing"]}])
def test_a_reply_that_changes_the_ticket_waits_for_a_person_even_where_policy_sends_replies(tmp_path, monkeypatch, fake, asked):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True, allow_tags_on_send=True)
    fake.on[11] = ["billing"]
    lenient(athena)
    assert not draft_reply(athena, **asked).is_error
    d = newest(athena)
    assert d.status == "pending" and posts(fake) == [] and fake.puts() == []
    [held] = audits(athena, "draft.held_for_person")
    assert held.actor == "policy" and held.detail["draft_id"] == d.id and held.detail["reason"] == "changes_ticket"
    assert held.detail["detail"].startswith("A reply that changes the ticket waits for a person: ")
    with pytest.raises(DispatchError, match="changes the ticket and lacks a person's approval"):
        asyncio.run(athena.dispatcher.execute(d.id, actor="policy"))
    assert posts(fake) == [] and fake.puts() == [] and fake.on[11] == ["billing"]
    approve(athena, d)  # a person's approval sends it
    assert athena.dispatcher.get(d.id).status == "sent" and len(posts(fake)) == 1


def test_a_plain_reply_still_goes_out_by_policy(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True, allow_tags_on_send=True)
    lenient(athena)
    assert not draft_reply(athena).is_error
    [sent] = audits(athena, "dispatch.sent")
    assert sent.actor == "policy" and len(posts(fake)) == 1 and audits(athena, "draft.held_for_person") == []


# ----- round 4: a tag write that may have landed is read again ----------------------------------------------------------


@pytest.mark.parametrize(("then", "said"), [(httpx.ReadError, "ReadError"), (httpx.RemoteProtocolError, "RemoteProtocolError"),
                                            (502, "HTTP 502"), (504, "HTTP 504")])
def test_a_tag_write_that_failed_after_it_left_is_read_again_and_recorded_as_set(tmp_path, monkeypatch, fake, then, said):
    athena, d = tag_draft(tmp_path, monkeypatch, fake)
    fake.put_lands_then = then
    approve(athena, d)
    assert fake.on[11] == ["billing", "flywp_waiting"]
    [tagged] = audits(athena, "dispatch.tags_set")
    assert tagged.detail["tags_added"] == ["flywp_waiting"] and tagged.detail["confirmed_after"] == said
    assert audits(athena, "dispatch.tags_failed") == []


@pytest.mark.parametrize(("then", "said"), [(422, "HTTP 422"), (httpx.ConnectError, "ConnectError")])
def test_only_a_refusal_or_a_request_that_never_left_says_not_changed_without_a_second_look(tmp_path, monkeypatch, fake, then, said):
    athena, d = tag_draft(tmp_path, monkeypatch, fake)
    conn = connector(athena)

    async def refused(ref: str, names: list[str]) -> None:
        if isinstance(then, int):
            raise httpx.HTTPStatusError("refused", request=httpx.Request("PUT", "https://x"), response=httpx.Response(then))
        raise then("no route")

    monkeypatch.setattr(conn, "put_tags", refused)
    fake.calls.clear()
    approve(athena, d)
    [failed] = audits(athena, "dispatch.tags_failed")
    assert failed.detail["error"].startswith(said) and not failed.detail.get("unsure")
    looks = [r for r in fake.calls if r.url.path == "/api/conversations/11" and r.url.params.get("embed") == "tags"]
    assert len(looks) == 1  # the read before the write, and no second look


# ----- round 4: only a tag list FreeScout gives is trusted ------------------------------------------------------------


def test_a_ticket_without_a_tags_list_is_untagged_only_when_freescout_counts_none(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, allow_tags_on_send=True)
    assert not draft_reply(athena, tags_add=["flywp_waiting"]).is_error
    d = last_draft(athena)
    fake.conv_tags = "missing"  # no _embedded.tags; GET /api/tags?conversationId=11 counts 0
    approve(athena, d)
    assert fake.puts() == [["flywp_waiting"]] and audits(athena, "dispatch.tags_set")[0].detail["tags_added"] == ["flywp_waiting"]
    assert any(r.url.params.get("conversationId") == "11" for r in fake.calls)


@pytest.mark.parametrize("listing", ["no_total", "error", "tagged"])
def test_a_ticket_whose_tags_freescout_doesnt_state_is_left_alone(tmp_path, monkeypatch, fake, listing):
    athena = world(tmp_path, monkeypatch, fake, allow_tags_on_send=True)
    assert not draft_reply(athena, tags_add=["flywp_waiting"]).is_error
    d = last_draft(athena)
    fake.conv_tags = "missing"
    if listing == "tagged":
        fake.on[11] = ["billing"]  # it counts one: Athena can't tell which, so it writes nothing
    else:
        fake.conv_list = listing
    approve(athena, d)
    assert athena.dispatcher.get(d.id).status == "sent" and fake.puts() == []
    [failed] = audits(athena, "dispatch.tags_failed")
    assert failed.detail["error"] == "FreeScout didn't say which tags are on the ticket" and not failed.detail.get("unsure")


def test_a_second_look_that_doesnt_state_the_tags_says_they_may_not_have_changed(tmp_path, monkeypatch, fake):
    athena, d = tag_draft(tmp_path, monkeypatch, fake)
    fake.put_lands_then = 502
    conn, real = connector(athena), connector(athena).put_tags

    async def then_silent(ref: str, names: list[str]) -> None:
        fake.conv_tags, fake.conv_list = "missing", "no_total"
        await real(ref, names)

    monkeypatch.setattr(conn, "put_tags", then_silent)
    approve(athena, d)
    [failed] = audits(athena, "dispatch.tags_failed")
    assert failed.detail.get("unsure") is True and failed.detail["error"] == (
        "HTTP 502, and the ticket's tags couldn't be read again (FreeScout didn't say which tags are on the ticket)")


# ----- round 4: ten tags a list, and no Approve on a card that can't show the whole change -------------------------------


def test_more_than_ten_tags_a_list_are_refused():
    assert ticket_changes.clean(tags_add=[f"flywp_t{n}" for n in range(10)])["tags_add"][-1] == "flywp_t9"
    with pytest.raises(ValueError, match="tags_add has more than 10 tags"):
        ticket_changes.clean(tags_add=[f"flywp_t{n}" for n in range(11)])
    with pytest.raises(ValueError, match="tags_remove has more than 10 tags"):
        ticket_changes.clean(tags_remove=[f"flywp_t{n}" for n in range(11)])


async def test_a_card_that_cant_show_the_whole_ticket_change_offers_no_approve(athena):
    from athena.connectors.mattermost import Mattermost
    from athena.connectors.slack import Slack

    huge = {"ticket": {"close": True, "tags_add": [f"flywp_{n}_" + "x" * 990 for n in range(8)]}, "needs_person": True}
    d = athena.dispatcher.create_draft(kind="reply", body="Fixed in 2.4.1.", case_id=None, meta=huge)
    card = athena.dispatcher.describe(d)
    slack = Slack("slack", {"bot_token": "xoxb-test", "signing_secret": "s" * 32, "channel": "#support"}, athena.ctx)
    blocks = slack.blocks(card)
    [actions] = [b for b in blocks if b.get("type") == "actions"]
    assert not any(e.get("text", {}).get("text") == "Approve" for e in actions["elements"])
    assert any("approve it in the console" in str(b) for b in blocks)
    mm = Mattermost("mattermost", {"url": "https://mm.example.com", "bot_token": "mm-bot-token", "channel": "chsupport",
                                    "action_token": "mm-action-token"}, athena.ctx)
    [attachment] = mm.card(card)
    assert [a["id"] for a in attachment["actions"]] == ["reject"] and "approve it in the console" in attachment["text"]
    bot, calls = bot_for(athena, [-100])
    await bot.notify("Approval needed", draft=card)
    buttons = [b["text"] for row in calls[0]["reply_markup"]["inline_keyboard"] for b in row]
    assert not any("Approve" in b for b in buttons) and "approve it in the console" in calls[0]["text"]


@pytest.mark.parametrize("tags, approve", [(["flywp_waiting"], True), ([f"flywp_{n}_" + "x" * 990 for n in range(8)], False)])
def test_a_discord_card_shows_the_ticket_line_and_offers_approve_only_when_it_shows_it_whole(tmp_path, tags, approve):
    from test_discord import build as discord_world

    athena, bot, _ = discord_world(tmp_path)
    d = athena.dispatcher.create_draft(kind="reply", body="Fixed in 2.4.1.", meta={"ticket": {"close": True, "tags_add": tags},
                                                                                  "needs_person": True})
    card = athena.dispatcher.describe(d)
    message = bot._message("Approval needed", card, None)
    labels = [b["label"] for bar in message["components"] for b in bar["components"]]
    assert ("Approve" in labels) is approve and "Reject" in labels
    shown = message["embeds"][0]["description"]
    if approve:
        assert "Ticket: Closes the ticket after sending · Tags: + flywp_waiting" in shown and TICKET_TOO_LONG not in message["content"]
    else:
        assert "Ticket: " + ticket_changes.line(d.meta) not in shown and TICKET_TOO_LONG in message["content"]


# ----- round 5: a close looks only at what the reply's writer was shown -------------------------------------------------


NO_RECORD = "Athena doesn't know which messages this reply was written from"


def customer_writes(athena, fake, *, polled: bool = True) -> int:
    """The customer writes in FreeScout and the poll stores it. `polled=False` stores it the way the poll does, for a
    moment when the test is already inside a running loop (a chat turn)."""
    from test_helpdesk_truth_r10 import thread

    tid = thread(fake, 11, "customer", minutes_ago=1)
    if polled:
        poll(athena)
    else:
        with athena.db.session() as s:
            s.add(Message(case_id=case_for(athena, "11").id, direction="inbound", body="One more thing", connector="freescout",
                          external_id=str(tid), created_at=now() - timedelta(minutes=1)))
            s.commit()
    with athena.db.session() as s:
        assert s.scalars(select(Message).where(Message.external_id == str(tid))).first() is not None
    return tid


def closes(athena, fake, d) -> None:
    approve(athena, d)
    assert posts(fake)[-1]["status"] == "closed" and audits(athena, "dispatch.close_skipped") == []


def stays_open(athena, fake, d, reason: str) -> None:
    approve(athena, d)
    assert posts(fake)[-1]["status"] == "active" and fake.convs[11]["status"] != "closed"
    assert [a.detail["reason"] for a in audits(athena, "dispatch.close_skipped")] == [reason]


def never_closes(athena, fake, d) -> None:
    """A close asked for without a record of what was read is never stored: the draft says why, the send leaves the
    ticket open and has no close to skip."""
    assert not (d.meta.get("ticket") or {}).get("close") and ticket_changes.SEEN not in d.meta
    assert any(n.startswith("Will not close the ticket: ") for n in d.meta.get("ticket_notes") or []), d.meta
    approve(athena, d)
    assert posts(fake)[-1]["status"] == "active" and fake.convs[11]["status"] != "closed"
    assert audits(athena, "dispatch.close_skipped") == []


def marker_in(content: str) -> str | None:
    return json.loads(content).get("read_marker")


CLOSING = {"body": "Fixed in 2.4.1, update and it works.", "close_ticket": True}


def chat_turns(athena, monkeypatch, turns: list[Any]) -> None:
    """athena.ask once per turn, on a model that runs outside Athena (Claude Code, Codex): its tool calls come through
    the run bridge, each with its own copy of the run's context, as run_bridge._answer makes them. A turn is
    `async def turn(call)`, where `call(name, arguments)` gives the tool's answer."""
    from athena.brain import RunResult
    from athena.run_bridge import bridge

    pending = list(turns)

    async def run(prompt: str, *, ctx: ToolContext, **_: Any) -> RunResult:
        b = bridge()
        _, _, token = await b.open(athena.toolbox, ctx, None, None)

        async def call(name: str, arguments: dict[str, Any]) -> str:
            got: list[dict[str, Any]] = []

            async def reply(message: dict[str, Any]) -> None:
                got.append(message)

            await b._answer(b._runs[token], {"id": 1, "op": "call", "name": name, "arguments": arguments}, reply)
            assert not got[0]["is_error"], got[0]["content"]
            return got[0]["content"]

        try:
            await pending.pop(0)(call)
        finally:
            await b.close(token)
        return RunResult(text="", stop_reason="end_turn")

    monkeypatch.setattr(athena.brain, "run", run)
    for _ in turns:
        asyncio.run(athena.ask("Close this one out", origin="cli"))


@pytest.mark.parametrize("meanwhile", [True, False])
def test_a_chat_turn_on_a_cli_model_closes_only_from_what_its_get_case_showed(tmp_path, monkeypatch, fake, meanwhile):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    case_id = case_for(athena, "11").id

    async def turn(call):
        await call("get_case", {"case_id": case_id})
        if meanwhile:
            customer_writes(athena, fake, polled=False)
        await call("draft_reply", {"case_id": case_id, **CLOSING})  # no marker: the run's own record

    chat_turns(athena, monkeypatch, [turn])
    d = last_draft(athena)
    stays_open(athena, fake, d, UNSEEN) if meanwhile else closes(athena, fake, d)


@pytest.mark.parametrize("marker", ["passed back", "left out"])
@pytest.mark.parametrize("meanwhile", [True, False])
def test_a_chat_over_two_turns_closes_only_with_the_first_turns_read_marker(tmp_path, monkeypatch, fake, meanwhile, marker):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    case_id = case_for(athena, "11").id
    seen: list[str] = []

    async def first(call):
        seen.append(marker_in(await call("get_case", {"case_id": case_id})))

    async def second(call):
        given = {"read_marker": seen[0]} if marker == "passed back" and seen[0] else {}
        await call("draft_reply", {"case_id": case_id, **CLOSING, **given})

    chat_turns(athena, monkeypatch, [first])
    if meanwhile:
        customer_writes(athena, fake)
    chat_turns(athena, monkeypatch, [second])
    d = last_draft(athena)
    if marker == "left out":  # a new turn is a new run: nothing says what it was shown
        never_closes(athena, fake, d)
    elif meanwhile:
        stays_open(athena, fake, d, UNSEEN)
    else:
        closes(athena, fake, d)


def mcp_calls(athena, monkeypatch, how: str):
    """One tool call over the remote MCP or `athena mcp-serve`, as lou: each call gets a new context."""
    from athena import mcp_server
    from athena.remote_mcp import call_tool

    monkeypatch.setenv("ATHENA_OPERATOR", "lou")

    def call(name: str, arguments: dict[str, Any]) -> str:
        if how == "remote":
            text, error = asyncio.run(call_tool(athena, athena.identity.get("lou"), name, arguments))
        else:
            out = asyncio.run(athena.toolbox.call(name, arguments, mcp_server.context_from_env()))
            text, error = out.content, out.is_error
        assert not error, text
        return text

    return call


@pytest.mark.parametrize("marker", ["passed back", "left out"])
@pytest.mark.parametrize("meanwhile", [True, False])
@pytest.mark.parametrize("how", ["remote", "mcp-serve"])
def test_an_mcp_client_closes_only_with_the_read_marker_of_its_get_case(tmp_path, monkeypatch, fake, how, meanwhile, marker):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    case_id, call = case_for(athena, "11").id, mcp_calls(athena, monkeypatch, how)
    given = marker_in(call("get_case", {"case_id": case_id}))
    if meanwhile:
        customer_writes(athena, fake)
    text = call("draft_reply", {"case_id": case_id, **CLOSING, **({"read_marker": given} if marker == "passed back" and given else {})})
    d = last_draft(athena)
    if marker == "left out":
        assert "Will not close the ticket" in text
        never_closes(athena, fake, d)
    elif meanwhile:
        stays_open(athena, fake, d, UNSEEN)
    else:
        closes(athena, fake, d)


@pytest.mark.parametrize("meanwhile", [True, False])
def test_a_queued_draft_reply_closes_from_what_was_read_when_it_was_queued(tmp_path, monkeypatch, fake, meanwhile):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    case = case_for(athena, "11")
    athena.config.features["product_levels"] = True
    athena.levels.set(case.product_id, "draft_reply", 3, actor="lou")  # the product asks for approval before draft_reply runs
    run = ToolContext(origin="cli", actor="athena (cli)")
    assert not asyncio.run(athena.toolbox.call("get_case", {"case_id": case.id}, run)).is_error
    if meanwhile:
        customer_writes(athena, fake)
    out = asyncio.run(athena.toolbox.call("draft_reply", {"case_id": case.id, **CLOSING}, run))
    assert out.queued_draft, out.content
    action = athena.dispatcher.get(out.queued_draft)
    approve(athena, action)  # the action runs now, after the customer's message is stored
    d = last_draft(athena)
    assert d.kind == "reply" and d.meta["ticket"] == {"close": True}
    stays_open(athena, fake, d, UNSEEN) if meanwhile else closes(athena, fake, d)


@pytest.mark.parametrize("meanwhile", [True, False])
def test_a_resolution_a_reviewer_asks_to_close_uses_what_its_run_read(tmp_path, monkeypatch, fake, meanwhile):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    model_that_drafts(athena, fake, monkeypatch, meanwhile=meanwhile, tool="draft_resolution")
    d = worked(athena, "work_case")
    assert d.kind == "resolution" and not d.meta.get("ticket")
    ticket = asyncio.run(ticket_changes.revise(connector(athena), "resolution", d.meta, {"close_ticket": True}))
    ticked = athena.dispatcher.edit(d.id, body=d.body, editor="lou", ticket=ticket)  # the console's "close" box
    assert ticked.meta["ticket"] == {"close": True} and ticked.meta[ticket_changes.SEEN] == d.meta[ticket_changes.SEEN]
    stays_open(athena, fake, ticked, UNSEEN) if meanwhile else closes(athena, fake, ticked)


@pytest.mark.parametrize("bad", ["another case", "unknown", "malformed"])
def test_a_read_marker_that_isnt_this_cases_gives_no_record(tmp_path, monkeypatch, fake, bad):
    from athena.db import Case

    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    case_for(athena, "11")
    with athena.db.session() as s:
        other = Case(org_id=athena.config.organization_id, title="Another one", kind="customer", status="new",
                         connector=case_for(athena, "11").connector)
        s.add(other)
        s.commit()
        other_id = other.id
    marker = {"another case": read_marker(athena, other_id), "unknown": "rm_" + "a" * 24, "malformed": "rm_bad marker!"}[bad]
    assert marker
    out = draft_reply(athena, close_ticket=True, read_marker=marker)
    assert not out.is_error and "Will not close the ticket" in out.content
    assert ("another case" in out.content) == (bad == "another case")
    never_closes(athena, fake, last_draft(athena))


def long_ticket(athena, fake, count: int = 40, *, answered: bool = False) -> None:
    """`count` customer messages; `answered` puts a teammate's reply after the ten oldest, so the newest 30 are the
    customer's and the older ones were answered."""
    from test_helpdesk_truth_r10 import thread

    for n in range(count - 1):
        thread(fake, 11, "customer", minutes_ago=80 - n)
        if answered and n == 8:
            thread(fake, 11, "message", minutes_ago=80 - n - 0.5)
    poll(athena)


@pytest.mark.parametrize("how", ["work_case", "draft_for"])
def test_a_forty_message_ticket_a_run_works_closes(tmp_path, monkeypatch, fake, how):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    long_ticket(athena, fake, answered=True)
    model_that_drafts(athena, fake, monkeypatch)
    closes(athena, fake, worked(athena, how))  # the record shows the newest 30; the ten older ones were answered, so read


@pytest.mark.parametrize("how", ["work_case", "draft_for"])
def test_a_forty_message_ticket_whose_older_messages_nobody_answered_never_closes(tmp_path, monkeypatch, fake, how):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    long_ticket(athena, fake)
    model_that_drafts(athena, fake, monkeypatch)
    never_closes(athena, fake, worked(athena, how))  # nobody read the ten older ones: the run records nothing


def test_a_forty_message_ticket_closes_when_the_newest_messages_were_shown(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    long_ticket(athena, fake, answered=True)
    case_id = case_for(athena, "11").id
    out = asyncio.run(athena.toolbox.call("get_case", {"case_id": case_id}, ASK))
    shown = json.loads(out.content)
    assert len(shown["messages_newest_first"]) == 30
    kept = athena.db.kv_get(ticket_changes.MARKERS, shown["read_marker"])
    with athena.db.session() as s:
        stored = {m.external_id for m in s.scalars(select(Message).where(Message.case_id == case_id)) if m.external_id}
    assert len(stored) >= 41 and set(kept["seen"]) == stored  # the ten older ones were answered, so they count as read
    closes(athena, fake, (draft_reply(athena, close_ticket=True, read_marker=shown["read_marker"]), last_draft(athena))[1])


def test_messages_the_cut_answer_doesnt_hold_whole_are_not_read(tmp_path, monkeypatch, fake):
    from sqlalchemy import update

    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    long_ticket(athena, fake, count=12)
    case_id = case_for(athena, "11").id
    with athena.db.session() as s:
        s.execute(update(Message).where(Message.case_id == case_id).values(body="x" * 6000))
        s.commit()
    run = ToolContext(origin="cli", actor="athena (cli)")
    out = asyncio.run(athena.toolbox.call("get_case", {"case_id": case_id}, run))
    assert "[truncated" in out.content
    assert not asyncio.run(athena.toolbox.call("draft_reply", {"case_id": case_id, **CLOSING}, run)).is_error
    stays_open(athena, fake, last_draft(athena), UNSEEN)  # the run's record holds only the messages shown whole
    marker = out.content.split('"read_marker": "')[1].split('"')[0]
    kept = athena.db.kv_get(ticket_changes.MARKERS, marker)
    whole = out.content.count('"body": "' + "x" * 6000 + '"')
    assert 0 < whole < 12 and len(kept["seen"]) == whole


def test_an_answer_cut_before_its_newest_message_gives_no_marker(tmp_path, monkeypatch, fake):
    from athena.db import Case

    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    case_id = case_for(athena, "11").id
    with athena.db.session() as s:
        s.get(Case, case_id).summary = "y" * 25000
        s.commit()
    run = ToolContext(origin="cli", actor="athena (cli)")
    out = asyncio.run(athena.toolbox.call("get_case", {"case_id": case_id}, run))
    assert "[truncated" in out.content
    assert not asyncio.run(athena.toolbox.call("draft_reply", {"case_id": case_id, **CLOSING}, run)).is_error
    never_closes(athena, fake, last_draft(athena))  # nor anything in the run's own record
    assert '"read_marker"' not in out.content


def test_a_read_marker_changes_no_approval_hash_and_no_edit_can_set_the_record(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, allow_close_on_send=True)
    assert not draft_reply(athena, close_ticket=True).is_error
    d = last_draft(athena)
    first = read_marker(athena, d.case_id)
    second = read_marker(athena, d.case_id)
    assert first != second and athena.dispatcher.get(d.id).content_hash == d.content_hash  # reading again changes nothing
    assert d.content_hash == content_hash(body=d.body, subject=d.subject, connector=d.connector, destination=d.destination,
                                          action=d.action, ticket=d.meta["ticket"])  # the record isn't hashed
    edited = athena.dispatcher.edit(d.id, body=d.body + " Thanks!", editor="lou")
    assert edited.meta[ticket_changes.SEEN] == d.meta[ticket_changes.SEEN]


# ----- round 5: a tag list with one entry Athena can't read is no list at all ------------------------------------------


UNREADABLE = [["billing", "vip"], [{"id": 1}, {"id": 2, "name": ""}], [{"id": 1, "name": "billing"}, "vip"]]


def unreadable(fake, raw: Any) -> None:
    """What FreeScout answers about conversation 11's tags: `raw` as _embedded.tags, or "contradicts" (no _embedded.tags
    on the conversation, and the per-conversation list says 0 next to the tags it lists)."""
    if raw == "contradicts":
        fake.conv_tags, fake.conv_list = "missing", "contradicts"
    else:
        fake.conv_tags_raw = raw


@pytest.mark.parametrize("raw", [*UNREADABLE, "contradicts"], ids=["strings", "no_name", "one_string", "contradicts"])
def test_a_tag_list_athena_cant_read_whole_is_never_written_over(tmp_path, monkeypatch, fake, raw):
    athena, d = tag_draft(tmp_path, monkeypatch, fake)
    unreadable(fake, raw)
    approve(athena, d)
    assert athena.dispatcher.get(d.id).status == "sent" and fake.puts() == [] and fake.on[11] == ["billing"]
    [failed] = audits(athena, "dispatch.tags_failed")
    assert failed.detail["error"] == "FreeScout didn't say which tags are on the ticket" and not failed.detail.get("unsure")
    assert "The reply was sent; its tags were not changed: FreeScout didn't say which tags are on the ticket." in timeline(athena, d.case_id)


@pytest.mark.parametrize("raw", [UNREADABLE[2], "contradicts"], ids=["one_string", "contradicts"])
def test_a_tag_list_athena_cant_read_after_a_lost_answer_says_the_tags_may_not_have_changed(tmp_path, monkeypatch, fake, raw):
    athena, d = tag_draft(tmp_path, monkeypatch, fake)
    fake.put_lands_then = 502
    conn, real = connector(athena), connector(athena).put_tags

    async def then_unreadable(ref: str, names: list[str]) -> None:
        try:
            await real(ref, names)
        finally:
            unreadable(fake, raw)

    monkeypatch.setattr(conn, "put_tags", then_unreadable)
    approve(athena, d)
    [failed] = audits(athena, "dispatch.tags_failed")
    assert failed.detail["unsure"] is True and failed.detail["error"] == (
        "HTTP 502, and the ticket's tags couldn't be read again (FreeScout didn't say which tags are on the ticket)")
    assert any(n.startswith("The reply was sent; its tags may not have been changed: HTTP 502") for n in timeline(athena, d.case_id))


@pytest.mark.parametrize("answer", [{"page": {"totalElements": 0}}, {"_embedded": {"tags": []}, "page": {"totalElements": 0}}])
def test_a_count_of_zero_with_no_tag_listed_still_means_no_tags(tmp_path, monkeypatch, fake, answer):
    athena = world(tmp_path, monkeypatch, fake, allow_tags_on_send=True)
    conn = connector(athena)

    async def get(url: str, **kw: Any) -> httpx.Response:
        request = httpx.Request("GET", url)
        if url.endswith("/api/tags"):
            return httpx.Response(200, json=answer, request=request)
        return httpx.Response(200, json={"id": 11}, request=request)

    monkeypatch.setattr(conn.http, "get", get)
    assert asyncio.run(conn.conversation_tags("11")) == []
