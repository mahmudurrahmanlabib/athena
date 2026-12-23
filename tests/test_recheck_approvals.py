"""Issue #81: checking waiting approvals again, withdrawing the ones that no longer apply, and dismissing a selection.

Nothing in here may send, approve, run an action or change a case's status: every test runs with `deliver` and
`execute_approved` wired to fail loudly (`no_sends`).
"""

from __future__ import annotations

import asyncio
import itertools
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena.closing import close as close_case
from athena.db import Approval, AuditEvent, Case, Draft, Message, now
from athena.dispatch import WITHDRAWN, DispatchError
from athena.recheck import RecheckError
from athena.runtime import Athena
from athena.web.app import create_app
from test_freescout_scope_r6 import fake  # noqa: F401  (a fixture)

from conftest import FakeClient, make_config, message_event


class Sent(AssertionError):
    pass


@pytest.fixture
def no_sends(monkeypatch):
    """Any delivery or approved action from here on fails the test, and is recorded."""
    calls: list[str] = []
    from athena import tools

    from conftest import FakeChannel

    real = FakeChannel.deliver

    async def deliver(self, d):  # noqa: ANN001
        if d.kind == "ack":  # intake acknowledges a new case before the test starts checking anything
            return await real(self, d)
        calls.append(f"deliver {d.kind}")
        raise Sent("a check, dismiss or redraft delivered something")

    async def execute_approved(self, action, draft):  # noqa: ANN001
        calls.append("execute_approved")
        raise Sent("a check, dismiss or redraft ran an approved action")

    monkeypatch.setattr(FakeChannel, "deliver", deliver)
    monkeypatch.setattr(tools.Toolbox, "execute_approved", execute_approved)
    return calls


def build(tmp_path, *, on: bool = False, **recheck: Any) -> Athena:
    a = Athena(make_config(tmp_path, features={"recheck_approvals": True} if on else {}), client=FakeClient([]))
    for k, v in recheck.items():
        setattr(a.config.recheck, k, v)
    a.dispatcher.action_executor = a.toolbox.execute_approved  # the patched one, when no_sends is on
    return a


async def new_case(athena: Athena, thread: str = "t1", key: str = "m1") -> str:
    return (await athena.ingest(message_event(thread=thread, key=key))).case_id


def draft(athena: Athena, case_id: str | None, kind: str = "reply", **kw: Any) -> Draft:
    if kind == "action":
        kw.setdefault("action", {"tool": "restart", "input": {}})
        kw.setdefault("required_level", 4)
    kw.setdefault("thread_key", f"{case_id}:{kind}:{next(_n)}")  # each its own draft, not a new revision of the last
    return athena.dispatcher.create_draft(kind=kind, body=kw.pop("body", f"a {kind}"), case_id=case_id, **kw)


_n = itertools.count()


def later(athena: Athena, model: type, row_id: str, minutes: float = 5) -> None:
    """Move a row a few minutes into the future: it happened after the drafts made so far."""
    with athena.db.session() as s:
        s.get(model, row_id).created_at = now() + timedelta(minutes=minutes)


def set_case(athena: Athena, case_id: str, **values: Any) -> None:
    with athena.db.session() as s:
        c = s.get(Case, case_id)
        if values.get("status") == "closed":  # a person closed it in the helpdesk (only a person closes: closing.py)
            close_case(c, actor="helpdesk:test", identity=None, at=values.pop("closed_at", None))
            values.pop("status")
        for k, v in values.items():
            setattr(c, k, v)


def age(athena: Athena, draft_id: str, hours: float) -> None:
    with athena.db.session() as s:
        s.get(Draft, draft_id).created_at = now() - timedelta(hours=hours)


def earlier_messages(athena: Athena, case_id: str, hours: float) -> None:
    """Move the case's messages back in time: the customer last wrote before an old draft was made."""
    with athena.db.session() as s:
        for m in s.scalars(select(Message).where(Message.case_id == case_id)):
            m.created_at = now() - timedelta(hours=hours)


def get(athena: Athena, draft_id: str) -> Draft:
    with athena.db.session() as s:
        d = s.get(Draft, draft_id)
        s.expunge(d)
        return d


def audits(athena: Athena, action: str) -> list[AuditEvent]:
    with athena.db.session() as s:
        rows = list(s.scalars(select(AuditEvent).where(AuditEvent.action == action).order_by(AuditEvent.created_at)))
        s.expunge_all()
        return rows


def check(athena: Athena, ids: list[str], **kw: Any):
    kw.setdefault("actor", "agent")
    kw.setdefault("via", "test")
    kw.setdefault("scope", None)
    return asyncio.run(athena.recheck.check(ids, **kw))


def withdrawn(athena: Athena, draft_id: str) -> dict[str, Any]:
    d = get(athena, draft_id)
    assert d.status == "superseded", d.status
    return (d.meta or {})[WITHDRAWN]


def case_status(athena: Athena, case_id: str) -> str:
    with athena.db.session() as s:
        return s.get(Case, case_id).status


# ----- the reasons ----------------------------------------------------------------------------------------------------


def test_a_reply_on_a_closed_case_is_withdrawn_with_who_when_and_why_and_is_kept(tmp_path, no_sends):
    athena = build(tmp_path)
    case_id = asyncio.run(new_case(athena))
    d = draft(athena, case_id)
    set_case(athena, case_id, status="closed", closed_at=now())
    result = check(athena, [d.id])
    assert (result.checked, result.withdrawn, result.kept, result.reasons) == (1, 1, 0, {"case_closed": 1})
    record = withdrawn(athena, d.id)
    assert record["by"] == "agent" and record["code"] == "case_closed" and record["reason"] == "the case is closed" and record["at"]
    assert get(athena, d.id).body == "a reply"  # never deleted: still readable
    [row] = audits(athena, "draft.withdrawn")
    assert row.case_id == case_id and row.detail["draft_id"] == d.id and row.detail["code"] == "case_closed"
    with athena.db.session() as s:
        notes = [m.body for m in s.scalars(select(Message).where(Message.case_id == case_id, Message.direction == "internal"))]
    assert any(d.id in n and "Nothing was sent" in n for n in notes)
    assert case_status(athena, case_id) == "closed" and no_sends == []


