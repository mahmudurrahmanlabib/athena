"""An external agent finds a case by its helpdesk ticket and hands over its investigation (plan 035, issue #58)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena.db import AuditEvent, Case, Draft
from athena.identity import CLI
from athena.investigations import clean_evidence, evidence_text, evidence_view
from athena.remote_mcp import call_tool, tools_for
from athena.runtime import Athena
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PW = "correct horse battery staple"
BASE = {"accounts": True, "team_scope": True, "remote_mcp": True, "background_work": True}


def build(tmp_path, monkeypatch, *, on: bool = True):
    """Klasio (engineer kim, viewer vic), Dokan (engineer sam), Admin ada. One FreeScout ticket and one Crisp chat on
    Klasio, one FreeScout ticket on Dokan."""
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    cfg = make_config(tmp_path, products=["Klasio", "Dokan"], features={**BASE, "external_investigation": on})
    athena = Athena(cfg, client=FakeClient([]))
    athena.accounts.hasher = FAST
    for email, role in (("ada@example.com", "admin"), ("kim@example.com", "engineer"), ("vic@example.com", "viewer"),
                        ("sam@example.com", "engineer")):
        user, temp = athena.accounts.create(email=email, role=role, by=CLI)
        athena.accounts.change_password(user.id, temp, PW)
    products = {p.slug: p.id for p in athena.products.all()}
    k, d = athena.access.create_team("Klasio", by="ada"), athena.access.create_team("Dokan", by="ada")
    athena.access.set_members(k.id, ["kim", "vic"], by="ada")
    athena.access.set_products(k.id, [products["klasio"]], by="ada")
    athena.access.set_members(d.id, ["sam"], by="ada")
    athena.access.set_products(d.id, [products["dokan"]], by="ada")

    def case(title: str, thread: str, key: str, product: str, number: str | None) -> str:
        cid = asyncio.run(athena.ingest(message_event(title, thread=thread, key=key, product=product))).case_id
        with athena.db.session() as s:
            s.get(Case, cid).external_number = number
        return cid

    cases = {"fs": case("Klasio quiz broke", "88123", "m1", "Klasio", "4521"),
             "crisp": case("Klasio login loop", "session_abc-123", "m2", "Klasio", None),
             "dokan": case("Dokan vendor 500", "99001", "m3", "Dokan", "7777")}
    return athena, cases


@pytest.fixture
def world(tmp_path, monkeypatch):
    return build(tmp_path, monkeypatch)


def person(athena: Athena, who: str):
    return athena.identity.get(who)


def run(athena: Athena, who: str, name: str, **args: Any) -> tuple[str, bool]:
    return asyncio.run(call_tool(athena, person(athena, who), name, args, client_id="cli_test"))


def audits(athena: Athena, action: str) -> list[AuditEvent]:
    with athena.db.session() as s:
        return list(s.scalars(select(AuditEvent).where(AuditEvent.action == action)))


HANDOVER = {"summary": "Quiz cache is stale after the 2.3 update; clearing it fixes it.",
            "body": "Hi Priya, please clear the quiz cache under Settings → Quizzes. That fixes it.",
            "evidence": ["kb_0123456789ab", {"claim": "2.3 changed the cache key", "source": "GitHub klasio#412",
                                             "link": "https://github.com/example/klasio/issues/412", "checked": True},
                         {"claim": "Clearing works on PHP 8.1", "source": "ticket #4400", "link": "javascript:alert(1)", "checked": False}],
            "confidence": 0.8, "unconfirmed": ["Whether the customer is on 2.3.1"], "suggested_tags": ["quiz", "cache"],
            "suggested_actions": ["File an issue if it recurs"]}


# ----- the flag -----------------------------------------------------------------------------------------


def test_with_the_flag_off_the_tools_are_not_offered_and_a_call_is_refused(tmp_path, monkeypatch):
    athena, cases = build(tmp_path, monkeypatch, on=False)
    assert set(tools_for(person(athena, "kim"), athena)) == {"my_queue", "get_case", "search_knowledge", "search_cases", "my_goals",
                                                             "add_note", "draft_issue", "draft_reply", "approve_draft"}
    text, error = run(athena, "kim", "find_case", ticket_number="4521")
    assert error and "isn't switched on" in text
    assert [a.detail.get("refused") for a in audits(athena, "mcp.tool")] == ["feature"]


def test_the_flag_is_off_by_default_and_needs_remote_mcp():
    from athena.config import FEATURE_NEEDS, FEATURES, Config

    assert "external_investigation" in FEATURES and FEATURE_NEEDS["external_investigation"] == ("feature:remote_mcp",)
    assert Config().feature("external_investigation") is False


# ----- finding a case ------------------------------------------------------------------------------------


def test_an_agent_finds_a_case_by_its_freescout_ticket_number(world):
    athena, cases = world
    assert {"find_case", "submit_investigation"} <= set(tools_for(person(athena, "kim"), athena))
    for number in ("4521", "#4521", 4521):
        text, error = run(athena, "kim", "find_case", ticket_number=number)
        assert not error, text
        found = json.loads(text)["cases"]
        assert [c["case_id"] for c in found] == [cases["fs"]] and found[0]["ticket_number"] == "4521" and found[0]["open"]


def test_an_agent_finds_a_case_by_conversation_id_or_crisp_session_id(world):
    athena, cases = world
    text, error = run(athena, "kim", "find_case", conversation_id="88123")
    assert not error and json.loads(text)["cases"][0]["case_id"] == cases["fs"]
    text, error = run(athena, "kim", "find_case", session_id="session_abc-123", connector="desk")
    assert not error and json.loads(text)["cases"][0]["case_id"] == cases["crisp"]
    text, error = run(athena, "kim", "find_case", session_id="session_abc-123", connector="crisp")  # not that helpdesk
    assert error and "No case" in text


def test_a_case_outside_the_callers_scope_is_not_found_and_the_refusal_is_audited(world):
    athena, cases = world
    outside, error = run(athena, "kim", "find_case", ticket_number="7777")
    never, _ = run(athena, "kim", "find_case", ticket_number="1")
    assert error and outside.replace("#7777", "#N") == never.replace("#1.", "#N.")  # the same words as a ticket Athena never saw
    refused = [a for a in audits(athena, "mcp.tool") if a.detail.get("refused") == "scope"]
    assert [(a.actor, a.case_id, a.detail["tool"]) for a in refused] == [("kim", cases["dokan"], "find_case")]
    text, error = run(athena, "kim", "submit_investigation", ticket_number="7777", **HANDOVER)
    assert error and "No case" in text
    text, error = run(athena, "kim", "submit_investigation", case_id=cases["dokan"], **HANDOVER)
    assert error and "unknown case" in text
    with athena.db.session() as s:
        assert s.scalars(select(Draft).where(Draft.case_id == cases["dokan"], Draft.kind != "ack")).first() is None
    assert len([a for a in audits(athena, "mcp.tool") if a.detail.get("refused") == "scope"]) == 3


def test_a_viewer_is_refused_and_the_refusal_is_audited(world):
    athena, cases = world
    assert "find_case" not in tools_for(person(athena, "vic"), athena)
    for name, args in (("find_case", {"ticket_number": "4521"}), ("submit_investigation", {"case_id": cases["fs"], **HANDOVER})):
        text, error = run(athena, "vic", name, **args)
        assert error and "isn't available to your role" in text
    assert [(a.actor, a.detail.get("tool"), a.detail.get("refused")) for a in audits(athena, "mcp.tool")] == \
        [("vic", "find_case", "role"), ("vic", "submit_investigation", "role")]


def test_a_submission_for_an_unknown_ticket_gives_a_clear_error(world):
    athena, _ = world
    text, error = run(athena, "kim", "submit_investigation", ticket_number="31337", **HANDOVER)
    assert error and "No case in Athena matches ticket #31337" in text
    text, error = run(athena, "kim", "submit_investigation", **HANDOVER)
    assert error and "ticket_number" in text
    text, error = run(athena, "kim", "submit_investigation", case_id="x" * 500, **HANDOVER)  # never breaks the audit row
    assert error
    assert [a.actor for a in audits(athena, "draft.created") if a.detail.get("kind") != "ack"] == []


# ----- the hand-over -------------------------------------------------------------------------------------


def test_a_submission_appears_as_a_pending_draft_with_its_assessment(world):
    athena, cases = world
    text, error = run(athena, "kim", "submit_investigation", ticket_number="4521", **HANDOVER)
    assert not error, text
    said = json.loads(text)
    assert said["case_id"] == cases["fs"] and said["status"] == "pending" and "1 link(s) were left out" in said["notes"][0]
    d = athena.dispatcher.get(said["draft_id"])
    assert d.kind == "reply" and d.created_by == "kim" and d.required_level == 3 and d.internal_summary == HANDOVER["summary"]
    assert d.evidence[1] == {"claim": "2.3 changed the cache key", "source": "GitHub klasio#412",
                             "link": "https://github.com/example/klasio/issues/412", "checked": True}
    assert d.evidence[2]["link"] is None  # a javascript: link never reaches a page
    handed = d.meta["investigation"]
    assert handed["source"] == "external_agent" and handed["submitted_by"] == "kim" and handed["client_id"] == "cli_test"
    assert d.meta["requested_by"] == "kim"  # held from auto-send like any draft a person asked for
    [sub] = audits(athena, "investigation.submitted")
    assert sub.actor == "kim" and sub.case_id == cases["fs"] and sub.detail["draft_id"] == d.id and sub.detail["links_dropped"] == 1
    assert [a.actor for a in audits(athena, "draft.created") if a.detail.get("kind") != "ack"] == ["kim"]

    c = TestClient(create_app(athena, run_loop=False))
    with c:
        assert c.post("/api/auth/login", json={"email": "kim@example.com", "password": PW}).status_code == 200
        api = c.get("/api/approvals").json()
        [row] = [x for x in api["drafts"] if x["id"] == d.id]
        assert row["investigation"]["suggested_tags"] == ["quiz", "cache"]
        assert row["sources"]["evidence"][1] == {"text": "2.3 changed the cache key", "url": "https://github.com/example/klasio/issues/412",
                                                 "source": "GitHub klasio#412", "checked": True}
        assert [k["id"] for k in row["sources"]["knowledge"]] == ["kb_0123456789ab"]
        page = c.get("/approvals").text
        assert "External agent" in page and "Could not confirm" in page and "Whether the customer is on 2.3.1" in page
        assert 'href="https://github.com/example/klasio/issues/412"' in page and "javascript:alert" not in page
        assert "Not checked" in page and "Suggested tags" in page
        case = c.get(f"/api/cases/{cases['fs']}").json()
        assert case["drafts_pending"][0]["investigation"]["id"] == handed["id"]


def test_untrusted_text_from_the_agent_is_shown_escaped(world):
    athena, cases = world
    evil = "<script>alert(1)</script>"
    text, error = run(athena, "kim", "submit_investigation", case_id=cases["fs"], summary=evil, body="Hi there",
                      evidence=[{"claim": evil, "source": evil}], unconfirmed=[evil], suggested_tags=[evil])
    assert not error, text
    c = TestClient(create_app(athena, run_loop=False))
    with c:
        c.post("/api/auth/login", json={"email": "kim@example.com", "password": PW})
        page = c.get("/approvals").text
    assert evil not in page and "&lt;script&gt;" in page


def test_a_submission_is_never_sent_before_a_person_approves(world):
    athena, cases = world
    channel = athena.connectors.get("desk")
    text, _ = run(athena, "kim", "submit_investigation", case_id=cases["fs"], **HANDOVER)
    d = athena.dispatcher.get(json.loads(text)["draft_id"])
    replies = lambda: [x for x in channel.sent if x.kind == "reply"]  # noqa: E731 - the case's acknowledgment went out on its own
    assert d.status == "pending" and replies() == []
    approved = asyncio.run(athena.dispatcher.approve(d.id, "kim", revision=d.revision, content_hash=d.content_hash))
    assert approved.status == "sent" and len(replies()) == 1 and "clear the quiz cache" in replies()[0].body


def test_a_submission_follows_the_same_gate_as_any_draft(world):
    athena, cases = world
    text, _ = run(athena, "kim", "submit_investigation", case_id=cases["fs"], **HANDOVER)
    handed = athena.dispatcher.get(json.loads(text)["draft_id"])
    run(athena, "kim", "draft_reply", case_id=cases["crisp"], body="Hi")
    with athena.db.session() as s:
        plain = s.scalars(select(Draft).where(Draft.case_id == cases["crisp"], Draft.kind == "reply")).one()
    assert (handed.required_level, handed.status, handed.kind) == (plain.required_level, plain.status, plain.kind)
    from athena.dispatch import DispatchError

    with pytest.raises(DispatchError):  # another team's engineer can't approve it, as with any draft
        asyncio.run(athena.dispatcher.approve(handed.id, "sam", revision=handed.revision, content_hash=handed.content_hash))


def test_the_agent_cannot_approve_its_own_submission_over_mcp(world):
    athena, cases = world
    text, _ = run(athena, "kim", "submit_investigation", case_id=cases["fs"], **HANDOVER)
    d = athena.dispatcher.get(json.loads(text)["draft_id"])
    text, error = run(athena, "kim", "approve_draft", draft_id=d.id, revision=d.revision)
    assert error and "a person approves it in Athena" in text
    assert athena.dispatcher.get(d.id).status == "pending"
    text, error = run(athena, "sam", "approve_draft", draft_id=d.id)  # out of scope: still "not found"
    assert error and "draft not found" in text
    edited = athena.dispatcher.edit(d.id, editor="kim", body="Hi Priya, edited.")
    assert edited.meta["investigation"]["id"] == d.meta["investigation"]["id"]
    assert run(athena, "kim", "approve_draft", draft_id=edited.id)[1]
    queue = json.loads(run(athena, "kim", "my_queue")[0])
    assert [x.get("from_external_agent") for x in queue["approvals"]] == [True]


def test_with_several_open_cases_on_one_ticket_the_agent_is_asked_to_pick(world):
    athena, cases = world
    with athena.db.session() as s:
        s.get(Case, cases["crisp"]).external_number = "4521"
    text, error = run(athena, "kim", "submit_investigation", ticket_number="4521", **HANDOVER)
    assert error and "2 open cases match" in text and cases["fs"] in text and cases["crisp"] in text


# ----- evidence in both shapes ---------------------------------------------------------------------------


def test_evidence_items_are_cleaned_and_both_shapes_read_the_same_way():
    kept, dropped = clean_evidence(["plain line", {"claim": "x" * 5000, "link": "data:text/html,hi", "checked": True}])
    assert kept[0] == "plain line" and len(kept[1]["claim"]) == 1000 and kept[1]["link"] is None and dropped == 1
    with pytest.raises(ValueError):
        clean_evidence([{"claim": "a", "run": "rm -rf"}])
    assert evidence_view("https://example.com/a")["url"] == "https://example.com/a"
    assert evidence_view({"claim": "c", "source": "kb_0123456789ab", "link": "https://e.com"})["source"] == "kb_0123456789ab"
    assert "kb_0123456789ab" in evidence_text({"claim": "c", "source": "kb_0123456789ab"})


def test_the_full_mcp_flow_lists_the_new_tools_for_a_reviewer(world, monkeypatch):
    import test_remote_mcp as base

    monkeypatch.setattr(base, "PW", PW)
    athena, cases = world
    c = TestClient(create_app(athena, run_loop=False))
    with c:
        tokens = base.connect(c, "kim")
        mcp = base.Mcp(c, tokens["access_token"])
        assert {"find_case", "submit_investigation"} <= set(mcp.tools())
        text, error = mcp.call("find_case", ticket_number="4521")
        assert not error and cases["fs"] in text
        text, error = mcp.call("submit_investigation", ticket_number="4521", **HANDOVER)
        assert not error, text
    d = athena.dispatcher.get(json.loads(text)["draft_id"])
    assert d.meta["investigation"]["client"] == "Claude Code" and d.created_by == "kim"


def test_when_a_product_queues_draft_reply_for_approval_the_queued_card_is_already_marked(world):
    athena, cases = world
    athena.config.features["product_levels"] = True
    klasio = next(p for p in athena.products.all() if p.slug == "klasio")
    athena.levels.set(klasio.id, "draft_reply", 3, actor="ada", note="Klasio replies are asked for first")
    told: list[str] = []
    real_submit = athena.dispatcher.submit

    async def submit(draft, *a, **kw):  # what the team is told is read at this moment, before submit() returns
        told.append((athena.dispatcher.get(draft.id).meta or {}).get("investigation", {}).get("source"))
        return await real_submit(draft, *a, **kw)

    athena.dispatcher.submit = submit
    text, error = run(athena, "kim", "submit_investigation", case_id=cases["fs"], **HANDOVER)
    assert not error, text
    action = athena.dispatcher.get(json.loads(text)["draft_id"])
    assert action.kind == "action" and told == ["external_agent"]
    text, error = run(athena, "kim", "approve_draft", draft_id=action.id, revision=action.revision)
    assert error and "a person approves it in Athena" in text
    asyncio.run(athena.dispatcher.approve(action.id, "ada", revision=action.revision, content_hash=action.content_hash))
    with athena.db.session() as s:
        reply = s.scalars(select(Draft).where(Draft.case_id == cases["fs"], Draft.kind == "reply")).one()
    assert reply.status == "pending" and reply.meta["investigation"]["id"] == action.meta["investigation"]["id"]
