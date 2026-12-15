"""AI only marks a ticket; a person closes it (sprint task C, issue #96)."""

from __future__ import annotations

import re
import warnings
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena import closing
from athena.closing import CloseRefused, close, close_by_person, is_person
from athena.config import PolicyConfig
from athena.db import AuditEvent, Case, ScheduledJob, now
from athena.tooling import ToolContext
from athena.web.app import create_app

from conftest import message_event, team_replied

SRC = Path(__file__).resolve().parents[1] / "src" / "athena"


async def new_case(athena) -> str:
    case_id = (await athena.ingest(message_event())).case_id
    team_replied(athena, case_id)
    return case_id


async def test_changing_a_customer_case_to_closed_outside_close_is_refused(athena):
    case_id = await new_case(athena)
    with pytest.raises(CloseRefused):
        with athena.db.session() as s:
            s.get(Case, case_id).status = "closed"
    with athena.db.session() as s:
        assert s.get(Case, case_id).status != "closed"


@pytest.mark.parametrize("actor", ["athena", "supervisor", "dispatch", "autosend", "mcp", "jev", "", "nobody-we-know"])
async def test_no_machine_actor_can_close_a_customer_case(athena, actor):
    case_id = await new_case(athena)
    with pytest.raises(CloseRefused):
        with athena.db.session() as s:
            close(s.get(Case, case_id), actor=actor, identity=athena.identity)
    with athena.db.session() as s:
        assert s.get(Case, case_id).status != "closed"


async def test_a_person_or_the_helpdesk_closes(athena):
    assert is_person(athena.identity, "agent") and is_person(None, "helpdesk:freescout")
    assert not is_person(athena.identity, "helpdesk:") and not is_person(athena.identity, "supervisor")
    case_id = await new_case(athena)
    with athena.db.session() as s:
        close(s.get(Case, case_id), actor="agent", identity=athena.identity)
    with athena.db.session() as s:
        assert s.get(Case, case_id).status == "closed"


async def test_athenas_own_work_items_still_close_when_resolved(athena):
    """Internal, web-change and release cases aren't a customer's ticket: resolving one closes it, as before."""
    with athena.db.session() as s:
        c = Case(org_id=athena.config.organization_id, kind="internal", title="Docs gap", status="new")
        s.add(c)
        s.flush()
        case_id = c.id
    athena.supervisor.resolve(case_id, root_cause="x", resolution="y", evidence=["checked"], actor="dispatch")
    with athena.db.session() as s:
        assert s.get(Case, case_id).status == "closed"


async def test_resolving_a_customer_case_never_closes_it(athena):
    case_id = await new_case(athena)
    athena.supervisor.resolve(case_id, root_cause="x", resolution="y", evidence=["customer confirmed"], actor="supervisor")
    with athena.db.session() as s:
        assert s.get(Case, case_id).status == "resolved"


async def test_the_update_case_tool_cannot_close(athena):
    case_id = await new_case(athena)
    out = await athena.toolbox.call("update_case", {"case_id": case_id, "status": "closed"},
                                       ToolContext(origin="proactive", case_id=case_id))
    assert out.is_error
    with athena.db.session() as s:
        assert s.get(Case, case_id).status != "closed"


def test_no_module_sets_closed_except_through_closing():
    """The grep half of the rule: the only places that write status "closed" are closing.close() and the supervisor's
    branch for Athena's own (non-customer) work items."""
    assign = re.compile(r"""\.status\s*(?:,[^=\n]*)?=\s*(?:changes\["status"\]\s*=\s*)?["']closed["']""")
    found = []
    for path in SRC.rglob("*.py"):
        for n, line in enumerate(path.read_text().splitlines(), 1):
            if assign.search(line):
                found.append(f"{path.relative_to(SRC)}:{n}")
    assert sorted(f.split(":")[0] for f in found) == ["closing.py", "supervisor.py"], found
    supervisor = (SRC / "supervisor.py").read_text()
    branch = supervisor[supervisor.index("        else:\n            with self.db.session() as s:\n                c = s.get(Case, case_id)"):]
    assert 'c.status, c.closed_at = "closed", now()' in branch.split("\n\n")[0]  # the non-customer branch of resolve()