def test_a_review_invite_on_a_closed_case_is_kept(tmp_path, no_sends):
    athena = build(tmp_path)
    case_id = asyncio.run(new_case(athena))
    d = draft(athena, case_id, "review_invite")
    set_case(athena, case_id, status="closed", closed_at=now())
    result = check(athena, [d.id])
    assert (result.withdrawn, result.kept) == (0, 1) and get(athena, d.id).status == "pending"
    assert athena.recheck.seen([d.id])[d.id]["result"] == "still applies"


def test_on_a_resolved_case_a_reply_is_withdrawn_but_a_followup_or_resolution_is_kept(tmp_path, no_sends):
    athena = build(tmp_path)
    case_id = asyncio.run(new_case(athena))
    reply, followup, resolution = draft(athena, case_id), draft(athena, case_id, "followup"), draft(athena, case_id, "resolution")
    set_case(athena, case_id, status="resolved", resolved_at=now())
    result = check(athena, [reply.id, followup.id, resolution.id])
    assert result.reasons == {"case_resolved": 1} and result.kept == 2
    assert get(athena, followup.id).status == "pending" and get(athena, resolution.id).status == "pending"
    assert case_status(athena, case_id) == "resolved"


def test_an_old_followup_on_a_resolved_case_is_withdrawn_as_past_its_window_and_a_fresh_one_is_kept(tmp_path, no_sends):
    # Issue #86: 282 templated "final check" follow-ups waited for days on resolved cases and were kept.
    athena = build(tmp_path, followup_max_age_hours=48)
    case_id = asyncio.run(new_case(athena))
    old, fresh = draft(athena, case_id, "followup"), draft(athena, case_id, "followup")
    set_case(athena, case_id, status="resolved", resolved_at=now() - timedelta(days=6))
    earlier_messages(athena, case_id, 24 * 7)
    age(athena, old.id, 49)
    result = check(athena, [old.id, fresh.id])
    assert (result.withdrawn, result.kept, result.reasons) == (1, 1, {"followup_window_passed": 1})
    record = withdrawn(athena, old.id)
    assert record["code"] == "followup_window_passed" and record["reason"].startswith("follow-up window passed")
    assert get(athena, fresh.id).status == "pending"
    assert case_status(athena, case_id) == "resolved" and no_sends == []


def test_check_and_redraft_starts_no_run_for_a_followup_past_its_window(tmp_path, no_sends, monkeypatch):
    athena = build(tmp_path)
    case_id = asyncio.run(new_case(athena))
    old = draft(athena, case_id, "followup")
    set_case(athena, case_id, status="resolved", resolved_at=now() - timedelta(days=8))
    earlier_messages(athena, case_id, 24 * 8)
    age(athena, old.id, 24 * 7)
    monkeypatch.setattr(athena, "queue_case", lambda *a: pytest.fail("a follow-up past its window is not redrafted"))
    result = check(athena, [old.id], redraft=True)
    assert result.reasons == {"followup_window_passed": 1} and result.redraft["started"] == 0


def test_an_old_followup_on_a_case_the_customer_reopened_is_redrafted_not_retired(tmp_path, no_sends, monkeypatch):
    athena = build(tmp_path)
    case_id = asyncio.run(new_case(athena))
    old = draft(athena, case_id, "followup")
    earlier_messages(athena, case_id, 24 * 8)
    age(athena, old.id, 24 * 7)
    with athena.db.session() as s:  # recorded without new triage (intake itself supersedes the drafts it rethinks)
        s.add(Message(case_id=case_id, direction="inbound", author="Priya", body="It broke again", created_at=now()))
    set_case(athena, case_id, status="investigating", waiting_since=now())  # the customer reopened it
    asked: list[str] = []
    monkeypatch.setattr(athena, "queue_case", lambda c, p: (asked.append(c), {"queued": True, "with": "the team's AI"})[1])
    result = check(athena, [old.id], redraft=True)
    assert "followup_window_passed" not in result.reasons and result.withdrawn == 1
    assert result.redraft["started"] == 1 and asked == [case_id]


def test_only_a_followup_has_a_window_other_old_drafts_are_not_retired_by_it(tmp_path, no_sends):
    athena = build(tmp_path, followup_max_age_hours=48)
    case_id = asyncio.run(new_case(athena))
    drafts = [draft(athena, case_id, kind) for kind in ("reply", "resolution", "survey", "review_invite")]
    set_case(athena, case_id, status="resolved", resolved_at=now() - timedelta(days=8))
    earlier_messages(athena, case_id, 24 * 8)
    for d in drafts:
        age(athena, d.id, 24 * 7)
    result = check(athena, [d.id for d in drafts])
    assert "followup_window_passed" not in result.reasons
    assert [get(athena, d.id).status for d in drafts][1:] == ["pending"] * 3


def test_the_scheduled_check_withdraws_an_old_followup(tmp_path, no_sends):
    athena = build(tmp_path, on=True, scheduled=True, scheduled_after_hours=1)
    case_id = asyncio.run(new_case(athena))
    old = draft(athena, case_id, "followup")
    set_case(athena, case_id, status="resolved", resolved_at=now() - timedelta(days=6))
    earlier_messages(athena, case_id, 24 * 7)
    age(athena, old.id, 72)
    assert asyncio.run(athena.recheck.tick())["reasons"] == {"followup_window_passed": 1}
    assert withdrawn(athena, old.id)["by"] == "athena" and no_sends == []


