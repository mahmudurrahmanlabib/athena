"""Customer feedback: the satisfaction survey, recovery tasks, review invites (Trustpilot rules), and the weekly report."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select

from athena.closing import close as close_case
from athena.config import ConnectorConfig, ReviewsConfig
from athena.connectors.base import Connector, Delivery, register
from athena.db import Case, Customer, DevIssue, Draft, Message, now
from athena.db_feedback import CsatResponse, ReviewInvite
from athena.feedback.csat import parse_score
from athena.feedback.reviews import eligibility, is_stop, lint_invite
from athena.feedback.voc import voice_of_customer
from athena.runtime import Athena
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event

FLAGS = {"csat_survey": True, "voice_of_customer": True, "review_prompts": True}


@register
class Desk(Connector):
    """A customer channel that is also the team channel, recording deliveries and notices with their kind."""

    type = "feedback_desk"
    capabilities = frozenset({"deliver", "notify"})

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.sent: list[Delivery] = []
        self.notices: list[dict[str, Any]] = []

    async def deliver(self, d: Delivery) -> str:
        self.sent.append(d)
        return f"ref-{len(self.sent)}"

    async def notify(self, text: str, *, draft: dict[str, Any] | None = None, case: dict[str, Any] | None = None,
                     kind: str | None = None) -> None:
        self.notices.append({"text": text, "draft": draft, "case": case, "kind": kind})


def build(tmp_path: Any, features: dict[str, bool] | None = None) -> tuple[Athena, Desk]:
    cfg = make_config(tmp_path, products=["Klasio"], features=FLAGS if features is None else features,
                      connectors=[ConnectorConfig(type="feedback_desk", name="desk")])
    cfg.feedback.reviews.invite_url = "https://www.trustpilot.com/evaluate/example.com"
    cfg.web.public_url = "https://athena.example.com"
    athena = Athena(cfg, client=FakeClient([]))
    return athena, athena.connectors.get("desk")  # type: ignore[return-value]


async def resolved_case(athena: Athena, *, thread: str = "t1", key: str = "m1", email: str = "priya@example.com",
                        category: str | None = None) -> str:
    ev = message_event(thread=thread, key=key, product="Klasio")
    ev.payload["customer"] = {"name": "Priya Raman", "email": email}
    case_id = (await athena.ingest(ev)).case_id
    if category:
        with athena.db.session() as s:
            s.get(Case, case_id).category = category
    athena.supervisor.resolve(case_id, root_cause="cache", resolution="purged", evidence=["site loads in 300 ms"], actor="t")
    return case_id


def close(athena: Athena, case_id: str) -> None:
    with athena.db.session() as s:
        c = s.get(Case, case_id)
        close_case(c, actor="helpdesk:test", identity=None)


# ----- the survey ---------------------------------------------------------------------

@pytest.mark.parametrize("body, expected", [
    ("4", (4, "")), ("5!", (5, "")), ("2/5 - slow to answer", (2, "slow to answer")), ("1. It broke again", (1, "It broke again")),
    ("3 stars", (3, "")), ("5\n\nOn Tue, Support wrote:\n> How did we do?", (5, "")), ("2 more problems came up", None),
    ("12", None), ("Thanks, all good", None), ("0", None),
])
def test_reading_a_rating_from_a_reply(body, expected):
    assert parse_score(body) == expected


async def test_survey_goes_once_after_a_verified_resolution(tmp_path):
    athena, desk = build(tmp_path)
    case_id = await resolved_case(athena)
    assert await athena.feedback.send_surveys(now() + timedelta(minutes=30)) == 0  # not before delay_hours
    assert await athena.feedback.send_surveys(now() + timedelta(hours=2)) == 1
    assert await athena.feedback.send_surveys(now() + timedelta(hours=3)) == 0  # once per case
    survey = next(d for d in desk.sent if d.kind == "survey")  # L2: sent without a reviewer
    with athena.db.session() as s:
        row = s.scalars(select(CsatResponse).where(CsatResponse.case_id == case_id)).one()
    assert f"https://athena.example.com/feedback/csat/{row.token}/5" in survey.body and "Priya" in survey.body


async def test_survey_respects_the_product_switch_and_the_flag(tmp_path):
    athena, desk = build(tmp_path)
    klasio = athena.products.resolve("klasio")
    with athena.db.session() as s:
        s.get(type(klasio), klasio.id).settings = {"feedback": {"csat": False}}
    await resolved_case(athena)
    assert await athena.feedback.send_surveys(now() + timedelta(hours=2)) == 0

    off, _ = build(tmp_path / "off", features={})
    await resolved_case(off)
    assert await off.feedback.tick(now() + timedelta(hours=2)) is None


async def test_a_rating_reply_is_recorded_without_reopening_the_case(tmp_path):
    athena, desk = build(tmp_path)
    case_id = await resolved_case(athena)
    await athena.feedback.send_surveys(now() + timedelta(hours=2))
    await athena.ingest(message_event(body="4 - quick and clear", key="m2"))
    with athena.db.session() as s:
        case = s.get(Case, case_id)
        row = s.scalars(select(CsatResponse).where(CsatResponse.case_id == case_id)).one()
    assert (row.score, row.comment, row.answered_via) == (4, "quick and clear", "reply")
    assert case.status == "resolved" and not case.needs_attention

    await athena.ingest(message_event(body="2 more problems came up today", key="m3"))  # a message, not a rating
    with athena.db.session() as s:
        assert s.get(Case, case_id).status == "investigating"


async def test_a_low_score_opens_a_recovery_task_for_the_lead(tmp_path):
    athena, desk = build(tmp_path)
    case_id = await resolved_case(athena)
    await athena.feedback.send_surveys(now() + timedelta(hours=2))
    await athena.ingest(message_event(body="1. It broke again an hour later", key="m2"))
    with athena.db.session() as s:
        case = s.get(Case, case_id)
        notes = [m.body for m in s.scalars(select(Message).where(Message.case_id == case_id, Message.direction == "internal"))]
    assert case.needs_attention and case.meta["csat_recovery"]["score"] == 1 and case.meta["csat_recovery"]["lead"] == "lead"
    assert any("Recovery task for lead" in n and "It broke again" in n for n in notes)
    [notice] = [n for n in desk.notices if n["kind"] == "csat_low"]
    assert notice["case"]["id"] == case_id


def test_rating_links_need_a_button_press(tmp_path):
    import asyncio

    athena, desk = build(tmp_path)
    case_id = asyncio.run(resolved_case(athena))
    asyncio.run(athena.feedback.send_surveys(now() + timedelta(hours=2)))
    with athena.db.session() as s:
        token = s.scalars(select(CsatResponse).where(CsatResponse.case_id == case_id)).one().token
    with TestClient(create_app(athena, run_loop=False)) as client:
        page = client.get(f"/feedback/csat/{token}/5")
        assert page.status_code == 200 and "How did we do?" in page.text
        with athena.db.session() as s:
            assert s.scalars(select(CsatResponse)).one().score is None  # a mail scanner opening the link records nothing
        assert client.post(f"/feedback/csat/{token}", data={"score": "5", "comment": "Great"}).status_code == 200
        assert client.post(f"/feedback/csat/{token}", data={"score": "1", "comment": "and fast"}).status_code == 200
        assert client.get("/feedback/csat/not-a-token/5").status_code == 404
    with athena.db.session() as s:
        row = s.scalars(select(CsatResponse)).one()
    assert row.score == 5 and row.comment == "Great\nand fast"  # the first rating stands


# ----- review invites ------------------------------------------------------------------

def test_invite_templates_are_linted():
    assert lint_invite(ReviewsConfig().template) == []
    assert "asks for a positive review" in lint_invite("Please leave us a positive review: {invite_url} {opt_out_url}")
    assert "invites only satisfied customers" in lint_invite("If you're happy with us, review us: {invite_url} {opt_out_url}")
    assert "offers an incentive" in lint_invite("Review us and get a 10% discount: {invite_url} {opt_out_url}")
    assert "asks for a particular rating" in lint_invite("Rate us 5 stars: {invite_url} {opt_out_url}")
    assert "it must contain {opt_out_url}" in lint_invite("Review us: {invite_url}")
    with pytest.raises(ValidationError, match="positive review"):
        ReviewsConfig(template="Leave a great review! {invite_url} {opt_out_url}")


async def test_every_closed_case_gets_an_invite_draft_for_the_engineer(tmp_path):
    athena, desk = build(tmp_path)
    case_id = await resolved_case(athena)
    close(athena, case_id)
    assert await athena.feedback.prompt_reviews(now()) == 1
    with athena.db.session() as s:
        invite = s.scalars(select(ReviewInvite).where(ReviewInvite.case_id == case_id)).one()
        draft = s.get(Draft, invite.draft_id)
    assert draft.kind == "review_invite" and draft.status == "pending" and draft.required_level == 3
    assert "trustpilot.com/evaluate/example.com" in draft.body and f"/feedback/opt-out/{invite.token}" in draft.body
    [prompt] = [n for n in desk.notices if n["kind"] == "review_prompt"]
    assert prompt["draft"]["id"] == draft.id and prompt["case"]["id"] == case_id

    await athena.dispatcher.approve(draft.id, "agent", revision=draft.revision, content_hash=draft.content_hash)
    sent = [d for d in desk.sent if d.kind == "review_invite"]
    with athena.db.session() as s:
        invite = s.get(ReviewInvite, invite.id)
        out = s.scalars(select(Message).where(Message.case_id == case_id, Message.body == draft.body)).one()
    assert len(sent) == 1 and invite.status == "sent" and out.direction == "outbound"
    assert await athena.feedback.prompt_reviews(now()) == 0  # each closed case is considered once


async def test_invites_never_depend_on_the_rating(tmp_path):
    """Trustpilot forbids selective invitations: a customer who rated us 1/5 is invited exactly like everyone else."""
    athena, desk = build(tmp_path)
    case_id = await resolved_case(athena)
    await athena.feedback.send_surveys(now() + timedelta(hours=2))
    await athena.ingest(message_event(body="1 - terrible, I'm switching to another provider", key="m2"))
    close(athena, case_id)
    assert await athena.feedback.prompt_reviews(now()) == 1
    with athena.db.session() as s:
        assert s.scalars(select(ReviewInvite)).one().status == "drafted"


async def test_cooldown_and_opt_out(tmp_path):
    athena, desk = build(tmp_path)
    first = await resolved_case(athena)
    close(athena, first)
    await athena.feedback.prompt_reviews(now())
    with athena.db.session() as s:
        draft = s.get(Draft, s.scalars(select(ReviewInvite)).one().draft_id)
    await athena.dispatcher.approve(draft.id, "agent", revision=draft.revision, content_hash=draft.content_hash)

    second = await resolved_case(athena, thread="t2", key="m9")
    close(athena, second)
    await athena.feedback.prompt_reviews(now())
    with athena.db.session() as s:
        skipped = s.scalars(select(ReviewInvite).where(ReviewInvite.case_id == second)).one()
    assert skipped.status == "skipped" and "within 180 days" in skipped.reason

    await athena.ingest(message_event(body="STOP", key="m10", thread="t1"))
    with athena.db.session() as s:
        customer = s.scalars(select(Customer)).one()
        assert customer.meta.get("review_opt_out")
        assert s.get(Case, first).status == "closed"  # opting out doesn't reopen anything
    assert eligibility(customer=customer, product_enabled=True, invite_url="x", can_deliver=True, last_invited_at=None,
                       at=now(), cooldown_days=1) == "the customer opted out of review requests"


def test_opt_out_link_needs_a_button_press(tmp_path):
    import asyncio

    athena, desk = build(tmp_path)
    case_id = asyncio.run(resolved_case(athena))
    close(athena, case_id)
    asyncio.run(athena.feedback.prompt_reviews(now()))
    with athena.db.session() as s:
        token = s.scalars(select(ReviewInvite)).one().token
    with TestClient(create_app(athena, run_loop=False)) as client:
        assert "Stop review requests" in client.get(f"/feedback/opt-out/{token}").text
        with athena.db.session() as s:
            assert not s.scalars(select(Customer)).one().meta.get("review_opt_out")
        assert client.post(f"/feedback/opt-out/{token}").status_code == 200
    with athena.db.session() as s:
        assert s.scalars(select(Customer)).one().meta.get("review_opt_out")


def test_stop_replies():
    assert is_stop("STOP") and is_stop("unsubscribe.") and is_stop("Opt out\n\n> earlier message")
    assert not is_stop("Please stop the charges on my card") and not is_stop("")


# ----- voice of the customer -----------------------------------------------------------

async def test_voice_of_the_customer_counts_from_records(tmp_path):
    athena, desk = build(tmp_path)
    klasio = athena.products.resolve("klasio")
    a = await resolved_case(athena, thread="a", key="a", email="a@example.com", category="Billing")
    b = await resolved_case(athena, thread="b", key="b", email="b@example.com", category="feature request")
    c = await resolved_case(athena, thread="c", key="c", email="c@example.com", category="Feature request")
    await athena.ingest(message_event(body="I want a refund or I'm switching to another tool", thread="d", key="d", product="Klasio"))
    with athena.db.session() as s:
        for cid in (b, c):
            s.add(DevIssue(case_id=cid, url="https://github.com/acme/klasio/issues/7", title="Bulk export", state="open"))
        s.add(CsatResponse(org_id="test", case_id=a, product_id=klasio.id, token="t-a", score=2, answered_at=now()))
    report = voice_of_customer(athena, athena.products.get(klasio.id))
    assert report["cases"] == 4
    assert report["top_issues"][0] == {"category": "feature request", "cases": 2, "customers": 2, "examples": [b, c]}
    assert report["feature_requests"][0]["customers"] == 2 and report["feature_requests"][0]["title"] == "Bulk export"
    assert set(report["signals"]) == {"refund", "churn"}
    assert report["satisfaction"][-1] == {"week_start": report["satisfaction"][-1]["week_start"], "responses": 1, "average": 2.0, "low": 1}
    assert "Bulk export (2 customers, open)" in report["text"]


async def test_weekly_report_posts_once(tmp_path):
    athena, desk = build(tmp_path)
    athena.config.timezone = "UTC"
    await resolved_case(athena, category="Billing")
    monday = now() - timedelta(days=now().weekday())
    morning = monday.replace(hour=10)
    assert await athena.feedback.maybe_post_voc(monday.replace(hour=6)) == 0
    assert await athena.feedback.maybe_post_voc(morning) == 1
    assert await athena.feedback.maybe_post_voc(morning + timedelta(hours=1)) == 0
    assert len([n for n in desk.notices if n["kind"] == "voc"]) == 1


def test_reviewer_api(tmp_path):
    import asyncio

    athena, desk = build(tmp_path)
    case_id = asyncio.run(resolved_case(athena))
    asyncio.run(athena.feedback.send_surveys(now() + timedelta(hours=2)))
    asyncio.run(athena.ingest(message_event(body="5", key="m2")))
    close(athena, case_id)
    asyncio.run(athena.feedback.prompt_reviews(now()))
    auth = ("agent", "agent-token")
    with TestClient(create_app(athena, run_loop=False)) as client:
        summary = client.get("/api/feedback/csat", auth=auth).json()
        assert summary["sent"] == 1 and summary["average"] == 5.0 and summary["distribution"]["5"] == 1
        assert client.get("/api/feedback/products/klasio/voc", auth=auth).json()["product"] == "klasio"
        [invite] = client.get("/api/feedback/review-invites", auth=auth).json()
        assert invite["status"] == "drafted" and invite["draft_status"] == "pending"
        assert client.get("/api/feedback/csat").status_code == 401
