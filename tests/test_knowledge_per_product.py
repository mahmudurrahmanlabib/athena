"""The knowledge base is per product (round 8): every new entry belongs to one product, derived from the case, chat or
source or else named; searches for a case or chat read that product's entries only; older entries with no product wait
under Unassigned. The migration (1002) moves the product named as text to products.id."""

from __future__ import annotations

import argparse
import importlib
import json
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select, text

from athena import cli
from athena.acp.server import _product
from athena.db import Case, Database, Knowledge, Product, SchemaMigration
from athena.db_sources import KnowledgeReview, ProductSource, SourcePage
from athena.events import InboundEvent
from athena.identity import CLI
from athena.migrations import run as run_migrations
from athena.runtime import Athena
from athena.tooling import ToolContext

from conftest import FakeClient, make_config, message_event


@pytest.fixture
def athena(tmp_path) -> Athena:
    return Athena(make_config(tmp_path, products=["Klasio", "Dokan"]), client=FakeClient([]))


def pid(athena: Athena, name: str) -> str:
    return athena.products.find(name).id


# ----- the migration ---------------------------------------------------------------------------------------------------


def test_the_migration_moves_product_names_to_product_ids(tmp_path):
    db = Database(f"sqlite:///{tmp_path / 'old.db'}")
    db.create_all()
    with db.session() as s:
        klasio, dokan = Product(slug="klasio", name="Klasio LMS"), Product(slug="dokan", name="Dokan")
        s.add_all([klasio, dokan])
        s.flush()
        case = Case(org_id="o", title="Quiz", product_id=klasio.id)
        s.add(case)
        s.flush()
        src = ProductSource(product_id=dokan.id, kind="docs", url="https://docs.dokan.example/")
        s.add(src)
        s.flush()
        rows = {
            "slug": Knowledge(org_id="o", title="a", body="a", product="klasio"),
            "name": Knowledge(org_id="o", title="b", body="b", product="klasio lms"),  # a name, in another case
            "id": Knowledge(org_id="o", title="c", body="c", product=dokan.id),
            "kept": Knowledge(org_id="o", title="d", body="d", product="Klasio LMS", product_id=dokan.id),  # an id wins
            "onboarding": Knowledge(org_id="o", title="e", body="e", source="onboarding:dokan"),
            "page": Knowledge(org_id="o", title="f", body="f"),
            "cases": Knowledge(org_id="o", title="g", body="g", case_ids=[case.id, "case_gone"]),
            "unknown": Knowledge(org_id="o", title="h", body="h", product="Retired product"),
            "nothing": Knowledge(org_id="o", title="i", body="i"),
            "dangling": Knowledge(org_id="o", title="j", body="j", product_id="prd_deleted"),
        }
        s.add_all(rows.values())
        s.flush()
        s.add(SourcePage(source_id=src.id, url="https://docs.dokan.example/a", knowledge_id=rows["page"].id))
        s.add(KnowledgeReview(knowledge_id=rows["slug"].id, reason="page_changed"))
        ids = {k: v.id for k, v in rows.items()}
        klasio_id, dokan_id = klasio.id, dokan.id
    with db.session() as s:
        s.execute(text("DELETE FROM schema_migrations WHERE id = '1002_knowledge_per_product'"))
    assert run_migrations(db) == ["1002_knowledge_per_product"]
    with db.session() as s:
        got = {k: s.get(Knowledge, i).product_id for k, i in ids.items()}
        review = s.scalars(select(KnowledgeReview)).one()
        assert "1002_knowledge_per_product" in set(s.scalars(select(SchemaMigration.id)))
    assert got == {"slug": klasio_id, "name": klasio_id, "id": dokan_id, "kept": dokan_id, "onboarding": dokan_id, "page": dokan_id,
                   "cases": klasio_id, "unknown": None, "nothing": None, "dangling": None}
    assert review.product_id == klasio_id
    importlib.import_module("athena.migrations.1002_knowledge_per_product").upgrade(db.engine)  # safe to run twice


# ----- every way in names a product ------------------------------------------------------------------------------------


