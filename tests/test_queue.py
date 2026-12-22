"""The queue for the next shift (sprint task E, issue #98): queued_actions and queue.add / pending / mark."""

from __future__ import annotations

import importlib
from datetime import timedelta

import pytest
from sqlalchemy import inspect, select, text

from athena import queue
from athena.db import AuditEvent, Case, now
from athena.migrations import run as run_migrations
from athena.queue import QueueError
from athena.runtime import Athena

from conftest import FakeClient, make_config

MIGRATION = importlib.import_module("athena.migrations.1405_queued_actions")


def build(tmp_path) -> Athena:
    return Athena(make_config(tmp_path, products=["FlyWP", "Klasio"]), client=FakeClient([]))


def a_case(athena: Athena, slug: str, title: str = "Site down") -> str:
    product = athena.products.resolve(slug)
    with athena.db.session() as s:
        case = Case(org_id=athena.config.organization_id, title=title, product_id=product.id, product=product.name)
        s.add(case)
        s.flush()
        return case.id


def test_the_migration_runs_twice_rolls_back_and_runs_again(tmp_path):
    athena = build(tmp_path)
    engine = athena.db.engine
    assert "queued_actions" in inspect(engine).get_table_names()
    MIGRATION.upgrade(engine)  # safe to run twice
    MIGRATION.upgrade(engine)
    columns = {c["name"] for c in inspect(engine).get_columns("queued_actions")}
    assert {"case_id", "kind", "level", "draft_id", "tool_call", "priority", "reason", "created_at", "state", "org_id",
            "product_id", "updated_at"} <= columns
    MIGRATION.downgrade(engine)
    MIGRATION.downgrade(engine)  # and so is rolling back
    assert "queued_actions" not in inspect(engine).get_table_names()
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM schema_migrations WHERE id = '1405_queued_actions'")).scalar() == 0
    assert run_migrations(athena.db) == ["1405_queued_actions"]  # the next start creates it again
    assert "queued_actions" in inspect(engine).get_table_names()
    assert run_migrations(athena.db) == []


def test_pending_is_highest_level_first_then_priority_then_oldest(tmp_path):
    athena = build(tmp_path)
    flywp, klasio = a_case(athena, "flywp"), a_case(athena, "klasio")
    other = a_case(athena, "flywp", "Billing question")
    l3_old = queue.add(athena, case_id=flywp, kind="reply", level=3, reason="drafted, waits for approval")
    l4 = queue.add(athena, case_id=klasio, kind="action", level=4, tool_call={"tool": "refund", "input": {"order": 7}})
    l3_new = queue.add(athena, case_id=other, kind="reply", level=3)
    l5 = queue.add(athena, case_id=None, kind="page", level=5, product="flywp", reason="credentials exposed")
    with athena.db.session() as s:  # make the ages plain
        for item, minutes in ((l3_old, 30), (l3_new, 10)):
            s.get(type(item), item.id).created_at = now() - timedelta(minutes=minutes)
    assert [q.id for q in queue.pending(athena)] == [l5.id, l4.id, l3_old.id, l3_new.id]
    chased = queue.add(athena, case_id=other, kind="reply", level=3, priority=2, reason="the customer asked again")
    assert chased.id == l3_new.id  # one open row per case and kind
    assert [q.id for q in queue.pending(athena)] == [l5.id, l4.id, l3_new.id, l3_old.id]  # priority beats age
    assert [q.id for q in queue.pending(athena, "flywp")] == [l5.id, l3_new.id, l3_old.id]  # by slug
    product_id = athena.products.resolve("klasio").id
    assert [q.id for q in queue.pending(athena, product_id)] == [l4.id]  # or by id
    assert queue.pending(athena, "no-such-product") == []
    assert l4.product_id == product_id and l4.tool_call == {"tool": "refund", "input": {"order": 7}}  # product from the case
    assert [q.id for q in queue.pending(athena, case_id=flywp)] == [l3_old.id]


def test_adding_again_updates_the_open_row(tmp_path):
    athena = build(tmp_path)
    case_id = a_case(athena, "flywp")
    first = queue.add(athena, case_id=case_id, kind="reply", level=3, draft_id="dr_1", reason="first draft")
    again = queue.add(athena, case_id=case_id, kind="reply", level=4, draft_id="dr_2", detail={"chased": 1})
    assert again.id == first.id and again.level == 4 and again.draft_id == "dr_2" and again.reason == "first draft"
    assert again.detail == {"chased": 1}
    lower = queue.add(athena, case_id=case_id, kind="reply", level=3)
    assert lower.level == 4  # a level never drops by adding again
    other_kind = queue.add(athena, case_id=case_id, kind="holding_reply", level=3)
    assert other_kind.id != first.id
    queue.mark(athena, first.id, "done", by="imon")
    fresh = queue.add(athena, case_id=case_id, kind="reply", level=3)  # a finished row is never reopened
    assert fresh.id != first.id and fresh.state == "pending"
    with athena.db.session() as s:
        actions = [e.action for e in s.scalars(select(AuditEvent).where(AuditEvent.action.like("queue.%")))]
    assert actions.count("queue.added") == 3 and actions.count("queue.updated") == 2 and "queue.done" in actions


def test_mark_moves_pending_to_shown_to_done_or_withdrawn(tmp_path):
    athena = build(tmp_path)
    item = queue.add(athena, case_id=a_case(athena, "flywp"), kind="reply", level=3)
    assert item.state == "pending"
    shown = queue.mark(athena, item.id, "shown", by="athena")
    assert shown.state == "shown" and queue.pending(athena)[0].id == item.id  # shown still waits for a person
    assert queue.pending(athena, states=("pending",)) == []
    assert queue.mark(athena, item.id, "shown", by="athena").state == "shown"  # the same state again changes nothing
    with pytest.raises(QueueError):
        queue.mark(athena, item.id, "pending", by="athena")  # not back to unseen
    done = queue.mark(athena, item.id, "withdrawn", by="athena", note="the case was answered")
    assert done.state == "withdrawn" and done.updated_by == "athena" and queue.pending(athena) == []
    with pytest.raises(QueueError):
        queue.mark(athena, item.id, "done", by="imon")  # final
    with pytest.raises(QueueError):
        queue.mark(athena, item.id, "lost", by="imon")
    with pytest.raises(QueueError):
        queue.mark(athena, "qa_nope", "done", by="imon")
    with pytest.raises(QueueError):
        queue.add(athena, case_id=None, kind="reply", level=6)
    with pytest.raises(QueueError):
        queue.add(athena, case_id=None, kind=" ", level=3)
