"""The whole support loop, end to end (plan 009): a ticket comes in, the AI drafts a reply grounded in verified knowledge,
a signed-in person approves it over the same HTTP API the Approvals page uses, and the customer gets it exactly once.
Each piece has its own tests; these prove the chain still holds together, so a change that breaks the product cannot
leave every test green."""

from __future__ import annotations

import asyncio

from argon2 import PasswordHasher
from sqlalchemy import select

from athena.db import AuditEvent, Case, Draft
from athena.identity import CLI
from athena.runtime import Athena
from test_approvals_e2e_r9 import posted_replies, signed_in
from test_freescout_scope_r6 import PW, cases_by_ref, fake, poll, project  # noqa: F401  (fake is a fixture)
from test_helpdesk_truth_r10 import build as build_freescout
from test_helpdesk_truth_r10 import conversation, thread

from conftest import FakeClient, make_config, message_event, response, text_block, tool_block

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
ENGINEER = "sam@example.com"
ANSWER = "Hi Priya, the export needs the Pro plan: Settings, then Billing, then Upgrade. It works right after."


def world(tmp_path, monkeypatch) -> tuple[Athena, str]:
    """Klasio with one verified article, the fake customer channel, and Sam, an Engineer on Klasio who signs in with a
    password (the same one round 9's `signed_in` uses)."""
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    athena = Athena(make_config(tmp_path, features={"accounts": True, "team_scope": True}, products=["Klasio"]),
                    client=FakeClient([]))
    athena.accounts.hasher = FAST  # type: ignore[union-attr]
    user, temp = athena.accounts.create(email=ENGINEER, role="engineer", by=CLI)
    athena.accounts.change_password(user.id, temp, PW)
    klasio = next(p.id for p in athena.products.all() if p.slug == "klasio")
    athena.access.set_user_projects(user.id, [klasio], by=CLI)
    entry = athena.knowledge.add("Exporting quizzes", "Quiz export is a Pro plan feature. Upgrade under Settings > Billing.",
                                 kind="doc", product_id=klasio, status="verified", created_by="test")
    return athena, entry.id


def script_reply(athena: Athena, case_id: str, entry_id: str, body: str = ANSWER) -> FakeClient:
    """The model looks the question up, drafts a reply that cites what it found, and says what it did."""
    athena.brain.provider._client = client = FakeClient([
        response(tool_block("search_knowledge", {"query": "quiz export"}, "t1")),
        response(tool_block("draft_reply", {"case_id": case_id, "body": body, "kind": "reply", "confidence": 0.9,
                                            "evidence": [f"{entry_id}: export is a Pro plan feature"]}, "t2")),
        response(text_block("Answered from the export article; draft waiting for approval.")),
    ])
    return client


def pending_drafts(athena: Athena, case_id: str) -> list[Draft]:
    with athena.db.session() as s:
        return list(s.scalars(select(Draft).where(Draft.case_id == case_id, Draft.status == "pending")))


def trail(athena: Athena, case_id: str) -> list[tuple[str, str | None]]:
    """The case's audit trail, oldest first: (action, the draft it is about)."""
    with athena.db.session() as s:
        rows = s.scalars(select(AuditEvent).where(AuditEvent.case_id == case_id).order_by(AuditEvent.id))
        return [(a.action, (a.detail or {}).get("draft_id")) for a in rows]


def case(athena: Athena, case_id: str) -> Case:
    with athena.db.session() as s:
        return s.get(Case, case_id)


