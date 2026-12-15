from __future__ import annotations

from athena.redact import redact


def pid(athena, name):
    athena.products.sync([name])
    return athena.products.find(name).id


def test_search_returns_verified_with_citations(athena):
    hosting = pid(athena, "Hosting")
    athena.knowledge.add("Backups fail: disk quota exceeded", "Lower retention, clean archives.", status="verified",
                         product="hosting", version="2.4", source="docs/backups.md")
    athena.knowledge.add("Unreviewed theory about backups", "Maybe cron?", status="proposed", product_id=hosting)
    hits = athena.knowledge.search("backup disk quota")
    assert [h["title"] for h in hits] == ["Backups fail: disk quota exceeded"]
    assert hits[0]["id"].startswith("kb_") and hits[0]["source"] == "docs/backups.md" and hits[0]["version"] == "2.4"
    assert hits[0]["product_id"] == hosting and hits[0]["product"] == "Hosting"
    assert len(athena.knowledge.search("backup", include_proposed=True)) == 2


def test_customer_scoped_knowledge_never_leaks(athena):
    athena.knowledge.add("Acme custom nginx rules", "Acme uses a custom nginx include.", status="verified", customer_id="cus_acme",
                         product_id=pid(athena, "Hosting"))
    assert athena.knowledge.search("nginx") == []
    assert athena.knowledge.search("nginx", customer_id="cus_other") == []
    assert len(athena.knowledge.search("nginx", customer_id="cus_acme")) == 1


def test_every_entry_belongs_to_one_product(athena):
    """Knowledge is per product: an entry without a product, or with one that doesn't exist, is refused in words."""
    import pytest

    from athena.knowledge import NO_PRODUCT, KnowledgeError

    with pytest.raises(KnowledgeError, match="belongs to a product"):
        athena.knowledge.add("Loose fact", "No product.", status="verified")
    with pytest.raises(KnowledgeError, match="no product called “Nope”"):
        athena.knowledge.add("Loose fact", "Unknown product.", product="Nope")
    hosting = pid(athena, "Hosting")
    by_name = athena.knowledge.add("By name", "x", product="hosting")
    by_id = athena.knowledge.add("By id", "x", product_id=hosting)
    assert by_name.product_id == by_id.product_id == hosting and by_name.product is None  # the id, not text
    assert "belongs to a product" in NO_PRODUCT


def test_search_reads_one_product_or_the_products_allowed(athena):
    """A case or chat about a product reads that product's entries only; otherwise the products someone may see. An
    older entry with no product is never returned."""
    from athena.db import Knowledge

    hosting, commerce = pid(athena, "Hosting"), pid(athena, "Commerce")
    athena.knowledge.add("Checkout errors", "Clear the cart cache.", status="verified", product="commerce")
    athena.knowledge.add("Checkout on hosting", "Checkout pages need PHP 8.", status="verified", product_id=hosting)
    with athena.db.session() as s:  # an older entry from before knowledge was per product
        s.add(Knowledge(org_id="test", title="Checkout everywhere", body="Old checkout advice.", status="verified"))

    def titles(**kw):
        return sorted(h["title"] for h in athena.knowledge.search("checkout", **kw))

    assert titles(product_id=commerce) == ["Checkout errors"]
    assert titles(product_id=hosting) == ["Checkout on hosting"]
    assert titles() == ["Checkout errors", "Checkout on hosting"]  # every product, never the unassigned one
    assert titles(products={hosting}) == ["Checkout on hosting"]
    assert titles(products=set()) == []


def test_an_admin_moves_an_unassigned_entry_into_a_product(athena):
    from athena.db import Knowledge
    from athena.db_sources import KnowledgeReview

    hosting = pid(athena, "Hosting")
    with athena.db.session() as s:
        k = Knowledge(org_id="test", title="Cron runs at 2am", body="Backups run from cron at 2am.", status="needs_review")
        s.add(k)
        s.flush()
        s.add(KnowledgeReview(knowledge_id=k.id, reason="page_changed"))
        kid = k.id
    assert athena.knowledge.search("cron", include_proposed=True) == []
    athena.knowledge.assign(kid, hosting, "ada")
    with athena.db.session() as s:
        assert s.get(Knowledge, kid).product_id == hosting
        assert s.query(KnowledgeReview).filter_by(knowledge_id=kid).one().product_id == hosting  # its review moves too
    athena.knowledge.edit(kid, title="Cron runs at 2am", body="Backups run from cron at 2am UTC.", actor="ada")  # indexes it
    assert [h["id"] for h in athena.knowledge.search("cron", product_id=hosting, include_proposed=True)] == [kid]


def test_redaction():
    text = ("password: hunter2\nghp_" + "a" * 36 + "\nAKIAABCDEFGHIJKLMNOP\ncard 4242 4242 4242 4242\n"
            "order 1698576000000\ndefine('DB_PASSWORD', 's3cret');")
    out = redact(text)
    for secret in ("hunter2", "ghp_aaaa", "AKIAABCDEFGHIJKLMNOP", "4242 4242 4242 4242", "s3cret"):
        assert secret not in out
    assert "1698576000000" in out  # not a card: fails the Luhn check


def test_openai_keys_are_redacted():
    assert "sk-proj-" not in redact("key sk-proj-abcdefghijklmnopqrstuvwxyz0123")
    assert "abcdefghijklmnopqrstuvwx" not in redact("OPENAI sk-abcdefghijklmnopqrstuvwx123456")


def test_log_lines_lose_secrets_athena_never_saw(athena, caplog):
    import logging

    with caplog.at_level(logging.WARNING, logger="athena.test"):
        logging.getLogger("athena.test").warning("provider said %s", "bad key sk-proj-abcdefghijklmnopqrstuvwxyz0123")
    assert "abcdefghijklmnopqrstuvwxyz" not in caplog.text and "[REDACTED API KEY]" in caplog.text


async def test_a_runs_stored_task_is_redacted(athena):
    from sqlalchemy import select

    from athena.db import AgentRun

    from conftest import FakeClient, response, text_block

    athena.brain.provider._client = FakeClient([response(text_block("ok"))])
    await athena.ask("the customer pasted ghp_abcdefghijklmnopqrstuvwxyz0123 in the ticket")
    with athena.db.session() as s:
        task = s.scalars(select(AgentRun)).one().task
    assert "ghp_" not in task and "[REDACTED GITHUB TOKEN]" in task


def test_a_logged_traceback_loses_secrets_too(athena):
    import io
    import logging

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    logger = logging.getLogger("athena.test.traceback")
    logger.addHandler(handler)
    try:
        try:
            raise RuntimeError("401 for key sk-proj-abcdefghijklmnopqrstuvwxyz0123")
        except RuntimeError:
            logger.exception("provider call failed")
    finally:
        logger.removeHandler(handler)
    out = stream.getvalue()
    assert "Traceback" in out and "RuntimeError" in out
    assert "abcdefghijklmnopqrstuvwxyz" not in out and "[REDACTED API KEY]" in out