async def test_proposed_knowledge_goes_in_the_case_or_chat_product(athena):
    klasio, dokan = pid(athena, "Klasio"), pid(athena, "Dokan")
    case_id = (await athena.ingest(message_event("Quiz broke", product="Klasio"))).case_id
    out = await athena.toolbox.call("propose_knowledge", {"title": "Quiz cache", "body": "Clear it.", "product": "Dokan"},
                                    ToolContext(case_id=case_id, origin="proactive"))
    assert not out.is_error and "for Klasio" in out.content
    chat = await athena.toolbox.call("propose_knowledge", {"title": "Payouts", "body": "Fridays."},
                                     ToolContext(origin="proactive", product_id=dokan))
    named = await athena.toolbox.call("propose_knowledge", {"title": "Vendors", "body": "Re-save.", "product": "dokan"},
                                      ToolContext(origin="proactive"))
    refused = await athena.toolbox.call("propose_knowledge", {"title": "Loose", "body": "Which product?"}, ToolContext(origin="proactive"))
    assert not chat.is_error and not named.is_error
    assert refused.is_error and "belongs to a product" in refused.content and "Klasio" in refused.content and "Dokan" in refused.content
    with athena.db.session() as s:
        made = {k.title: k for k in s.scalars(select(Knowledge))}
    assert made["Quiz cache"].product_id == klasio and made["Quiz cache"].case_ids == [case_id]
    assert made["Payouts"].product_id == dokan and made["Vendors"].product_id == dokan and "Loose" not in made


async def test_with_one_product_athena_proposes_into_it(tmp_path):
    athena = Athena(make_config(tmp_path, products=["Klasio"]), client=FakeClient([]))
    out = await athena.toolbox.call("propose_knowledge", {"title": "Fact", "body": "x"}, ToolContext(origin="proactive"))
    assert not out.is_error and "for Klasio" in out.content


async def test_a_chat_about_a_product_searches_its_knowledge_only(athena):
    klasio, dokan = pid(athena, "Klasio"), pid(athena, "Dokan")
    athena.knowledge.add("Klasio exports", "Export grades as CSV.", status="verified", product_id=klasio)
    athena.knowledge.add("Dokan exports", "Export orders as CSV.", status="verified", product_id=dokan)

    async def titles(ctx: ToolContext, **i: Any) -> list[str]:
        out = await athena.toolbox.call("search_knowledge", {"query": "export csv", **i}, ctx)
        return sorted(h["title"] for h in json.loads(out.content)) if out.content.startswith("[") else []

    assert await titles(ToolContext(origin="proactive", product_id=dokan)) == ["Dokan exports"]
    assert await titles(ToolContext(origin="proactive", product_id=dokan), product="Klasio") == ["Dokan exports"]
    assert await titles(ToolContext(origin="proactive"), product="Klasio") == ["Klasio exports"]
    assert await titles(ToolContext(origin="proactive")) == ["Dokan exports", "Klasio exports"]
    unknown = await athena.toolbox.call("search_knowledge", {"query": "export", "product": "Nope"}, ToolContext(origin="proactive"))
    assert unknown.is_error and "no product “Nope”" in unknown.content


async def test_a_chat_product_reaches_the_tools_only_when_the_person_may_see_it(tmp_path, monkeypatch):
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    athena = Athena(make_config(tmp_path, products=["Klasio", "Dokan"], features={"accounts": True, "team_scope": True}),
                    client=FakeClient([]))
    user, _ = athena.accounts.create(email="sam@example.com", role="support_engineer", by=CLI)
    team = athena.access.create_team("Klasio squad", by=CLI)
    athena.access.set_members(team.id, [user.id], by=CLI)
    athena.access.set_products(team.id, [pid(athena, "Klasio")], by=CLI)
    seen: list[ToolContext] = []

    async def fake_run(prompt: str, *, ctx: ToolContext, **kw: Any) -> Any:
        seen.append(ctx)
        return SimpleNamespace(text="ok", messages=[], queued_drafts=[])

    monkeypatch.setattr(athena.brain, "run", fake_run)
    # a chat app chat runs on the person's own AI (round 8); which AI thinks doesn't matter here, the product does
    from athena import ai_connections
    monkeypatch.setattr(ai_connections, "for_chat", lambda athena, operator, model_id, origin=None: (model_id, None))
    await athena.ask("hi", operator=user.id, product_id=pid(athena, "Klasio"), origin="acp")
    await athena.ask("hi", operator=user.id, product_id=pid(athena, "Dokan"), origin="acp")
    await athena.ask("hi", operator=user.id, product_id="prd_nope", origin="acp")
    assert [c.product_id for c in seen] == [pid(athena, "Klasio"), None, None]
    dokan_case = (await athena.ingest(message_event("Payout missing", product="Dokan"))).case_id
    out = await athena.toolbox.call("propose_knowledge", {"title": "Payouts", "body": "Fridays.", "case_id": dokan_case},
                                    ToolContext(origin="acp", operator=user.id))
    assert out.is_error and "unknown case" in out.content, "another team's case is no way into its product's knowledge"