def test_a_ticket_is_drafted_from_knowledge_approved_and_sent_once(tmp_path, monkeypatch):
    athena, entry_id = world(tmp_path, monkeypatch)
    channel = athena.connectors.get("desk")
    case_id = asyncio.run(athena.ingest(message_event("Quiz export does nothing", product="Klasio"))).case_id
    assert case(athena, case_id).status == "new"
    acks = [d.kind for d in channel.sent]
    assert acks in ([], ["ack"])  # the automatic acknowledgment, when the config sends one, is all that went out

    model = script_reply(athena, case_id, entry_id)
    result = asyncio.run(athena.work_case(case_id))
    assert result.stop_reason == "end_turn" and result.tool_calls == 2
    assert entry_id in str(model.requests[1]["messages"][-1]), "the knowledge search handed the model the verified entry"
    [draft] = pending_drafts(athena, case_id)
    assert draft.kind == "reply" and draft.body == ANSWER and draft.revision == 1
    assert any(entry_id in str(e) for e in draft.evidence), "the reply cites the knowledge it rests on"
    assert [d.kind for d in channel.sent] == acks, "nothing reaches the customer before a person approves"

    sam = signed_in(athena, ENGINEER)
    try:
        r = sam.post(f"/api/drafts/{draft.id}/approve", json={"revision": 1, "content_hash": draft.content_hash})
        assert r.status_code == 200, r.text
        replies = [d for d in channel.sent if d.kind == "reply"]
        assert [d.body for d in replies] == [ANSWER]
        assert athena.dispatcher.get(draft.id).status == "sent"
        again = sam.post(f"/api/drafts/{draft.id}/approve", json={"revision": 1, "content_hash": draft.content_hash})
        assert again.status_code in (409, 422), again.text
        assert [d.kind for d in channel.sent] == [*acks, "reply"], "never sent twice"
    finally:
        sam.__exit__(None, None, None)

    # The record says who did what, in order: the case opened, Athena drafted, Sam approved, the reply went out (once).
    steps = trail(athena, case_id)
    assert steps[0] == ("case.created", None), steps
    assert [a for a, d in steps if d == draft.id] == ["draft.created", "draft.approved", "dispatch.sent"], steps

    asyncio.run(athena.ingest(message_event("Upgraded, and it works. One more question though.", key="m2", product="Klasio")))
    after = case(athena, case_id)
    assert after.status not in ("resolved", "closed") and after.needs_attention is True


def test_an_edit_makes_a_new_revision_and_the_old_approval_does_not_apply(tmp_path, monkeypatch):
    athena, entry_id = world(tmp_path, monkeypatch)
    channel = athena.connectors.get("desk")
    case_id = asyncio.run(athena.ingest(message_event("Quiz export does nothing", product="Klasio"))).case_id
    acks = [d.kind for d in channel.sent]
    script_reply(athena, case_id, entry_id)
    asyncio.run(athena.work_case(case_id))
    [first] = pending_drafts(athena, case_id)

    sam = signed_in(athena, ENGINEER)
    try:
        r = sam.post(f"/api/drafts/{first.id}/edit", json={"body": ANSWER + " Thanks for your patience."})
        assert r.status_code == 200, r.text
        [second] = pending_drafts(athena, case_id)
        assert second.id != first.id and second.revision == 2
        assert athena.dispatcher.get(first.id).status == "superseded"
        # Approving what Sam read before the edit applies to nothing: the old draft is gone, the new one is revision 2.
        assert sam.post(f"/api/drafts/{first.id}/approve", json={"revision": 1, "content_hash": first.content_hash}).status_code in (409, 422)
        assert sam.post(f"/api/drafts/{second.id}/approve", json={"revision": 1, "content_hash": second.content_hash}).status_code in (409, 422)
        assert [d.kind for d in channel.sent] == acks
        assert athena.dispatcher.get(second.id).status == "pending"
        r = sam.post(f"/api/drafts/{second.id}/approve", json={"revision": 2, "content_hash": second.content_hash})
        assert r.status_code == 200, r.text
    finally:
        sam.__exit__(None, None, None)
    assert [d.body for d in channel.sent if d.kind == "reply"] == [ANSWER + " Thanks for your patience."]


def test_a_draft_is_not_sent_when_the_team_already_answered_in_the_helpdesk(tmp_path, monkeypatch, fake):  # noqa: F811
    conversation(fake, 11, minutes_ago=90, subject="Quiz export is broken")
    athena = build_freescout(tmp_path, monkeypatch)
    assert poll(athena) == 1
    case_id = cases_by_ref(athena)["11"].id
    entry = athena.knowledge.add("Exporting quizzes", "Quiz export is a Pro plan feature. Upgrade under Settings > Billing.",
                                 kind="doc", product_id=project(athena, "klasio"), status="verified", created_by="test")
    script_reply(athena, case_id, entry.id)
    asyncio.run(athena.work_case(case_id))
    [draft] = pending_drafts(athena, case_id)
    fake.calls.clear()
    thread(fake, 11, "message", minutes_ago=0.2)  # Sam answered in FreeScout a moment ago; no poll since

    sam = signed_in(athena, "sam@example.com")
    try:
        r = sam.post(f"/api/drafts/{draft.id}/approve", json={"revision": 1, "content_hash": draft.content_hash})
        assert r.status_code in (409, 422), r.text
        assert "already answered" in r.json()["detail"]
    finally:
        sam.__exit__(None, None, None)
    assert posted_replies(fake) == []
    assert athena.dispatcher.get(draft.id).status == "superseded"
    assert ("dispatch.skipped_already_answered", draft.id) in trail(athena, case_id)