def test_a_reply_is_withdrawn_when_the_customer_wrote_after_it(tmp_path, no_sends):
    athena = build(tmp_path)
    case_id = asyncio.run(new_case(athena))
    d = draft(athena, case_id)
    assert check(athena, [d.id]).kept == 1
    with athena.db.session() as s:  # recorded without new triage (intake itself supersedes the drafts it rethinks)
        s.add(Message(case_id=case_id, direction="inbound", author="Priya", body="Any news?", created_at=now() + timedelta(minutes=5)))
    assert check(athena, [d.id]).reasons == {"customer_wrote": 1}


def test_a_reply_is_withdrawn_when_a_teammate_replied_in_the_helpdesk(tmp_path, no_sends):
    athena = build(tmp_path)
    case_id = asyncio.run(new_case(athena))
    d = draft(athena, case_id)
    with athena.db.session() as s:
        s.add(Message(case_id=case_id, direction="outbound", author="Rana", body="", external_id="fs-thread-9",
                      created_at=now() + timedelta(minutes=5)))
    assert check(athena, [d.id]).reasons == {"teammate_replied": 1}


def test_an_action_with_only_a_newer_internal_note_is_kept(tmp_path, no_sends):
    athena = build(tmp_path)
    case_id = asyncio.run(new_case(athena))
    d = draft(athena, case_id, "action")
    with athena.db.session() as s:
        s.add(Message(case_id=case_id, direction="internal", author="lead", body="looked at the logs",
                      created_at=now() + timedelta(minutes=5)))
    result = check(athena, [d.id])
    assert (result.withdrawn, result.kept) == (0, 1) and get(athena, d.id).status == "pending"


def test_an_action_is_withdrawn_after_a_newer_draft_or_a_status_change(tmp_path, no_sends):
    athena = build(tmp_path)
    case_id = asyncio.run(new_case(athena))
    a1 = draft(athena, case_id, "action")
    later(athena, Draft, draft(athena, case_id, "info_request").id)  # another kind of draft leaves the action alone
    later(athena, Draft, draft(athena, case_id, "action", action={"tool": "refund", "input": {}}).id)  # so does another action
    assert check(athena, [a1.id]).reasons == {} and get(athena, a1.id).status == "pending"
    later(athena, Draft, draft(athena, case_id, "action").id)  # a newer proposal of the same action replaces it
    assert check(athena, [a1.id]).reasons == {"newer_draft": 1}

    other = asyncio.run(new_case(athena, thread="t2", key="n1"))
    a2 = draft(athena, other, "action")
    assert get(athena, a2.id).meta["case_status"] == case_status(athena, other)
    set_case(athena, other, status="awaiting_customer")
    assert check(athena, [a2.id]).reasons == {"status_changed": 1}
    assert case_status(athena, other) == "awaiting_customer" and no_sends == []


def test_a_draft_with_no_case_is_kept_and_counted(tmp_path, no_sends):
    athena = build(tmp_path)
    d = draft(athena, None, "notice", required_level=2)
    result = check(athena, [d.id, "nope"])
    assert (result.checked, result.kept, result.no_case, result.not_found) == (1, 1, 1, 1)
    assert get(athena, d.id).status == "pending"


def live(channel, state=None, *, error: Exception | None = None, sleep: float = 0):
    async def live_state(ref: str) -> dict[str, Any]:
        if sleep:
            await asyncio.sleep(sleep)
        if error:
            raise error
        return state

    channel.live_state = live_state


@pytest.mark.parametrize(("state", "code"), [
    ({"gone": True}, "gone"), ({"merged": True, "status": "closed"}, "merged"), ({"status": "spam"}, "spam"),
    ({"status": "closed"}, "closed_in_helpdesk"),
    ({"status": "active", "turns": [{"id": "x", "who": "customer", "at": "2099-01-01T00:00:00Z"}]}, "customer_wrote"),
    ({"status": "active", "turns": [{"id": "x", "who": "team", "at": "2099-01-01T00:00:00Z"}]}, "teammate_replied"),
])
def test_the_live_helpdesk_conversation_withdraws_a_draft(tmp_path, no_sends, state, code):
    athena = build(tmp_path)
    case_id = asyncio.run(new_case(athena))
    d = draft(athena, case_id)
    live(athena.connectors.get("desk"), state)
    assert check(athena, [d.id]).reasons == {code: 1}
    assert case_status(athena, case_id) != "closed"  # the helpdesk's status is never copied onto the case here


def test_a_live_read_that_fails_or_times_out_keeps_the_draft_and_is_counted(tmp_path, no_sends):
    athena = build(tmp_path, live_read_timeout_seconds=1)
    case_id = asyncio.run(new_case(athena))
    d = draft(athena, case_id)
    channel = athena.connectors.get("desk")
    live(channel, error=RuntimeError("502 from the helpdesk"))
    r1 = check(athena, [d.id])
    live(channel, {"gone": True}, sleep=3)
    r2 = check(athena, [d.id])
    for r in (r1, r2):
        assert (r.withdrawn, r.kept, r.unread) == (0, 1, 1)
    assert get(athena, d.id).status == "pending"
    assert athena.recheck.seen([d.id])[d.id]["result"] == "not read in the helpdesk"


def test_our_own_post_in_the_helpdesk_is_not_a_teammate_reply(tmp_path, no_sends):
    athena = build(tmp_path)
    athena.config.policy.auto_acknowledge = True
    case_id = asyncio.run(new_case(athena))
    d = draft(athena, case_id)
    from athena.db import Outbound

    with athena.db.session() as s:
        ack = s.scalars(select(Draft).where(Draft.case_id == case_id, Draft.kind == "ack")).first()
        ref = s.scalars(select(Outbound.provider_ref).where(Outbound.draft_id == ack.id)).first()
    live(athena.connectors.get("desk"), {"status": "active", "turns": [{"id": ref, "who": "team", "at": "2099-01-01T00:00:00Z"}]})
    assert check(athena, [d.id]).kept == 1