async def test_after_the_last_followup_the_case_is_marked_and_a_person_closes_it_with_the_button(athena, channel):
    case_id = await new_case(athena)
    athena.supervisor.resolve(case_id, root_cause="x", resolution="y", evidence=["checked"], actor="agent")
    athena.supervisor.schedule(kind="mark_ready", case_id=case_id, due_at=now() - timedelta(minutes=1), dedupe_key="mr")
    await athena.supervisor.tick()
    with athena.db.session() as s:
        case = s.get(Case, case_id)
        assert case.status == "resolved" and "ready_to_close" in case.meta["marks"]
        assert [m["label"] for m in closing.marks_of(case)] == ["Ready to close"]
    assert any("Ready to close" in t for t, _ in channel.notices)
    said = await close_by_person(athena, case_id, "agent", via="slack")
    assert said.startswith("Closed")
    with athena.db.session() as s:
        case = s.get(Case, case_id)
        assert case.status == "closed" and case.meta["marks"] == {}
        audit = s.scalars(select(AuditEvent).where(AuditEvent.action == "case.closed")).one()
    assert audit.actor == "agent"


async def test_a_new_customer_message_clears_the_mark_and_a_pending_mark_job(athena):
    case_id = await new_case(athena)
    athena.supervisor.resolve(case_id, root_cause="x", resolution="y", evidence=["checked"], actor="agent")
    with athena.db.session() as s:
        closing.mark(s.get(Case, case_id), "ready_to_close", reason="quiet", by="supervisor")
    athena.supervisor.schedule(kind="mark_ready", case_id=case_id, due_at=now() + timedelta(hours=1), dedupe_key="mr2")
    await athena.ingest(message_event(body="actually it broke again", key="m2"))
    with athena.db.session() as s:
        assert s.get(Case, case_id).meta["marks"] == {}
        job = s.scalars(select(ScheduledJob).where(ScheduledJob.dedupe_key == "mr2")).one()
    assert job.status == "cancelled"


async def test_close_by_person_refuses_a_machine(athena):
    case_id = await new_case(athena)
    with pytest.raises(CloseRefused):
        await close_by_person(athena, case_id, "supervisor", via="test")


async def test_the_console_close_button_needs_a_person_and_closes(athena):
    case_id = await new_case(athena)
    client = TestClient(create_app(athena, run_loop=False))
    r = client.post(f"/api/cases/{case_id}/close", auth=("agent", "agent-token"))
    assert r.status_code == 200 and "Closed" in r.json()["said"]
    with athena.db.session() as s:
        assert s.get(Case, case_id).status == "closed"
    assert client.post(f"/api/cases/{case_id}/close").status_code == 401


def test_the_migration_turns_old_auto_close_jobs_into_marks(athena):
    import importlib

    with athena.db.session() as s:
        s.add(ScheduledJob(kind="auto_close", due_at=now(), dedupe_key="old-ac", case_id="cas_x"))
        s.add(ScheduledJob(kind="auto_close", due_at=now(), dedupe_key="old-ac-done", case_id="cas_y", status="done"))
    migration = importlib.import_module("athena.migrations.1403_mark_only_close")
    migration.upgrade(athena.db.engine)
    migration.upgrade(athena.db.engine)  # safe to run twice
    with athena.db.session() as s:
        kinds = {j.dedupe_key: j.kind for j in s.scalars(select(ScheduledJob))}
    assert kinds["old-ac"] == "mark_ready" and kinds["old-ac-done"] == "auto_close"


def test_the_old_policy_name_still_works_with_a_warning():
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        p = PolicyConfig(close_after_followup_hours=12)
    assert p.mark_ready_after_followup_hours == 12
    assert any("mark_ready_after_followup_hours" in str(w.message) for w in caught)
