"""Hybrid knowledge search: RRF, embeddings, re-embedding on change, tenancy filters on vector hits, fallback."""

from __future__ import annotations

import json
import os
import re

import httpx
import pytest

from athena.config import EmbeddingsConfig
from athena.db import Knowledge, now
from athena.hybrid import HybridSearch, MemoryVectorIndex, OpenAICompatibleEmbedder, rrf
from athena.runtime import Athena
from athena.tooling import ToolContext

from conftest import FakeClient, make_config, message_event

CONCEPTS = {
    "access": ("login", "log", "sign", "signin", "password", "locked", "account", "2fa"),
    "money": ("refund", "money", "charge", "charged", "payment", "billing", "invoice"),
    "speed": ("slow", "fast", "speed", "performance", "loading", "lag"),
}


class ConceptEmbedder:
    """Meaning without a model: one dimension per concept, counted from the words."""

    model = "concepts-v1"

    def __init__(self) -> None:
        self.calls = 0
        self.fail = False

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        if self.fail:
            raise RuntimeError("embeddings endpoint is down")
        out = []
        for t in texts:
            words = re.findall(r"[a-z0-9]+", t.lower())
            out.append([sum(w in vocab for w in words) + 0.01 for vocab in CONCEPTS.values()])
        return out


def test_reciprocal_rank_fusion():
    assert rrf([["a", "b", "c"], ["c", "a", "d"]]) == ["a", "c", "b", "d"]
    assert rrf([["a", "a", "b"], []]) == ["a", "b"]  # duplicates count once
    assert rrf([["x"], ["y"]]) == ["x", "y"]  # a tie keeps first-seen order
    assert rrf([]) == []


@pytest.fixture
def hybrid(tmp_path):
    athena = Athena(make_config(tmp_path, features={"hybrid_search": True}), client=FakeClient([]))
    embedder = ConceptEmbedder()
    athena.hybrid = HybridSearch(athena, index=MemoryVectorIndex(athena), embedder=embedder)
    athena.products.sync(["Hosting", "Shop"])
    kb = athena.knowledge
    entries = {
        "reset": kb.add("Reset a forgotten password", "Use the 'Forgot password' link on the login page.", status="verified", product="Hosting"),
        "refund": kb.add("Refund policy", "Refunds within 30 days of payment, to the original card.", status="verified", product="Hosting"),
        "cache": kb.add("Speed up a slow site", "Turn on page caching under Settings > Performance.", status="verified", product="Hosting"),
        "draft": kb.add("Unreviewed: 2FA lockout", "Disable 2FA from the account page.", status="proposed", product="Hosting"),
        "private": kb.add("Acme's custom SSO", "Their login goes through Okta; reset it there.", status="verified", customer_id="cus_acme",
                          product="Hosting"),
        "shop": kb.add("Shop accounts", "Shoppers log on with a magic link; no password needed.", status="verified", product="Shop"),
    }
    return athena, embedder, entries


async def test_another_products_entries_take_no_place_in_global_search(hybrid):
    athena, embedder, kb = hybrid
    for i in range(50):
        athena.knowledge.add(f"Shop password {i}", "password password login", status="verified", product="Shop")
    while await athena.hybrid.tick():
        pass
    with athena.db.session() as s:
        hosting = s.get(Knowledge, kb["reset"].id).product_id
    found = await athena.hybrid.by_meaning("password login", products={hosting}, limit=10)
    assert found[0] == kb["reset"].id and not {kb["shop"].id, kb["private"].id} & set(found)
    before = embedder.calls
    assert await athena.hybrid.by_meaning("password login", products=set(), limit=10) == [] and embedder.calls == before


async def test_finds_by_meaning_what_full_text_misses(hybrid):
    athena, embedder, kb = hybrid
    assert await athena.hybrid.tick() == 6  # verified and proposed entries, the customer's own one too: filters apply at search
    hosting = kb["reset"].product_id
    assert athena.knowledge.search("can't sign in", product_id=hosting) == []  # no shared words
    hits = await athena.hybrid.search("can't sign in", product_id=hosting)
    assert hits[0]["id"] == kb["reset"].id and hits[0]["matched_by"] == "meaning"
    both = await athena.hybrid.search("refund payment")
    assert both[0]["id"] == kb["refund"].id and both[0]["matched_by"] == "both"


async def test_vector_hits_obey_the_same_filters(hybrid):
    athena, embedder, kb = hybrid
    await athena.hybrid.tick()
    ids = [h["id"] for h in await athena.hybrid.search("login password locked", limit=10)]
    assert kb["private"].id not in ids and kb["draft"].id not in ids  # another customer's entry, an unreviewed one
    mine = [h["id"] for h in await athena.hybrid.search("login password locked", customer_id="cus_acme", limit=10)]
    assert kb["private"].id in mine and kb["draft"].id not in mine
    other = [h["id"] for h in await athena.hybrid.search("login password locked", customer_id="cus_other", limit=10)]
    assert kb["private"].id not in other
    with_drafts = [h["id"] for h in await athena.hybrid.search("2fa locked out", include_proposed=True, limit=10)]
    assert kb["draft"].id in with_drafts
    hosting, shop = kb["reset"].product_id, kb["shop"].product_id
    assert kb["shop"].id in ids  # no product given: every product
    one = [h["id"] for h in await athena.hybrid.search("login password locked", product_id=hosting, limit=10)]
    assert kb["reset"].id in one and kb["shop"].id not in one, "a product's search never returns another product's entry"
    assert [h["id"] for h in await athena.hybrid.search("can't sign in", products={shop}, limit=10)] == [kb["shop"].id]