def test_a_draft_already_decided_or_changed_is_left_as_it_is(tmp_path, no_sends):
    athena = build(tmp_path)
    case_id = asyncio.run(new_case(athena))
    d = draft(athena, case_id)
    set_case(athena, case_id, status="closed")
    athena.dispatcher.edit(d.id, body="v2", editor="agent")  # replaced: the old revision is no longer waiting
    result = check(athena, [d.id])
    assert (result.not_waiting, result.withdrawn) == (1, 0)
    assert athena.dispatcher.withdraw(d.id, actor="x", code="t", reason="t", via="t", revision=1) is None


def test_a_withdrawn_draft_cannot_be_approved_and_a_stale_revision_is_never_withdrawn(tmp_path, no_sends):
    athena = build(tmp_path)
    case_id = asyncio.run(new_case(athena))
    d = draft(athena, case_id)
    assert athena.dispatcher.withdraw(d.id, actor="x", code="t", reason="t", via="t", revision=d.revision + 1) is None
    assert get(athena, d.id).status == "pending"
    set_case(athena, case_id, status="closed")
    check(athena, [d.id])
    with pytest.raises(DispatchError):
        asyncio.run(athena.dispatcher.approve(d.id, "agent", revision=d.revision, content_hash=d.content_hash))
    assert get(athena, d.id).status == "superseded" and no_sends == []
    with athena.db.session() as s:
        assert not s.scalars(select(Approval).where(Approval.draft_id == d.id)).all()


def test_approve_and_check_at_the_same_moment_never_both_win(tmp_path, monkeypatch):
    """The check read the draft as pending; someone approves it before the check writes. The check must leave it."""
    athena = build(tmp_path)
    case_id = asyncio.run(new_case(athena))
    d = draft(athena, case_id, "info_request", required_level=3)
    set_case(athena, case_id, status="closed")
    real = athena.recheck._read_live

    async def approve_meanwhile(items):
        set_case(athena, case_id, status="investigating")
        await athena.dispatcher.approve(d.id, "agent", revision=d.revision, content_hash=d.content_hash)
        await real(items)

    monkeypatch.setattr(athena.recheck, "_read_live", approve_meanwhile)
    result = check(athena, [d.id])
    assert (result.withdrawn, result.changed) == (0, 1)
    assert get(athena, d.id).status == "sent" and WITHDRAWN not in (get(athena, d.id).meta or {})


# ----- dismiss --------------------------------------------------------------------------------------------------------


def marker(athena: Athena, case_id: str) -> bool:
    with athena.db.session() as s:
        return bool((s.get(Case, case_id).meta or {}).get("awaiting_approval"))


def draft_waiting(athena: Athena, case_id: str) -> bool:
    from athena.inbox_stats import open_cases

    rows, _ = open_cases(athena, athena.identity.get("agent"), limit=500)
    return next(r["draft_waiting"] for r in rows if r["id"] == case_id)


def test_dismissing_the_only_waiting_draft_clears_draft_waiting_on_its_case(tmp_path, no_sends):
    athena = build(tmp_path)
    case_id = asyncio.run(new_case(athena))
    set_case(athena, case_id, status="investigating")
    d = draft(athena, case_id)
    assert marker(athena, case_id) and draft_waiting(athena, case_id)
    with athena.db.session() as s:
        before = s.get(Case, case_id)
        before = (before.status, before.needs_attention, {k: v for k, v in (before.meta or {}).items() if k != "awaiting_approval"})
    athena.recheck.dismiss([d.id], actor="agent", reason="old", via="test")
    assert not marker(athena, case_id) and not draft_waiting(athena, case_id)
    with athena.db.session() as s:
        c = s.get(Case, case_id)
        assert (c.status, c.needs_attention, c.meta) == before  # nothing else on the case changes


def test_withdrawing_one_of_two_waiting_drafts_keeps_draft_waiting(tmp_path, no_sends):
    athena = build(tmp_path)
    case_id = asyncio.run(new_case(athena))
    set_case(athena, case_id, status="investigating")
    a, _b = draft(athena, case_id), draft(athena, case_id, "info_request")
    athena.recheck.dismiss([a.id], actor="agent", reason="old", via="test")
    assert marker(athena, case_id) and draft_waiting(athena, case_id)


def test_an_internal_draft_left_waiting_does_not_keep_draft_waiting(tmp_path, no_sends):
    athena = build(tmp_path)
    case_id = asyncio.run(new_case(athena))
    set_case(athena, case_id, status="investigating")
    d = draft(athena, case_id)
    draft(athena, case_id, "dev_issue")
    athena.recheck.dismiss([d.id], actor="agent", reason="old", via="test")
    assert not marker(athena, case_id)


def test_resolving_with_the_flag_on_clears_draft_waiting_but_a_kept_resolution_holds_it(tmp_path, no_sends):
    from athena.recheck import withdraw_on_step

    athena = build(tmp_path, on=True)
    one, two = asyncio.run(new_case(athena, "a", "a1")), asyncio.run(new_case(athena, "b", "b1"))
    for c in (one, two):
        set_case(athena, c, status="investigating")
    draft(athena, one)
    draft(athena, two), draft(athena, two, "resolution")
    for c in (one, two):
        with athena.db.session() as s:
            withdraw_on_step(athena.dispatcher, s, c, "resolve", "athena")
    assert not marker(athena, one) and marker(athena, two)


