"""Round 11 (plan 010): a chat with no known person gets nobody's access, approval cards honor per-product levels,
and issue links are web links."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena.db import Case, DevIssue, Incident
from athena.identity import CLI
from athena.runtime import Athena
from athena.tooling import ToolContext
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PW = "correct horse battery staple"


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Klasio (team K: engineer kim) and Dokan (team D: engineer sam), per-team access and per-product levels on. The
    config's `lead` reviewer is marked `acp: true` (conftest.make_config): the operator of an editor or terminal."""
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    cfg = make_config(tmp_path, features={"accounts": True, "team_scope": True, "product_levels": True}, products=["Klasio", "Dokan"])
    athena = Athena(cfg, client=FakeClient([]))
    athena.accounts.hasher = FAST
    for email, role in (("ada@example.com", "admin"), ("kim@example.com", "engineer"), ("sam@example.com", "engineer")):
        user, temp = athena.accounts.create(email=email, role=role, by=CLI)
        athena.accounts.change_password(user.id, temp, PW)
    products = {p.slug: p.id for p in athena.products.all()}
    k = athena.access.create_team("Klasio squad", by="ada")
    d = athena.access.create_team("Dokan crew", by="ada")
    athena.access.set_members(k.id, ["kim"], by="ada")
    athena.access.set_products(k.id, [products["klasio"]], by="ada")
    athena.access.set_members(d.id, ["sam"], by="ada")
    athena.access.set_products(d.id, [products["dokan"]], by="ada")
    cases = {
        "klasio": asyncio.run(athena.ingest(message_event("Klasio quiz broke", thread="t1", key="m1", product="Klasio"))).case_id,
        "dokan": asyncio.run(athena.ingest(message_event("Dokan vendor page 500", thread="t2", key="m2", product="Dokan"))).case_id,
    }
    return athena, cases, products, {"klasio": k.id, "dokan": d.id}


def call(athena: Athena, name: str, tool_input: dict[str, Any], ctx: ToolContext, permission: Any = None) -> Any:
    return asyncio.run(athena.toolbox.call(name, tool_input, ctx, permission=permission))


class Card:
    """A fake approval surface: records each card it is asked to show and answers with `decision`."""

    def __init__(self, decision: str = "allow") -> None:
        self.decision = decision
        self.shown: list[str] = []

    async def __call__(self, tool: Any, tool_input: dict[str, Any], summary: str | None = None) -> str:
        self.shown.append(tool.name)
        return self.decision


def notes_on(athena: Athena, case_id: str) -> list[str]:
    from athena.db import Message

    with athena.db.session() as s:
        return [m.body for m in s.scalars(select(Message).where(Message.case_id == case_id, Message.direction == "internal"))]


# ----- nobody known ------------------------------------------------------------------------


@pytest.mark.parametrize("origin", ["slack", "mattermost", "telegram", "mcp"])
def test_an_unmapped_chat_user_reads_nothing_private_and_changes_nothing(world, origin):
    athena, cases, _, _ = world
    nobody = ToolContext(origin=origin, actor=f"athena ({origin})")
    out = call(athena, "get_case", {"case_id": cases["dokan"]}, nobody)
    assert out.is_error and "unknown case" in out.content  # not the `acp: true` Lead's view of every case
    listed = call(athena, "list_cases", {}, nobody).content
    assert cases["dokan"] not in listed and cases["klasio"] not in listed
    out = call(athena, "propose_knowledge", {"title": "Reset", "body": "Clear the cache.", "product": "Klasio"}, nobody)
    assert out.is_error and "can't tell who you are" in out.content
    out = call(athena, "notify_team", {"message": "hello"}, nobody)
    assert out.is_error and "can't tell who you are" in out.content
    assert not any("hello" in n for n in notes_on(athena, cases["dokan"]))


@pytest.mark.parametrize("origin", ["acp", "cli"])
def test_the_operators_own_editor_or_terminal_still_acts_as_the_operator(world, origin):
    athena, cases, _, _ = world
    editor = ToolContext(origin=origin, actor="athena (editor)")
    assert not call(athena, "get_case", {"case_id": cases["dokan"]}, editor).is_error  # the Lead sees every case
    assert call(athena, "add_note", {"case_id": cases["dokan"], "note": "checked the logs"}, editor).content == "Note added."


def test_a_named_person_keeps_their_own_view_on_every_origin(world):
    athena, cases, _, _ = world
    sam = ToolContext(origin="slack", operator="sam")
    assert not call(athena, "get_case", {"case_id": cases["dokan"]}, sam).is_error
    assert "unknown case" in call(athena, "get_case", {"case_id": cases["klasio"]}, sam).content
    assert call(athena, "add_note", {"case_id": cases["dokan"], "note": "seen"}, sam).content == "Note added."


