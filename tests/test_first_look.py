"""One typed look at a customer's new message (first_look.py)."""

from __future__ import annotations

from athena import first_look
from athena.db import Message, now
from athena.jev_triage import questions
from test_autosend import audits
from test_first_reply import case, desk, write
from test_night import fake_jev


async def test_jev_is_asked_once_per_message_and_sent_what_triage_sends(tmp_path, monkeypatch):
    athena = await desk(tmp_path, jev=True, night_reply=True)
    seen = fake_jev(athena, monkeypatch)
    cid = await write(athena, body="It broke, call me at priya@example.com")
    got = await first_look.look(athena, case(athena, cid))
    assert got["needs_info"] == 0.97 and got["urgency"] == "sev3"
    assert await first_look.look(athena, case(athena, cid)) == got and len(seen) == 1
    assert seen[0]["state"] == athena.triage.state(cid)[0]
    assert seen[0]["questions"]["spam"] == questions([])["spam"]  # one wording
    [row] = audits(athena, "first_look.sorted")
    assert "priya" not in str(row.detail)
    with athena.db.session() as s:
        s.add(Message(case_id=cid, direction="inbound", author="c", body="And now?", created_at=now()))
    await first_look.look(athena, case(athena, cid))
    assert len(seen) == 2


async def test_no_answer_with_the_flags_off_jev_off_or_a_failure(tmp_path, monkeypatch):
    athena = await desk(tmp_path, jev=True)
    seen = fake_jev(athena, monkeypatch)
    cid = await write(athena)
    assert await first_look.look(athena, case(athena, cid)) is None and seen == []
    athena.config.features = {**athena.config.features, "night_reply": True}
    athena.config.jev.enabled = False
    assert await first_look.look(athena, case(athena, cid)) is None and seen == []
    athena.config.jev.enabled = True
    seen = fake_jev(athena, monkeypatch, spam="not a number")
    assert await first_look.look(athena, case(athena, cid)) is None and seen
    fake_jev(athena, monkeypatch)
    assert await first_look.look(athena, case(athena, cid)) is not None  # a failure isn't remembered
