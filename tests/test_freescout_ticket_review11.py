"""Issue #178: a reply whose answer was lost is matched against the conversation (helpdesk_send_guard). A thread that was
there before the send, or that Athena already holds, is never taken for it: otherwise a reply that never landed would be
recorded as sent, and the ticket's tags changed and a close recorded after it."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from athena.connectors.freescout import as_html
from athena.db import Case, Message
from test_freescout_send_guard import approve, outbound, posts, world
from test_freescout_status_tags import TaggingFreeScout, draft_reply, fake, last_draft, timeline  # noqa: F401  (fake is a fixture)
from test_helpdesk_truth_r10 import case_for

BODY = "Fixed in 2.4.1, update and it works."  # what draft_reply writes


def lost_reply(athena, fake) -> None:
    """The reply to approve asks to close the ticket and tag it; its send times out and nothing lands."""
    fake.on[11] = ["billing"]
    assert not draft_reply(athena, close_ticket=True, tags_add=["flywp_ready_to_close"]).is_error
    fake.mode = "lost"


def nothing_followed(athena, fake, d) -> None:
    assert outbound(athena, d.id).status == "unknown"
    assert fake.puts() == [] and fake.on[11] == ["billing"]
    assert fake.convs[11]["status"] != "closed"
    assert not [n for n in timeline(athena, case_for(athena, "11").id) if "closed" in n.lower()]


def test_a_lost_reply_isnt_taken_for_the_same_words_already_in_the_conversation(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, guard=True, allow_close_on_send=True, allow_tags_on_send=True)
    ack = athena.dispatcher.create_draft(kind="ack", body=BODY, case_id=case_for(athena, "11").id, thread_key="ack")
    approve(athena, ack)  # Athena's acknowledgment with the same words, a moment ago
    lost_reply(athena, fake)
    d = last_draft(athena)
    with pytest.raises(Exception, match="not confirmed|didn't confirm"):
        approve(athena, d)
    assert len(posts(fake)) == 2
    nothing_followed(athena, fake, d)


def test_a_lost_reply_isnt_taken_for_a_thread_athena_already_holds_on_the_conversation(tmp_path, monkeypatch, fake):
    """The same words land while the send is under way (after the read before it), as a thread Athena has already
    recorded on an earlier case of this conversation."""
    athena = world(tmp_path, monkeypatch, fake, guard=True, allow_close_on_send=True, allow_tags_on_send=True)
    lost_reply(athena, fake)
    d = last_draft(athena)
    real = TaggingFreeScout.__call__

    def landing(self, request):
        if request.method == "POST" and request.url.path.endswith("/threads"):
            tid = self.land(11, as_html(BODY), user=7)
            with athena.db.session() as s:
                old = Case(org_id=athena.config.organization_id, kind="customer", title="Earlier", status="resolved",
                           source="freescout", connector="freescout", thread_ref="11")
                s.add(old)
                s.flush()
                s.add(Message(case_id=old.id, direction="outbound", author="Dana", body="", connector="freescout", external_id=str(tid)))
        return real(self, request)

    monkeypatch.setattr(TaggingFreeScout, "__call__", landing)
    with pytest.raises(Exception, match="not confirmed|didn't confirm"):
        approve(athena, d)
    nothing_followed(athena, fake, d)


def test_a_lost_reply_that_did_land_is_still_found(tmp_path, monkeypatch, fake):
    athena = world(tmp_path, monkeypatch, fake, guard=True, allow_close_on_send=True, allow_tags_on_send=True)
    lost_reply(athena, fake)
    fake.mode = "late"  # it lands; only the answer is lost
    d = last_draft(athena)
    approve(athena, d)
    landed = max(t["id"] for t in fake.convs[11]["threads"])
    assert outbound(athena, d.id).status == "sent" and outbound(athena, d.id).provider_ref == str(landed)
    assert fake.on[11] == ["billing", "flywp_ready_to_close"]
    with athena.db.session() as s:
        assert s.scalars(select(Message).where(Message.external_id == str(landed))).first() is not None
