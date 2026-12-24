"""Plan 025 (a prototype, features.helpdesk_drafts, off): Athena's reply drafts also wait in the FreeScout ticket.

A reply waiting for review is saved as a FreeScout draft written as the ticket's owner (`state: draft`, `user: <their
FreeScout id>`), once per wait of the customer, because FreeScout's API can't change or delete a thread. A failure there
never holds up the draft in Athena. When the owner sends it in FreeScout, the published reply comes in as today: the
Athena draft is set aside and records that it was sent. docs/build/HELPDESK-DRAFTS.md has the design and what is still
unverified.

FreeScout is faked at the HTTP level (test_freescout_scope_r6.FakeFreeScout); nothing here reaches a real FreeScout.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
from sqlalchemy import select

from athena.db import AuditEvent, Case, Draft
from test_freescout_scope_r6 import FakeFreeScout, connect_own_freescout, fake, poll  # noqa: F401  (fake is a fixture)
from test_helpdesk_truth_r10 import build, case_for, conversation, thread


def world(tmp_path, monkeypatch, fake, *, on: bool = True, owner: dict[str, Any] | None = None, connect: bool = True):
    """Conversation 11 in Klasio's mailbox, its customer waiting for an hour, owned in FreeScout by `owner` (Sam, FreeScout
    user 7, who connected his own FreeScout, unless `connect` is False)."""
    athena = build(tmp_path, monkeypatch)
    athena.config.features["helpdesk_drafts"] = on
    if connect:
        connect_own_freescout(athena, "sam", [1])
    conversation(fake, 11, minutes_ago=60)
    if owner is not None:
        fake.convs[11]["assignee"] = owner
    poll(athena)
    return athena


SAM = {"id": 7, "firstName": "Sam", "email": "sam@example.com"}


def draft_reply(athena, body: str = "Hi! Clear the export cache under Settings, then try again.") -> Draft:
    case = case_for(athena, "11")
    d = athena.dispatcher.create_draft(kind="reply", body=body, case_id=case.id)
    return asyncio.run(athena.dispatcher.submit(d))


def thread_posts(fake) -> list[dict[str, Any]]:
    return [json.loads(r.content) for r in fake.calls if r.method == "POST" and r.url.path.endswith("/threads")]


def audits(athena, action: str) -> list[AuditEvent]:
    with athena.db.session() as s:
        return list(s.scalars(select(AuditEvent).where(AuditEvent.action == action)))


def draft(athena, draft_id: str) -> Draft:
    with athena.db.session() as s:
        return s.get(Draft, draft_id)


def test_flag_off_changes_nothing(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, on=False, owner=SAM)
    assert case_for(athena, "11").assignee == "sam"
    d = draft_reply(athena)
    assert thread_posts(fake) == []  # nothing written to FreeScout
    got = draft(athena, d.id)
    assert got.status == "pending" and "helpdesk_draft" not in (got.meta or {})
    assert "helpdesk_draft" not in (case_for(athena, "11").meta or {})
    assert not audits(athena, "draft.saved_in_helpdesk") and not audits(athena, "draft.helpdesk_save_skipped")


def test_a_draft_is_saved_for_the_owner_in_freescout_once_per_wait(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, owner=SAM)
    first = draft_reply(athena, "Line one\nLine two")
    assert thread_posts(fake) == [{"type": "message", "state": "draft", "text": "Line one<br>Line two", "user": 7}]
    assert "status" not in thread_posts(fake)[0]  # the conversation's status stays as it is
    got = draft(athena, first.id)
    assert got.status == "pending"  # still waiting in Athena too: nothing was sent
    assert got.meta["helpdesk_draft"]["thread"] == "9001" and got.meta["helpdesk_draft"]["at"].endswith("Z")
    [saved] = audits(athena, "draft.saved_in_helpdesk")
    assert saved.detail["thread"] == "9001" and saved.detail["owner"] == "sam" and saved.detail["fs_user"] == "7"
    assert "body" not in saved.detail and "text" not in saved.detail
    # A revision for the same wait stays in Athena: the first FreeScout draft can't be changed or deleted.
    second = draft_reply(athena, "A better answer")
    assert len(thread_posts(fake)) == 1
    assert draft(athena, first.id).status == "superseded" and "helpdesk_draft" not in (draft(athena, second.id).meta or {})
    # The team answered, then the customer wrote again: a new wait, so the next draft is saved again.
    thread(fake, 11, "message", minutes_ago=30, user=4, first="Support", email="support@example.com")
    thread(fake, 11, "customer", minutes_ago=10)
    poll(athena)
    draft_reply(athena, "About your second question")
    assert [p["text"] for p in thread_posts(fake)] == ["Line one<br>Line two", "About your second question"]


def test_no_owner_or_no_mapping_means_no_helpdesk_draft(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake)  # nobody owns the ticket
    assert case_for(athena, "11").assignee is None
    d = draft_reply(athena)
    assert thread_posts(fake) == [] and "helpdesk_draft" not in (draft(athena, d.id).meta or {})
    # Tom owns it (FreeScout knows him by email), but Athena doesn't know his FreeScout user.
    fake.convs[11]["assignee"] = {"id": 9, "firstName": "Tom", "email": "tom@example.com"}
    fake.convs[11]["updatedAt"] = fake.stamp()
    poll(athena)
    assert case_for(athena, "11").assignee == "tom"
    d = draft_reply(athena)
    assert thread_posts(fake) == [] and "helpdesk_draft" not in (draft(athena, d.id).meta or {})
    [skipped] = audits(athena, "draft.helpdesk_save_skipped")
    assert skipped.detail["owner"] == "tom" and skipped.detail["draft_id"] == d.id


def test_a_failed_save_does_not_block_the_athena_draft(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, owner=SAM)
    answer = FakeFreeScout.__call__

    def down(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            self.calls.append(request)
            return httpx.Response(503, json={"message": "maintenance"})
        return answer(self, request)

    monkeypatch.setattr(FakeFreeScout, "__call__", down)
    d = draft_reply(athena)
    assert len(thread_posts(fake)) == 1  # it tried once
    got = draft(athena, d.id)
    assert got.status == "pending" and "helpdesk_draft" not in (got.meta or {})  # the draft still waits in Athena
    [failed] = audits(athena, "draft.helpdesk_save_failed")
    assert failed.detail["draft_id"] == d.id and "503" in failed.detail["error"]
    assert "helpdesk_draft" not in (case_for(athena, "11").meta or {})  # the claim is let go
    # FreeScout is back: the next draft for this wait is saved.
    monkeypatch.setattr(FakeFreeScout, "__call__", answer)
    again = draft_reply(athena, "Second try")
    assert draft(athena, again.id).meta["helpdesk_draft"]["thread"] == "9001"
    assert len(audits(athena, "draft.saved_in_helpdesk")) == 1


def test_a_published_reply_closes_the_loop(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, owner=SAM)
    d = draft_reply(athena)
    assert draft(athena, d.id).meta["helpdesk_draft"]["thread"] == "9001"
    # Sam sends the draft from FreeScout: FreeScout publishes the same thread (its id stays 9001).
    thread(fake, 11, "message", minutes_ago=1, user=7, thread_id=9001, first="Sam", email="sam@example.com")
    poll(athena)
    got = draft(athena, d.id)
    assert got.status == "superseded" and got.meta["helpdesk_outcome"] == "sent"
    case = case_for(athena, "11")
    assert case.waiting_since is None and case.last_reply_by == "sam"
    with athena.db.session() as s:  # the reply is recorded without its text, as for any reply made in FreeScout
        assert s.scalar(select(Case.first_response_at).where(Case.id == case.id)) is not None
    [replied] = audits(athena, "case.replied_in_helpdesk")
    assert replied.detail["drafts_set_aside"] == [d.id]


def test_a_reply_repeating_an_internal_list_stays_in_athena(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, owner=SAM)
    case = case_for(athena, "11")
    listed = {"internal_list": [{"knowledge_id": "k1", "title": "Panel fields", "labels": ["Max upload", "Memory limit"]}]}  # ListedFrom.meta()
    d = athena.dispatcher.create_draft(kind="reply", body="Hi! Set these:\n- Max upload\n- Memory limit", case_id=case.id,
                                       meta=listed)
    d = asyncio.run(athena.dispatcher.submit(d))
    # Sent from FreeScout it would skip the warning a reviewer sees in Athena, so it is not saved there.
    assert thread_posts(fake) == [] and "helpdesk_draft" not in (draft(athena, d.id).meta or {})
    assert asyncio.run(athena.dispatcher.save_in_helpdesk(draft(athena, d.id))) is None  # asked again: still skipped
    [skipped] = audits(athena, "draft.helpdesk_save_skipped")  # and audited once
    assert skipped.detail == {"draft_id": d.id, "owner": "sam", "reason": "internal_list"}
    # A plain revision for the same wait is saved as usual.
    draft_reply(athena, "Hi! Clear the export cache under Settings, then try again.")
    assert [p["text"] for p in thread_posts(fake)] == ["Hi! Clear the export cache under Settings, then try again."]


def test_a_reply_repeating_an_internal_note_word_for_word_is_skipped_with_its_own_reason(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, owner=SAM)
    case = case_for(athena, "11")
    quoted = {"internal_quote": [{"knowledge_id": "k1", "title": "Ticket note"}]}  # a person's edit (Dispatcher.edit)
    d = athena.dispatcher.create_draft(kind="reply", body="Hi! The worker restarts by hand.", case_id=case.id, meta=quoted)
    asyncio.run(athena.dispatcher.submit(d))
    assert thread_posts(fake) == []
    [skipped] = audits(athena, "draft.helpdesk_save_skipped")
    assert skipped.detail == {"draft_id": d.id, "owner": "sam", "reason": "internal_quote"}
