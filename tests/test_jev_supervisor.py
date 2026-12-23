"""Supervisor judgments from Jev, decisions in code (sprint task G, issue #101). Jev is faked with httpx.MockTransport."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from athena import jev_supervisor as JS
from athena.config import JevConfig
from athena.db import AuditEvent, Case, Draft, Message, ScheduledJob, now
from athena.runtime import Athena

from conftest import FakeClient, make_config, message_event, team_replied


class FakeJev:
    """Answers each question asked from `says` (a probability, or (option, probability) for the choice)."""

    def __init__(self, **says: Any):
        self.says = says
        self.asked: list[dict[str, Any]] = []
        self.status = 200
        self.during: Any = None  # called while Jev is "thinking"

    def __call__(self, r: httpx.Request) -> httpx.Response:
        sent = json.loads(json.loads(r.content)["messages"][0]["content"])
        self.asked.append(sent)
        if self.during:
            self.during()
        if self.status != 200:
            return httpx.Response(self.status, text="down")
        answers = {}
        for qid in sent["questions"]:
            v = self.says.get(qid, 0.5)
            if isinstance(v, tuple):
                answers[qid] = {"type": "choice", "choice": v[0], "confidence": v[1], "probabilities": {v[0]: v[1]}}
            elif qid == "stalled":
                answers[qid] = {"type": "choice", "choice": "waiting_on_us", "confidence": v, "probabilities": {"waiting_on_us": v}}
            else:
                answers[qid] = {"type": "noul", "noul": v}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"answers": answers})}}],
                                         "usage": {"prompt_tokens": 100, "cost": 0.00001}})

    @property
    def questions(self) -> list[list[str]]:
        return [sorted(a["questions"]) for a in self.asked]


def build(tmp_path, monkeypatch, *, on: bool = True, key: bool = True, **says: Any) -> tuple[Athena, FakeJev]:
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-fake") if key else monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    features = {"jev": True, "jev_supervisor": True} if on else {"jev": True}
    athena = Athena(make_config(tmp_path, features=features, jev=JevConfig()), client=FakeClient([]))
    fake = FakeJev(**says)
    athena.jev.transport = httpx.MockTransport(fake)
    return athena, fake


async def resolved(athena: Athena, thread: str = "t1", key: str = "m1") -> str:
    case_id = (await athena.ingest(message_event(thread=thread, key=key))).case_id
    team_replied(athena, case_id, ref=f"fs-{thread}")
    athena.supervisor.resolve(case_id, root_cause="disk full", resolution="cleaned the disk", evidence=["checked"], actor="t")
    return case_id


def get(athena: Athena, case_id: str) -> Case:
    with athena.db.session() as s:
        return s.get(Case, case_id)


def followups(athena: Athena) -> list[int]:
    with athena.db.session() as s:
        return sorted(d.meta["stage"] for d in s.scalars(select(Draft).where(Draft.kind == "followup")))


def audits(athena: Athena, action: str) -> list[dict[str, Any]]:
    with athena.db.session() as s:
        return [a.detail for a in s.scalars(select(AuditEvent).where(AuditEvent.action == action).order_by(AuditEvent.id))]


def jobs(athena: Athena, kind: str) -> list[ScheduledJob]:
    with athena.db.session() as s:
        return list(s.scalars(select(ScheduledJob).where(ScheduledJob.kind == kind)))


def notices(athena: Athena, words: str) -> list[str]:
    return [t for t, _ in athena.connectors.get("desk").notices if words in t]


def marks(athena: Athena, case_id: str) -> dict[str, Any]:
    return (get(athena, case_id).meta or {}).get("marks") or {}


# ----- a follow-up is due -----------------------------------------------------------------------


async def test_a_useful_followup_is_drafted_and_the_judgment_is_kept(tmp_path, monkeypatch):
    athena, jev = build(tmp_path, monkeypatch, followup_useful=0.9, fix_worked=0.1)
    case_id = await resolved(athena)
    await athena.supervisor.tick(now() + timedelta(hours=25))
    assert followups(athena) == [1] and jev.questions == [["fix_worked", "followup_useful"]]
    kept = JS.judgments_of(get(athena, case_id))
    assert kept["followup_useful"]["text"] == "follow-up useful" and kept["followup_useful"]["confidence"] == 0.9
    assert kept["fix_worked"]["text"] == "fix not confirmed" and kept["fix_worked"]["confidence"] == 0.9
    assert [t["from"] for t in jev.asked[0]["state"]["thread"]][0] == "customer"
    assert JS.NO_TEXT in [t["text"] for t in jev.asked[0]["state"]["thread"]]  # a helpdesk reply is kept without its words
    [row] = audits(athena, "jev.judged")
    assert row["purpose"] == "followup" and row["answers"]["followup_useful"]["confidence"] == 0.9


async def test_a_followup_of_no_use_after_a_confirmed_fix_marks_ready_to_close_and_drops_the_other(tmp_path, monkeypatch):
    athena, jev = build(tmp_path, monkeypatch, followup_useful=0.1, fix_worked=0.95)
    case_id = await resolved(athena)
    await athena.supervisor.tick(now() + timedelta(hours=100))  # both are due in one tick: the second one is dropped
    assert followups(athena) == [] and len(jev.asked) == 1
    assert marks(athena, case_id)["ready_to_close"]["by"] == "jev" and get(athena, case_id).status == "resolved"
    assert [j.status for j in jobs(athena, "followup_2")] == ["cancelled"]
    assert len(notices(athena, "Ready to close")) == 1 and athena.connectors.get("desk").sent[1:] == []  # only the ack went out


async def test_held_followups_without_a_confirmed_fix_still_reach_the_mark(tmp_path, monkeypatch):
    athena, _ = build(tmp_path, monkeypatch, followup_useful=0.1, fix_worked=0.5, ready_to_close=0.5)
    case_id = await resolved(athena)
    await athena.supervisor.tick(now() + timedelta(hours=100))
    assert followups(athena) == [] and marks(athena, case_id) == {} and len(jobs(athena, "mark_ready")) == 1
    assert [a["stage"] for a in audits(athena, "followup.skipped")] == [1, 2]
    await athena.supervisor.tick(now() + timedelta(hours=100))
    assert "wasn't needed" in marks(athena, case_id)["ready_to_close"]["reason"]


async def test_an_unsettled_followup_answer_is_the_plain_rule(tmp_path, monkeypatch):
    athena, _ = build(tmp_path, monkeypatch, followup_useful=0.5, fix_worked=0.95)
    case_id = await resolved(athena)
    await athena.supervisor.tick(now() + timedelta(hours=100))
    assert followups(athena) == [1, 2] and marks(athena, case_id) == {}


async def test_a_customer_who_writes_while_jev_answers_gets_no_followup_and_no_stale_judgment(tmp_path, monkeypatch):
    athena, jev = build(tmp_path, monkeypatch, followup_useful=0.9)
    case_id = await resolved(athena)

    def writes() -> None:
        with athena.db.session() as s:
            s.get(Case, case_id).status = "investigating"
            s.add(Message(case_id=case_id, direction="inbound", author="Priya", body="It broke again", created_at=now() + timedelta(seconds=1)))

    jev.during = writes
    await athena.supervisor.tick(now() + timedelta(hours=25))
    assert followups(athena) == [] and JS.judgments_of(get(athena, case_id)) == {}


# ----- the mark job -----------------------------------------------------------------------------


@pytest.mark.parametrize(("p", "marked"), [(0.1, False), (0.5, True), (0.9, True)])
async def test_the_mark_waits_only_when_jev_says_the_case_is_not_ready(tmp_path, monkeypatch, p, marked):
    athena, _ = build(tmp_path, monkeypatch, ready_to_close=p)
    case_id = await resolved(athena)
    athena.supervisor.cancel(case_id, ("followup_1", "followup_2"))
    athena.supervisor.schedule(kind="mark_ready", case_id=case_id, due_at=now(), dedupe_key="m")
    await athena.supervisor.tick(now() + timedelta(minutes=1))
    assert ("ready_to_close" in marks(athena, case_id)) is marked and get(athena, case_id).status == "resolved"
    assert len(notices(athena, "Ready to close")) == int(marked) and len(audits(athena, "case.mark_held")) == int(not marked)
    assert len(notices(athena, "Not ready to close")) == int(not marked)  # held, but a person is asked to look
    if marked:
        assert marks(athena, case_id)["ready_to_close"]["by"] == "supervisor"
        assert "Both follow-ups went out" in marks(athena, case_id)["ready_to_close"]["reason"]


# ----- the customer wrote on a resolved case ----------------------------------------------------


@pytest.mark.parametrize(("fix", "ready", "marked"), [(0.95, 0.9, True), (0.1, 0.9, False), (0.95, 0.1, False), (0.95, 0.5, False),
                                                      (0.5, 0.9, False)])
async def test_a_reply_after_the_fix_is_marked_only_when_it_worked_and_nothing_is_open(tmp_path, monkeypatch, fix, ready, marked):
    athena, jev = build(tmp_path, monkeypatch, fix_worked=fix, ready_to_close=ready)
    case_id = await resolved(athena)
    await athena.ingest(message_event("Works now, thank you!", key="m2"))
    assert jev.asked == []  # intake never waits for Jev
    await athena.supervisor.tick()
    await athena.supervisor.tick()
    assert jev.questions == [["fix_worked", "ready_to_close"]]  # once per message
    case = get(athena, case_id)
    assert case.status == "investigating" and case.closed_at is None  # reopened as before, never closed
    assert ("ready_to_close" in marks(athena, case_id)) is marked and len(notices(athena, "Ready to close")) == int(marked)


async def test_a_message_on_an_open_case_is_not_judged(tmp_path, monkeypatch):
    athena, jev = build(tmp_path, monkeypatch, fix_worked=0.95, ready_to_close=0.95)
    await athena.ingest(message_event())
    await athena.ingest(message_event("More details", key="m2"))
    await athena.supervisor.tick()
    assert jev.asked == [] and jobs(athena, JS.JUDGE_REPLY) == []


async def test_a_new_customer_message_clears_the_judgments_and_the_mark(tmp_path, monkeypatch):
    athena, _ = build(tmp_path, monkeypatch, fix_worked=0.95, ready_to_close=0.9)
    case_id = await resolved(athena)
    await athena.ingest(message_event("Works now", key="m2"))
    await athena.supervisor.tick()
    assert JS.judgments_of(get(athena, case_id)) and marks(athena, case_id)
    await athena.ingest(message_event("Oh no, it's back", key="m3"))
    assert JS.judgments_of(get(athena, case_id)) == {} and marks(athena, case_id) == {}


# ----- a stall alert is due ---------------------------------------------------------------------


@pytest.mark.parametrize(("stalled", "chasing", "alert", "says"), [
    (("waiting_on_us", 0.9), 0.91, True, True),
    (("waiting_on_us", 0.9), 0.1, True, False),
    (("waiting_on_customer", 0.9), 0.1, False, False),
    (("waiting_on_customer", 0.9), 0.91, True, True),  # chasing wins
    (("waiting_on_customer", 0.9), 0.5, True, False),  # unsettled: the plain alert
    (("waiting_on_customer", 0.5), 0.1, True, False),
    (("waiting_on_others", 0.9), 0.1, True, False),
])
async def test_a_stall_alert_follows_the_table(tmp_path, monkeypatch, stalled, chasing, alert, says):
    athena, jev = build(tmp_path, monkeypatch, stalled=stalled, chasing=chasing)
    case_id = (await athena.ingest(message_event())).case_id
    later = now().replace(hour=10) + timedelta(days=2)
    stats = await athena.supervisor.tick(later)
    await athena.supervisor.tick(later + timedelta(minutes=5))
    assert stats["stalled"] == int(alert) and len(jev.asked) == 1  # once a day, held or not
    found = notices(athena, "Stalled:")
    assert len(found) == int(alert) and any("chasing us" in t for t in found) is says
    assert len(audits(athena, "stall.held")) == int(not alert)
    assert get(athena, case_id).needs_attention and get(athena, case_id).status == "new"


# ----- fallback and flag off --------------------------------------------------------------------


async def whole_life(athena: Athena) -> tuple[Any, ...]:
    """A stalled case, a reply after a fix, two follow-ups and the mark: everything people would see."""
    await athena.ingest(message_event(thread="stall", key="s1"))
    replied = await resolved(athena)
    await athena.ingest(message_event("Works now, thanks", key="m2"))
    await athena.supervisor.tick()
    after_reply = (get(athena, replied).status, marks(athena, replied))
    a = await resolved(athena, "t2", "m3")
    await athena.supervisor.tick(now() + timedelta(hours=100))
    athena.supervisor.schedule(kind="mark_ready", case_id=a, due_at=now(), dedupe_key="m")
    await athena.supervisor.tick(now() + timedelta(hours=100))
    said = [t.split('"')[-1].split(". A person")[0] for t, _ in athena.connectors.get("desk").notices if "Ready" in t or "Stalled" in t]
    return after_reply, followups(athena), sorted(marks(athena, a)), marks(athena, a)["ready_to_close"]["reason"], said, get(athena, a).status


@pytest.mark.parametrize("how", ["no key", "http 500", "over budget", "client raises"])
async def test_without_an_answer_everything_is_the_plain_rule(tmp_path, monkeypatch, how):
    for d in ("off", "down"):
        (tmp_path / d).mkdir()
    plain, never = build(tmp_path / "off", monkeypatch, on=False, followup_useful=0.0, fix_worked=1.0, ready_to_close=0.0)
    expected = await whole_life(plain)
    assert never.asked == [] and expected[0] == ("investigating", {}) and expected[1] == [1, 2]

    athena, jev = build(tmp_path / "down", monkeypatch, key=how != "no key", followup_useful=0.0, fix_worked=1.0, ready_to_close=0.0)
    if how == "http 500":
        jev.status = 500
    elif how == "over budget":
        athena.config.jev.daily_budget_usd = 0
    elif how == "client raises":
        async def boom(*a: Any, **k: Any) -> None:
            raise RuntimeError("bug")

        monkeypatch.setattr(athena.jev, "ask", boom)
    assert await whole_life(athena) == expected
    assert audits(athena, "jev.judged") == []


async def test_flag_off_leaves_no_trace(tmp_path, monkeypatch):
    athena, jev = build(tmp_path, monkeypatch, on=False)
    case_id = await resolved(athena)
    await athena.ingest(message_event("Works now", key="m2"))
    await athena.supervisor.tick(now() + timedelta(hours=30))
    assert jev.asked == [] and jobs(athena, JS.JUDGE_REPLY) == [] and JS.META not in get(athena, case_id).meta
    with athena.db.session() as s:  # judgments left from when it was on don't show once it is off
        s.get(Case, case_id).meta = {JS.META: {"chasing": {"text": "chasing", "confidence": 0.91}}}
    assert "judgments" not in athena.dispatcher.case_brief(case_id)


async def test_an_outage_is_asked_about_once_per_tick(tmp_path, monkeypatch):
    athena, jev = build(tmp_path, monkeypatch)
    jev.status = 500
    for n in range(3):
        await athena.ingest(message_event(thread=f"t{n}", key=f"k{n}"))
    stats = await athena.supervisor.tick(now() + timedelta(hours=30))
    assert stats["stalled"] == 3 and len(jev.asked) == 2  # one ask with its own retry, not one per case
    await athena.supervisor.tick(now() + timedelta(hours=60))
    assert len(jev.asked) == 4  # the next tick tries again


async def test_no_answer_ever_closes_a_case_or_sends_anything(tmp_path, monkeypatch):
    n = 0
    for useful in (0.0, 1.0):
        for fix in (0.0, 1.0):
            for ready in (0.0, 1.0):
                n += 1
                (tmp_path / str(n)).mkdir()
                athena, _ = build(tmp_path / str(n), monkeypatch, followup_useful=useful, fix_worked=fix, ready_to_close=ready,
                                  stalled=("waiting_on_customer", 1.0), chasing=0.0)
                athena.config.policy.auto_acknowledge = True
                case_id = await resolved(athena)
                await athena.supervisor.tick(now() + timedelta(hours=100))
                await athena.supervisor.tick(now() + timedelta(hours=200))
                await athena.ingest(message_event("Works now", key="m2"))
                for hours in (0, 30, 60):
                    await athena.supervisor.tick(now() + timedelta(hours=hours))
                    assert get(athena, case_id).status == "investigating"
                assert audits(athena, "case.closed") == [] and [d.kind for d in athena.connectors.get("desk").sent] == ["ack"]


# ----- where people see it ----------------------------------------------------------------------


async def test_the_case_page_the_cards_and_the_trace_show_the_judgment(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from athena import trace
    from athena.connectors.chat_bot import ChatBot, Posted
    from athena.web.app import create_app

    athena, _ = build(tmp_path, monkeypatch, stalled=("waiting_on_us", 0.88), chasing=0.91)
    case_id = (await athena.ingest(message_event())).case_id
    await athena.supervisor.tick(now() + timedelta(hours=30))
    line = "Jev: waiting on us, 0.88 · Jev: chasing, 0.91"
    assert athena.dispatcher.case_brief(case_id)["judgments"] == line

    posts: list[str] = []

    class Bot(ChatBot):
        surface, label = "slack", "Slack"

        async def post(self, channel: str, text: str, **_: Any) -> Posted:
            posts.append(text)
            return Posted(channel, str(len(posts)))

    bot = Bot("bot", {"channel": "C1"}, athena.ctx)
    await bot.notify("Stalled", case=athena.dispatcher.case_brief(case_id), kind="stalled")
    assert posts[-1] == f"Stalled\n{line}"
    draft = athena.dispatcher.create_draft(kind="reply", body="Hi", case_id=case_id)
    assert line in bot.card_text(athena.dispatcher.describe(draft))[0]

    client = TestClient(create_app(athena, run_loop=False))
    page = client.get(f"/cases/{case_id}", auth=("lead", "lead-token"))
    assert page.status_code == 200 and "Jev: chasing, 0.91" in page.text

    items = trace.build(athena, case_id)["items"]
    assert any(i["what"].startswith("Jev judged: ") and "chasing 0.91" in i["what"] for i in items)
