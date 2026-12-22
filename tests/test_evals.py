"""Every miss becomes a tested fix (sprint task N, issue #109): eval cases from rejects and edits, a shadow replay
with mocked models, and a report a person approves."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import func, select

from athena import evals
from athena.db import Draft, Message, Outbound
from athena.db_evals import EvalCase
from athena.runtime import Athena

from conftest import FakeClient, make_config, message_event, response, text_block

ORIGINAL = "Hello Priya,\n\nThe Starter plan includes 3 classrooms. You can upgrade any time from Billing.\n\nBest regards,\nSupport"
FIXED = "Hi Priya,\n\nStarter includes 5 classrooms since v2.4 (priya@example.com). Upgrade under Billing.\n\nCheers,\nThe Klasio team"


def setup(tmp_path: Any, *, flag: bool = True, script: list[Any] | None = None) -> Athena:
    return Athena(make_config(tmp_path, products=["Klasio"], features={"eval_cases": flag}), client=FakeClient(script or []))


async def case(athena: Athena, n: int = 1) -> str:
    return (await athena.ingest(message_event(f"How many classrooms do I get, Priya here? ({n})", thread=f"t{n}", key=f"m{n}",
                                              product="Klasio"))).case_id


async def draft(athena: Athena, case_id: str, body: str = ORIGINAL) -> Draft:
    return await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="reply", body=body, case_id=case_id,
                                                                         created_by="athena"))


async def send(athena: Athena, case_id: str, *, edit: str | None) -> Draft:
    d = await draft(athena, case_id)
    if edit is not None:
        d = athena.dispatcher.edit(d.id, body=edit, editor="agent")
    return await athena.dispatcher.approve(d.id, "agent", revision=d.revision, content_hash=d.content_hash)


def eval_cases(athena: Athena) -> list[EvalCase]:
    with athena.db.session() as s:
        return list(s.scalars(select(EvalCase).order_by(EvalCase.created_at)))


async def test_a_reject_and_a_substantive_edit_each_become_an_eval_case_scrubbed(tmp_path):
    athena = setup(tmp_path)
    rejected = await draft(athena, await case(athena, 1))
    await athena.dispatcher.reject(rejected.id, "agent", note="Wrong: Starter has 5 classrooms now, mail priya@example.com", via="slack")
    await send(athena, await case(athena, 2), edit=FIXED)
    await send(athena, await case(athena, 3), edit=ORIGINAL.replace("Best regards", "Kind regards"))  # a touch-up
    await send(athena, await case(athena, 4), edit=None)  # sent as written
    reject, edit = eval_cases(athena)
    assert reject.kind == "reject" and reject.draft_id == rejected.id and "5 classrooms" in reject.note
    assert "priya@example.com" not in reject.note and reject.expected == ""
    assert reject.state["message"].startswith("How many classrooms") and reject.state["thread"][0]["from"] == "customer"
    assert edit.kind == "edit" and "5 classrooms" in edit.expected and "Priya" not in edit.expected + edit.bad_draft
    assert "factual" in edit.tags and edit.similarity < evals.SUBSTANTIVE


async def test_with_the_flag_off_nothing_is_kept(tmp_path):
    athena = setup(tmp_path, flag=False)
    d = await draft(athena, await case(athena))
    await athena.dispatcher.reject(d.id, "agent", note="no")
    await send(athena, await case(athena, 2), edit=FIXED)
    assert eval_cases(athena) == []


def row_counts(athena: Athena) -> dict[str, int]:
    with athena.db.session() as s:
        return {t.__name__: s.scalar(select(func.count()).select_from(t)) for t in (Draft, Outbound, Message)}


async def captured(tmp_path: Any, replies: list[str]) -> tuple[Athena, FakeClient]:
    """Two eval cases (an edit, then a reject), and a fake model answering `replies` in order: for each case, the
    baseline draft, then the candidate's."""
    athena = setup(tmp_path)
    await send(athena, await case(athena, 1), edit=FIXED)
    d = await draft(athena, await case(athena, 2))
    await athena.dispatcher.reject(d.id, "agent", note="Too long, and it should link the pricing page")
    client = FakeClient([response(text_block(t)) for t in replies])
    return athena, client