def test_the_chat_app_names_the_product_in_acp_meta():
    assert _product({"_meta": {"athena": {"person": "sam", "product": "prd_1"}}}) == "prd_1"
    assert _product({"_meta": {"athena": {"person": "sam"}}}) is None
    assert _product({"_meta": "x"}) is None and _product({}) is None and _product({"_meta": {"athena": {"product": " "}}}) is None


def test_athena_kb_add_needs_a_product(athena, tmp_path, monkeypatch, capsys):
    doc = tmp_path / "backups.md"
    doc.write_text("# Backups\n\nNightly at 02:00.")
    monkeypatch.setattr(cli, "_athena", lambda args: athena)
    with pytest.raises(SystemExit, match="no product “Hosting”.*use one of dokan, klasio"):
        cli.cmd_kb_add(argparse.Namespace(paths=[str(doc)], product="Hosting", version=None, kind="doc"))
    cli.cmd_kb_add(argparse.Namespace(paths=[str(doc)], product="klasio", version=None, kind="doc"))
    assert "Added 1 verified knowledge entries to Klasio." in capsys.readouterr().out
    with athena.db.session() as s:
        assert s.scalars(select(Knowledge)).one().product_id == pid(athena, "Klasio")
    with pytest.raises(SystemExit):  # argparse: --product is required
        cli.main(["kb", "add", str(doc)])


async def test_release_notes_are_knowledge_of_their_product(athena):
    def release(n: int, **payload: Any) -> InboundEvent:
        return InboundEvent(event_type="release.published", source="github", idempotency_key=f"rel{n}",
                            payload={"repo": "acme/x", "tag": f"v{n}", "body": "Fixes", "url": f"https://x/{n}", **payload})

    await athena.ingest(release(1, product="Dokan"))
    await athena.ingest(release(2))  # no product named, no repo linked: the case opens, no knowledge entry
    with athena.db.session() as s:
        entries = list(s.scalars(select(Knowledge)))
        cases = list(s.scalars(select(Case).where(Case.kind == "release")))
    assert [(k.title, k.product_id) for k in entries] == [("Release acme/x v1", pid(athena, "Dokan"))] and len(cases) == 2


def test_learning_skips_corrections_for_cases_with_no_product(athena):
    from athena.db_learning import DraftEdit

    athena.learning._correction(DraftEdit(case_id=None, product_id=None, original="Costs 10 USD.", final="Costs 20 USD."), None)
    athena.learning._correction(DraftEdit(case_id="case_x", product_id=pid(athena, "Klasio"), original="Costs 10 USD.",
                                          final="Costs 20 USD."), None)
    with athena.db.session() as s:
        assert [(k.kind, k.product_id) for k in s.scalars(select(Knowledge))] == [("correction", pid(athena, "Klasio"))]


def test_morning_has_a_knowledge_item_per_product(tmp_path):
    from athena import morning
    from athena.identity import Principal

    athena = Athena(make_config(tmp_path, products=["Klasio", "Dokan"]), client=FakeClient([]))
    athena.knowledge.add("A", "a", status="proposed", product="Klasio")
    athena.knowledge.add("B", "b", status="proposed", product="Klasio")
    athena.knowledge.add("C", "c", status="proposed", product="Dokan")
    with athena.db.session() as s:
        s.add(Knowledge(org_id="test", title="Old", body="o", status="proposed"))  # no product: not counted
    lead = athena.identity.get("lead") or Principal(id="lead", role="lead", max_level=4)
    items = [it for it in morning.needs_you(athena, lead) if it.kind == "knowledge"]
    assert sorted((it.product_id, it.extra["count"], it.title) for it in items) == sorted([
        (pid(athena, "Klasio"), 2, "Verify 2 proposed knowledge entries for Klasio"),
        (pid(athena, "Dokan"), 1, "Verify 1 proposed knowledge entry for Dokan")])
    day = morning.morning(athena, lead, project_id=pid(athena, "Dokan"))
    assert [it["title"] for it in day["needs_you"] if it["kind"] == "knowledge"] == ["Verify 1 proposed knowledge entry for Dokan"]