def test_an_incident_takes_only_cases_the_person_may_see(world):
    athena, cases, _, _ = world
    with athena.db.session() as s:
        inc = Incident(org_id="test", title="Checkout down", signature="checkout")
        s.add(inc)
        s.flush()
        inc_id = inc.id
    sam = ToolContext(origin="web", operator="sam")
    out = call(athena, "update_incident", {"incident_id": inc_id, "case_ids": [cases["dokan"], cases["klasio"]]}, sam)
    assert out.is_error and "unknown case" in out.content
    with athena.db.session() as s:
        assert s.get(Case, cases["klasio"]).incident_id is None and s.get(Case, cases["dokan"]).incident_id is None
    assert call(athena, "update_incident", {"incident_id": inc_id, "case_ids": [cases["dokan"]]}, sam).content == "Incident updated."
    with athena.db.session() as s:
        assert s.get(Case, cases["dokan"]).incident_id == inc_id


# ----- approval cards and per-product levels -------------------------------------------------


def test_a_lowered_product_level_hides_the_approval_card(world):
    athena, cases, products, teams = world
    athena.levels.set(products["dokan"], "add_note", 3, actor="lead", note="Dokan notes are reviewed")
    athena.access.set_level(products["dokan"], team_id=teams["dokan"], max_level=2, by="ada")  # sam: L3 overall, L2 on Dokan
    card = Card()
    sam = ToolContext(origin="web", operator="sam", case_id=cases["dokan"])
    out = call(athena, "add_note", {"case_id": cases["dokan"], "note": "refund agreed"}, sam, card)
    assert card.shown == [], "sam may not approve L3 on Dokan, so he isn't asked"
    assert out.queued_draft and athena.dispatcher.get(out.queued_draft).required_level == 3
    assert not any("refund agreed" in n for n in notes_on(athena, cases["dokan"]))
    athena.access.set_level(products["dokan"], user_id="sam", max_level=3, by="ada")  # his own level wins
    out = call(athena, "add_note", {"case_id": cases["dokan"], "note": "refund agreed"}, sam, card)
    assert card.shown == ["add_note"] and out.content == "Note added."


def test_a_products_raised_tool_level_applies_when_the_case_comes_in_the_input(world):
    athena, cases, products, _ = world
    athena.levels.set(products["dokan"], "add_note", 3, actor="lead", note="Dokan notes are reviewed")
    card = Card(decision="reject")
    sam = ToolContext(origin="web", operator="sam")  # a general chat: the case is named only in the tool's input
    out = call(athena, "add_note", {"case_id": cases["dokan"], "note": "refund agreed"}, sam, card)
    assert card.shown == ["add_note"] and "declined" in out.content
    assert not any("refund agreed" in n for n in notes_on(athena, cases["dokan"]))
    kim = ToolContext(origin="web", operator="kim")  # Klasio has no override: the tool's own level, no card
    assert call(athena, "add_note", {"case_id": cases["klasio"], "note": "ok"}, kim, card).content == "Note added."
    assert card.shown == ["add_note"]


# ----- issue links ---------------------------------------------------------------------------


def test_an_issue_link_must_be_a_web_address(world):
    athena, cases, _, _ = world
    lead = ToolContext(origin="cli", actor="lead")
    for bad in ("javascript:alert(document.cookie)", "data:text/html,<script>x</script>", "//evil.example.com/x"):
        out = call(athena, "link_dev_issue", {"case_id": cases["dokan"], "url": bad}, lead)
        assert out.is_error and "the issue link must be a web address" in out.content, bad
    ok = call(athena, "link_dev_issue", {"case_id": cases["dokan"], "url": "https://github.com/acme/dokan/issues/7"}, lead)
    assert not ok.is_error
    with pytest.raises(ValueError, match="web address"):
        athena.issues._link(cases["dokan"], "javascript:alert(1)")
    # A link stored before this check is shown as text, never as a link.
    with athena.db.session() as s:
        s.add(DevIssue(case_id=cases["dokan"], url="javascript:alert(1)", title="Old link"))
    with TestClient(create_app(athena, run_loop=False)) as c:
        assert c.post("/api/auth/login", json={"email": "ada@example.com", "password": PW}).status_code == 200
        page = c.get(f"/cases/{cases['dokan']}").text
    assert 'href="javascript:' not in page and "Old link" in page
    assert 'href="https://github.com/acme/dokan/issues/7"' in page
