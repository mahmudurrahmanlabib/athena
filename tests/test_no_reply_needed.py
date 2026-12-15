"""Plan 034 (issue #56): "no reply needed". Athena proposes closing spam and other messages that need no answer; a
person approves (the conversation is closed in FreeScout or Crisp and nothing is sent) or rejects (Athena drafts a reply).

FreeScout's API and Crisp's REST API are faked at the HTTP level; no real helpdesk is called.
"""

from __future__ import annotations

import json
from datetime import UTC, timedelta
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena.closing import close as close_case
from athena.config import ConnectorConfig
from athena.db import AuditEvent, Case, Draft, Message, ScheduledJob, now
from athena.dispatch import DispatchError
from athena.events import InboundEvent
from athena.runtime import Athena
from athena.tooling import ToolContext
from athena.web.app import create_app
from test_freescout_scope_r6 import fake  # noqa: F401  (fixture)

from conftest import FakeClient, make_config, message_event, response, text_block, tool_block

SPAM = "Boost your SEO ranking today! Reply YES for a free audit."
FLAG = {"no_reply_needed": True}


class Recorder:
    """A helpdesk's HTTP API that remembers every call. Reads answer with `read` (nothing new by default); writes answer
    with `status`."""

    def __init__(self, status: int = 200) -> None:
        self.calls: list[httpx.Request] = []
        self.status, self.read_status = status, 200
        self.read: Any = {"error": False, "reason": "ok", "data": []}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if request.method == "GET":
            return httpx.Response(self.read_status, json=self.read)
        if request.method == "PUT":  # FreeScout answers a status change with 204 and no body
            return httpx.Response(204 if self.status == 200 else self.status)
        return httpx.Response(self.status, json={"error": False, "reason": "ok", "data": {}})

    def made(self) -> list[tuple[str, str, Any]]:
        """What was changed in the helpdesk (the live reads before a close are left out)."""
        return [(r.method, r.url.path, json.loads(r.content) if r.content else None) for r in self.calls if r.method != "GET"]

    def reads(self) -> list[str]:
        return [r.url.path for r in self.calls if r.method == "GET"]


