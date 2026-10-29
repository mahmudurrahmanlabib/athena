from __future__ import annotations

from athena.redact import redact


def test_search_returns_verified_with_citations(athena):
    athena.knowledge.add("Backups fail: disk quota exceeded", "Lower retention, clean archives.", status="verified",
                         product="hosting", version="2.4", source="docs/backups.md")
    athena.knowledge.add("Unreviewed theory about backups", "Maybe cron?", status="proposed")
    hits = athena.knowledge.search("backup disk quota")
    assert [h["title"] for h in hits] == ["Backups fail: disk quota exceeded"]
    assert hits[0]["id"].startswith("kb_") and hits[0]["source"] == "docs/backups.md" and hits[0]["version"] == "2.4"
    assert len(athena.knowledge.search("backup", include_proposed=True)) == 2


def test_customer_scoped_knowledge_never_leaks(athena):
    athena.knowledge.add("Acme custom nginx rules", "Acme uses a custom nginx include.", status="verified", customer_id="cus_acme")
    assert athena.knowledge.search("nginx") == []
    assert athena.knowledge.search("nginx", customer_id="cus_other") == []
    assert len(athena.knowledge.search("nginx", customer_id="cus_acme")) == 1


def test_product_filter(athena):
    athena.knowledge.add("Checkout errors", "Clear the cart cache.", status="verified", product="commerce")
    assert athena.knowledge.search("checkout", product="hosting") == []
    assert athena.knowledge.search("checkout", product="commerce")


def test_redaction():
    text = ("password: hunter2\nghp_" + "a" * 36 + "\nAKIAABCDEFGHIJKLMNOP\ncard 4242 4242 4242 4242\n"
            "order 1698576000000\ndefine('DB_PASSWORD', 's3cret');")
    out = redact(text)
    for secret in ("hunter2", "ghp_aaaa", "AKIAABCDEFGHIJKLMNOP", "4242 4242 4242 4242", "s3cret"):
        assert secret not in out
    assert "1698576000000" in out  # not a card: fails the Luhn check