async def test_changed_entries_are_embedded_again(hybrid):
    athena, embedder, kb = hybrid
    await athena.hybrid.tick()
    assert await athena.hybrid.tick() == 0
    index = athena.hybrid.index
    speed_before = index.vectors[kb["cache"].id][0][2]
    with athena.db.session() as s:
        entry = s.get(Knowledge, kb["cache"].id)
        entry.title, entry.body, entry.updated_at = "Receipts", "Billing receipts are emailed monthly.", now()
    assert await athena.hybrid.tick() == 1
    assert speed_before > 1 and index.vectors[kb["cache"].id][0][2] < 0.1  # the new text's meaning, not the old one's


async def test_falls_back_to_full_text_when_embedding_fails(hybrid):
    athena, embedder, kb = hybrid
    await athena.hybrid.tick()
    embedder.fail = True
    hits = await athena.hybrid.search("refund policy")
    assert [h["id"] for h in hits] == [kb["refund"].id] and hits[0]["matched_by"] == "text"


async def test_the_tool_uses_hybrid_search_only_when_enabled(hybrid, tmp_path):
    athena, embedder, kb = hybrid
    await athena.hybrid.tick()
    case_id = (await athena.ingest(message_event(body="Locked out", product="Hosting"))).case_id
    out = await athena.toolbox.call("search_knowledge", {"query": "cannot sign in"}, ToolContext(case_id=case_id))
    assert kb["reset"].id in out.content and kb["shop"].id not in out.content, "the case's product only"
    asked = await athena.toolbox.call("search_knowledge", {"query": "cannot sign in", "product": "Shop"}, ToolContext(case_id=case_id))
    assert kb["shop"].id not in asked.content, "naming another product doesn't reach past the case's"

    sqlite_only = Athena(make_config(tmp_path / "plain", features={"hybrid_search": True}), client=FakeClient([]))
    assert not sqlite_only.hybrid.enabled  # SQLite without a vector index: full-text only
    off = Athena(make_config(tmp_path / "off"), client=FakeClient([]))
    assert not off.hybrid.enabled and await off.hybrid.tick() is None


async def test_openai_compatible_embedder(monkeypatch):
    monkeypatch.setenv("EMBED_KEY", "sk-test")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"data": [{"index": 1, "embedding": [0, 1]}, {"index": 0, "embedding": [1, 0]}]})

    cfg = EmbeddingsConfig(base_url="http://localhost:11434/v1/", model="nomic-embed-text", api_key_env="EMBED_KEY", dimensions=2)
    vectors = await OpenAICompatibleEmbedder(cfg, transport=httpx.MockTransport(handler)).embed(["a", "b"])
    assert vectors == [[1.0, 0.0], [0.0, 1.0]]  # back in input order
    [req] = seen
    assert str(req.url) == "http://localhost:11434/v1/embeddings" and req.headers["Authorization"] == "Bearer sk-test"
    assert json.loads(req.content) == {"model": "nomic-embed-text", "input": ["a", "b"], "dimensions": 2}


@pytest.mark.skipif(not os.environ.get("ATHENA_TEST_PG_URL"), reason="set ATHENA_TEST_PG_URL to a PostgreSQL with pgvector")
async def test_pgvector_end_to_end(tmp_path):  # pragma: no cover - needs a database
    from athena.db import Database
    from athena.hybrid import PgVectorIndex, ensure_pgvector

    db = Database(os.environ["ATHENA_TEST_PG_URL"])
    athena = Athena(make_config(tmp_path, features={"hybrid_search": True}), client=FakeClient([]), db=db)
    assert ensure_pgvector(db.engine)
    embedder = ConceptEmbedder()
    athena.hybrid = HybridSearch(athena, index=PgVectorIndex(db.engine), embedder=embedder)
    athena.products.sync(["Hosting"])
    entry = athena.knowledge.add("Reset a forgotten password", "Use the login page.", status="verified", product="Hosting")
    await athena.hybrid.tick()
    hits = await athena.hybrid.search("cannot sign in")
    assert hits and hits[0]["id"] == entry.id
    assert await athena.hybrid.by_meaning("cannot sign in", products={entry.product_id}, limit=3) == [entry.id]
    assert await athena.hybrid.by_meaning("cannot sign in", products={"prd_other"}, limit=3) == []
    with db.session() as s:
        s.delete(s.get(Knowledge, entry.id))
