"""Phase 2 §5: docs gaps, draft docs PRs, release matching, follow-ups once deployed, readiness checklists (PRD R13)."""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena.config import ConnectorConfig
from athena.db import Case, DevIssue, Draft, Knowledge, Message, QuestLog
from athena.db_releases import Release
from athena.events import InboundEvent
from athena.runtime import Athena
from athena.tooling import ToolContext
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event


class GitHubAPI:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, request.url.path, body))
        path = request.url.path
        if path == "/repos/acme/klasio-docs":
            return httpx.Response(200, json={"default_branch": "main"})
        if path == "/repos/acme/klasio-docs/git/ref/heads/main":
            return httpx.Response(200, json={"object": {"sha": "abc123"}})
        if path == "/repos/acme/klasio-docs/git/refs":
            return httpx.Response(201, json={})
        if path.startswith("/repos/acme/klasio-docs/contents/") and request.method == "GET":
            return httpx.Response(404, json={})
        if path.startswith("/repos/acme/klasio-docs/contents/") and request.method == "PUT":
            return httpx.Response(201, json={})
        if path == "/repos/acme/klasio-docs/pulls":
            return httpx.Response(201, json={"html_url": "https://github.com/acme/klasio-docs/pull/9"})
        if path == "/repos/acme/klasio/pulls/20":
            return httpx.Response(200, json={"body": "This fixes #15 for real."})
        return httpx.Response(404, json={})


def setup(tmp_path: Any, **features: bool) -> tuple[Athena, GitHubAPI]:
    flags = {"docs_drafts": True, "release_followups": True} | features
    cfg = make_config(tmp_path, products=["Klasio"], features=flags)
    cfg.connectors.append(ConnectorConfig(type="github", name="github", token="athena-token", repo="acme/klasio"))
    athena = Athena(cfg, client=FakeClient([]))
    api = GitHubAPI()
    athena.connectors.get("github")._http = api.client
    pid = athena.products.resolve("klasio").id
    athena.sources.add(pid, kind="github_repo", url="https://github.com/acme/klasio")
    athena.sources.add(pid, kind="github_repo", url="https://github.com/acme/klasio-docs", settings={"docs": True, "docs_path": "docs"})
    return athena, api


async def resolved_case(athena: Athena, n: int, *, category: str = "zoom sync", cause: str = "Zoom token expired",
                        cite: str | None = None) -> str:
    ev = message_event(f"Zoom classes vanish ({n}), write to me at user{n}@example.com", thread=f"t{n}", key=f"m{n}", product="Klasio")
    cid = (await athena.ingest(ev)).case_id
    with athena.db.session() as s:
        s.get(Case, cid).category = category
    athena.supervisor.resolve(cid, root_cause=cause, resolution="Reconnect Zoom under Settings > Integrations." +
                              (f" See {cite}." if cite else ""), evidence=["customer confirmed"], actor="lead")
    return cid


# ----- docs gaps ----------------------------------------------------------------------------------


async def test_three_uncited_cases_open_a_docs_gap_with_a_draft(tmp_path):
    athena, _ = setup(tmp_path)
    athena.products.sync(["Dokan"])
    klasio_kb = athena.knowledge.add("Zoom reconnect", "Reconnect Zoom.", status="verified", product="Klasio")
    dokan_kb = athena.knowledge.add("Dokan Zoom", "Not Klasio.", status="verified", product="Dokan")
    ids = [await resolved_case(athena, n) for n in range(2)]
    ids.append(await resolved_case(athena, 2, cite=dokan_kb.id))  # another product's knowledge doesn't cover a Klasio case
    await resolved_case(athena, 9, cite=klasio_kb.id)  # this one used Klasio's knowledge: not part of the gap
    opened = athena.docs_gaps.scan()
    assert len(opened) == 1  # same cases by category and by cause: one gap
    with athena.db.session() as s:
        gap = s.get(Case, opened[0])
        draft = s.scalars(select(Message).where(Message.case_id == gap.id)).one().body
    assert gap.kind == "internal" and gap.needs_attention and gap.product == "Klasio" and sorted(gap.meta["docs_gap"]["case_ids"]) == sorted(ids)
    assert "## Symptoms" in draft and "## Cause" in draft and "Reconnect Zoom" in draft and "open_docs_pr" in draft
    assert "Priya" not in draft and "@example.com" not in draft
    assert athena.docs_gaps.scan() == []  # not reopened while the gap case is recent


