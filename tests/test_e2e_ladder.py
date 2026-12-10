"""One ticket, many replies, five levels (sprint task T, issue #113): the whole ladder on one case, over what this
build has. Every external service is a fake: the model is a scripted FakeClient, the helpdesk is the fake channel,
refunds and credential rotation are test tools that only record their call.

Steps whose PR isn't merged yet are marked where they go (Jev triage #100, alone mode #98, the pager #99, the
mark-only close #96), so this test grows with the sprint instead of pretending they exist.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select

from athena.config import ConnectorConfig
from athena.db import Case, Draft
from athena.policy import Level
from athena.runtime import Athena
from athena.tooling import Tool, ToolContext, schema

from conftest import FakeClient, make_config, message_event, response, text_block, tool_block


FAKE_KEY = "_".join(("sk", "live", "fake" + "x" * 20))  # built here so no key-shaped literal is in the source


def run(*steps: tuple[str, dict[str, Any]], said: str = "Done.") -> list[Any]:
    """A scripted model turn: each tool call in order, then a closing line."""
    return [*(response(tool_block(name, args, id=f"tu_{i}")) for i, (name, args) in enumerate(steps)), response(text_block(said))]


def drafts(athena, case_id: str) -> list[Draft]:
    with athena.db.session() as s:
        return list(s.scalars(select(Draft).where(Draft.case_id == case_id).order_by(Draft.created_at)))


@pytest.fixture
def athena(tmp_path):
    cfg = make_config(tmp_path)
    cfg.connectors.append(ConnectorConfig(type="github", name="github", token="fake-github-token", repo="wedevs/flywp"))
    return Athena(cfg, client=FakeClient([]))


async def test_one_ticket_walks_the_ladder_from_l1_to_l5(athena, channel):
    done: list[tuple[str, dict[str, Any]]] = []

    async def refund(i: dict[str, Any], ctx: ToolContext) -> Any:
        done.append(("refund", i))
        return "refunded"

    async def rotate(i: dict[str, Any], ctx: ToolContext) -> Any:
        done.append(("rotate", i))
        return "rotated"

    athena.toolbox.register(Tool("refund_order", "Refund an order (test).", schema({"order": {"type": "string"}}, ["order"]),
                                 refund, Level.PRIVILEGED, "other"))
    athena.toolbox.register(Tool("rotate_credentials", "Rotate leaked credentials (test).", schema({"what": {"type": "string"}},
                                 ["what"]), rotate, Level.RESTRICTED, "other"))

    # Message 1: L2 templated ack, L1 tag and log note, L3 reply (a person approves it).
    case_id = (await athena.ingest(message_event("My checkout is broken since this morning, order #A-1001.",
                                                 thread="T-1", key="m1"))).case_id
    athena.brain._client.script += run(
        ("update_case", {"case_id": case_id, "severity": "sev2", "category": "checkout"}),   # L1 tag
        ("add_note", {"case_id": case_id, "note": "Checkout 500s since 06:00; order A-1001."}),  # L1 log note
        ("draft_reply", {"case_id": case_id, "body": "Sorry about that, we're looking at your checkout now.",
                         "evidence": ["inbound message"], "confidence": 0.8}))                  # L3 reply
    # (Jev triage #100 sorts this message first; alone mode #98 decides who is around.)
    await athena.work_case(case_id)
    ack, reply = drafts(athena, case_id)
    assert ack.kind == "ack" and ack.required_level == Level.TEMPLATED and ack.status == "sent"  # L2 templated ack
    assert reply.required_level == Level.CUSTOMER and reply.status == "pending"
    sent = await athena.dispatcher.approve(reply.id, "agent", revision=reply.revision, content_hash=reply.content_hash)
    assert sent.status == "sent" and channel.sent[-1].body.startswith("Sorry about that")

    # Message 2: L2 issue for engineering and a team notice.
    await athena.ingest(message_event("Still failing, now on every order.", thread="T-1", key="m2"))
    athena.brain._client.script += run(
        ("escalate_to_engineering", {"case_id": case_id, "title": "Checkout 500 on every order", "body": "Since 06:00."}),
        ("notify_team", {"case_id": case_id, "message": "Checkout down for a customer: escalated to engineering."}))
    await athena.work_case(case_id)
    issue = next(d for d in drafts(athena, case_id) if d.kind == "dev_issue")
    assert issue.status == "pending" and issue.connector == "github"  # a person approves it before it is filed
    assert any("escalated to engineering" in t for t, _ in channel.notices)

    # Message 3: L4 refund, queued for a person with L4.
    await athena.ingest(message_event("I was charged twice for A-1001, please refund one.", thread="T-1", key="m3"))
    athena.brain._client.script += run(("refund_order", {"order": "A-1001"}))
    await athena.work_case(case_id)
    refund_draft = next(d for d in drafts(athena, case_id) if d.required_level == Level.PRIVILEGED)
    assert refund_draft.status == "pending" and done == []  # queued, not run
    ran = await athena.dispatcher.approve(refund_draft.id, "lead", revision=refund_draft.revision,
                                         content_hash=refund_draft.content_hash)
    assert ran.status == "sent" and done == [("refund", {"order": "A-1001"})]

    # Message 4: credentials in the thread. Redacted before the model sees it; L5 rotation waits for people.
    await athena.ingest(message_event(f"Here is my Stripe key {FAKE_KEY}, can you check it?",
                                      thread="T-1", key="m4"))
    athena.brain._client.script += run(("rotate_credentials", {"what": "stripe"}))
    await athena.work_case(case_id)
    seen_by_model = str(athena.brain._client.requests[-1]["messages"])
    assert FAKE_KEY not in seen_by_model and "[REDACTED API KEY]" in seen_by_model  # redacted
    rotate_draft = next(d for d in drafts(athena, case_id) if d.required_level == Level.RESTRICTED)
    # (With the pager #99, this pages a person; policy.restricted_reviewers then says how many approve.)
    needed = athena.policy.approvals_required(Level.RESTRICTED)
    approvers = ["cto", "sec"][:needed]
    for who in approvers:
        rotate_draft = await athena.dispatcher.approve(rotate_draft.id, who, revision=rotate_draft.revision,
                                                       content_hash=rotate_draft.content_hash)
    assert rotate_draft.status == "sent" and done[-1] == ("rotate", {"what": "stripe"})

    # The end: Athena resolves with evidence; a person closes (#96 makes "ready to close, a person closes" the only way).
    athena.brain._client.script += run(("resolve_case", {"case_id": case_id, "root_cause": "payment webhook retries",
                                                         "resolution": "fixed retries, refunded the double charge",
                                                         "evidence": ["engineering issue", "refund A-1001"]}))
    await athena.work_case(case_id)
    with athena.db.session() as s:
        case = s.get(Case, case_id)
        assert case.status == "resolved" and case.status != "closed"  # Athena never closes it
