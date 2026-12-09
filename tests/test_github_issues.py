"""Phase 2 §4: engineering issues drafted by Athena and filed by a person (PRD R12)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena.config import ConnectorConfig
from athena.db import Case, DevIssue, Product
from athena.db_github import GitHubLink
from athena.db_sources import ProductSource
from athena.dispatch import DispatchError
from athena.github_links import GitHubLinkError, GitHubLinks
from athena.redact import redact_personal
from athena.runtime import Athena
from athena.tooling import ToolContext
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event


class FakeBox:
    """Stands in for athena.secretbox.SecretBox (Phase 3)."""

    def encrypt(self, text: str) -> str:
        return "f1:" + text[::-1]

    def decrypt(self, token: str) -> str:
        assert token.startswith("f1:")
        return token[3:][::-1]


class GitHubAPI:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, str], Any]] = []
        self.search_items = [{"html_url": "https://github.com/acme/klasio/issues/7", "title": "Zoom sync fails", "state": "open",
                              "updated_at": "2026-11-01T00:00:00Z"}]
        self.device_state = "authorization_pending"
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content and request.headers.get("content-type", "").startswith("application/json") \
            else request.content.decode()
        self.calls.append((request.method, str(request.url), dict(request.headers), body))
        path = request.url.path
        if path == "/search/issues":
            return httpx.Response(200, json={"items": self.search_items})
        if request.method == "POST" and path.endswith("/issues"):
            return httpx.Response(201, json={"html_url": f"https://github.com{path.replace('/repos', '')}/101"})
        if request.method == "POST" and path.endswith("/comments"):
            return httpx.Response(201, json={"html_url": "https://github.com/acme/klasio/issues/7#issuecomment-1"})
        if path == "/user":
            if request.headers["authorization"] == "Bearer good-user-token":
                return httpx.Response(200, json={"login": "rahim"}, headers={"x-oauth-scopes": "repo"})
            return httpx.Response(401, json={"message": "Bad credentials"})
        if path.startswith("/app/installations/"):
            return httpx.Response(201, json={"token": "ghs_installation", "expires_at": "2026-11-13T12:00:00Z"})
        if path == "/login/device/code":
            return httpx.Response(200, json={"device_code": "dev-123", "user_code": "ABCD-1234",
                                             "verification_uri": "https://github.com/login/device", "interval": 5, "expires_in": 900})
        if path == "/login/oauth/access_token":
            if self.device_state == "authorization_pending":
                return httpx.Response(200, json={"error": "authorization_pending"})
            return httpx.Response(200, json={"access_token": "good-user-token", "token_type": "bearer"})
        return httpx.Response(404, json={"message": "Not Found"})

    def filed(self) -> list[tuple[str, dict[str, str], Any]]:
        return [(u, h, b) for m, u, h, b in self.calls if m == "POST" and (u.endswith("/issues") or u.endswith("/comments"))]


def setup(tmp_path: Any, *, flag: bool = True, **github: Any) -> tuple[Athena, GitHubAPI]:
    cfg = make_config(tmp_path, products=["Klasio"], features={"github_drafts": flag})
    cfg.connectors.append(ConnectorConfig(type="github", name="github", repo="acme/support", oauth_client_id="cid",
                                          **({"token": "athena-token"} | github)))
    athena = Athena(cfg, client=FakeClient([]))
    api = GitHubAPI()
    athena.connectors.get("github")._http = api.client
    athena.github_links = GitHubLinks(athena.db, cfg, box=FakeBox(), http=api.client)
    athena.connectors.get("github").links = athena.github_links
    return athena, api


async def klasio_case(athena: Athena) -> str:
    pid = athena.products.resolve("klasio").id
    athena.sources.add(pid, kind="github_repo", url="https://github.com/acme/klasio")
    return (await athena.ingest(message_event("Zoom sync fails for priya@example.com", product="Klasio"))).case_id


ISSUE = {"title": "Zoom sync fails after 2.3 for Priya Raman", "impact": "Classes don't sync; 3 schools affected.",
         "affected_versions": ["2.3.0", "2.3.1"], "environment": "Chrome 130, Zoom app v6",
         "repro": "1. Connect Zoom\n2. Create a class\n3. Wait 5 min", "expected": "The class shows in Zoom",
         "actual": "Nothing; the log says 401", "logs": "POST /zoom 401 user=priya@example.com token=sk-ant-abcdefghijklmnop ip=10.1.2.3",
         "labels": ["bug", "zoom"], "assignee": "@dev-lead"}


async def test_draft_issue_is_structured_scrubbed_and_routed(tmp_path):
    athena, api = setup(tmp_path)
    case_id = await klasio_case(athena)
    out = await athena.toolbox.call("draft_issue", {"case_id": case_id, **ISSUE}, ToolContext(case_id=case_id))
    assert not out.is_error and "1 possible duplicate" in out.content
    d = next(x for x in athena.dispatcher.pending() if x.kind == "dev_issue")
    assert (d.destination, d.required_level, d.action) == ("acme/klasio", 3, {"file_as": "athena"})  # the product's repo
    for leaked in ("priya@example.com", "Priya", "Raman", "sk-ant-", "10.1.2.3"):
        assert leaked not in d.body and leaked not in (d.subject or "")
    for part in ("## Impact", "2.3.0, 2.3.1", "1 support case so far", "## Steps to reproduce", "## Expected", "## Actual",
                 "## Logs", "https://github.com/acme/klasio/issues/7: Zoom sync fails (open)", f"/cases/{case_id}"):
        assert part in d.body
    assert d.meta["labels"] == ["bug", "zoom"] and d.meta["assignees"] == ["dev-lead"]
    assert api.filed() == []  # nothing filed without approval


async def test_file_as_me_uses_the_reviewers_own_github_account(tmp_path):
    athena, api = setup(tmp_path)
    await athena.github_links.link_token("agent", "good-user-token")
    with athena.db.session() as s:
        assert "good-user-token" not in s.get(GitHubLink, "agent").token  # stored encrypted
    case_id = await klasio_case(athena)
    await athena.toolbox.call("draft_issue", {"case_id": case_id, **ISSUE}, ToolContext(case_id=case_id))
    d = next(x for x in athena.dispatcher.pending() if x.kind == "dev_issue")

    with pytest.raises(DispatchError, match="stale"):
        await athena.issues.file(d.id, "agent", as_="me", revision=d.revision + 1)
    filed = await athena.issues.file(d.id, "agent", as_="me", revision=d.revision)
    assert filed.status == "sent" and filed.action == {"file_as": "user:agent"} and filed.revision == d.revision + 1
    assert athena.dispatcher.get(d.id).status == "superseded"  # the approval bound to "as agent", a new revision
    url, headers, body = api.filed()[0]
    assert url == "https://api.github.com/repos/acme/klasio/issues" and headers["authorization"] == "Bearer good-user-token"
    assert body["labels"] == ["bug", "zoom"] and body["assignees"] == ["dev-lead"] and "Filed with Athena" in body["body"]
    with athena.db.session() as s:
        issue = s.scalars(select(DevIssue).where(DevIssue.case_id == case_id)).one()
        assert issue.url == "https://github.com/acme/klasio/issues/101" and s.get(Case, case_id).status == "escalated"


async def test_filing_an_issue_you_cannot_approve_changes_nothing(tmp_path):
    athena, api = setup(tmp_path)
    case_id = await klasio_case(athena)
    await athena.toolbox.call("draft_issue", {"case_id": case_id, **ISSUE}, ToolContext(case_id=case_id))
    d = next(x for x in athena.dispatcher.pending() if x.kind == "dev_issue")
    # junior approves up to L2; "file as me" would be a new revision (a change of filer), which must not happen first.
    with pytest.raises(DispatchError, match="can't approve"):
        await athena.issues.file(d.id, "junior", as_="me", revision=d.revision)
    after = athena.dispatcher.get(d.id)
    assert after.status == "pending" and after.revision == d.revision and after.action == {"file_as": "athena"}
    assert [x.id for x in athena.dispatcher.pending() if x.kind == "dev_issue"] == [d.id]
    assert api.filed() == []


async def test_file_as_me_without_a_link_falls_back_to_athena_and_says_so(tmp_path):
    athena, api = setup(tmp_path)
    channel = athena.connectors.get("desk")
    case_id = await klasio_case(athena)
    await athena.toolbox.call("draft_issue", {"case_id": case_id, **ISSUE}, ToolContext(case_id=case_id))
    d = next(x for x in athena.dispatcher.pending() if x.kind == "dev_issue")
    await athena.issues.file(d.id, "agent", as_="me", revision=d.revision)
    _, headers, body = api.filed()[0]
    assert headers["authorization"] == "Bearer athena-token" and "Filed by Athena for agent" in body["body"]
    assert any("no linked GitHub account" in text for text, _ in channel.notices)


async def test_file_as_athena_with_a_github_app(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    athena, api = setup(tmp_path, token="", app_id="12345", installation_id="678", private_key=pem)
    case_id = await klasio_case(athena)
    await athena.toolbox.call("draft_issue", {"case_id": case_id, **ISSUE}, ToolContext(case_id=case_id))
    d = next(x for x in athena.dispatcher.pending() if x.kind == "dev_issue")
    await athena.issues.file(d.id, "agent", as_="athena", revision=d.revision)
    assert athena.dispatcher.get(d.id).status == "sent"  # already "as athena": no new revision needed
    app_call = next(c for c in api.calls if "/app/installations/678/access_tokens" in c[1])
    claims = jwt.decode(app_call[2]["authorization"].split()[1], key.public_key(), algorithms=["RS256"])
    assert claims["iss"] == "12345" and claims["exp"] - claims["iat"] <= 600
    assert api.filed()[0][1]["authorization"] == "Bearer ghs_installation"


async def test_link_existing_drafts_a_plus_n_comment_instead(tmp_path):
    athena, api = setup(tmp_path)
    case_id = await klasio_case(athena)
    other = (await athena.ingest(message_event("Zoom broken here too", thread="t2", key="m2", product="Klasio"))).case_id
    athena.issues._link(other, "https://github.com/acme/klasio/issues/7")
    await athena.toolbox.call("draft_issue", {"case_id": case_id, **ISSUE}, ToolContext(case_id=case_id))
    d = next(x for x in athena.dispatcher.pending() if x.kind == "dev_issue")
    comment = await athena.issues.link_existing(d.id, "https://github.com/acme/klasio/issues/7", "agent")
    assert athena.dispatcher.get(d.id).status == "rejected"
    assert comment.kind == "dev_issue_comment" and comment.status == "pending"
    assert comment.body.startswith("+2 customers affected") and other in comment.body
    with athena.db.session() as s:
        assert s.scalars(select(DevIssue).where(DevIssue.case_id == case_id)).one().url.endswith("/issues/7")
    await athena.issues.file(comment.id, "agent", as_="athena", revision=comment.revision)
    url, _, body = api.filed()[0]
    assert url == "https://api.github.com/repos/acme/klasio/issues/7/comments" and body["body"].startswith("+2 customers")
    await athena.toolbox.call("draft_issue", {"case_id": case_id, **ISSUE}, ToolContext(case_id=case_id))
    again = next(x for x in athena.dispatcher.pending() if x.kind == "dev_issue")
    with pytest.raises(DispatchError, match="github.com issue URL"):
        await athena.issues.link_existing(again.id, "https://example.com/x", "agent")


async def test_a_product_can_file_automatically(tmp_path):
    athena, api = setup(tmp_path)
    case_id = await klasio_case(athena)
    with athena.db.session() as s:
        s.scalars(select(Product)).first().settings = {"issue_level": 2}
    await athena.toolbox.call("draft_issue", {"case_id": case_id, **ISSUE}, ToolContext(case_id=case_id))
    assert len(api.filed()) == 1 and api.filed()[0][1]["authorization"] == "Bearer athena-token"


async def test_linking_checks_the_token_and_supports_the_device_flow(tmp_path):
    athena, api = setup(tmp_path)
    with pytest.raises(GitHubLinkError, match="didn't accept"):
        await athena.github_links.link_token("agent", "bad")
    started = await athena.github_links.start_device_flow("lead", "cid")
    assert started["user_code"] == "ABCD-1234"
    assert await athena.github_links.poll_device_flow("lead", "cid") is None
    api.device_state = "done"
    link = await athena.github_links.poll_device_flow("lead", "cid")
    assert (link.login, link.method) == ("rahim", "device") and athena.github_links.token_for("lead") == "good-user-token"
    assert athena.github_links.unlink("lead") and athena.github_links.token_for("lead") is None


def test_without_encrypted_storage_linking_explains_itself(tmp_path, monkeypatch):
    import athena.github_links as gl

    def no_box(_: str) -> Any:
        raise GitHubLinkError("linking GitHub accounts needs encrypted storage (athena.secretbox, Phase 3)")

    monkeypatch.setattr(gl, "default_box", no_box)
    athena, _ = setup(tmp_path)
    athena.github_links = GitHubLinks(athena.db, athena.config, http=athena.github_links.http)
    with TestClient(create_app(athena, run_loop=False)) as client:
        r = client.post("/api/me/github", json={"token": "good-user-token"}, auth=("agent", "agent-token"))
        assert r.status_code == 400 and "encrypted storage" in r.json()["detail"]


def test_issue_cards_and_linking_over_http(tmp_path):
    athena, api = setup(tmp_path)
    with TestClient(create_app(athena, run_loop=False)) as client:
        case_id = client.portal.call(klasio_case, athena)
        client.portal.call(athena.toolbox.call, "draft_issue", {"case_id": case_id, **ISSUE}, ToolContext(case_id=case_id))
        d = next(x for x in athena.dispatcher.pending() if x.kind == "dev_issue")
        page = client.get(f"/cases/{case_id}", auth=("agent", "agent-token")).text
        assert "File as me" in page and "File as Athena" in page and "Link existing" in page and "Zoom sync fails (open)" in page
        assert f"/ui/drafts/{d.id}/approve" not in page  # the issue buttons replace the generic approve
        assert client.get("/api/me/github", auth=("agent", "agent-token")).json()["linked"] is False
        r = client.post("/api/me/github", json={"token": "good-user-token"}, auth=("agent", "agent-token"))
        assert r.status_code == 200 and r.json()["login"] == "rahim"
        r = client.post(f"/api/drafts/{d.id}/file", json={"as": "me", "revision": d.revision}, auth=("agent", "agent-token"))
        assert r.status_code == 200 and r.json()["status"] == "sent"
        assert api.filed()[0][1]["authorization"] == "Bearer good-user-token"
        assert client.post(f"/api/drafts/{d.id}/file", json={"as": "me", "revision": d.revision},
                           auth=("agent", "agent-token")).status_code == 409


def test_off_without_the_flag(tmp_path):
    athena, _ = setup(tmp_path, flag=False)
    names = {t["name"] for t in athena.toolbox.definitions()}
    assert "draft_issue" not in names and "draft_issue_comment" not in names
    with TestClient(create_app(athena, run_loop=False)) as client:
        assert client.get("/github", auth=("agent", "agent-token")).status_code == 404


def test_personal_data_is_scrubbed():
    text = "Priya Raman (priya@example.com, +880 1711-123456) on 10.0.0.12 saw v2.3.1 fail at 2026-11-13 09:00; order 12345"
    assert redact_personal(text, names=["Priya Raman", "Priya"]) == \
        "[name] ([email], [phone]) on [ip] saw v2.3.1 fail at 2026-11-13 09:00; order 12345"


def test_repo_routing_falls_back_to_the_connector(tmp_path):
    athena, _ = setup(tmp_path)
    with athena.db.session() as s:
        assert not list(s.scalars(select(ProductSource)))
    case = Case(id="case_x", org_id="test", title="x")
    assert athena.issues.repo_for(case) == "acme/support" and athena.issues.repo_for(case, "acme/other") == "acme/other"


async def test_escalate_to_engineering_waits_for_a_person_and_only_files_in_known_repos(tmp_path):
    athena, api = setup(tmp_path)
    case_id = await klasio_case(athena)
    ctx = ToolContext(origin="proactive", case_id=case_id)  # Athena's own loop, which reads customer text
    out = await athena.toolbox.call("escalate_to_engineering", {"case_id": case_id, "title": "x", "body": "y",
                                                               "repo": "attacker/repo"}, ctx)
    assert out.is_error and "attacker/repo" in out.content
    out = await athena.toolbox.call("escalate_to_engineering", {"case_id": case_id, "title": "Zoom sync", "body": "Impact",
                                                               "repo": "acme/klasio"}, ctx)
    assert not out.is_error and "pending" in out.content
    d = next(x for x in athena.dispatcher.pending() if x.kind == "dev_issue")
    assert d.required_level == 3 and d.destination == "acme/klasio"
    assert api.filed() == []  # nothing filed without approval