def test_after_check_and_redraft_the_next_run_is_not_told_a_draft_is_waiting(tmp_path, no_sends, monkeypatch):
    athena = build(tmp_path)
    case_id = asyncio.run(new_case(athena))
    set_case(athena, case_id, waiting_since=now(), status="investigating")
    d = draft(athena, case_id)
    with athena.db.session() as s:
        s.add(Message(case_id=case_id, direction="inbound", author="customer", body="any news?", external_id="fs-new",
                      created_at=now() + timedelta(minutes=5)))
    seen: list[tuple[str, bool]] = []

    def case_task(cid: str, reason: str, **kw: Any) -> str:
        seen.append((reason, marker(athena, cid)))
        return "task"

    async def no_run(*a: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(athena, "_case_task", case_task)
    monkeypatch.setattr(athena, "_guarded_run", no_run)
    monkeypatch.setattr(athena, "draft_ai", lambda person: (None, None, "the team's AI"))

    async def go():
        r = await athena.recheck.check([d.id], actor="agent", via="test", scope=None, redraft=True)
        for _ in range(20):
            await asyncio.sleep(0.01)
        await athena.work_case(case_id)
        return r

    result = asyncio.run(go())
    assert result.reasons == {"customer_wrote": 1} and result.redraft["started"] == 1
    assert len(seen) == 2 and not any(waiting for _, waiting in seen)  # the redraft run's snapshot shows no waiting draft
    assert "already waiting" not in seen[1][0]  # the next run on the case


def test_dismiss_needs_a_reviewer_and_a_reason_and_never_flags_the_case(tmp_path, no_sends):
    athena = build(tmp_path)
    case_id = asyncio.run(new_case(athena))
    set_case(athena, case_id, needs_attention=False)
    a, b = draft(athena, case_id), draft(athena, case_id, "followup")
    with pytest.raises(RecheckError):
        athena.recheck.dismiss([a.id], actor="stranger", reason="old", via="test")
    with pytest.raises(RecheckError, match="why"):
        athena.recheck.dismiss([a.id], actor="agent", reason="   ", via="test")
    result = athena.recheck.dismiss([a.id, b.id, a.id], actor="agent", reason="answered by phone", via="test")
    assert (result.withdrawn, result.reasons) == (2, {"dismissed": 2})
    for x in (a, b):
        record = withdrawn(athena, x.id)
        assert record["dismissed"] is True and record["by"] == "agent" and record["reason"] == "answered by phone"
    assert len(audits(athena, "draft.dismissed")) == 2
    with athena.db.session() as s:
        assert s.get(Case, case_id).needs_attention is False
        assert not s.scalars(select(Approval).where(Approval.draft_id.in_((a.id, b.id)))).all()
    assert no_sends == []


# ----- check and redraft --------------------------------------------------------------------------------------------


def test_check_and_redraft_asks_once_per_case_within_the_budget_and_says_who_got_nothing(tmp_path, no_sends, monkeypatch):
    athena = build(tmp_path, redrafts_per_hour=2)
    cases = [asyncio.run(new_case(athena, thread=f"t{i}", key=f"k{i}")) for i in range(4)]
    for c in cases:
        set_case(athena, c, waiting_since=now(), status="investigating")
    drafts = [draft(athena, c) for c in cases] + [draft(athena, cases[0], "info_request")]
    asked: list[str] = []

    def queue_case(case_id: str, person: str) -> dict[str, Any]:
        asked.append(case_id)
        return {"queued": True, "with": "the team's AI"}

    monkeypatch.setattr(athena, "queue_case", queue_case)
    for c in cases:
        with athena.db.session() as s:
            s.add(Message(case_id=c, direction="inbound", author="customer", body="any news?", external_id=f"fs-{c}",
                          created_at=now() + timedelta(minutes=5)))
    result = check(athena, [d.id for d in drafts], redraft=True)
    assert result.withdrawn == 5
    assert asked == cases[:2], "one per case, two this hour"
    assert result.redraft["started"] == 2 and result.redraft["over_budget"] == 2
    assert "limit for this hour (2)" in result.redraft["reasons"][0]
    assert len(audits(athena, "draft.redraft_requested")) == 2 and no_sends == []
    again = check(athena, [], redraft=True)
    assert again.redraft["started"] == 0 and asked == cases[:2]


def test_redraft_skips_a_case_that_no_longer_waits_and_counts_one_already_running(tmp_path, no_sends, monkeypatch):
    athena = build(tmp_path)
    waiting = asyncio.run(new_case(athena, thread="a", key="a1"))
    closed = asyncio.run(new_case(athena, thread="b", key="b1"))
    set_case(athena, waiting, waiting_since=now(), status="investigating")
    set_case(athena, closed, waiting_since=now(), status="closed")
    monkeypatch.setattr(athena, "queue_case", lambda c, p: {"queued": False, "reason": "Athena is already working this case."})
    out = asyncio.run(athena.recheck.redraft([waiting, closed], actor="agent", via="test"))
    assert (out["already_running"], out["not_waiting"], out["started"]) == (1, 1, 0)


def test_two_redrafts_at_once_start_one_run_for_a_case(tmp_path, no_sends, monkeypatch):
    athena = build(tmp_path)
    case_id = asyncio.run(new_case(athena))
    set_case(athena, case_id, waiting_since=now(), status="investigating")
    started: list[str] = []
    gate = asyncio.Event()

    async def draft_for(case_id: str, person: str | None = None) -> None:
        started.append(case_id)
        await gate.wait()

    monkeypatch.setattr(athena, "draft_for", draft_for)
    monkeypatch.setattr(athena, "draft_ai", lambda person: (None, None, "the team's AI"))

    async def both():
        r = await asyncio.gather(athena.recheck.redraft([case_id], actor="agent", via="a"),
                                 athena.recheck.redraft([case_id], actor="lead", via="b"))
        await asyncio.sleep(0)
        gate.set()
        await asyncio.sleep(0.05)
        return r

    one, two = asyncio.run(both())
    assert one["started"] + two["started"] == 1 and one["already_running"] + two["already_running"] == 1
    assert started == [case_id]


@pytest.mark.parametrize("state", [{"gone": True}, {"merged": True}, {"status": "spam"}, {"status": "closed"},
                                   {"status": "active", "turns": [{"id": "x", "who": "team", "at": "2099-01-01T00:00:00Z"}]}])
def test_check_and_redraft_starts_no_run_when_the_helpdesk_says_the_customer_no_longer_waits(tmp_path, no_sends, monkeypatch, state):
    athena = build(tmp_path)
    case_id = asyncio.run(new_case(athena))
    set_case(athena, case_id, waiting_since=now(), status="investigating")  # Athena's own row still says waiting
    d = draft(athena, case_id)
    live(athena.connectors.get("desk"), state)
    monkeypatch.setattr(athena, "queue_case", lambda *a: pytest.fail("no run for a conversation that ended or was answered"))
    result = check(athena, [d.id], redraft=True)
    assert result.withdrawn == 1
    assert (result.redraft["started"], result.redraft["not_waiting"]) == (0, 1)
    assert athena.recheck._stamps() == []  # no budget spent
    assert audits(athena, "draft.redraft_requested") == []


def test_check_and_redraft_still_asks_for_a_new_draft_when_the_customer_wrote_in_the_helpdesk(tmp_path, no_sends, monkeypatch):
    athena = build(tmp_path)
    case_id = asyncio.run(new_case(athena))
    set_case(athena, case_id, waiting_since=now(), status="investigating")
    d = draft(athena, case_id)
    live(athena.connectors.get("desk"), {"status": "active", "turns": [{"id": "x", "who": "customer", "at": "2099-01-01T00:00:00Z"}]})
    asked: list[str] = []
    monkeypatch.setattr(athena, "queue_case", lambda c, p: (asked.append(c), {"queued": True, "with": "the team's AI"})[1])
    assert check(athena, [d.id], redraft=True).redraft["started"] == 1 and asked == [case_id]


# ----- the flag ------------------------------------------------------------------------------------------------------


def test_with_the_flag_off_resolving_closing_and_the_schedule_withdraw_nothing(tmp_path, no_sends):
    athena = build(tmp_path, scheduled=True, scheduled_after_hours=0)
    case_id = asyncio.run(new_case(athena))
    reply = draft(athena, case_id)
    action = draft(athena, case_id, "action")
    age(athena, action.id, 48)
    athena.supervisor.resolve(case_id, root_cause="x", resolution="y", evidence=["customer confirmed"], actor="agent")
    assert get(athena, reply.id).status == "pending" and get(athena, action.id).status == "pending"
    assert asyncio.run(athena.recheck.tick()) is None
    assert not audits(athena, "draft.withdrawn") and not audits(athena, "approval.refused_stale")


def test_with_the_flag_off_an_old_action_is_approved_as_before(tmp_path):
    athena = build(tmp_path)
    ran: list[Any] = []

    async def executor(action, d):  # noqa: ANN001
        ran.append(action)
        return "ok"

    athena.dispatcher.action_executor = executor
    case_id = asyncio.run(new_case(athena))
    d = draft(athena, case_id, "action")
    age(athena, d.id, 48)
    out = asyncio.run(athena.dispatcher.approve(d.id, "lead", revision=d.revision, content_hash=d.content_hash))
    assert out.status == "sent" and len(ran) == 1


def test_with_the_flag_on_resolving_withdraws_a_reply_but_keeps_the_followup_and_closing_keeps_a_review_invite(tmp_path, no_sends):
    athena = build(tmp_path, on=True)
    case_id = asyncio.run(new_case(athena))
    reply, followup, invite, issue = (draft(athena, case_id), draft(athena, case_id, "followup"),
                                      draft(athena, case_id, "review_invite"), draft(athena, case_id, "dev_issue", required_level=2))
    athena.supervisor.resolve(case_id, root_cause="x", resolution="y", evidence=["customer confirmed"], actor="lead")
    assert withdrawn(athena, reply.id)["code"] == "case_resolved" and withdrawn(athena, reply.id)["by"] == "lead"
    assert [get(athena, x.id).status for x in (followup, invite, issue)] == ["pending"] * 3
    assert case_status(athena, case_id) == "resolved"

    with athena.db.session() as s:  # the second follow-up went out; nobody answered: marked ready, a person closes
        c = s.get(Case, case_id)
        c.last_inbound_at = now() - timedelta(days=9)
    athena.supervisor.schedule(kind="mark_ready", case_id=case_id, due_at=now() - timedelta(minutes=1), dedupe_key="ac")
    asyncio.run(athena.supervisor.tick())
    assert case_status(athena, case_id) == "resolved"
    from athena.closing import close_by_person

    asyncio.run(close_by_person(athena, case_id, "lead", via="test"))
    assert case_status(athena, case_id) == "closed"
    assert withdrawn(athena, followup.id)["code"] == "case_closed" and withdrawn(athena, followup.id)["by"] == "lead"
    assert get(athena, invite.id).status == "pending" and get(athena, issue.id).status == "pending"
    assert len(audits(athena, "draft.withdrawn")) == 2 and no_sends == []


def test_with_the_flag_on_an_old_action_is_refused_on_approval_and_stays_pending(tmp_path, no_sends):
    athena = build(tmp_path, on=True)
    case_id = asyncio.run(new_case(athena))
    d = draft(athena, case_id, "action")
    age(athena, d.id, 25)
    with pytest.raises(DispatchError, match="out of date"):
        asyncio.run(athena.dispatcher.approve(d.id, "lead", revision=d.revision, content_hash=d.content_hash))
    assert get(athena, d.id).status == "pending" and no_sends == []
    with athena.db.session() as s:
        assert not s.scalars(select(Approval).where(Approval.draft_id == d.id)).all()
    assert len(audits(athena, "approval.refused_stale")) == 1
    # editing doesn't make it fresh
    d2 = athena.dispatcher.edit(d.id, body="restart again", editor="lead")
    with pytest.raises(DispatchError):
        asyncio.run(athena.dispatcher.approve(d2.id, "lead", revision=d2.revision, content_hash=d2.content_hash))
    assert get(athena, d2.id).status == "pending"


def test_with_the_flag_on_a_fresh_action_still_runs_on_approval(tmp_path):
    athena = build(tmp_path, on=True)
    ran: list[Any] = []

    async def executor(action, d):  # noqa: ANN001
        ran.append(action)
        return "ok"

    athena.dispatcher.action_executor = executor
    case_id = asyncio.run(new_case(athena))
    d = draft(athena, case_id, "action")
    age(athena, d.id, 2)
    assert asyncio.run(athena.dispatcher.approve(d.id, "lead", revision=d.revision, content_hash=d.content_hash)).status == "sent" and len(ran) == 1


def test_with_the_flag_on_a_draft_refused_because_its_case_closed_is_withdrawn(tmp_path, monkeypatch):
    for on in (False, True):
        athena = build(tmp_path / str(on), on=on)
        case_id = asyncio.run(new_case(athena))
        d = draft(athena, case_id, "info_request", required_level=3)
        real = athena.dispatcher.execute

        async def close_then_execute(draft_id: str, *a: Any, athena=athena, case_id=case_id, real=real, **kw: Any):
            set_case(athena, case_id, status="closed")
            return await real(draft_id, *a, **kw)

        monkeypatch.setattr(athena.dispatcher, "execute", close_then_execute)
        with pytest.raises(DispatchError, match="closed"):
            asyncio.run(athena.dispatcher.approve(d.id, "agent", revision=d.revision, content_hash=d.content_hash))
        after = get(athena, d.id)
        if on:
            assert after.status == "superseded" and after.meta[WITHDRAWN]["code"] == "case_closed"
            assert not marker(athena, case_id)
        else:
            assert after.status == "approved" and marker(athena, case_id)  # flag off: as before
        assert athena.connectors.get("desk").sent == [x for x in athena.connectors.get("desk").sent if x.kind == "ack"]


def test_the_scheduled_check_runs_check_only_in_batches(tmp_path, no_sends, monkeypatch):
    athena = build(tmp_path, on=True, scheduled=True, scheduled_after_hours=1, scheduled_batch=2)
    case_id = asyncio.run(new_case(athena))
    drafts = [draft(athena, case_id, "info_request") for _ in range(3)]
    for i, d in enumerate(drafts):
        age(athena, d.id, 5 + i)
    fresh = draft(athena, case_id, "info_request")
    set_case(athena, case_id, status="closed")
    monkeypatch.setattr(athena, "queue_case", lambda *a: pytest.fail("the schedule never redrafts"))
    first = asyncio.run(athena.recheck.tick())
    assert first["checked"] == 2 and asyncio.run(athena.recheck.tick()) is None  # not due again yet
    athena.db.kv_set("recheck", "last_run", (now() - timedelta(hours=2)).isoformat())
    assert asyncio.run(athena.recheck.tick())["checked"] == 1
    assert [get(athena, d.id).status for d in drafts] == ["superseded"] * 3
    assert get(athena, fresh.id).status == "pending"  # too new for the schedule
    assert {withdrawn(athena, d.id)["by"] for d in drafts} == {"athena"} and no_sends == []


def test_the_scheduled_check_gives_drafts_made_in_the_same_instant_each_their_turn(tmp_path, no_sends):
    athena = build(tmp_path, on=True, scheduled=True, scheduled_after_hours=1, scheduled_batch=1)
    case_id = asyncio.run(new_case(athena))
    tied = [draft(athena, case_id, "info_request") for _ in range(2)]
    newer = draft(athena, case_id, "info_request")
    same = now() - timedelta(hours=5)
    with athena.db.session() as s:
        for d in tied:
            s.get(Draft, d.id).created_at = same
        s.get(Draft, newer.id).created_at = same + timedelta(hours=1)
    set_case(athena, case_id, status="closed")
    for _ in range(2):
        assert asyncio.run(athena.recheck.tick())["withdrawn"] == 1
        athena.db.kv_set("recheck", "last_run", (now() - timedelta(hours=2)).isoformat())
    assert [get(athena, d.id).status for d in (*tied, newer)] == ["superseded", "superseded", "pending"]  # in order, none skipped


# ----- HTTP and MCP ---------------------------------------------------------------------------------------------------


def api(athena: Athena, token: str = "agent-token") -> TestClient:
    import base64

    c = TestClient(create_app(athena, run_loop=False))
    c.headers["Authorization"] = "Basic " + base64.b64encode(f"agent:{token}".encode()).decode()
    return c


def test_the_api_checks_a_selection_and_dismisses_a_filter_only_at_the_count_shown(tmp_path, no_sends):
    athena = build(tmp_path)
    case_id = asyncio.run(new_case(athena))
    a, b = draft(athena, case_id, "info_request"), draft(athena, case_id, "info_request")
    with api(athena) as c:
        shown = c.get("/api/approvals?kind=info_request").json()
        assert len(shown["drafts"]) == 2 and all(x["checked"] is None for x in shown["drafts"])
        r = c.post("/api/approvals/check", json={"mode": "check", "draft_ids": [a.id]})
        assert r.status_code == 200 and r.json()["kept"] == 1 and "Checked 1" in r.json()["words"]
        assert {x["id"]: x["checked"] for x in c.get("/api/approvals").json()["drafts"]}[a.id]["by"] == "agent"
        r = c.post("/api/approvals/dismiss", json={"filter": {"kind": "info_request"}, "expect": 3, "reason": "old"})
        assert r.status_code == 409 and get(athena, a.id).status == "pending"
        assert c.post("/api/approvals/dismiss", json={"filter": {"kind": "info_request"}}).status_code == 409
        assert c.post("/api/approvals/dismiss", json={"draft_ids": [a.id], "reason": ""}).status_code == 422
        r = c.post("/api/approvals/dismiss", json={"filter": {"kind": "info_request"}, "expect": 2, "reason": "old"})
        assert r.status_code == 200 and r.json()["withdrawn"] == 2, r.text
        gone = c.get(f"/api/cases/{case_id}").json()["drafts_withdrawn"]
        assert {x["id"] for x in gone} == {a.id, b.id} and all(x["withdrawn"]["reason"] == "old" for x in gone)
        page = c.get(f"/cases/{case_id}")
        assert page.status_code == 200 and "Dismissed" in page.text and "old" in page.text
    assert no_sends == []


def test_dismissing_a_filter_needs_a_count_and_true_is_not_one(tmp_path, no_sends):
    athena = build(tmp_path)
    d = draft(athena, asyncio.run(new_case(athena)), "info_request")
    one = {"filter": {"kind": "info_request"}, "reason": "old"}
    with api(athena) as c:
        assert c.post("/api/approvals/dismiss", json={**one, "expect": True}).status_code == 409
        assert c.post("/api/approvals/dismiss", json={**one, "expect": 1.0}).status_code == 409
        assert get(athena, d.id).status == "pending"
        assert c.post("/api/approvals/dismiss", json={**one, "expect": 1}).status_code == 200


def test_the_api_refuses_a_bad_mode_and_redraft_runs_through_the_same_check(tmp_path, no_sends, monkeypatch):
    athena = build(tmp_path)
    case_id = asyncio.run(new_case(athena))
    set_case(athena, case_id, waiting_since=now(), status="closed")
    d = draft(athena, case_id)
    monkeypatch.setattr(athena, "queue_case", lambda *a: pytest.fail("a closed case is not redrafted"))
    with api(athena) as c:
        assert c.post("/api/approvals/check", json={"mode": "send", "draft_ids": [d.id]}).status_code == 422
        r = c.post("/api/approvals/check", json={"mode": "redraft", "draft_ids": [d.id]})
        assert r.status_code == 200 and r.json()["redraft"]["not_waiting"] == 1 and r.json()["withdrawn"] == 1


@pytest.fixture
def scoped(tmp_path, monkeypatch, fake):
    from test_approvals_e2e_r9 import VIEWER, signed_in, world

    athena, case = world(tmp_path, monkeypatch, fake)
    athena.config.features["recheck_approvals"] = True
    return athena, case, signed_in, VIEWER


def test_out_of_scope_drafts_are_never_touched_and_viewers_cannot_check_or_dismiss(scoped, no_sends):
    athena, case, signed_in, viewer = scoped
    d = draft(athena, case.id)
    set_case(athena, case.id, status="closed")
    kim, val = signed_in(athena, "kim@example.com"), signed_in(athena, viewer)
    try:
        r = kim.post("/api/approvals/check", json={"draft_ids": [d.id]})
        assert r.status_code == 200 and r.json()["not_found"] == 1 and r.json()["withdrawn"] == 0
        r = kim.post("/api/approvals/dismiss", json={"draft_ids": [d.id], "reason": "not mine"})
        assert r.status_code == 200 and r.json()["not_found"] == 1
        r = kim.post("/api/approvals/dismiss", json={"filter": {}, "expect": 0, "reason": "all"})
        assert r.status_code == 200 and r.json()["withdrawn"] == 0
        assert get(athena, d.id).status == "pending"
        assert val.post("/api/approvals/check", json={"draft_ids": [d.id]}).status_code == 403
        assert val.post("/api/approvals/dismiss", json={"draft_ids": [d.id], "reason": "x"}).status_code == 403
        assert get(athena, d.id).status == "pending"
    finally:
        kim.__exit__(None, None, None)
        val.__exit__(None, None, None)


def test_the_freescout_conversation_as_it_is_now_withdraws_or_keeps(scoped, no_sends):
    athena, case, _, _ = scoped
    d = draft(athena, case.id)
    state = asyncio.run(athena.connectors.get("freescout").live_state(case.thread_ref))
    assert state["gone"] is False and state["status"] == "active"
    assert check(athena, [d.id]).kept == 1


def test_the_mcp_tool_checks_only_in_the_callers_scope_and_only_with_the_flag(scoped, no_sends, monkeypatch):
    from athena.remote_mcp import RECHECK_TOOL, call_tool, tools_for

    athena, case, _, _ = scoped
    d = draft(athena, case.id)
    set_case(athena, case.id, status="closed")
    kim, sam, alex = (athena.identity.get(x) for x in ("kim", "sam", "alex"))
    monkeypatch.setattr(athena, "queue_case", lambda *a: pytest.fail("the MCP tool never redrafts"))
    text, error = asyncio.run(call_tool(athena, kim, RECHECK_TOOL, {"draft_ids": [d.id]}))
    assert not error and '"not_found": 1' in text and get(athena, d.id).status == "pending"
    text, error = asyncio.run(call_tool(athena, kim, RECHECK_TOOL, {}))
    assert not error and get(athena, d.id).status == "pending"
    text, error = asyncio.run(call_tool(athena, sam, RECHECK_TOOL, {}))
    assert not error and '"withdrawn": 1' in text and withdrawn(athena, d.id)["via"] == "mcp"
    athena.config.features["recheck_approvals"] = False
    assert RECHECK_TOOL not in tools_for(alex, athena)
    text, error = asyncio.run(call_tool(athena, alex, RECHECK_TOOL, {}))
    assert error and "isn't available" in text


def test_the_cases_owner_hears_when_an_action_draft_is_withdrawn(tmp_path, no_sends):
    from athena import notifications

    athena = build(tmp_path)
    case_id = asyncio.run(new_case(athena))
    set_case(athena, case_id, assignee="agent")
    a1 = draft(athena, case_id, "action")
    set_case(athena, case_id, status="awaiting_customer")
    assert check(athena, [a1.id], actor="lead").reasons == {"status_changed": 1}
    [item] = [i for i in notifications.for_principal(athena, athena.identity.get("agent")) if i["kind"] == "withdrawn"]
    assert "restart" in item["title"] and "status changed" in item["detail"] and item["href"] == f"/cases/{case_id}"
    assert not [i for i in notifications.for_principal(athena, athena.identity.get("lead")) if i["kind"] == "withdrawn"]