async def test_fewer_than_three_cases_is_no_gap_and_stale_doc_pages_are(tmp_path):
    athena, _ = setup(tmp_path)
    for n in range(2):
        await resolved_case(athena, n)
    page = athena.knowledge.add("Zoom setup", "Old steps.", kind="doc", status="needs_review", product="Klasio",
                                source="https://docs.klasio.com/zoom")
    opened = athena.docs_gaps.scan()
    assert len(opened) == 1
    with athena.db.session() as s:
        assert s.get(Case, opened[0]).meta["docs_gap"] == {"how": "page", "knowledge_id": page.id, "source": "https://docs.klasio.com/zoom"}


async def test_open_docs_pr_opens_a_draft_and_never_merges(tmp_path):
    athena, api = setup(tmp_path)
    case_id = (await athena.ingest(message_event("x", product="Klasio"))).case_id
    out = await athena.toolbox.call("open_docs_pr", {"case_id": case_id, "path": "zoom-sync.md", "title": "Zoom sync troubleshooting",
                                                     "body": "# Zoom sync\n\nAsk jane@example.com. Reconnect Zoom.", "summary": "From 3 cases"},
                                    ToolContext(case_id=case_id))
    assert not out.is_error and "pull/9" in out.content  # L2: no approval needed for a draft PR
    put = next(b for m, p, b in api.calls if m == "PUT")
    assert base64.b64decode(put["content"]).decode() == "# Zoom sync\n\nAsk [email]. Reconnect Zoom."
    assert next(p for m, p, b in api.calls if m == "PUT").endswith("/contents/docs/zoom-sync.md")  # under docs_path
    pr = next(b for m, p, b in api.calls if p.endswith("/pulls"))
    assert pr["draft"] is True and pr["head"].startswith("athena/docs-") and "never merges" in pr["body"]
    assert not any("merge" in p for _, p, _ in api.calls)
    bad = await athena.toolbox.call("open_docs_pr", {"case_id": case_id, "path": "../../etc/passwd.md", "title": "x", "body": "y"},
                                    ToolContext(case_id=case_id))
    assert bad.is_error and "relative" in bad.content


# ----- releases ------------------------------------------------------------------------------------


async def open_case(athena: Athena, n: int, issue: str) -> str:
    cid = (await athena.ingest(message_event(f"Problem {n}", thread=f"r{n}", key=f"rm{n}", product="Klasio"))).case_id
    with athena.db.session() as s:
        s.add(DevIssue(case_id=cid, url=f"https://github.com/acme/klasio/issues/{issue}", state="merged"))
        s.get(Case, cid).status = "escalated"
    return cid


async def publish(athena: Athena, body: str = "Fixes #12. Also acme/klasio#14, and https://github.com/acme/klasio/pull/20.") -> Release:
    ev = InboundEvent(event_type="release.published", source="github", idempotency_key="release:1",
                      payload={"repo": "acme/klasio", "tag": "v2.4.0", "name": "v2.4.0", "body": body,
                               "url": "https://github.com/acme/klasio/releases/tag/v2.4.0"})
    await athena.ingest(ev)
    with athena.db.session() as s:
        return s.scalars(select(Release)).one()


async def test_a_release_is_matched_to_cases_and_known_issues(tmp_path):
    athena, _ = setup(tmp_path)
    channel = athena.connectors.get("desk")
    a, b, c = await open_case(athena, 1, "12"), await open_case(athena, 2, "15"), await open_case(athena, 3, "99")
    known = athena.knowledge.add("Zoom sync breaks", "Known issue: https://github.com/acme/klasio/issues/12", kind="known_issue",
                                 status="verified", product="Klasio")
    rel = await publish(athena)
    assert rel.matched["issue_urls"] == ["https://github.com/acme/klasio/issues/12", "https://github.com/acme/klasio/issues/15"]
    assert sorted(rel.matched["case_ids"]) == sorted([a, b]) and c not in rel.matched["case_ids"]  # #15 via the PR's "fixes #15"
    assert rel.matched["knowledge_ids"] == [known.id] and rel.product_id == athena.products.resolve("klasio").id
    with athena.db.session() as s:
        states = {d.case_id: d.state for d in s.scalars(select(DevIssue))}
        assert s.get(Knowledge, known.id).status == "needs_review"
        assert not list(s.scalars(select(Draft).where(Draft.kind == "followup")))  # nothing until it's deployed
        note = s.scalars(select(Message).where(Message.case_id == rel.case_id, Message.author == "releases")).one().body
    assert states == {a: "released", b: "released", c: "merged"}
    assert "Docs to update" in note and "open_docs_pr" in note
    assert any("v2.4.0 is published" in text for text, _ in channel.notices)
    assert any("v2.4.0" in line and "not ready" in line for line in athena.releases.briefing_lines())


