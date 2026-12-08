"""Phase 2 §6: learning from reviewers' edits (PRD R20)."""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import select

from athena.db import Draft, Knowledge, Product
from athena.db_learning import DraftEdit
from athena.learning import APPLY_TOOL, classify
from athena.runtime import Athena
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event, response, text_block

ORIGINAL = "Hello Priya,\n\nThe Starter plan includes 3 classrooms. You can upgrade any time from Billing.\n\nBest regards,\nSupport"


def setup(tmp_path: Any, *, flag: bool = True, script: list[Any] | None = None) -> Athena:
    return Athena(make_config(tmp_path, products=["Klasio"], features={"edit_learning": flag}), client=FakeClient(script or []))


async def case(athena: Athena, n: int = 1) -> str:
    return (await athena.ingest(message_event(f"How many classrooms? ({n})", thread=f"t{n}", key=f"m{n}", product="Klasio"))).case_id


async def send(athena: Athena, case_id: str, body: str, *, edit: str | None = None, editor: str = "agent") -> Draft:
    d = await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="reply", body=body, case_id=case_id, created_by="athena"))
    if edit is not None:
        d = athena.dispatcher.edit(d.id, body=edit, editor=editor)
    return await athena.dispatcher.approve(d.id, editor, revision=d.revision, content_hash=d.content_hash)


def test_edits_are_tagged_by_what_changed():
    assert classify("The plan has 3 classrooms.", "The plan has 5 classrooms.") == ["factual"]
    assert "policy" in classify("We can look into it.", "We can refund you within 14 days.")
    assert "length" in classify("A " * 200, "Short answer.")
    assert "structure" in classify("Do this and then that.", "Do this:\n- this\n- that")
    assert classify("Hi there, it works now.", "Sorry about that! It works now.") == ["tone"]
    assert "saved_reply" in classify("x", "Reconnect Zoom under Settings.", ["Reconnect Zoom under Settings!"])


async def test_an_edited_reply_is_captured_scrubbed_and_tagged(tmp_path):
    athena = setup(tmp_path)
    cid = await case(athena)
    final = "Hi Priya,\n\nStarter includes 5 classrooms (priya@example.com, this changed in v2.4). Upgrade under Billing.\n\nCheers,\nThe Klasio team"
    sent = await send(athena, cid, ORIGINAL, edit=final)
    with athena.db.session() as s:
        edit = s.scalars(select(DraftEdit)).one()
        correction = s.scalars(select(Knowledge).where(Knowledge.kind == "correction")).one()
    assert edit.draft_id == sent.id and edit.editor == "agent" and edit.product_id == athena.products.resolve("klasio").id
    assert "Priya" not in edit.original + edit.final and "priya@example.com" not in edit.final and "[email]" in edit.final
    assert {"factual", "tone"} <= set(edit.tags)
    assert correction.status == "proposed" and correction.source == f"case:{cid}" and "5 classrooms" in correction.body
    assert correction.case_ids == [cid]

    unedited = await send(athena, await case(athena, 2), ORIGINAL)
    with athena.db.session() as s:
        assert s.scalars(select(DraftEdit).where(DraftEdit.draft_id == unedited.id)).first() is None


async def test_the_unedited_rate_is_in_the_metrics(tmp_path):
    athena = setup(tmp_path)
    await send(athena, await case(athena, 1), ORIGINAL)
    await send(athena, await case(athena, 2), ORIGINAL)
    await send(athena, await case(athena, 3), ORIGINAL, edit=ORIGINAL.replace("3 classrooms", "5 classrooms"), editor="lead")
    m = athena.learning.acceptance()
    assert m["overall"] == {"sent": 3, "unedited": 2, "rate": 0.667}
    assert m["by_product"]["Klasio"]["sent"] == 3
    assert m["by_reviewer"]["agent"] == {"sent": 2, "unedited": 2, "rate": 1.0}
    assert m["by_reviewer"]["lead"] == {"sent": 1, "unedited": 0, "rate": 0.0}
    with TestClient(create_app(athena, run_loop=False)) as client:
        assert client.get("/api/metrics", auth=("agent", "agent-token")).json()["drafts_accepted_unedited"]["overall"]["sent"] == 3


async def test_a_weekly_style_profile_is_approved_by_a_lead_and_used(tmp_path):
    shorter = "Hi Priya,\n\nStarter has 3 classrooms. Upgrade under Billing, happy to help further.\n\nCheers,\nThe Klasio team"
    athena = setup(tmp_path, script=[response(text_block("Done."))])
    for n in range(3):
        await send(athena, await case(athena, n), ORIGINAL + "\n\nP.S. " + "We value you as a customer. " * 5, edit=shorter)
    pid = athena.products.resolve("klasio").id
    profile = athena.learning.build_profile(pid)
    assert profile["based_on_edits"] == 3 and profile["length"] == "shorter"
    assert profile["greeting"] == "Hi [name]," and profile["sign_off"] == "The Klasio team"
    assert any("happy to help" in p for p in profile["prefer"])

    out = await athena.learning.tick()
    assert out["profiles"] == 1 and (await athena.learning.tick())["profiles"] == 0  # once a week
    d = next(x for x in athena.dispatcher.pending() if x.action and x.action["tool"] == APPLY_TOOL)
    assert d.required_level == 4 and "Greeting: \"Hi [name],\"" in d.body
    assert athena.learning.style_prompt(pid) is None  # not until a lead approves it
    await athena.dispatcher.approve(d.id, "lead", revision=d.revision, content_hash=d.content_hash)
    with athena.db.session() as s:
        assert s.get(Product, pid).style_profile["verified_at"]
    assert "Sign-off: \"The Klasio team\"" in athena.learning.style_prompt(pid)

    cid = await case(athena, 9)
    await athena.work_case(cid)
    task = str(athena.brain.provider.client.requests[-1]["messages"][0]["content"])  # type: ignore[attr-defined]
    assert "<product_style>" in task and "The Klasio team" in task


async def test_answers_approved_three_times_become_a_saved_reply(tmp_path):
    athena = setup(tmp_path)
    answer = "Hi Priya,\n\nReconnect Zoom under Settings > Integrations, then refresh the class page. That fixes the sync."
    for n in range(3):
        await send(athena, await case(athena, n), answer.replace("refresh", "reload") if n == 2 else answer)
    await send(athena, await case(athena, 7), "Something else entirely, about invoices and VAT numbers.")
    ids = athena.learning.saved_reply_scan()
    assert len(ids) == 1
    with athena.db.session() as s:
        k = s.get(Knowledge, ids[0])
    assert (k.kind, k.status, k.product_id) == ("saved_reply", "proposed", athena.products.resolve("klasio").id) and len(k.case_ids) == 3 and "Priya" not in k.body
    assert athena.learning.saved_reply_scan() == []  # not proposed twice

    # an edit that swaps in the saved reply is tagged so
    await send(athena, await case(athena, 8), "Please try again later.", edit=answer)
    with athena.db.session() as s:
        assert "saved_reply" in s.scalars(select(DraftEdit)).all()[-1].tags


async def test_off_without_the_flag(tmp_path):
    athena = setup(tmp_path, flag=False)
    await send(athena, await case(athena), ORIGINAL, edit=ORIGINAL.replace("3", "5"))
    with athena.db.session() as s:
        assert s.scalars(select(DraftEdit)).first() is None
    with TestClient(create_app(athena, run_loop=False)) as client:
        assert "drafts_accepted_unedited" not in client.get("/api/metrics", auth=("agent", "agent-token")).json()
    assert APPLY_TOOL not in {t["name"] for t in athena.toolbox.definitions()}