async def test_replay_is_shadow_and_deterministic_with_mocked_models(tmp_path):
    replies = [ORIGINAL, FIXED.replace("Priya", "[name]"), "Short answer.", "Shorter answer, see pricing."]
    athena, client = await captured(tmp_path, list(replies))
    before = row_counts(athena)
    report = await evals.Replay(athena, client=client).run(since=timedelta(days=7), change="model=" + athena.config.model.id)
    assert row_counts(athena) == before  # nothing written to a case, a draft or a helpdesk
    assert [r.verdict for r in report.rows] == ["better", "needs a person"]
    assert len(client.requests) == 4 and all("tools" not in r for r in client.requests)  # no tools, one call per side
    edit = report.rows[0]
    assert edit.candidate_similarity > edit.baseline_similarity + evals.BAND
    assert "How many classrooms" in client.requests[0]["messages"][0]["content"]

    athena2, client2 = await captured(tmp_path / "again", list(replies))
    again = await evals.Replay(athena2, client=client2).run(since=timedelta(days=7), change="model=" + athena.config.model.id)
    assert [asdictless(r) for r in again.rows] == [asdictless(r) for r in report.rows]  # same input, same report


def asdictless(row: evals.Row) -> tuple[Any, ...]:
    return (row.kind, row.verdict, row.baseline_similarity, row.candidate_similarity, row.baseline_tokens, row.candidate_tokens)


async def test_a_prompt_change_reaches_the_candidate_only(tmp_path):
    athena, client = await captured(tmp_path, [FIXED, ORIGINAL, "a", "b"])
    extra = tmp_path / "prompt.md"
    extra.write_text("Always link the pricing page.")
    report = await evals.Replay(athena, client=client).run(since=timedelta(days=7), change=f"prompt={extra}")
    systems = [r["system"][0]["text"] for r in client.requests]
    assert ["Always link the pricing page." in t for t in systems] == [False, True, False, True]
    assert report.rows[0].verdict == "worse"


def test_the_report_format():
    report = evals.Report(id="evr_1", change="model=sonnet", since_days=7, created_at="2026-12-10T09:00:00", rows=[
        evals.Row("evc_1", "edit", "better", 0.41, 0.83, 500, 420),
        evals.Row("evc_2", "edit", "same", 0.6, 0.62, 480, 400),
        evals.Row("evc_3", "reject", "needs a person", None, None, 450, 380, "rejected: Too long"),
    ], baseline_usd=0.0123, candidate_usd=0.0101)
    assert report.text() == "\n".join([
        "Eval replay evr_1: model=sonnet on 3 case(s) from the last 7 day(s)",
        "better 1 · same 1 · worse 0 · needs a person 1",
        "cost: tokens 1430 -> 1200 (-230), $0.0123 -> $0.0101 (-$0.0022)",
        "- evc_1 [edit] better (match 0.41 -> 0.83)",
        "- evc_2 [edit] same (match 0.60 -> 0.62)",
        "- evc_3 [reject] needs a person: rejected: Too long",
        "Status: pending. A person approves with `athena eval approve evr_1 --as <you>`.",
    ])


async def test_the_report_is_posted_and_only_a_reviewer_approves_it(tmp_path):
    athena, client = await captured(tmp_path, [ORIGINAL, FIXED, "x", "y"])
    report = await evals.Replay(athena, client=client).run(since=timedelta(days=7), change="model=" + athena.config.model.id)
    await evals.post(athena, report)
    desk = athena.connectors.get("desk")
    assert any(t.startswith(f"Eval replay {report.id}") for t, _ in desk.notices)
    with pytest.raises(PermissionError):
        evals.approve(athena, report.id, "nobody")
    done = evals.approve(athena, report.id, "agent")
    assert done.status == "approved" and done.approved_by == "agent"
    assert evals.load(athena, report.id).text().endswith("Status: approved by agent")


def test_change_and_since_are_parsed_strictly():
    assert evals.parse_since("7d") == timedelta(days=7) and evals.parse_since("12h") == timedelta(hours=12)
    assert evals.parse_change("model=opus") == ("model", "opus")
    with pytest.raises(ValueError, match="task F"):
        evals.parse_change("rule=spam")
    with pytest.raises(ValueError):
        evals.parse_change("temperature=0")


async def test_replay_without_a_team_model_says_so_up_front(tmp_path):
    from athena.config import ModelConfig

    athena = setup(tmp_path)
    athena.config.model = ModelConfig(provider="none")
    (tmp_path / "x.md").write_text("Be brief.")
    with pytest.raises(ValueError, match="replay needs a team model"):
        await evals.Replay(athena).run(since=timedelta(days=7), change="prompt=" + str(tmp_path / "x.md"))