async def test_the_briefing_lists_open_release_items_only_for_products_the_person_sees(tmp_path):
    from athena.reports import daily_briefing
    from athena.scope import Scope

    athena, _ = setup(tmp_path)
    rel = await publish(athena)
    theirs = Scope(None, everything=False, products=frozenset({rel.product_id}))
    elsewhere = Scope(None, everything=False, products=frozenset({"prod_other"}))
    assert "v2.4.0" in daily_briefing(athena, scope=theirs) and "v2.4.0" in daily_briefing(athena)
    assert "v2.4.0" not in daily_briefing(athena, scope=elsewhere)


async def test_follow_ups_wait_for_deploy_and_the_checklist_fills_itself(tmp_path):
    athena, _ = setup(tmp_path)
    a, b = await open_case(athena, 1, "12"), await open_case(athena, 2, "14")
    known = athena.knowledge.add("Zoom sync breaks", "https://github.com/acme/klasio/issues/12", kind="known_issue", status="verified",
                                 product="Klasio")
    rel = await publish(athena)
    drafts = await athena.releases.mark_deployed(rel.id, by="lead")
    assert {d.case_id for d in drafts} == {a, b} and all(d.kind == "followup" and d.required_level == 3 and d.status == "pending"
                                                          for d in drafts)
    assert "fix for \"Help\" is out in Klasio v2.4.0" in drafts[0].body and drafts[0].body.startswith("Hi Priya")
    assert await athena.releases.mark_deployed(rel.id, by="lead") == []  # once
    with athena.db.session() as s:
        assert {d.state for d in s.scalars(select(DevIssue))} == {"deployed"}

    def done() -> dict[str, bool]:
        return {i.key: i.done for r, items in athena.releases.recent() for i in items}

    assert done() == dict.fromkeys(("known_issues_documented", "kb_updated", "saved_replies_updated", "team_briefed", "followups_sent"), False)
    for d in drafts:
        await athena.dispatcher.approve(d.id, "agent", revision=d.revision, content_hash=d.content_hash)
    athena.knowledge.set_status(known.id, "deprecated", "lead")
    athena.upkeep.close_finished_reviews()
    athena.releases.refresh(rel.id)
    assert done()["followups_sent"] and done()["kb_updated"]
    with pytest.raises(ValueError, match="automatically"):
        athena.releases.set_item(rel.id, "kb_updated", done=False, by="lead")
    for key in ("known_issues_documented", "saved_replies_updated", "team_briefed"):
        athena.releases.set_item(rel.id, key, done=True, by="lead")
    assert all(done().values()) and athena.releases.briefing_lines() == []


async def test_open_checklist_items_become_hourly_quests_for_the_lead(tmp_path):
    athena, _ = setup(tmp_path)
    await publish(athena, body="No linked issues.")
    assert athena.releases.tick() == 4  # KB updated is already done: nothing was sent to review
    assert athena.releases.tick() == 0  # once an hour
    with athena.db.session() as s:
        quests = list(s.scalars(select(QuestLog).where(QuestLog.kind == "release")))
    assert len(quests) == 4 and {q.principal_id for q in quests} == {"lead"}


def test_releases_page_and_api(tmp_path):
    athena, _ = setup(tmp_path)
    with TestClient(create_app(athena, run_loop=False)) as client:
        rel = client.portal.call(publish, athena)
        listing = client.get("/api/releases", auth=("agent", "agent-token")).json()
        assert listing[0]["tag"] == "v2.4.0" and len(listing[0]["checklist"]) == 5
        assert "Mark deployed" in client.get("/releases", auth=("agent", "agent-token")).text
        r = client.post(f"/api/releases/{rel.id}/checklist/team_briefed", json={"done": True}, auth=("lead", "lead-token"))
        assert r.status_code == 200 and r.json()["done"] is True
        assert client.post(f"/api/releases/{rel.id}/checklist/followups_sent", json={"done": True},
                           auth=("lead", "lead-token")).status_code == 400
        assert client.post(f"/api/releases/{rel.id}/deployed", auth=("lead", "lead-token")).json()["followup_drafts"] == []


def test_off_without_the_flags(tmp_path):
    athena, _ = setup(tmp_path, docs_drafts=False, release_followups=False)
    assert "open_docs_pr" not in {t["name"] for t in athena.toolbox.definitions()}
    assert athena.docs_gaps.scan() == [] and athena.releases.briefing_lines() == []
    with TestClient(create_app(athena, run_loop=False)) as client:
        assert client.get("/releases", auth=("agent", "agent-token")).status_code == 404
