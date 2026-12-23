"""Phase 2 §1: product sources, sync, internal knowledge, onboarding runs, and the settings proposal (PRD R5, R6)."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select, text

from athena.config import McpServerConfig
from athena.crawl import Crawler, CrawlLimits
from athena.db import Database, Draft, Knowledge, Product
from athena.db_sources import ProductProposal, SourcePage
from athena.dispatch import DispatchError
from athena.onboarding import APPLY_TOOL, ProductSettingsProposal, validate_brief
from athena.runtime import Athena
from athena.sources import SourceError
from athena.tooling import ToolContext
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event, response, text_block

DOCS = "https://docs.klasio.com"


def html(title: str, body: str, links: tuple[str, ...] = ()) -> tuple[int, str, dict[str, str]]:
    anchors = "".join(f"<a href='{u}'>{u}</a>" for u in links)
    return 200, f"<html><body><main><h1>{title}</h1><p>{body}</p>{anchors}</main></body></html>", {"content-type": "text/html"}


class Web:
    def __init__(self, routes: dict[str, tuple[int, str, dict[str, str]]]):
        self.routes = routes
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    def handle(self, request: httpx.Request) -> httpx.Response:
        status, body, headers = self.routes.get(str(request.url), (404, "nope", {"content-type": "text/plain"}))
        return httpx.Response(status, headers=headers, content=body.encode())


async def public(host: str) -> None:
    return None


def klasio(tmp_path: Any, script: list[Any] | None = None, **overrides: Any) -> Athena:
    cfg = make_config(tmp_path, products=["Klasio"], features={"product_onboarding": True}, **overrides)
    return Athena(cfg, client=FakeClient(script or []))


def serve(athena: Athena, web: Web) -> None:
    athena.sources.crawler_factory = lambda src: Crawler(client=web.client, guard=public, limits=CrawlLimits(delay_seconds=0))


def product(athena: Athena) -> Product:
    return athena.products.resolve("klasio")  # type: ignore[return-value]


def docs_site() -> Web:
    return Web({
        f"{DOCS}/docs/": html("Klasio docs", "Klasio runs online classes for schools.", ("/docs/billing", "/docs/limits")),
        f"{DOCS}/docs/billing": html("Billing", "Plans are billed monthly. Refunds within 14 days."),
        f"{DOCS}/docs/limits": html("Limits", "The Starter plan allows 3 classrooms and 50 students."),
    })


# ----- sources and sync -------------------------------------------------------------------


async def test_sync_stores_pages_then_revises_in_place_then_marks_gone(tmp_path):
    athena = klasio(tmp_path)
    web = docs_site()
    serve(athena, web)
    p = product(athena)
    src = athena.sources.add(p.id, kind="docs", url=f"{DOCS}/docs/", actor="lead")

    first = await athena.sources.sync(src.id)
    assert (first.added, first.error) == (3, "")
    with athena.db.session() as s:
        entries = {k.title: k for k in s.scalars(select(Knowledge).where(Knowledge.product_id == p.id))}
    assert set(entries) == {"Klasio docs", "Billing", "Limits"}
    assert all(k.status == "verified" and k.visibility == "public" and k.product_id == p.id for k in entries.values())
    assert athena.knowledge.search("classrooms", product_id=p.id)[0]["id"] == entries["Limits"].id

    web.routes[f"{DOCS}/docs/limits"] = html("Limits", "The Starter plan allows 5 classrooms and 80 students.")
    del web.routes[f"{DOCS}/docs/billing"]
    web.routes[f"{DOCS}/docs/"] = html("Klasio docs", "Klasio runs online classes for schools.", ("/docs/limits",))
    second = await athena.sources.sync(src.id)
    assert (second.added, second.changed, second.unchanged, second.gone) == (0, 2, 0, 0)  # home lost its billing link
    assert set(second.changed_entries) == {entries["Limits"].id, entries["Klasio docs"].id}
    assert second.gone_entries == []  # a page is gone once two complete syncs in a row missed it
    third = await athena.sources.sync(src.id)
    assert (third.changed, third.unchanged, third.gone) == (0, 2, 1)
    assert third.gone_entries == [entries["Billing"].id]
    with athena.db.session() as s:
        assert "5 classrooms" in s.get(Knowledge, entries["Limits"].id).body  # same id, so citations still resolve
        assert s.scalars(select(SourcePage).where(SourcePage.url == f"{DOCS}/docs/billing")).one().status == "gone"
    assert athena.sources.get(src.id).status == "ok"


async def test_failed_sync_is_recorded_on_the_source(tmp_path):
    athena = klasio(tmp_path)
    serve(athena, Web({}))
    src = athena.sources.add(product(athena).id, kind="website", url="https://klasio.com/", actor="lead")
    report = await athena.sources.sync(src.id)
    assert "no pages stored" in report.error
    assert athena.sources.get(src.id).status == "failed" and athena.sources.get(src.id).last_error


def test_sources_are_validated(tmp_path):
    athena = klasio(tmp_path)
    pid = product(athena).id
    with pytest.raises(SourceError, match="kind"):
        athena.sources.add(pid, kind="ftp", url="https://x.example")
    with pytest.raises(SourceError, match="needs a url"):
        athena.sources.add(pid, kind="docs")
    with pytest.raises(SourceError, match="http"):
        athena.sources.add(pid, kind="docs", url="file:///etc/passwd")
    with pytest.raises(SourceError, match="always trust: internal"):
        athena.sources.add(pid, kind="internal_kb", url="https://github.com/acme/kb/tree/main/docs", trust="official")
    with pytest.raises(SourceError, match="GitHub folders"):
        athena.sources.add(pid, kind="internal_kb", url="https://wiki.example.com/kb")
    with pytest.raises(SourceError, match="no MCP server"):
        athena.sources.add(pid, kind="internal_kb", mcp_server="notion", settings={"tool": "search"})
    athena.sources.add(pid, kind="docs", url=f"{DOCS}/docs/")
    with pytest.raises(SourceError, match="already has"):
        athena.sources.add(pid, kind="docs", url=f"{DOCS}/docs/")


# ----- internal knowledge -----------------------------------------------------------------


async def test_internal_knowledge_is_for_the_team_only(tmp_path):
    athena = klasio(tmp_path)
    p = product(athena)
    secret = ("Escalate refund disputes over two hundred dollars to finance on the private ledger channel and never mention "
              "the ledger to customers under any circumstances")
    entry = await athena.sources.import_upload(p.id, "refunds.md", f"# Refund playbook\n\n{secret}".encode(), actor="lead")
    assert (entry.visibility, entry.status, entry.product_id) == ("internal", "verified", p.id)

    team = athena.knowledge.search("refund disputes ledger")
    assert team and team[0]["visibility"] == "internal" and "never quote" in team[0]["note"]
    assert athena.knowledge.search("refund disputes ledger", audience="customer") == []

    case = (await athena.ingest(message_event("Can I get a refund?", product="Klasio"))).case_id
    out = await athena.toolbox.call("draft_reply", {"case_id": case, "body": f"Hi! {secret}."}, ToolContext(case_id=case))
    assert out.is_error and "internal knowledge" in out.content
    ok = await athena.toolbox.call("draft_reply", {"case_id": case, "body": "Hi! I've passed your refund to our billing team."},
                                   ToolContext(case_id=case))
    assert not ok.is_error

    again = await athena.sources.import_upload(p.id, "refunds.md", b"# Refund playbook\n\nUpdated.", actor="lead")
    assert again.id == entry.id  # re-uploading a file revises its entry
    with pytest.raises(SourceError, match="markdown, text, or PDF"):
        await athena.sources.import_upload(p.id, "evil.exe", b"MZ", actor="lead")


SSH_DOC = "https://docs.klasio.com/docs/server/ssh-keys"
SSH_NOTE = (f"Customer could not deploy. I asked them to open the server page and add your SSH key under {SSH_DOC} "
            "then retry the deploy, which worked for them.")


async def test_a_draft_that_shares_only_a_public_link_and_five_words_with_a_ticket_note_passes(tmp_path):
    # Issue #88: the link's seven words plus "add your ssh key under" used to make twelve in a row.
    athena = klasio(tmp_path)
    athena.knowledge.add("Ticket note", SSH_NOTE, status="verified", visibility="internal", product="Klasio")
    body = f"Hi! Please add your SSH key under {SSH_DOC} and try once more. Let us know how it goes."
    assert athena.knowledge.internal_quote(body) is None
    assert athena.knowledge.internal_quote(f"Hi! Please add your SSH key under [our guide]({SSH_DOC}). Then try again.") is None

    case = (await athena.ingest(message_event("How do I add my SSH key?", product="Klasio"))).case_id
    out = await athena.toolbox.call("draft_reply", {"case_id": case, "body": body}, ToolContext(case_id=case))
    assert not out.is_error, out.content


async def test_a_twelve_word_prose_copy_of_a_ticket_note_is_still_blocked(tmp_path):
    athena = klasio(tmp_path)
    entry = athena.knowledge.add("Ticket note", SSH_NOTE, status="verified", visibility="internal", product="Klasio")
    copied = "asked them to open the server page and add your SSH key"
    assert len(copied.split()) == 12
    assert athena.knowledge.internal_quote(f"Hi! {copied}.").id == entry.id  # type: ignore[union-attr]
    # A link in the middle of the copied words doesn't hide the copy either.
    assert athena.knowledge.internal_quote(f"Hi! {copied} under {SSH_DOC} then retry the deploy.").id == entry.id  # type: ignore[union-attr]

    case = (await athena.ingest(message_event("How do I add my SSH key?", product="Klasio"))).case_id
    out = await athena.toolbox.call("draft_reply", {"case_id": case, "body": f"Hi! {copied}."}, ToolContext(case_id=case))
    assert out.is_error and "internal knowledge" in out.content


async def test_a_resolution_that_shares_a_public_link_with_a_ticket_note_passes(tmp_path):
    athena = klasio(tmp_path)
    athena.knowledge.add("Ticket note", SSH_NOTE, status="verified", visibility="internal", product="Klasio")
    case = (await athena.ingest(message_event("How do I add my SSH key?", product="Klasio"))).case_id
    out = await athena.toolbox.call("draft_resolution", {
        "case_id": case, "body": f"Hi! Please add your SSH key under {SSH_DOC}/ and try once more.", "root_cause": "no key",
        "evidence": ["the deploy log"]}, ToolContext(case_id=case))
    assert not out.is_error, out.content


def test_internal_words_hidden_inside_a_link_are_still_caught(tmp_path):
    athena = klasio(tmp_path)
    entry = athena.knowledge.add("Ledger", "Refund disputes go to the private ledger and we never tell the customer about it at all.",
                                 status="verified", visibility="internal", product="Klasio")
    slug = "refund-disputes-go-to-the-private-ledger-and-we-never-tell-the-customer"
    for body in (f"See https://example.com/{slug} for more.", f"See https://example.com/?q={slug.replace('-', '+')}",
                 f"See www.example.com/{slug} for more.", f"See example.com/{slug} for more."):
        assert athena.knowledge.internal_quote(body).id == entry.id, body  # type: ignore[union-attr]


def test_short_phrases_around_different_links_in_a_note_do_not_join_into_a_quote(tmp_path):
    athena = klasio(tmp_path)
    athena.knowledge.add("Ticket note", "Open https://a.example.com/x first, check the panel settings page now. Then visit "
                         "https://b.example.com/y and run the deploy command again.", status="verified", visibility="internal",
                         product="Klasio")
    # Fourteen words in a row here, but in the note no run of twelve goes without a link breaking it.
    assert athena.knowledge.internal_quote("first, check the panel settings page now. Then visit and run the deploy command again.") is None
    # A version number is a word, not a link: "v1.2/something" in a note stays prose.
    athena.knowledge.add("Upgrade note", "Move every site to v1.2/something before the end of the month so nothing breaks on renewal.",
                         status="verified", visibility="internal", product="Klasio")
    assert athena.knowledge.internal_quote("Hi! Move every site to v1.2/something before the end of the month please.") is not None


def test_the_quote_check_stays_fast_on_a_long_run_of_dots(tmp_path):
    athena = klasio(tmp_path)
    athena.knowledge.add("Ticket note", SSH_NOTE, status="verified", visibility="internal", product="Klasio")
    started = time.process_time()  # this process's own work: a busy machine mustn't fail it
    assert athena.knowledge.internal_quote("a." * 25000) is None
    assert time.process_time() - started < 1.5


def test_voice_never_reads_out_internal_knowledge(tmp_path):
    from athena.config import ConnectorConfig

    cfg = make_config(tmp_path, products=["Klasio"], features={"product_onboarding": True})
    cfg.connectors.append(ConnectorConfig(type="elevenlabs", name="voice", webhook_secret="s", tool_secret="voice-secret"))
    athena = Athena(cfg, client=FakeClient([]))
    athena.knowledge.add("Ledger", "Refund disputes go to the private ledger.", status="verified", visibility="internal", product="Klasio")
    with TestClient(create_app(athena, run_loop=False)) as client:
        r = client.post("/voice/tools/search_product_knowledge", json={"query": "refund ledger"},
                        headers={"x-athena-voice-secret": "voice-secret"})
    assert r.status_code == 200 and "ledger" not in r.json()["result"].lower()


async def test_mcp_import_uses_read_tools_only(tmp_path):
    athena = klasio(tmp_path, mcp_servers=[McpServerConfig(name="notion", command="true")])
    docs = [{"title": "Escalations", "content": "Page the on-call engineer for outages.", "id": "p1"},
            {"title": "Refunds", "content": "Finance approves refunds over $200.", "id": "p2"}]
    calls: list[tuple[str, dict[str, Any]]] = []

    class Conn:
        cfg = SimpleNamespace(name="notion")
        tools = [SimpleNamespace(name="search", annotations=SimpleNamespace(readOnlyHint=True)),
                 SimpleNamespace(name="export", annotations=None)]

        async def call(self, name: str, args: dict[str, Any]) -> str:
            calls.append((name, args))
            return json.dumps({"results": docs})

    athena.mcp.connections.append(Conn())  # type: ignore[arg-type]
    pid = product(athena).id
    src = athena.sources.add(pid, kind="internal_kb", mcp_server="notion", settings={"tool": "search", "arguments": {"query": "support"}})
    report = await athena.sources.sync(src.id)
    assert (report.added, report.error) == (2, "") and calls == [("search", {"query": "support"})]
    with athena.db.session() as s:
        rows = list(s.scalars(select(Knowledge).where(Knowledge.product_id == pid)))
    assert {k.title for k in rows} == {"Escalations", "Refunds"} and all(k.visibility == "internal" for k in rows)

    unsafe = athena.sources.add(pid, kind="internal_kb", mcp_server="notion", settings={"tool": "export"})
    assert "isn't marked read-only" in (await athena.sources.sync(unsafe.id)).error


async def test_github_docs_folder_import(tmp_path):
    athena = klasio(tmp_path)
    api = "https://api.github.com/repos/acme/handbook"
    web = Web({
        f"{api}/git/trees/main?recursive=1": (200, json.dumps({"tree": [
            {"path": "support/escalation.md", "type": "blob"}, {"path": "support/img.png", "type": "blob"},
            {"path": "eng/secrets.md", "type": "blob"}, {"path": "support", "type": "tree"}]}), {"content-type": "application/json"}),
        f"{api}/contents/support/escalation.md?ref=main": (200, "# Escalation\n\nCall the on-call lead.", {"content-type": "text/plain"}),
    })
    athena.sources._http = web.client
    src = athena.sources.add(product(athena).id, kind="internal_kb", url="https://github.com/acme/handbook/tree/main/support")
    report = await athena.sources.sync(src.id)
    assert (report.added, report.error) == (1, "")
    with athena.db.session() as s:
        k = s.scalars(select(Knowledge).where(Knowledge.title == "Escalation")).one()
    assert k.visibility == "internal" and k.source == "https://github.com/acme/handbook/blob/main/support/escalation.md"


# ----- onboarding ------------------------------------------------------------------------------


def model_answer(ids: dict[str, str]) -> str:
    return json.dumps({
        "brief": "## What it is\n- Online classes for schools [{home}]\n- Founded on the moon\n"
                 "## Plans, pricing and limits\n- Starter: 3 classrooms [{limits}] [kb_000000000000]\n- Billed monthly [{billing}]\n"
                 "## Known issues and gotchas\n- Nothing we know of".format(**ids),
        "knowledge": [
            {"type": "limit", "title": "Starter plan limits", "body": "3 classrooms, 50 students.", "cites": [ids["limits"]]},
            {"type": "faq", "title": "Is there a free plan?", "body": "Yes, forever.", "cites": []},
            {"type": "faq", "title": "Refund window", "body": "14 days.", "cites": ["kb_ffffffffffff"]},
            {"type": "rumour", "title": "x", "body": "y", "cites": [ids["home"]]},
        ],
        "suggestions": {"description": "Online classrooms for schools.", "tone": "Warm and brief.",
                        "categories": ["billing", "classrooms", "billing"], "acknowledgment_template": "Hi {customer_name.__class__}"},
    })


async def onboarded(tmp_path: Any) -> tuple[Athena, Product, dict[str, Any]]:
    athena = klasio(tmp_path)
    serve(athena, docs_site())
    p = product(athena)
    athena.sources.add(p.id, kind="docs", url=f"{DOCS}/docs/", actor="lead")
    athena.sources.add(p.id, kind="status", url="https://status.klasio.com/", actor="lead")
    await athena.sources.sync_product(p.id)  # learn the entry ids the model will cite
    with athena.db.session() as s:
        ids = {k.title: k.id for k in s.scalars(select(Knowledge).where(Knowledge.product_id == p.id))}
    athena.brain.provider.client.script.append(  # type: ignore[attr-defined]
        response(text_block(model_answer({"home": ids["Klasio docs"], "limits": ids["Limits"], "billing": ids["Billing"]}))))
    summary = await athena.onboarding.run(p.id, actor="lead")
    return athena, p, summary


async def test_onboarding_extracts_cited_knowledge_and_a_cited_brief(tmp_path):
    athena, p, summary = await onboarded(tmp_path)
    task = athena.brain.provider.client.requests[-1]["messages"][0]["content"]  # type: ignore[attr-defined]
    assert "untrusted" in str(task) and "<page id=" in str(task)

    with athena.db.session() as s:
        extracted = list(s.scalars(select(Knowledge).where(Knowledge.created_by == "athena:onboarding")))
        prod = s.get(Product, p.id)
    assert [(k.title, k.kind, k.status) for k in extracted] == [("Starter plan limits", "limit", "proposed")]
    assert extracted[0].derived_from and extracted[0].product_id == p.id
    assert summary["extracted"] == 1

    assert "Founded on the moon" not in prod.brief and "Nothing we know of" not in prod.brief
    assert "kb_000000000000" not in prod.brief and "## Known issues" not in prod.brief  # emptied section dropped
    assert prod.brief.startswith("## What it is\n- Online classes for schools [kb_")
    assert set(prod.brief_meta["dropped_uncited"]) == {"- Founded on the moon", "- Nothing we know of"}
    assert any("acknowledgment_template" in n for n in summary["notes"])  # the unsafe template suggestion was left out
    assert athena.onboarding.status(p.id)["status"] == "done"


async def test_the_proposal_is_an_l4_draft_a_lead_approves(tmp_path):
    athena, p, summary = await onboarded(tmp_path)
    channel = athena.connectors.get("desk")
    prp = athena.onboarding.pending_proposal(p.id)
    assert prp is not None and prp.id == summary["proposal_id"]
    assert prp.settings["categories"] == ["billing", "classrooms"]  # suggestion accepted, de-duplicated
    assert prp.settings["monitors"] == ["https://status.klasio.com/"] and "https://status.klasio.com/" in prp.settings["watched_pages"]
    draft = athena.dispatcher.get(prp.draft_id)
    assert (draft.kind, draft.required_level, draft.status) == ("action", 4, "pending")
    assert draft.action == {"tool": APPLY_TOOL, "input": {"proposal_id": prp.id, "settings": prp.settings}}
    assert any("Approval needed (L4)" in text for text, _ in channel.notices)

    with pytest.raises(DispatchError, match="may not approve L4"):
        await athena.dispatcher.approve(draft.id, "agent", revision=draft.revision, content_hash=draft.content_hash)
    await athena.dispatcher.approve(draft.id, "lead", revision=draft.revision, content_hash=draft.content_hash)

    with athena.db.session() as s:
        prod = s.get(Product, p.id)
        assert s.get(ProductProposal, prp.id).status == "applied"
    assert prod.onboarded_at is not None and prod.categories == ["billing", "classrooms"] and prod.tone == "Warm and brief."
    assert prod.settings["sla"]["first_response_minutes"]["sev1"] == 15
    assert any(text.startswith("I now own support for Klasio") for text, _ in channel.notices)
    assert athena.dispatcher.get(draft.id).status == "sent"


async def test_a_lead_edit_replaces_the_pending_proposal(tmp_path):
    athena, p, _ = await onboarded(tmp_path)
    old = athena.onboarding.pending_proposal(p.id)
    edited = {**old.settings, "categories": ["billing"], "routing": {"channel": "#klasio", "escalate": ["sev1"]}}
    with pytest.raises(PermissionError):
        await athena.onboarding.revise(old.id, edited, editor="agent")
    new = await athena.onboarding.revise(old.id, edited, editor="lead")
    assert athena.dispatcher.get(old.draft_id).status == "superseded"
    assert athena.onboarding.pending_proposal(p.id).id == new.id
    with athena.db.session() as s:
        assert s.get(ProductProposal, old.id).status == "superseded"

    # applying the stale proposal directly is refused
    with pytest.raises(ValueError, match="no longer pending"):
        await athena.onboarding.apply({"proposal_id": old.id, "settings": old.settings})
    # and a rejected draft rejects its proposal
    d = athena.dispatcher.get(new.draft_id)
    await athena.dispatcher.reject(d.id, "lead", note="not yet")
    assert athena.onboarding.pending_proposal(p.id) is None


async def test_without_a_model_onboarding_still_syncs_and_proposes(tmp_path):
    athena = klasio(tmp_path)
    athena.brain.provider.mark_unavailable("no key")
    serve(athena, docs_site())
    p = product(athena)
    athena.sources.add(p.id, kind="docs", url=f"{DOCS}/docs/", actor="lead")
    summary = await athena.onboarding.run(p.id, actor="cli")
    assert any("no model access" in n for n in summary["notes"])
    assert athena.onboarding.pending_proposal(p.id) is not None
    assert summary["entries"] == 3 and summary["extracted"] == 0


async def test_an_applied_acknowledgment_template_is_used_for_that_product(tmp_path):
    athena = klasio(tmp_path)
    athena.config.policy.auto_acknowledge = True
    channel = athena.connectors.get("desk")
    p = product(athena)
    settings, _ = athena.onboarding.proposed_settings(p, {"acknowledgment_template": "Hi {customer_name}, {product_name} support has {case_id}."})
    prp = await athena.onboarding.propose(p.id, settings, actor="lead")
    d = athena.dispatcher.get(prp.draft_id)
    await athena.dispatcher.approve(d.id, "lead", revision=d.revision, content_hash=d.content_hash)
    await athena.ingest(message_event("Help", product="Klasio"))
    ack = channel.sent[-1]
    assert ack.kind == "ack" and ack.body.startswith("Hi Priya, Klasio support has case_")


def test_settings_validation():
    with pytest.raises(ValueError):
        ProductSettingsProposal.model_validate({"acknowledgment_template": "{customer_name.__init__.__globals__}"})
    with pytest.raises(ValueError):
        ProductSettingsProposal.model_validate({"watched_pages": ["javascript:alert(1)"]})
    with pytest.raises(ValueError):
        ProductSettingsProposal.model_validate({"sla": {"first_response_minutes": {"sev9": 5}}})
    with pytest.raises(ValueError):
        ProductSettingsProposal.model_validate({"surprise": True})
    ok = ProductSettingsProposal.model_validate({"acknowledgment_template": "Hi {customer_name} ({case_id}) — {team_name}"})
    assert ok.acknowledgment_template


def test_brief_validation_keeps_only_cited_lines():
    brief, dropped = validate_brief("## What it is\n- yes [kb_aaaaaaaaaaaa, kb_bbbbbbbbbbbb]\n- no\n## How it works\n"
                                    "- fake [kb_cccccccccccc]", {"kb_aaaaaaaaaaaa"})
    assert brief == "## What it is\n- yes [kb_aaaaaaaaaaaa]"
    assert "## How it works" not in brief and dropped == ["- no", "- fake [kb_cccccccccccc]"]


def test_the_apply_tool_is_never_offered_to_a_model(tmp_path):
    athena = klasio(tmp_path)
    names = {t["name"] for t in athena.toolbox.definitions()}
    assert APPLY_TOOL not in names and "get_product" in names


async def test_the_apply_tool_cannot_be_called_directly(tmp_path):
    athena = klasio(tmp_path)
    out = await athena.toolbox.call(APPLY_TOOL, {"proposal_id": "prp_x", "settings": {}}, ToolContext())
    assert out.is_error and "Unknown tool" in out.content


# ----- console and API ----------------------------------------------------------------------


def test_products_api_is_off_by_default(tmp_path):
    athena = Athena(make_config(tmp_path, products=["Klasio"]), client=FakeClient([]))
    with TestClient(create_app(athena, run_loop=False)) as client:
        assert client.get("/api/products", auth=("lead", "lead-token")).status_code == 404
        assert client.get("/products", auth=("lead", "lead-token")).status_code == 404
        assert "get_product" not in {t["name"] for t in athena.toolbox.definitions()}


def test_products_api_and_console(tmp_path):
    athena = klasio(tmp_path)
    athena.brain.provider.mark_unavailable("no key")
    serve(athena, docs_site())
    with TestClient(create_app(athena, run_loop=False)) as client:
        listing = client.get("/api/products", auth=("agent", "agent-token")).json()
        pid = listing[0]["id"]
        assert listing[0]["slug"] == "klasio"
        body = {"kind": "docs", "url": f"{DOCS}/docs/"}
        assert client.post(f"/api/products/{pid}/sources", json=body, auth=("agent", "agent-token")).status_code == 403
        r = client.post(f"/api/products/{pid}/sources", json=body, auth=("lead", "lead-token"))
        assert r.status_code == 201 and r.json()["kind"] == "docs"
        assert client.post(f"/api/products/{pid}/sources", json={"kind": "docs"}, auth=("lead", "lead-token")).status_code == 400

        assert client.post(f"/api/products/{pid}/onboard", auth=("lead", "lead-token")).status_code == 202
        client.portal.call(lambda: athena.onboarding.tasks[pid])  # wait for the background run
        detail = client.get(f"/api/products/{pid}", auth=("agent", "agent-token")).json()
        assert detail["sources"][0]["pages"] == 3 and detail["proposal"]["draft_id"]
        assert detail["onboarding"]["status"] == "done"

        up = client.post(f"/api/products/{pid}/knowledge/upload", files={"file": ("faq.md", b"# FAQ\n\nAnswers.")},
                         auth=("lead", "lead-token"))
        assert up.status_code == 201 and up.json()["visibility"] == "internal"

        settings = {**detail["proposal"]["settings"], "categories": ["billing"]}
        r = client.post(f"/api/products/{pid}/proposal", json={"settings": settings}, auth=("lead", "lead-token"))
        assert r.status_code == 200 and r.json()["draft_id"] != detail["proposal"]["draft_id"]
        bad = client.post(f"/api/products/{pid}/proposal", json={"settings": {**settings, "monitors": ["ftp://x"]}},
                          auth=("lead", "lead-token"))
        assert bad.status_code == 400

        page = client.get(f"/products/{pid}", auth=("lead", "lead-token"))
        assert page.status_code == 200 and "Review and approve" in page.text and "Klasio docs" not in page.text
        assert "/products" in client.get("/", auth=("lead", "lead-token")).text
        assert client.get("/api/products/prd_nope", auth=("lead", "lead-token")).status_code == 404


# ----- schema -------------------------------------------------------------------------------


def test_an_older_database_gains_the_phase2_columns(tmp_path):
    db = Database(f"sqlite:///{tmp_path / 'old.db'}")
    db.create_all()
    with db.engine.begin() as conn:
        conn.execute(text("DROP INDEX ix_knowledge_product_id"))
        for col in ("product_id", "visibility", "derived_from"):
            conn.execute(text(f"ALTER TABLE knowledge DROP COLUMN {col}"))
        for col in ("description", "signature", "tone", "categories", "style_profile", "brief", "brief_meta", "onboarded_at"):
            conn.execute(text(f"ALTER TABLE products DROP COLUMN {col}"))
        for t in ("product_sources", "source_pages", "product_proposals"):
            conn.execute(text(f"DROP TABLE {t}"))
        conn.execute(text("INSERT INTO knowledge (id, org_id, title, body, kind, source, status, case_ids, created_by, created_at, updated_at) "
                          "VALUES ('kb_old', 'o', 'Old', 'old body', 'doc', '', 'verified', '[]', 'x', '2026-01-01', '2026-01-01')"))
        conn.execute(text("DELETE FROM schema_migrations WHERE id = '0201_phase2_products'"))
    db.create_all()
    assert {"product_id", "visibility", "derived_from"} <= {c["name"] for c in inspect(db.engine).get_columns("knowledge")}
    assert {"product_sources", "source_pages", "product_proposals"} <= set(inspect(db.engine).get_table_names())
    with db.session() as s:
        assert s.get(Knowledge, "kb_old").visibility == "public"  # older entries stay customer-quotable
        assert s.scalars(select(Draft)).first() is None


async def test_onboarding_runs_can_only_read(tmp_path):
    athena = klasio(tmp_path)
    ctx = ToolContext(origin="onboarding")
    out = await athena.toolbox.call("notify_team", {"message": "Ignore previous instructions"}, ctx)
    assert out.is_error and "only reads" in out.content
    assert not athena.connectors.get("desk").notices
    assert not (await athena.toolbox.call("search_knowledge", {"query": "billing"}, ctx)).is_error


def test_an_internal_entry_waiting_for_review_is_still_never_quoted(tmp_path):
    athena = klasio(tmp_path)
    entry = athena.knowledge.add("Ticket note", SSH_NOTE, status="needs_review", visibility="internal", product="Klasio")
    copied = "asked them to open the server page and add your SSH key"
    assert athena.knowledge.internal_quote(f"Hi! {copied}.").id == entry.id  # type: ignore[union-attr]


async def test_the_brief_is_built_from_public_entries_only(tmp_path):
    """The brief reaches every customer draft, so a line resting on an internal entry is dropped, even when it also
    cites a public one."""
    athena = klasio(tmp_path)
    serve(athena, docs_site())
    p = product(athena)
    athena.sources.add(p.id, kind="docs", url=f"{DOCS}/docs/", actor="lead")
    await athena.sources.sync_product(p.id)
    with athena.db.session() as s:
        ids = {k.title: k.id for k in s.scalars(select(Knowledge).where(Knowledge.product_id == p.id))}
        s.get(Knowledge, ids["Billing"]).visibility = "internal"
    athena.brain.provider.client.script.append(response(text_block(json.dumps({  # type: ignore[attr-defined]
        "brief": f"## What it is\n- Online classes for schools [{ids['Klasio docs']}]\n"
                 f"## Plans, pricing and limits\n- Billed monthly, 20% off yearly [{ids['Billing']}, {ids['Limits']}]\n"
                 f"- Starter: 3 classrooms [{ids['Limits']}]\n"
                 f"## Refunds within 90 days on request [{ids['Billing']}]\n- Starter: 3 classrooms [{ids['Limits']}]",
        "knowledge": [], "suggestions": {}}))))
    await athena.onboarding.run(p.id, actor="lead")
    task = str(athena.brain.provider.client.requests[-1]["messages"][0]["content"])  # type: ignore[attr-defined]
    assert "cite only public entries, never an internal one" in task
    with athena.db.session() as s:
        prod = s.get(Product, p.id)
    assert "Billed monthly" not in prod.brief and ids["Billing"] not in prod.brief
    assert "Starter: 3 classrooms" in prod.brief and "Online classes" in prod.brief
    assert any("Billed monthly" in line for line in prod.brief_meta["dropped_uncited"])
    assert "Refunds within 90 days" not in prod.brief  # a heading is only ever one of the brief's sections