def test_auto_send_needs_citations_from_the_cases_product(athena):
    from athena.autosend import _routine
    from athena.db import Draft

    klasio_kb = athena.knowledge.add("Klasio fact", "x", status="verified", product="Klasio")
    dokan_kb = athena.knowledge.add("Dokan fact", "x", status="verified", product="Dokan")
    case = Case(org_id="test", product_id=pid(athena, "Klasio"))

    def why(kid: str) -> Any:
        return _routine(athena.db, Draft(body="ok", evidence=[kid]), case, athena.config)

    assert why(klasio_kb.id) is None
    assert why(dokan_kb.id) == ("unverified_citation", f"{dokan_kb.id} is another product's.")


# ----- search ranks within the product asked about ---------------------------------------------------------------------


def test_one_big_product_does_not_crowd_out_another(athena):
    klasio, dokan = pid(athena, "Klasio"), pid(athena, "Dokan")
    for n in range(60):
        athena.knowledge.add(f"Refund rule {n}", f"Refund refund refund within {n} days.", status="verified", product_id=klasio)
    only = athena.knowledge.add("Dokan refunds", "A vendor can issue a refund from the order page.", status="verified", product_id=dokan)
    hits = athena.knowledge.search("refund", product_id=dokan)
    assert [h["id"] for h in hits] == [only.id]
    assert len(athena.knowledge.search("refund", product_id=klasio, limit=6)) == 6
    assert len(athena.knowledge.search("refund", products=[dokan], limit=6)) == 1


def test_a_bengali_query_finds_a_bengali_entry(athena):
    entry = athena.knowledge.add("পাসওয়ার্ড রিসেট", "পাসওয়ার্ড রিসেট করতে লগইন পৃষ্ঠায় যান।", status="verified",
                                 product_id=pid(athena, "Klasio"))
    athena.knowledge.add("Remboursement", "Le remboursement est effectué après vérification.", status="verified",
                         product_id=pid(athena, "Klasio"))
    assert [h["id"] for h in athena.knowledge.search("আমার পাসওয়ার্ড কীভাবে রিসেট করব?")] == [entry.id]
    assert [h["title"] for h in athena.knowledge.search("vérification effectuée")] == ["Remboursement"]


def test_stopwords_do_not_drive_ranking(athena):
    klasio = pid(athena, "Klasio")
    chatty = athena.knowledge.add("How can you help", "What can you do for me? Please tell me how this works, thanks.", status="verified",
                                  product_id=klasio)
    answer = athena.knowledge.add("Invoices", "Download invoices from Billing.", status="verified", product_id=klasio)
    hits = athena.knowledge.search("Hello, how can I download my invoices please? Thanks")
    assert [h["id"] for h in hits] == [answer.id]
    # a question made only of common words still searches with them
    assert [h["id"] for h in athena.knowledge.search("what can you do")] == [chatty.id]
    # quotes and FTS operators in a question are plain text
    assert athena.knowledge.search('"invoices" OR NEAR(x) AND *') and athena.knowledge.search('"""') == []


def test_a_rejected_entry_leaves_the_search_index_and_returns_when_restored(athena):
    entry = athena.knowledge.add("Coupons", "Coupons stack with sales.", status="verified", product_id=pid(athena, "Klasio"))

    def indexed() -> int:
        with athena.db.session() as s:
            return s.execute(text("SELECT count(*) FROM knowledge_fts WHERE kid = :k"), {"k": entry.id}).scalar_one()

    for gone in ("rejected", "deprecated"):
        athena.knowledge.set_status(entry.id, gone, "lead")
        assert indexed() == 0 and athena.knowledge.search("coupons", include_proposed=True) == []
        athena.knowledge.edit(entry.id, title="Coupons", body="Coupons stack with sales, edited.", actor="lead")
        assert indexed() == 0  # an edit doesn't put it back
        athena.knowledge.set_status(entry.id, "verified", "lead")
        assert indexed() == 1 and [h["id"] for h in athena.knowledge.search("coupons")] == [entry.id]