def later(seconds: int = 60) -> str:
    return (now() + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def build(tmp_path, *, features: dict[str, bool] | None = None, fail: bool = False) -> tuple[Athena, dict[str, Recorder]]:
    cfg = make_config(tmp_path, features=FLAG if features is None else features, connectors=[
        ConnectorConfig(type="fake", name="desk"),
        ConnectorConfig(type="freescout", name="freescout", url="https://help.example.com", api_key="fs-key", user_id=4),
        ConnectorConfig(type="crisp", name="chat", website_id="web_1", identifier="id", key="k", webhook_secret="s" * 16),
    ])
    cfg.policy.auto_acknowledge = False  # issue #51: spam gets no acknowledgment either
    athena = Athena(cfg, client=FakeClient([]))
    fakes = {"freescout": Recorder(500 if fail else 200), "chat": Recorder(500 if fail else 200)}
    for name, recorder in fakes.items():
        athena.connectors.get(name)._http = httpx.AsyncClient(transport=httpx.MockTransport(recorder))
    return athena, fakes


async def spam_case(athena: Athena, source: str = "freescout", thread: str = "123", key: str = "m1", body: str = SPAM) -> str:
    ev = InboundEvent(event_type="case.message.received", source=source, idempotency_key=key,
                      payload={"thread_ref": thread, "subject": "SEO", "body": body,
                               "customer": {"name": "Seo Seller", "email": "seller@example.com"}})
    return (await athena.ingest(ev)).case_id


async def propose(athena: Athena, case_id: str, category: str = "spam") -> Any:
    return await athena.toolbox.call("propose_no_reply", {"case_id": case_id, "category": category,
                                                          "reason": "An unsolicited SEO pitch; nothing to answer."},
                                     ToolContext(origin="proactive", case_id=case_id))


def proposal(athena: Athena, case_id: str) -> Draft:
    with athena.db.session() as s:
        return s.scalars(select(Draft).where(Draft.case_id == case_id, Draft.kind == "no_reply")
                         .order_by(Draft.created_at.desc())).first()


def case_of(athena: Athena, case_id: str) -> Case:
    with athena.db.session() as s:
        return s.get(Case, case_id)


def audited(athena: Athena, action: str) -> list[AuditEvent]:
    with athena.db.session() as s:
        return list(s.scalars(select(AuditEvent).where(AuditEvent.action == action)))


# ----- the flag --------------------------------------------------------------------------------------------------------


async def test_with_the_flag_off_athena_has_no_way_to_close_without_a_reply(tmp_path):
    athena, _ = build(tmp_path, features={})
    assert "no_reply_needed" not in athena.config.features
    names = {t["name"] for t in athena.toolbox.definitions()}
    assert "propose_no_reply" not in names and "propose_no_reply" not in athena.toolbox.tools
    assert "close_without_reply" not in athena.toolbox.tools
    case_id = await spam_case(athena)
    out = await propose(athena, case_id)
    assert out.is_error and "Unknown tool" in out.content


async def test_the_close_is_never_offered_to_a_model_or_callable_directly(tmp_path):
    athena, fakes = build(tmp_path)
    names = {t["name"] for t in athena.toolbox.definitions()}
    assert "propose_no_reply" in names and "close_without_reply" not in names
    case_id = await spam_case(athena)
    out = await athena.toolbox.call("close_without_reply", {"case_id": case_id}, ToolContext(origin="proactive", case_id=case_id))
    assert out.is_error and "Unknown tool" in out.content
    assert fakes["freescout"].made() == [] and case_of(athena, case_id).status != "closed"


# ----- proposing -------------------------------------------------------------------------------------------------------


async def test_a_proposal_waits_for_a_person_as_its_own_card_and_sends_nothing(tmp_path):
    athena, fakes = build(tmp_path)
    desk = athena.connectors.get("desk")
    case_id = await spam_case(athena)
    out = await propose(athena, case_id)
    assert not out.is_error and "Nothing was sent" in out.content
    d = proposal(athena, case_id)
    assert d.status == "pending" and d.required_level == 3 and d.connector is None
    assert d.meta["no_reply"] == {"category": "spam", "reason": "An unsolicited SEO pitch; nothing to answer."}
    assert d.action == {"tool": "close_without_reply", "input": {"case_id": case_id, "category": "spam",
                                                                  "reason": "An unsolicited SEO pitch; nothing to answer."}}
    assert d.body.startswith("No reply needed: Spam") and "customer is sent nothing" in d.body
    assert any("no_reply" in text for text, _ in desk.notices)  # the team is asked to decide
    assert desk.sent == [] and fakes["freescout"].made() == []  # nothing to the customer, nothing closed
    assert case_of(athena, case_id).status not in ("closed", "resolved")
    assert len(audited(athena, "no_reply.proposed")) == 1


async def test_only_an_open_customer_case_can_be_proposed(tmp_path):
    athena, _ = build(tmp_path)
    case_id = await spam_case(athena)
    out = await athena.toolbox.call("propose_no_reply", {"case_id": case_id, "category": "weather", "reason": "x"},
                                    ToolContext(origin="proactive", case_id=case_id))
    assert out.is_error
    with athena.db.session() as s:
        s.get(Case, case_id).kind = "internal"
    assert "only a customer's conversation" in (await propose(athena, case_id)).content
    with athena.db.session() as s:
        c = s.get(Case, case_id)
        c.kind = "customer"
        close_case(c, actor="helpdesk:test", identity=None)
    assert "nothing to close" in (await propose(athena, case_id)).content
    assert proposal(athena, case_id) is None


async def test_a_policy_that_lets_customer_messages_run_alone_still_waits_for_a_person(tmp_path):
    athena, fakes = build(tmp_path)
    athena.config.policy.human_approval_from = 4
    athena.config.policy.auto_allowed_up_to = 3  # L3 would run on its own
    case_id = await spam_case(athena)
    await propose(athena, case_id)
    d = proposal(athena, case_id)
    assert d.status == "pending" and d.required_level == 4  # the first level this policy holds for a person
    assert fakes["freescout"].made() == [] and case_of(athena, case_id).status != "closed"


async def test_a_policy_that_holds_nothing_for_a_person_gets_no_proposal(tmp_path):
    athena, fakes = build(tmp_path)
    athena.config.policy.human_approval_from = 9
    athena.config.policy.auto_allowed_up_to = 9
    case_id = await spam_case(athena)
    out = await propose(athena, case_id)
    assert out.is_error and proposal(athena, case_id) is None and fakes["freescout"].made() == []


async def test_the_close_refuses_to_run_without_a_persons_approval(tmp_path):
    athena, fakes = build(tmp_path)
    case_id = await spam_case(athena)
    await propose(athena, case_id)
    d = proposal(athena, case_id)
    with pytest.raises(RuntimeError, match="no person approved"):
        await athena.toolbox.execute_approved(d.action, d)
    assert fakes["freescout"].made() == [] and case_of(athena, case_id).status != "closed"


# ----- approving -------------------------------------------------------------------------------------------------------


async def test_approving_closes_the_freescout_conversation_without_writing_to_the_customer(tmp_path):
    athena, fakes = build(tmp_path)
    case_id = await spam_case(athena)
    athena.supervisor.schedule(kind="reminder", case_id=case_id, due_at=now(), dedupe_key="r1", payload={"text": "x"})
    other = athena.dispatcher.create_draft(kind="reply", body="Thanks for reaching out!", case_id=case_id)
    await propose(athena, case_id)
    d = proposal(athena, case_id)
    done = await athena.dispatcher.approve(d.id, "agent", revision=d.revision, content_hash=d.content_hash)
    assert done.status == "sent"
    assert fakes["freescout"].reads() == ["/api/conversations/123"]  # checked live first
    assert fakes["freescout"].made() == [("PUT", "/api/conversations/123", {"byUser": 4, "status": "closed"})]
    case = case_of(athena, case_id)
    assert case.status == "closed" and case.closed_at is not None and case.waiting_since is None
    assert not case.needs_attention and "learning_pending" not in case.meta
    assert case.meta["no_reply"]["category"] == "spam" and case.meta["no_reply"]["by"] == "agent"
    assert case.meta["no_reply"]["closed_in"] == "freescout and Athena"
    with athena.db.session() as s:
        assert s.get(Draft, other.id).status == "superseded"
        assert {j.status for j in s.scalars(select(ScheduledJob).where(ScheduledJob.case_id == case_id))} == {"cancelled"}
        assert s.scalars(select(Message).where(Message.case_id == case_id, Message.direction == "outbound")).all() == []
    [event] = audited(athena, "case.closed_without_reply")
    assert event.actor == "agent" and event.detail["category"] == "spam"


async def test_approving_resolves_the_crisp_chat_without_a_message(tmp_path):
    athena, fakes = build(tmp_path)
    case_id = await spam_case(athena, source="chat", thread="session_abc")
    await propose(athena, case_id, "auto_reply")
    d = proposal(athena, case_id)
    await athena.dispatcher.approve(d.id, "lead", revision=d.revision, content_hash=d.content_hash)
    assert fakes["chat"].reads() == ["/v1/website/web_1/conversation/session_abc/messages"]
    assert fakes["chat"].made() == [("PATCH", "/v1/website/web_1/conversation/session_abc/state", {"state": "resolved"})]
    assert case_of(athena, case_id).status == "closed"


async def test_a_helpdesk_that_refuses_the_close_leaves_everything_open_and_tells_the_team(tmp_path):
    athena, fakes = build(tmp_path, fail=True)
    desk = athena.connectors.get("desk")
    case_id = await spam_case(athena)
    await propose(athena, case_id)
    d = proposal(athena, case_id)
    with pytest.raises(DispatchError):
        await athena.dispatcher.approve(d.id, "agent", revision=d.revision, content_hash=d.content_hash)
    assert len(fakes["freescout"].made()) == 1
    assert case_of(athena, case_id).status != "closed" and proposal(athena, case_id).status == "failed"
    assert any("Delivery failed" in text for text, _ in desk.notices)
    assert audited(athena, "case.closed_without_reply") == []


async def test_a_helpdesk_athena_cannot_close_is_closed_in_athena_and_the_note_says_so(tmp_path):
    athena, _ = build(tmp_path)
    case_id = (await athena.ingest(message_event(SPAM))).case_id  # the fake desk has no close
    await propose(athena, case_id)
    d = proposal(athena, case_id)
    await athena.dispatcher.approve(d.id, "agent", revision=d.revision, content_hash=d.content_hash)
    case = case_of(athena, case_id)
    assert case.status == "closed" and case.meta["no_reply"]["closed_in"] == "Athena only"
    assert athena.connectors.get("desk").sent == []
    with athena.db.session() as s:
        notes = [m.body for m in s.scalars(select(Message).where(Message.case_id == case_id, Message.direction == "internal"))]
    assert any("close the conversation there too" in n for n in notes)


async def test_someone_below_the_level_cannot_approve_the_close(tmp_path):
    athena, fakes = build(tmp_path)
    case_id = await spam_case(athena)
    await propose(athena, case_id)
    d = proposal(athena, case_id)
    with pytest.raises(DispatchError, match="may not approve"):
        await athena.dispatcher.approve(d.id, "junior", revision=d.revision, content_hash=d.content_hash)
    assert proposal(athena, case_id).status == "pending" and fakes["freescout"].made() == []


async def test_the_customer_writing_again_before_approval_sets_the_proposal_aside(tmp_path):
    athena, fakes = build(tmp_path)
    case_id = await spam_case(athena)
    await propose(athena, case_id)
    d = proposal(athena, case_id)
    await spam_case(athena, key="m2", body="Actually, my checkout is broken. Can you help?")
    assert proposal(athena, case_id).status == "superseded"
    with pytest.raises(DispatchError):
        await athena.dispatcher.approve(d.id, "agent", revision=d.revision, content_hash=d.content_hash)
    assert fakes["freescout"].made() == [] and case_of(athena, case_id).status != "closed"


async def test_a_message_the_poll_has_not_handed_over_yet_still_stops_the_close(tmp_path):
    athena, fakes = build(tmp_path)
    case_id = await spam_case(athena)
    await propose(athena, case_id)
    d = proposal(athena, case_id)
    with athena.db.session() as s:  # the customer's new message is recorded, but the draft wasn't set aside
        s.get(Case, case_id).last_inbound_at = now()
    with pytest.raises(DispatchError, match="customer wrote again"):
        await athena.dispatcher.approve(d.id, "agent", revision=d.revision, content_hash=d.content_hash)
    case = case_of(athena, case_id)
    assert fakes["freescout"].made() == [] and case.status != "closed" and case.needs_attention


async def test_a_customer_message_only_the_helpdesk_has_yet_stops_the_close(tmp_path):
    athena, fakes = build(tmp_path)
    case_id = await spam_case(athena)
    await propose(athena, case_id)
    d = proposal(athena, case_id)
    fakes["freescout"].read = {"id": 123, "_embedded": {"threads": [
        {"id": 1, "type": "customer", "createdAt": "2020-01-01T00:00:00Z"},
        {"id": 2, "type": "customer", "createdAt": later()}]}}
    with pytest.raises(DispatchError, match="customer wrote again in FreeScout"):
        await athena.dispatcher.approve(d.id, "agent", revision=d.revision, content_hash=d.content_hash)
    case = case_of(athena, case_id)
    assert fakes["freescout"].made() == [] and case.status != "closed" and case.needs_attention
    assert audited(athena, "case.closed_without_reply") == []


async def test_a_teammate_reply_only_the_helpdesk_has_yet_stops_the_close(tmp_path):
    athena, fakes = build(tmp_path)
    case_id = await spam_case(athena)
    await propose(athena, case_id)
    d = proposal(athena, case_id)
    fakes["freescout"].read = {"id": 123, "_embedded": {"threads": [
        {"id": 1, "type": "customer", "createdAt": "2020-01-01T00:00:00Z"},
        {"id": 2, "type": "message", "state": "published", "createdAt": later(), "createdBy": {"id": 9, "type": "user"}}]}}
    with pytest.raises(DispatchError, match="someone replied in FreeScout"):
        await athena.dispatcher.approve(d.id, "agent", revision=d.revision, content_hash=d.content_hash)
    assert fakes["freescout"].made() == [] and case_of(athena, case_id).status != "closed"


async def test_a_visitor_message_only_crisp_has_yet_stops_the_close(tmp_path):
    athena, fakes = build(tmp_path)
    case_id = await spam_case(athena, source="chat", thread="session_abc")
    await propose(athena, case_id)
    d = proposal(athena, case_id)
    stamp = (now() + timedelta(seconds=60)).replace(tzinfo=UTC).timestamp() * 1000
    fakes["chat"].read = {"error": False, "reason": "ok", "data": [
        {"from": "operator", "type": "note", "content": "looks like spam", "timestamp": stamp},
        {"from": "user", "type": "text", "content": "wait, I do need help", "timestamp": stamp}]}
    with pytest.raises(DispatchError, match="customer wrote again in Crisp"):
        await athena.dispatcher.approve(d.id, "agent", revision=d.revision, content_hash=d.content_hash)
    assert fakes["chat"].made() == [] and case_of(athena, case_id).status != "closed"


async def test_when_the_helpdesk_cannot_be_read_nothing_is_closed(tmp_path):
    athena, fakes = build(tmp_path)
    case_id = await spam_case(athena)
    await propose(athena, case_id)
    d = proposal(athena, case_id)
    fakes["freescout"].read_status = 503
    with pytest.raises(DispatchError, match="couldn't check freescout"):
        await athena.dispatcher.approve(d.id, "agent", revision=d.revision, content_hash=d.content_hash)
    case = case_of(athena, case_id)
    assert fakes["freescout"].made() == [] and case.status != "closed" and case.needs_attention


async def test_a_reply_athena_already_recorded_after_the_proposal_stops_the_close(tmp_path):
    athena, fakes = build(tmp_path)
    case_id = await spam_case(athena)
    await propose(athena, case_id)
    d = proposal(athena, case_id)
    with athena.db.session() as s:  # recorded, but the draft wasn't set aside
        s.get(Case, case_id).last_outbound_at = now() + timedelta(seconds=5)
    with pytest.raises(DispatchError, match="someone replied"):
        await athena.dispatcher.approve(d.id, "agent", revision=d.revision, content_hash=d.content_hash)
    assert fakes["freescout"].made() == [] and case_of(athena, case_id).status != "closed"


async def test_a_teammate_reply_or_a_close_in_the_helpdesk_sets_a_waiting_proposal_aside(tmp_path):
    athena, _ = build(tmp_path)
    case_id = await spam_case(athena)
    await propose(athena, case_id)
    await athena.ingest(InboundEvent(event_type="case.reply.sent", source="freescout", idempotency_key="reply:2",
                                     payload={"thread_ref": "123", "external_message_id": "2", "at": later(5), "by": {}}))
    assert proposal(athena, case_id).status == "superseded"
    other = await spam_case(athena, thread="124", key="m9")
    await propose(athena, other)
    await athena.ingest(InboundEvent(event_type="case.status.changed", source="freescout", idempotency_key="status:124:closed",
                                     payload={"thread_ref": "124", "status": "closed"}))
    assert proposal(athena, other).status == "superseded"


async def test_the_close_is_done_as_the_approvers_own_freescout_user(tmp_path, monkeypatch):
    import athena.helpdesk as helpdesk

    athena, fakes = build(tmp_path)
    monkeypatch.setattr(helpdesk, "freescout_user_id", lambda db, connector, who: "17" if who == "lead" else None)
    case_id = await spam_case(athena)
    await propose(athena, case_id)
    d = proposal(athena, case_id)
    await athena.dispatcher.approve(d.id, "lead", revision=d.revision, content_hash=d.content_hash)
    assert fakes["freescout"].made() == [("PUT", "/api/conversations/123", {"byUser": 17, "status": "closed"})]


async def test_a_product_level_that_would_let_the_close_run_alone_gets_no_proposal(tmp_path):
    athena, fakes = build(tmp_path)
    athena.dispatcher.level_for = lambda kind, product, level: 1
    case_id = await spam_case(athena)
    out = await propose(athena, case_id)
    assert out.is_error and "without a person" in out.content
    assert proposal(athena, case_id).status == "superseded" and fakes["freescout"].made() == []


async def test_a_proposal_cannot_be_edited(tmp_path):
    athena, _ = build(tmp_path)
    case_id = await spam_case(athena)
    await propose(athena, case_id)
    d = proposal(athena, case_id)
    with pytest.raises(DispatchError, match="can't be edited"):
        athena.dispatcher.edit(d.id, body="Thanks, we'll look into it.", editor="agent")
    assert proposal(athena, case_id).id == d.id and proposal(athena, case_id).revision == 1


# ----- rejecting -------------------------------------------------------------------------------------------------------


async def test_rejecting_keeps_the_case_open_and_athena_must_draft_a_reply(tmp_path):
    athena, fakes = build(tmp_path)
    case_id = await spam_case(athena, body="Do you offer refunds?")
    await propose(athena, case_id)
    d = proposal(athena, case_id)
    await athena.dispatcher.reject(d.id, "agent", note="This is a real refund question.")
    case = case_of(athena, case_id)
    assert case.status != "closed" and case.needs_attention and fakes["freescout"].made() == []
    assert len(audited(athena, "draft.rejected")) == 1
    again = await propose(athena, case_id)
    assert again.is_error and "draft_reply" in again.content
    await spam_case(athena, key="m2", body="Unsubscribe me from this list")  # a new message: Athena may judge again
    assert not (await propose(athena, case_id)).is_error


# ----- the model ends a run with it ------------------------------------------------------------------------------------


async def test_a_model_run_can_end_with_a_no_reply_proposal(tmp_path):
    athena, fakes = build(tmp_path)
    case_id = await spam_case(athena)
    athena.brain.provider._client = FakeClient([
        response(tool_block("propose_no_reply", {"case_id": case_id, "category": "marketing",
                                                 "reason": "A cold sales email."}, "t1")),
        response(text_block("Proposed closing it without a reply.")),
    ])
    await athena.work_case(case_id)
    d = proposal(athena, case_id)
    assert d.status == "pending" and d.meta["no_reply"]["category"] == "marketing"
    assert athena.connectors.get("desk").sent == [] and fakes["freescout"].made() == []


# ----- what people see -------------------------------------------------------------------------------------------------


async def test_the_card_says_no_reply_needed_and_what_approving_does(tmp_path, monkeypatch):
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    athena, _ = build(tmp_path)
    case_id = await spam_case(athena)
    await propose(athena, case_id)
    d = proposal(athena, case_id)
    with TestClient(create_app(athena, run_loop=False)) as c:
        page = c.get(f"/drafts/{d.id}", auth=("agent", "agent-token"))
        assert page.status_code == 200
        assert "No reply needed" in page.text and "close without a reply" in page.text
        assert "draft a reply instead" in page.text and "Save as new revision" not in page.text
        rows = c.get("/api/approvals", auth=("agent", "agent-token")).json()
    [row] = [x for x in rows["drafts"] if x["id"] == d.id]
    assert row["title"] == "No reply needed: Spam" and row["kind_words"] == "No reply needed"


# ----- what follows a close -------------------------------------------------------------------------------------------


async def test_a_case_closed_without_a_reply_gets_no_review_invite(tmp_path):
    athena, _ = build(tmp_path, features={**FLAG, "review_prompts": True})
    athena.config.feedback.reviews.invite_url = "https://www.trustpilot.com/evaluate/example.com"
    case_id = await spam_case(athena)
    await propose(athena, case_id)
    d = proposal(athena, case_id)
    await athena.dispatcher.approve(d.id, "agent", revision=d.revision, content_hash=d.content_hash)
    assert await athena.feedback.prompt_reviews(now()) == 0
    [skip] = audited(athena, "review_invite.skipped")
    assert skip.detail["reason"] == "closed without a reply"


async def test_once_the_customer_writes_again_the_case_is_no_longer_treated_as_closed_quietly(tmp_path):
    from athena.no_reply import closed_quietly

    athena, _ = build(tmp_path)
    case_id = await spam_case(athena)
    await propose(athena, case_id)
    d = proposal(athena, case_id)
    await athena.dispatcher.approve(d.id, "agent", revision=d.revision, content_hash=d.content_hash)
    assert closed_quietly(case_of(athena, case_id))
    await spam_case(athena, key="m2", body="Sorry, that was my colleague. I have a real question about billing.")
    case = case_of(athena, case_id)
    assert case.status != "closed" and not closed_quietly(case)  # a later resolve can invite a review again


def test_with_owner_sla_a_waiting_proposal_holds_the_late_acknowledgment(tmp_path, monkeypatch, fake):
    from datetime import timedelta

    from test_owner_sla_r10 import WED, posted, tick, world

    athena, case_id = world(tmp_path, monkeypatch, fake, ack=True, live=True)
    d = athena.dispatcher.create_draft(kind="no_reply", body="No reply needed: Spam", case_id=case_id,
                                       action={"tool": "close_without_reply", "input": {"case_id": case_id}})
    tick(athena, WED + timedelta(minutes=61))
    assert posted(fake) == []  # the spammer isn't told "we got your message"
    with athena.db.session() as s:
        assert s.get(Draft, d.id).status == "pending"
